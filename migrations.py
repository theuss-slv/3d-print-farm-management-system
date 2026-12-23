"""
Sistema de Migrações Automáticas e Não-Destrutivas do Banco de Dados (migrations.py)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Garante que novas versões dos executáveis atualizem o schema de forma incremental,
segura e idempotente, sem NUNCA executar DROP TABLE nem alterar dados de produção
(administradores, senhas, pedidos ou saldos de estoque).
"""

import logging
from typing import Any, Dict, List, Set

from sqlalchemy import select, text

from config import APP_VERSION
from core.audit import registrar_auditoria
from database import Base, Configuracao, engine, get_db

log = logging.getLogger("estoque.migrations")

SCHEMA_VERSION_ATUAL = 3


def _obter_colunas_tabela(conn: Any, nome_tabela: str) -> Set[str]:
    """Retorna o conjunto de nomes de colunas existentes em uma tabela (PostgreSQL ou SQLite)."""
    dialeto = engine.dialect.name
    if dialeto == "sqlite":
        rows = conn.execute(text(f"PRAGMA table_info({nome_tabela})")).fetchall()
        return {str(r[1]).lower() for r in rows}
    rows = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :tbl"
        ),
        {"tbl": nome_tabela},
    ).fetchall()
    return {str(r[0]).lower() for r in rows}


