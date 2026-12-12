"""
Serviço de Backup, Restauração Segura e Agendamento Diário
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Suporta nativamente:
- SQLite: snapshot atômico via sqlite3.Connection.backup() + validação de cabeçalho e PRAGMA integrity_check.
- PostgreSQL: exportação/restauração transacional ordenada em JSON de todas as tabelas ORM + ressincronização de sequences (setval).
- Agendador em background (daemon thread) com retenção automática dos 14 backups diários mais recentes.
"""

import os
import json
import sqlite3
import shutil
import tempfile
import threading
import time
import logging
from datetime import datetime, date, time as dtime
from decimal import Decimal
from typing import Dict, Any, List, Optional, Tuple

from sqlalchemy import text, select, delete, DateTime, Date, Time

from config import APP_DIR, DATABASE_URL
from database import (
    engine, get_db, obter_config, salvar_config, registrar_auditoria,
    Configuracao, Setor, Turno, Admin, ApiKey, Produto,
    Pedido, ItemPedido, MovimentacaoEstoque, Auditoria, Webhook,
    Impressora, ChecklistMaquina
)

log = logging.getLogger("estoque.backup")

BACKUPS_DIR = os.path.join(APP_DIR, "backups")
os.makedirs(BACKUPS_DIR, exist_ok=True)

# Ordem topológica respeitando Foreign Keys (pais -> filhos)
TABELAS_ORDENADAS = [
    ("configuracoes", Configuracao, None),
    ("setores", Setor, "id"),
    ("turnos", Turno, "id"),
    ("admins", Admin, "id"),
    ("api_keys", ApiKey, "id"),
    ("produtos", Produto, "id"),
    ("pedidos", Pedido, "id"),
    ("itens_pedido", ItemPedido, "id"),
    ("movimentacoes_estoque", MovimentacaoEstoque, "id"),
    ("auditoria", Auditoria, "id"),
    ("webhooks", Webhook, "id"),
    ("impressoras", Impressora, "id"),
    ("checklists_maquinas", ChecklistMaquina, "id"),
]

_scheduler_lock = threading.Lock()
_scheduler_started = False
_ultimo_dia_executado: Optional[str] = None


def _garantir_pasta_backups() -> str:
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    return BACKUPS_DIR


def _serializar_valor(val: Any) -> Any:
    """Converte tipos SQLAlchemy/Python para JSON preservando formato ISO."""
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, dtime):
        return val.strftime("%H:%M:%S")
    if isinstance(val, date):
        return val.isoformat()
    return val


def _desserializar_registro(modelo: Any, registro: Dict[str, Any]) -> Dict[str, Any]:
    """Converte strings ISO de volta para datetime/date/time conforme tipos SQLAlchemy (DateTime, Date, Time)."""
    resultado: Dict[str, Any] = {}
    colunas = {col.name: col for col in modelo.__table__.columns}
    for nome_col, val in registro.items():
        if nome_col not in colunas:
            continue
        if val is None:
            resultado[nome_col] = None
            continue
        col_type = colunas[nome_col].type
        if isinstance(col_type, DateTime) and isinstance(val, str):
            try:
                resultado[nome_col] = datetime.fromisoformat(val.replace("Z", "+00:00"))
            except ValueError:
                resultado[nome_col] = val
        elif isinstance(col_type, Time) and isinstance(val, str):
            try:
                resultado[nome_col] = dtime.fromisoformat(val)
            except ValueError:
                try:
                    partes = [int(p) for p in val.split(":")]
                    resultado[nome_col] = dtime(partes[0], partes[1], partes[2] if len(partes) > 2 else 0)
                except Exception:
                    resultado[nome_col] = val
        elif isinstance(col_type, Date) and isinstance(val, str):
            try:
                resultado[nome_col] = date.fromisoformat(val[:10])
            except ValueError:
                resultado[nome_col] = val
        else:
            resultado[nome_col] = val
    return resultado


def obter_info_armazenamento_db() -> Dict[str, Any]:
    """
    Retorna dialeto, nome/caminho do banco e tamanho atual em bytes e MB.
    Suporta SQLite (arquivo ou memória) e PostgreSQL (pg_database_size).
    """
    dialeto = engine.dialect.name
    info: Dict[str, Any] = {
        "dialeto": dialeto,
        "alvo": "",
        "tamanho_bytes": 0,
        "tamanho_mb": 0.0,
    }

    try:
        if dialeto == "sqlite":
            db_target = engine.url.database or ":memory:"
            info["alvo"] = db_target
            if db_target != ":memory:" and os.path.exists(db_target):
                tamanho = os.path.getsize(db_target)
            else:
                with engine.connect() as conn:
                    page_count = conn.execute(text("PRAGMA page_count")).scalar() or 0
                    page_size = conn.execute(text("PRAGMA page_size")).scalar() or 4096
                    tamanho = int(page_count) * int(page_size)
            info["tamanho_bytes"] = int(tamanho)
            info["tamanho_mb"] = round(tamanho / (1024 * 1024), 3)
        else:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT current_database(), pg_database_size(current_database())")
                ).fetchone()
                if row:
                    info["alvo"] = str(row[0])
                    tamanho = int(row[1] or 0)
                    info["tamanho_bytes"] = tamanho
                    info["tamanho_mb"] = round(tamanho / (1024 * 1024), 3)
    except Exception as exc:
        log.warning("Falha ao obter tamanho do banco de dados: %s", exc)
        info["erro"] = str(exc)

    return info


