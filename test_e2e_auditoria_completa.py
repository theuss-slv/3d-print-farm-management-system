"""
Suíte Isolada de Auditoria Ponta a Ponta — Funcional, Segurança, Licenciamento e Performance
(test_e2e_auditoria_completa.py)

Executa integralmente sobre um banco SQLite temporário em sandbox (sem tocar em dados de produção)
e valida 4 grandes pilares do Sistema 3D Print Farm SaaS:
1. Movimentações Reais Ponta a Ponta (Onboarding Master, Balança/Tara, Ciclo Kanban completo + Cancelamento, Frota & Checklists).
2. Segurança & Fortaleza do Usuário Master (Lockdown de Onboarding, 15 falhas sem bloqueio vs admin comum bloqueado,
   indestrutibilidade, senha exclusiva do Master, XSS/CSRF e bloqueio anti-vazamento do Pacote Cliente).
3. Licenciamento Offline Ed25519 & Entitlements por Plano (TRIAL 3 impressoras -> 403 na 4ª, adulteração/Machine ID,
   upgrade STARTER/PRO/ENTERPRISE, carência 7 dias vs expirada -> 402 em novas requisições).
4. Benchmarks de Performance, Cache & Concorrência (50 chamadas obter_machine_id() < 1ms, SSE sem header hop-by-hop
   Connection, 20 requisições HTTP concorrentes via ThreadPoolExecutor com 0 erros 500 e 0 deadlocks).
"""

import os
import shutil
import statistics
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from unittest.mock import patch

