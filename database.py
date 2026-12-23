"""
Camada de Domínio e ORM Centralizado (SQLAlchemy 2.0+)
Sistema SaaS de Gestão de Estoque e Requisições

Substitui completamente o uso legado de sqlite3 por arquitetura relacional
robusta em PostgreSQL com suporte a pooling, transações ACID,
row-level locking (SELECT ... FOR UPDATE) e isolamento de regras de negócio.
"""

from datetime import datetime, date, time as dtime, timedelta
from typing import Optional, List, Tuple, Dict, Any, Union
from contextlib import contextmanager
import hashlib
import hmac
import math
import secrets
import json
import logging
import threading

from sqlalchemy import (
    create_engine, event, text, select, update, delete, func, or_,
    String, Text, Boolean, Integer, Numeric, DateTime, Time,
    ForeignKey, CheckConstraint, Index
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship,
    sessionmaker, Session, object_session
)

from config import DATABASE_URL, ITERACOES_HASH, TAMANHO_MIN_SENHA, PASTA_REDE_PADRAO
from core.licensing import LimitePlanoExcedidoError  # noqa: F401 (re-exportado para Desktop/Web)

log = logging.getLogger("estoque.db")

from sqlalchemy.pool import StaticPool

# =====================================================================
# CONFIGURAÇÃO DA ENGINE E POOLING
# =====================================================================
engine_kwargs: Dict[str, Any] = {
    "pool_pre_ping": True,
}

if DATABASE_URL.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    if ":memory:" in DATABASE_URL:
        engine_kwargs["poolclass"] = StaticPool
else:
    engine_kwargs["pool_recycle"] = 300
    engine_kwargs["pool_size"] = 10
    engine_kwargs["max_overflow"] = 20
    engine_kwargs["pool_timeout"] = 15

engine = create_engine(DATABASE_URL, **engine_kwargs)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _configurar_sqlite_concorrencia(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=15000")
            if ":memory:" not in DATABASE_URL:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
        finally:
            cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


# =====================================================================
# MODELOS DECLARATIVOS (ORM)
# =====================================================================
class Base(DeclarativeBase):
    pass


class Configuracao(Base):
    __tablename__ = "configuracoes"

    chave: Mapped[str] = mapped_column(String(100), primary_key=True)
    valor: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    descricao: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now(), onupdate=func.now())


class Setor(Base):
    __tablename__ = "setores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())


class Turno(Base):
    __tablename__ = "turnos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    hora_inicio: Mapped[dtime] = mapped_column(Time, nullable=False)
    hora_fim: Mapped[dtime] = mapped_column(Time, nullable=False)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)


class Admin(Base):
    __tablename__ = "admins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    usuario: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    senha_hash: Mapped[str] = mapped_column(Text, nullable=False)
    tentativas: Mapped[int] = mapped_column(Integer, default=0)
    bloqueado: Mapped[bool] = mapped_column(Boolean, default=False)
    conta_master: Mapped[bool] = mapped_column(Boolean, default=False)
    papel: Mapped[str] = mapped_column(String(32), default="operador", nullable=False)  # master | cadastro | operador
    trocar_senha: Mapped[bool] = mapped_column(Boolean, default=False)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())

    @property
    def papel_efetivo(self) -> str:
        from core.security import normalizar_papel
        return normalizar_papel(self.papel, conta_master=bool(self.conta_master))

    @property
    def is_master(self) -> bool:
        return bool(self.conta_master) or (str(self.papel or "").strip().lower() == "master")

    @is_master.setter
    def is_master(self, valor: bool) -> None:
        self.conta_master = bool(valor)
        if valor:
            self.papel = "master"

    @property
    def ativo(self) -> bool:
        return not bool(self.bloqueado)

    @ativo.setter
    def ativo(self, valor: bool) -> None:
        self.bloqueado = not bool(valor)

    @property
    def tentativas_falhas(self) -> int:
        return int(self.tentativas or 0)

    @tentativas_falhas.setter
    def tentativas_falhas(self, valor: int) -> None:
        self.tentativas = int(valor or 0)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    escopo: Mapped[str] = mapped_column(String(30), default="read")  # 'read' ou 'read_write'
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    ultimo_uso: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    criado_por: Mapped[str] = mapped_column(String(80), default="sistema")
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())


class Produto(Base):
    __tablename__ = "produtos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo_fornecedor: Mapped[Optional[str]] = mapped_column(String(50), unique=True, nullable=True)
    codigo_interno: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    descricao: Mapped[str] = mapped_column(String(200), nullable=False)
    categoria: Mapped[str] = mapped_column(String(80), default="Geral")
    material_tipo: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # PLA, PETG, ABS, TPU, Resina, etc.
    cor: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)  # Preto, Branco, Cinza, etc.
    unidade_medida: Mapped[str] = mapped_column(String(10), default="UN")
    peso_carretel_vazio_g: Mapped[float] = mapped_column(Numeric(10, 3), default=0.0)  # Peso da tara do carretel vazio (g)
    estoque_atual: Mapped[float] = mapped_column(Numeric(12, 3), default=0.0)
    estoque_minimo: Mapped[float] = mapped_column(Numeric(12, 3), default=0.0)
    estoque_critico: Mapped[float] = mapped_column(Numeric(12, 3), default=0.0)  # Limiar de esgotamento iminente (g ou un)
    sensivel_umidade: Mapped[bool] = mapped_column(Boolean, default=False)  # Exige armazenamento em Dry Box
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now(), onupdate=func.now())

    movimentacoes: Mapped[List["MovimentacaoEstoque"]] = relationship("MovimentacaoEstoque", back_populates="produto")


class Pedido(Base):
    __tablename__ = "pedidos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    turno_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("turnos.id", ondelete="SET NULL"), nullable=True)
    turno_nome: Mapped[str] = mapped_column(String(50), nullable=False)
    setor_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("setores.id", ondelete="SET NULL"), nullable=True)
    setor_nome: Mapped[str] = mapped_column(String(100), nullable=False)
    equipamento: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)  # Impressora 3D ou estação de trabalho
    solicitante: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pendente")  # 'pendente', 'em_separacao', 'realizado', 'cancelado'
    operador_separacao: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    separado_em: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    entregue_em: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exportado: Mapped[bool] = mapped_column(Boolean, default=False)

    itens: Mapped[List["ItemPedido"]] = relationship("ItemPedido", back_populates="pedido", cascade="all, delete-orphan")


