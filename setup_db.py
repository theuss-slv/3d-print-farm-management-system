"""
Script de Provisionamento e Carga Inicial do Banco de Dados (Setup One-Time / Reset)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Suporta:
- Execução padrão idempotente: 'python setup_db.py'
- Wipe completo e recriação limpa: 'python setup_db.py --reset'
"""

import sys
import os
from datetime import time as dtime, datetime
import secrets

from sqlalchemy import text, select

from config import (
    RESOURCE_DIR,
    PASTA_REDE_PADRAO,
    garantir_flask_secret_key_no_env,
    garantir_internal_event_token_no_env,
)
from database import (
    engine, Base, get_db, CHAVE_PROVISIONAMENTO_SISTEMA,
    Configuracao, Setor, Turno, Admin, Produto, ApiKey, Webhook,
    Impressora, ChecklistMaquina,
    hash_senha, gerar_api_key, testar_conexao_db
)


def resetar_banco_de_dados():
    """Wipe completo: remove views e tabelas com CASCADE para recriação do zero."""
    print("[!] INICIANDO RESET COMPLETO DO BANCO DE DADOS...")
    tabelas = [
        "checklists_maquinas", "impressoras", "webhooks", "auditoria",
        "movimentacoes_estoque", "itens_pedido", "pedidos", "produtos",
        "api_keys", "admins", "turnos", "setores", "configuracoes"
    ]
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            conn.execute(text("DROP VIEW IF EXISTS vw_historico_pedidos"))
            for tbl in tabelas:
                conn.execute(text(f"DROP TABLE IF EXISTS {tbl}"))
            conn.commit()
    else:
        # PostgreSQL com CASCADE
        with engine.begin() as conn:
            conn.execute(text("DROP VIEW IF EXISTS vw_historico_pedidos CASCADE"))
            lista_tabelas = ", ".join(tabelas)
            conn.execute(text(f"DROP TABLE IF EXISTS {lista_tabelas} CASCADE"))
    try:
        from core.licensing import invalidar_cache_licenca
        invalidar_cache_licenca()
    except Exception:
        pass
    print("[+] Todas as tabelas e views anteriores foram removidas com sucesso.")


def executar_schema_sql():
    """Lê e executa o arquivo schema.sql no banco configurado."""
    caminho_sql = os.path.join(RESOURCE_DIR, "schema.sql")
    if not os.path.exists(caminho_sql):
        print(f"[-] Arquivo schema.sql não encontrado em: {caminho_sql}")
        return False

    print(f"[*] Aplicando schema relacional a partir de: {caminho_sql}...")
    with open(caminho_sql, "r", encoding="utf-8") as f:
        conteudo_sql = f.read()

    if engine.dialect.name == "sqlite":
        print("[*] Dialeto SQLite detectado: gerando metadados via SQLAlchemy ORM...")
        Base.metadata.create_all(bind=engine)
        with engine.connect() as conn:
            conn.execute(text("""
                CREATE VIEW IF NOT EXISTS vw_historico_pedidos AS
                SELECT
                    p.id AS pedido_id,
                    p.criado_em AS data_hora,
                    'Turno' AS dia_semana,
                    p.turno_nome AS turno,
                    p.setor_nome AS setor,
                    p.equipamento,
                    COALESCE(p.operador_separacao, p.solicitante) AS operador,
                    i.produto_id,
                    i.codigo,
                    i.produto_descricao AS produto,
                    i.qtd,
                    i.medida,
                    p.status
                FROM itens_pedido i
                JOIN pedidos p ON p.id = i.pedido_id
                WHERE p.status <> 'cancelado';
            """))
            conn.commit()
    else:
        # PostgreSQL: executa comandos nativos
        with engine.begin() as conn:
            comandos = [cmd.strip() for cmd in conteudo_sql.split(";") if cmd.strip()]
            for cmd in comandos:
                conn.execute(text(cmd))

    print("[+] Schema e views criados com sucesso!")
    return True


