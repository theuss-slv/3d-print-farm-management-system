"""
Módulo de Inteligência Artificial Gemini (gemini-2.5-flash)
Sistema SaaS de Gestão de Estoque e Requisições

Responsável exclusivamente por:
1. Captação e análise de padrões de pedidos por turno, faixa horária (horário do dia) e setor via vw_historico_pedidos.
2. Sugestão automática de pedidos rotineiros (auto-fill inteligente) baseada nos padrões por turno/horário.
3. Detecção preventiva de anomalias e insumos esquecidos em requisições.
"""

import os
import json
import time
import logging
from collections import defaultdict
from typing import Optional, List, Tuple, Dict, Any
from datetime import datetime, timedelta

from sqlalchemy import select, desc, text

from config import GEMINI_MODEL, GEMINI_API_KEY_ENV
from database import get_db, obter_config, salvar_config, Produto, Impressora, ChecklistMaquina

log = logging.getLogger("estoque.ia")

try:
    from google import genai
    GENAI_DISPONIVEL = True
except ImportError:
    GENAI_DISPONIVEL = False


FAIXAS_HORARIAS_ORDEM = [
    "05h-09h Início Turno 1",
    "09h-14h Operação/Troca Turno 1",
    "14h-18h Início Turno 2",
    "18h-22h Operação/Troca Turno 2",
    "22h-05h Turno 3",
]


def _extrair_datetime(valor: Any) -> Optional[datetime]:
    """Converte datetime ou string ISO/SQL para objeto datetime naive local."""
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor
    txt = str(valor).strip()
    if not txt:
        return None
    try:
        return datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(txt[:26], fmt)
            except ValueError:
                continue
    return None


def classificar_faixa_horario(dt_ou_hora: Any) -> str:
    """
    Classifica uma data/hora (ou hora inteira 0-23) na respectiva faixa horária operacional:
    - 05h-09h Início Turno 1
    - 09h-14h Operação/Troca Turno 1
    - 14h-18h Início Turno 2
    - 18h-22h Operação/Troca Turno 2
    - 22h-05h Turno 3
    """
    if isinstance(dt_ou_hora, int):
        hora = dt_ou_hora % 24
    else:
        dt = _extrair_datetime(dt_ou_hora)
        hora = dt.hour if dt is not None else datetime.now().hour

    if 5 <= hora < 9:
        return "05h-09h Início Turno 1"
    if 9 <= hora < 14:
        return "09h-14h Operação/Troca Turno 1"
    if 14 <= hora < 18:
        return "14h-18h Início Turno 2"
    if 18 <= hora < 22:
        return "18h-22h Operação/Troca Turno 2"
    return "22h-05h Turno 3"


def obter_chave_gemini() -> str:
    """Busca a chave da API Gemini do ambiente ou da tabela de configurações."""
    chave_env = os.environ.get(GEMINI_API_KEY_ENV, "").strip()
    if chave_env:
        return chave_env
    return obter_config("gemini_api_key", "").strip()


def salvar_chave_gemini(chave: str) -> None:
    """Persiste a chave da API Gemini na tabela de configurações."""
    salvar_config("gemini_api_key", chave.strip(), "Chave de autenticação da API Google Gemini")


def get_client() -> Optional[Any]:
    """Retorna uma instância autenticada do SDK Google GenAI ou None."""
    if not GENAI_DISPONIVEL:
        return None
    chave = obter_chave_gemini()
    if not chave:
        return None
    try:
        return genai.Client(api_key=chave)
    except Exception as exc:
        log.warning("Erro ao instanciar cliente GenAI: %s", exc)
        return None


