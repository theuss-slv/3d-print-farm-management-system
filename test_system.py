"""
Suíte de Testes Automatizados - 3D Print Farm SaaS (Gestão de Insumos 3D)
Valida modelos ORM, reset do banco, tara de carretéis em balança, onboarding e autoproteção do Master,
alertas de filamento crítico (webhooks), rastreamento de equipamentos/impressoras e API RESTful v1.
"""

import os
import unittest
from unittest.mock import patch
from datetime import time as dtime

# Configura banco de dados SQLite em memória e bloqueia API externa paga (Gemini) em testes isolados
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["GEMINI_API_KEY"] = ""

from sqlalchemy import select
from database import (
    Base, engine, get_db, testar_conexao_db,
    hash_senha, verificar_senha, obter_turno_atual,
    movimentar_estoque, validar_protecao_master, gerar_api_key, validar_api_key,
    existe_usuario_master, criar_usuario_master_inicial, autenticar_admin,
    excluir_admin, alterar_status_admin, alterar_senha_admin,
    Produto, Setor, Turno, Admin, ApiKey, Pedido, ItemPedido, MovimentacaoEstoque,
    Configuracao, Auditoria, registrar_auditoria,
    criar_webhook, listar_webhooks, alternar_status_webhook, excluir_webhook
)
from setup_db import resetar_banco_de_dados, executar_schema_sql, semear_dados_iniciais
from servidor_web import app
from webhook_service import (
    calcular_assinatura, disparar_webhook,
    EVENTO_PEDIDO_CRIADO, EVENTO_ESTOQUE_BAIXO, EVENTO_FILAMENTO_CRITICO, EVENTOS_DISPONIVEIS
)