def criar_snapshot_backup(prefixo: str = "manual", operador: str = "sistema") -> Dict[str, Any]:
    """
    Gera um snapshot consistente em ./backups/:
    - SQLite: backup binário nativo atômico via sqlite3.Connection.backup() (.db)
    - PostgreSQL: exportação transacional ordenada em JSON (.json)
    """
    _garantir_pasta_backups()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dialeto = engine.dialect.name

    if dialeto == "sqlite":
        nome_arquivo = f"backup_{prefixo}_{timestamp}.db"
        caminho_destino = os.path.join(BACKUPS_DIR, nome_arquivo)

        db_target = engine.url.database or ":memory:"
        if db_target != ":memory:" and os.path.exists(db_target):
            src_conn = sqlite3.connect(db_target)
            dst_conn = sqlite3.connect(caminho_destino)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
        else:
            raw_conn = engine.raw_connection()
            dst_conn = sqlite3.connect(caminho_destino)
            try:
                driver_conn = getattr(raw_conn, "driver_connection", None) or raw_conn.connection
                driver_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                raw_conn.close()

        tamanho = os.path.getsize(caminho_destino)
        formato = "sqlite"
    else:
        nome_arquivo = f"backup_{prefixo}_{timestamp}.json"
        caminho_destino = os.path.join(BACKUPS_DIR, nome_arquivo)

        tabelas_dados: Dict[str, List[Dict[str, Any]]] = {}
        total_registros = 0
        with engine.connect() as conn:
            for nome_tabela, modelo, pk_col in TABELAS_ORDENADAS:
                tbl = modelo.__table__
                col_ordem = tbl.c[pk_col] if pk_col else list(tbl.columns)[0]
                rows = conn.execute(select(tbl).order_by(col_ordem)).mappings().all()
                lista_dicts = [
                    {col.name: _serializar_valor(row[col.name]) for col in tbl.columns}
                    for row in rows
                ]
                tabelas_dados[nome_tabela] = lista_dicts
                total_registros += len(lista_dicts)

        snapshot = {
            "format": "estoque_saas_snapshot_v1",
            "dialect": dialeto,
            "created_at": datetime.now().isoformat(),
            "created_by": operador,
            "total_records": total_registros,
            "tables": tabelas_dados,
        }

        temp_path = caminho_destino + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, caminho_destino)

        tamanho = os.path.getsize(caminho_destino)
        formato = "json"

    log.info("Snapshot de backup criado: %s (%d bytes)", nome_arquivo, tamanho)
    return {
        "arquivo": nome_arquivo,
        "caminho": caminho_destino,
        "formato": formato,
        "dialeto": dialeto,
        "tamanho_bytes": tamanho,
        "tamanho_mb": round(tamanho / (1024 * 1024), 3),
        "criado_em": datetime.now().isoformat(),
    }


def _validar_arquivo_sqlite(caminho_arquivo: str) -> None:
    """Valida cabeçalho mágico SQLite, integridade física e tabelas obrigatórias."""
    with open(caminho_arquivo, "rb") as f:
        header = f.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("Arquivo inválido: cabeçalho SQLite não reconhecido.")

    conn = sqlite3.connect(caminho_arquivo)
    try:
        res = conn.execute("PRAGMA integrity_check").fetchall()
        if not res or str(res[0][0]).lower() != "ok":
            raise ValueError(f"Falha na verificação de integridade SQLite: {res}")

        tabelas_encontradas = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        obrigatorias = {"admins", "produtos", "setores", "pedidos"}
        faltando = obrigatorias - tabelas_encontradas
        if faltando:
            raise ValueError(f"Snapshot SQLite incompleto; tabelas ausentes: {', '.join(sorted(faltando))}")
    finally:
        conn.close()