def semear_dados_iniciais(is_reset: bool = False):
    """Popula os dados essenciais para gestão de insumos de impressão 3D."""
    print("[*] Semeando registros essenciais da Fazenda de Impressão 3D...")

    senha_temp_gerada = None
    chave_api_gerada = None

    with get_db() as db:
        db.info[CHAVE_PROVISIONAMENTO_SISTEMA] = True
        # 1. Configurações Padrão
        configs_padrao = [
            ("caminho_rede", PASTA_REDE_PADRAO, "Pasta de rede ou local para exportação de planilhas"),
            ("gemini_api_key", "", "Chave de API do Google Gemini AI"),
            ("empresa_nome", "3D Print Farm SaaS - Gestão de Insumos", "Nome da organização / unidade"),
        ]
        for chave, val, desc in configs_padrao:
            cfg = db.execute(select(Configuracao).where(Configuracao.chave == chave)).scalar_one_or_none()
            if not cfg:
                db.add(Configuracao(chave=chave, valor=val, descricao=desc))
                print(f"    + Configuração criada: {chave} -> {val}")
            elif is_reset:
                cfg.valor = val
                cfg.descricao = desc

        # 2. Setores Operacionais Especializados de Manufatura Aditiva
        setores_padrao = [
            "Fazenda FDM (Impressão)",
            "Laboratório Resina (SLA/DLP)",
            "Pós-Processamento e Acabamento",
            "Manutenção e Calibração",
            "Expedição e Embalagem"
        ]
        for nome_setor in setores_padrao:
            existente = db.execute(select(Setor).where(Setor.nome == nome_setor)).scalar_one_or_none()
            if not existente:
                db.add(Setor(nome=nome_setor, ativo=True))
                print(f"    + Setor criado: {nome_setor}")

        # 3. Turnos de Trabalho (Operação 24/7)
        turnos_padrao = [
            ("Turno 1 - Matutino", dtime(6, 0), dtime(14, 0)),
            ("Turno 2 - Vespertino", dtime(14, 0), dtime(22, 0)),
            ("Turno 3 - Noturno", dtime(22, 0), dtime(6, 0)),
        ]
        for nome_turno, h_ini, h_fim in turnos_padrao:
            existente = db.execute(select(Turno).where(Turno.nome == nome_turno)).scalar_one_or_none()
            if not existente:
                db.add(Turno(nome=nome_turno, hora_inicio=h_ini, hora_fim=h_fim, ativo=True))
                print(f"    + Turno configurado: {nome_turno} ({h_ini.strftime('%H:%M')} - {h_fim.strftime('%H:%M')})")

        # 4. Catálogo Especializado de Insumos de Impressão 3D (12 itens)
        qtd_produtos = db.execute(select(Produto)).scalars().all()
        if len(qtd_produtos) == 0:
            produtos_iniciais = [
                # (cod, forn, desc, cat, material, cor, med, tara_g, est_atual, est_min, est_crit, drybox)
                ("3D-001", "FIL-PLA-BLK-01", "Filamento PLA+ Premium 1.75mm - Preto", "Filamentos", "PLA", "Preto", "G", 200.0, 3500.0, 1000.0, 300.0, False),
                ("3D-002", "FIL-PLA-WHT-02", "Filamento PLA+ Premium 1.75mm - Branco", "Filamentos", "PLA", "Branco", "G", 200.0, 2800.0, 1000.0, 300.0, False),
                ("3D-003", "FIL-PETG-GRY-03", "Filamento PETG XT 1.75mm - Cinza Espacial", "Filamentos", "PETG", "Cinza Espacial", "G", 220.0, 4200.0, 1000.0, 300.0, True),
                ("3D-004", "FIL-ABS-BLK-04", "Filamento ABS Pro 1.75mm - Preto", "Filamentos", "ABS", "Preto", "G", 200.0, 1900.0, 1000.0, 400.0, True),
                ("3D-005", "FIL-TPU-NAT-05", "Filamento TPU 95A Flexível 1.75mm - Natural", "Filamentos", "TPU", "Natural", "G", 250.0, 1500.0, 800.0, 250.0, True),
                ("3D-006", "RES-STD-GRY-06", "Resina UV Standard 405nm - Cinza 1L", "Resinas", "Resina", "Cinza", "UN", 0.0, 5.0, 2.0, 1.0, False),
                ("3D-007", "RES-TGH-BLK-07", "Resina UV Tough de Engenharia - Preto 1L", "Resinas", "Resina", "Preto", "UN", 0.0, 3.0, 2.0, 1.0, False),
                ("3D-008", "QUI-IPA-99-08", "Álcool Isopropílico 99.8%", "Químicos", "Químico", "Transparente", "L", 0.0, 12.0, 5.0, 2.0, False),
                ("3D-009", "PEC-NOZ-04-09", "Bico Nozzle Latão 0.4mm E3D V6", "Peças e Hardware", "Hardware", "Dourado", "UN", 0.0, 15.0, 5.0, 2.0, False),
                ("3D-010", "PEC-FEP-15-10", "Filme nFEP Release Film 0.15mm", "Peças e Hardware", "Hardware", "Transparente", "UN", 0.0, 6.0, 3.0, 1.0, False),
                ("3D-011", "QUI-ADH-SP-11", "Spray Adesivo Fixador de Mesa 400ml", "Químicos", "Químico", None, "UN", 0.0, 4.0, 2.0, 1.0, False),
                ("3D-012", "EMB-BOL-50-12", "Rolo Filme Plástico Bolha 50m", "Embalagem", "Embalagem", "Transparente", "UN", 0.0, 5.0, 2.0, 1.0, False),
            ]
            for cod, forn, desc, cat, mat, cor, med, tara, est_atual, est_min, est_crit, dry in produtos_iniciais:
                prod = Produto(
                    codigo_interno=cod,
                    codigo_fornecedor=forn,
                    descricao=desc,
                    categoria=cat,
                    material_tipo=mat,
                    cor=cor,
                    unidade_medida=med,
                    peso_carretel_vazio_g=tara,
                    estoque_atual=est_atual,
                    estoque_minimo=est_min,
                    estoque_critico=est_crit,
                    sensivel_umidade=dry,
                    ativo=True
                )
                db.add(prod)
                print(f"    + Insumo cadastrado: [{cod}] {desc} | Mat: {mat or '-'} | Saldo: {est_atual} {med}")

        # Garante flush dos setores e produtos recém-inseridos antes de vincular impressoras
        db.flush()

        # 4.5 Frota Inicial de Impressoras 3D (4 equipamentos)
        setor_fdm = db.execute(select(Setor).where(Setor.nome == "Fazenda FDM (Impressão)")).scalar_one_or_none()
        setor_sla = db.execute(select(Setor).where(Setor.nome == "Laboratório Resina (SLA/DLP)")).scalar_one_or_none()
        prod_pla_preto = db.execute(select(Produto).where(Produto.codigo_interno == "3D-001")).scalar_one_or_none()
        prod_pla_branco = db.execute(select(Produto).where(Produto.codigo_interno == "3D-002")).scalar_one_or_none()
        prod_petg = db.execute(select(Produto).where(Produto.codigo_interno == "3D-003")).scalar_one_or_none()
        prod_resina = db.execute(select(Produto).where(Produto.codigo_interno == "3D-006")).scalar_one_or_none()

        impressoras_iniciais = [
            ("IMP-FDM-01", "Bambu Lab X1C #01", "FDM", setor_fdm.id if setor_fdm else None, prod_pla_preto.id if prod_pla_preto else None),
            ("IMP-FDM-02", "Bambu Lab X1C #02", "FDM", setor_fdm.id if setor_fdm else None, prod_petg.id if prod_petg else None),
            ("IMP-FDM-03", "Prusa MK4 #01", "FDM", setor_fdm.id if setor_fdm else None, prod_pla_branco.id if prod_pla_branco else None),
            ("IMP-SLA-01", "Elegoo Saturn 3 Ultra #01", "SLA", setor_sla.id if setor_sla else None, prod_resina.id if prod_resina else None),
        ]
        for cod_imp, nome_imp, tec_imp, sid, fid in impressoras_iniciais:
            imp_exist = db.execute(select(Impressora).where(Impressora.codigo == cod_imp)).scalar_one_or_none()
            if not imp_exist:
                db.add(Impressora(
                    codigo=cod_imp,
                    nome=nome_imp,
                    tecnologia=tec_imp,
                    setor_id=sid,
                    status_operacional="disponivel",
                    filamento_atual_id=fid,
                    nivel_filamento_status="suficiente",
                    ativo=True
                ))
                print(f"    + Impressora cadastrada: [{cod_imp}] {nome_imp} ({tec_imp})")

        # 5. Conta de Administrador Master — Provisionamento Seguro no Primeiro Acesso (Onboarding)
        if is_reset:
            # Wipe de quaisquer admins pré-existentes para permitir novo onboarding limpo
            db.execute(text("DELETE FROM admins"))

        qtd_masters = db.execute(select(Admin).where(Admin.conta_master == True)).scalars().all()

        # 6. Chave de API de Integração Inicial para TI / ERP
        qtd_keys = db.execute(select(ApiKey)).scalars().all()
        precisa_api_key = len(qtd_keys) == 0

    if precisa_api_key:
        chave_api_gerada, _ = gerar_api_key(
            nome="Chave TI ERP Farm 3D",
            escopo="read_write",
            criado_por="setup_db"
        )

    print("\n" + "=" * 70)
    print("PROVISIONAMENTO DE IMPRESSÃO 3D CONCLUÍDO COM SUCESSO!")
    print("=" * 70)

    if len(qtd_masters) == 0:
        print("\n[!] NENHUM USUÁRIO MASTER CADASTRADO AINDA (ONBOARDING OBRIGATÓRIO):")
        print("    --> No primeiro acesso ao Painel Desktop ou ao Portal Web TI (/ti),")
        print("        a tela de Configuração Inicial Urgente solicitará a criação do Usuário Master Principal.")
    else:
        print(f"\n[*] Usuário Master já provisionado no banco ({qtd_masters[0].usuario}).")

    if chave_api_gerada:
        print("\n[!] CHAVE DE API GERADA PARA GESTÃO DE TI (X-API-Key):")
        print(f"    Chave: {chave_api_gerada}")
        print("    Escopo: read_write")
        print("    --> Utilize esta chave no cabeçalho 'X-API-Key' para acessar a API /api/v1/.")

    print("\nPronto para iniciar o sistema via 'python main.py'.\n")