def _adicionar_coluna_segura(conn: Any, tabela: str, coluna: str, definicao_pg: str, definicao_sqlite: str) -> bool:
    """Adiciona uma coluna caso ainda não exista, sem afetar registros existentes."""
    dialeto = engine.dialect.name
    if dialeto == "sqlite":
        colunas = _obter_colunas_tabela(conn, tabela)
        if coluna.lower() in colunas:
            return False
        conn.execute(text(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {definicao_sqlite}"))
        return True

    colunas = _obter_colunas_tabela(conn, tabela)
    if coluna.lower() in colunas:
        return False
    conn.execute(text(f"ALTER TABLE {tabela} ADD COLUMN IF NOT EXISTS {coluna} {definicao_pg}"))
    return True


def _garantir_indices_e_view(conn: Any) -> None:
    """Cria índices de performance e a view analítica vw_historico_pedidos de forma idempotente."""
    indices = [
        "CREATE INDEX IF NOT EXISTS idx_pedidos_status ON pedidos(status)",
        "CREATE INDEX IF NOT EXISTS idx_pedidos_criado_em ON pedidos(criado_em)",
        "CREATE INDEX IF NOT EXISTS idx_pedidos_exportado ON pedidos(exportado)",
        "CREATE INDEX IF NOT EXISTS idx_pedidos_equipamento ON pedidos(equipamento)",
        "CREATE INDEX IF NOT EXISTS idx_itens_pedido_pedido_id ON itens_pedido(pedido_id)",
        "CREATE INDEX IF NOT EXISTS idx_itens_pedido_produto_id ON itens_pedido(produto_id)",
        "CREATE INDEX IF NOT EXISTS idx_produtos_codigo_interno ON produtos(codigo_interno)",
        "CREATE INDEX IF NOT EXISTS idx_produtos_material ON produtos(material_tipo)",
        "CREATE INDEX IF NOT EXISTS idx_produtos_ativo ON produtos(ativo)",
        "CREATE INDEX IF NOT EXISTS idx_movimentacoes_produto_id ON movimentacoes_estoque(produto_id)",
        "CREATE INDEX IF NOT EXISTS idx_movimentacoes_criado_em ON movimentacoes_estoque(criado_em)",
        "CREATE INDEX IF NOT EXISTS idx_auditoria_data_hora ON auditoria(data_hora)",
        "CREATE INDEX IF NOT EXISTS idx_api_keys_key_hash ON api_keys(key_hash)",
        "CREATE INDEX IF NOT EXISTS idx_webhooks_ativo ON webhooks(ativo)",
        "CREATE INDEX IF NOT EXISTS idx_impressoras_status ON impressoras(status_operacional)",
        "CREATE INDEX IF NOT EXISTS idx_impressoras_ativo ON impressoras(ativo)",
        "CREATE INDEX IF NOT EXISTS idx_checklists_impressora_id ON checklists_maquinas(impressora_id)",
        "CREATE INDEX IF NOT EXISTS idx_checklists_estado_geral ON checklists_maquinas(estado_geral)",
        "CREATE INDEX IF NOT EXISTS idx_checklists_criado_em ON checklists_maquinas(criado_em)",
    ]
    for ddl_idx in indices:
        conn.execute(text(ddl_idx))

    if engine.dialect.name == "sqlite":
        conn.execute(
            text(
                """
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
                WHERE p.status <> 'cancelado'
                """
            )
        )
    else:
        conn.execute(
            text(
                """
                CREATE OR REPLACE VIEW vw_historico_pedidos AS
                SELECT
                    p.id AS pedido_id,
                    p.criado_em AS data_hora,
                    TO_CHAR(p.criado_em, 'TMDay') AS dia_semana,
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
                WHERE p.status <> 'cancelado'
                """
            )
        )


def _migracao_v2_schema_3d_e_frota(conn: Any) -> List[str]:
    """
    Migração incremental v1 -> v2:
    - Garante colunas de manufatura aditiva em produtos e pedidos (sem tocar em dados existentes).
    - Garante tabelas de frota 3D (impressoras, checklists_maquinas), webhooks, índices e view analítica.
    """
    alteracoes: List[str] = []

    colunas_produtos = [
        ("material_tipo", "VARCHAR(50) DEFAULT 'Geral'", "VARCHAR(50) DEFAULT 'Geral'"),
        ("cor", "VARCHAR(40)", "VARCHAR(40)"),
        ("peso_carretel_vazio_g", "NUMERIC(10,3) DEFAULT 0", "NUMERIC(10,3) DEFAULT 0"),
        ("estoque_critico", "NUMERIC(12,3) DEFAULT 0", "NUMERIC(12,3) DEFAULT 0"),
        ("sensivel_umidade", "BOOLEAN DEFAULT FALSE", "BOOLEAN DEFAULT 0"),
    ]
    for col, def_pg, def_sq in colunas_produtos:
        if _adicionar_coluna_segura(conn, "produtos", col, def_pg, def_sq):
            alteracoes.append(f"produtos.{col}")

    if _adicionar_coluna_segura(conn, "pedidos", "equipamento", "VARCHAR(80)", "VARCHAR(80)"):
        alteracoes.append("pedidos.equipamento")

    _garantir_indices_e_view(conn)
    return alteracoes


def _migracao_v3_rbac_papeis(conn: Any) -> List[str]:
    """
    Migração incremental v2 -> v3:
    - Adiciona coluna 'papel' (master | cadastro | operador) em admins de forma não destrutiva.
    - Backfill seguro: contas com conta_master=TRUE recebem 'master'; demais existentes recebem 'cadastro'.
    """
    alteracoes: List[str] = []
    if _adicionar_coluna_segura(
        conn,
        "admins",
        "papel",
        "VARCHAR(32) NOT NULL DEFAULT 'operador'",
        "VARCHAR(32) NOT NULL DEFAULT 'operador'",
    ):
        alteracoes.append("admins.papel")
        if engine.dialect.name == "sqlite":
            conn.execute(text("UPDATE admins SET papel = 'master' WHERE conta_master = 1"))
            conn.execute(text("UPDATE admins SET papel = 'cadastro' WHERE conta_master = 0 AND (papel IS NULL OR papel = '' OR papel = 'operador')"))
        else:
            conn.execute(text("UPDATE admins SET papel = 'master' WHERE conta_master IS TRUE"))
            conn.execute(text("UPDATE admins SET papel = 'cadastro' WHERE conta_master IS FALSE AND (papel IS NULL OR papel = '' OR papel = 'operador')"))
    return alteracoes


MIGRACOES = [
    (2, "Schema 3D, frota de impressoras, checklists e índices", _migracao_v2_schema_3d_e_frota),
    (3, "RBAC 3 papéis (master, cadastro, operador) em admins", _migracao_v3_rbac_papeis),
]


def _ler_versao_schema() -> int:
    """Lê schema_version da tabela configuracoes (retorna 1 por padrão se ausente)."""
    with get_db() as db:
        cfg = db.execute(select(Configuracao).where(Configuracao.chave == "schema_version")).scalar_one_or_none()
        if not cfg or not cfg.valor:
            return 1
        try:
            return int(str(cfg.valor).strip())
        except ValueError:
            return 1


def _salvar_versao_schema(versao: int) -> None:
    """Persiste a versão atual do schema e da aplicação em configuracoes."""
    with get_db() as db:
        for chave, valor, desc in (
            ("schema_version", str(versao), "Versão incremental do schema de banco de dados"),
            ("app_version", APP_VERSION, "Versão atual instalada da aplicação"),
        ):
            cfg = db.execute(select(Configuracao).where(Configuracao.chave == chave)).scalar_one_or_none()
            if cfg:
                cfg.valor = valor
                cfg.descricao = desc
            else:
                db.add(Configuracao(chave=chave, valor=valor, descricao=desc))


def aplicar_migracoes_automaticas() -> Dict[str, Any]:
    """
    Aplica todas as migrações pendentes de forma não-destrutiva e idempotente.
    - Cria tabelas ausentes via CREATE TABLE IF NOT EXISTS (SQLAlchemy metadata.create_all).
    - Aplica migrações incrementais registradas acima da schema_version atual.
    - Nunca remove tabelas nem modifica administradores, senhas ou saldos existentes.
    """
    # 1. Garante criação não-destrutiva de todas as tabelas declaradas nos modelos ORM
    Base.metadata.create_all(bind=engine)

    versao_anterior = _ler_versao_schema()
    migracoes_aplicadas: List[str] = []

    for versao_alvo, descricao, fn_migracao in MIGRACOES:
        if versao_anterior < versao_alvo:
            log.info("Aplicando migração v%s: %s", versao_alvo, descricao)
            with engine.begin() as conn:
                colunas_novas = fn_migracao(conn)
            _salvar_versao_schema(versao_alvo)
            detalhe = f"v{versao_alvo} ({descricao})"
            if colunas_novas:
                detalhe += f" [colunas: {', '.join(colunas_novas)}]"
            migracoes_aplicadas.append(detalhe)
            versao_anterior = versao_alvo

    # Garante que índices/view e metadados de versão estejam sempre sincronizados mesmo na mesma versão
    with engine.begin() as conn:
        _garantir_indices_e_view(conn)
    _salvar_versao_schema(max(versao_anterior, SCHEMA_VERSION_ATUAL))

    if migracoes_aplicadas:
        registrar_auditoria(
            "sistema",
            f"Migrações automáticas aplicadas: {'; '.join(migracoes_aplicadas)}",
            origem="WEB",
        )
        log.info("Migrações concluídas com sucesso. Schema atual: v%s", SCHEMA_VERSION_ATUAL)

    return {
        "status": "ok",
        "versao_atual": max(versao_anterior, SCHEMA_VERSION_ATUAL),
        "migracoes_aplicadas": migracoes_aplicadas,
    }