class TesteSistemaFazenda3D(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        resetar_banco_de_dados()
        executar_schema_sql()
        semear_dados_iniciais(is_reset=True)
        cls.client = app.test_client()

    def test_01_conexao_e_seed_3d(self):
        """Valida conexão, carga inicial sem Master hardcoded e onboarding urgente (/api/ti/setup-master)"""
        ok, msg = testar_conexao_db()
        self.assertTrue(ok)
        self.assertIn("bem-sucedida", msg)

        with get_db() as db:
            setores = db.execute(select(Setor)).scalars().all()
            self.assertEqual(len(setores), 5)
            nomes_setores = {s.nome for s in setores}
            self.assertIn("Fazenda FDM (Impressão)", nomes_setores)
            self.assertIn("Laboratório Resina (SLA/DLP)", nomes_setores)

            produtos = db.execute(select(Produto)).scalars().all()
            self.assertEqual(len(produtos), 12)
            pla = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            self.assertEqual(pla.material_tipo, "PLA")
            self.assertEqual(pla.cor, "Preto")
            self.assertEqual(pla.unidade_medida, "G")
            self.assertEqual(float(pla.peso_carretel_vazio_g), 200.0)
            self.assertEqual(float(pla.estoque_critico), 300.0)

            petg = db.execute(select(Produto).where(Produto.codigo_interno == "3D-003")).scalar_one()
            self.assertTrue(petg.sensivel_umidade)

            # Nenhum Master hardcoded criado automaticamente
            admins = db.execute(select(Admin)).scalars().all()
            self.assertEqual(len(admins), 0)

            cfg_emp = db.execute(select(Configuracao).where(Configuracao.chave == "empresa_nome")).scalar_one()
            self.assertEqual(cfg_emp.valor, "3D Print Farm SaaS - Gestão de Insumos")

        # 1. Antes do onboarding: existe_usuario_master() == False e /ti/login exibe formulário urgente
        self.assertFalse(existe_usuario_master())
        r_login_boot = self.client.get("/ti/login")
        self.assertEqual(r_login_boot.status_code, 200)
        html_boot = r_login_boot.data.decode("utf-8")
        self.assertIn("CONFIGURAÇÃO INICIAL URGENTE", html_boot)
        self.assertIn("setup-master-form", html_boot)

        # 2. Cria o Usuário Master inicial via POST /api/ti/setup-master
        r_setup = self.client.post("/api/ti/setup-master", json={
            "usuario": "Admin.Raiz",
            "senha": "MasterRoot@2026",
            "confirmar_senha": "MasterRoot@2026",
        })
        self.assertEqual(r_setup.status_code, 201)
        self.assertEqual(r_setup.get_json()["usuario"], "admin.raiz")
        self.assertTrue(existe_usuario_master())

        # 3. Segunda tentativa via função de domínio ou endpoint web deve ser rejeitada (PermissionError / 403)
        with self.assertRaises(PermissionError):
            criar_usuario_master_inicial("outro.master", "OutraSenha@2026")
        r_setup_dup = self.client.post("/api/ti/setup-master", json={
            "usuario": "outro.master",
            "senha": "OutraSenha@2026",
        })
        self.assertEqual(r_setup_dup.status_code, 403)

    def test_02_hash_e_protecao_master(self):
        """Valida PBKDF2, imunidade a bloqueio do Master (10+ falhas), proteção contra exclusão/desativação e senha exclusiva"""
        senha_teste = "PrintFarm@2026!"
        hash_gerado = hash_senha(senha_teste)
        self.assertTrue(hash_gerado.startswith("pbkdf2$"))
        self.assertTrue(verificar_senha(senha_teste, hash_gerado))
        self.assertFalse(verificar_senha("SenhaIncorreta", hash_gerado))

        # Proteção dinâmica da conta Master cadastrada (admin.raiz)
        with self.assertRaises(PermissionError):
            validar_protecao_master("admin.raiz", "excluir")
        with self.assertRaises(PermissionError):
            validar_protecao_master("ADMIN.RAIZ", "desativar")
        # Outro usuário não-master não lança erro
        validar_protecao_master("operador.fdm", "excluir")

        # 1. Zero lockout permanente no banco + rate limit temporário por IP (REQ-005/A1):
        #    10 tentativas erradas no mesmo IP -> 11ª retorna 429, mas a conta Master NÃO bloqueia no banco
        #    e autentica normalmente (HTTP 200) de outro IP.
        ip_master_test = {"REMOTE_ADDR": "10.55.44.33"}
        for _ in range(10):
            r_err = self.client.post(
                "/ti/login",
                json={"usuario": "admin.raiz", "senha": "SenhaErradaQualquer"},
                environ_base=ip_master_test,
            )
            self.assertEqual(r_err.status_code, 401)

        r_429_master = self.client.post(
            "/ti/login",
            json={"usuario": "admin.raiz", "senha": "SenhaErradaQualquer"},
            environ_base=ip_master_test,
        )
        self.assertEqual(r_429_master.status_code, 429)

        # De outro IP, o Master autentica normalmente (HTTP 200) porque não houve lockout permanente no DB
        r_ok = self.client.post(
            "/ti/login",
            json={"usuario": "admin.raiz", "senha": "MasterRoot@2026"},
            environ_base={"REMOTE_ADDR": "10.55.44.34"},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.get_json()["conta_master"])
        self.client.post("/ti/logout")

        # 2. Excluir ou desativar o Usuário Master lança PermissionError
        with self.assertRaises(PermissionError):
            excluir_admin("admin.raiz", usuario_executor="outro.admin")
        with self.assertRaises(PermissionError):
            alterar_status_admin("admin.raiz", ativo=False, usuario_executor="outro.admin")

        # 3. Troca de senha do Master: bloqueada para outro admin, permitida apenas pelo próprio Master
        with get_db() as db:
            db.add(Admin(
                usuario="gerente.secundario",
                senha_hash=hash_senha("GerentePass@2026"),
                conta_master=False,
                trocar_senha=False,
            ))

        with self.assertRaises(PermissionError):
            alterar_senha_admin("admin.raiz", "TentativaInvasao@2026", usuario_executor="gerente.secundario")

        alterar_senha_admin("admin.raiz", "MasterNova@2026", usuario_executor="admin.raiz")
        ok_nova, adm_nova, _, _ = autenticar_admin("admin.raiz", "MasterNova@2026")
        self.assertTrue(ok_nova)
        self.assertIsNotNone(adm_nova)
        self.assertTrue(adm_nova.is_master)

        # Remove admin secundário auxiliar para manter estado limpo
        self.assertTrue(excluir_admin("gerente.secundario", usuario_executor="admin.raiz"))

    def test_03_resolucao_dinamica_turnos(self):
        """Valida resolução dinâmica de turnos 24/7 configurados no banco"""
        turno_nome, data_ref, turno_id = obter_turno_atual()
        self.assertIn(turno_nome, ["Turno 1 - Matutino", "Turno 2 - Vespertino", "Turno 3 - Noturno"])
        self.assertIsNotNone(data_ref)

    def test_04_ledger_e_pesagem_tara_balanca(self):
        """Valida ledger imutável e cálculo automático de peso líquido descontando tara do carretel"""
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            saldo_inicial = float(prod.estoque_atual)

            # Entrada padrão (+500g)
            _, saldo_pos_ent = movimentar_estoque(
                db=db,
                produto_id=prod.id,
                tipo="ENTRADA",
                quantidade=500.0,
                operador="teste.admin",
                motivo="Entrada novo carretel"
            )
            self.assertEqual(saldo_pos_ent, saldo_inicial + 500.0)

            # Ajuste por pesagem em balança (peso bruto = 850g, tara = 200g -> líquido = 650g)
            mov_tara, saldo_liquido = movimentar_estoque(
                db=db,
                produto_id=prod.id,
                tipo="AJUSTE",
                quantidade=0.0,
                operador="teste.balanca",
                motivo="Conferência bancada",
                peso_bruto=850.0
            )
            self.assertEqual(saldo_liquido, 650.0)
            self.assertIn("Tara=200g", mov_tara.motivo)
            self.assertIn("Líq=650g", mov_tara.motivo)

            # Edge case: peso bruto menor que tara não pode negativar -> 0g
            _, saldo_zero = movimentar_estoque(
                db=db,
                produto_id=prod.id,
                tipo="AJUSTE",
                quantidade=0.0,
                operador="teste.balanca",
                motivo="Carretel vazio",
                peso_bruto=180.0
            )
            self.assertEqual(saldo_zero, 0.0)

            # Restaura saldo para demais testes
            movimentar_estoque(db=db, produto_id=prod.id, tipo="AJUSTE", quantidade=3500.0, operador="teste.admin", motivo="Restore")

            ledger_entries = db.execute(
                select(MovimentacaoEstoque).where(MovimentacaoEstoque.produto_id == prod.id)
            ).scalars().all()
            self.assertGreaterEqual(len(ledger_entries), 4)

    def test_05_geracao_e_validacao_api_key(self):
        """Valida ciclo de vida de chaves de API com hash SHA-256"""
        raw_key, _ = gerar_api_key("Chave Teste 3D", escopo="read_write", criado_por="teste")
        self.assertTrue(raw_key.startswith("sk_live_"))

        valido, chave_validada, _ = validar_api_key(raw_key, escopo_necessario="read")
        self.assertTrue(valido)
        self.assertEqual(chave_validada.nome, "Chave Teste 3D")

        invalido, _, _ = validar_api_key("sk_live_falsa1234567890", escopo_necessario="read")
        self.assertFalse(invalido)

    def test_06_api_health_e_swagger_docs(self):
        """Valida health check, versão APP_VERSION, Swagger UI (/api/docs) e OpenAPI (/apispec_1.json)"""
        from config import APP_VERSION

        resp_health = self.client.get("/api/v1/health")
        self.assertEqual(resp_health.status_code, 200)
        health_json = resp_health.get_json()
        self.assertEqual(health_json["status"], "healthy")
        self.assertEqual(health_json["version"], APP_VERSION)

        resp_docs = self.client.get("/api/docs")
        self.assertEqual(resp_docs.status_code, 200)

        resp_spec = self.client.get("/apispec_1.json")
        self.assertEqual(resp_spec.status_code, 200)
        spec_json = resp_spec.get_json()
        self.assertIn("paths", spec_json)
        self.assertEqual(spec_json["info"]["version"], APP_VERSION)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_07_api_produtos_3d_e_autenticacao(self, _mock_ent):
        """Valida CRUD de produtos 3D via API, filtros e autenticação X-API-Key / Bearer"""
        # Sem chave -> 401
        self.assertEqual(self.client.get("/api/v1/produtos").status_code, 401)

        key_read, _ = gerar_api_key("Chave Read", escopo="read", criado_por="teste")
        key_rw, _ = gerar_api_key("Chave RW", escopo="read_write", criado_por="teste")

        # Bearer token com escopo read
        resp_list = self.client.get("/api/v1/produtos?material_tipo=PLA", headers={"Authorization": f"Bearer {key_read}"})
        self.assertEqual(resp_list.status_code, 200)
        prods = resp_list.get_json()
        self.assertGreaterEqual(len(prods), 2)
        self.assertTrue(all(p["material_tipo"] == "PLA" for p in prods))

        # Escrita com chave 'read' -> 403
        novo_payload = {
            "codigo_interno": "3D-999",
            "descricao": "Filamento Nylon PA12 Carbon 1.75mm",
            "categoria": "Filamentos",
            "material_tipo": "Nylon",
            "cor": "Preto Fosco",
            "unidade_medida": "G",
            "peso_carretel_vazio_g": 230.0,
            "estoque_atual": 1200.0,
            "estoque_minimo": 500.0,
            "estoque_critico": 200.0,
            "sensivel_umidade": True
        }
        self.assertEqual(self.client.post("/api/v1/produtos", json=novo_payload, headers={"X-API-Key": key_read}).status_code, 403)

        # Escrita com chave 'read_write' -> 201
        resp_post = self.client.post("/api/v1/produtos", json=novo_payload, headers={"X-API-Key": key_rw})
        self.assertEqual(resp_post.status_code, 201)
        prod_id = resp_post.get_json()["itens"][0]["id"]

        # PUT atualização de campos 3D
        resp_put = self.client.put(
            f"/api/v1/produtos/{prod_id}",
            json={"estoque_critico": 250.0, "cor": "Grafite"},
            headers={"X-API-Key": key_rw}
        )
        self.assertEqual(resp_put.status_code, 200)

        # Verifica atualização via GET
        resp_check = self.client.get("/api/v1/produtos?busca=PA12", headers={"X-API-Key": key_read})
        item = resp_check.get_json()[0]
        self.assertEqual(item["cor"], "Grafite")
        self.assertEqual(item["estoque_critico"], 250.0)
        self.assertTrue(item["sensivel_umidade"])

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_08_fluxo_pedido_equipamento_e_baixa_atomica(self, _mock_ent):
        """Valida requisição do tablet com equipamento/impressora e baixa atômica ao concluir"""
        key_rw, _ = gerar_api_key("Chave Pedidos 3D", escopo="read_write", criado_por="teste")
        headers = {"X-API-Key": key_rw}

        # 1. Tablet envia requisição para uma impressora específica
        payload_tablet = {
            "setor": "Fazenda FDM (Impressão)",
            "equipamento": "Bambu Lab X1-Carbon #01",
            "itens": [
                {"codigo": "3D-002", "descricao": "Filamento PLA+ Premium 1.75mm - Branco", "quantidade": 450.0, "medida": "G"}
            ]
        }
        resp_req = self.client.post("/api/enviar_requisicao", json=payload_tablet)
        self.assertEqual(resp_req.status_code, 200)
        pedido_id = resp_req.get_json()["pedido_id"]

        # 2. Filtra pedidos por equipamento
        resp_peds = self.client.get("/api/v1/pedidos?equipamento=Bambu", headers=headers)
        self.assertEqual(resp_peds.status_code, 200)
        peds_data = resp_peds.get_json()
        self.assertGreaterEqual(peds_data["total"], 1)
        self.assertEqual(peds_data["pedidos"][0]["equipamento"], "Bambu Lab X1-Carbon #01")

        # 3. Saldo antes da baixa
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-002")).scalar_one()
            saldo_antes = float(prod.estoque_atual)

        # 4. Avança para realizado -> baixa exata de 450g
        resp_patch = self.client.patch(
            f"/api/v1/pedidos/{pedido_id}/status",
            json={"status": "realizado", "operador": "Operador FDM"},
            headers=headers
        )
        self.assertEqual(resp_patch.status_code, 200)

        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-002")).scalar_one()
            self.assertEqual(float(prod.estoque_atual), saldo_antes - 450.0)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_09_alerta_filamento_critico_vs_estoque_baixo(self, _mock_ent):
        """Valida disparo prioritário do webhook 'filamento.critico' vs 'estoque.baixo' e pesagem API"""
        self.assertIn(EVENTO_FILAMENTO_CRITICO, EVENTOS_DISPONIVEIS)
        key_rw, _ = gerar_api_key("Chave Alertas", escopo="read_write", criado_por="teste")
        headers = {"X-API-Key": key_rw}

        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-004")).scalar_one()
            prod_id = prod.id  # ABS: estoque 1900g, min 1000g, crit 400g, tara 200g

        # 1. Queda para 800g (> crit 400g, <= min 1000g) -> dispara estoque.baixo
        with patch("servidor_web.disparar_webhook") as mock_wh:
            resp_min = self.client.post(
                f"/api/v1/produtos/{prod_id}/movimentar",
                json={"tipo": "AJUSTE", "quantidade": 800.0, "motivo": "Teste nivel minimo"},
                headers=headers
            )
            self.assertEqual(resp_min.status_code, 200)
            dados = resp_min.get_json()
            self.assertIsInstance(dados["saldo_anterior"], (int, float))
            self.assertEqual(dados["saldo_posterior"], 800.0)
            mock_wh.assert_called_once()
            self.assertEqual(mock_wh.call_args[0][0], EVENTO_ESTOQUE_BAIXO)

        # 2. Pesagem em balança via API (peso_bruto_g = 450g, tara = 200g -> líquido = 250g <= crit 400g) -> dispara filamento.critico
        with patch("servidor_web.disparar_webhook") as mock_wh:
            resp_crit = self.client.post(
                f"/api/v1/produtos/{prod_id}/movimentar",
                json={"tipo": "AJUSTE", "peso_bruto_g": 450.0, "motivo": "Pesagem balança critica"},
                headers=headers
            )
            self.assertEqual(resp_crit.status_code, 200)
            self.assertEqual(resp_crit.get_json()["saldo_posterior"], 250.0)
            mock_wh.assert_called_once()
            self.assertEqual(mock_wh.call_args[0][0], EVENTO_FILAMENTO_CRITICO)

        # 3. Filtro ?estoque_critico=true deve retornar o ABS
        resp_crit_list = self.client.get("/api/v1/produtos?estoque_critico=true", headers=headers)
        self.assertEqual(resp_crit_list.status_code, 200)
        self.assertTrue(any(p["codigo_interno"] == "3D-004" for p in resp_crit_list.get_json()))

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_10_batch_upsert_erp_e_metricas_bi(self, _mock_ent):
        """Valida sincronização em lote ERP e métricas BI (alertas críticos e consumo por equipamento)"""
        key_rw, _ = gerar_api_key("Chave ERP BI", escopo="read_write", criado_por="teste")
        headers = {"X-API-Key": key_rw}

        lote = [
            {"codigo_interno": "3D-001", "descricao": "Filamento PLA+ Premium 1.75mm - Preto (Lote 2026)", "estoque_minimo": 1200.0},
            {"codigo_interno": "3D-BATCH-01", "descricao": "Filamento ASA 1.75mm - Vermelho", "categoria": "Filamentos", "material_tipo": "ASA", "cor": "Vermelho", "unidade_medida": "G", "peso_carretel_vazio_g": 210.0, "estoque_atual": 2000.0, "sensivel_umidade": True},
            {"codigo_interno": "3D-ERRO", "descricao": ""}
        ]
        resp = self.client.post("/api/v1/produtos", json=lote, headers=headers)
        self.assertEqual(resp.status_code, 201)
        dados = resp.get_json()
        self.assertEqual(dados["criados"], 1)
        self.assertEqual(dados["atualizados"], 1)
        self.assertEqual(len(dados["erros"]), 1)

        # Métricas BI
        resp_bi = self.client.get("/api/v1/metricas", headers=headers)
        self.assertEqual(resp_bi.status_code, 200)
        metricas = resp_bi.get_json()
        self.assertIn("alertas_filamento_critico", metricas)
        self.assertIn("consumo_por_equipamento", metricas)
        self.assertIn("consumo_por_setor", metricas)
        self.assertIn("consumo_por_turno", metricas)
        self.assertIn("Bambu Lab X1-Carbon #01", metricas["consumo_por_equipamento"])

    def test_11_webhooks_ciclo_completo_e_hmac(self):
        """Valida criação, filtragem por filamento.critico, assinatura HMAC-SHA256 e exclusão de webhooks"""
        secret = "segredo_3d_farm_2026"
        assinatura = calcular_assinatura(b'{"event":"filamento.critico"}', secret)
        self.assertEqual(len(assinatura), 64)

        wh = criar_webhook(
            nome="Alerta Runout Fazenda",
            url="https://webhook.site/teste-3d-farm",
            eventos=["pedido.criado", "filamento.critico"],
            secret_token=secret,
            criado_por="teste"
        )
        ativos = listar_webhooks(apenas_ativos=True, evento="filamento.critico")
        self.assertTrue(any(w.id == wh.id for w in ativos))

        wh_alt = alternar_status_webhook(wh.id, operador="teste")
        self.assertFalse(wh_alt.ativo)
        self.assertTrue(excluir_webhook(wh.id, operador="teste"))

    def test_12_tablet_equipamento_null_e_validacao_erros(self):
        """Valida envio do tablet com equipamento=null (caso real) e tratamento JSON de payloads inválidos"""
        # 1. Health, setores e produtos operacionais
        resp_h = self.client.get("/api/v1/health")
        self.assertEqual(resp_h.status_code, 200)
        h_json = resp_h.get_json()
        self.assertEqual(h_json["status"], "healthy")
        self.assertTrue(h_json["database_connected"])

        resp_s = self.client.get("/api/setores")
        self.assertEqual(resp_s.status_code, 200)
        self.assertGreater(len(resp_s.get_json()), 0)

        resp_p = self.client.get("/api/produtos")
        self.assertEqual(resp_p.status_code, 200)
        self.assertGreater(len(resp_p.get_json()), 0)

        # 2. Envio com equipamento=None (como enviado pelo tablet quando campo fica vazio)
        resp_null_eq = self.client.post("/api/enviar_requisicao", json={
            "setor": "Fazenda FDM (Impressão)",
            "equipamento": None,
            "itens": [{"codigo": "3D-001", "quantidade": 250.0, "medida": "G"}]
        })
        self.assertEqual(resp_null_eq.status_code, 200)
        dados_ok = resp_null_eq.get_json()
        self.assertEqual(dados_ok["status"], "sucesso")
        self.assertIsNotNone(dados_ok["pedido_id"])

        # 3. Payloads inválidos devem retornar JSON 400 descritivo (sem crash 500 HTML)
        resp_bad_empty = self.client.post("/api/enviar_requisicao", json={"setor": "", "itens": []})
        self.assertEqual(resp_bad_empty.status_code, 400)
        self.assertEqual(resp_bad_empty.get_json()["status"], "error")

        resp_bad_qtd = self.client.post("/api/enviar_requisicao", json={
            "setor": "Fazenda FDM (Impressão)",
            "equipamento": None,
            "itens": [{"codigo": "3D-001", "quantidade": "abc"}]
        })
        self.assertEqual(resp_bad_qtd.status_code, 400)
        self.assertIn("Quantidade inválida", resp_bad_qtd.get_json()["message"])

        resp_zero_qtd = self.client.post("/api/enviar_requisicao", json={
            "setor": "Fazenda FDM (Impressão)",
            "itens": [{"codigo": "3D-001", "quantidade": 0}]
        })
        self.assertEqual(resp_zero_qtd.status_code, 400)
        self.assertEqual(resp_zero_qtd.get_json()["status"], "error")

    def test_13_portal_ti_autenticacao_telemetria_logs_qrcode_backup(self):
        """Valida proteção do Portal TI (/ti, /admin, /api/ti/*), telemetria, logs, QR SVG offline e backups"""
        import backup_service

        # 1. Sem login: /ti e /admin redirecionam para /ti/login; /api/ti/* retornam 401
        r_ti_anon = self.client.get("/ti")
        self.assertIn(r_ti_anon.status_code, (302, 401))
        self.assertIn("/ti/login", r_ti_anon.headers.get("Location", ""))

        r_admin_anon = self.client.get("/admin")
        self.assertIn(r_admin_anon.status_code, (302, 401))

        self.assertEqual(self.client.get("/api/ti/telemetria").status_code, 401)
        self.assertEqual(self.client.get("/api/ti/logs").status_code, 401)
        self.assertEqual(self.client.get("/api/ti/auditoria").status_code, 401)
        self.assertEqual(self.client.get("/api/ti/qrcode.svg").status_code, 401)
        self.assertEqual(self.client.get("/api/ti/backup/download").status_code, 401)

        # 2. Cria admin de teste e valida bloqueio após 3 tentativas incorretas
        with get_db() as db:
            db.add(Admin(
                usuario="ti.operador",
                senha_hash=hash_senha("SenhaTI@2026"),
                conta_master=False,
                trocar_senha=False
            ))
            db.add(Admin(
                usuario="ti.bloqueavel",
                senha_hash=hash_senha("OutraSenha@2026"),
                conta_master=False,
                trocar_senha=False
            ))

        self.assertEqual(self.client.post("/ti/login", json={"usuario": "ti.bloqueavel", "senha": "errada1"}).status_code, 401)
        self.assertEqual(self.client.post("/ti/login", json={"usuario": "ti.bloqueavel", "senha": "errada2"}).status_code, 401)
        self.assertEqual(self.client.post("/ti/login", json={"usuario": "ti.bloqueavel", "senha": "errada3"}).status_code, 403)

        # 3. Usuários não-Master (operador/cadastro) recebem 403 no Portal Web TI
        r_login_nonmaster = self.client.post("/ti/login", json={"usuario": "ti.operador", "senha": "SenhaTI@2026"})
        self.assertEqual(r_login_nonmaster.status_code, 403)
        self.assertIn("Master", r_login_nonmaster.get_json()["message"])
        self.assertEqual(self.client.get("/ti", follow_redirects=False).status_code, 302)
        self.assertEqual(self.client.get("/api/ti/telemetria").status_code, 401)

        # 3.0 Login válido de Master no Portal TI (retorna CSRF token)
        with get_db() as db:
            if not db.execute(select(Admin).where(Admin.usuario == "ti.master.teste")).scalar_one_or_none():
                db.add(Admin(
                    usuario="ti.master.teste",
                    senha_hash=hash_senha("MasterPass@2026"),
                    conta_master=True,
                    papel="master",
                    trocar_senha=False
                ))
        r_login = self.client.post("/ti/login", json={"usuario": "ti.master.teste", "senha": "MasterPass@2026"})
        self.assertEqual(r_login.status_code, 200)
        login_json = r_login.get_json()
        self.assertEqual(login_json["status"], "sucesso")
        csrf_token = login_json.get("csrf_token")
        self.assertTrue(bool(csrf_token))

        # 3.1 Segurança HTTP, Favicon SVG e Swagger CSS customizado
        r_fav = self.client.get("/favicon.ico")
        self.assertEqual(r_fav.status_code, 200)
        self.assertIn("image/svg+xml", r_fav.content_type)
        fav_svg = r_fav.data.decode("utf-8")
        self.assertIn("#7C3AED", fav_svg)
        self.assertIn("#2E1065", fav_svg)
        self.assertEqual(r_fav.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r_fav.headers.get("X-Frame-Options"), "SAMEORIGIN")

        r_docs = self.client.get("/api/docs")
        self.assertEqual(r_docs.status_code, 200)
        self.assertIn("saas-swagger-theme", r_docs.data.decode("utf-8"))

        # 3.2 Rate limit por IP em POST /ti/login (10 falhas -> 11ª retorna 429)
        ip_env = {"REMOTE_ADDR": "10.99.88.77"}
        for _ in range(10):
            r_fail = self.client.post("/ti/login", json={"usuario": "nao.existe", "senha": "x"}, environ_base=ip_env)
            self.assertEqual(r_fail.status_code, 401)
        r_429 = self.client.post("/ti/login", json={"usuario": "nao.existe", "senha": "x"}, environ_base=ip_env)
        self.assertEqual(r_429.status_code, 429)

        # 4. /ti e /admin retornam 200 para Master autenticado e exibem botão Gemini
        r_ti_master = self.client.get("/ti")
        self.assertEqual(r_ti_master.status_code, 200)
        self.assertIn("btn-testar-ia", r_ti_master.data.decode("utf-8"))
        self.assertEqual(self.client.get("/admin").status_code, 200)

        # 5. Telemetria padrão funciona normalmente para Master
        r_tel = self.client.get("/api/ti/telemetria")
        self.assertEqual(r_tel.status_code, 200)
        tel = r_tel.get_json()
        self.assertTrue(tel["banco"]["conectado"])
        self.assertIn("tamanho_bytes", tel["banco"])
        self.assertIn("gemini", tel)
        self.assertIn("ip_local", tel["servidor"])
        self.assertIn("ultimas_requisicoes", tel)
        self.assertIn("backup", tel)

        # 6. Logs e Auditoria
        r_logs = self.client.get("/api/ti/logs?nivel=ALL")
        self.assertEqual(r_logs.status_code, 200)
        self.assertIn("logs", r_logs.get_json())

        r_aud = self.client.get("/api/ti/auditoria?origem=WEB&busca=Portal")
        self.assertEqual(r_aud.status_code, 200)
        self.assertGreaterEqual(r_aud.get_json()["total"], 1)

        # 7. QR Code SVG Offline (ISO 18004 pure Python)
        r_qr = self.client.get("/api/ti/qrcode.svg")
        self.assertEqual(r_qr.status_code, 200)
        self.assertIn("image/svg+xml", r_qr.content_type)
        svg_txt = r_qr.data.decode("utf-8")
        self.assertIn("<svg", svg_txt)
        self.assertIn("<path", svg_txt)

        # 8. Snapshot Backup + Agendamento + Download + Restore
        snap = backup_service.criar_snapshot_backup(prefixo="teste_unit", operador="ti.operador")
        criados_para_limpar = [snap["caminho"]]
        try:
            self.assertTrue(os.path.exists(snap["caminho"]))
            self.assertGreater(snap["tamanho_bytes"], 0)

            # POST sem CSRF token -> 403 Forbidden
            r_ag_no_csrf = self.client.post("/api/ti/backup/agendamento", json={"horario": "04:30", "ativo": True})
            self.assertEqual(r_ag_no_csrf.status_code, 403)

            # POST com X-CSRF-Token válido -> 200 OK
            r_ag = self.client.post(
                "/api/ti/backup/agendamento",
                json={"horario": "04:30", "ativo": True},
                headers={"X-CSRF-Token": csrf_token}
            )
            self.assertEqual(r_ag.status_code, 200)
            self.assertEqual(r_ag.get_json()["backup"]["horario"], "04:30")

            # Testa restauração com o snapshot recém-gerado (deve criar pre_restore_seguranca antes)
            with open(snap["caminho"], "rb") as f:
                snap_bytes = f.read()
            res_restore = backup_service.restaurar_snapshot_backup(
                conteudo_bytes=snap_bytes,
                nome_arquivo=snap["arquivo"],
                operador="ti.operador"
            )
            seg_path = os.path.join(backup_service.BACKUPS_DIR, res_restore["backup_seguranca"])
            criados_para_limpar.append(seg_path)
            self.assertTrue(os.path.exists(seg_path))
        finally:
            for p in criados_para_limpar:
                if os.path.exists(p):
                    os.remove(p)

        # 9. Validação de acesso Master para testar API Gemini e Logout
        r_ia_master = self.client.get("/api/ti/telemetria?testar_ia=true")
        self.assertEqual(r_ia_master.status_code, 200)
        self.assertIn("gemini", r_ia_master.get_json())

        self.client.post("/ti/logout")
        self.assertEqual(self.client.get("/api/ti/telemetria").status_code, 401)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_14_checklists_maquinas_e_frota_3d(self, _mock_ent):
        """Valida frota de impressoras 3D, registrar_checklist_maquina, rebaixamento automático, webhooks e API v1"""
        from database import Impressora, registrar_checklist_maquina
        from webhook_service import EVENTO_CHECKLIST_REALIZADO, EVENTO_MAQUINA_ALERTA
        import gemini_service

        # 1. Seed inicial deve conter as 4 impressoras 3D
        r_imps_pub = self.client.get("/api/impressoras")
        self.assertEqual(r_imps_pub.status_code, 200)
        imps = r_imps_pub.get_json()
        self.assertEqual(len(imps), 4)
        codigos = {i["codigo"] for i in imps}
        self.assertEqual(codigos, {"IMP-FDM-01", "IMP-FDM-02", "IMP-FDM-03", "IMP-SLA-01"})

        imp_fdm1 = next(i for i in imps if i["codigo"] == "IMP-FDM-01")
        imp_fdm2 = next(i for i in imps if i["codigo"] == "IMP-FDM-02")
        imp_sla1 = next(i for i in imps if i["codigo"] == "IMP-SLA-01")

        # 2. Inspeção aprovada -> status_operacional == 'disponivel'
        res_ok = registrar_checklist_maquina(
            impressora_id=imp_fdm1["id"],
            operador="Operador Carlos",
            momento="pre_impressao",
            nivel_filamento="suficiente",
            temp_bico_atual=215.0,
            temp_bico_alvo=215.0,
            temp_mesa_atual=60.0,
            temp_mesa_alvo=60.0,
            temperatura_ok=True,
            nivelamento_ok=True,
            estado_geral="aprovada"
        )
        self.assertEqual(res_ok["estado_geral"], "aprovada")
        self.assertEqual(res_ok["status_operacional"], "disponivel")
        self.assertFalse(res_ok["possui_alerta"])
        self.assertFalse(res_ok["sugerir_requisicao_filamento"])

        # 3. Falha de temperatura/nivelamento com veredicto 'aprovada' -> rebaixa para 'atencao' e status 'alerta'
        res_down = registrar_checklist_maquina(
            impressora_id=imp_fdm2["id"],
            operador="Operador Carlos",
            momento="troca_turno",
            nivel_filamento="suficiente",
            temperatura_ok=False,
            nivelamento_ok=False,
            estado_geral="aprovada",
            observacoes="Bico oscilando 12C e mesa desnivelada"
        )
        self.assertEqual(res_down["estado_geral"], "atencao")
        self.assertEqual(res_down["status_operacional"], "alerta")
        self.assertTrue(res_down["possui_alerta"])

        # 4. Reprovada -> status_operacional == 'manutencao'
        res_rep = registrar_checklist_maquina(
            impressora_id=imp_sla1["id"],
            operador="Técnico SLA",
            momento="pos_manutencao",
            nivel_filamento="suficiente",
            extrusora_bico_ok=False,
            estado_geral="reprovada",
            observacoes="Filme nFEP perfurado"
        )
        self.assertEqual(res_rep["estado_geral"], "reprovada")
        self.assertEqual(res_rep["status_operacional"], "manutencao")

        # 5. POST /api/checklist_maquina com filamento 'acabando' -> sugere reposição e dispara 2 webhooks
        with patch("servidor_web.disparar_webhook") as mock_wh:
            r_chk = self.client.post("/api/checklist_maquina", json={
                "impressora_id": imp_fdm1["id"],
                "operador": "Operador Tablet",
                "momento": "pre_impressao",
                "nivel_filamento": "acabando",
                "peso_estimado_carretel_g": 180.0,
                "temperatura_ok": True,
                "nivelamento_ok": True,
                "estado_geral": "aprovada"
            })
            self.assertEqual(r_chk.status_code, 201)
            chk_json = r_chk.get_json()
            self.assertTrue(chk_json["sugerir_requisicao_filamento"])
            self.assertEqual(chk_json["status_operacional"], "alerta")
            eventos_disparados = [c[0][0] for c in mock_wh.call_args_list]
            self.assertIn(EVENTO_CHECKLIST_REALIZADO, eventos_disparados)
            self.assertIn(EVENTO_MAQUINA_ALERTA, eventos_disparados)

        # 6. Endpoints REST v1 (/api/v1/impressoras, /api/v1/checklists, /api/v1/metricas)
        key_rw, _ = gerar_api_key("Chave Frota 3D", escopo="read_write", criado_por="teste")
        headers = {"X-API-Key": key_rw}

        # Sob TRIAL (limite 3 impressoras), tentar cadastrar a 5ª impressora deve retornar 403
        r_trial_block = self.client.post("/api/v1/impressoras", json={
            "codigo": "IMP-FDM-04",
            "nome": "Bambu Lab P1S #04",
            "tecnologia": "FDM"
        }, headers=headers)
        self.assertEqual(r_trial_block.status_code, 403)

        # Sob plano ENTERPRISE (ilimitado + API Externa), o cadastro da nova impressora retorna 201
        lic_enterprise_mock = {
            "status": "ativa", "plano": "ENTERPRISE", "plano_nome": "Enterprise",
            "max_impressoras": None, "api_externa": True, "webhooks": True, "bloqueado": False,
        }
        with (
            patch("servidor_web.obter_status_licenca", return_value=lic_enterprise_mock),
            patch("core.licensing.obter_status_licenca_por_conexao", return_value=lic_enterprise_mock),
        ):
            r_new_imp = self.client.post("/api/v1/impressoras", json={
                "codigo": "IMP-FDM-04",
                "nome": "Bambu Lab P1S #04",
                "tecnologia": "FDM"
            }, headers=headers)
            self.assertEqual(r_new_imp.status_code, 201)

        r_v1_imps = self.client.get("/api/v1/impressoras?tecnologia=FDM", headers=headers)
        self.assertEqual(r_v1_imps.status_code, 200)
        self.assertEqual(len(r_v1_imps.get_json()), 4)

        r_v1_chks = self.client.get(f"/api/v1/checklists?impressora_id={imp_fdm1['id']}&nivel_filamento=acabando", headers=headers)
        self.assertEqual(r_v1_chks.status_code, 200)
        self.assertGreaterEqual(r_v1_chks.get_json()["total"], 1)

        r_met = self.client.get("/api/v1/metricas", headers=headers)
        self.assertEqual(r_met.status_code, 200)
        frota = r_met.get_json().get("frota_impressoras")
        self.assertIsNotNone(frota)
        self.assertEqual(frota["total_ativas"], 5)
        self.assertGreaterEqual(frota["filamento_acabando_ou_vazio"], 1)

        # 7. Contexto de alertas para o Gemini AI
        resumo_ia = gemini_service.obter_alertas_frota_resumo()
        self.assertIn("IMP-FDM-01", resumo_ia)

    def test_15_core_clean_architecture_e_sse_realtime(self):
        """Valida módulos desacoplados core.* (security, shifts, audit, realtime) e endpoints SSE"""
        import json
        import threading
        from core.security import (
            hash_senha as core_hash,
            verificar_senha as core_verificar,
            validar_protecao_master as core_protecao,
            validar_forca_senha,
        )
        from core.shifts import obter_turno_atual as core_turno
        from core.audit import registrar_auditoria as core_audit
        from core.realtime import EventBus, obter_ultimo_evento_id

        # 1. core.security
        h = core_hash("SenhaForte#2026")
        self.assertTrue(core_verificar("SenhaForte#2026", h))
        self.assertFalse(core_verificar("SenhaErrada", h))
        with self.assertRaises(PermissionError):
            core_protecao("admin.raiz", "excluir")
        ok_curta, _ = validar_forca_senha("123")
        self.assertFalse(ok_curta)
        ok_padrao, _ = validar_forca_senha("admin123")
        self.assertFalse(ok_padrao)
        ok_forte, _ = validar_forca_senha("Forte@2026")
        self.assertTrue(ok_forte)

        # 2. core.shifts & core.audit (incluindo normalização segura de origem para CHECK PostgreSQL)
        turno_nome, data_turno, _turno_id = core_turno()
        self.assertTrue(bool(turno_nome))
        self.assertIsNotNone(data_turno)
        core_audit("tester.core", "Validacao arquitetura limpa core.*", origem="DESKTOP")
        core_audit("tester.origem.invalida", "Normalizacao segura de origem", origem="INVALIDA_EXTERNA")
        with get_db() as db:
            reg = db.execute(
                select(Auditoria).where(Auditoria.usuario == "tester.core")
            ).scalar_one_or_none()
            self.assertIsNotNone(reg)
            self.assertEqual(reg.origem, "DESKTOP")
            reg_norm = db.execute(
                select(Auditoria).where(Auditoria.usuario == "tester.origem.invalida")
            ).scalar_one_or_none()
            self.assertIsNotNone(reg_norm)
            self.assertEqual(reg_norm.origem, "DESKTOP")

        # 3. core.realtime.EventBus (notificação imediata entre threads)
        bus_local = EventBus()
        resultado_thread = {}

        def _esperar():
            novo_id, ev = bus_local.aguardar_evento(0, timeout=3.0)
            resultado_thread["id"] = novo_id
            resultado_thread["ev"] = ev

        t = threading.Thread(target=_esperar, daemon=True)
        t.start()
        pub_id = bus_local.publicar_evento("estoque_atualizado", {"produto_id": 99})
        t.join(timeout=2.0)
        self.assertEqual(resultado_thread.get("id"), pub_id)
        self.assertEqual(resultado_thread["ev"]["tipo"], "estoque_atualizado")
        self.assertEqual(resultado_thread["ev"]["dados"]["produto_id"], 99)

        # 4. POST /api/eventos/publicar: bloqueia IP externo sem token (403), rejeita FLASK_SECRET_KEY (403),
        #    aceita localhost (200) e remoto com INTERNAL_EVENT_TOKEN (200)
        from config import FLASK_SECRET_KEY, INTERNAL_EVENT_TOKEN
        self.assertNotEqual(FLASK_SECRET_KEY, INTERNAL_EVENT_TOKEN)
        r_ext = self.client.post(
            "/api/eventos/publicar",
            json={"tipo": "estoque_atualizado", "dados": {"origem": "externo"}},
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        )
        self.assertEqual(r_ext.status_code, 403)

        r_ext_flask_secret = self.client.post(
            "/api/eventos/publicar",
            json={"tipo": "estoque_atualizado", "dados": {"origem": "secret_invalido"}},
            headers={"X-Internal-Token": FLASK_SECRET_KEY},
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        )
        self.assertEqual(r_ext_flask_secret.status_code, 403)

        r_ext_token = self.client.post(
            "/api/eventos/publicar",
            json={"tipo": "estoque_atualizado", "dados": {"origem": "estacao_lan"}},
            headers={"X-Internal-Token": INTERNAL_EVENT_TOKEN},
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        )
        self.assertEqual(r_ext_token.status_code, 200)
        self.assertEqual(r_ext_token.get_json()["status"], "sucesso")

        id_antes = obter_ultimo_evento_id()
        r_loc = self.client.post(
            "/api/eventos/publicar",
            json={"tipo": "estoque_atualizado", "dados": {"origem": "desktop", "saldo": 42}},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_loc.status_code, 200)
        body_loc = r_loc.get_json()
        self.assertEqual(body_loc["status"], "sucesso")
        self.assertGreater(body_loc["id"], id_antes)

        # 5. GET /api/eventos/stream entrega o evento publicado em formato SSE válido SEM headers hop-by-hop (PEP 3333 / Waitress)
        r_sse = self.client.get(f"/api/eventos/stream?ultimo_id={id_antes}&max_events=1&keepalive=2")
        self.assertEqual(r_sse.status_code, 200)
        self.assertIn("text/event-stream", r_sse.content_type)
        headers_lower = {k.lower() for k in r_sse.headers.keys()}
        self.assertNotIn("connection", headers_lower)
        self.assertNotIn("keep-alive", headers_lower)
        self.assertNotIn("transfer-encoding", headers_lower)
        payload_sse = r_sse.data.decode("utf-8")
        self.assertIn(": connected", payload_sse)
        linhas_data = [ln[6:].strip() for ln in payload_sse.splitlines() if ln.startswith("data: ")]
        self.assertGreaterEqual(len(linhas_data), 1)
        ev_recebido = json.loads(linhas_data[0])
        self.assertEqual(ev_recebido["tipo"], "estoque_atualizado")
        self.assertEqual(ev_recebido["dados"]["saldo"], 42)

        # 6. Persistência de FLASK_SECRET_KEY no .env preserva DATABASE_URL e gera 64 chars hex
        import shutil
        import tempfile
        from config import garantir_flask_secret_key_no_env
        tmp_env_dir = tempfile.mkdtemp(prefix="teste_env_secret_")
        try:
            env_tmp = os.path.join(tmp_env_dir, ".env")
            with open(env_tmp, "w", encoding="utf-8") as f:
                f.write("DATABASE_URL=postgresql+psycopg2://postgres:minhaSenha123@localhost:5432/estoque_saas\n")
                f.write("FLASK_SECRET_KEY=troque-por-uma-chave-aleatoria-segura-de-64-caracteres\n")
            chave_gerada = garantir_flask_secret_key_no_env(env_tmp)
            self.assertEqual(len(chave_gerada), 64)
            # Chamada idempotente deve manter a mesma chave
            self.assertEqual(garantir_flask_secret_key_no_env(env_tmp), chave_gerada)
            with open(env_tmp, "r", encoding="utf-8") as f:
                conteudo_final = f.read()
            self.assertIn("minhaSenha123", conteudo_final)
            self.assertIn(f"FLASK_SECRET_KEY={chave_gerada}", conteudo_final)
        finally:
            shutil.rmtree(tmp_env_dir, ignore_errors=True)

    def test_16_migracoes_nao_destrutivas_e_regras_atualizador(self):
        """Valida idempotência de aplicar_migracoes_automaticas() e preservação de arquivos no updater_entry.py"""
        import shutil
        import tempfile
        import migrations
        import updater_entry
        from database import Configuracao, Produto

        # 1. Captura estado de admins e estoque antes da migração
        with get_db() as db:
            master_antes = db.execute(select(Admin).where(Admin.usuario == "admin.raiz")).scalar_one()
            hash_antes = master_antes.senha_hash
            prod_antes = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            saldo_antes = float(prod_antes.estoque_atual)

        # 2. Executa migração duas vezes seguidas -> idempotente e não-destrutiva
        res1 = migrations.aplicar_migracoes_automaticas()
        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["versao_atual"], migrations.SCHEMA_VERSION_ATUAL)

        res2 = migrations.aplicar_migracoes_automaticas()
        self.assertEqual(res2["status"], "ok")
        self.assertEqual(res2["migracoes_aplicadas"], [])

        with get_db() as db:
            cfg_ver = db.execute(select(Configuracao).where(Configuracao.chave == "schema_version")).scalar_one_or_none()
            self.assertIsNotNone(cfg_ver)
            self.assertEqual(cfg_ver.valor, str(migrations.SCHEMA_VERSION_ATUAL))
            master_depois = db.execute(select(Admin).where(Admin.usuario == "admin.raiz")).scalar_one()
            self.assertEqual(master_depois.senha_hash, hash_antes)
            prod_depois = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            self.assertEqual(float(prod_depois.estoque_atual), saldo_antes)

        # 3. Regras de preservação do AtualizadorEstoque (updater_entry.py)
        self.assertTrue(updater_entry.deve_preservar_caminho(".env"))
        self.assertTrue(updater_entry.deve_preservar_caminho("backups/pre_update_2026.json"))
        self.assertTrue(updater_entry.deve_preservar_caminho("Requisicoes_Exportadas/turno1.xlsx"))
        self.assertTrue(updater_entry.deve_preservar_caminho("Requisicoes_Rede/turno2.xlsx"))
        self.assertTrue(updater_entry.deve_preservar_caminho("sistema.log"))
        self.assertTrue(updater_entry.deve_preservar_caminho("sistema.log.1"))
        self.assertFalse(updater_entry.deve_preservar_caminho("ServidorEstoque/ServidorEstoque.exe"))
        self.assertFalse(updater_entry.deve_preservar_caminho("ServidorEstoque/_internal/base_library.zip"))

        tmp_root = tempfile.mkdtemp(prefix="teste_updater_")
        try:
            origem = os.path.join(tmp_root, "pacote_atualizacao")
            destino = os.path.join(tmp_root, "instalacao")
            os.makedirs(os.path.join(destino, "backups"), exist_ok=True)
            os.makedirs(os.path.join(destino, "Requisicoes_Exportadas"), exist_ok=True)

            # Arquivos de produção existentes no destino
            with open(os.path.join(destino, ".env"), "w", encoding="utf-8") as f:
                f.write("DATABASE_URL=SENHA_PRODUCAO_INTACTA")
            with open(os.path.join(destino, "sistema.log"), "w", encoding="utf-8") as f:
                f.write("LOG_PRODUCAO_INTACTO")
            with open(os.path.join(destino, "backups", "bkp.json"), "w", encoding="utf-8") as f:
                f.write("BACKUP_INTACTO")

            # Pacote de atualização maliciosamente contendo arquivos protegidos + binários novos
            os.makedirs(os.path.join(origem, "backups"), exist_ok=True)
            os.makedirs(os.path.join(origem, "ServidorEstoque", "_internal"), exist_ok=True)
            with open(os.path.join(origem, ".env"), "w", encoding="utf-8") as f:
                f.write("SOBRESCRITO_INDEVIDAMENTE")
            with open(os.path.join(origem, "sistema.log"), "w", encoding="utf-8") as f:
                f.write("LOG_SOBRESCRITO")
            with open(os.path.join(origem, "sistema.log.1"), "w", encoding="utf-8") as f:
                f.write("LOG_ROTACIONADO_SOBRESCRITO")
            with open(os.path.join(origem, "backups", "bkp.json"), "w", encoding="utf-8") as f:
                f.write("BACKUP_SOBRESCRITO")
            with open(os.path.join(origem, "ServidorEstoque", "ServidorEstoque.exe"), "wb") as f:
                f.write(b"NOVO_BINARIO_V2")
            with open(os.path.join(origem, "ServidorEstoque", "_internal", "mod.pyd"), "wb") as f:
                f.write(b"NOVA_LIB_V2")

            res_copy = updater_entry.copiar_pacote_atualizacao(origem, destino)
            self.assertEqual(res_copy["erros"], [])
            self.assertIn("ServidorEstoque/ServidorEstoque.exe", res_copy["copiados"])
            self.assertIn("ServidorEstoque/_internal/mod.pyd", res_copy["copiados"])

            # Confirma preservação absoluta dos dados de produção
            with open(os.path.join(destino, ".env"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "DATABASE_URL=SENHA_PRODUCAO_INTACTA")
            with open(os.path.join(destino, "sistema.log"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "LOG_PRODUCAO_INTACTO")
            self.assertFalse(os.path.exists(os.path.join(destino, "sistema.log.1")))
            with open(os.path.join(destino, "backups", "bkp.json"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "BACKUP_INTACTO")
            with open(os.path.join(destino, "ServidorEstoque", "ServidorEstoque.exe"), "rb") as f:
                self.assertEqual(f.read(), b"NOVO_BINARIO_V2")
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_17_ia_padroes_turno_horario_e_remocao_chat(self):
        """Valida foco exclusivo da IA em padrões por turno/horário e remoção completa de chat genérico"""
        import ast
        from datetime import datetime
        import gemini_service

        # 1. chat_assistente_stream e _historico_sessoes foram removidos de gemini_service
        self.assertFalse(hasattr(gemini_service, "chat_assistente_stream"))
        self.assertFalse(hasattr(gemini_service, "_historico_sessoes"))

        # 2. /api/ia/chat_stream removido (404), enquanto rotas de padrão permanecem ativas
        self.assertEqual(self.client.get("/api/ia/chat_stream?mensagem=oi").status_code, 404)
        self.assertEqual(self.client.get("/api/ia/status").status_code, 200)
        self.assertEqual(self.client.get("/api/ia/sugestoes?setor=Fazenda+FDM+(Impressão)").status_code, 200)

        # 3. Tablet HTML não possui chat genérico, possui escapeHtml + delegação segura e mantém sugestões por padrão
        r_tab = self.client.get("/")
        self.assertEqual(r_tab.status_code, 200)
        html_tab = r_tab.data.decode("utf-8")
        self.assertNotIn("btn-ia-chat", html_tab)
        self.assertNotIn("modal-chat-ia", html_tab)
        self.assertNotIn("enviarMensagemChat", html_tab)
        self.assertIn("bloco-ia-sugestao", html_tab)
        self.assertIn("function escapeHtml(", html_tab)
        self.assertIn("data-codigo=", html_tab)
        self.assertNotIn("onclick=\"alterarQtd(", html_tab)
        self.assertNotIn("onclick=\"selecionarImpressoraCard(", html_tab)

        # 4. Classificação de faixas horárias e agrupamento em obter_estatisticas_pedidos / analisar_padroes_pedidos
        self.assertEqual(gemini_service.classificar_faixa_horario(datetime(2026, 11, 26, 7, 30)), "05h-09h Início Turno 1")
        self.assertEqual(gemini_service.classificar_faixa_horario(datetime(2026, 11, 26, 13, 15)), "09h-14h Operação/Troca Turno 1")
        self.assertEqual(gemini_service.classificar_faixa_horario(datetime(2026, 11, 26, 15, 0)), "14h-18h Início Turno 2")
        self.assertEqual(gemini_service.classificar_faixa_horario(datetime(2026, 11, 26, 20, 45)), "18h-22h Operação/Troca Turno 2")
        self.assertEqual(gemini_service.classificar_faixa_horario(datetime(2026, 11, 26, 23, 10)), "22h-05h Turno 3")

        with get_db() as db:
            p = Pedido(
                criado_em=datetime.now().replace(hour=7, minute=30, second=0, microsecond=0),
                turno_nome="Turno 1 - Matutino",
                setor_nome="Fazenda FDM (Impressão)",
                solicitante="Teste Padrão Horário",
                status="realizado",
                exportado=False,
            )
            db.add(p)
            db.flush()
            db.add(ItemPedido(
                pedido_id=p.id,
                codigo="3D-001",
                produto_descricao="Filamento PLA+ Premium 1.75mm - Preto",
                qtd=1000.0,
                medida="G",
            ))

        resumo, _ = gemini_service.obter_estatisticas_pedidos(
            setor="Fazenda FDM (Impressão)",
            turno="Turno 1 - Matutino",
        )
        self.assertTrue(any(r[2] == "3D-001" and r[7] == "05h-09h Início Turno 1" for r in resumo))

        with patch("gemini_service.get_client", return_value=None):
            relatorio = gemini_service.analisar_padroes_pedidos(
                setor="Fazenda FDM (Impressão)",
                turno="Turno 1 - Matutino",
            )
        self.assertIn("05h-09h Início Turno 1", relatorio)
        self.assertIn("07h", relatorio)
        self.assertIn("Turno 1 - Matutino", relatorio)

        # 5. AST do desktop_app.py: Kanban sem IA, Painel Master com Análise por Turno/Horário
        with open(os.path.join(os.path.dirname(__file__), "desktop_app.py"), "r", encoding="utf-8") as f:
            tree = ast.parse(f.read())
        funcs = {
            n.name: ast.unparse(n)
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name in ("tela_conferencia", "tela_admin_painel")
        }
        self.assertNotIn("abrir_painel_ia", funcs["tela_conferencia"])
        self.assertNotIn("IA Gemini", funcs["tela_conferencia"])
        self.assertIn("Analisar Padrões por Turno/Horário", funcs["tela_admin_painel"])

    def test_18_licenciamento_ed25519_offline_e_trial(self):
        """Valida licenciamento 100% offline Ed25519, Trial 14 dias, planos, API /api/ti/licenca e telas de entrada"""
        import ast
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core.licensing import (
            obter_machine_id,
            obter_status_licenca,
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            validar_chave_licenca,
            ativar_licenca,
        )

        # 1. Validação/leitura de licença em core/licensing.py é 100% offline (zero chamadas de rede)
        with patch("core.licensing.urllib.request.urlopen", side_effect=AssertionError("Rede não deve ser chamada!")):
            hw_id_offline = obter_machine_id()
            st_offline_check = obter_status_licenca(forcar_atualizacao=True)
        self.assertRegex(hw_id_offline, r"^HW-[0-9A-F]{4}-[0-9A-F]{4}$")
        self.assertIn(st_offline_check["status"], ("trial", "ativa", "alerta_vencimento", "carencia", "expirada", "revogada"))

        # 2. Machine ID determinístico HW-XXXX-XXXX e Trial automático de 14 dias
        hw_id = obter_machine_id()
        self.assertRegex(hw_id, r"^HW-[0-9A-F]{4}-[0-9A-F]{4}$")
        self.assertEqual(hw_id, obter_machine_id())

        st_trial = obter_status_licenca()
        self.assertEqual(st_trial["status"], "trial")
        self.assertEqual(st_trial["plano"], "TRIAL")
        self.assertEqual(st_trial["dias_restantes"], 14)
        self.assertEqual(st_trial["max_impressoras"], 3)
        self.assertFalse(st_trial["bloqueado"])

        # 3. Tela /ti/login exibe banner de Trial e seção expansível 'Ativar Chave de Licença' mesmo antes do login
        self.client.post("/ti/logout")
        r_ti_login = self.client.get("/ti/login")
        self.assertEqual(r_ti_login.status_code, 200)
        html_ti = r_ti_login.data.decode("utf-8")
        self.assertIn("Período de Teste", html_ti)
        self.assertIn("Ativar Chave de Licença", html_ti)
        self.assertIn(hw_id, html_ti)

        # 4. Assinatura e verificação Ed25519 offline com chave pública controlada em teste
        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        validade_pro = (date.today() + timedelta(days=90)).isoformat()
        chave_pro = assinar_chave_licenca(
            {
                "cliente": "Fazenda 3D Alpha",
                "plano": "PRO",
                "expira_em": validade_pro,
                "machine_id": hw_id,
            },
            priv_key,
        )
        chave_outro_hw = assinar_chave_licenca(
            {
                "cliente": "Outro Servidor",
                "plano": "ENTERPRISE",
                "expira_em": validade_pro,
                "machine_id": "HW-FFFF-0000",
            },
            priv_key,
        )
        chave_adulterada = chave_pro[:-4] + ("AAAA" if not chave_pro.endswith("AAAA") else "BBBB")

        with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
            # Rejeita chave adulterada e Machine ID incompatível
            with self.assertRaises(ValueError):
                validar_chave_licenca(chave_adulterada)
            with self.assertRaises(ValueError):
                validar_chave_licenca(chave_outro_hw)

            # Ativa diretamente via POST /api/ti/licenca com credenciais Master (fluxo da tela /ti/login)
            r_act = self.client.post("/api/ti/licenca", json={
                "usuario": "admin.raiz",
                "senha": "MasterNova@2026",
                "chave": chave_pro,
            })
            self.assertEqual(r_act.status_code, 200)
            lic_ativa = r_act.get_json()["licenca"]
            self.assertEqual(lic_ativa["status"], "ativa")
            self.assertEqual(lic_ativa["plano"], "PRO")
            self.assertEqual(lic_ativa["cliente"], "Fazenda 3D Alpha")
            self.assertEqual(lic_ativa["max_impressoras"], 15)
            self.assertEqual(lic_ativa["limite_impressoras_texto"], "Até 15 impressoras")
            self.assertTrue(lic_ativa["ia_padroes"])
            self.assertTrue(lic_ativa["analise_ia"])
            self.assertFalse(lic_ativa["api_externa"])

            # /ti/login agora exibe 'Plano Ativo'
            r_ti_ativo = self.client.get("/ti/login")
            self.assertIn("Plano Ativo", r_ti_ativo.data.decode("utf-8"))
            self.assertIn("Fazenda 3D Alpha", r_ti_ativo.data.decode("utf-8"))

        # 5. AST do desktop_app.py: tela_login, tela_conferencia e tela_admin_painel integram licença/trial
        with open(os.path.join(os.path.dirname(__file__), "desktop_app.py"), "r", encoding="utf-8") as f:
            d_tree = ast.parse(f.read())
        d_funcs = {
            n.name: ast.unparse(n)
            for n in ast.walk(d_tree)
            if isinstance(n, ast.FunctionDef)
            and n.name in ("tela_login", "tela_conferencia", "tela_admin_painel", "abrir_modal_licenca")
        }
        self.assertIn("obter_status_licenca", d_funcs["tela_login"])
        self.assertIn("abrir_modal_licenca", d_funcs["tela_login"])
        self.assertIn("obter_status_licenca", d_funcs["tela_conferencia"])
        self.assertIn("abrir_modal_licenca", d_funcs["tela_conferencia"])
        self.assertIn("Licença & Plano SaaS", d_funcs["tela_admin_painel"])
        self.assertIn("obter_machine_id", d_funcs["abrir_modal_licenca"])

    def test_19_reset_limpo_idempotente(self):
        """Valida que resetar_banco_de_dados + seed limpa contas extras e exige novo onboarding de Master"""
        with get_db() as db:
            db.add(Admin(usuario="admin.temporario", senha_hash=hash_senha("TempPass@123"), conta_master=False))

        resetar_banco_de_dados()
        executar_schema_sql()
        semear_dados_iniciais(is_reset=True)

        self.assertFalse(existe_usuario_master())
        with get_db() as db:
            admins = db.execute(select(Admin)).scalars().all()
            self.assertEqual(len(admins), 0)

        # Novo onboarding após reset funciona perfeitamente
        novo_master = criar_usuario_master_inicial("novo.master", "NovoMaster@2026")
        self.assertTrue(existe_usuario_master())
        self.assertEqual(novo_master.usuario, "novo.master")
        self.assertTrue(novo_master.is_master)

    def test_20_assistente_instalacao_env_lan_e_pacote_cliente(self):
        """Valida geração de .env do installer_wizard, detecção de IP LAN, QR Code e validar_pacote_cliente_limpo"""
        import ipaddress
        import shutil
        import tempfile
        import installer_wizard as wiz
        import build_executables as bld

        # 1. Detecção de IP LAN (real + mock de socket UDP)
        ip_real = wiz.detectar_ip_lan()
        ipaddress.IPv4Address(ip_real)

        class _FakeUDPSocket:
            def settimeout(self, _t):
                pass

            def connect(self, _addr):
                pass

            def getsockname(self):
                return ("192.168.15.42", 54321)

            def close(self):
                pass

        with patch("installer_wizard.socket.socket", return_value=_FakeUDPSocket()):
            self.assertEqual(wiz.detectar_ip_lan(), "192.168.15.42")

        # 2. Normalização de SERVER_URL e codificação segura de DATABASE_URL
        self.assertEqual(wiz.normalizar_server_url("192.168.1.50"), "http://192.168.1.50:5000")
        self.assertEqual(wiz.normalizar_server_url("http://localhost:5000/"), "http://127.0.0.1:5000")
        db_url = wiz.montar_database_url("postgres", "S@nha:Forte#2026", host="localhost", porta=5432, nome_banco="estoque_3d")
        self.assertEqual(db_url, "postgresql+psycopg2://postgres:S%40nha%3AForte%232026@127.0.0.1:5432/estoque_3d")

        # 3. Geração de arquivos .env (Servidor Principal + preservação de FLASK_SECRET_KEY + Estação de Bancada)
        tmp_dir = tempfile.mkdtemp(prefix="teste_wizard_env_")
        try:
            res_srv = wiz.gerar_arquivos_env(
                base_dir=tmp_dir,
                papel="servidor",
                database_url=db_url,
                gemini_api_key="AIzaTestePro123",
                flask_port=5000,
            )
            secret_1 = res_srv["secret_key"]
            token_1 = res_srv["internal_event_token"]
            self.assertEqual(len(secret_1), 64)
            self.assertEqual(len(token_1), 64)
            self.assertNotEqual(secret_1, token_1)
            self.assertFalse(res_srv["secret_preservada"])
            env_srv = os.path.join(tmp_dir, "ServidorEstoque", ".env")
            env_kan = os.path.join(tmp_dir, "PainelKanban", ".env")
            self.assertTrue(os.path.isfile(env_srv))
            self.assertTrue(os.path.isfile(env_kan))
            self.assertEqual(wiz.ler_valor_env(env_srv, "FLASK_SECRET_KEY"), secret_1)
            self.assertEqual(wiz.ler_valor_env(env_srv, "INTERNAL_EVENT_TOKEN"), token_1)
            # PainelKanban/.env recebe apenas INTERNAL_EVENT_TOKEN e NUNCA FLASK_SECRET_KEY (C5)
            self.assertEqual(wiz.ler_valor_env(env_kan, "FLASK_SECRET_KEY"), "")
            self.assertEqual(wiz.ler_valor_env(env_kan, "INTERNAL_EVENT_TOKEN"), token_1)
            self.assertEqual(wiz.ler_valor_env(env_srv, "SERVER_URL"), "http://127.0.0.1:5000")
            self.assertEqual(wiz.ler_valor_env(env_srv, "GEMINI_API_KEY"), "AIzaTestePro123")
            self.assertEqual(wiz.ler_valor_env(env_srv, "DATABASE_URL"), db_url)

            # Re-execução deve preservar exatamente a mesma FLASK_SECRET_KEY
            res_srv2 = wiz.gerar_arquivos_env(
                base_dir=tmp_dir,
                papel="servidor",
                database_url=db_url,
                gemini_api_key="",
            )
            self.assertTrue(res_srv2["secret_preservada"])
            self.assertEqual(res_srv2["secret_key"], secret_1)

            # Estação de Bancada grava apenas PainelKanban/.env com IP LAN do servidor
            tmp_est = os.path.join(tmp_dir, "estacao")
            res_est = wiz.gerar_arquivos_env(
                base_dir=tmp_est,
                papel="estacao",
                server_url="192.168.15.42",
            )
            self.assertEqual(len(res_est["arquivos_escritos"]), 1)
            self.assertTrue(res_est["arquivos_escritos"][0].endswith(os.path.join("PainelKanban", ".env")))
            self.assertEqual(wiz.ler_valor_env(res_est["arquivos_escritos"][0], "SERVER_URL"), "http://192.168.15.42:5000")
            self.assertFalse(os.path.exists(os.path.join(tmp_est, "ServidorEstoque", ".env")))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # 4. Geração de QR Code PIL (qrcode + Pillow)
        qr_img = wiz.gerar_imagem_qrcode_pil("http://192.168.15.42:5000", tamanho_px=180)
        self.assertEqual(qr_img.size, (180, 180))
        self.assertEqual(qr_img.mode, "RGB")

        # 5. validar_pacote_cliente_limpo() permite AssistenteInstalacao.exe e bloqueia vazamentos
        tmp_pkg = tempfile.mkdtemp(prefix="teste_pacote_cliente_")
        try:
            os.makedirs(os.path.join(tmp_pkg, "ServidorEstoque"), exist_ok=True)
            os.makedirs(os.path.join(tmp_pkg, "PainelKanban"), exist_ok=True)
            for rel in (
                "AssistenteInstalacao.exe",
                "AtualizadorEstoque.exe",
                ".env.example",
                os.path.join("ServidorEstoque", "ServidorEstoque.exe"),
                os.path.join("PainelKanban", "PainelKanban.exe"),
            ):
                with open(os.path.join(tmp_pkg, rel), "wb") as f:
                    f.write(b"OK")

            self.assertTrue(bld.validar_pacote_cliente_limpo(tmp_pkg))

            # Bloqueia .env pré-preenchido dentro de subpasta
            env_vazado = os.path.join(tmp_pkg, "ServidorEstoque", ".env")
            with open(env_vazado, "w", encoding="utf-8") as f:
                f.write("FLASK_SECRET_KEY=segredo\n")
            with self.assertRaises(RuntimeError):
                bld.validar_pacote_cliente_limpo(tmp_pkg)
            os.remove(env_vazado)

            # Bloqueia *.pem
            pem_vazado = os.path.join(tmp_pkg, "private_license_key.pem")
            with open(pem_vazado, "w", encoding="utf-8") as f:
                f.write("-----BEGIN PRIVATE KEY-----")
            with self.assertRaises(RuntimeError):
                bld.validar_pacote_cliente_limpo(tmp_pkg)
            os.remove(pem_vazado)

            # Bloqueia _fornecedor_privado/
            pasta_priv = os.path.join(tmp_pkg, "_fornecedor_privado")
            os.makedirs(pasta_priv, exist_ok=True)
            with self.assertRaises(RuntimeError):
                bld.validar_pacote_cliente_limpo(tmp_pkg)
            shutil.rmtree(pasta_priv)

            # Limpo novamente após remoção dos itens proibidos
            self.assertTrue(bld.validar_pacote_cliente_limpo(tmp_pkg))
        finally:
            shutil.rmtree(tmp_pkg, ignore_errors=True)

    def test_21_identidade_maancore_discreta_e_tema_original(self):
        """Valida preservação do tema original (#0F766E/#EA580C), ícones Maancore, assinatura discreta e metadados"""
        import shutil
        import tempfile
        import config
        import build_executables as bld
        from core.licensing import obter_marca_dagua_licenca

        # 1. Tema original do produto preservado intacto (Petrol Emerald & Orange Light)
        self.assertEqual(config.COR_PRIMARIA, "#0F766E")
        self.assertEqual(config.COR_PRIMARIA_HOVER, "#115E59")
        self.assertEqual(config.COR_DESTAQUE, "#EA580C")
        self.assertEqual(config.COR_DESTAQUE_HOVER, "#C2410C")
        self.assertEqual(config.COR_FUNDO, "#F4F7F6")
        self.assertEqual(config.COR_TEXTO, "#0F172A")

        # 2. Metadados corporativos Maancore e marca d'água dinâmica
        self.assertEqual(config.COMPANY_NAME, "Maancore")
        self.assertEqual(config.BRAND_DISPLAY, "maancore")
        self.assertEqual(config.BRAND_SLOGAN, "O núcleo por trás do seu software.")
        self.assertEqual(config.APP_COPYRIGHT, "Copyright (c) 2026 Maancore. Todos os direitos reservados.")

        wm_trial = obter_marca_dagua_licenca({"status": "trial"})
        self.assertEqual(wm_trial, "maancore • O núcleo por trás do seu software. (Avaliação)")
        wm_exp = obter_marca_dagua_licenca({"status": "expirada"})
        self.assertEqual(wm_exp, "maancore • O núcleo por trás do seu software. (Avaliação)")
        wm_lic = obter_marca_dagua_licenca({
            "status": "ativa",
            "cliente": "Fazenda 3D Alpha",
            "cnpj": "12.345.678/0001-90",
        })
        self.assertEqual(wm_lic, "maancore • Licenciado para Fazenda 3D Alpha (CNPJ: 12.345.678/0001-90)")

        # 3. Assets oficiais Maancore (SVG + PNG + ICO) e rotas Web
        root = os.path.dirname(__file__)
        self.assertTrue(os.path.isfile(os.path.join(root, "assets", "maancore_logo.svg")))
        self.assertTrue(os.path.isfile(os.path.join(root, "assets", "maancore_icon.png")))
        self.assertTrue(os.path.isfile(os.path.join(root, "assets", "app.ico")))

        r_svg = self.client.get("/assets/maancore_logo.svg")
        self.assertEqual(r_svg.status_code, 200)
        self.assertIn("image/svg+xml", r_svg.content_type)
        self.assertIn("#7C3AED", r_svg.data.decode("utf-8"))

        # 4. Templates Web mantêm cores originais (#0F766E/#EA580C/#F4F7F6) + apenas selo discreto e marca d'água sutil
        html_tab = self.client.get("/").data.decode("utf-8")
        self.assertIn("#0F766E", html_tab)
        self.assertIn("#EA580C", html_tab)
        self.assertIn("#F4F7F6", html_tab)
        self.assertIn("maancore-corner-sig", html_tab)
        self.assertIn("maancore-bg-watermark", html_tab)
        self.assertIn("opacity: 0.42", html_tab)
        self.assertIn("opacity: 0.03", html_tab)

        html_ti = self.client.get("/ti/login").data.decode("utf-8")
        self.assertIn("--primary: #0F766E", html_ti)
        self.assertIn("--accent: #EA580C", html_ti)
        self.assertIn("--bg: #F4F7F6", html_ti)
        self.assertIn("maancore-corner-sig", html_ti)
        self.assertIn("maancore-bg-watermark", html_ti)

        # 5. Metadados Windows VSVersionInfo no build_executables.py
        tmp_vf_dir = tempfile.mkdtemp(prefix="teste_maancore_vf_")
        try:
            vf_path = os.path.join(tmp_vf_dir, "version_test.txt")
            bld.gerar_version_file_windows("PainelKanban", "Maancore — Painel Kanban", vf_path)
            with open(vf_path, "r", encoding="utf-8") as f_vf:
                conteudo_vf = f_vf.read()
            self.assertIn("StringStruct('CompanyName', 'Maancore')", conteudo_vf)
            self.assertIn(config.APP_COPYRIGHT, conteudo_vf)
            self.assertIn(config.APP_NAME, conteudo_vf)
        finally:
            shutil.rmtree(tmp_vf_dir, ignore_errors=True)

    def test_22_planos_pro_scale_e_enterprise_entitlements(self):
        """Valida limites e entitlements de PRO (15 imp), SCALE (35 imp + IA, sem X-API-Key) e ENTERPRISE (ilimitado + X-API-Key/Webhooks)"""
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from database import Impressora, salvar_config
        from core.licensing import (
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            obter_machine_id,
            recurso_habilitado,
            validar_e_salvar_licenca,
            validar_limite_impressoras,
        )

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        hw_id = obter_machine_id()
        validade = (date.today() + timedelta(days=120)).isoformat()

        # Garante sessão administrativa /ti ativa com CSRF (Master criado no test_19: novo.master / NovoMaster@2026)
        r_login = self.client.post("/ti/login", json={"usuario": "novo.master", "senha": "NovoMaster@2026"})
        self.assertEqual(r_login.status_code, 200)
        csrf_hdr = {"X-CSRF-Token": r_login.get_json()["csrf_token"]}

        key_rw, _ = gerar_api_key("Chave Planos Scale", escopo="read_write", criado_por="novo.master")
        api_hdr = {"X-API-Key": key_rw}

        with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
            # 1) PLANO PRO: permite até 15 impressoras ativas e bloqueia a 16ª (HTTP 403)
            chave_pro = assinar_chave_licenca({
                "cliente": "Fazenda Pro 15",
                "cnpj": "11.111.111/0001-11",
                "plano": "PRO",
                "expira_em": validade,
                "machine_id": hw_id,
            }, priv_key)
            st_pro = validar_e_salvar_licenca(chave_pro, operador="novo.master", origem="DESKTOP")
            self.assertEqual(st_pro["plano"], "PRO")
            self.assertEqual(st_pro["max_impressoras"], 15)
            self.assertTrue(recurso_habilitado("analise_ia", st_pro))
            self.assertFalse(recurso_habilitado("api_externa", st_pro))

            with get_db() as db:
                ativas_ini = len(db.execute(select(Impressora).where(Impressora.ativo == True)).scalars().all())
            for n in range(ativas_ini + 1, 16):
                r_add = self.client.post("/api/ti/impressoras", json={
                    "codigo": f"PRO-IMP-{n:02d}",
                    "nome": f"Impressora PRO #{n:02d}",
                    "tecnologia": "FDM",
                }, headers=csrf_hdr)
                self.assertEqual(r_add.status_code, 201, f"Falha ao cadastrar impressora #{n} no PRO")

            # 16ª impressora bloqueada no PRO (403)
            r_16_pro = self.client.post("/api/ti/impressoras", json={
                "codigo": "PRO-IMP-16",
                "nome": "Impressora 16 Bloqueada no PRO",
                "tecnologia": "FDM",
            }, headers=csrf_hdr)
            self.assertEqual(r_16_pro.status_code, 403)

            # 2) PLANO SCALE: permite até 35 impressoras, bloqueia a 36ª (403), habilita IA e bloqueia X-API-Key (403)
            chave_scale = assinar_chave_licenca({
                "cliente": "Fazenda Scale 35",
                "cnpj": "22.222.222/0001-22",
                "plano": "SCALE",
                "expira_em": validade,
                "machine_id": hw_id,
            }, priv_key)
            st_scale = validar_e_salvar_licenca(chave_scale, operador="novo.master", origem="DESKTOP")
            self.assertEqual(st_scale["plano"], "SCALE")
            self.assertEqual(st_scale["plano_nome"], "Scale")
            self.assertEqual(st_scale["max_impressoras"], 35)
            self.assertEqual(st_scale["limite_impressoras_texto"], "Até 35 impressoras")
            self.assertTrue(recurso_habilitado("analise_ia", st_scale))
            self.assertFalse(recurso_habilitado("api_externa", st_scale))
            self.assertFalse(recurso_habilitado("webhooks", st_scale))
            self.assertTrue(validar_limite_impressoras(34, st_scale)[0])
            self.assertFalse(validar_limite_impressoras(35, st_scale)[0])

            # GET /api/v1/licenca e /ti reconhecem SCALE e exibem "Até 35 impressoras"
            r_lic_v1 = self.client.get("/api/v1/licenca")
            self.assertEqual(r_lic_v1.status_code, 200)
            lic_v1 = r_lic_v1.get_json()["licenca"]
            self.assertEqual(lic_v1["plano"], "SCALE")
            self.assertEqual(lic_v1["limite_impressoras_texto"], "Até 35 impressoras")

            html_ti_scale = self.client.get("/ti").data.decode("utf-8")
            self.assertIn("Scale", html_ti_scale)
            self.assertIn("Até 35 impressoras", html_ti_scale)

            # Cadastra da 16ª até a 35ª impressora sob SCALE (todas 201)
            for n in range(16, 36):
                r_add = self.client.post("/api/ti/impressoras", json={
                    "codigo": f"SCL-IMP-{n:02d}",
                    "nome": f"Impressora SCALE #{n:02d}",
                    "tecnologia": "FDM",
                }, headers=csrf_hdr)
                self.assertEqual(r_add.status_code, 201, f"Falha ao cadastrar impressora #{n} no SCALE")

            # 36ª impressora bloqueada no SCALE (403)
            r_36_scale = self.client.post("/api/ti/impressoras", json={
                "codigo": "SCL-IMP-36",
                "nome": "Impressora 36 Bloqueada no SCALE",
                "tecnologia": "FDM",
            }, headers=csrf_hdr)
            self.assertEqual(r_36_scale.status_code, 403)

            # Endpoints externos X-API-Key bloqueados no SCALE (403)
            self.assertEqual(self.client.get("/api/v1/produtos", headers=api_hdr).status_code, 403)
            self.assertEqual(self.client.post("/api/v1/webhooks", json={
                "nome": "WH Scale Bloqueado",
                "url": "https://example.com/hook",
                "eventos": ["pedido.criado"],
            }, headers=api_hdr).status_code, 403)

            # 3) PLANO ENTERPRISE: libera >35 impressoras e habilita X-API-Key / Webhooks
            chave_ent = assinar_chave_licenca({
                "cliente": "Industria 3D Enterprise",
                "cnpj": "33.333.333/0001-33",
                "plano": "ENTERPRISE",
                "expira_em": validade,
                "machine_id": hw_id,
            }, priv_key)
            st_ent = validar_e_salvar_licenca(chave_ent, operador="novo.master", origem="DESKTOP")
            self.assertEqual(st_ent["plano"], "ENTERPRISE")
            self.assertIsNone(st_ent["max_impressoras"])
            self.assertTrue(recurso_habilitado("analise_ia", st_ent))
            self.assertTrue(recurso_habilitado("api_externa", st_ent))
            self.assertTrue(recurso_habilitado("webhooks", st_ent))

            # 36ª impressora liberada no ENTERPRISE (201) + X-API-Key + Webhooks liberados
            r_36_ent = self.client.post("/api/v1/impressoras", json={
                "codigo": "ENT-IMP-36",
                "nome": "Impressora 36 Liberada no ENTERPRISE",
                "tecnologia": "SLA",
            }, headers=api_hdr)
            self.assertEqual(r_36_ent.status_code, 201)
            self.assertEqual(self.client.get("/api/v1/produtos", headers=api_hdr).status_code, 200)
            r_wh_ent = self.client.post("/api/v1/webhooks", json={
                "nome": "WH Enterprise Liberado",
                "url": "https://example.com/hook-enterprise",
                "eventos": ["pedido.criado"],
            }, headers=api_hdr)
            self.assertEqual(r_wh_ent.status_code, 201)

        # Limpa sessão e restaura estado neutro
        self.client.post("/ti/logout")
        salvar_config("licenca_chave", "")
        invalidar_cache_licenca()

    def test_23_pipeline_release_e_updater_zero_friction(self):
        """Valida scripts/publicar_release.py, updater.py (local/GitHub/SHA-256/preservação) e regras permanentes"""
        import shutil
        import tempfile
        import zipfile
        import scripts.publicar_release as rel
        import updater

        # 1. Version bump SemVer (patch, minor, major, explícita e rejeição inválida)
        self.assertEqual(rel.calcular_nova_versao("2.0.0", bump="patch"), "2.0.1")
        self.assertEqual(rel.calcular_nova_versao("2.0.1", bump="minor"), "2.1.0")
        self.assertEqual(rel.calcular_nova_versao("2.1.0", bump="major"), "3.0.0")
        self.assertEqual(rel.calcular_nova_versao("2.0.0", versao_explicita="v2.5.3"), "2.5.3")
        with self.assertRaises(ValueError):
            rel.calcular_nova_versao("2.0.0", versao_explicita="versao-invalida")

        # 2. Comparação SemVer e preservação estrita no updater.py
        self.assertEqual(updater.comparar_versoes_semver("2.0.1", "2.0.0"), 1)
        self.assertEqual(updater.comparar_versoes_semver("2.0.0", "2.0.0"), 0)
        self.assertEqual(updater.comparar_versoes_semver("1.9.9", "2.0.0"), -1)
        self.assertTrue(updater.deve_preservar_caminho(".env"))
        self.assertTrue(updater.deve_preservar_caminho("ServidorEstoque/.env"))
        self.assertTrue(updater.deve_preservar_caminho("license.lic"))
        self.assertTrue(updater.deve_preservar_caminho("ServidorEstoque/license.lic"))
        self.assertTrue(updater.deve_preservar_caminho("backups/snap.json"))
        self.assertTrue(updater.deve_preservar_caminho("Requisicoes_Exportadas/rel.xlsx"))
        self.assertTrue(updater.deve_preservar_caminho("Requisicoes_Rede/rel.xlsx"))
        self.assertTrue(updater.deve_preservar_caminho("sistema.log"))
        self.assertFalse(updater.deve_preservar_caminho("PainelKanban/PainelKanban.exe"))

        # 3. Empacotamento ZIP seguro, SHA-256, detecção local, bloqueio de adulteração e extração segura
        tmp_dir = tempfile.mkdtemp(prefix="teste_release_updater_")
        try:
            pacote_src = os.path.join(tmp_dir, "Pacote_Cliente")
            dist_out = os.path.join(tmp_dir, "dist")
            destino_cli = os.path.join(tmp_dir, "cliente_instalado")
            os.makedirs(os.path.join(pacote_src, "ServidorEstoque", "_internal"), exist_ok=True)
            os.makedirs(os.path.join(pacote_src, "PainelKanban", "_internal"), exist_ok=True)
            os.makedirs(os.path.join(destino_cli, "ServidorEstoque"), exist_ok=True)
            os.makedirs(os.path.join(destino_cli, "backups"), exist_ok=True)

            # Binários legítimos + arquivos sensíveis que NUNCA devem entrar no ZIP
            with open(os.path.join(pacote_src, "ServidorEstoque", "ServidorEstoque.exe"), "wb") as f:
                f.write(b"BINARIO_SERVIDOR_V201")
            with open(os.path.join(pacote_src, "PainelKanban", "PainelKanban.exe"), "wb") as f:
                f.write(b"BINARIO_KANBAN_V201")
            for proibido in (
                os.path.join(pacote_src, "ServidorEstoque", ".env"),
                os.path.join(pacote_src, "ServidorEstoque", ".env.example"),
                os.path.join(pacote_src, "ServidorEstoque", "license.lic"),
                os.path.join(pacote_src, "PainelKanban", "segredo.pem"),
                os.path.join(pacote_src, "PainelKanban", "vazado.py"),
            ):
                with open(proibido, "w", encoding="utf-8") as f:
                    f.write("NAO_EMPACOTAR")

            res_pkg = rel.empacotar_release_zip(
                versao="2.0.1",
                notes="Teste automatizado de release",
                pacote_cliente_dir=pacote_src,
                dist_dir=dist_out,
            )
            self.assertTrue(os.path.isfile(res_pkg["zip_path"]))
            self.assertTrue(os.path.isfile(res_pkg["latest_zip_path"]))
            self.assertTrue(os.path.isfile(res_pkg["manifest_path"]))
            self.assertEqual(os.path.basename(res_pkg["zip_path"]), "Maancore_Update_v2.0.1.zip")
            self.assertEqual(os.path.basename(res_pkg["latest_zip_path"]), "Maancore_Update_LATEST.zip")

            # Garante exclusão estrita de .env, .env.example, license.lic, .pem e .py dentro do ZIP
            with zipfile.ZipFile(res_pkg["zip_path"], "r") as zf:
                nomes_zip = set(zf.namelist())
            self.assertIn("ServidorEstoque/ServidorEstoque.exe", nomes_zip)
            self.assertIn("PainelKanban/PainelKanban.exe", nomes_zip)
            self.assertIn("manifest.json", nomes_zip)
            self.assertFalse(any(n.endswith((".env", ".env.example", "license.lic", ".pem", ".py")) for n in nomes_zip))

            # Detecção prioritária de ZIP local (override offline)
            zip_detectado = updater.localizar_zip_atualizacao_local(dist_out)
            self.assertIsNotNone(zip_detectado)
            self.assertTrue(zip_detectado.endswith(".zip"))

            # Validação criptográfica SHA-256 (ZIP + manifesto interno) passa para pacote íntegro
            man = updater.verificar_integridade_zip(
                res_pkg["zip_path"],
                expected_zip_sha256=res_pkg["zip_sha256"],
                exigir_assinatura=False,
            )
            self.assertEqual(man["version"], "2.0.1")

            # Rejeita hash ZIP incorreto
            with self.assertRaises(ValueError):
                updater.verificar_integridade_zip(
                    res_pkg["zip_path"],
                    expected_zip_sha256="0" * 64,
                    exigir_assinatura=False,
                )

            # Rejeita pacote adulterado internamente
            zip_adulterado = os.path.join(tmp_dir, "Maancore_Update_adulterado.zip")
            with zipfile.ZipFile(res_pkg["zip_path"], "r") as z_in, zipfile.ZipFile(zip_adulterado, "w") as z_out:
                for info in z_in.infolist():
                    dados = z_in.read(info.filename)
                    if info.filename == "ServidorEstoque/ServidorEstoque.exe":
                        dados = b"BINARIO_CORROMPIDO"
                    z_out.writestr(info, dados)
            with self.assertRaises(ValueError):
                updater.verificar_integridade_zip(zip_adulterado, exigir_assinatura=False)

            # Extração segura preserva .env, license.lic e backups do cliente
            with open(os.path.join(destino_cli, ".env"), "w", encoding="utf-8") as f:
                f.write("DATABASE_URL=PRODUCAO_CLIENTE")
            with open(os.path.join(destino_cli, "license.lic"), "w", encoding="utf-8") as f:
                f.write("LICENCA_CLIENTE_INTACTA")
            with open(os.path.join(destino_cli, "backups", "anterior.json"), "w", encoding="utf-8") as f:
                f.write("BACKUP_CLIENTE_INTACTO")

            res_ext = updater.extrair_zip_atualizacao_segura(res_pkg["zip_path"], destino_cli)
            self.assertEqual(res_ext["erros"], [])
            self.assertIn("ServidorEstoque/ServidorEstoque.exe", res_ext["copiados"])
            self.assertIn("PainelKanban/PainelKanban.exe", res_ext["copiados"])
            with open(os.path.join(destino_cli, ".env"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "DATABASE_URL=PRODUCAO_CLIENTE")
            with open(os.path.join(destino_cli, "license.lic"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "LICENCA_CLIENTE_INTACTA")
            with open(os.path.join(destino_cli, "ServidorEstoque", "ServidorEstoque.exe"), "rb") as f:
                self.assertEqual(f.read(), b"BINARIO_SERVIDOR_V201")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_24_cota_starter_camada_banco_desktop_e_api(self):
        """Valida bloqueio estrito de cota STARTER (máx 5) na camada ORM (Desktop), reativação, Flask API e gerador"""
        import ast
        import base64
        import json
        import sys
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from database import Impressora, LimitePlanoExcedidoError, contar_impressoras_ativas, salvar_config
        from core.licensing import (
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            obter_limite_impressoras,
            obter_machine_id,
            validar_e_salvar_licenca,
        )

        # 1. obter_limite_impressoras ignora overrides obsoletos (0 / None) em qualquer plano não-ENTERPRISE
        self.assertEqual(obter_limite_impressoras({"plano": "TRIAL", "max_impressoras": 0}), 3)
        self.assertEqual(obter_limite_impressoras({"plano": "TRIAL", "max_impressoras": None}), 3)
        self.assertEqual(obter_limite_impressoras({"plano": "STARTER", "max_impressoras": 0}), 5)
        self.assertEqual(obter_limite_impressoras({"plano": "STARTER", "max_impressoras": None}), 5)
        self.assertEqual(obter_limite_impressoras({"plano": "PRO", "max_impressoras": 0}), 15)
        self.assertEqual(obter_limite_impressoras({"plano": "SCALE", "max_impressoras": None}), 35)
        self.assertIsNone(obter_limite_impressoras({"plano": "ENTERPRISE", "max_impressoras": 0}))
        self.assertIsNone(obter_limite_impressoras({"plano": "ENTERPRISE", "max_impressoras": None}))

        # 2. Gerador privado embute max_impressoras exato (isolado por padrão — REQ-006)
        if os.getenv("RUN_FORNECEDOR_PRIVADO_TESTS") != "1":
            self.skipTest("Execução de _fornecedor_privado/ isolada por padrão (defina RUN_FORNECEDOR_PRIVADO_TESTS=1 para habilitar).")
        forn_dir = os.path.join(os.path.dirname(__file__), "_fornecedor_privado")
        if forn_dir not in sys.path:
            sys.path.insert(0, forn_dir)
        import gerador_licencas as gl

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        hw_id = obter_machine_id()
        validade = (date.today() + timedelta(days=90)).isoformat()

        with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
            for plano_check, esperado_payload, esperado_runtime in (
                ("STARTER", 5, 5),
                ("PRO", 15, 15),
                ("SCALE", 35, 35),
                ("ENTERPRISE", 0, None),
            ):
                chave_gen, val_gen = gl.gerar_licenca_assinada(
                    cliente=f"Cliente {plano_check}",
                    plano=plano_check,
                    dias_validade=90,
                    machine_id=hw_id,
                    priv_key=priv_key,
                    salvar_historico=False,
                )
                payload_b64 = chave_gen.split(".")[1]
                payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
                payload_raw = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
                self.assertEqual(payload_raw["max_impressoras"], esperado_payload)
                self.assertEqual(val_gen["max_impressoras"], esperado_runtime)

            # 3. Ativa licença STARTER (inclusive testando payload legado com max_impressoras=0 ignorado)
            chave_starter_legada = assinar_chave_licenca({
                "cliente": "Fazenda Starter 5",
                "plano": "STARTER",
                "max_impressoras": 0,  # override obsoleto que DEVE ser ignorado -> limite estrito = 5
                "expira_em": validade,
                "machine_id": hw_id,
            }, priv_key)
            st_starter = validar_e_salvar_licenca(chave_starter_legada, operador="novo.master", origem="DESKTOP")
            self.assertEqual(st_starter["plano"], "STARTER")
            self.assertEqual(st_starter["max_impressoras"], 5)

            # Desativa todas as impressoras existentes para testar exatamente de 0 até 5 -> bloqueio na 6ª
            with get_db() as db:
                for imp_ex in db.execute(select(Impressora)).scalars().all():
                    imp_ex.ativo = False
            self.assertEqual(contar_impressoras_ativas(), 0)

            # 4. Caminho Desktop (database.py ORM direto): 5 impressoras passam, 6ª bloqueada por before_insert
            for idx in range(1, 6):
                with get_db() as db:
                    db.add(Impressora(
                        codigo=f"ST-DESK-{idx:02d}",
                        nome=f"Starter Desktop #{idx:02d}",
                        tecnologia="FDM",
                        ativo=True,
                    ))
            self.assertEqual(contar_impressoras_ativas(), 5)

            with self.assertRaises(LimitePlanoExcedidoError) as ctx_desk:
                with get_db() as db:
                    db.add(Impressora(
                        codigo="ST-DESK-06",
                        nome="Starter Desktop 6 Bloqueada",
                        tecnologia="FDM",
                        ativo=True,
                    ))
            self.assertIn("STARTER", str(ctx_desk.exception))
            self.assertIn("5", str(ctx_desk.exception))
            self.assertEqual(contar_impressoras_ativas(), 5)

            # 5. Caminho Flask Web/API (/api/ti/impressoras): 6ª bloqueada com HTTP 403
            r_login = self.client.post("/ti/login", json={"usuario": "novo.master", "senha": "NovoMaster@2026"})
            self.assertEqual(r_login.status_code, 200)
            csrf_hdr = {"X-CSRF-Token": r_login.get_json()["csrf_token"]}

            r_6_api = self.client.post("/api/ti/impressoras", json={
                "codigo": "ST-API-06",
                "nome": "Starter API 6 Bloqueada",
                "tecnologia": "FDM",
            }, headers=csrf_hdr)
            self.assertEqual(r_6_api.status_code, 403)
            self.assertIn("STARTER", r_6_api.get_json().get("message", ""))

            # 6. Desativa 1 impressora -> API cadastra a 5ª ativa (201) -> reativar a inativa via ORM bloqueia (before_update)
            with get_db() as db:
                imp_desativada = db.execute(select(Impressora).where(Impressora.codigo == "ST-DESK-05")).scalar_one()
                imp_desativada.ativo = False
                imp_desativada_id = imp_desativada.id
            self.assertEqual(contar_impressoras_ativas(), 4)

            r_5_api = self.client.post("/api/ti/impressoras", json={
                "codigo": "ST-API-05",
                "nome": "Starter API 5 Permitida",
                "tecnologia": "FDM",
            }, headers=csrf_hdr)
            self.assertEqual(r_5_api.status_code, 201)
            self.assertEqual(contar_impressoras_ativas(), 5)

            with self.assertRaises(LimitePlanoExcedidoError):
                with get_db() as db:
                    imp_reativar = db.execute(select(Impressora).where(Impressora.id == imp_desativada_id)).scalar_one()
                    imp_reativar.ativo = True
            self.assertEqual(contar_impressoras_ativas(), 5)

        # 7. AST do desktop_app.py: cadastrar_impressora_desktop e alternar_impressora_desktop tratam LimitePlanoExcedidoError
        with open(os.path.join(os.path.dirname(__file__), "desktop_app.py"), "r", encoding="utf-8") as f:
            tree_desk = ast.parse(f.read())
        funcs_desk = {
            n.name: ast.unparse(n)
            for n in ast.walk(tree_desk)
            if isinstance(n, ast.FunctionDef)
            and n.name in ("cadastrar_impressora_desktop", "alternar_impressora_desktop")
        }
        self.assertIn("LimitePlanoExcedidoError", funcs_desk["cadastrar_impressora_desktop"])
        self.assertIn("LimitePlanoExcedidoError", funcs_desk["alternar_impressora_desktop"])

        # Limpa sessão e licença de teste
        self.client.post("/ti/logout")
        salvar_config("licenca_chave", "")
        invalidar_cache_licenca()

    def test_25_revogacao_criptografica_lista_assinada_e_token(self):
        """Valida revogação criptográfica Ed25519 (revogados.json assinado, rejeição de adulteração, persistência offline e token 3DFARM-REV-)"""
        import json
        from pathlib import Path
        import shutil
        import sys
        import tempfile
        import urllib.error
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import servidor_web
        from database import salvar_config
        from core.licensing import (
            CONFIG_REVOGADA_INFO,
            CONFIG_REVOGADOS_CACHE,
            aplicar_lista_revogacao,
            assinar_chave_licenca,
            assinar_lista_revogacao,
            assinar_token_revogacao,
            carregar_revogados_arquivo_local,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            obter_machine_id,
            obter_status_licenca,
            recurso_habilitado,
            validar_e_salvar_licenca,
            validar_lista_revogacao,
        )

        if os.getenv("RUN_FORNECEDOR_PRIVADO_TESTS") != "1":
            self.skipTest("Execução de _fornecedor_privado/ isolada por padrão (defina RUN_FORNECEDOR_PRIVADO_TESTS=1 para habilitar).")
        forn_dir = os.path.join(os.path.dirname(__file__), "_fornecedor_privado")
        if forn_dir not in sys.path:
            sys.path.insert(0, forn_dir)
        import gerador_licencas as gl

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        hw_id = obter_machine_id()
        validade = (date.today() + timedelta(days=120)).isoformat()

        tmp_dir = tempfile.mkdtemp(prefix="teste_revogacao_")
        try:
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                # 1. Ativa licença SCALE válida e confirma estado ativo
                chave_scale = assinar_chave_licenca({
                    "cliente": "Fazenda Scale Revogavel",
                    "cnpj": "44.555.666/0001-77",
                    "plano": "SCALE",
                    "max_impressoras": 35,
                    "expira_em": validade,
                    "machine_id": hw_id,
                }, priv_key)
                st_ativo = validar_e_salvar_licenca(chave_scale, operador="novo.master", origem="DESKTOP")
                self.assertEqual(st_ativo["status"], "ativa")
                self.assertEqual(st_ativo["plano"], "SCALE")
                self.assertFalse(st_ativo["bloqueado"])
                self.assertTrue(recurso_habilitado("analise_ia", st_ativo))

                # 2. Rejeita revogados.json SEM assinatura ou ADULTERADO (licença SCALE permanece ativa)
                lista_sem_sig = {
                    "revoked_machine_ids": [hw_id],
                    "revoked_cnpjs": [],
                    "updated_at": "2026-11-29T18:00:00Z",
                }
                with self.assertRaises(ValueError):
                    aplicar_lista_revogacao(lista_sem_sig)

                lista_legitima_outro = assinar_lista_revogacao(["HW-0000-0001"], [], priv_key)
                lista_adulterada = dict(lista_legitima_outro)
                lista_adulterada["revoked_machine_ids"] = ["HW-0000-0001", hw_id]  # injeção sem re-assinar
                with self.assertRaises(ValueError):
                    validar_lista_revogacao(lista_adulterada)
                with self.assertRaises(ValueError):
                    aplicar_lista_revogacao(lista_adulterada)

                st_ainda_ativo = obter_status_licenca(forcar_atualizacao=True)
                self.assertEqual(st_ainda_ativo["status"], "ativa")
                self.assertFalse(st_ainda_ativo["bloqueado"])

                # 3. Fluxo completo do gerador privado em sandbox: marca 'revogada', exporta revogados.json assinado e gera token 3DFARM-REV-
                reg_tmp = Path(tmp_dir) / "clientes_emitidos.json"
                rev_tmp = Path(tmp_dir) / "revogados.json"
                gl.salvar_clientes_emitidos([
                    {
                        "emitida_em": "2026-11-29T17:00:00",
                        "cliente": "Fazenda Scale Revogavel",
                        "cnpj": "44.555.666/0001-77",
                        "plano": "SCALE",
                        "expira_em": validade,
                        "machine_id": hw_id,
                        "status": "ativa",
                    }
                ], reg_tmp)

                res_rev_gen = gl.revogar_licenca_cliente(
                    indice=0,
                    motivo="Inadimplência contratual",
                    priv_key=priv_key,
                    registros_path=reg_tmp,
                    destino_revogados=rev_tmp,
                )
                self.assertTrue(rev_tmp.is_file())
                self.assertTrue(res_rev_gen["token_revogacao"].startswith("3DFARM-REV-"))
                self.assertEqual(gl.carregar_clientes_emitidos(reg_tmp)[0]["status"], "revogada")
                self.assertIn(hw_id, res_rev_gen["revogados_data"]["revoked_machine_ids"])

                # 4. Carregar revogados.json assinado transita licença SCALE imediatamente para 'revogada' e bloqueia acesso
                res_load = carregar_revogados_arquivo_local(caminho=str(rev_tmp), origem="DESKTOP")
                self.assertIsNotNone(res_load)
                self.assertTrue(res_load["revogado_neste_servidor"])

                st_rev = obter_status_licenca(forcar_atualizacao=True)
                self.assertEqual(st_rev["status"], "revogada")
                self.assertTrue(st_rev["bloqueado"])
                self.assertEqual(st_rev["max_impressoras"], 0)
                self.assertFalse(recurso_habilitado("analise_ia", st_rev))

                # 5. Persistência offline: mesmo removendo revogados.json e limpando cache da lista, servidor segue bloqueado
                os.remove(rev_tmp)
                salvar_config(CONFIG_REVOGADOS_CACHE, "")
                invalidar_cache_licenca()
                st_offline = obter_status_licenca(forcar_atualizacao=True)
                self.assertEqual(st_offline["status"], "revogada")
                self.assertTrue(st_offline["bloqueado"])

                # 6. Token offline imediato (3DFARM-REV-...) aplicado via POST /api/ti/licenca
                salvar_config(CONFIG_REVOGADA_INFO, "")
                invalidar_cache_licenca()
                self.assertEqual(obter_status_licenca(forcar_atualizacao=True)["status"], "ativa")

                r_login = self.client.post("/ti/login", json={"usuario": "novo.master", "senha": "NovoMaster@2026"})
                self.assertEqual(r_login.status_code, 200)
                csrf_hdr = {"X-CSRF-Token": r_login.get_json()["csrf_token"]}

                # Token adulterado -> HTTP 400
                tok_valido = assinar_token_revogacao(priv_key, machine_id=hw_id, motivo="Revogação manual via /ti")
                tok_adulterado = tok_valido[:-4] + ("AAAA" if not tok_valido.endswith("AAAA") else "BBBB")
                r_bad_tok = self.client.post("/api/ti/licenca", json={"chave": tok_adulterado}, headers=csrf_hdr)
                self.assertEqual(r_bad_tok.status_code, 400)

                # Token válido -> revoga imediatamente (status == 'revogada', bloqueado == True)
                r_ok_tok = self.client.post("/api/ti/licenca", json={"chave": tok_valido}, headers=csrf_hdr)
                self.assertEqual(r_ok_tok.status_code, 200)
                lic_resp = r_ok_tok.get_json()["licenca"]
                self.assertEqual(lic_resp["status"], "revogada")
                self.assertTrue(lic_resp["bloqueado"])

                # Bloqueia cadastro de impressora quando revogada (HTTP 403 via guarda global de revogação)
                r_imp_blk = self.client.post("/api/ti/impressoras", json={
                    "codigo": "REV-IMP-01",
                    "nome": "Impressora Bloqueada Revogada",
                    "tecnologia": "FDM",
                }, headers=csrf_hdr)
                self.assertEqual(r_imp_blk.status_code, 403)

                # 7. Sincronização background registra erro de rede e retorna dict sem quebrar em fábricas offline
                with patch("core.licensing.urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
                    res_sync_off = servidor_web.sincronizar_lista_revogacao_github(repo="theuss-slv/3d-print-farm-management-system")
                self.assertIsInstance(res_sync_off, dict)
                self.assertTrue(bool(res_sync_off.get("erro")))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.client.post("/ti/logout")
            salvar_config("licenca_chave", "")
            salvar_config(CONFIG_REVOGADOS_CACHE, "")
            salvar_config(CONFIG_REVOGADA_INFO, "")
            invalidar_cache_licenca()

    def test_26_revogacao_cnpj_normalizado_github_privado_e_bloqueio_total(self):
        """Valida CNPJ formatado vs sem máscara, download privado via asset ID (octet-stream), bloqueio HTTP 403 no Flask e bloqueio no PainelKanban"""
        import ast
        import io
        import json
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import config
        from database import salvar_config
        from core.licensing import (
            CONFIG_REVOGADA_INFO,
            CONFIG_REVOGADOS_CACHE,
            aplicar_lista_revogacao,
            assinar_chave_licenca,
            assinar_lista_revogacao,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            normalizar_cnpj,
            normalizar_machine_id,
            obter_machine_id,
            sincronizar_revogados_remoto,
            validar_e_salvar_licenca,
            verificar_licenca,
        )

        # 1. Fallback padrão em config.py e normalização estrita de CNPJ / Machine ID
        self.assertEqual(config.DEFAULT_GITHUB_RELEASE_REPO, "theuss-slv/3d-print-farm-management-system")
        self.assertEqual(config.REVOCATION_RELEASE_TAG, "revocation-list")
        self.assertEqual(normalizar_cnpj("12.345.678/0001-90"), "12345678000190")
        self.assertEqual(normalizar_cnpj(" 12345678000190 "), "12345678000190")
        self.assertEqual(normalizar_machine_id("  hw-ab12-cd34  "), "HW-AB12-CD34")

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        hw_id = obter_machine_id()
        validade = (date.today() + timedelta(days=90)).isoformat()

        try:
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                # 2. Licença com CNPJ FORMATADO ("12.345.678/0001-90") e Machine ID coringa "*"
                chave_cnpj_fmt = assinar_chave_licenca({
                    "cliente": "Industria 3D CNPJ Mascarado",
                    "cnpj": "12.345.678/0001-90",
                    "plano": "SCALE",
                    "max_impressoras": 35,
                    "expira_em": validade,
                    "machine_id": "*",
                }, priv_key)
                st_ok = validar_e_salvar_licenca(chave_cnpj_fmt, operador="novo.master", origem="DESKTOP")
                self.assertEqual(st_ok["status"], "ativa")
                self.assertEqual(verificar_licenca(forcar_atualizacao=True)["status"], "ativa")

                # 3. Download privado via GitHub Releases API (tag 'revocation-list' -> asset ID + Accept: application/octet-stream + Bearer)
                # Lista contém APENAS o CNPJ SEM MÁSCARA ("12345678000190") e outro Machine ID
                lista_cnpj_puro = assinar_lista_revogacao(
                    revoked_machine_ids=["HW-9999-8888"],
                    revoked_cnpjs=["12345678000190"],
                    private_key=priv_key,
                )
                rev_bytes = json.dumps(lista_cnpj_puro).encode("utf-8")
                release_meta_bytes = json.dumps({
                    "tag_name": "revocation-list",
                    "assets": [
                        {
                            "id": 987654321,
                            "name": "revogados.json",
                            "url": "https://api.github.com/repos/theuss-slv/3d-print-farm-management-system/releases/assets/987654321",
                            "browser_download_url": "https://github.com/theuss-slv/3d-print-farm-management-system/releases/download/revocation-list/revogados.json",
                        }
                    ],
                }).encode("utf-8")

                chamadas_http = []

                class _FakeResp:
                    def __init__(self, data: bytes):
                        self._bio = io.BytesIO(data)

                    def read(self):
                        return self._bio.read()

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                def _fake_urlopen(req, timeout=10.0):
                    url = req.full_url
                    hdrs = {k.lower(): v for k, v in req.header_items()}
                    chamadas_http.append((url, hdrs))
                    if url.endswith("/releases/tags/revocation-list"):
                        return _FakeResp(release_meta_bytes)
                    if url.endswith("/releases/assets/987654321"):
                        return _FakeResp(rev_bytes)
                    raise AssertionError(f"URL inesperada: {url}")

                with patch("core.licensing.urllib.request.urlopen", side_effect=_fake_urlopen):
                    res_sync = sincronizar_revogados_remoto(
                        repo="theuss-slv/3d-print-farm-management-system",
                        token="ghp_token_privado_teste",
                        salvar_arquivo_local=False,
                    )

                self.assertTrue(res_sync["ok"])
                self.assertTrue(res_sync["revogado_neste_servidor"])
                self.assertEqual(len(chamadas_http), 2)
                self.assertTrue(chamadas_http[0][0].endswith("/releases/tags/revocation-list"))
                self.assertEqual(chamadas_http[0][1].get("authorization"), "Bearer ghp_token_privado_teste")
                self.assertTrue(chamadas_http[1][0].endswith("/releases/assets/987654321"))
                self.assertEqual(chamadas_http[1][1].get("accept"), "application/octet-stream")
                self.assertEqual(chamadas_http[1][1].get("authorization"), "Bearer ghp_token_privado_teste")

                # verificar_licenca() retorna imediatamente status == 'revogada' mesmo com CNPJ formatado vs puro
                st_rev = verificar_licenca(forcar_atualizacao=True)
                self.assertEqual(st_rev["status"], "revogada")
                self.assertTrue(st_rev["bloqueado"])

                # 4. Bloqueio HTTP 403 no Flask em TODAS as rotas operacionais e APIs (mantendo /ti acessível)
                r_root = self.client.get("/")
                self.assertEqual(r_root.status_code, 403)
                self.assertIn("Licença Revogada pela Maancore", r_root.data.decode("utf-8"))

                self.assertEqual(self.client.get("/api/produtos").status_code, 403)
                self.assertEqual(self.client.get("/api/impressoras").status_code, 403)
                self.assertEqual(self.client.post("/api/enviar_requisicao", json={}).status_code, 403)
                self.assertEqual(self.client.get("/api/v1/health").status_code, 403)

                # /ti/login e /api/ti/licenca permanecem acessíveis para ativação de nova chave
                self.assertEqual(self.client.get("/ti/login").status_code, 200)
                r_ti_lic = self.client.get("/api/ti/licenca")
                self.assertEqual(r_ti_lic.status_code, 200)
                self.assertEqual(r_ti_lic.get_json()["licenca"]["status"], "revogada")

                # 5. Caso inverso: licença com CNPJ SEM MÁSCARA revogada por entrada com CNPJ FORMATADO
                salvar_config(CONFIG_REVOGADOS_CACHE, "")
                salvar_config(CONFIG_REVOGADA_INFO, "")
                invalidar_cache_licenca()
                chave_cnpj_puro = assinar_chave_licenca({
                    "cliente": "Industria 3D Sem Mascara",
                    "cnpj": "99888777000166",
                    "plano": "PRO",
                    "max_impressoras": 15,
                    "expira_em": validade,
                    "machine_id": hw_id,
                }, priv_key)
                self.assertEqual(validar_e_salvar_licenca(chave_cnpj_puro, operador="novo.master")["status"], "ativa")
                lista_cnpj_fmt = assinar_lista_revogacao([], ["99.888.777/0001-66"], priv_key)
                aplicar_lista_revogacao(lista_cnpj_fmt)
                self.assertEqual(verificar_licenca(forcar_atualizacao=True)["status"], "revogada")

                # 6. Validação do bloqueio no PainelKanban (desktop_app.py): startup + monitor 60s + tela bloqueante
                with open(os.path.join(os.path.dirname(__file__), "desktop_app.py"), "r", encoding="utf-8") as f:
                    src_desk = f.read()
                tree_desk = ast.parse(src_desk)
                funcs_desk = {
                    n.name: ast.unparse(n)
                    for n in ast.walk(tree_desk)
                    if isinstance(n, ast.FunctionDef)
                    and n.name in (
                        "deve_bloquear_ui_revogada",
                        "tela_licenca_revogada",
                        "iniciar_monitor_revogacao_60s",
                        "tela_login",
                        "tela_admin_painel",
                        "tela_conferencia",
                        "main",
                    )
                }
                self.assertIn("INTERVALO_VERIFICACAO_REVOGACAO_MS = 60_000", src_desk)
                self.assertIn("Licença Revogada pela Maancore", funcs_desk["tela_licenca_revogada"])
                self.assertIn("INTERVALO_VERIFICACAO_REVOGACAO_MS", funcs_desk["iniciar_monitor_revogacao_60s"])
                self.assertIn("iniciar_monitor_revogacao_60s", funcs_desk["main"])
                self.assertIn("tela_licenca_revogada", funcs_desk["main"])
                for fn_guard in ("tela_login", "tela_admin_painel", "tela_conferencia"):
                    self.assertIn("deve_bloquear_ui_revogada", funcs_desk[fn_guard])
                    self.assertIn("tela_licenca_revogada", funcs_desk[fn_guard])
        finally:
            self.client.post("/ti/logout")
            salvar_config("licenca_chave", "")
            salvar_config(CONFIG_REVOGADOS_CACHE, "")
            salvar_config(CONFIG_REVOGADA_INFO, "")
            invalidar_cache_licenca()

    def test_27_remover_impressora_cota_e_desinstalador_dry_run(self):
        """Valida remoção de impressora liberando cota STARTER (+ checklists vinculados) e dry-run do uninstaller_wizard.py"""
        import ast
        import shutil
        import tempfile
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import build_executables as bld
        import uninstaller_wizard as unw
        from database import (
            ChecklistMaquina,
            Impressora,
            LimitePlanoExcedidoError,
            contar_impressoras_ativas,
            registrar_checklist_maquina,
            remover_impressora,
            salvar_config,
        )
        from core.licensing import (
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            obter_machine_id,
            validar_e_salvar_licenca,
        )

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        hw_id = obter_machine_id()
        validade = (date.today() + timedelta(days=90)).isoformat()

        # 1. Remoção de impressora com checklist vinculado sob plano STARTER (máx 5) libera vaga imediata
        try:
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                chave_st = assinar_chave_licenca({
                    "cliente": "Fazenda Starter Remocao",
                    "plano": "STARTER",
                    "max_impressoras": 5,
                    "expira_em": validade,
                    "machine_id": hw_id,
                }, priv_key)
                validar_e_salvar_licenca(chave_st, operador="novo.master", origem="DESKTOP")

                # Desativa impressoras existentes para contar exatamente de 0 até 5
                with get_db() as db:
                    for imp_ex in db.execute(select(Impressora)).scalars().all():
                        imp_ex.ativo = False

                ids_criados = []
                for idx in range(1, 6):
                    with get_db() as db:
                        nova = Impressora(
                            codigo=f"REM-ST-{idx:02d}",
                            nome=f"Impressora Removivel #{idx:02d}",
                            tecnologia="FDM",
                            ativo=True,
                        )
                        db.add(nova)
                        db.flush()
                        ids_criados.append(nova.id)

                self.assertEqual(contar_impressoras_ativas(), 5)

                # Vincula um checklist operacional à 5ª impressora para testar ausência de ForeignKeyViolation
                registrar_checklist_maquina(
                    impressora_id=ids_criados[-1],
                    operador="Operador Teste",
                    momento="pre_impressao",
                    nivel_filamento="suficiente",
                    estado_geral="aprovada",
                )

                # 6ª impressora bloqueada antes da remoção
                with self.assertRaises(LimitePlanoExcedidoError):
                    with get_db() as db:
                        db.add(Impressora(
                            codigo="REM-ST-06",
                            nome="Bloqueada Antes Remocao",
                            tecnologia="FDM",
                            ativo=True,
                        ))

                # Remove a 5ª impressora (com checklist vinculado) -> vaga liberada imediatamente
                res_rem = remover_impressora(ids_criados[-1], operador="novo.master", origem="DESKTOP")
                self.assertEqual(res_rem["codigo"], "REM-ST-05")
                self.assertEqual(res_rem["checklists_removidos"], 1)
                self.assertEqual(res_rem["total_ativas"], 4)
                self.assertEqual(contar_impressoras_ativas(), 4)

                with get_db() as db:
                    self.assertIsNone(db.execute(select(Impressora).where(Impressora.id == ids_criados[-1])).scalar_one_or_none())
                    chks_rest = db.execute(
                        select(ChecklistMaquina).where(ChecklistMaquina.impressora_id == ids_criados[-1])
                    ).scalars().all()
                    self.assertEqual(len(chks_rest), 0)

                # Agora cadastrar uma nova 5ª impressora passa normalmente!
                with get_db() as db:
                    db.add(Impressora(
                        codigo="REM-ST-NOVA",
                        nome="Nova 5a Impressora Liberada",
                        tecnologia="SLA",
                        ativo=True,
                    ))
                self.assertEqual(contar_impressoras_ativas(), 5)
        finally:
            salvar_config("licenca_chave", "")
            invalidar_cache_licenca()

        # 2. AST do desktop_app.py: botão Remover Impressora + confirmação + atualização de cota/seletor
        with open(os.path.join(os.path.dirname(__file__), "desktop_app.py"), "r", encoding="utf-8") as f:
            src_desk = f.read()
        tree_desk = ast.parse(src_desk)
        funcs_desk = {
            n.name: ast.unparse(n)
            for n in ast.walk(tree_desk)
            if isinstance(n, ast.FunctionDef) and n.name in ("tela_admin_painel", "remover_impressora_desktop")
        }
        self.assertIn("Remover Impressora", funcs_desk["tela_admin_painel"])
        self.assertIn("lbl_cota_frota", funcs_desk["tela_admin_painel"])
        self.assertIn("menu_chk_imp", funcs_desk["tela_admin_painel"])
        self.assertIn("askyesno", funcs_desk["remover_impressora_desktop"])
        self.assertIn("remover_impressora", funcs_desk["remover_impressora_desktop"])

        # 3. Trava dupla de segurança e descoberta dry-run do uninstaller_wizard.py (sem apagar nada!)
        self.assertFalse(unw.pode_habilitar_desinstalacao(False, "DESINSTALAR"))
        self.assertFalse(unw.pode_habilitar_desinstalacao(True, ""))
        self.assertFalse(unw.pode_habilitar_desinstalacao(True, "desinstalar"))
        self.assertFalse(unw.pode_habilitar_desinstalacao(True, "APAGAR"))
        self.assertTrue(unw.pode_habilitar_desinstalacao(True, "DESINSTALAR"))

        # Proteção contra exclusão de diretórios do sistema ou repositório do desenvolvedor (.git)
        self.assertFalse(unw._eh_caminho_instalacao_seguro(os.path.expanduser("~")))
        self.assertFalse(unw._eh_caminho_instalacao_seguro(os.path.dirname(__file__)))

        tmp_inst = tempfile.mkdtemp(prefix="teste_uninstaller_dryrun_")
        try:
            os.makedirs(os.path.join(tmp_inst, "ServidorEstoque"), exist_ok=True)
            os.makedirs(os.path.join(tmp_inst, "PainelKanban"), exist_ok=True)
            os.makedirs(os.path.join(tmp_inst, "backups"), exist_ok=True)
            for rel in (
                ".env",
                ".env.example",
                "license.lic",
                "AtualizadorEstoque.exe",
                "AssistenteInstalacao.exe",
                "DesinstaladorSistema.exe",
                os.path.join("ServidorEstoque", "ServidorEstoque.exe"),
                os.path.join("PainelKanban", "PainelKanban.exe"),
            ):
                with open(os.path.join(tmp_inst, rel), "wb") as fh:
                    fh.write(b"TEST")

            res_dry = unw.executar_desinstalacao_completa(base_dir=tmp_inst, dry_run=True)
            self.assertTrue(res_dry["dry_run"])
            alvos = res_dry["alvos"]
            self.assertEqual(alvos["pasta_instalacao"], os.path.abspath(tmp_inst))
            self.assertTrue(alvos["pasta_segura_para_remocao"])
            self.assertIn("ServidorEstoque.exe", alvos["processos"])
            self.assertIn("PainelKanban.exe", alvos["processos"])
            self.assertIn("AtualizadorEstoque.exe", alvos["processos"])
            self.assertIsInstance(alvos["postgresql_servicos"], list)
            self.assertIsInstance(alvos["regras_firewall"], list)
            self.assertGreaterEqual(len(alvos["itens_instalacao_detectados"]), 6)

            # Dry-run NÃO apaga nenhum arquivo
            self.assertTrue(os.path.isfile(os.path.join(tmp_inst, ".env")))
            self.assertTrue(os.path.isfile(os.path.join(tmp_inst, "DesinstaladorSistema.exe")))

            # Remove arquivos privados temporários para validar pacote limpo com os 5 executáveis
            os.remove(os.path.join(tmp_inst, ".env"))
            os.remove(os.path.join(tmp_inst, "license.lic"))
            shutil.rmtree(os.path.join(tmp_inst, "backups"))
            self.assertTrue(bld.validar_pacote_cliente_limpo(tmp_inst, exigir_executaveis=True))
        finally:
            shutil.rmtree(tmp_inst, ignore_errors=True)

    def test_28_excluir_licenca_completa_fornecedor(self):
        """Valida excluir_licenca_completa() no gerador privado: purge de clientes_emitidos, re-assinatura Ed25519 de revogados.json, exclusão de .lic/.txt e proteção de private_key.pem"""
        import ast
        from pathlib import Path
        import shutil
        import sys
        import tempfile
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core.licensing import (
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            validar_lista_revogacao,
        )

        if os.getenv("RUN_FORNECEDOR_PRIVADO_TESTS") != "1":
            self.skipTest("Execução de _fornecedor_privado/ isolada por padrão (defina RUN_FORNECEDOR_PRIVADO_TESTS=1 para habilitar).")
        forn_dir_real = os.path.join(os.path.dirname(__file__), "_fornecedor_privado")
        if forn_dir_real not in sys.path:
            sys.path.insert(0, forn_dir_real)
        import gerador_licencas as gl

        priv_key = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv_key)
        validade = (date.today() + timedelta(days=90)).isoformat()

        tmp_forn = Path(tempfile.mkdtemp(prefix="teste_excluir_licenca_"))
        try:
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                chave_a = assinar_chave_licenca({
                    "cliente": "Cliente Alpha Purge",
                    "cnpj": "11.222.333/0001-44",
                    "plano": "SCALE",
                    "max_impressoras": 35,
                    "expira_em": validade,
                    "machine_id": "HW-AAAA-1111",
                }, priv_key)
                chave_b = assinar_chave_licenca({
                    "cliente": "Cliente Beta Mantido",
                    "cnpj": "55.666.777/0001-88",
                    "plano": "PRO",
                    "max_impressoras": 15,
                    "expira_em": validade,
                    "machine_id": "HW-BBBB-2222",
                }, priv_key)

                # Arquivos protegidos que JAMAIS podem ser apagados
                for prot_name, prot_content in (
                    ("private_key.pem", "-----BEGIN PRIVATE KEY-----\nTESTE\n-----END PRIVATE KEY-----\n"),
                    ("private_license_key.pem", "-----BEGIN PRIVATE KEY-----\nTESTE2\n-----END PRIVATE KEY-----\n"),
                    ("public_key.pem", "-----BEGIN PUBLIC KEY-----\nTESTE\n-----END PUBLIC KEY-----\n"),
                    ("helper_script.py", "# HW-AAAA-1111 11222333000144\n"),
                ):
                    (tmp_forn / prot_name).write_text(prot_content, encoding="utf-8")

                reg_path = tmp_forn / "clientes_emitidos.json"
                rev_path = tmp_forn / "revogados.json"

                gl.salvar_clientes_emitidos([
                    {
                        "emitida_em": "2026-11-28T10:00:00",
                        "cliente": "Cliente Alpha Purge",
                        "cnpj": "11.222.333/0001-44",
                        "plano": "SCALE",
                        "expira_em": validade,
                        "machine_id": "HW-AAAA-1111",
                        "license_key": chave_a,
                        "status": "revogada",
                    },
                    {
                        "emitida_em": "2026-11-29T10:00:00",
                        "cliente": "Cliente Alpha Purge (Histórico)",
                        "cnpj": "11222333000144",
                        "plano": "SCALE",
                        "expira_em": validade,
                        "machine_id": "hw-aaaa-1111",
                        "license_key": chave_a,
                        "status": "ativa",
                    },
                    {
                        "emitida_em": "2026-11-29T11:00:00",
                        "cliente": "Cliente Beta Mantido",
                        "cnpj": "55.666.777/0001-88",
                        "plano": "PRO",
                        "expira_em": validade,
                        "machine_id": "HW-BBBB-2222",
                        "license_key": chave_b,
                        "status": "revogada",
                    },
                ], reg_path)

                # Gera revogados.json assinado contendo ambos os clientes revogados
                gl.exportar_lista_revogacao_assinada(priv_key=priv_key, registros_path=reg_path, destino=rev_path)
                rev_antes = validar_lista_revogacao(rev_path.read_bytes())
                self.assertIn("HW-AAAA-1111", rev_antes["revoked_machine_ids"])
                self.assertIn("HW-BBBB-2222", rev_antes["revoked_machine_ids"])

                # Arquivos exportados em subpastas emitidas/ e licencas/
                (tmp_forn / "emitidas").mkdir(exist_ok=True)
                (tmp_forn / "licencas").mkdir(exist_ok=True)
                arq_a_lic = tmp_forn / "emitidas" / "alpha_HW-AAAA-1111.lic"
                arq_a_txt = tmp_forn / "licencas" / "detalhes_cliente_alpha.txt"
                arq_a_key = tmp_forn / "alpha_backup.key"
                arq_a_json = tmp_forn / "licencas" / "meta_alpha.json"
                arq_b_lic = tmp_forn / "emitidas" / "beta_HW-BBBB-2222.lic"

                arq_a_lic.write_text(chave_a, encoding="utf-8")
                arq_a_txt.write_text("Cliente Alpha CNPJ 11.222.333/0001-44\n", encoding="utf-8")
                arq_a_key.write_text(chave_a, encoding="utf-8")
                arq_a_json.write_text('{"machine_id": "HW-AAAA-1111"}', encoding="utf-8")
                arq_b_lic.write_text(chave_b, encoding="utf-8")

                # Executa exclusão completa do Cliente Alpha (índice 0)
                res_del = gl.excluir_licenca_completa(
                    indice=0,
                    priv_key=priv_key,
                    fornecedor_dir=tmp_forn,
                    registros_path=reg_path,
                    revogados_path=rev_path,
                )
                self.assertEqual(res_del["qtd_registros_removidos"], 2)
                self.assertTrue(res_del["revogados_atualizado"])
                self.assertEqual(len(res_del["arquivos_removidos"]), 4)

                # 1. clientes_emitidos.json mantém apenas Cliente Beta
                restantes = gl.carregar_clientes_emitidos(reg_path)
                self.assertEqual(len(restantes), 1)
                self.assertEqual(restantes[0]["machine_id"], "HW-BBBB-2222")

                # 2. revogados.json removeu Alpha, manteve Beta e continua com assinatura Ed25519 válida
                rev_depois = validar_lista_revogacao(rev_path.read_bytes())
                self.assertNotIn("HW-AAAA-1111", rev_depois["revoked_machine_ids"])
                self.assertNotIn("11222333000144", rev_depois["revoked_cnpjs"])
                self.assertIn("HW-BBBB-2222", rev_depois["revoked_machine_ids"])
                self.assertIn("55666777000188", rev_depois["revoked_cnpjs"])

                # 3. Arquivos exportados de Alpha removidos; arquivo de Beta preservado
                self.assertFalse(arq_a_lic.exists())
                self.assertFalse(arq_a_txt.exists())
                self.assertFalse(arq_a_key.exists())
                self.assertFalse(arq_a_json.exists())
                self.assertTrue(arq_b_lic.is_file())

                # 4. Chaves privadas, chave pública, registros centrais e scripts .py jamais tocados
                self.assertTrue((tmp_forn / "private_key.pem").is_file())
                self.assertTrue((tmp_forn / "private_license_key.pem").is_file())
                self.assertTrue((tmp_forn / "public_key.pem").is_file())
                self.assertTrue((tmp_forn / "helper_script.py").is_file())
                self.assertTrue(reg_path.is_file())
                self.assertTrue(rev_path.is_file())
        finally:
            shutil.rmtree(tmp_forn, ignore_errors=True)

        # 5. AST do gerador_licencas.py confirma botão 'Remover Licença' e confirmação UI
        with open(os.path.join(forn_dir_real, "gerador_licencas.py"), "r", encoding="utf-8") as f:
            src_gl = f.read()
        ast.parse(src_gl)
        self.assertIn("Remover Licença", src_gl)
        self.assertIn("acao_remover_licenca", src_gl)
        self.assertIn("Licença e todos os arquivos vinculados foram removidos com sucesso.", src_gl)

    def test_29_seguranca_c1_bloqueio_override_chave_publica_env(self):
        """[REQ-001/C1] Variável de ambiente LICENSE_PUBLIC_KEY_B64 não pode sobrescrever PUBLIC_KEY_B64"""
        from datetime import date, timedelta
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core.licensing import (
            assinar_chave_licenca,
            extrair_chave_publica_b64,
            invalidar_cache_licenca,
            validar_chave_licenca,
            validar_e_salvar_licenca,
        )

        atacante_priv = Ed25519PrivateKey.generate()
        atacante_pub_b64 = extrair_chave_publica_b64(atacante_priv)
        payload_forjado = {
            "client_name": "Atacante Local",
            "plan": "ENTERPRISE",
            "max_printers": 0,
            "issued_at": date.today().isoformat(),
            "expires_at": (date.today() + timedelta(days=365)).isoformat(),
            "features": ["ia", "api_externa", "webhooks"],
            "machine_id": None,
        }
        chave_forjada = assinar_chave_licenca(payload_forjado, atacante_priv)

        # Mesmo injetando LICENSE_PUBLIC_KEY_B64 no ambiente, a assinatura forjada deve ser rejeitada
        with patch.dict(os.environ, {"LICENSE_PUBLIC_KEY_B64": atacante_pub_b64}):
            invalidar_cache_licenca()
            with self.assertRaises(ValueError):
                validar_chave_licenca(chave_forjada)

            with self.assertRaises(ValueError):
                validar_e_salvar_licenca(chave_forjada, operador="Atacante")
            invalidar_cache_licenca()

    def test_30_seguranca_c2_bloqueio_saldo_negativo_nan_inf_pesagem_zero(self):
        """[REQ-002/C2] Bloqueia saldo negativo, NaN/inf, peso_bruto negativo e pesagem líquida zero em ENTRADA/SAIDA"""
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            prod_id = prod.id
            prod.estoque_atual = 100.0
            prod.peso_carretel_vazio_g = 200.0
            db.flush()
            movs_antes = len(db.execute(select(MovimentacaoEstoque).where(MovimentacaoEstoque.produto_id == prod_id)).scalars().all())

        # 1. SAIDA maior que saldo disponível -> bloqueada
        with self.assertRaises(ValueError):
            with get_db() as db:
                movimentar_estoque(db, prod_id, "SAIDA", 150.0, "Tester C2", "Tentativa saldo negativo")

        # 2. AJUSTE com valor negativo -> bloqueado
        with self.assertRaises(ValueError):
            with get_db() as db:
                movimentar_estoque(db, prod_id, "AJUSTE", -5.0, "Tester C2", "Ajuste negativo")

        # 3. Valores não-finitos (NaN, inf, -inf) em quantidade e peso_bruto -> bloqueados
        for invalido in (float("nan"), float("inf"), float("-inf")):
            for tipo in ("ENTRADA", "SAIDA", "AJUSTE"):
                with self.assertRaises(ValueError):
                    with get_db() as db:
                        movimentar_estoque(db, prod_id, tipo, invalido, "Tester C2", "Nao finito qtd")
                with self.assertRaises(ValueError):
                    with get_db() as db:
                        movimentar_estoque(db, prod_id, tipo, 0.0, "Tester C2", "Nao finito peso", peso_bruto=invalido)

        # 4. peso_bruto negativo -> bloqueado
        with self.assertRaises(ValueError):
            with get_db() as db:
                movimentar_estoque(db, prod_id, "AJUSTE", 0.0, "Tester C2", "Peso negativo", peso_bruto=-10.0)

        # 5. Pesagem com peso_bruto <= tara (peso_liquido == 0) em ENTRADA e SAIDA -> bloqueada (sem movimento zero)
        for tipo in ("ENTRADA", "SAIDA"):
            for peso_baixo in (200.0, 150.0):
                with self.assertRaises(ValueError):
                    with get_db() as db:
                        movimentar_estoque(db, prod_id, tipo, 0.0, "Tester C2", "Pesagem zero", peso_bruto=peso_baixo)

        # Confirma que saldo e ledger não foram corrompidos
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one()
            self.assertAlmostEqual(float(prod.estoque_atual), 100.0, places=4)
            movs_depois = len(db.execute(select(MovimentacaoEstoque).where(MovimentacaoEstoque.produto_id == prod_id)).scalars().all())
            self.assertEqual(movs_depois, movs_antes)

            # 6. Regressão positiva: AJUSTE com peso_bruto == tara (carretel vazio) zera estoque para 0.0
            mov_zero, saldo_zero = movimentar_estoque(db, prod_id, "AJUSTE", 0.0, "Tester C2", "Carretel vazio", peso_bruto=200.0)
            self.assertAlmostEqual(saldo_zero, 0.0, places=4)
            self.assertEqual(mov_zero.tipo, "AJUSTE")
            # Restaura saldo para não interferir em outros testes
            prod.estoque_atual = 1000.0

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_31_seguranca_c3_bloqueio_baixa_dupla_e_transicoes_invalidas_pedido(self, _mock_ent):
        """[REQ-003/C3] Impede baixa dupla (realizado -> pendente -> realizado), reabertura de cancelado e saldo negativo via pedido"""
        api_key, _ = gerar_api_key("Chave Teste C3", escopo="read_write", criado_por="teste")
        headers = {"X-API-Key": api_key}

        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-002")).scalar_one()
            prod_id = prod.id
            prod_cod = prod.codigo_interno
            prod.estoque_atual = 500.0

        # Cria pedido de 120g via endpoint de requisição do tablet
        r_ped = self.client.post(
            "/api/enviar_requisicao",
            json={
                "setor": "Fazenda FDM (Impressão)",
                "solicitante": "Operador C3",
                "itens": [{"produto_id": prod_id, "codigo": prod_cod, "descricao": "PLA Branco", "qtd": 120.0}],
            },
        )
        self.assertIn(r_ped.status_code, (200, 201))
        pedido_id = r_ped.get_json()["pedido_id"]

        # 1. pendente -> realizado: baixa 1x (500 -> 380)
        r_ok = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", headers=headers, json={"status": "realizado", "operador": "Op1"})
        self.assertEqual(r_ok.status_code, 200)
        with get_db() as db:
            self.assertAlmostEqual(float(db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one().estoque_atual), 380.0, places=4)

        # 2. Tentativas de regressão (realizado -> pendente / realizado -> em_separacao) -> HTTP 409
        for status_proibido in ("pendente", "em_separacao"):
            r_bloq = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", headers=headers, json={"status": status_proibido, "operador": "Op1"})
            self.assertEqual(r_bloq.status_code, 409)

        # 3. Idempotência: realizado -> realizado -> HTTP 200 sem segunda baixa
        r_idem = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", headers=headers, json={"status": "realizado", "operador": "Op1"})
        self.assertEqual(r_idem.status_code, 200)
        with get_db() as db:
            self.assertAlmostEqual(float(db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one().estoque_atual), 380.0, places=4)

        # 4. realizado -> cancelado: estorna 1x (380 -> 500)
        r_canc = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", headers=headers, json={"status": "cancelado", "operador": "Op1"})
        self.assertEqual(r_canc.status_code, 200)
        with get_db() as db:
            self.assertAlmostEqual(float(db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one().estoque_atual), 500.0, places=4)

        # 5. Estado terminal cancelado: não permite reabrir para pendente, em_separacao ou realizado -> HTTP 409
        for status_proibido in ("pendente", "em_separacao", "realizado"):
            r_reabrir = self.client.patch(f"/api/v1/pedidos/{pedido_id}/status", headers=headers, json={"status": status_proibido, "operador": "Op1"})
            self.assertEqual(r_reabrir.status_code, 409)

        # 6. Integração C2 + C3: pedido com qtd > saldo disponível retorna HTTP 409 e faz rollback limpo
        r_ped2 = self.client.post(
            "/api/enviar_requisicao",
            json={
                "setor": "Fazenda FDM (Impressão)",
                "solicitante": "Operador C3",
                "itens": [{"produto_id": prod_id, "codigo": prod_cod, "descricao": "PLA Branco", "qtd": 9999.0}],
            },
        )
        self.assertIn(r_ped2.status_code, (200, 201))
        pedido_id_2 = r_ped2.get_json()["pedido_id"]

        r_insuf = self.client.patch(f"/api/v1/pedidos/{pedido_id_2}/status", headers=headers, json={"status": "realizado", "operador": "Op1"})
        self.assertEqual(r_insuf.status_code, 409)
        with get_db() as db:
            ped2 = db.execute(select(Pedido).where(Pedido.id == pedido_id_2)).scalar_one()
            self.assertEqual(ped2.status, "pendente")
            self.assertAlmostEqual(float(db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one().estoque_atual), 500.0, places=4)

    def test_32_seguranca_c4_restore_backup_somente_master_e_limite_upload(self):
        """[REQ-004/C4] Restore/download de backup exige Master (401/403) e rejeita upload acima do limite (413)"""
        import io
        import servidor_web

        # 1. Sem sessão -> 401
        r_anon = self.client.post(
            "/api/ti/backup/restore",
            data={"arquivo": (io.BytesIO(b"{}"), "backup.json")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_anon.status_code, 401)

        # Cria admin comum e master para o teste
        with get_db() as db:
            if not db.execute(select(Admin).where(Admin.usuario == "operador.c4")).scalar_one_or_none():
                db.add(Admin(usuario="operador.c4", senha_hash=hash_senha("OperC4@2026"), conta_master=False, trocar_senha=False))
            if not db.execute(select(Admin).where(Admin.usuario == "master.c4")).scalar_one_or_none():
                db.add(Admin(usuario="master.c4", senha_hash=hash_senha("MasterC4@2026"), conta_master=True, trocar_senha=False))

        # 2. Usuário não-Master (operador/cadastro) é barrado com 403 já no login do Portal TI
        r_login_op = self.client.post(
            "/ti/login",
            json={"usuario": "operador.c4", "senha": "OperC4@2026"},
            environ_base={"REMOTE_ADDR": "10.66.0.1"},
        )
        self.assertEqual(r_login_op.status_code, 403)

        # Mesmo com sessão forjada apontando para usuário não-Master, /api/ti/backup/* retorna 403
        from datetime import datetime
        with self.client.session_transaction() as sess:
            sess["ti_usuario"] = "operador.c4"
            sess["ti_master"] = False
            sess["ti_papel"] = "operador"
            sess["ti_login_em"] = datetime.now().isoformat()
            sess["ti_csrf_token"] = "csrf_forjado"

        r_dl_op = self.client.get("/api/ti/backup/download")
        self.assertEqual(r_dl_op.status_code, 403)

        with self.client.session_transaction() as sess:
            sess["ti_usuario"] = "operador.c4"
            sess["ti_master"] = False
            sess["ti_papel"] = "operador"
            sess["ti_login_em"] = datetime.now().isoformat()
            sess["ti_csrf_token"] = "csrf_forjado"

        r_res_op = self.client.post(
            "/api/ti/backup/restore",
            data={"arquivo": (io.BytesIO(b"{}"), "backup.json")},
            headers={"X-CSRF-Token": "csrf_forjado"},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_res_op.status_code, 403)
        self.client.post("/ti/logout")

        # 3. Master autenticado com arquivo acima do limite -> 413 Payload Too Large
        r_login_m = self.client.post(
            "/ti/login",
            json={"usuario": "master.c4", "senha": "MasterC4@2026"},
            environ_base={"REMOTE_ADDR": "10.66.0.2"},
        )
        self.assertEqual(r_login_m.status_code, 200)
        csrf_m = r_login_m.get_json()["csrf_token"]

        with patch.object(servidor_web, "MAX_BACKUP_UPLOAD_BYTES", 64):
            r_big = self.client.post(
                "/api/ti/backup/restore",
                data={"arquivo": (io.BytesIO(b"X" * 128), "grande.json")},
                headers={"X-CSRF-Token": csrf_m},
                content_type="multipart/form-data",
            )
            self.assertEqual(r_big.status_code, 413)
        self.client.post("/ti/logout")

    def test_33_seguranca_c5_rate_limit_xff_bypass_e_licenca_bruteforce(self):
        """[REQ-005/C5+A1] X-Forwarded-For não contorna rate limit e /api/ti/licenca aplica 429 contra força bruta"""
        # 1. Spoofing de X-Forwarded-For diferente a cada requisição NÃO contorna rate limit do mesmo REMOTE_ADDR
        ip_real = {"REMOTE_ADDR": "10.77.88.99"}
        for i in range(10):
            r_try = self.client.post(
                "/ti/login",
                json={"usuario": "inexistente.xff", "senha": f"errada_{i}"},
                headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
                environ_base=ip_real,
            )
            self.assertEqual(r_try.status_code, 401)

        r_blocked = self.client.post(
            "/ti/login",
            json={"usuario": "inexistente.xff", "senha": "errada_11"},
            headers={"X-Forwarded-For": "198.51.100.250"},
            environ_base=ip_real,
        )
        self.assertEqual(r_blocked.status_code, 429)

        # 2. Força bruta de credenciais em POST /api/ti/licenca também sofre rate limit (429)
        ip_lic = {"REMOTE_ADDR": "10.77.88.100"}
        for i in range(10):
            r_lic = self.client.post(
                "/api/ti/licenca",
                json={"usuario": "nao.existe", "senha": f"tent_{i}", "chave": "3DFARM.abc.def"},
                headers={"X-Forwarded-For": f"192.0.2.{i + 10}"},
                environ_base=ip_lic,
            )
            self.assertEqual(r_lic.status_code, 401)

        r_lic_429 = self.client.post(
            "/api/ti/licenca",
            json={"usuario": "nao.existe", "senha": "tent_11", "chave": "3DFARM.abc.def"},
            headers={"X-Forwarded-For": "192.0.2.99"},
            environ_base=ip_lic,
        )
        self.assertEqual(r_lic_429.status_code, 429)

    def test_34_seguranca_req006_guardrails_gitignore_pacote_e_isolamento_testes(self):
        """[REQ-006/A2+A3] Valida .gitignore, bloqueio anti-vazamento em Pacote_Cliente e isolamento de Gemini"""
        import shutil
        import tempfile
        import build_executables as bld
        import config as cfg

        # 1. Gemini API key permanece vazia nos testes (orçamento zero)
        self.assertEqual(os.environ.get("GEMINI_API_KEY", ""), "")
        self.assertEqual(cfg.GEMINI_API_KEY, "")

        # 2. .gitignore protege todos os artefatos sensíveis obrigatórios
        gitignore_path = os.path.join(os.path.dirname(__file__), ".gitignore")
        with open(gitignore_path, "r", encoding="utf-8") as f:
            gi_txt = f.read()
        for padrao in (".env", ".env.*", "!.env.example", "license.lic", "clientes_emitidos.json", "private_license_key.pem", "_fornecedor_privado/"):
            self.assertIn(padrao, gi_txt)

        # 3. validar_pacote_cliente_limpo bloqueia license.lic, clientes_emitidos.json, .env.local, *.db, AGENTS.md e .claude/
        tmp_pkg = tempfile.mkdtemp(prefix="teste_req006_pkg_")
        try:
            with open(os.path.join(tmp_pkg, ".env.example"), "w", encoding="utf-8") as f:
                f.write("FLASK_PORT=5000\n")
            self.assertTrue(bld.validar_pacote_cliente_limpo(tmp_pkg, exigir_executaveis=False))

            for arq_proibido in ("license.lic", "clientes_emitidos.json", ".env.local", "dados.db", "AGENTS.md", "CLAUDE.md"):
                caminho = os.path.join(tmp_pkg, arq_proibido)
                with open(caminho, "w", encoding="utf-8") as f:
                    f.write("proibido")
                with self.assertRaises(RuntimeError, msg=f"Deveria bloquear {arq_proibido}"):
                    bld.validar_pacote_cliente_limpo(tmp_pkg, exigir_executaveis=False)
                os.remove(caminho)

            pasta_claude = os.path.join(tmp_pkg, ".claude")
            os.makedirs(pasta_claude, exist_ok=True)
            with self.assertRaises(RuntimeError):
                bld.validar_pacote_cliente_limpo(tmp_pkg, exigir_executaveis=False)
            shutil.rmtree(pasta_claude, ignore_errors=True)
        finally:
            shutil.rmtree(tmp_pkg, ignore_errors=True)

    def test_35_seguranca_c6_updater_assinatura_ed25519_manifest_win32_e_cwd(self):
        """[REQ-007/C6] Updater exige assinatura Ed25519, bloqueia arquivos fora do manifest/Zip-Slip, normaliza Win32 e ignora cwd"""
        import hashlib
        import json
        import shutil
        import tempfile
        import zipfile
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core.licensing import extrair_chave_publica_b64
        import updater

        # 1. Preservação case-insensitive e anti-evasão Win32 (pontos/espaços finais, NTFS ADS, .env.*)
        for evasao in (".ENV", ".env.", ".env ", ".env:$DATA", "license.lic.", "LICENSE.LIC ", "Backups./snap.db", ".env.local"):
            self.assertTrue(updater.deve_preservar_caminho(evasao), f"Deveria preservar '{evasao}'")
        self.assertFalse(updater.deve_preservar_caminho(".env.example"))

        priv = Ed25519PrivateKey.generate()
        pub_b64 = extrair_chave_publica_b64(priv)
        priv_atacante = Ed25519PrivateKey.generate()

        tmp_dir = tempfile.mkdtemp(prefix="teste_req007_c6_")
        try:
            payload_bytes = b"EXE_ATUALIZADO_V2"
            files_sha = {"ServidorEstoque/ServidorEstoque.exe": hashlib.sha256(payload_bytes).hexdigest()}
            canonical = json.dumps(files_sha, sort_keys=True, separators=(",", ":")).encode("utf-8")
            man_base = {
                "version": "2.1.0",
                "payload_sha256": hashlib.sha256(canonical).hexdigest(),
                "files_sha256": files_sha,
            }

            # 2. Manifesto sem assinatura -> rejeitado por padrão
            zip_sem_sig = os.path.join(tmp_dir, "sem_sig.zip")
            with zipfile.ZipFile(zip_sem_sig, "w") as zf:
                zf.writestr("manifest.json", json.dumps(man_base))
                zf.writestr("ServidorEstoque/ServidorEstoque.exe", payload_bytes)
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                with self.assertRaises(ValueError):
                    updater.verificar_integridade_zip(zip_sem_sig)

            # 3. Manifesto assinado com chave válida -> aceito; assinado por atacante -> rejeitado
            man_assinado = updater.assinar_manifesto_atualizacao(man_base, priv)
            zip_ok = os.path.join(tmp_dir, "ok_assinado.zip")
            with zipfile.ZipFile(zip_ok, "w") as zf:
                zf.writestr("manifest.json", json.dumps(man_assinado))
                zf.writestr("ServidorEstoque/ServidorEstoque.exe", payload_bytes)

            man_atacante = updater.assinar_manifesto_atualizacao(man_base, priv_atacante)
            zip_atac = os.path.join(tmp_dir, "atacante.zip")
            with zipfile.ZipFile(zip_atac, "w") as zf:
                zf.writestr("manifest.json", json.dumps(man_atacante))
                zf.writestr("ServidorEstoque/ServidorEstoque.exe", payload_bytes)

            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                res_man = updater.verificar_integridade_zip(zip_ok)
                self.assertEqual(res_man["version"], "2.1.0")
                with self.assertRaises(ValueError):
                    updater.verificar_integridade_zip(zip_atac)

            # 4. Arquivo extra fora do manifest.json -> bloqueado na verificação e na extração
            zip_extra = os.path.join(tmp_dir, "extra.zip")
            with zipfile.ZipFile(zip_extra, "w") as zf:
                zf.writestr("manifest.json", json.dumps(man_assinado))
                zf.writestr("ServidorEstoque/ServidorEstoque.exe", payload_bytes)
                zf.writestr("payload_oculto.dll", b"MALICIOSO")
            with patch("core.licensing.PUBLIC_KEY_B64", pub_b64):
                with self.assertRaises(ValueError):
                    updater.verificar_integridade_zip(zip_extra)
            with self.assertRaises(ValueError):
                updater.extrair_zip_atualizacao_segura(zip_extra, os.path.join(tmp_dir, "dest_extra"))

            # 5. Path traversal (Zip-Slip) -> bloqueado com ValueError
            zip_slip = os.path.join(tmp_dir, "slip.zip")
            with zipfile.ZipFile(zip_slip, "w") as zf:
                zf.writestr("manifest.json", json.dumps(man_assinado))
                zf.writestr("../escape.txt", b"ESCAPE")
            with self.assertRaises(ValueError):
                updater.extrair_zip_atualizacao_segura(zip_slip, os.path.join(tmp_dir, "dest_slip"))

            # 6. localizar_zip_atualizacao_local não varre os.getcwd()
            dir_vazio = os.path.join(tmp_dir, "app_vazio")
            os.makedirs(dir_vazio, exist_ok=True)
            with patch("os.getcwd", return_value=tmp_dir):
                self.assertIsNone(updater.localizar_zip_atualizacao_local(dir_vazio))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_36_seguranca_c7_uninstaller_allowlist_backups_e_postgresql_seguro(self):
        """[REQ-008/C7] Desinstalador remove apenas itens Maancore, preserva backups/arquivos de terceiros e não apaga PostgreSQL de terceiros"""
        import shutil
        import tempfile
        import uninstaller_wizard as unw

        # 1. Filtro de serviço PostgreSQL restrito apenas aos serviços Maancore
        self.assertTrue(unw._eh_servico_postgresql_maancore("postgresql-estoque"))
        self.assertFalse(unw._eh_servico_postgresql_maancore("postgresql-x64-17"))
        self.assertFalse(unw._eh_servico_postgresql_maancore("postgresql-x64-16"))

        tmp_inst = tempfile.mkdtemp(prefix="teste_req008_c7_")
        try:
            os.makedirs(os.path.join(tmp_inst, "ServidorEstoque"), exist_ok=True)
            os.makedirs(os.path.join(tmp_inst, "backups"), exist_ok=True)
            os.makedirs(os.path.join(tmp_inst, "PastaDeOutroSistema"), exist_ok=True)
            with open(os.path.join(tmp_inst, "ServidorEstoque", "ServidorEstoque.exe"), "wb") as f:
                f.write(b"EXE")
            with open(os.path.join(tmp_inst, "backups", "snap.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(tmp_inst, "documento_pessoal.txt"), "w", encoding="utf-8") as f:
                f.write("NAO_APAGAR")

            # 2. Execução real sobre sandbox temporário (com comandos OS mockados):
            #    remove apenas itens Maancore, preserva backups/ e arquivos alheios, e NÃO toca em PostgreSQL
            with patch.object(unw, "_run_silencioso") as mock_run:
                res = unw.executar_desinstalacao_completa(
                    base_dir=tmp_inst,
                    dry_run=False,
                    agendar_autoexclusao=False,
                )
                self.assertIn("ServidorEstoque", res["removidos"])
                self.assertIn("backups", res["preservados"])
                self.assertIn("documento_pessoal.txt", res["preservados"])
                self.assertIn("PastaDeOutroSistema", res["preservados"])
                self.assertFalse(os.path.exists(os.path.join(tmp_inst, "ServidorEstoque")))
                self.assertTrue(os.path.exists(os.path.join(tmp_inst, "backups", "snap.json")))
                self.assertTrue(os.path.exists(os.path.join(tmp_inst, "documento_pessoal.txt")))
                self.assertTrue(os.path.exists(os.path.join(tmp_inst, "PastaDeOutroSistema")))

                for call in mock_run.call_args_list:
                    cmd = " ".join(str(x) for x in call.args[0]).lower()
                    self.assertNotIn("postgresql", cmd)

            # 3. Script de autoexclusão NÃO usa rmdir /s /q recursivo
            bat_path = unw.gerar_script_autoexclusao_temp(tmp_inst)
            try:
                with open(bat_path, "r", encoding="utf-8") as f:
                    bat_txt = f.read().lower()
                self.assertNotIn("rmdir /s", bat_txt)
            finally:
                if os.path.exists(bat_path):
                    os.remove(bat_path)
        finally:
            shutil.rmtree(tmp_inst, ignore_errors=True)

    def test_37_seguranca_req009_ssrf_sessao_ttl_trial_api_master_race_e_sse(self):
        """[REQ-009] Valida anti-SSRF em webhooks, expiração/revogação de sessão TI, bloqueio API em TRIAL, lock Master e limite SSE"""
        from datetime import datetime, timedelta
        from concurrent.futures import ThreadPoolExecutor
        import servidor_web
        import webhook_service

        # 1. Anti-SSRF em webhooks: bloqueia localhost, loopback, RFC1918, metadata cloud e esquemas inválidos
        for url_proibida in (
            "http://127.0.0.1:5000/api/v1/health",
            "http://localhost:5000/ti",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/interno",
            "http://192.168.1.1/admin",
            "http://[::1]:5000/",
            "file:///etc/passwd",
            "ftp://example.com/hook",
        ):
            with self.assertRaises(ValueError, msg=f"Deveria bloquear SSRF: {url_proibida}"):
                webhook_service.validar_url_webhook(url_proibida)

            ok_wh, code_wh, _ = webhook_service._enviar_http(url_proibida, b"{}", "pedido.criado")
            self.assertFalse(ok_wh)
            self.assertEqual(code_wh, 0)

        # 2. Restrição de API externa (X-API-Key) no plano TRIAL -> HTTP 403
        api_key_trial, _ = gerar_api_key("Chave Trial REQ009", escopo="read_write", criado_por="teste")
        with patch("servidor_web.obter_status_licenca", return_value={
            "plano": "TRIAL",
            "plano_nome": "Trial (14 dias)",
            "bloqueado": False,
            "api_externa": False,
            "webhooks": False,
        }):
            r_trial = self.client.get("/api/v1/produtos", headers={"X-API-Key": api_key_trial})
            self.assertEqual(r_trial.status_code, 403)

        # 3. Expiração de sessão TI (TTL) e revogação imediata quando conta é bloqueada no banco
        with get_db() as db:
            if not db.execute(select(Admin).where(Admin.usuario == "sessao.req009")).scalar_one_or_none():
                db.add(Admin(usuario="sessao.req009", senha_hash=hash_senha("Sess009@2026"), conta_master=True, papel="master", trocar_senha=False))

        r_log = self.client.post(
            "/ti/login",
            json={"usuario": "sessao.req009", "senha": "Sess009@2026"},
            environ_base={"REMOTE_ADDR": "10.88.0.1"},
        )
        self.assertEqual(r_log.status_code, 200)
        self.assertEqual(self.client.get("/api/ti/auditoria").status_code, 200)

        # Simula sessão expirada (> 8h) -> 401
        with self.client.session_transaction() as sess:
            sess["ti_login_em"] = (datetime.now() - timedelta(hours=9)).isoformat()
        self.assertEqual(self.client.get("/api/ti/auditoria").status_code, 401)

        # Novo login e bloqueio da conta no banco -> 401 imediato na próxima requisição
        r_log2 = self.client.post(
            "/ti/login",
            json={"usuario": "sessao.req009", "senha": "Sess009@2026"},
            environ_base={"REMOTE_ADDR": "10.88.0.2"},
        )
        self.assertEqual(r_log2.status_code, 200)
        with get_db() as db:
            adm_bloq = db.execute(select(Admin).where(Admin.usuario == "sessao.req009")).scalar_one()
            adm_bloq.bloqueado = True
        self.assertEqual(self.client.get("/api/ti/auditoria").status_code, 401)

        # 4. Limite de conexões SSE simultâneas -> HTTP 429 quando atingido
        with patch.object(servidor_web, "_SSE_CONEXOES_ATIVAS", servidor_web.MAX_SSE_CONEXOES):
            r_sse_429 = self.client.get("/api/eventos/stream?max_events=1&keepalive=0.2")
            self.assertEqual(r_sse_429.status_code, 429)

        # 5. Proteção contra corrida na criação do Master (lock em criar_usuario_master_inicial)
        with get_db() as db:
            db.execute(select(Admin))
            for m in db.execute(select(Admin).where(Admin.conta_master == True)).scalars().all():
                db.delete(m)

        sucessos = []
        erros_perm = []

        def _tentar_master(idx: int):
            try:
                criar_usuario_master_inicial(f"master.race{idx}", "MasterRace@2026", origem="WEB")
                sucessos.append(idx)
            except PermissionError:
                erros_perm.append(idx)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_tentar_master, range(4)))
        self.assertEqual(len(sucessos), 1)
        self.assertEqual(len(erros_perm), 3)

    @patch("servidor_web.recurso_habilitado", return_value=True)
    def test_38_rbac_tres_papeis_estorno_fail_closed_e_setup_localhost(self, _mock_ent):
        """[RBAC+Hardening] Valida 3 papéis (master/cadastro/operador), estorno bloqueado p/ operador, fail-closed e setup-master localhost"""
        from database import criar_admin, alterar_papel_admin
        from core.security import validar_protecao_master, papel_pode_estornar, papel_pode_gerenciar_cadastros, papel_pode_acessar_ti

        # 1. Fail-closed em validar_protecao_master quando DB falha
        with patch("database.get_db", side_effect=RuntimeError("db offline")):
            with self.assertRaises(PermissionError):
                validar_protecao_master("qualquer.user", "excluir")

        # 2. Setup-master bloqueado para IP remoto na LAN (403)
        with get_db() as db:
            for m in db.execute(select(Admin).where(Admin.conta_master == True)).scalars().all():
                db.delete(m)

        r_remoto = self.client.post(
            "/api/ti/setup-master",
            json={"usuario": "invasor.lan", "senha": "InvasorLan@2026"},
            environ_base={"REMOTE_ADDR": "192.168.1.99"},
        )
        self.assertEqual(r_remoto.status_code, 403)

        # Em localhost cria o Master normalmente (201)
        r_local = self.client.post(
            "/api/ti/setup-master",
            json={"usuario": "dono.rbac", "senha": "DonoRbac@2026"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_local.status_code, 201)

        # 3. Criação dos 3 papéis e matriz de permissões
        cad = criar_admin("gestor.cad", "GestorCad@2026", papel="cadastro", usuario_executor="dono.rbac")
        op = criar_admin("oper.fab", "OperFab@2026", papel="operador", usuario_executor="dono.rbac")
        m2 = criar_admin("master.sec", "MasterSec@2026", papel="master", usuario_executor="dono.rbac")
        self.assertEqual(cad.papel_efetivo, "cadastro")
        self.assertEqual(op.papel_efetivo, "operador")
        self.assertEqual(m2.papel_efetivo, "master")

        self.assertTrue(papel_pode_acessar_ti("master"))
        self.assertFalse(papel_pode_acessar_ti("cadastro"))
        self.assertTrue(papel_pode_gerenciar_cadastros("cadastro"))
        self.assertFalse(papel_pode_gerenciar_cadastros("operador"))
        self.assertTrue(papel_pode_estornar("master"))
        self.assertTrue(papel_pode_estornar("cadastro"))
        self.assertFalse(papel_pode_estornar("operador"))

        # Não-master não pode criar contas nem alterar papéis
        with self.assertRaises(PermissionError):
            criar_admin("intruso.x", "Intruso@2026", papel="operador", usuario_executor="gestor.cad")
        with self.assertRaises(PermissionError):
            alterar_papel_admin("oper.fab", "master", usuario_executor="gestor.cad")

        # Master pode rebaixar segundo Master (enquanto restar >= 1 Master ativo), mas nunca o último
        alterar_papel_admin("master.sec", "cadastro", usuario_executor="dono.rbac")
        with self.assertRaises(PermissionError):
            alterar_papel_admin("dono.rbac", "operador", usuario_executor="dono.rbac")

        # 4. Estorno (realizado -> cancelado): bloqueado para 'operador' (403) e permitido para 'cadastro' (200)
        api_key, _ = gerar_api_key("Chave RBAC Estorno", escopo="read_write", criado_por="dono.rbac")
        headers = {"X-API-Key": api_key}
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-002")).scalar_one()
            prod_id, prod_cod = prod.id, prod.codigo_interno
            prod.estoque_atual = 400.0

        r_p = self.client.post(
            "/api/enviar_requisicao",
            json={
                "setor": "Fazenda FDM (Impressão)",
                "solicitante": "oper.fab",
                "itens": [{"produto_id": prod_id, "codigo": prod_cod, "descricao": "PLA Branco", "qtd": 50.0}],
            },
        )
        self.assertIn(r_p.status_code, (200, 201))
        pid = r_p.get_json()["pedido_id"]

        self.assertEqual(
            self.client.patch(f"/api/v1/pedidos/{pid}/status", headers=headers, json={"status": "realizado", "operador": "oper.fab"}).status_code,
            200,
        )

        # Operador tentando estornar -> 403
        r_est_op = self.client.patch(
            f"/api/v1/pedidos/{pid}/status",
            headers=headers,
            json={"status": "cancelado", "operador": "oper.fab"},
        )
        self.assertEqual(r_est_op.status_code, 403)

        # Cadastro realizando estorno -> 200 e saldo volta para 400.0
        r_est_cad = self.client.patch(
            f"/api/v1/pedidos/{pid}/status",
            headers=headers,
            json={"status": "cancelado", "operador": "gestor.cad"},
        )
        self.assertEqual(r_est_cad.status_code, 200)
        with get_db() as db:
            self.assertAlmostEqual(float(db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one().estoque_atual), 400.0, places=4)

    def test_39_pareamento_tablet_qrcode_rotacao_e_pg_role(self):
        """[LAN+Tablet] Valida bloqueio de tablet remoto não pareado (401), pareamento via /parear, rotação de token e helper PG"""
        import servidor_web
        import setup_db

        # 1. Tablet remoto na LAN sem pareamento -> HTTP 401
        ip_tablet = {"REMOTE_ADDR": "192.168.50.21"}
        with get_db() as db:
            prod = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one()
            prod_id, prod_cod = prod.id, prod.codigo_interno

        payload_req = {
            "setor": "Fazenda FDM (Impressão)",
            "solicitante": "Tablet Bancada",
            "itens": [{"produto_id": prod_id, "codigo": prod_cod, "descricao": "PLA Preto", "qtd": 10.0}],
        }
        r_unpaired = self.client.post("/api/enviar_requisicao", json=payload_req, environ_base=ip_tablet)
        self.assertEqual(r_unpaired.status_code, 401)

        # 2. Pareamento com token inválido -> 403; com token válido -> 302 + cookie HttpOnly
        self.assertEqual(self.client.get("/parear?token=invalido", environ_base=ip_tablet).status_code, 403)

        tok_atual = servidor_web.obter_ou_criar_token_pareamento_tablet()
        r_pair = self.client.get(f"/parear?token={tok_atual}", environ_base=ip_tablet)
        self.assertEqual(r_pair.status_code, 302)

        # Agora o tablet pareado consegue enviar requisição na LAN (200)
        r_ok = self.client.post("/api/enviar_requisicao", json=payload_req, environ_base=ip_tablet)
        self.assertEqual(r_ok.status_code, 200)

        # 3. Rotação de token pelo Master invalida imediatamente o pareamento anterior (401)
        tok_novo = servidor_web.rotacionar_token_pareamento_tablet(operador="dono.rbac")
        self.assertNotEqual(tok_novo, tok_atual)
        r_revogado = self.client.post("/api/enviar_requisicao", json=payload_req, environ_base=ip_tablet)
        self.assertEqual(r_revogado.status_code, 401)

        # 4. Helper de role PostgreSQL de menor privilégio retorna no-op seguro em SQLite e rejeita nome inválido
        res_pg = setup_db.garantir_role_postgresql_menor_privilegio("maancore_app")
        self.assertFalse(res_pg["aplicado"])
        with self.assertRaises(ValueError):
            setup_db.garantir_role_postgresql_menor_privilegio("BAD;DROP TABLE")


if __name__ == "__main__":
    unittest.main()