def garantir_role_postgresql_menor_privilegio(
    nome_role: str = "maancore_app",
    senha_role: str = "",
) -> dict:
    """
    Cria/atualiza de forma idempotente uma role PostgreSQL de menor privilégio
    (NOSUPERUSER NOCREATEDB NOCREATEROLE) com apenas DML (SELECT/INSERT/UPDATE/DELETE)
    nas tabelas do schema public, evitando distribuir o superusuário 'postgres' às estações.
    Em SQLite retorna no-op seguro.
    """
    import re

    if not re.fullmatch(r"[a-z][a-z0-9_]{2,31}", nome_role or ""):
        raise ValueError("Nome da role PostgreSQL inválido (use 3-32 chars alfanuméricos minúsculos/underscore).")

    if engine.dialect.name != "postgresql":
        return {"aplicado": False, "motivo": "dialeto_nao_postgresql", "role": nome_role}

    senha_final = (senha_role or "").strip() or secrets.token_urlsafe(18)
    with engine.begin() as conn:
        existe = conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = :r"),
            {"r": nome_role},
        ).scalar_one_or_none()
        if not existe:
            conn.execute(
                text(f"CREATE ROLE {nome_role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :pwd"),
                {"pwd": senha_final},
            )
        else:
            conn.execute(
                text(f"ALTER ROLE {nome_role} NOSUPERUSER NOCREATEDB NOCREATEROLE"),
            )
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {nome_role}"))
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {nome_role}"))
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {nome_role}"))
        conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {nome_role}"))
        conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {nome_role}"))

    return {"aplicado": True, "role": nome_role, "criada": not bool(existe)}