def medir_latencia_gemini() -> Dict[str, Any]:
    """
    Mede sob demanda a latência real (em ms) e disponibilidade da API Google Gemini.
    Retorna dicionário estruturado para telemetria do Portal de TI.
    """
    chave = obter_chave_gemini()
    if not GENAI_DISPONIVEL:
        return {
            "configurada": bool(chave),
            "online": False,
            "latencia_ms": None,
            "modelo": GEMINI_MODEL,
            "mensagem": "SDK google-genai não instalado."
        }
    if not chave:
        return {
            "configurada": False,
            "online": False,
            "latencia_ms": None,
            "modelo": GEMINI_MODEL,
            "mensagem": "Chave GEMINI_API_KEY não configurada."
        }

    client = get_client()
    if not client:
        return {
            "configurada": True,
            "online": False,
            "latencia_ms": None,
            "modelo": GEMINI_MODEL,
            "mensagem": "Não foi possível instanciar o cliente Gemini."
        }

    inicio = time.perf_counter()
    try:
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents="Responda apenas: OK"
        )
        latencia_ms = round((time.perf_counter() - inicio) * 1000.0, 1)
        ok_txt = (resp.text or "").strip()[:40]
        return {
            "configurada": True,
            "online": True,
            "latencia_ms": latencia_ms,
            "modelo": GEMINI_MODEL,
            "mensagem": f"Respondido em {latencia_ms} ms ({ok_txt or 'OK'})"
        }
    except Exception as exc:
        latencia_ms = round((time.perf_counter() - inicio) * 1000.0, 1)
        log.warning("Erro ao medir latência da API Gemini: %s", exc)
        return {
            "configurada": True,
            "online": False,
            "latencia_ms": latencia_ms,
            "modelo": GEMINI_MODEL,
            "mensagem": f"Falha na conexão: {exc}"
        }


def _consultar_registros_historico(
    setor: Optional[str] = None,
    turno: Optional[str] = None,
    limite_dias: int = 30
) -> List[Dict[str, Any]]:
    """Consulta linhas detalhadas de vw_historico_pedidos enriquecidas com hora e faixa_horario."""
    registros: List[Dict[str, Any]] = []
    corte = datetime.now() - timedelta(days=max(1, int(limite_dias or 30)))

    try:
        with get_db() as db:
            filtros = []
            params: Dict[str, Any] = {}
            if setor:
                filtros.append("setor = :setor")
                params["setor"] = setor
            if turno:
                filtros.append("turno = :turno")
                params["turno"] = turno

            clausula_where = ("WHERE " + " AND ".join(filtros)) if filtros else ""
            query_sql = f"""
                SELECT pedido_id, data_hora, turno, setor, equipamento, codigo, produto, qtd, medida
                FROM vw_historico_pedidos
                {clausula_where}
                ORDER BY data_hora DESC
            """
            rows = db.execute(text(query_sql), params).fetchall()

            for r in rows:
                dt = _extrair_datetime(r[1])
                if dt is not None:
                    dt_naive = dt.replace(tzinfo=None) if dt.tzinfo else dt
                    if dt_naive < corte:
                        continue
                    hora = dt_naive.hour
                else:
                    hora = datetime.now().hour
                faixa = classificar_faixa_horario(hora)
                registros.append({
                    "pedido_id": r[0],
                    "data_hora": dt,
                    "hora": hora,
                    "faixa_horario": faixa,
                    "turno": r[2] or "Sem Turno",
                    "setor": r[3] or "Geral",
                    "equipamento": r[4] or "",
                    "codigo": str(r[5] or ""),
                    "produto": str(r[6] or ""),
                    "qtd": float(r[7] or 0.0),
                    "medida": str(r[8] or "UN"),
                })
    except Exception as exc:
        log.warning("Erro ao consultar vw_historico_pedidos: %s", exc)

    return registros


def obter_estatisticas_pedidos(
    setor: Optional[str] = None,
    turno: Optional[str] = None,
    limite_dias: int = 30
) -> Tuple[List[Tuple[str, str, str, str, int, float, float, str]], List[Tuple[str, str]]]:
    """
    Agrupa dados analíticos de consumo a partir da view vw_historico_pedidos por
    setor, turno, faixa horária (faixa_horario) e produto, além do catálogo de insumos ativos.
    Cada tupla de resumo contém:
    (setor, turno, codigo, produto, frequencia, media_qtd, total_qtd, faixa_horario)
    """
    resumo: List[Tuple[str, str, str, str, int, float, float, str]] = []
    produtos_cadastrados: List[Tuple[str, str]] = []

    registros = _consultar_registros_historico(setor=setor, turno=turno, limite_dias=limite_dias)

    agrupado: Dict[Tuple[str, str, str, str, str], List[float]] = defaultdict(list)
    for reg in registros:
        chave = (reg["setor"], reg["turno"], reg["codigo"], reg["produto"], reg["faixa_horario"])
        agrupado[chave].append(reg["qtd"])

    for (st, tr, cod, prod, faixa), qtds in agrupado.items():
        freq = len(qtds)
        total = sum(qtds)
        media = total / freq if freq else 0.0
        resumo.append((st, tr, cod, prod, freq, media, total, faixa))

    resumo.sort(key=lambda item: (item[4], item[6]), reverse=True)

    try:
        with get_db() as db:
            produtos = db.execute(
                select(Produto.codigo_interno, Produto.descricao)
                .where(Produto.ativo == True)
                .order_by(Produto.descricao)
            ).all()
            produtos_cadastrados = [(p[0], p[1]) for p in produtos]
    except Exception as exc:
        log.warning("Erro ao listar catálogo de produtos para IA: %s", exc)

    return resumo, produtos_cadastrados