# =====================================================================
# ISOLAMENTO TOTAL EM SANDBOX (NUNCA TOCA EM BANCO DE PRODUÇÃO)
# =====================================================================
_SANDBOX_DIR = tempfile.mkdtemp(prefix="e2e_auditoria_3dfarm_")
_SANDBOX_DB_PATH = os.path.join(_SANDBOX_DIR, "auditoria_e2e_isolada.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_SANDBOX_DB_PATH.replace(os.sep, '/')}"
os.environ["GEMINI_API_KEY"] = ""

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select

import build_executables as bld
from core.licensing import (
    assinar_chave_licenca,
    extrair_chave_publica_b64,
    invalidar_cache_licenca,
    obter_machine_id,
    obter_status_licenca,
    validar_chave_licenca,
    validar_e_salvar_licenca,
)
from database import (
    Admin,
    Auditoria,
    ChecklistMaquina,
    Impressora,
    MovimentacaoEstoque,
    Pedido,
    Produto,
    alterar_senha_admin,
    alterar_status_admin,
    autenticar_admin,
    criar_usuario_master_inicial,
    excluir_admin,
    existe_usuario_master,
    gerar_api_key,
    get_db,
    hash_senha,
    movimentar_estoque,
    registrar_checklist_maquina,
    salvar_config,
)
from servidor_web import app
from setup_db import executar_schema_sql, resetar_banco_de_dados, semear_dados_iniciais
from webhook_service import EVENTO_ESTOQUE_BAIXO, EVENTO_FILAMENTO_CRITICO


class TesteAuditoriaE2ECompleta(unittest.TestCase):
    """Auditoria ponta a ponta funcional, segurança, licenciamento Ed25519 e performance."""

    @classmethod
    def setUpClass(cls):
        resetar_banco_de_dados()
        executar_schema_sql()
        semear_dados_iniciais(is_reset=True)
        invalidar_cache_licenca()
        cls.client = app.test_client()

        # Gera chave Ed25519 efêmera em memória para toda a suíte de licenciamento
        cls.priv_key = Ed25519PrivateKey.generate()
        cls.pub_b64 = extrair_chave_publica_b64(cls.priv_key)
        cls.hw_id = obter_machine_id()

        # Métricas coletadas para relatório final
        cls.benchmarks = {}

    @classmethod
    def tearDownClass(cls):
        try:
            from database import engine
            engine.dispose()
        except Exception:
            pass
        shutil.rmtree(_SANDBOX_DIR, ignore_errors=True)

    # =====================================================================
    # 1. MOVIMENTAÇÕES REAIS PONTA A PONTA
    # =====================================================================
    def test_01_onboarding_master_e_login_inicial(self):
        """1.1 Boot limpo sem Master -> criar_usuario_master_inicial() -> login normal bem-sucedido"""
        self.assertFalse(existe_usuario_master())

        master = criar_usuario_master_inicial("master.auditoria", "AuditMaster@2026", origem="DESKTOP")
        self.assertTrue(master.is_master)
        self.assertTrue(master.ativo)
        self.assertTrue(existe_usuario_master())

        ok, adm, msg, code = autenticar_admin("master.auditoria", "AuditMaster@2026", origem="DESKTOP")
        self.assertTrue(ok, msg)
        self.assertEqual(code, 200)
        self.assertIsNotNone(adm)
        self.assertTrue(adm.is_master)

        # Login web /ti/login retorna 200 e csrf_token válido
        r_login = self.client.post("/ti/login", json={
            "usuario": "master.auditoria",
            "senha": "AuditMaster@2026",
        })
        self.assertEqual(r_login.status_code, 200)
        body = r_login.get_json()
        self.assertTrue(body.get("conta_master"))
        self.assertTrue(bool(body.get("csrf_token")))
        self.client.post("/ti/logout")

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_02_estoque_pesagem_tara_e_alertas_baixo_critico(self, _mock_ent):
        """1.2 Cadastro de filamento com tara, pesagem bruta -> líquido (peso_bruto - tara) e alerta de estoque baixo/crítico"""
        key_rw, _ = gerar_api_key("Chave E2E Estoque", escopo="read_write", criado_por="master.auditoria")
        headers = {"X-API-Key": key_rw}

        # Cadastra filamento novo com tara de carretel = 215g, estoque_minimo = 600g, estoque_critico = 250g
        r_prod = self.client.post("/api/v1/produtos", json={
            "codigo_interno": "E2E-FIL-01",
            "descricao": "Filamento PLA Silk Azul Cobalto 1.75mm",
            "categoria": "Filamentos",
            "material_tipo": "PLA",
            "cor": "Azul Cobalto",
            "unidade_medida": "G",
            "peso_carretel_vazio_g": 215.0,
            "estoque_atual": 1200.0,
            "estoque_minimo": 600.0,
            "estoque_critico": 250.0,
            "sensivel_umidade": False,
        }, headers=headers)
        self.assertEqual(r_prod.status_code, 201)
        prod_id = r_prod.get_json()["itens"][0]["id"]

        # 1) Pesagem bruta na balança: 700g bruto - 215g tara = 485g líquido (<= estoque_minimo 600g -> estoque.baixo)
        with patch("servidor_web.disparar_webhook") as mock_wh:
            r_mov_baixo = self.client.post(f"/api/v1/produtos/{prod_id}/movimentar", json={
                "tipo": "AJUSTE",
                "peso_bruto_g": 700.0,
                "operador": "Balanca Bancada 01",
                "motivo": "Conferência física turno 1",
            }, headers=headers)
            self.assertEqual(r_mov_baixo.status_code, 200)
            body_b = r_mov_baixo.get_json()
            self.assertAlmostEqual(body_b["saldo_posterior"], 485.0, places=2)
            eventos = [c[0][0] for c in mock_wh.call_args_list]
            self.assertIn(EVENTO_ESTOQUE_BAIXO, eventos)
            self.assertNotIn(EVENTO_FILAMENTO_CRITICO, eventos)

        # 2) Pesagem bruta em nível crítico: 400g bruto - 215g tara = 185g líquido (<= estoque_critico 250g -> filamento.critico)
        with patch("servidor_web.disparar_webhook") as mock_wh:
            r_mov_crit = self.client.post(f"/api/v1/produtos/{prod_id}/movimentar", json={
                "tipo": "AJUSTE",
                "peso_bruto_g": 400.0,
                "operador": "Balanca Bancada 01",
                "motivo": "Carretel no fim",
            }, headers=headers)
            self.assertEqual(r_mov_crit.status_code, 200)
            self.assertAlmostEqual(r_mov_crit.get_json()["saldo_posterior"], 185.0, places=2)
            eventos_c = [c[0][0] for c in mock_wh.call_args_list]
            self.assertIn(EVENTO_FILAMENTO_CRITICO, eventos_c)

        # 3) SAIDA por peso bruto: 315g bruto - 215g tara = 100g descontados -> saldo vai de 185g para 85g
        with get_db() as db:
            mov, saldo_pos = movimentar_estoque(
                db=db,
                produto_id=prod_id,
                tipo="SAIDA",
                quantidade=0.0,
                operador="Operador Balança",
                motivo="Consumo peça técnica",
                peso_bruto=315.0,
            )
            self.assertAlmostEqual(float(mov.quantidade), 100.0, places=2)
            self.assertAlmostEqual(saldo_pos, 85.0, places=2)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_03_ciclo_completo_kanban_e_estorno_cancelamento(self, _mock_ent):
        """1.3 Tablet POST /api/enviar_requisicao -> PENDENTE -> EM_PRODUCAO -> CONCLUIDO -> CANCELADO (estorno automático)"""
        key_rw, _ = gerar_api_key("Chave E2E Kanban", escopo="read_write", criado_por="master.auditoria")
        headers = {"X-API-Key": key_rw}

        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            saldo_inicial = float(prod.estoque_atual)

        # 1) Tablet envia requisição de 450g de 3D-001
        r_req = self.client.post("/api/enviar_requisicao", json={
            "setor": "Fazenda FDM (Impressão)",
            "equipamento": "Bambu Lab X1C #01",
            "itens": [
                {"codigo": "3D-001", "descricao": "Filamento PLA+ Preto", "quantidade": 450.0, "medida": "G"}
            ],
        })
        self.assertEqual(r_req.status_code, 200)
        pedido_id = r_req.get_json()["pedido_id"]

        with get_db() as db:
            ped = db.execute(select(Pedido).where(Pedido.id == pedido_id)).scalar_one()
            self.assertEqual(ped.status, "pendente")

        # 2) Transição PENDENTE -> EM_PRODUCAO (normalizado para em_separacao)
        r_prod_st = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", json={
            "status": "EM_PRODUCAO",
            "operador": "Operador Kanban 01",
        }, headers=headers)
        self.assertEqual(r_prod_st.status_code, 200)
        self.assertEqual(r_prod_st.get_json()["novo_status"], "em_separacao")

        # 3) Transição EM_PRODUCAO -> CONCLUIDO (normalizado para realizado) -> deduz 450g do estoque
        r_done = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", json={
            "status": "CONCLUIDO",
            "operador": "Operador Kanban 01",
        }, headers=headers)
        self.assertEqual(r_done.status_code, 200)
        self.assertEqual(r_done.get_json()["novo_status"], "realizado")

        with get_db() as db:
            prod_pos = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            self.assertAlmostEqual(float(prod_pos.estoque_atual), saldo_inicial - 450.0, places=2)

        # 4) Cancelamento (CANCELADO) de pedido já concluído deve restaurar automaticamente os 450g ao estoque
        r_cancel = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", json={
            "status": "CANCELADO",
            "operador": "Supervisor Estoque",
        }, headers=headers)
        self.assertEqual(r_cancel.status_code, 200)
        self.assertEqual(r_cancel.get_json()["novo_status"], "cancelado")

        with get_db() as db:
            prod_estornado = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            self.assertAlmostEqual(float(prod_estornado.estoque_atual), saldo_inicial, places=2)

            # Verifica que o ledger contém SAIDA e ENTRADA de estorno para este pedido
            movs = db.execute(
                select(MovimentacaoEstoque).where(MovimentacaoEstoque.pedido_id == pedido_id)
            ).scalars().all()
            tipos_mov = {m.tipo for m in movs}
            self.assertEqual(tipos_mov, {"SAIDA", "ENTRADA"})

            # Todos os registros de auditoria devem ter origem válida no conjunto ('DESKTOP', 'WEB', 'API')
            origens = {
                o for (o,) in db.execute(select(Auditoria.origem)).all()
            }
            self.assertTrue(origens.issubset({"DESKTOP", "WEB", "API"}), f"Origens inválidas: {origens}")
            self.assertIn("WEB", origens)
            self.assertIn("API", origens)
            self.assertIn("DESKTOP", origens)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_04_frota_impressoras_e_checkup_agregacao(self, _mock_ent):
        """1.4 Registro de frota, check-up diário/turno (checklist_maquinas) e agregação de status"""
        key_rw, _ = gerar_api_key("Chave E2E Frota", escopo="read_write", criado_por="master.auditoria")
        headers = {"X-API-Key": key_rw}

        with get_db() as db:
            imps = db.execute(select(Impressora).where(Impressora.ativo == True).order_by(Impressora.id)).scalars().all()
            self.assertGreaterEqual(len(imps), 3)
            imp1, imp2, imp3 = imps[0], imps[1], imps[2]

        # Check-up 1: Aprovada -> disponivel
        c1 = registrar_checklist_maquina(
            impressora_id=imp1.id,
            operador="Tec Turno 1",
            momento="pre_impressao",
            nivel_filamento="suficiente",
            temperatura_ok=True,
            nivelamento_ok=True,
            estado_geral="aprovada",
            origem="DESKTOP",
        )
        self.assertEqual(c1["status_operacional"], "disponivel")

        # Check-up 2: Problema de temperatura -> rebaixamento automático para 'atencao' / 'alerta'
        c2 = registrar_checklist_maquina(
            impressora_id=imp2.id,
            operador="Tec Turno 2",
            momento="troca_turno",
            nivel_filamento="acabando",
            temperatura_ok=False,
            estado_geral="aprovada",
            origem="WEB",
        )
        self.assertEqual(c2["estado_geral"], "atencao")
        self.assertEqual(c2["status_operacional"], "alerta")

        # Check-up 3: Reprovada -> manutencao
        c3 = registrar_checklist_maquina(
            impressora_id=imp3.id,
            operador="Tec Manutencao",
            momento="pos_manutencao",
            extrusora_bico_ok=False,
            estado_geral="reprovada",
            origem="WEB",
        )
        self.assertEqual(c3["status_operacional"], "manutencao")

        # Verifica agregação de status via GET /api/v1/metricas
        r_met = self.client.get("/api/v1/metricas", headers=headers)
        self.assertEqual(r_met.status_code, 200)
        frota = r_met.get_json()["frota_impressoras"]
        self.assertGreaterEqual(frota["por_status"].get("disponivel", 0), 1)
        self.assertGreaterEqual(frota["por_status"].get("alerta", 0), 1)
        self.assertGreaterEqual(frota["por_status"].get("manutencao", 0), 1)
        self.assertGreaterEqual(frota["filamento_acabando_ou_vazio"], 1)

        with get_db() as db:
            total_chk = len(db.execute(select(ChecklistMaquina)).scalars().all())
            self.assertGreaterEqual(total_chk, 3)

    # =====================================================================
    # 2. SEGURANÇA & FORTALEZA DO USUÁRIO MASTER
    # =====================================================================
    def test_05_lockdown_onboarding_e_fortaleza_master(self):
        """2.1 & 2.2 Lockdown onboarding, 15 falhas sem lockout no Master vs lockout no admin comum, indestrutibilidade e senha exclusiva"""
        # 1) Segunda chamada ao onboarding falha (PermissionError e HTTP 403)
        with self.assertRaises(PermissionError):
            criar_usuario_master_inicial("invasor.master", "Invasor@2026")
        r_setup_2 = self.client.post("/api/ti/setup-master", json={
            "usuario": "invasor.master",
            "senha": "Invasor@2026",
        })
        self.assertEqual(r_setup_2.status_code, 403)

        # 2) Cria admin comum para comparação
        with get_db() as db:
            db.add(Admin(
                usuario="admin.comum",
                senha_hash=hash_senha("ComumPass@2026"),
                conta_master=False,
                bloqueado=False,
                tentativas=0,
            ))

        # 3) 10 falhas consecutivas na conta Master no mesmo IP ativam rate limit temporário (429) na 11ª (REQ-005/A1),
        #    mas a conta Master permanece IMUNE a bloqueio permanente no banco (bloqueado=False) e loga de outro IP (200)
        env_ip = {"REMOTE_ADDR": "10.99.88.77"}
        for i in range(10):
            r_fail = self.client.post("/ti/login", json={
                "usuario": "master.auditoria",
                "senha": f"SenhaErrada#{i}",
            }, environ_base=env_ip)
            self.assertEqual(r_fail.status_code, 401, f"Master falhou antes do limite na tentativa {i + 1}: {r_fail.status_code}")

        r_rate = self.client.post("/ti/login", json={
            "usuario": "master.auditoria",
            "senha": "SenhaErrada#11",
        }, environ_base=env_ip)
        self.assertEqual(r_rate.status_code, 429)

        # Login imediato com a senha correta do Master a partir de outro IP DEVE funcionar (200)
        r_ok = self.client.post("/ti/login", json={
            "usuario": "master.auditoria",
            "senha": "AuditMaster@2026",
        }, environ_base={"REMOTE_ADDR": "10.99.88.79"})
        self.assertEqual(r_ok.status_code, 200)
        self.client.post("/ti/logout")

        # 4) Admin comum DEVE bloquear após 3 tentativas incorretas (403)
        env_ip_comum = {"REMOTE_ADDR": "10.99.88.78"}
        for idx in range(3):
            r_c = self.client.post("/ti/login", json={
                "usuario": "admin.comum",
                "senha": f"ErradaComum#{idx}",
            }, environ_base=env_ip_comum)
            if idx < 2:
                self.assertEqual(r_c.status_code, 401)
            else:
                self.assertEqual(r_c.status_code, 403)

        # Mesmo com senha correta, admin comum bloqueado continua rejeitado (403)
        r_c_bloqueado = self.client.post("/ti/login", json={
            "usuario": "admin.comum",
            "senha": "ComumPass@2026",
        }, environ_base=env_ip_comum)
        self.assertEqual(r_c_bloqueado.status_code, 403)

        # 5) Indestrutibilidade: excluir ou desativar o Master lança PermissionError
        with self.assertRaises(PermissionError):
            excluir_admin("master.auditoria", usuario_executor="admin.comum")
        with self.assertRaises(PermissionError):
            alterar_status_admin("master.auditoria", ativo=False, usuario_executor="admin.comum")

        # 6) Senha exclusiva: outro admin tentando trocar senha do Master -> PermissionError; próprio Master -> sucesso
        with self.assertRaises(PermissionError):
            alterar_senha_admin("master.auditoria", "HackPass@2026", usuario_executor="admin.comum")

        alterar_senha_admin("master.auditoria", "AuditMasterNova@2026", usuario_executor="master.auditoria")
        ok_nova, _, _, code_nova = autenticar_admin("master.auditoria", "AuditMasterNova@2026")
        self.assertTrue(ok_nova)
        self.assertEqual(code_nova, 200)

    def test_06_hardening_web_xss_csrf_e_pacote_cliente(self):
        """2.3 XSS em campos de requisição/impressora, rejeição CSRF (403) em /api/ti/* e validar_pacote_cliente_limpo()"""
        xss_payload = "<script>alert(1)</script>"

        # 1) Submete requisição com payload XSS no equipamento
        r_xss = self.client.post("/api/enviar_requisicao", json={
            "setor": "Fazenda FDM (Impressão)",
            "equipamento": xss_payload,
            "itens": [{"codigo": "3D-001", "quantidade": 10.0, "medida": "G"}],
        })
        self.assertEqual(r_xss.status_code, 200)
        self.assertEqual(r_xss.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r_xss.headers.get("X-Frame-Options"), "SAMEORIGIN")

        # Template Tablet deve conter escapeHtml() protegendo renderização dinâmica
        html_tablet = self.client.get("/").data.decode("utf-8")
        self.assertIn("function escapeHtml(", html_tablet)

        # 2) Login no Portal /ti e teste de CSRF em endpoints mutantes (/api/ti/backup/agendamento e /api/ti/licenca)
        r_login = self.client.post("/ti/login", json={
            "usuario": "master.auditoria",
            "senha": "AuditMasterNova@2026",
        })
        self.assertEqual(r_login.status_code, 200)
        csrf_token = r_login.get_json()["csrf_token"]

        # Sem X-CSRF-Token -> HTTP 403
        r_no_csrf = self.client.post("/api/ti/backup/agendamento", json={"horario": "02:30", "ativo": True})
        self.assertEqual(r_no_csrf.status_code, 403)

        # Com X-CSRF-Token inválido -> HTTP 403
        r_bad_csrf = self.client.post(
            "/api/ti/backup/agendamento",
            json={"horario": "02:30", "ativo": True},
            headers={"X-CSRF-Token": "token-invalido-forjado"},
        )
        self.assertEqual(r_bad_csrf.status_code, 403)

        # Com X-CSRF-Token válido -> HTTP 200
        r_ok_csrf = self.client.post(
            "/api/ti/backup/agendamento",
            json={"horario": "02:30", "ativo": True},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(r_ok_csrf.status_code, 200)

        # Página /ti HTML não deve conter payload XSS cru sem escape
        html_ti = self.client.get("/ti").data.decode("utf-8")
        self.assertNotIn(xss_payload, html_ti)
        self.client.post("/ti/logout")

        # 3) Anti-vazamento em validar_pacote_cliente_limpo()
        tmp_pkg = tempfile.mkdtemp(prefix="e2e_pkg_clean_")
        try:
            os.makedirs(os.path.join(tmp_pkg, "ServidorEstoque"), exist_ok=True)
            os.makedirs(os.path.join(tmp_pkg, "PainelKanban"), exist_ok=True)
            for arq in ("AssistenteInstalacao.exe", "AtualizadorEstoque.exe", ".env.example"):
                with open(os.path.join(tmp_pkg, arq), "wb") as f:
                    f.write(b"BIN")
            self.assertTrue(bld.validar_pacote_cliente_limpo(tmp_pkg))

            for nome_proibido, eh_dir in [
                (".env", False),
                ("private_license_key.pem", False),
                ("_fornecedor_privado", True),
            ]:
                alvo = os.path.join(tmp_pkg, nome_proibido)
                if eh_dir:
                    os.makedirs(alvo, exist_ok=True)
                else:
                    with open(alvo, "w", encoding="utf-8") as f:
                        f.write("SEGREDO")
                with self.assertRaises(RuntimeError):
                    bld.validar_pacote_cliente_limpo(tmp_pkg)
                if eh_dir:
                    shutil.rmtree(alvo)
                else:
                    os.remove(alvo)
        finally:
            shutil.rmtree(tmp_pkg, ignore_errors=True)

    # =====================================================================
    # 3. LICENCIAMENTO OFFLINE ED25519 & ENTITLEMENTS POR PLANO
    # =====================================================================
    def test_07_licenciamento_ed25519_planos_carencia_e_expirada(self):
        """3.1 TRIAL bloqueando 4ª impressora (403), assinatura adulterada/Machine ID, STARTER/PRO/SCALE/ENTERPRISE, carência 7d vs expirada (402)"""
        key_rw, _ = gerar_api_key("Chave E2E Licenca", escopo="read_write", criado_por="master.auditoria")
        headers = {"X-API-Key": key_rw}

        r_login_ti = self.client.post("/ti/login", json={
            "usuario": "master.auditoria",
            "senha": "AuditMasterNova@2026",
        })
        self.assertEqual(r_login_ti.status_code, 200)
        ti_headers = {"X-CSRF-Token": r_login_ti.get_json()["csrf_token"]}

        # Garante exatamente 3 impressoras ativas no início do teste de TRIAL (seed possui 4)
        with get_db() as db:
            imps_ativas = db.execute(
                select(Impressora).where(Impressora.ativo == True).order_by(Impressora.id)
            ).scalars().all()
            for extra in imps_ativas[3:]:
                extra.ativo = False
        salvar_config("licenca_chave", "")
        salvar_config("trial_iniciado_em", date.today().isoformat())
        invalidar_cache_licenca()

        with patch("core.licensing.PUBLIC_KEY_B64", self.pub_b64):
            # 1) TRIAL (14 dias, max_impressoras=3): tentativa de cadastrar 4ª impressora DEVE retornar HTTP 403
            st_trial = obter_status_licenca(forcar_atualizacao=True)
            self.assertEqual(st_trial["status"], "trial")
            self.assertEqual(st_trial["plano"], "TRIAL")
            self.assertEqual(st_trial["max_impressoras"], 3)

            r_4th_trial = self.client.post("/api/ti/impressoras", json={
                "codigo": "E2E-IMP-04",
                "nome": "Impressora 4 Bloqueada no Trial",
                "tecnologia": "FDM",
            }, headers=ti_headers)
            self.assertEqual(r_4th_trial.status_code, 403)

            # 2) Rejeição de assinatura adulterada e Machine ID incompatível
            validade_futura = (date.today() + timedelta(days=90)).isoformat()
            chave_starter = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "STARTER",
                "expira_em": validade_futura,
                "machine_id": self.hw_id,
            }, self.priv_key)
            chave_adulterada = chave_starter[:-5] + ("ZZZZZ" if not chave_starter.endswith("ZZZZZ") else "AAAAA")
            chave_outro_hw = assinar_chave_licenca({
                "cliente": "Fabrica Outro Servidor",
                "plano": "PRO",
                "expira_em": validade_futura,
                "machine_id": "HW-DEAD-BEEF",
            }, self.priv_key)

            with self.assertRaises(ValueError):
                validar_chave_licenca(chave_adulterada)
            with self.assertRaises(ValueError):
                validar_chave_licenca(chave_outro_hw)

            # 3) Upgrade imediato TRIAL -> STARTER (máx 5 impressoras, sem API externa)
            st_starter = validar_e_salvar_licenca(chave_starter, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_starter["plano"], "STARTER")
            self.assertEqual(st_starter["max_impressoras"], 5)
            self.assertFalse(st_starter["ia_padroes"])
            self.assertFalse(st_starter["api_externa"])
            self.assertEqual(self.client.get("/api/v1/produtos", headers=headers).status_code, 403)

            # 4ª e 5ª impressoras passam (201), mas 6ª bloqueia (403)
            for idx in (4, 5):
                r_add = self.client.post("/api/ti/impressoras", json={
                    "codigo": f"E2E-IMP-0{idx}",
                    "nome": f"Impressora Starter #{idx}",
                    "tecnologia": "FDM",
                }, headers=ti_headers)
                self.assertEqual(r_add.status_code, 201)

            r_6th_starter = self.client.post("/api/ti/impressoras", json={
                "codigo": "E2E-IMP-06",
                "nome": "Impressora 6 Bloqueada no Starter",
                "tecnologia": "FDM",
            }, headers=ti_headers)
            self.assertEqual(r_6th_starter.status_code, 403)

            # 4) Upgrade imediato STARTER -> PRO (até 15 impressoras + IA turnos/horários ativa)
            chave_pro = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "PRO",
                "expira_em": validade_futura,
                "machine_id": self.hw_id,
            }, self.priv_key)
            st_pro = validar_e_salvar_licenca(chave_pro, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_pro["plano"], "PRO")
            self.assertEqual(st_pro["max_impressoras"], 15)
            self.assertTrue(st_pro["ia_padroes"])
            self.assertFalse(st_pro["api_externa"])

            r_6th_pro = self.client.post("/api/ti/impressoras", json={
                "codigo": "E2E-IMP-06",
                "nome": "Impressora 6 Liberada no Pro",
                "tecnologia": "FDM",
            }, headers=ti_headers)
            self.assertEqual(r_6th_pro.status_code, 201)

            # 4.5) Upgrade imediato PRO -> SCALE (até 35 impressoras + IA ativa, sem API externa)
            chave_scale = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "SCALE",
                "expira_em": validade_futura,
                "machine_id": self.hw_id,
            }, self.priv_key)
            st_scale = validar_e_salvar_licenca(chave_scale, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_scale["plano"], "SCALE")
            self.assertEqual(st_scale["max_impressoras"], 35)
            self.assertEqual(st_scale["limite_impressoras_texto"], "Até 35 impressoras")
            self.assertTrue(st_scale["analise_ia"])
            self.assertFalse(st_scale["api_externa"])
            self.assertEqual(self.client.get("/api/v1/produtos", headers=headers).status_code, 403)

            # 5) Upgrade imediato SCALE -> ENTERPRISE (API Externa X-API-Key + Webhooks habilitados + ilimitado)
            chave_ent = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "ENTERPRISE",
                "expira_em": validade_futura,
                "machine_id": self.hw_id,
            }, self.priv_key)
            st_ent = validar_e_salvar_licenca(chave_ent, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_ent["plano"], "ENTERPRISE")
            self.assertIsNone(st_ent["max_impressoras"])
            self.assertTrue(st_ent["ia_padroes"])
            self.assertTrue(st_ent["api_externa"])
            self.assertTrue(st_ent["webhooks"])
            self.assertEqual(self.client.get("/api/v1/produtos", headers=headers).status_code, 200)

            # 6) Período de carência de 7 dias (venceu há 3 dias -> status='carencia', bloqueado=False -> requisições ainda passam 200)
            chave_carencia = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "PRO",
                "expira_em": (date.today() - timedelta(days=3)).isoformat(),
                "machine_id": self.hw_id,
            }, self.priv_key)
            st_car = validar_e_salvar_licenca(chave_carencia, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_car["status"], "carencia")
            self.assertFalse(st_car["bloqueado"])

            r_req_car = self.client.post("/api/enviar_requisicao", json={
                "setor": "Fazenda FDM (Impressão)",
                "itens": [{"codigo": "3D-001", "quantidade": 5.0, "medida": "G"}],
            })
            self.assertEqual(r_req_car.status_code, 200)

            # 7) Licença expirada além dos 7 dias de carência (venceu há 10 dias -> status='expirada', bloqueado=True -> 402 em novas requisições)
            chave_expirada = assinar_chave_licenca({
                "cliente": "Fabrica E2E Ltda",
                "plano": "PRO",
                "expira_em": (date.today() - timedelta(days=10)).isoformat(),
                "machine_id": self.hw_id,
            }, self.priv_key)
            st_exp = validar_e_salvar_licenca(chave_expirada, operador="master.auditoria", origem="DESKTOP")
            self.assertEqual(st_exp["status"], "expirada")
            self.assertTrue(st_exp["bloqueado"])

            r_req_exp = self.client.post("/api/enviar_requisicao", json={
                "setor": "Fazenda FDM (Impressão)",
                "itens": [{"codigo": "3D-001", "quantidade": 5.0, "medida": "G"}],
            })
            self.assertEqual(r_req_exp.status_code, 402)

            # Restaura licença ENTERPRISE ativa para os testes de benchmark concorrente
            validar_e_salvar_licenca(chave_ent, operador="master.auditoria", origem="DESKTOP")
            self.client.post("/ti/logout")

    # =====================================================================
    # 4. BENCHMARKS DE PERFORMANCE, CACHE & CONCORRÊNCIA
    # =====================================================================
    def test_08_benchmark_cache_hardware_e_headers_sse_waitress(self):
        """4.1 50 chamadas obter_machine_id() com média < 1ms + 4.2 GET /api/eventos/stream sem Connection hop-by-hop"""
        # Warmup inicial (garante cache populado)
        primeiro_id = obter_machine_id()

        t0 = time.perf_counter()
        for _ in range(50):
            hw = obter_machine_id()
            self.assertEqual(hw, primeiro_id)
        total_ms = (time.perf_counter() - t0) * 1000.0
        media_ms = total_ms / 50.0
        self.benchmarks["machine_id_50_total_ms"] = round(total_ms, 4)
        self.benchmarks["machine_id_avg_ms"] = round(media_ms, 5)
        self.assertLess(media_ms, 1.0, f"Cache de obter_machine_id() lento: média {media_ms:.4f} ms")

        # SSE compatível com PEP 3333 / Waitress (200 OK, text/event-stream, SEM header Connection)
        r_sse = self.client.get("/api/eventos/stream?max_events=0&keepalive=0.2")
        self.assertEqual(r_sse.status_code, 200)
        self.assertIn("text/event-stream", r_sse.content_type)
        headers_lower = {k.lower() for k in r_sse.headers.keys()}
        self.assertNotIn("connection", headers_lower)
        self.assertNotIn("keep-alive", headers_lower)
        self.assertNotIn("transfer-encoding", headers_lower)
        self.assertIn(": connected", r_sse.data.decode("utf-8"))

    def test_09_estresse_concorrente_20_requisicoes_pool_db(self):
        """4.3 20 requisições HTTP concorrentes (health, produtos, requisições) via ThreadPoolExecutor: 0 erros 500 e 0 deadlocks"""
        with patch("core.licensing.PUBLIC_KEY_B64", self.pub_b64):
            def _executar_req(idx: int):
                cli = app.test_client()
                t_ini = time.perf_counter()
                if idx % 3 == 0:
                    resp = cli.get("/api/v1/health")
                    rota = "GET /api/v1/health"
                elif idx % 3 == 1:
                    resp = cli.get("/api/produtos")
                    rota = "GET /api/produtos"
                else:
                    resp = cli.post("/api/enviar_requisicao", json={
                        "setor": "Fazenda FDM (Impressão)",
                        "equipamento": f"Stress-Printer-{idx}",
                        "itens": [{"codigo": "3D-001", "quantidade": 2.0, "medida": "G"}],
                    })
                    rota = "POST /api/enviar_requisicao"
                lat_ms = (time.perf_counter() - t_ini) * 1000.0
                return idx, rota, resp.status_code, lat_ms

            resultados = []
            with ThreadPoolExecutor(max_workers=20) as pool:
                futs = [pool.submit(_executar_req, i) for i in range(20)]
                for f in as_completed(futs):
                    resultados.append(f.result())

            self.assertEqual(len(resultados), 20)
            erros_500 = [r for r in resultados if r[2] >= 500]
            nao_200 = [r for r in resultados if r[2] != 200]
            latencias = [r[3] for r in resultados]

            self.benchmarks["concorrencia_total_reqs"] = len(resultados)
            self.benchmarks["concorrencia_erros_500"] = len(erros_500)
            self.benchmarks["concorrencia_avg_ms"] = round(statistics.mean(latencias), 2)
            self.benchmarks["concorrencia_max_ms"] = round(max(latencias), 2)

            print(
                f"\n[BENCHMARK E2E] obter_machine_id (50x): media={self.benchmarks.get('machine_id_avg_ms')} ms | "
                f"20 reqs concorrentes: media={self.benchmarks['concorrencia_avg_ms']} ms, "
                f"max={self.benchmarks['concorrencia_max_ms']} ms, erros_500={len(erros_500)}"
            )

            self.assertEqual(len(erros_500), 0, f"Erros 500 sob concorrência: {erros_500}")
            self.assertEqual(len(nao_200), 0, f"Respostas inesperadas sob concorrência: {nao_200}")


if __name__ == "__main__":
    unittest.main()