def main():
    print("=" * 70)
    print("SETUP DO BANCO DE DADOS - FAZENDA DE IMPRESSÃO 3D SAAS")
    print("=" * 70)

    is_reset = "--reset" in sys.argv
    criar_app_role = "--create-app-role" in sys.argv

    try:
        garantir_flask_secret_key_no_env()
        garantir_internal_event_token_no_env()
        print("[*] Chaves persistentes FLASK_SECRET_KEY e INTERNAL_EVENT_TOKEN verificadas no arquivo .env.")
    except Exception as exc_env:
        print(f"[!] Aviso: não foi possível verificar/persistir chaves no .env: {exc_env}")

    ok, msg = testar_conexao_db()
    if not ok:
        print(f"\n[!] AVISO: Não foi possível conectar ao banco de dados configurado.")
        print(f"    {msg}")
        print("\nVerifique se o PostgreSQL está ativo e se a variável DATABASE_URL no .env está correta.")
        sys.exit(1)

    if is_reset:
        resetar_banco_de_dados()

    if not executar_schema_sql():
        sys.exit(1)

    semear_dados_iniciais(is_reset=is_reset)

    if criar_app_role:
        res_role = garantir_role_postgresql_menor_privilegio()
        print(f"[*] Role PostgreSQL de menor privilégio: {res_role}")


if __name__ == "__main__":
    main()