def obter_resumo_faixas_horarias(
    setor: Optional[str] = None,
    turno: Optional[str] = None,
    limite_dias: int = 30
) -> Dict[str, Any]:
    """
    Agrega histórico de pedidos por faixa horária (faixa_horario), hora do dia (00h..23h)
    e turno para detectar horários de pico e picos de troca de turno.
    """
    registros = _consultar_registros_historico(setor=setor, turno=turno, limite_dias=limite_dias)

    por_faixa_acc: Dict[Tuple[str, str], Dict[str, Any]] = {}
    por_hora_acc: Dict[int, Dict[str, Any]] = {}

    for reg in registros:
        faixa = reg["faixa_horario"]
        tr = reg["turno"]
        hora = int(reg["hora"])
        pid = reg["pedido_id"]

        chave_f = (faixa, tr)
        if chave_f not in por_faixa_acc:
            por_faixa_acc[chave_f] = {
                "faixa_horario": faixa,
                "turno": tr,
                "pedidos_unicos": set(),
                "total_itens": 0,
                "total_qtd": 0.0,
                "produtos_freq": defaultdict(int),
            }
        bf = por_faixa_acc[chave_f]
        bf["pedidos_unicos"].add(pid)
        bf["total_itens"] += 1
        bf["total_qtd"] += reg["qtd"]
        bf["produtos_freq"][reg["produto"]] += 1

        if hora not in por_hora_acc:
            por_hora_acc[hora] = {
                "hora": hora,
                "hora_label": f"{hora:02d}h",
                "faixa_horario": faixa,
                "pedidos_unicos": set(),
                "total_itens": 0,
                "total_qtd": 0.0,
            }
        bh = por_hora_acc[hora]
        bh["pedidos_unicos"].add(pid)
        bh["total_itens"] += 1
        bh["total_qtd"] += reg["qtd"]

    por_faixa = []
    for bf in por_faixa_acc.values():
        top_prods = sorted(bf["produtos_freq"].items(), key=lambda kv: kv[1], reverse=True)[:3]
        por_faixa.append({
            "faixa_horario": bf["faixa_horario"],
            "turno": bf["turno"],
            "total_pedidos": len(bf["pedidos_unicos"]),
            "total_itens": bf["total_itens"],
            "total_qtd": round(bf["total_qtd"], 2),
            "principais_insumos": [f"{p} ({c}x)" for p, c in top_prods],
        })
    por_faixa.sort(key=lambda x: (x["total_pedidos"], x["total_itens"]), reverse=True)

    por_hora = []
    for bh in por_hora_acc.values():
        por_hora.append({
            "hora": bh["hora"],
            "hora_label": bh["hora_label"],
            "faixa_horario": bh["faixa_horario"],
            "total_pedidos": len(bh["pedidos_unicos"]),
            "total_itens": bh["total_itens"],
            "total_qtd": round(bh["total_qtd"], 2),
        })
    por_hora.sort(key=lambda x: (x["total_pedidos"], x["total_itens"]), reverse=True)

    return {
        "total_registros": len(registros),
        "por_faixa": por_faixa,
        "por_hora": por_hora,
        "picos_horario": por_hora[:5],
    }