class ItemPedido(Base):
    __tablename__ = "itens_pedido"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pedido_id: Mapped[int] = mapped_column(Integer, ForeignKey("pedidos.id", ondelete="CASCADE"), nullable=False)
    produto_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("produtos.id", ondelete="SET NULL"), nullable=True)
    codigo: Mapped[str] = mapped_column(String(50), nullable=False)
    produto_descricao: Mapped[str] = mapped_column(String(200), nullable=False)
    qtd: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False)
    medida: Mapped[str] = mapped_column(String(10), default="UN")

    pedido: Mapped["Pedido"] = relationship("Pedido", back_populates="itens")


class MovimentacaoEstoque(Base):
    __tablename__ = "movimentacoes_estoque"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    produto_id: Mapped[int] = mapped_column(Integer, ForeignKey("produtos.id", ondelete="RESTRICT"), nullable=False)
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)  # 'ENTRADA', 'SAIDA', 'AJUSTE'
    quantidade: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False)
    saldo_anterior: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False)
    saldo_posterior: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False)
    motivo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pedido_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("pedidos.id", ondelete="SET NULL"), nullable=True)
    operador: Mapped[str] = mapped_column(String(80), nullable=False)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())

    produto: Mapped["Produto"] = relationship("Produto", back_populates="movimentacoes")


class Auditoria(Base):
    __tablename__ = "auditoria"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    data_hora: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    usuario: Mapped[str] = mapped_column(String(80), nullable=False)
    origem: Mapped[str] = mapped_column(String(30), default="DESKTOP")  # 'DESKTOP', 'WEB', 'API'
    acao: Mapped[str] = mapped_column(Text, nullable=False)
    detalhes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON serializado ou texto


class Webhook(Base):
    __tablename__ = "webhooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    eventos: Mapped[str] = mapped_column(Text, nullable=False)  # ex: "pedido.criado,pedido.realizado,estoque.baixo"
    secret_token: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())


class Impressora(Base):
    __tablename__ = "impressoras"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    tecnologia: Mapped[str] = mapped_column(String(20), default="FDM")  # 'FDM' ou 'SLA'
    setor_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("setores.id", ondelete="SET NULL"), nullable=True)
    status_operacional: Mapped[str] = mapped_column(String(30), default="disponivel")  # 'disponivel', 'imprimindo', 'alerta', 'manutencao', 'offline'
    filamento_atual_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("produtos.id", ondelete="SET NULL"), nullable=True)
    nivel_filamento_status: Mapped[str] = mapped_column(String(20), default="suficiente")  # 'suficiente', 'acabando', 'sem_filamento'
    ultimo_checklist_em: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())

    checklists: Mapped[List["ChecklistMaquina"]] = relationship(
        "ChecklistMaquina", back_populates="impressora", cascade="all, delete-orphan"
    )


class ChecklistMaquina(Base):
    __tablename__ = "checklists_maquinas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    impressora_id: Mapped[int] = mapped_column(Integer, ForeignKey("impressoras.id", ondelete="CASCADE"), nullable=False)
    turno_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("turnos.id", ondelete="SET NULL"), nullable=True)
    turno_nome: Mapped[str] = mapped_column(String(50), nullable=False)
    momento: Mapped[str] = mapped_column(String(30), default="pre_impressao")  # 'pre_impressao', 'troca_turno', 'pos_manutencao'
    operador: Mapped[str] = mapped_column(String(100), nullable=False)

    # Filamento / Resina carregado
    filamento_produto_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("produtos.id", ondelete="SET NULL"), nullable=True)
    nivel_filamento: Mapped[str] = mapped_column(String(20), default="suficiente")  # 'suficiente', 'acabando', 'sem_filamento'
    peso_estimado_carretel_g: Mapped[Optional[float]] = mapped_column(Numeric(10, 2), nullable=True)

    # Checkup de Temperatura
    temp_bico_atual: Mapped[Optional[float]] = mapped_column(Numeric(6, 2), nullable=True)
    temp_bico_alvo: Mapped[Optional[float]] = mapped_column(Numeric(6, 2), nullable=True)
    temp_mesa_atual: Mapped[Optional[float]] = mapped_column(Numeric(6, 2), nullable=True)
    temp_mesa_alvo: Mapped[Optional[float]] = mapped_column(Numeric(6, 2), nullable=True)
    temperatura_ok: Mapped[bool] = mapped_column(Boolean, default=True)

    # Nivelamento & Estado Geral de Hardware
    nivelamento_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    limpeza_mesa_cuba_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    extrusora_bico_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    correias_eixos_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    estado_geral: Mapped[str] = mapped_column(String(20), default="aprovada")  # 'aprovada', 'atencao', 'reprovada'
    observacoes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())

    impressora: Mapped["Impressora"] = relationship("Impressora", back_populates="checklists")


# =====================================================================
# ENFORCEMENT DE COTA DE IMPRESSORAS NA CAMADA ORM (ZERO BYPASS)
# =====================================================================
# Qualquer INSERT de impressora ativa ou reativação (ativo False -> True) passa por aqui,
# independente da origem (PainelKanban Desktop, Portal /ti, API v1 ou scripts).
# A única exceção é o provisionamento interno de dados de demonstração do setup_db
# (session.info["provisionamento_sistema"] = True), nunca exposto a UI ou rotas HTTP.
_CHAVE_COTA_RESERVADA = "_cota_impressoras_reservadas"
CHAVE_PROVISIONAMENTO_SISTEMA = "provisionamento_sistema"


def _filtro_impressora_ativa():
    """Ativa = ativo TRUE (ou NULL legado, que o default trata como ativo)."""
    return or_(Impressora.ativo == True, Impressora.ativo.is_(None))  # noqa: E712


def contar_impressoras_ativas(db_ou_conexao: Any = None) -> int:
    """Conta impressoras ativas (não arquivadas/desativadas) usando a sessão/conexão informada."""
    stmt = select(func.count(Impressora.id)).where(_filtro_impressora_ativa())
    if db_ou_conexao is not None:
        return int(db_ou_conexao.execute(stmt).scalar_one() or 0)
    with get_db() as db:
        return int(db.execute(stmt).scalar_one() or 0)