def _restaurar_json_snapshot(conteudo_bytes: bytes) -> Dict[str, int]:
    """Valida e restaura snapshot JSON de forma transacional com ressincronização de sequences."""
    try:
        dados = json.loads(conteudo_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Arquivo JSON inválido ou corrompido: {exc}")

    if not isinstance(dados, dict) or not isinstance(dados.get("tables"), dict):
        raise ValueError("Estrutura de snapshot JSON inválida: chave 'tables' ausente.")

    tabelas_json: Dict[str, Any] = dados["tables"]
    obrigatorias = {"admins", "produtos", "setores"}
    faltando = [t for t in obrigatorias if t not in tabelas_json]
    if faltando:
        raise ValueError(f"Snapshot JSON incompleto; tabelas obrigatórias ausentes: {', '.join(faltando)}")

    contagens: Dict[str, int] = {}
    dialeto = engine.dialect.name

    with engine.begin() as conn:
        # 1. Limpeza em ordem reversa de FKs (filhos -> pais)
        for nome_tabela, modelo, _ in reversed(TABELAS_ORDENADAS):
            conn.execute(delete(modelo))

        # 2. Reinserção ordenada (pais -> filhos)
        for nome_tabela, modelo, pk_col in TABELAS_ORDENADAS:
            registros = tabelas_json.get(nome_tabela, [])
            if not isinstance(registros, list):
                raise ValueError(f"Formato inválido para tabela '{nome_tabela}' no snapshot.")
            if registros:
                registros_tratados = [_desserializar_registro(modelo, r) for r in registros]
                conn.execute(modelo.__table__.insert(), registros_tratados)
            contagens[nome_tabela] = len(registros)

        # 3. Ressincroniza sequences de auto-incremento no PostgreSQL
        if dialeto == "postgresql":
            for nome_tabela, _, pk_col in TABELAS_ORDENADAS:
                if pk_col:
                    conn.execute(text(f"""
                        SELECT setval(
                            pg_get_serial_sequence('{nome_tabela}', '{pk_col}'),
                            COALESCE((SELECT MAX({pk_col}) FROM {nome_tabela}), 1),
                            (SELECT COUNT(*) > 0 FROM {nome_tabela})
                        )
                    """))

    return contagens


def restaurar_snapshot_backup(
    conteudo_bytes: bytes,
    nome_arquivo: str = "upload",
    operador: str = "TI"
) -> Dict[str, Any]:
    """
    Restaura um snapshot (.db SQLite ou .json PostgreSQL/Universal):
    1. Sempre cria antes um backup automático 'pre_restore_seguranca'.
    2. Valida integridade/estrutura do arquivo antes de aplicar.
    3. Recarrega conexões (engine.dispose()) e registra em auditoria.
    """
    if not conteudo_bytes:
        raise ValueError("Arquivo de backup vazio.")

    # Passo obrigatório de segurança: snapshot antes de qualquer alteração
    backup_seg = criar_snapshot_backup(prefixo="pre_restore_seguranca", operador=operador)
    dialeto = engine.dialect.name
    nome_lower = (nome_arquivo or "").lower()
    eh_sqlite_header = conteudo_bytes[:16] == b"SQLite format 3\x00"

    detalhes_restore: Dict[str, Any] = {
        "backup_seguranca": backup_seg["arquivo"],
        "arquivo_origem": nome_arquivo,
    }

    if eh_sqlite_header or nome_lower.endswith(".db") or nome_lower.endswith(".sqlite"):
        if dialeto != "sqlite":
            raise ValueError(
                "Este servidor está rodando em PostgreSQL. Envie um snapshot '.json' gerado pelo sistema."
            )

        fd, temp_path = tempfile.mkstemp(suffix=".db", prefix="restore_validate_")
        os.close(fd)
        try:
            with open(temp_path, "wb") as f:
                f.write(conteudo_bytes)
            _validar_arquivo_sqlite(temp_path)

            db_target = engine.url.database or ":memory:"
            if db_target != ":memory:":
                engine.dispose()
                src_conn = sqlite3.connect(temp_path)
                dst_conn = sqlite3.connect(db_target)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                engine.dispose()
            else:
                src_conn = sqlite3.connect(temp_path)
                raw_conn = engine.raw_connection()
                try:
                    driver_conn = getattr(raw_conn, "driver_connection", None) or raw_conn.connection
                    src_conn.backup(driver_conn)
                finally:
                    src_conn.close()
                    raw_conn.close()
            detalhes_restore["tipo"] = "sqlite"
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
    else:
        contagens = _restaurar_json_snapshot(conteudo_bytes)
        engine.dispose()
        detalhes_restore["tipo"] = "json"
        detalhes_restore["registros_restaurados"] = contagens

    registrar_auditoria(
        usuario=operador,
        acao=f"Restaurou snapshot de backup '{nome_arquivo}' (segurança prévia: {backup_seg['arquivo']})",
        origem="WEB",
        detalhes=detalhes_restore
    )
    return detalhes_restore


def listar_backups_disponiveis(limite: int = 20) -> List[Dict[str, Any]]:
    """Lista snapshots salvos em ./backups/ do mais recente para o mais antigo."""
    _garantir_pasta_backups()
    arquivos = []
    for nome in os.listdir(BACKUPS_DIR):
        if not (nome.endswith(".db") or nome.endswith(".json")):
            continue
        caminho = os.path.join(BACKUPS_DIR, nome)
        if not os.path.isfile(caminho):
            continue
        st = os.stat(caminho)
        arquivos.append({
            "arquivo": nome,
            "tamanho_bytes": st.st_size,
            "tamanho_mb": round(st.st_size / (1024 * 1024), 3),
            "modificado_em": datetime.fromtimestamp(st.st_mtime).isoformat(),
            "tipo": "diario" if "diario_auto" in nome else ("pre_restore" if "pre_restore" in nome else "manual"),
        })
    arquivos.sort(key=lambda x: x["modificado_em"], reverse=True)
    return arquivos[:limite]


def _limpar_backups_diarios_antigos(manter: int = 14) -> int:
    """Retém apenas os N backups diários automáticos mais recentes em ./backups/."""
    _garantir_pasta_backups()
    diarios = []
    for nome in os.listdir(BACKUPS_DIR):
        if nome.startswith("backup_diario_auto_") and (nome.endswith(".db") or nome.endswith(".json")):
            caminho = os.path.join(BACKUPS_DIR, nome)
            if os.path.isfile(caminho):
                diarios.append((os.path.getmtime(caminho), caminho))

    diarios.sort(key=lambda item: item[0], reverse=True)
    removidos = 0
    for _, caminho in diarios[manter:]:
        try:
            os.remove(caminho)
            removidos += 1
        except OSError as exc:
            log.warning("Falha ao remover backup antigo %s: %s", caminho, exc)
    return removidos


def obter_status_agendamento() -> Dict[str, Any]:
    """Retorna configuração atual do backup diário automático e últimos arquivos."""
    horario = obter_config("backup_auto_horario", "03:00") or "03:00"
    ativo_str = obter_config("backup_auto_ativo", "true") or "true"
    ultimo_auto = obter_config("backup_ultimo_auto", "")
    return {
        "ativo": ativo_str.strip().lower() in ("true", "1", "sim", "on"),
        "horario": horario.strip(),
        "ultimo_backup_auto": ultimo_auto or None,
        "retencao_dias": 14,
        "agendador_ativo": _scheduler_started,
        "backups_recentes": listar_backups_disponiveis(limite=15),
    }


def configurar_agendamento_backup(horario: str, ativo: bool, operador: str = "TI") -> Dict[str, Any]:
    """Valida e persiste a configuração de backup diário automático (HH:MM)."""
    horario_limpo = (horario or "").strip()
    try:
        partes = horario_limpo.split(":")
        if len(partes) != 2:
            raise ValueError
        hh, mm = int(partes[0]), int(partes[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
        horario_norm = f"{hh:02d}:{mm:02d}"
    except ValueError:
        raise ValueError("Horário inválido. Informe no formato HH:MM (ex: 03:00).")

    salvar_config("backup_auto_horario", horario_norm, "Horário diário do backup automático (HH:MM)")
    salvar_config("backup_auto_ativo", "true" if ativo else "false", "Ativa/desativa o backup diário automático")
    registrar_auditoria(
        usuario=operador,
        acao=f"Configurou backup automático diário: {'ATIVO' if ativo else 'INATIVO'} às {horario_norm}",
        origem="WEB",
    )
    return obter_status_agendamento()


def _loop_agendador_backup():
    """Worker daemon que verifica a cada 30s o horário configurado para backup diário."""
    global _ultimo_dia_executado
    while True:
        try:
            status = obter_status_agendamento()
            if status["ativo"]:
                agora = datetime.now()
                hoje_str = agora.strftime("%Y-%m-%d")
                hora_atual = agora.strftime("%H:%M")
                if hora_atual == status["horario"] and _ultimo_dia_executado != hoje_str:
                    _ultimo_dia_executado = hoje_str
                    info = criar_snapshot_backup(prefixo="diario_auto", operador="agendador_auto")
                    removidos = _limpar_backups_diarios_antigos(manter=14)
                    salvar_config("backup_ultimo_auto", info["criado_em"], "Timestamp do último backup automático")
                    registrar_auditoria(
                        usuario="sistema",
                        acao=f"Backup diário automático concluído: {info['arquivo']} ({removidos} antigo(s) removido(s))",
                        origem="WEB",
                    )
        except Exception as exc:
            log.error("Erro no agendador automático de backup: %s", exc)
        time.sleep(30)


def iniciar_agendador_backup() -> bool:
    """Inicia a thread daemon do agendador diário de backup de forma idempotente."""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return False
        t = threading.Thread(target=_loop_agendador_backup, name="BackupSchedulerThread", daemon=True)
        t.start()
        _scheduler_started = True
        log.info("Agendador automático de backups diários iniciado.")
        return True