def obter_alertas_frota_resumo(limite: int = 10) -> str:
    """
    Consolida alertas recentes dos checklists de máquinas e status da frota
    (filamento acabando/vazio, desvio de temperatura, nivelamento ou manutenção)
    para enriquecer o contexto operacional do Gemini AI.
    """
    linhas: List[str] = []
    try:
        with get_db() as db:
            imps_map = {
                imp.id: imp for imp in db.execute(select(Impressora)).scalars().all()
            }
            for imp in imps_map.values():
                if imp.ativo and (
                    imp.status_operacional in ("alerta", "manutencao")
                    or imp.nivel_filamento_status in ("acabando", "sem_filamento")
                ):
                    linhas.append(
                        f"- Máquina [{imp.codigo}] {imp.nome} ({imp.tecnologia}): "
                        f"status={imp.status_operacional}, filamento={imp.nivel_filamento_status}"
                    )

            checks = db.execute(
                select(ChecklistMaquina).order_by(desc(ChecklistMaquina.id)).limit(limite * 2)
            ).scalars().all()

            alertas_chk = 0
            for c in checks:
                problemas = []
                if c.nivel_filamento in ("acabando", "sem_filamento"):
                    problemas.append(f"filamento {c.nivel_filamento}")
                if not c.temperatura_ok:
                    problemas.append(
                        f"temperatura fora do padrão (bico={c.temp_bico_atual}/{c.temp_bico_alvo}°C, "
                        f"mesa={c.temp_mesa_atual}/{c.temp_mesa_alvo}°C)"
                    )
                if not c.nivelamento_ok:
                    problemas.append("falha de nivelamento")
                if not c.extrusora_bico_ok:
                    problemas.append("extrusora/bico com anomalia")
                if not c.correias_eixos_ok:
                    problemas.append("correias/eixos irregulares")
                if not c.limpeza_mesa_cuba_ok:
                    problemas.append("mesa/cuba precisa limpeza")
                if c.estado_geral in ("atencao", "reprovada") or problemas:
                    imp = imps_map.get(c.impressora_id)
                    imp_nome = f"{imp.nome} ({imp.codigo})" if imp else f"ID {c.impressora_id}"
                    det = ", ".join(problemas) if problemas else c.estado_geral
                    obs_txt = f" | Obs: {c.observacoes}" if c.observacoes else ""
                    linhas.append(
                        f"- Checklist #{c.id} [{imp_nome} | {c.turno_nome} | {c.estado_geral.upper()}]: {det}{obs_txt}"
                    )
                    alertas_chk += 1
                    if alertas_chk >= limite:
                        break
    except Exception as exc:
        log.warning("Erro ao consultar alertas de frota/checklists para IA: %s", exc)

    if not linhas:
        return "Nenhum alerta recente registrado nos checklists da frota de impressoras."
    return "\n".join(linhas)