def _validar_cota_impressora_flush(connection, target: "Impressora") -> None:
    sess = object_session(target)
    if sess is not None and sess.info.get(CHAVE_PROVISIONAMENTO_SISTEMA):
        return

    from core.licensing import obter_status_licenca_por_conexao, verificar_cota_impressoras

    reservadas = int(sess.info.get(_CHAVE_COTA_RESERVADA, 0)) if sess is not None else 0
    qtd_ativas = contar_impressoras_ativas(connection) + reservadas
    lic = obter_status_licenca_por_conexao(connection)
    verificar_cota_impressoras(qtd_ativas, lic)  # lança LimitePlanoExcedidoError
    if sess is not None:
        sess.info[_CHAVE_COTA_RESERVADA] = reservadas + 1


@event.listens_for(Session, "before_flush")
def _resetar_reserva_cota_impressoras(session, _flush_context, _instances):
    session.info.pop(_CHAVE_COTA_RESERVADA, None)


@event.listens_for(Impressora, "before_insert")
def _cota_impressora_before_insert(_mapper, connection, target):
    if target.ativo is False:
        return
    _validar_cota_impressora_flush(connection, target)


@event.listens_for(Impressora, "before_update")
def _cota_impressora_before_update(_mapper, connection, target):
    hist = sa_inspect(target).attrs.ativo.history
    if not hist.has_changes():
        return
    antigo = hist.deleted[0] if hist.deleted else None
    if target.ativo is not False and antigo is False:
        _validar_cota_impressora_flush(connection, target)


# =====================================================================
# CONTEXT MANAGER DE SESSÃO COM COMMIT/ROLLBACK AUTOMÁTICO
# =====================================================================
@contextmanager
def get_db():
    """Fornece uma sessão transacional gerenciada com commit e rollback seguros."""
    session: Session = SessionLocal()
    try:
        yield session
        session.commit()
    except LimitePlanoExcedidoError as exc:
        session.rollback()
        log.warning("Operação bloqueada por limite de plano SaaS: %s", exc)
        raise
    except Exception as exc:
        session.rollback()
        log.exception("Erro na transação de banco de dados: %s", exc)
        raise
    finally:
        session.close()