def analisar_padroes_pedidos(setor: Optional[str] = None, turno: Optional[str] = None, limite_dias: int = 30) -> str:
    """
    Capta e analisa os padrões de consumo por turno, faixa horária (horário do dia) e setor
    a partir de vw_historico_pedidos utilizando Gemini 2.5 Flash (com relatório estruturado local
    quando a chave de API não estiver configurada).
    """
    resumo, catalogo = obter_estatisticas_pedidos(setor=setor, turno=turno, limite_dias=limite_dias)
    stats_horario = obter_resumo_faixas_horarias(setor=setor, turno=turno, limite_dias=limite_dias)
    alertas_frota = obter_alertas_frota_resumo()
    client = get_client()

    dados_texto = "DISTRIBUIÇÃO POR FAIXA HORÁRIA E TURNO (últimos 30 dias):\n"
    if stats_horario["por_faixa"]:
        for f in stats_horario["por_faixa"]:
            top_txt = ", ".join(f["principais_insumos"]) or "-"
            dados_texto += (
                f"- {f['faixa_horario']} | {f['turno']} | {f['total_pedidos']} pedido(s) | "
                f"{f['total_itens']} item(ns) | Qtd total: {f['total_qtd']:g} | Top: {top_txt}\n"
            )
    else:
        dados_texto += "(Sem distribuição horária registrada neste filtro.)\n"

    dados_texto += "\nHORÁRIOS DE PICO DE REQUISIÇÕES:\n"
    if stats_horario["picos_horario"]:
        for h in stats_horario["picos_horario"]:
            dados_texto += (
                f"- {h['hora_label']} ({h['faixa_horario']}): {h['total_pedidos']} pedido(s), "
                f"{h['total_itens']} item(ns), qtd total {h['total_qtd']:g}\n"
            )
    else:
        dados_texto += "(Sem picos horários detectados até o momento.)\n"

    dados_texto += "\nHISTÓRICO CONSOLIDADO (Setor | Turno | Faixa Horária | Cód | Produto | Freq | Média):\n"
    if resumo:
        for r in resumo[:35]:
            dados_texto += (
                f"- Setor: {r[0]} | {r[1]} | {r[7]} | Cód: {r[2]} | {r[3]} | "
                f"Pedido {r[4]}x | Média: {r[5]:.1f} | Total: {r[6]:.1f}\n"
            )
    else:
        dados_texto += "(Nenhum histórico consolidado até o momento. Utilize o catálogo geral).\n"

    dados_texto += "\nCATÁLOGO ATUAL DE PRODUTOS DISPONÍVEIS:\n"
    for cod, desc in catalogo:
        dados_texto += f"- [{cod}] {desc}\n"

    dados_texto += f"\nALERTAS RECENTES DA FROTA DE IMPRESSORAS E CHECKLISTS:\n{alertas_frota}\n"

    prompt = f"""
Você é o Engenheiro Especialista em Logística e Planejamento de Produção de uma Fazenda de Impressão 3D (3D Print Farm SaaS).
Seu objetivo EXCLUSIVO é captar e explicar padrões de requisições de insumos por **turno** e **faixa horária / horário do dia**, identificando picos operacionais, picos de troca de turno e consumo recorrente de materiais (PLA, PETG, ABS, TPU, Resinas e peças).

{dados_texto}

Escopo da análise:
- Setor analisado: {setor if setor else 'Todos os setores da Fazenda'}
- Turno analisado: {turno if turno else 'Todos os turnos operacionais'}
- Janela histórica: últimos {limite_dias} dias

Estruture sua resposta de forma clara, objetiva e executiva com os seguintes tópicos:
1. 🕒 **Picos por Horário e Faixa Horária**: Quais horários (`HHh`) e faixas horárias concentram maior volume de pedidos e se há picos na troca de turno.
2. 🔄 **Padrões por Turno e Setor**: Quais insumos/filamentos são mais recorrentes em cada turno e setor analisado.
3. 🧵 **Consumo Recorrente de Materiais e Associações**: Materiais com maior frequência (incluindo sensíveis à umidade como PETG/ABS/TPU e combos como Resina + Álcool Isopropílico).
4. ⚡ **Plano de Pré-Separação Preventiva por Janela Horária**: Recomendações práticas do que deixar pré-separado antes de cada janela de pico/troca de turno para zerar paradas de impressoras.
"""

    if not client:
        linhas_faixa = (
            "\n".join(
                f"- **{f['faixa_horario']} ({f['turno']})**: {f['total_pedidos']} pedido(s), "
                f"{f['total_itens']} item(ns) | Principais: {', '.join(f['principais_insumos'])}"
                for f in stats_horario["por_faixa"]
            )
            if stats_horario["por_faixa"]
            else "- Nenhum pedido registrado neste recorte de faixa horária."
        )
        linhas_picos = (
            "\n".join(
                f"- **{h['hora_label']}** ({h['faixa_horario']}): {h['total_pedidos']} pedido(s) / {h['total_itens']} item(ns)"
                for h in stats_horario["picos_horario"]
            )
            if stats_horario["picos_horario"]
            else "- Sem picos horários suficientes."
        )
        linhas_itens = (
            "\n".join(
                f"- **{r[0]} | {r[1]} | {r[7]}**: {r[3]} (Cód: {r[2]}) — {r[4]}x (média {r[5]:.1f})"
                for r in resumo[:12]
            )
            if resumo
            else "- Nenhum item recorrente registrado ainda no histórico."
        )
        return (
            "### ⚠️ Modo Analítico Local (Chave Gemini API não configurada)\n\n"
            "Configure a chave `GEMINI_API_KEY` acima para ativar a síntese executiva com **Gemini 2.5 Flash**.\n\n"
            f"**Escopo:** Setor = `{setor or 'Todos os Setores'}` | Turno = `{turno or 'Todos os Turnos'}`\n\n"
            "#### 🕒 Padrões por Faixa Horária e Turno\n"
            f"{linhas_faixa}\n\n"
            "#### 📈 Horários de Pico Detectados\n"
            f"{linhas_picos}\n\n"
            "#### 🧵 Itens Recorrentes por Setor, Turno e Horário\n"
            f"{linhas_itens}"
        )

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
        return response.text or "Não foi possível gerar a análise de padrões por turno e horário."
    except Exception as exc:
        log.error("Erro na chamada da API Gemini: %s", exc)
        return f"Erro ao consultar o Gemini API: {exc}"


def sugerir_pedido_automatico(setor: str, turno: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Retorna uma lista de itens rotineiros recomendados com base nos padrões captados
    por setor, turno e faixa horária atual.
    Formato: [{'codigo': '3D-001', 'descricao': '...', 'quantidade': 2, 'motivo': '...'}]
    """
    faixa_atual = classificar_faixa_horario(datetime.now())
    resumo, catalogo = obter_estatisticas_pedidos(setor=setor, turno=turno)

    # Prioriza itens recorrentes na mesma faixa horária e consolida por código
    consolidado: Dict[str, Dict[str, Any]] = {}
    for r in resumo:
        if r[0] != setor or (turno and r[1] != turno):
            continue
        cod = str(r[2])
        peso_faixa = 2 if r[7] == faixa_atual else 1
        qtd_sug = max(1, round(r[5]))
        if cod not in consolidado or (r[4] * peso_faixa) > consolidado[cod]["_score"]:
            consolidado[cod] = {
                "codigo": cod,
                "descricao": r[3],
                "quantidade": qtd_sug,
                "motivo": f"Padrão frequente em {r[7]} ({r[4]}x no turno {r[1]})",
                "_score": r[4] * peso_faixa,
            }

    sugestoes_locais = [
        {k: v for k, v in item.items() if k != "_score"}
        for item in sorted(consolidado.values(), key=lambda x: x["_score"], reverse=True)
    ]

    client = get_client()
    if not client:
        return sugestoes_locais[:8]

    prompt = f"""
Atue como motor de sugestão de abastecimento por padrão de turno e horário da Fazenda de Impressão 3D.
Setor: '{setor}' | Turno: '{turno}' | Faixa horária atual: '{faixa_atual}'.
Histórico consolidado por turno e faixa horária: {json.dumps(resumo[:25], ensure_ascii=False)}
Catálogo geral: {json.dumps(catalogo, ensure_ascii=False)}

Gere uma sugestão JSON estrita dos insumos recorrentes para este setor, turno e faixa horária.
Responda EXCLUSIVAMENTE um array JSON no formato:
[
  {{"codigo": "3D-001", "descricao": "Filamento PLA+ Premium 1.75mm - Preto", "quantidade": 1000, "motivo": "Recorrente na faixa {faixa_atual}"}}
]
Sem blocos markdown adicionais, apenas o JSON puro.
"""
    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
        texto = (response.text or "").strip()
        if texto.startswith("```"):
            texto = texto.split("\n", 1)[1]
            if texto.endswith("```"):
                texto = texto.rsplit("```", 1)[0]
        parsed = json.loads(texto.strip())
        if isinstance(parsed, list) and len(parsed) > 0:
            return parsed
    except Exception as exc:
        log.warning("Falha ao parsear sugestões do Gemini: %s. Utilizando heurística histórica.", exc)

    return sugestoes_locais[:8]


def verificar_anomalias_pedido(setor: str, turno: str, itens_atuais: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Analisa os itens da requisição antes do envio com base nos padrões do setor, turno e faixa horária
    para alertar sobre omissões técnicas recorrentes.
    """
    if not itens_atuais:
        return {"alerta": False, "mensagem": ""}

    client = get_client()
    if not client:
        return {"alerta": False, "mensagem": ""}

    faixa_atual = classificar_faixa_horario(datetime.now())
    resumo, _ = obter_estatisticas_pedidos(setor=setor, turno=turno)

    prompt = f"""
Você é o validador de padrões de abastecimento por turno e horário da Fazenda de Impressão 3D.
Setor: {setor} | Turno: {turno} | Faixa horária atual: {faixa_atual}
Insumos requisitados agora: {json.dumps(itens_atuais, ensure_ascii=False)}
Padrão histórico deste setor/turno/horário: {json.dumps(resumo[:20], ensure_ascii=False)}

Verifique se há algum insumo complementar usualmente pedido junto neste turno/horário que foi esquecido (ex: Resina UV sem Álcool Isopropílico; PETG/ABS/TPU sem cuidado Dry Box; spray adesivo ou bico sobressalente).
Se tudo estiver coerente, responda:
{{"alerta": false, "mensagem": ""}}

Se houver omissão relevante, responda JSON:
{{"alerta": true, "mensagem": "Texto curto e direto (máximo 2 frases).", "sugerir_item": {{"codigo": "3D-008", "descricao": "Álcool Isopropílico 99.8%", "quantidade": 1}}}}
Apenas JSON puro.
"""
    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
        texto = (response.text or "").strip()
        if texto.startswith("```"):
            texto = texto.split("\n", 1)[1]
            if texto.endswith("```"):
                texto = texto.rsplit("```", 1)[0]
        return json.loads(texto.strip())
    except Exception as exc:
        log.warning("Falha ao verificar anomalias com Gemini: %s", exc)
        return {"alerta": False, "mensagem": ""}