# =====================================================================
# SERVIÇOS DE DOMÍNIO E REGRAS DE NEGÓCIO CENTRALIZADAS
# =====================================================================
def testar_conexao_db() -> Tuple[bool, str]:
    """Testa se o banco de dados configurado está acessível e operacional."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "Conexão com o banco de dados bem-sucedida."
    except Exception as exc:
        return False, f"Falha de conexão com o banco de dados:\n{exc}"


def obter_config(chave: str, padrao: str = "") -> str:
    """Busca o valor de uma configuração na tabela configuracoes."""
    try:
        with get_db() as db:
            cfg = db.execute(select(Configuracao).where(Configuracao.chave == chave)).scalar_one_or_none()
            if cfg and cfg.valor is not None:
                return cfg.valor
    except Exception as exc:
        log.warning("Erro ao obter config '%s': %s", chave, exc)
    return padrao


def salvar_config(chave: str, valor: str, descricao: str = "") -> None:
    """Atualiza ou insere uma configuração no sistema."""
    with get_db() as db:
        cfg = db.execute(select(Configuracao).where(Configuracao.chave == chave)).scalar_one_or_none()
        if cfg:
            cfg.valor = valor
            if descricao:
                cfg.descricao = descricao
            cfg.atualizado_em = datetime.now()
        else:
            novo = Configuracao(chave=chave, valor=valor, descricao=descricao)
            db.add(novo)


# =====================================================================
# RE-EXPORTAÇÃO DE COMPATIBILIDADE A PARTIR DO PACOTE core/
# =====================================================================
from core.security import (
    hash_senha,
    verificar_senha,
    validar_protecao_master,
    validar_forca_senha,
)
from core.shifts import obter_turno_atual
from core.audit import registrar_auditoria


# =====================================================================
# GESTÃO SEGURA DE ADMINISTRADORES & USUÁRIO MASTER INICIAL (ONBOARDING)
# =====================================================================
def existe_usuario_master() -> bool:
    """Retorna True se já existir pelo menos um administrador Master cadastrado no banco."""
    try:
        with get_db() as db:
            qtd = db.execute(
                select(func.count(Admin.id)).where(Admin.conta_master == True)
            ).scalar_one()
            return int(qtd or 0) > 0
    except Exception as exc:
        log.warning("Erro ao verificar existência de usuário Master: %s", exc)
        return False


def obter_usuario_master() -> Optional[Admin]:
    """Retorna o registro do Usuário Master Principal (menor ID com conta_master=True)."""
    try:
        with get_db() as db:
            return db.execute(
                select(Admin).where(Admin.conta_master == True).order_by(Admin.id.asc()).limit(1)
            ).scalar_one_or_none()
    except Exception as exc:
        log.warning("Erro ao consultar usuário Master: %s", exc)
        return None


_MASTER_CREATION_LOCK = threading.Lock()


def criar_usuario_master_inicial(usuario: str, senha: str, origem: str = "DESKTOP") -> Admin:
    """
    Cria o Usuário Master Principal no primeiro boot (onboarding urgente).
    - Protegido por lock em memória + revalidação transacional contra corrida (REQ-009/A11).
    - Só é permitido quando existe_usuario_master() é False (caso contrário lança PermissionError).
    - Valida nome de usuário (mín. 4 caracteres, normalizado em minúsculas, sem espaços).
    - Valida senha forte (mín. 8 caracteres, rejeitando SENHAS_PADRAO_INSEGURAS).
    - Cria com conta_master=True (is_master=True), bloqueado=False (ativo=True) e registra em auditoria.
    """
    with _MASTER_CREATION_LOCK:
        return _criar_usuario_master_inicial_locked(usuario=usuario, senha=senha, origem=origem)


def _criar_usuario_master_inicial_locked(usuario: str, senha: str, origem: str = "DESKTOP") -> Admin:
    if existe_usuario_master():
        raise PermissionError("Já existe um usuário Master principal cadastrado no sistema.")

    usuario_norm = (usuario or "").strip().lower()
    if len(usuario_norm) < 4:
        raise ValueError("O nome do usuário Master deve ter ao menos 4 caracteres.")
    if any(ch.isspace() for ch in usuario_norm):
        raise ValueError("O nome do usuário Master não pode conter espaços.")

    valida, msg_senha = validar_forca_senha(senha)
    if not valida:
        raise ValueError(msg_senha)

    with get_db() as db:
        # Revalidação transacional contra race condition de criação simultânea
        ja_existe_master = db.execute(
            select(func.count(Admin.id)).where(Admin.conta_master == True)
        ).scalar_one()
        if int(ja_existe_master or 0) > 0:
            raise PermissionError("Já existe um usuário Master principal cadastrado no sistema.")

        existente = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == usuario_norm)
        ).scalar_one_or_none()
        if existente:
            raise ValueError(f"Já existe uma conta cadastrada com o usuário '{usuario_norm}'.")

        novo_master = Admin(
            usuario=usuario_norm,
            senha_hash=hash_senha(senha),
            tentativas=0,
            bloqueado=False,
            conta_master=True,
            papel="master",
            trocar_senha=False,
            criado_em=datetime.now(),
        )
        db.add(novo_master)
        db.flush()
        db.refresh(novo_master)

    registrar_auditoria(
        usuario_norm,
        f"Configuração inicial: criou o Usuário Master Principal '{usuario_norm}'",
        origem=origem,
    )
    return novo_master


def autenticar_admin(
    usuario: str,
    senha: str,
    origem: str = "DESKTOP",
    detalhe_ip: Optional[str] = None,
) -> Tuple[bool, Optional[Admin], str, int]:
    """
    Autentica um administrador com política diferenciada para Master vs comum:
    - Admins comuns: bloqueiam após 3 tentativas incorretas consecutivas (HTTP 403).
    - Usuário Master (is_master=True): IMUNE a bloqueio por falhas de senha (zero lockout),
      registrando todas as tentativas incorretas na auditoria.
    Retorna (autenticado, admin_obj, mensagem, http_status).
    """
    usuario_limpo = (usuario or "").strip().lower()
    sufixo_ip = f" (IP: {detalhe_ip})" if detalhe_ip else ""

    if not usuario_limpo or not senha:
        return False, None, "Informe usuário e senha.", 400

    audit_usuario: Optional[str] = None
    audit_acao: Optional[str] = None
    resultado: Tuple[bool, Optional[Admin], str, int]

    with get_db() as db:
        adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == usuario_limpo)
        ).scalar_one_or_none()

        if not adm:
            audit_usuario = usuario_limpo
            audit_acao = f"Tentativa de login com usuário inexistente{sufixo_ip}"
            resultado = (False, None, "Usuário ou senha inválidos.", 401)
        elif adm.bloqueado and not adm.conta_master:
            audit_usuario = adm.usuario
            audit_acao = f"Tentativa de login em conta bloqueada{sufixo_ip}"
            resultado = (
                False,
                adm,
                "Conta bloqueada após excesso de tentativas. Contate o administrador Master.",
                403,
            )
        elif verificar_senha(senha, adm.senha_hash):
            adm.tentativas = 0
            if adm.conta_master:
                adm.bloqueado = False
            db.flush()
            db.refresh(adm)
            resultado = (True, adm, "Autenticado com sucesso.", 200)
        else:
            # Senha incorreta
            adm.tentativas = int(adm.tentativas or 0) + 1
            tentativas_atual = adm.tentativas
            if adm.conta_master:
                # Usuário Master NUNCA é bloqueado por tentativas falhas
                adm.bloqueado = False
                db.flush()
                db.refresh(adm)
                audit_usuario = adm.usuario
                audit_acao = f"Tentativa de senha incorreta na conta Master (tentativa {tentativas_atual}, imune a bloqueio){sufixo_ip}"
                resultado = (False, adm, "Usuário ou senha inválidos.", 401)
            else:
                bloqueou = False
                if tentativas_atual >= 3:
                    adm.bloqueado = True
                    bloqueou = True
                db.flush()
                db.refresh(adm)
                audit_usuario = adm.usuario
                audit_acao = (
                    f"Falha de login administrativo (tentativa {tentativas_atual}"
                    f"{', conta bloqueada' if bloqueou else ''}){sufixo_ip}"
                )
                msg = (
                    "Conta bloqueada após 3 tentativas incorretas."
                    if bloqueou
                    else f"Usuário ou senha inválidos. Tentativa {tentativas_atual}/3."
                )
                resultado = (False, adm, msg, (403 if bloqueou else 401))

    if audit_usuario and audit_acao:
        registrar_auditoria(audit_usuario, audit_acao, origem=origem)
    return resultado


def criar_admin(
    usuario: str,
    senha: str,
    papel: str = "operador",
    usuario_executor: str = "sistema",
    origem: str = "DESKTOP",
) -> Admin:
    """
    Cria um novo usuário administrativo com papel RBAC explícito ('master', 'cadastro' ou 'operador').
    Apenas um usuário Master (ou 'sistema' interno) pode criar contas.
    """
    from core.security import PAPEIS_VALIDOS

    usuario_norm = (usuario or "").strip().lower()
    if len(usuario_norm) < 4 or any(ch.isspace() for ch in usuario_norm):
        raise ValueError("O nome de usuário deve ter ao menos 4 caracteres e não conter espaços.")

    papel_norm = (papel or "operador").strip().lower()
    if papel_norm not in PAPEIS_VALIDOS:
        raise ValueError(f"Papel inválido: '{papel}'. Use um de: {', '.join(PAPEIS_VALIDOS)}.")

    valida, msg_senha = validar_forca_senha(senha)
    if not valida:
        raise ValueError(msg_senha)

    exec_norm = (usuario_executor or "").strip().lower()
    with get_db() as db:
        if exec_norm and exec_norm != "sistema":
            exec_adm = db.execute(
                select(Admin).where(func.lower(Admin.usuario) == exec_norm)
            ).scalar_one_or_none()
            if exec_adm is None or not exec_adm.is_master or exec_adm.bloqueado:
                raise PermissionError("Apenas um Usuário Master ativo pode criar novas contas.")

        if db.execute(select(Admin).where(func.lower(Admin.usuario) == usuario_norm)).scalar_one_or_none():
            raise ValueError(f"O usuário '{usuario_norm}' já existe.")

        novo = Admin(
            usuario=usuario_norm,
            senha_hash=hash_senha(senha),
            tentativas=0,
            bloqueado=False,
            conta_master=(papel_norm == "master"),
            papel=papel_norm,
            trocar_senha=False,
            criado_em=datetime.now(),
        )
        db.add(novo)
        db.flush()
        db.refresh(novo)

    registrar_auditoria(usuario_executor, f"Criou conta '{usuario_norm}' com papel '{papel_norm}'", origem=origem)
    return novo


def alterar_papel_admin(
    target_usuario: str,
    novo_papel: str,
    usuario_executor: str,
    origem: str = "DESKTOP",
) -> Admin:
    """
    Altera o papel RBAC de um usuário ('master', 'cadastro' ou 'operador').
    Exige executor Master ativo e impede deixar o sistema com 0 Masters ativos.
    """
    from core.security import PAPEIS_VALIDOS

    alvo_norm = (target_usuario or "").strip().lower()
    exec_norm = (usuario_executor or "").strip().lower()
    papel_norm = (novo_papel or "").strip().lower()
    if papel_norm not in PAPEIS_VALIDOS:
        raise ValueError(f"Papel inválido: '{novo_papel}'. Use um de: {', '.join(PAPEIS_VALIDOS)}.")

    with get_db() as db:
        exec_adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == exec_norm)
        ).scalar_one_or_none()
        if exec_adm is None or not exec_adm.is_master or exec_adm.bloqueado:
            raise PermissionError("Apenas um Usuário Master ativo pode alterar papéis de usuários.")

        adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == alvo_norm)
        ).scalar_one_or_none()
        if not adm:
            raise ValueError(f"Usuário '{target_usuario}' não encontrado.")

        if adm.is_master and papel_norm != "master":
            masters_ativos = db.execute(
                select(func.count(Admin.id)).where(Admin.conta_master == True, Admin.bloqueado == False)
            ).scalar_one()
            if int(masters_ativos or 0) <= 1:
                raise PermissionError("Não é permitido rebaixar o único Usuário Master ativo do sistema.")

        adm.papel = papel_norm
        adm.conta_master = (papel_norm == "master")
        db.flush()
        db.refresh(adm)
        nome_alvo = adm.usuario

    registrar_auditoria(usuario_executor, f"Alterou papel de '{nome_alvo}' para '{papel_norm}'", origem=origem)
    return adm


def excluir_admin(target_usuario: str, usuario_executor: str, origem: str = "DESKTOP") -> bool:
    """Exclui um administrador. Proíbe excluir o último Master ativo, não-Master excluindo Master ou autoexclusão."""
    alvo_norm = (target_usuario or "").strip().lower()
    exec_norm = (usuario_executor or "").strip().lower()

    with get_db() as db:
        adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == alvo_norm)
        ).scalar_one_or_none()
        if not adm:
            return False
        if adm.usuario.lower() == exec_norm:
            raise PermissionError("Não é permitido excluir o próprio usuário logado.")
        if adm.conta_master:
            exec_adm = db.execute(
                select(Admin).where(func.lower(Admin.usuario) == exec_norm)
            ).scalar_one_or_none()
            masters_ativos = db.execute(
                select(func.count(Admin.id)).where(Admin.conta_master == True, Admin.bloqueado == False)
            ).scalar_one()
            if exec_adm is None or not exec_adm.is_master or int(masters_ativos or 0) <= 1:
                raise PermissionError("O usuário Master principal não pode ser excluído ou desativado.")
        nome_removido = adm.usuario
        db.delete(adm)

    registrar_auditoria(usuario_executor, f"Excluiu conta admin '{nome_removido}'", origem=origem)
    return True


def alterar_status_admin(
    target_usuario: str,
    ativo: bool,
    usuario_executor: str,
    origem: str = "DESKTOP",
) -> Admin:
    """Ativa/desbloqueia ou desativa/bloqueia um administrador. Proíbe desativar o último Master ativo."""
    alvo_norm = (target_usuario or "").strip().lower()
    exec_norm = (usuario_executor or "").strip().lower()

    with get_db() as db:
        adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == alvo_norm)
        ).scalar_one_or_none()
        if not adm:
            raise ValueError(f"Administrador '{target_usuario}' não encontrado.")
        if adm.conta_master and not bool(ativo):
            exec_adm = db.execute(
                select(Admin).where(func.lower(Admin.usuario) == exec_norm)
            ).scalar_one_or_none()
            masters_ativos = db.execute(
                select(func.count(Admin.id)).where(Admin.conta_master == True, Admin.bloqueado == False)
            ).scalar_one()
            if exec_adm is None or not exec_adm.is_master or int(masters_ativos or 0) <= 1:
                raise PermissionError("O usuário Master principal não pode ser excluído ou desativado.")

        adm.bloqueado = not bool(ativo)
        if ativo:
            adm.tentativas = 0
        db.flush()
        db.refresh(adm)
        nome_alvo = adm.usuario

    acao_txt = "Desbloqueou/Ativou" if ativo else "Desativou/Bloqueou"
    registrar_auditoria(usuario_executor, f"{acao_txt} conta admin '{nome_alvo}'", origem=origem)
    return adm


def alterar_senha_admin(
    target_usuario: str,
    nova_senha: str,
    usuario_executor: str,
    origem: str = "DESKTOP",
) -> Admin:
    """
    Altera a senha de um administrador.
    Regra de autoproteção do Master: se o alvo tiver is_master=True, SOMENTE o próprio
    usuário Master autenticado (usuario_executor == target_usuario) pode alterar sua senha.
    """
    alvo_norm = (target_usuario or "").strip().lower()
    exec_norm = (usuario_executor or "").strip().lower()

    valida, msg_senha = validar_forca_senha(nova_senha)
    if not valida:
        raise ValueError(msg_senha)

    with get_db() as db:
        adm = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == alvo_norm)
        ).scalar_one_or_none()
        if not adm:
            raise ValueError(f"Administrador '{target_usuario}' não encontrado.")

        if adm.conta_master and exec_norm != adm.usuario.lower():
            raise PermissionError(
                "A senha do usuário Master só pode ser alterada por ele mesmo autenticado em sua própria conta."
            )

        adm.senha_hash = hash_senha(nova_senha)
        adm.trocar_senha = False
        adm.tentativas = 0
        db.flush()
        db.refresh(adm)
        nome_alvo = adm.usuario

    registrar_auditoria(
        usuario_executor,
        f"Alterou a senha da conta '{nome_alvo}'" if exec_norm != alvo_norm else "Alterou a própria senha",
        origem=origem,
    )
    return adm


def movimentar_estoque(
    db: Session,
    produto_id: int,
    tipo: str,
    quantidade: float,
    operador: str,
    motivo: str = "",
    pedido_id: Optional[int] = None,
    peso_bruto: Optional[float] = None
) -> Tuple[MovimentacaoEstoque, float]:
    """
    Executa a movimentação de estoque com row-level lock (SELECT ... FOR UPDATE).
    Garante integridade ACID e cria registro imutável no ledger de movimentações.
    Se 'peso_bruto' for informado (pesagem em balança de bancada para carretéis),
    calcula automaticamente: líquido = max(0.0, peso_bruto - tara_carretel_vazio).
    Retorna (registro_movimentacao, saldo_posterior).
    """
    tipo_up = tipo.upper()
    if tipo_up not in ("ENTRADA", "SAIDA", "AJUSTE"):
        raise ValueError(f"Tipo de movimentação inválido: '{tipo}'. Use ENTRADA, SAIDA ou AJUSTE.")

    # Trava a linha do produto no banco para evitar race conditions
    query = select(Produto).where(Produto.id == produto_id)
    if not DATABASE_URL.startswith("sqlite"):
        query = query.with_for_update()

    produto = db.execute(query).scalar_one_or_none()
    if not produto:
        raise ValueError(f"Produto ID {produto_id} não encontrado.")

    saldo_anterior = float(produto.estoque_atual or 0.0)
    if not math.isfinite(saldo_anterior):
        raise ValueError("Saldo atual do produto está corrompido (valor não finito).")

    # Ajuste automático por pesagem física com desconto de tara (bench-scale)
    if peso_bruto is not None:
        try:
            peso_bruto_f = float(peso_bruto)
        except (TypeError, ValueError):
            raise ValueError("Peso bruto inválido.")
        if not math.isfinite(peso_bruto_f):
            raise ValueError("Peso bruto deve ser um número finito.")
        if peso_bruto_f < 0:
            raise ValueError("Peso bruto não pode ser negativo.")

        tara = float(produto.peso_carretel_vazio_g or 0.0)
        if not math.isfinite(tara) or tara < 0:
            tara = 0.0
        peso_liquido = max(0.0, peso_bruto_f - tara)

        if tipo_up in ("ENTRADA", "SAIDA") and peso_liquido <= 0.0:
            raise ValueError(
                "Peso líquido após desconto da tara deve ser maior que zero para movimentações de ENTRADA ou SAIDA."
            )

        info_tara = f"[Pesagem Balança: Bruto={peso_bruto_f:g}g, Tara={tara:g}g -> Líq={peso_liquido:g}g]"
        motivo = f"{motivo} {info_tara}".strip() if motivo else info_tara

        if tipo_up == "AJUSTE":
            saldo_posterior = peso_liquido
            qtd = abs(saldo_posterior - saldo_anterior)
        elif tipo_up == "ENTRADA":
            qtd = peso_liquido
            saldo_posterior = saldo_anterior + qtd
        else:  # SAIDA
            qtd = peso_liquido
            saldo_posterior = saldo_anterior - qtd
    else:
        try:
            qtd = float(quantidade)
        except (TypeError, ValueError):
            raise ValueError("Quantidade inválida.")
        if not math.isfinite(qtd):
            raise ValueError("Quantidade deve ser um número finito.")
        if tipo_up == "AJUSTE":
            if qtd < 0:
                raise ValueError("Saldo de ajuste não pode ser negativo.")
            saldo_posterior = qtd
            qtd = abs(saldo_posterior - saldo_anterior)
        else:
            if qtd <= 0:
                raise ValueError("Quantidade deve ser maior que zero.")
            if tipo_up == "ENTRADA":
                saldo_posterior = saldo_anterior + qtd
            else:  # SAIDA
                saldo_posterior = saldo_anterior - qtd

    if not math.isfinite(saldo_posterior):
        raise ValueError("Saldo resultante inválido (valor não finito).")
    if saldo_posterior < 0:
        raise ValueError(
            f"Saldo insuficiente em estoque para '{produto.codigo_interno}' "
            f"(disponível: {saldo_anterior:g}, solicitado: {qtd:g})."
        )

    produto.estoque_atual = saldo_posterior
    produto.atualizado_em = datetime.now()

    movimentacao = MovimentacaoEstoque(
        produto_id=produto_id,
        tipo=tipo_up,
        quantidade=qtd,
        saldo_anterior=saldo_anterior,
        saldo_posterior=saldo_posterior,
        motivo=motivo or f"Movimentação manual {tipo_up}",
        pedido_id=pedido_id,
        operador=operador,
        criado_em=datetime.now()
    )
    db.add(movimentacao)
    db.flush()
    db.refresh(movimentacao)

    return movimentacao, saldo_posterior


def gerar_api_key(nome: str, escopo: str = "read", criado_por: str = "sistema") -> Tuple[str, ApiKey]:
    """
    Gera uma chave de API segura no formato 'sk_live_<token>'.
    Armazena apenas o prefixo e o hash SHA-256 no banco.
    Retorna a chave em texto puro (exibida apenas uma vez) e o modelo salvo.
    """
    if escopo not in ("read", "read_write"):
        raise ValueError("Escopo deve ser 'read' ou 'read_write'.")

    raw_token = secrets.token_urlsafe(32)
    raw_key = f"sk_live_{raw_token}"
    prefix = raw_key[:14]
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    with get_db() as db:
        api_key = ApiKey(
            nome=nome,
            key_prefix=prefix,
            key_hash=key_hash,
            escopo=escopo,
            ativo=True,
            criado_por=criado_por,
            criado_em=datetime.now()
        )
        db.add(api_key)
        db.flush()
        db.refresh(api_key)

    registrar_auditoria(criado_por, f"Gerou chave de API: '{nome}' (prefixo: {prefix}, escopo: {escopo})", "API")
    return raw_key, api_key


def validar_api_key(raw_key: str, escopo_necessario: str = "read") -> Tuple[bool, Optional[ApiKey], str]:
    """
    Valida a chave informada contra os hashes cadastrados (SHA-256).
    Atualiza a data de último uso quando válida.
    Retorna (valido: bool, chave_obj: Optional[ApiKey], mensagem: str).
    - Se chave_obj is None: Chave ausente, inválida ou revogada (HTTP 401).
    - Se chave_obj is not None e valido is False: Escopo insuficiente (HTTP 403).
    - Se valido is True: Autorizado (HTTP 200).
    """
    if not raw_key:
        return False, None, "Chave de API não fornecida no cabeçalho."

    key_hash = hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()

    with get_db() as db:
        chave = db.execute(
            select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.ativo == True)
        ).scalar_one_or_none()

        if not chave:
            return False, None, "Chave de API inválida, inativa ou revogada."

        if escopo_necessario == "read_write" and chave.escopo != "read_write":
            return False, chave, "Acesso negado: permissão de escrita necessária (requer escopo read_write)."

        chave.ultimo_uso = datetime.now()
        return True, chave, "Autorizado"


# =====================================================================
# SERVIÇOS DE WEBHOOKS
# =====================================================================
def listar_webhooks(apenas_ativos: bool = False, evento: Optional[str] = None) -> List[Webhook]:
    """Retorna lista de webhooks cadastrados, com filtros opcionais."""
    with get_db() as db:
        query = select(Webhook)
        if apenas_ativos:
            query = query.where(Webhook.ativo == True)
        webhooks = db.execute(query.order_by(Webhook.id.desc())).scalars().all()

        if evento:
            evento_limpo = evento.strip().lower()
            return [
                w for w in webhooks
                if "*" in [e.strip() for e in w.eventos.split(",")]
                or evento_limpo in [e.strip().lower() for e in w.eventos.split(",")]
            ]
        return webhooks


def criar_webhook(
    nome: str,
    url: str,
    eventos: Union[List[str], str],
    secret_token: Optional[str] = None,
    criado_por: str = "sistema"
) -> Webhook:
    """Cadastra um novo webhook no banco de dados."""
    if isinstance(eventos, list):
        eventos_str = ",".join(e.strip() for e in eventos if e.strip())
    else:
        eventos_str = str(eventos).strip()

    with get_db() as db:
        webhook = Webhook(
            nome=nome.strip(),
            url=url.strip(),
            eventos=eventos_str,
            secret_token=secret_token.strip() if secret_token else None,
            ativo=True,
            criado_em=datetime.now()
        )
        db.add(webhook)
        db.flush()
        db.refresh(webhook)

    registrar_auditoria(criado_por, f"Cadastrou Webhook '{nome}' ({url}) para eventos: [{eventos_str}]", "API")
    return webhook


def alternar_status_webhook(webhook_id: int, operador: str = "sistema") -> Optional[Webhook]:
    """Alterna o status ativo/inativo de um webhook."""
    with get_db() as db:
        webhook = db.execute(select(Webhook).where(Webhook.id == webhook_id)).scalar_one_or_none()
        if not webhook:
            return None
        webhook.ativo = not webhook.ativo
        status_str = "ativo" if webhook.ativo else "inativo"
    registrar_auditoria(operador, f"Alterou status do Webhook #{webhook_id} para {status_str}", "API")
    return webhook


def excluir_webhook(webhook_id: int, operador: str = "sistema") -> bool:
    """Exclui um webhook cadastrado."""
    with get_db() as db:
        webhook = db.execute(select(Webhook).where(Webhook.id == webhook_id)).scalar_one_or_none()
        if not webhook:
            return False
        db.delete(webhook)
    registrar_auditoria(operador, f"Excluiu Webhook #{webhook_id}", "API")
    return True


# =====================================================================
# SERVIÇOS DE FROTA DE IMPRESSORAS & CHECKLIST OPERACIONAL
# =====================================================================
def registrar_checklist_maquina(
    impressora_id: int,
    operador: str,
    momento: str = "pre_impressao",
    filamento_produto_id: Optional[int] = None,
    nivel_filamento: str = "suficiente",
    peso_estimado_carretel_g: Optional[float] = None,
    temp_bico_atual: Optional[float] = None,
    temp_bico_alvo: Optional[float] = None,
    temp_mesa_atual: Optional[float] = None,
    temp_mesa_alvo: Optional[float] = None,
    temperatura_ok: bool = True,
    nivelamento_ok: bool = True,
    limpeza_mesa_cuba_ok: bool = True,
    extrusora_bico_ok: bool = True,
    correias_eixos_ok: bool = True,
    estado_geral: str = "aprovada",
    observacoes: Optional[str] = None,
    origem: str = "WEB"
) -> Dict[str, Any]:
    """
    Registra uma inspeção operacional de máquina 3D:
    - Resolve automaticamente o turno ativo via obter_turno_atual().
    - Rebaixa estado_geral de 'aprovada' para 'atencao' se houver falha em temperatura,
      nivelamento, extrusora/bico ou se nivel_filamento == 'sem_filamento'.
    - Atualiza a impressora (filamento atual, nível, timestamp e status_operacional).
    - Registra trilha em auditoria.
    """
    momento_limpo = (momento or "pre_impressao").strip().lower()
    if momento_limpo not in ("pre_impressao", "troca_turno", "pos_manutencao"):
        raise ValueError("Momento inválido. Use: pre_impressao, troca_turno ou pos_manutencao.")

    nivel_limpo = (nivel_filamento or "suficiente").strip().lower()
    if nivel_limpo not in ("suficiente", "acabando", "sem_filamento"):
        raise ValueError("Nível de filamento inválido. Use: suficiente, acabando ou sem_filamento.")

    estado_limpo = (estado_geral or "aprovada").strip().lower()
    if estado_limpo not in ("aprovada", "atencao", "reprovada"):
        raise ValueError("Estado geral inválido. Use: aprovada, atencao ou reprovada.")

    operador_limpo = (operador or "").strip()
    if not operador_limpo:
        raise ValueError("Nome do operador é obrigatório para o checklist.")

    temp_ok = bool(temperatura_ok)
    niv_ok = bool(nivelamento_ok)
    limp_ok = bool(limpeza_mesa_cuba_ok)
    ext_ok = bool(extrusora_bico_ok)
    corr_ok = bool(correias_eixos_ok)

    # Rebaixamento automático de veredicto se algum item crítico falhou
    if estado_limpo == "aprovada":
        if (not temp_ok) or (not niv_ok) or (not ext_ok) or (nivel_limpo == "sem_filamento"):
            estado_limpo = "atencao"

    # Define o novo status operacional da impressora
    if estado_limpo == "reprovada":
        novo_status_op = "manutencao"
    elif estado_limpo == "atencao" or nivel_limpo in ("acabando", "sem_filamento"):
        novo_status_op = "alerta"
    else:
        novo_status_op = "disponivel"

    motivos_alerta: List[str] = []
    if not temp_ok:
        motivos_alerta.append("Temperatura fora do padrão")
    if not niv_ok:
        motivos_alerta.append("Nivelamento irregular")
    if not ext_ok:
        motivos_alerta.append("Extrusora/bico com anomalia")
    if not limp_ok:
        motivos_alerta.append("Mesa/cuba necessita limpeza")
    if not corr_ok:
        motivos_alerta.append("Correias/eixos necessitam ajuste")
    if nivel_limpo == "acabando":
        motivos_alerta.append("Filamento/resina acabando")
    elif nivel_limpo == "sem_filamento":
        motivos_alerta.append("Máquina sem filamento/resina")
    if estado_limpo == "reprovada":
        motivos_alerta.append("Máquina reprovada na inspeção (enviada para manutenção)")

    possui_alerta = bool(
        motivos_alerta
        or estado_limpo in ("atencao", "reprovada")
        or novo_status_op in ("alerta", "manutencao")
    )

    turno_nome, _, turno_id = obter_turno_atual()
    agora = datetime.now()

    with get_db() as db:
        imp = db.execute(select(Impressora).where(Impressora.id == impressora_id)).scalar_one_or_none()
        if not imp:
            raise ValueError(f"Impressora ID {impressora_id} não encontrada.")

        prod_fil = None
        if filamento_produto_id is not None:
            prod_fil = db.execute(select(Produto).where(Produto.id == filamento_produto_id)).scalar_one_or_none()
            if not prod_fil:
                raise ValueError(f"Produto/filamento ID {filamento_produto_id} não encontrado.")
        elif imp.filamento_atual_id is not None:
            prod_fil = db.execute(select(Produto).where(Produto.id == imp.filamento_atual_id)).scalar_one_or_none()

        chk = ChecklistMaquina(
            impressora_id=imp.id,
            turno_id=turno_id,
            turno_nome=turno_nome,
            momento=momento_limpo,
            operador=operador_limpo,
            filamento_produto_id=prod_fil.id if prod_fil else None,
            nivel_filamento=nivel_limpo,
            peso_estimado_carretel_g=float(peso_estimado_carretel_g) if peso_estimado_carretel_g is not None else None,
            temp_bico_atual=float(temp_bico_atual) if temp_bico_atual is not None else None,
            temp_bico_alvo=float(temp_bico_alvo) if temp_bico_alvo is not None else None,
            temp_mesa_atual=float(temp_mesa_atual) if temp_mesa_atual is not None else None,
            temp_mesa_alvo=float(temp_mesa_alvo) if temp_mesa_alvo is not None else None,
            temperatura_ok=temp_ok,
            nivelamento_ok=niv_ok,
            limpeza_mesa_cuba_ok=limp_ok,
            extrusora_bico_ok=ext_ok,
            correias_eixos_ok=corr_ok,
            estado_geral=estado_limpo,
            observacoes=observacoes.strip() if observacoes and observacoes.strip() else None,
            criado_em=agora
        )
        db.add(chk)
        db.flush()

        # Atualiza estado atual da impressora na frota
        if prod_fil is not None:
            imp.filamento_atual_id = prod_fil.id
        imp.nivel_filamento_status = nivel_limpo
        imp.ultimo_checklist_em = agora
        imp.status_operacional = novo_status_op

        resultado = {
            "checklist_id": chk.id,
            "impressora_id": imp.id,
            "impressora_codigo": imp.codigo,
            "impressora_nome": imp.nome,
            "tecnologia": imp.tecnologia,
            "turno_nome": turno_nome,
            "momento": momento_limpo,
            "operador": operador_limpo,
            "filamento_produto_id": prod_fil.id if prod_fil else None,
            "filamento_codigo": prod_fil.codigo_interno if prod_fil else None,
            "filamento_descricao": prod_fil.descricao if prod_fil else None,
            "nivel_filamento": nivel_limpo,
            "peso_estimado_carretel_g": float(chk.peso_estimado_carretel_g) if chk.peso_estimado_carretel_g is not None else None,
            "temperatura_ok": temp_ok,
            "nivelamento_ok": niv_ok,
            "limpeza_mesa_cuba_ok": limp_ok,
            "extrusora_bico_ok": ext_ok,
            "correias_eixos_ok": corr_ok,
            "estado_geral": estado_limpo,
            "status_operacional": novo_status_op,
            "possui_alerta": possui_alerta,
            "motivos_alerta": motivos_alerta,
            "sugerir_requisicao_filamento": nivel_limpo in ("acabando", "sem_filamento"),
            "observacoes": chk.observacoes,
            "criado_em": agora.isoformat(),
        }

    registrar_auditoria(
        usuario=operador_limpo,
        acao=(
            f"Checklist #{resultado['checklist_id']} · {resultado['impressora_nome']} ({resultado['impressora_codigo']}) "
            f"[{estado_limpo.upper()} -> {novo_status_op.upper()} | Filamento: {nivel_limpo}]"
        ),
        origem=origem,
        detalhes=resultado
    )
    return resultado


def remover_impressora(
    impressora_id: int,
    operador: str = "DESKTOP",
    origem: str = "DESKTOP",
) -> Dict[str, Any]:
    """
    Remove permanentemente uma impressora da frota, removendo de forma segura os checklists
    vinculados antes da exclusão (evitando qualquer ForeignKeyViolation no PostgreSQL) e
    liberando imediatamente a vaga na cota de impressoras do plano SaaS.
    """
    with get_db() as db:
        imp = db.execute(select(Impressora).where(Impressora.id == int(impressora_id))).scalar_one_or_none()
        if imp is None:
            raise ValueError(f"Impressora ID {impressora_id} não encontrada.")

        codigo = imp.codigo
        nome = imp.nome
        tec = imp.tecnologia

        res_del_chks = db.execute(
            delete(ChecklistMaquina).where(ChecklistMaquina.impressora_id == imp.id)
        )
        checklists_removidos = int(res_del_chks.rowcount or 0)

        db.delete(imp)
        db.flush()
        total_ativas_restantes = contar_impressoras_ativas(db)

    registrar_auditoria(
        usuario=operador or "sistema",
        acao=(
            f"Removeu permanentemente a impressora [{codigo}] {nome} ({tec}) "
            f"({checklists_removidos} checklist(s) vinculado(s) removido(s))"
        ),
        origem=origem,
    )
    return {
        "id": int(impressora_id),
        "codigo": codigo,
        "nome": nome,
        "tecnologia": tec,
        "checklists_removidos": checklists_removidos,
        "total_ativas": total_ativas_restantes,
    }
