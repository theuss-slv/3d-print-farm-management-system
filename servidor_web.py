"""
Servidor Web e API RESTful de Gestão de TI (Flask + Flasgger / OpenAPI)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Fornece:
1. Interface Web responsiva para tablets e terminais de requisição operacional.
2. Rotas de integração em tempo real com o motor Gemini 2.5 Flash.
3. API RESTful versionada (/api/v1/...) para administração de TI, automação e ERP,
   protegida por autenticação X-API-Key e documentada interativamente via Swagger (/api/docs).
"""

from functools import wraps
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple, Union
import hmac
import os
import re
import secrets
import socket
import json
import threading
import time
import logging
import urllib.request
from logging.handlers import RotatingFileHandler

from flask import Flask, request, jsonify, render_template, Response, session, redirect, send_file, stream_with_context
from flasgger import Swagger
from sqlalchemy import select, func, desc, text

from config import (
    APP_DIR, RESOURCE_DIR, APP_VERSION,
    COMPANY_NAME, BRAND_DISPLAY, BRAND_SLOGAN, APP_NAME, APP_COPYRIGHT,
    FLASK_HOST, FLASK_PORT, FLASK_DEBUG, FLASK_SECRET_KEY, FLASK_SECRET_KEY_PERSISTIDA,
    INTERNAL_EVENT_TOKEN, INTERNAL_EVENT_TOKEN_PERSISTIDO,
    HTTPS_ENABLED, SERVER_HOSTNAME,
    WAITRESS_THREADS, PASTA_REDE_PADRAO, DATABASE_URL, GEMINI_MODEL,
    GITHUB_RELEASE_REPO, GITHUB_RELEASE_TOKEN,
)
from core.security import verificar_senha, papel_pode_acessar_ti
from core.shifts import obter_turno_atual
from core.audit import registrar_auditoria
from core.realtime import publicar_evento, aguardar_evento, obter_ultimo_evento_id
from core.licensing import (
    obter_status_licenca,
    verificar_licenca,
    sincronizar_revogados_remoto,
    obter_marca_dagua_licenca,
    validar_limite_impressoras,
    LimitePlanoExcedidoError,
    recurso_habilitado,
    ativar_licenca,
    obter_machine_id,
    aplicar_lista_revogacao,
    carregar_revogados_arquivo_local,
)
from database import (
    get_db, testar_conexao_db, obter_config, salvar_config,
    movimentar_estoque, validar_api_key,
    existe_usuario_master, criar_usuario_master_inicial, autenticar_admin,
    Admin, Produto, Setor, Turno, Pedido, ItemPedido, MovimentacaoEstoque, Auditoria, ApiKey,
    Webhook, listar_webhooks, criar_webhook, alternar_status_webhook, excluir_webhook,
    Impressora, ChecklistMaquina, registrar_checklist_maquina, contar_impressoras_ativas
)
import gemini_service
import webhook_service
import backup_service
import migrations
import qrcode_offline
from webhook_service import (
    disparar_webhook, enviar_webhook_sincrono,
    EVENTO_PEDIDO_CRIADO, EVENTO_PEDIDO_REALIZADO, EVENTO_ESTOQUE_BAIXO,
    EVENTO_FILAMENTO_CRITICO, EVENTO_CHECKLIST_REALIZADO, EVENTO_MAQUINA_ALERTA,
    EVENTOS_DISPONIVEIS
)

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)
if not any(isinstance(h, RotatingFileHandler) for h in _root_logger.handlers):
    _web_rot_handler = RotatingFileHandler(
        os.path.join(APP_DIR, "sistema.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8"
    )
    _web_rot_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    _root_logger.addHandler(_web_rot_handler)

log = logging.getLogger("estoque.web")

TEMPLATES_DIR = os.path.join(RESOURCE_DIR, "templates")
STATIC_DIR = os.path.join(RESOURCE_DIR, "static")

MAX_BACKUP_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB

app = Flask(__name__, template_folder=TEMPLATES_DIR, static_folder=STATIC_DIR)
app.secret_key = FLASK_SECRET_KEY or os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(HTTPS_ENABLED)
app.config["MAX_CONTENT_LENGTH"] = MAX_BACKUP_UPLOAD_BYTES


@app.errorhandler(413)
def handle_request_entity_too_large(_err):
    return jsonify({
        "status": "error",
        "code": 413,
        "message": f"Payload ou arquivo excede o tamanho máximo permitido ({MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024)} MB).",
    }), 413

_SERVER_START_TIME = datetime.now()
_GEMINI_ULTIMA_LATENCIA: Optional[Dict[str, Any]] = None
_TI_LOGIN_FALHAS_IP: Dict[str, List[float]] = {}
_TI_LOGIN_MAX_FALHAS = 10
_TI_LOGIN_JANELA_SEG = 600  # 10 minutos
TI_SESSION_TTL_SEG = 8 * 3600  # 8 horas (REQ-009/A6)

_SSE_LOCK = threading.Lock()
_SSE_CONEXOES_ATIVAS = 0
MAX_SSE_CONEXOES = max(8, WAITRESS_THREADS // 2)  # Evita exaustão de threads Waitress (REQ-009/A9)

_TABLET_RATE_IP: Dict[str, List[float]] = {}
_TABLET_RATE_MAX = 60
_TABLET_RATE_JANELA_SEG = 60
_TABLET_COOKIE_NAME = "tablet_pairing_token"
_CONFIG_TABLET_TOKEN = "tablet_pairing_token"


def obter_ou_criar_token_pareamento_tablet() -> str:
    """Retorna o token persistente de pareamento de tablets (criando um seguro de 32 bytes na 1ª vez)."""
    atual = (obter_config(_CONFIG_TABLET_TOKEN, "") or "").strip()
    if atual and len(atual) >= 24:
        return atual
    novo = secrets.token_urlsafe(24)
    salvar_config(_CONFIG_TABLET_TOKEN, novo, "Token rotacionável de pareamento de tablets via QR Code")
    return novo


def rotacionar_token_pareamento_tablet(operador: str = "Master") -> str:
    """Rotaciona o token de pareamento de tablets, invalidando imediatamente todos os dispositivos antigos."""
    novo = secrets.token_urlsafe(24)
    salvar_config(_CONFIG_TABLET_TOKEN, novo, "Token rotacionável de pareamento de tablets via QR Code")
    registrar_auditoria(operador, "Rotacionou token de pareamento de tablets (QR Code)", origem="WEB")
    return novo


def _url_base_tablet() -> str:
    esquema = "https" if HTTPS_ENABLED else "http"
    host = (SERVER_HOSTNAME or "").strip() or obter_ip_local()
    return f"{esquema}://{host}:{FLASK_PORT}"


def _validar_dispositivo_tablet_e_rate_limit():
    """
    Protege endpoints operacionais de tablet na LAN:
    1. Exige dispositivo pareado via QR Code (cookie HttpOnly ou X-Tablet-Token) para acessos remotos na LAN.
    2. Aplica rate limit por IP (60 reqs/min).
    Retorna None se autorizado, ou (response, status_code) se bloqueado.
    """
    ip_cliente = _obter_ip_cliente()
    eh_localhost = ip_cliente in ("127.0.0.1", "::1")

    # 1. Rate limit por IP para endpoints operacionais
    agora = time.time()
    if len(_TABLET_RATE_IP) > 1000:
        expirados = [
            k for k, v in _TABLET_RATE_IP.items()
            if not any((agora - ts) < _TABLET_RATE_JANELA_SEG for ts in v)
        ]
        for k in expirados:
            _TABLET_RATE_IP.pop(k, None)
    janela = [ts for ts in _TABLET_RATE_IP.get(ip_cliente, []) if (agora - ts) < _TABLET_RATE_JANELA_SEG]
    if len(janela) >= _TABLET_RATE_MAX:
        _TABLET_RATE_IP[ip_cliente] = janela
        return jsonify({
            "status": "error",
            "code": 429,
            "message": "Muitas requisições operacionais deste dispositivo. Aguarde alguns segundos.",
        }), 429
    janela.append(agora)
    _TABLET_RATE_IP[ip_cliente] = janela

    # 2. Validação de pareamento para dispositivos remotos na LAN (ou se sessão TI ativa)
    if not eh_localhost and not session.get("ti_usuario"):
        esperado = obter_ou_criar_token_pareamento_tablet()
        recebido = (
            request.cookies.get(_TABLET_COOKIE_NAME)
            or request.headers.get("X-Tablet-Token")
            or ""
        ).strip()
        if not recebido or not hmac.compare_digest(recebido, esperado):
            return jsonify({
                "status": "error",
                "code": 401,
                "message": "Dispositivo não pareado. Escaneie o QR Code de pareamento no Portal de TI (/ti).",
            }), 401
    return None

_SWAGGER_CUSTOM_CSS = """
<style id="saas-swagger-theme">
  .swagger-ui .topbar { background-color: #0F766E !important; border-bottom: 4px solid #EA580C; }
  .swagger-ui .topbar .download-url-wrapper .download-url-button { background: #EA580C !important; border-color: #EA580C !important; color: #FFFFFF !important; }
  .swagger-ui .btn.authorize, .swagger-ui .btn.execute { background-color: #EA580C !important; border-color: #EA580C !important; color: #FFFFFF !important; }
  .swagger-ui .btn.authorize:hover, .swagger-ui .btn.execute:hover { background-color: #C2410C !important; border-color: #C2410C !important; }
  .swagger-ui .btn.authorize svg { fill: #FFFFFF !important; }
  .swagger-ui .info .title { color: #0F766E !important; }
</style>
"""

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" width="120" height="120">'
    '<polygon points="60,12 102,36 102,84 60,108 18,84 18,36" fill="none" stroke="#2E1065" stroke-width="6" stroke-linejoin="round"/>'
    '<polyline points="36,80 36,42 60,62 84,42 84,80" fill="none" stroke="#090712" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    '<polygon points="60,70 69,79 60,88 51,79" fill="#7C3AED"/>'
    '</svg>'
)


@app.context_processor
def injetar_identidade_maancore() -> Dict[str, Any]:
    """Disponibiliza metadados discretos da Maancore e marca d'água de licença nos templates."""
    return {
        "brand_company": COMPANY_NAME,
        "brand_display": BRAND_DISPLAY,
        "brand_slogan": BRAND_SLOGAN,
        "brand_app_name": APP_NAME,
        "brand_copyright": APP_COPYRIGHT,
        "marca_dagua_licenca": obter_marca_dagua_licenca(),
    }


@app.after_request
def aplicar_cabecalhos_seguranca_e_swagger_css(response: Response) -> Response:
    """Adiciona cabeçalhos de segurança HTTP e aplica o tema original Esmeralda/Laranja no Swagger UI."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")

    if (
        request.path in ("/api/docs", "/api/docs/")
        and response.status_code == 200
        and response.mimetype == "text/html"
    ):
        html = response.get_data(as_text=True)
        if "saas-swagger-theme" not in html:
            if "</head>" in html:
                html = html.replace("</head>", _SWAGGER_CUSTOM_CSS + "</head>", 1)
            else:
                html = html + _SWAGGER_CUSTOM_CSS
            response.set_data(html)
    return response


ROTAS_PERMITIDAS_QUANDO_REVOGADA = frozenset({
    "/ti",
    "/ti/",
    "/ti/login",
    "/ti/logout",
    "/api/ti/licenca",
    "/api/v1/licenca",
    "/favicon.ico",
})

_HTML_BLOQUEIO_REVOGADA = """<!doctype html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Licença Revogada — Maancore</title>
  <style>
    body { margin: 0; font-family: Arial, sans-serif; background: #F4F7F6; color: #0F172A; display: flex; align-items: center; justify-content: center; min-height: 100vh; }
    .card { max-width: 520px; width: 92%; background: #FFFFFF; border: 2px solid #DC2626; border-radius: 14px; padding: 28px; box-shadow: 0 12px 30px rgba(15, 23, 42, 0.12); text-align: center; }
    h1 { color: #B91C1C; font-size: 22px; margin: 0 0 12px; }
    p { color: #334155; font-size: 14px; line-height: 1.5; margin: 0 0 16px; }
    .hw { font-family: Consolas, monospace; background: #FEF2F2; color: #991B1B; padding: 8px 12px; border-radius: 8px; display: inline-block; margin-bottom: 18px; font-weight: bold; }
    a.btn { display: inline-block; background: #0F766E; color: #FFFFFF; text-decoration: none; font-weight: bold; padding: 11px 20px; border-radius: 8px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>🚫 Licença Revogada pela Maancore</h1>
    <p>Licença Revogada pela Maancore — Entre em contato com o suporte.</p>
    <div class="hw">Machine ID: __MACHINE_ID__</div><br />
    <a class="btn" href="/ti/login">🔑 Inserir Nova Chave de Licença (/ti)</a>
  </div>
</body>
</html>
"""


@app.before_request
def bloquear_rotas_se_licenca_revogada():
    """
    Quando a licença estiver em status == 'revogada', bloqueia TODAS as rotas operacionais
    e endpoints de API com HTTP 403, mantendo acessível apenas /ti (ativação de nova licença)
    e assets estáticos da tela de login /ti.
    """
    lic = verificar_licenca()
    if str(lic.get("status") or "").strip().lower() != "revogada":
        return None

    caminho = request.path or "/"
    if caminho in ROTAS_PERMITIDAS_QUANDO_REVOGADA or caminho.startswith("/assets/"):
        return None

    msg_bloqueio = lic.get("mensagem") or "Licença Revogada pela Maancore — Entre em contato com o suporte."
    if caminho.startswith("/api/"):
        return jsonify({
            "status": "error",
            "code": 403,
            "licenca_status": "revogada",
            "message": msg_bloqueio,
        }), 403

    hw = str(lic.get("machine_id") or obter_machine_id())
    return Response(
        _HTML_BLOQUEIO_REVOGADA.replace("__MACHINE_ID__", hw),
        status=403,
        mimetype="text/html",
    )


@app.errorhandler(LimitePlanoExcedidoError)
def tratar_limite_plano_excedido(exc: LimitePlanoExcedidoError):
    """Garante resposta HTTP 403/402 padronizada sempre que o hook ORM bloquear por limite de plano."""
    status_http = int(getattr(exc, "status_http", 403) or 403)
    return jsonify({
        "status": "error",
        "code": status_http,
        "message": str(exc),
        "plano": getattr(exc, "plano", None),
        "max_impressoras": getattr(exc, "max_impressoras", None),
    }), status_http


@app.route("/favicon.ico", methods=["GET"])
def favicon_svg():
    """Retorna o ícone oficial vetorial da Maancore (Ultraviolet Light) evitando 404."""
    return Response(_FAVICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/assets/maancore_logo.svg", methods=["GET"])
def asset_maancore_logo_svg():
    """Serve o logotipo SVG oficial da Maancore (assets/maancore_logo.svg) para telas Web."""
    svg_path = os.path.join(RESOURCE_DIR, "assets", "maancore_logo.svg")
    if os.path.isfile(svg_path):
        with open(svg_path, "r", encoding="utf-8") as f_svg:
            return Response(f_svg.read(), mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})
    return Response(_FAVICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})
app.config["SWAGGER"] = {
    "title": "API de Gestão e Integração de TI - Estoque SaaS",
    "uiversion": 3,
    "specs_route": "/api/docs"
}

swagger_template = {
    "swagger": "2.0",
    "info": {
        "title": "Sistema SaaS de Gestão de Estoque - API v1",
        "description": (
            "API RESTful para integração de TI, ERPs (TOTVS, SAP, Bling), BI e automação operacional. "
            "Autentique suas requisições informando o cabeçalho 'X-API-Key' ou 'Authorization: Bearer <token>'."
        ),
        "version": APP_VERSION,
        "contact": {
            "name": "Suporte de TI & Arquitetura de Software"
        }
    },
    "securityDefinitions": {
        "ApiKeyAuth": {
            "type": "apiKey",
            "name": "X-API-Key",
            "in": "header",
            "description": "Chave de API gerada no Painel Administrativo (ex: sk_live_...)"
        },
        "BearerAuth": {
            "type": "apiKey",
            "name": "Authorization",
            "in": "header",
            "description": "Token Bearer no cabeçalho Authorization (ex: Bearer sk_live_...)"
        }
    },
    "security": [
        {"ApiKeyAuth": []},
        {"BearerAuth": []}
    ]
}

swagger = Swagger(app, template=swagger_template)


# =====================================================================
# UTILITÁRIOS E MIDDLEWARES
# =====================================================================
def obter_ip_local() -> str:
    """Obtém o IP IPv4 da máquina na rede local para exibição no terminal."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def extrair_token_requisicao() -> Optional[str]:
    """Extrai o token de autenticação a partir de X-API-Key ou Authorization: Bearer."""
    key = request.headers.get("X-API-Key")
    if key and key.strip():
        return key.strip()

    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header:
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        return auth_header
    return None


def require_api_key(escopo: str = "read"):
    """
    Decorator de autenticação e autorização por chave de API.
    Suporta tanto 'X-API-Key: <token>' quanto 'Authorization: Bearer <token>'.
    Retorna:
    - 401 Unauthorized se chave ausente, inválida ou revogada.
    - 402 Payment Required se licença estiver expirada.
    - 403 Forbidden se plano comercial não incluir API Externa (STARTER/PRO/SCALE) ou escopo insuficiente.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            lic = obter_status_licenca()
            if lic.get("bloqueado"):
                return jsonify({
                    "status": "error",
                    "code": 402,
                    "message": lic.get("mensagem") or "Licença expirada. Renove sua licença para usar a API.",
                }), 402

            # Planos sem api_externa (TRIAL, STARTER, PRO, SCALE) têm acesso externo X-API-Key bloqueado (403)
            if not recurso_habilitado("api_externa", lic):
                return jsonify({
                    "status": "error",
                    "code": 403,
                    "message": (
                        f"Acesso externo via API REST (X-API-Key) e Webhooks não está disponível no plano "
                        f"{lic.get('plano_nome', lic.get('plano'))}. Faça upgrade para o plano ENTERPRISE."
                    ),
                }), 403

            key = extrair_token_requisicao()
            if not key:
                return jsonify({
                    "status": "error",
                    "code": 401,
                    "message": "Autenticação obrigatória. Forneça o cabeçalho 'X-API-Key' ou 'Authorization: Bearer <token>'."
                }), 401

            valido, chave_obj, msg = validar_api_key(key, escopo_necessario=escopo)
            if not valido:
                code = 403 if chave_obj is not None else 401
                return jsonify({
                    "status": "error",
                    "code": code,
                    "message": msg
                }), code

            request.api_key_obj = chave_obj
            return f(*args, **kwargs)
        return decorated_function
    return decorator


@app.route("/api/docs/")
def api_docs_trailing():
    from flask import redirect
    return redirect("/api/docs")


# =====================================================================
# ROTAS OPERACIONAIS PARA TABLET (WEB APP)
# =====================================================================
@app.route("/")
def interface_tablet():
    """Carrega a aplicação web de requisição para tablets operacionais."""
    return render_template("tablet.html")


@app.route("/api/setores", methods=["GET"])
def get_setores_operacionais():
    """Retorna os setores ativos cadastrados no banco de dados."""
    with get_db() as db:
        setores = db.execute(
            select(Setor).where(Setor.ativo == True).order_by(Setor.nome)
        ).scalars().all()
        return jsonify([{"id": s.id, "nome": s.nome} for s in setores])


@app.route("/api/produtos", methods=["GET"])
def get_produtos_operacionais():
    """Retorna o catálogo de produtos ativos com saldo de estoque e dados de impressão 3D."""
    with get_db() as db:
        produtos = db.execute(
            select(Produto).where(Produto.ativo == True).order_by(Produto.descricao)
        ).scalars().all()
        return jsonify([
            {
                "id": p.id,
                "codigo": p.codigo_interno,
                "descricao": p.descricao,
                "categoria": p.categoria,
                "material_tipo": p.material_tipo,
                "cor": p.cor,
                "unidade_medida": p.unidade_medida,
                "estoque_atual": float(p.estoque_atual or 0),
                "estoque_minimo": float(p.estoque_minimo or 0),
                "estoque_critico": float(p.estoque_critico or 0),
                "peso_carretel_vazio_g": float(p.peso_carretel_vazio_g or 0),
                "sensivel_umidade": bool(p.sensivel_umidade),
                "alerta_critico": float(p.estoque_atual or 0) <= float(p.estoque_critico or 0) and float(p.estoque_critico or 0) > 0
            }
            for p in produtos
        ])


@app.route("/parear", methods=["GET"])
def parear_tablet_via_qrcode():
    """Valida o token do QR Code e grava cookie HttpOnly autorizando este tablet na LAN."""
    token_req = (request.args.get("token") or "").strip()
    token_esperado = obter_ou_criar_token_pareamento_tablet()
    if not token_req or not hmac.compare_digest(token_req, token_esperado):
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "Token de pareamento inválido ou rotacionado. Escaneie o QR Code atual no Portal de TI.",
        }), 403
    resp = redirect("/")
    resp.set_cookie(
        _TABLET_COOKIE_NAME,
        token_esperado,
        httponly=True,
        samesite="Lax",
        secure=bool(HTTPS_ENABLED),
        max_age=365 * 24 * 3600,
    )
    return resp


@app.route("/api/enviar_requisicao", methods=["POST"])
def receber_requisicao_tablet():
    """Recebe e persiste requisição originada do tablet no banco de dados."""
    bloqueio_tablet = _validar_dispositivo_tablet_e_rate_limit()
    if bloqueio_tablet is not None:
        return bloqueio_tablet

    lic = obter_status_licenca()
    if lic.get("bloqueado"):
        return jsonify({
            "status": "error",
            "code": 402,
            "message": lic.get("mensagem") or "Licença expirada. Renove ou ative uma chave válida para registrar novas requisições.",
        }), 402

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"status": "error", "message": "Payload JSON inválido."}), 400

    setor_raw = dados.get("setor")
    setor_nome = str(setor_raw).strip() if setor_raw is not None else ""
    itens_raw = dados.get("itens")
    equipamento_raw = dados.get("equipamento")
    equipamento = (str(equipamento_raw).strip() or None) if equipamento_raw is not None else None

    if not setor_nome or not isinstance(itens_raw, list) or len(itens_raw) == 0:
        return jsonify({"status": "error", "message": "Setor e lista de itens são obrigatórios."}), 400

    itens_validados = []
    for idx, item in enumerate(itens_raw):
        if not isinstance(item, dict):
            return jsonify({"status": "error", "message": f"Item na posição {idx} está em formato inválido."}), 400

        cod_raw = item.get("codigo")
        cod = str(cod_raw).strip() if cod_raw is not None else ""
        if not cod:
            return jsonify({"status": "error", "message": f"Item na posição {idx} não possui código informado."}), 400

        qtd_raw = item.get("quantidade") if item.get("quantidade") is not None else item.get("qtd", 1.0)
        try:
            qtd = float(qtd_raw)
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": f"Quantidade inválida para o item '{cod}'."}), 400

        if qtd <= 0:
            continue

        itens_validados.append({
            "codigo": cod,
            "qtd": qtd,
            "descricao": str(item.get("descricao") or item.get("produto") or cod).strip(),
            "medida": str(item.get("medida") or "UN").strip()
        })

    if not itens_validados:
        return jsonify({"status": "error", "message": "Nenhum item com quantidade positiva foi informado."}), 400

    try:
        turno_nome, _, turno_id = obter_turno_atual()

        with get_db() as db:
            setor_obj = db.execute(select(Setor).where(Setor.nome == setor_nome)).scalar_one_or_none()
            setor_id = setor_obj.id if setor_obj else None

            novo_pedido = Pedido(
                criado_em=datetime.now(),
                turno_id=turno_id,
                turno_nome=turno_nome,
                setor_id=setor_id,
                setor_nome=setor_nome,
                equipamento=equipamento,
                solicitante=f"Tablet - {setor_nome}",
                status="pendente",
                exportado=False
            )
            db.add(novo_pedido)
            db.flush()

            for item in itens_validados:
                cod = item["codigo"]
                prod = db.execute(select(Produto).where(Produto.codigo_interno == cod)).scalar_one_or_none()
                prod_id = prod.id if prod else None
                prod_desc = prod.descricao if prod else item["descricao"]
                medida = prod.unidade_medida if prod else item["medida"]

                item_pedido = ItemPedido(
                    pedido_id=novo_pedido.id,
                    produto_id=prod_id,
                    codigo=cod,
                    produto_descricao=prod_desc,
                    qtd=item["qtd"],
                    medida=medida
                )
                db.add(item_pedido)

            pedido_id_criado = novo_pedido.id

        registrar_auditoria(
            usuario=f"Tablet ({setor_nome})",
            acao=f"Novo Pedido #{pedido_id_criado} criado ({len(itens_validados)} itens){' · Equip: ' + equipamento if equipamento else ''}",
            origem="WEB",
            detalhes={"setor": setor_nome, "turno": turno_nome, "equipamento": equipamento, "itens_count": len(itens_validados)}
        )

        disparar_webhook(EVENTO_PEDIDO_CRIADO, {
            "pedido_id": pedido_id_criado,
            "setor": setor_nome,
            "turno": turno_nome,
            "equipamento": equipamento,
            "solicitante": f"Tablet - {setor_nome}",
            "total_itens": len(itens_validados),
            "criado_em": datetime.now().isoformat()
        })
        publicar_evento("pedido_criado", {
            "pedido_id": pedido_id_criado,
            "setor": setor_nome,
            "equipamento": equipamento
        })

        return jsonify({
            "status": "sucesso",
            "pedido_id": pedido_id_criado,
            "turno": turno_nome,
            "mensagem": "Pedido registrado com sucesso na fila de separação."
        })
    except Exception as exc:
        log.exception("Erro ao registrar requisição do tablet: %s", exc)
        return jsonify({
            "status": "error",
            "message": f"Erro ao registrar pedido: {exc}"
        }), 500


def _serializar_impressora(db, imp: Impressora) -> Dict[str, Any]:
    setor_nome = None
    if imp.setor_id:
        s_obj = db.execute(select(Setor).where(Setor.id == imp.setor_id)).scalar_one_or_none()
        setor_nome = s_obj.nome if s_obj else None
    fil_codigo = None
    fil_desc = None
    fil_mat = None
    if imp.filamento_atual_id:
        p_obj = db.execute(select(Produto).where(Produto.id == imp.filamento_atual_id)).scalar_one_or_none()
        if p_obj:
            fil_codigo = p_obj.codigo_interno
            fil_desc = p_obj.descricao
            fil_mat = p_obj.material_tipo
    return {
        "id": imp.id,
        "codigo": imp.codigo,
        "nome": imp.nome,
        "tecnologia": imp.tecnologia,
        "setor_id": imp.setor_id,
        "setor_nome": setor_nome,
        "status_operacional": imp.status_operacional,
        "filamento_atual_id": imp.filamento_atual_id,
        "filamento_codigo": fil_codigo,
        "filamento_descricao": fil_desc,
        "filamento_material": fil_mat,
        "nivel_filamento_status": imp.nivel_filamento_status,
        "ultimo_checklist_em": imp.ultimo_checklist_em.isoformat() if imp.ultimo_checklist_em else None,
        "ativo": bool(imp.ativo),
        "criado_em": imp.criado_em.isoformat() if imp.criado_em else None
    }


def _opt_float(val: Any) -> Optional[float]:
    if val is None or str(val).strip() == "":
        return None
    return float(str(val).replace(",", ".").strip())


@app.route("/api/impressoras", methods=["GET"])
def get_impressoras_operacionais():
    """Retorna a lista de impressoras 3D ativas com filamento carregado e status operacional."""
    with get_db() as db:
        impressoras = db.execute(
            select(Impressora).where(Impressora.ativo == True).order_by(Impressora.codigo)
        ).scalars().all()
        return jsonify([_serializar_impressora(db, imp) for imp in impressoras])


@app.route("/api/checklist_maquina", methods=["POST"])
def receber_checklist_maquina_tablet():
    """Valida e registra um checklist operacional de impressora enviado pelo tablet."""
    bloqueio_tablet = _validar_dispositivo_tablet_e_rate_limit()
    if bloqueio_tablet is not None:
        return bloqueio_tablet

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"status": "error", "message": "Payload JSON inválido."}), 400

    imp_id_raw = dados.get("impressora_id")
    operador = str(dados.get("operador") or "").strip()
    if imp_id_raw is None or not operador:
        return jsonify({"status": "error", "message": "Campos 'impressora_id' e 'operador' são obrigatórios."}), 400

    try:
        imp_id = int(imp_id_raw)
        fil_id_raw = dados.get("filamento_produto_id")
        fil_id = int(fil_id_raw) if (fil_id_raw is not None and str(fil_id_raw).strip() != "") else None

        resultado = registrar_checklist_maquina(
            impressora_id=imp_id,
            operador=operador,
            momento=str(dados.get("momento") or "pre_impressao"),
            filamento_produto_id=fil_id,
            nivel_filamento=str(dados.get("nivel_filamento") or "suficiente"),
            peso_estimado_carretel_g=_opt_float(dados.get("peso_estimado_carretel_g")),
            temp_bico_atual=_opt_float(dados.get("temp_bico_atual")),
            temp_bico_alvo=_opt_float(dados.get("temp_bico_alvo")),
            temp_mesa_atual=_opt_float(dados.get("temp_mesa_atual")),
            temp_mesa_alvo=_opt_float(dados.get("temp_mesa_alvo")),
            temperatura_ok=bool(dados.get("temperatura_ok", True)),
            nivelamento_ok=bool(dados.get("nivelamento_ok", True)),
            limpeza_mesa_cuba_ok=bool(dados.get("limpeza_mesa_cuba_ok", True)),
            extrusora_bico_ok=bool(dados.get("extrusora_bico_ok", True)),
            correias_eixos_ok=bool(dados.get("correias_eixos_ok", True)),
            estado_geral=str(dados.get("estado_geral") or "aprovada"),
            observacoes=str(dados.get("observacoes") or "").strip() or None,
            origem="WEB"
        )

        disparar_webhook(EVENTO_CHECKLIST_REALIZADO, resultado)
        if resultado.get("possui_alerta"):
            disparar_webhook(EVENTO_MAQUINA_ALERTA, resultado)
        publicar_evento("checklist_atualizado", {
            "checklist_id": resultado["checklist_id"],
            "impressora_id": resultado["impressora_id"],
            "status_operacional": resultado["status_operacional"]
        })

        return jsonify({
            "status": "sucesso",
            "mensagem": f"Checklist #{resultado['checklist_id']} registrado para {resultado['impressora_nome']}.",
            **resultado
        }), 201
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        log.exception("Erro ao registrar checklist de máquina: %s", exc)
        return jsonify({"status": "error", "message": f"Erro ao registrar checklist: {exc}"}), 500


# =====================================================================
# ROTAS DE INTELIGÊNCIA ARTIFICIAL (GEMINI 2.5 FLASH)
# =====================================================================
@app.route("/api/ia/status", methods=["GET"])
def ia_status():
    """Informa se a IA do Gemini está configurada e disponível."""
    chave = gemini_service.obter_chave_gemini()
    return jsonify({
        "configurado": bool(chave),
        "modelo": gemini_service.GEMINI_MODEL,
        "sdk_instalado": gemini_service.GENAI_DISPONIVEL
    })


@app.route("/api/ia/sugestoes", methods=["GET"])
def ia_obter_sugestoes():
    """Sugere itens de rotina por setor e turno."""
    setor = request.args.get("setor", "").strip()
    turno, _, _ = obter_turno_atual()
    sugestoes = gemini_service.sugerir_pedido_automatico(setor, turno)
    return jsonify({
        "setor": setor,
        "turno": turno,
        "sugestoes": sugestoes
    })


@app.route("/api/ia/verificar_pedido", methods=["POST"])
def ia_verificar_pedido():
    """Valida preventivamente o pedido contra esquecimentos e discrepâncias."""
    dados = request.get_json(silent=True) or {}
    setor = dados.get("setor", "")
    itens = dados.get("itens", [])
    turno, _, _ = obter_turno_atual()
    analise = gemini_service.verificar_anomalias_pedido(setor, turno, itens)
    return jsonify(analise)


# =====================================================================
# API DE GESTÃO DE TI & INTEGRAÇÃO RESTful (/api/v1/...)
# =====================================================================
@app.route("/api/v1/licenca", methods=["GET"])
def api_v1_status_licenca():
    """Retorna o status atual da licença SaaS offline (TRIAL, STARTER, PRO, SCALE, ENTERPRISE)."""
    return jsonify({
        "status": "sucesso",
        "licenca": obter_status_licenca(),
    })


@app.route("/api/v1/health", methods=["GET"])
def api_health():
    """
    Health check do sistema e infraestrutura de banco de dados
    ---
    tags:
      - Saúde & Diagnóstico
    responses:
      200:
        description: Status da aplicação, banco e conectividade
    """
    db_ok, db_msg = testar_conexao_db()
    ip_rede = obter_ip_local()
    return jsonify({
        "status": "healthy" if db_ok else "degraded",
        "timestamp": datetime.now().isoformat(),
        "database_connected": db_ok,
        "database_info": db_msg,
        "local_ip": ip_rede,
        "version": APP_VERSION
    }), 200 if db_ok else 503


@app.route("/api/v1/produtos", methods=["GET"])
@require_api_key(escopo="read")
def api_listar_produtos():
    """
    Lista produtos com filtros opcionais por categoria, status ativo, estoque baixo e busca textual
    ---
    tags:
      - Produtos & Estoque
    parameters:
      - name: ativo
        in: query
        type: boolean
        required: false
        description: Filtrar por produtos ativos (true/false)
      - name: categoria
        in: query
        type: string
        required: false
        description: Filtrar por categoria (substring)
      - name: estoque_baixo
        in: query
        type: boolean
        required: false
        description: Filtrar apenas produtos com estoque atual menor ou igual ao mínimo
      - name: busca
        in: query
        type: string
        required: false
        description: Busca textual em descrição, código interno ou código do fornecedor
      - name: limit
        in: query
        type: integer
        required: false
        default: 100
        description: Limite de registros retornados
      - name: offset
        in: query
        type: integer
        required: false
        default: 0
        description: Deslocamento para paginação
    responses:
      200:
        description: Lista de produtos encontrados
      401:
        description: Chave de API ausente ou inválida
      403:
        description: Escopo insuficiente
    """
    ativo_param = request.args.get("ativo")
    categoria_param = request.args.get("categoria")
    material_param = request.args.get("material_tipo")
    estoque_baixo_param = request.args.get("estoque_baixo")
    estoque_critico_param = request.args.get("estoque_critico")
    busca_param = request.args.get("busca")
    limit = int(request.args.get("limit", 100))
    offset = int(request.args.get("offset", 0))

    with get_db() as db:
        query = select(Produto)
        if ativo_param is not None:
            is_ativo = ativo_param.lower() in ("true", "1", "t")
            query = query.where(Produto.ativo == is_ativo)
        if categoria_param:
            query = query.where(Produto.categoria.ilike(f"%{categoria_param}%"))
        if material_param:
            query = query.where(Produto.material_tipo.ilike(f"%{material_param}%"))
        if estoque_baixo_param is not None and estoque_baixo_param.lower() in ("true", "1", "t"):
            query = query.where(Produto.estoque_atual <= Produto.estoque_minimo)
        if estoque_critico_param is not None and estoque_critico_param.lower() in ("true", "1", "t"):
            query = query.where(Produto.estoque_critico > 0, Produto.estoque_atual <= Produto.estoque_critico)
        if busca_param:
            termo = f"%{busca_param.strip()}%"
            query = query.where(
                Produto.descricao.ilike(termo) |
                Produto.codigo_interno.ilike(termo) |
                Produto.codigo_fornecedor.ilike(termo) |
                Produto.material_tipo.ilike(termo)
            )

        produtos = db.execute(query.order_by(Produto.descricao).limit(limit).offset(offset)).scalars().all()
        return jsonify([
            {
                "id": p.id,
                "codigo_interno": p.codigo_interno,
                "codigo_fornecedor": p.codigo_fornecedor,
                "descricao": p.descricao,
                "categoria": p.categoria,
                "material_tipo": p.material_tipo,
                "cor": p.cor,
                "unidade_medida": p.unidade_medida,
                "peso_carretel_vazio_g": float(p.peso_carretel_vazio_g or 0),
                "estoque_atual": float(p.estoque_atual or 0),
                "estoque_minimo": float(p.estoque_minimo or 0),
                "estoque_critico": float(p.estoque_critico or 0),
                "sensivel_umidade": bool(p.sensivel_umidade),
                "ativo": p.ativo,
                "alerta_critico": float(p.estoque_atual or 0) <= float(p.estoque_critico or 0) and float(p.estoque_critico or 0) > 0,
                "alerta_minimo": float(p.estoque_atual or 0) <= float(p.estoque_minimo or 0) and float(p.estoque_minimo or 0) > 0,
                "atualizado_em": p.atualizado_em.isoformat() if p.atualizado_em else None
            }
            for p in produtos
        ])


@app.route("/api/v1/produtos", methods=["POST"])
@require_api_key(escopo="read_write")
def api_criar_ou_upsert_produtos():
    """
    Cadastra ou atualiza produtos em lote ou individualmente (Sincronização ERP - TOTVS, SAP, Bling)
    ---
    tags:
      - Produtos & Estoque
    parameters:
      - in: body
        name: body
        required: true
        description: Objeto único ou array JSON de produtos para sincronização/upsert por código interno
        schema:
          type: array
          items:
            type: object
            required:
              - codigo_interno
              - descricao
            properties:
              codigo_interno:
                type: string
                example: "3D-001"
              descricao:
                type: string
                example: "Filamento PLA+ Premium 1.75mm - Preto"
              categoria:
                type: string
                example: "Filamentos"
              material_tipo:
                type: string
                example: "PLA"
              cor:
                type: string
                example: "Preto"
              unidade_medida:
                type: string
                example: "G"
              peso_carretel_vazio_g:
                type: number
                example: 200.0
              estoque_atual:
                type: number
                example: 3500.0
              estoque_minimo:
                type: number
                example: 1000.0
              estoque_critico:
                type: number
                example: 300.0
              sensivel_umidade:
                type: boolean
                example: false
              codigo_fornecedor:
                type: string
                example: "FIL-PLA-BLK-01"
              ativo:
                type: boolean
                example: true
    responses:
      201:
        description: Processamento concluído com resumo de criados, atualizados e erros
      400:
        description: Formato de payload inválido
      401:
        description: Autenticação não informada ou inválida
      403:
        description: Chave sem escopo read_write
    """
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"status": "error", "message": "Corpo da requisição deve ser JSON válido."}), 400

    itens = payload if isinstance(payload, list) else [payload]
    if not itens:
        return jsonify({"status": "error", "message": "Nenhum produto fornecido na requisição."}), 400

    processados = []
    erros = []
    criados_count = 0
    atualizados_count = 0

    with get_db() as db:
        for idx, item in enumerate(itens):
            if not isinstance(item, dict):
                erros.append({
                    "indice": idx,
                    "item": str(item),
                    "motivo": "O item deve ser um objeto JSON com campos nomeados."
                })
                continue

            cod = str(item.get("codigo_interno", "")).strip()
            desc_item = str(item.get("descricao", "")).strip()

            if not cod or not desc_item:
                erros.append({
                    "indice": idx,
                    "item": item,
                    "motivo": "Os campos 'codigo_interno' e 'descricao' são obrigatórios."
                })
                continue

            prod = db.execute(select(Produto).where(Produto.codigo_interno == cod)).scalar_one_or_none()
            if prod:
                prod.descricao = desc_item
                if "categoria" in item and item["categoria"] is not None:
                    prod.categoria = str(item["categoria"]).strip()
                if "material_tipo" in item:
                    prod.material_tipo = str(item["material_tipo"]).strip() if item["material_tipo"] else None
                if "cor" in item:
                    prod.cor = str(item["cor"]).strip() if item["cor"] else None
                if "unidade_medida" in item and item["unidade_medida"] is not None:
                    prod.unidade_medida = str(item["unidade_medida"]).strip()
                if "estoque_minimo" in item and item["estoque_minimo"] is not None:
                    try:
                        prod.estoque_minimo = float(item["estoque_minimo"])
                    except (ValueError, TypeError):
                        pass
                if "estoque_critico" in item and item["estoque_critico"] is not None:
                    try:
                        prod.estoque_critico = float(item["estoque_critico"])
                    except (ValueError, TypeError):
                        pass
                if "peso_carretel_vazio_g" in item and item["peso_carretel_vazio_g"] is not None:
                    try:
                        prod.peso_carretel_vazio_g = float(item["peso_carretel_vazio_g"])
                    except (ValueError, TypeError):
                        pass
                if "sensivel_umidade" in item and item["sensivel_umidade"] is not None:
                    prod.sensivel_umidade = bool(item["sensivel_umidade"])
                if "estoque_atual" in item and item["estoque_atual"] is not None:
                    try:
                        prod.estoque_atual = float(item["estoque_atual"])
                    except (ValueError, TypeError):
                        pass
                if "codigo_fornecedor" in item:
                    prod.codigo_fornecedor = str(item["codigo_fornecedor"]).strip() if item["codigo_fornecedor"] else None
                if "ativo" in item and item["ativo"] is not None:
                    prod.ativo = bool(item["ativo"])
                prod.atualizado_em = datetime.now()
                processados.append({"id": prod.id, "codigo": cod, "acao": "atualizado"})
                atualizados_count += 1
            else:
                try:
                    est_min = float(item.get("estoque_minimo", 0) or 0)
                except (ValueError, TypeError):
                    est_min = 0.0
                try:
                    est_atual = float(item.get("estoque_atual", 0) or 0)
                except (ValueError, TypeError):
                    est_atual = 0.0
                try:
                    est_crit = float(item.get("estoque_critico", 0) or 0)
                except (ValueError, TypeError):
                    est_crit = 0.0
                try:
                    tara = float(item.get("peso_carretel_vazio_g", 0) or 0)
                except (ValueError, TypeError):
                    tara = 0.0

                novo = Produto(
                    codigo_interno=cod,
                    codigo_fornecedor=str(item["codigo_fornecedor"]).strip() if item.get("codigo_fornecedor") else None,
                    descricao=desc_item,
                    categoria=str(item.get("categoria", "Geral") or "Geral").strip(),
                    material_tipo=str(item["material_tipo"]).strip() if item.get("material_tipo") else None,
                    cor=str(item["cor"]).strip() if item.get("cor") else None,
                    unidade_medida=str(item.get("unidade_medida", "UN") or "UN").strip(),
                    peso_carretel_vazio_g=tara,
                    estoque_atual=est_atual,
                    estoque_minimo=est_min,
                    estoque_critico=est_crit,
                    sensivel_umidade=bool(item.get("sensivel_umidade", False)),
                    ativo=bool(item.get("ativo", True))
                )
                db.add(novo)
                db.flush()
                processados.append({"id": novo.id, "codigo": cod, "acao": "criado"})
                criados_count += 1

    registrar_auditoria("API", f"Sincronização de catálogo: {criados_count} criados, {atualizados_count} atualizados, {len(erros)} erros.", "API")
    publicar_evento("produto_atualizado", {"criados": criados_count, "atualizados": atualizados_count})
    return jsonify({
        "status": "sucesso",
        "total_recebido": len(itens),
        "criados": criados_count,
        "atualizados": atualizados_count,
        "erros": erros,
        "itens": processados
    }), 201


@app.route("/api/v1/produtos/<int:produto_id>", methods=["PUT"])
@require_api_key(escopo="read_write")
def api_atualizar_produto(produto_id: int):
    """
    Atualiza dados cadastrais e estoque mínimo de um produto por ID
    ---
    tags:
      - Produtos & Estoque
    parameters:
      - name: produto_id
        in: path
        type: integer
        required: true
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            descricao:
              type: string
            categoria:
              type: string
            unidade_medida:
              type: string
            estoque_minimo:
              type: number
            codigo_fornecedor:
              type: string
            ativo:
              type: boolean
    responses:
      200:
        description: Produto atualizado com sucesso
      404:
        description: Produto não encontrado
    """
    dados = request.get_json(silent=True) or {}
    with get_db() as db:
        prod = db.execute(select(Produto).where(Produto.id == produto_id)).scalar_one_or_none()
        if not prod:
            return jsonify({"status": "error", "message": "Produto não encontrado."}), 404

        for campo in ("descricao", "categoria", "unidade_medida", "codigo_fornecedor", "codigo_interno", "material_tipo", "cor"):
            if campo in dados:
                val = dados[campo]
                setattr(prod, campo, str(val).strip() if val is not None else None)

        if "estoque_minimo" in dados:
            prod.estoque_minimo = float(dados["estoque_minimo"])
        if "estoque_critico" in dados:
            prod.estoque_critico = float(dados["estoque_critico"])
        if "peso_carretel_vazio_g" in dados:
            prod.peso_carretel_vazio_g = float(dados["peso_carretel_vazio_g"])
        if "sensivel_umidade" in dados:
            prod.sensivel_umidade = bool(dados["sensivel_umidade"])
        if "ativo" in dados:
            prod.ativo = bool(dados["ativo"])
        prod.atualizado_em = datetime.now()

    registrar_auditoria("API", f"Atualizou cadastro do produto #{produto_id}", "API")
    publicar_evento("produto_atualizado", {"produto_id": produto_id})
    return jsonify({"status": "sucesso", "message": "Produto atualizado com sucesso."})


@app.route("/api/v1/produtos/<int:produto_id>", methods=["DELETE"])
@require_api_key(escopo="read_write")
def api_desativar_produto(produto_id: int):
    """
    Desativa um produto (Soft Delete para integridade referencial histórica)
    ---
    tags:
      - Produtos & Estoque
    parameters:
      - name: produto_id
        in: path
        type: integer
        required: true
    responses:
      200:
        description: Produto desativado com sucesso
      404:
        description: Produto não encontrado
    """
    with get_db() as db:
        prod = db.execute(select(Produto).where(Produto.id == produto_id)).scalar_one_or_none()
        if not prod:
            return jsonify({"status": "error", "message": "Produto não encontrado."}), 404
        prod.ativo = False
        prod.atualizado_em = datetime.now()

    registrar_auditoria("API", f"Desativou produto #{produto_id}", "API")
    publicar_evento("produto_atualizado", {"produto_id": produto_id, "ativo": False})
    return jsonify({"status": "sucesso", "message": f"Produto #{produto_id} desativado."})


@app.route("/api/v1/produtos/<int:produto_id>/movimentar", methods=["POST"])
@require_api_key(escopo="read_write")
def api_movimentar_estoque(produto_id: int):
    """
    Movimenta saldo de estoque com row-level lock, ledger imutável e alerta via Webhook
    ---
    tags:
      - Produtos & Estoque
    parameters:
      - name: produto_id
        in: path
        type: integer
        required: true
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - tipo
            - quantidade
          properties:
            tipo:
              type: string
              enum: [ENTRADA, SAIDA, AJUSTE]
            quantidade:
              type: number
            motivo:
              type: string
            operador:
              type: string
    responses:
      200:
        description: Movimentação realizada e saldo atualizado
      400:
        description: Dados de movimentação inválidos
    """
    dados = request.get_json(silent=True) or {}
    tipo = dados.get("tipo", "").upper()
    quantidade = dados.get("quantidade")
    motivo = dados.get("motivo", "Movimentação via API REST")
    operador = dados.get("operador", "Integrador API")
    peso_bruto = dados.get("peso_bruto_g") if dados.get("peso_bruto_g") is not None else dados.get("peso_bruto")

    if tipo not in ("ENTRADA", "SAIDA", "AJUSTE") or (quantidade is None and peso_bruto is None):
        return jsonify({"status": "error", "message": "Tipo (ENTRADA, SAIDA, AJUSTE) e quantidade (ou peso_bruto_g) são obrigatórios."}), 400

    try:
        with get_db() as db:
            mov, saldo_novo = movimentar_estoque(
                db=db,
                produto_id=produto_id,
                tipo=tipo,
                quantidade=float(quantidade) if quantidade is not None else 0.0,
                operador=operador,
                motivo=motivo,
                peso_bruto=float(peso_bruto) if peso_bruto is not None else None
            )
            mov_id = mov.id
            saldo_ant = float(mov.saldo_anterior or 0)
            saldo_post = float(saldo_novo or 0)

            prod = db.execute(select(Produto).where(Produto.id == produto_id)).scalar_one_or_none()
            if prod:
                est_min = float(prod.estoque_minimo or 0)
                est_crit = float(prod.estoque_critico or 0)
                payload_alerta = {
                    "produto_id": produto_id,
                    "codigo": prod.codigo_interno,
                    "descricao": prod.descricao,
                    "saldo_atual": saldo_post,
                    "unidade_medida": prod.unidade_medida,
                    "material_tipo": prod.material_tipo,
                    "motivo": f"Movimentação {tipo}"
                }
                # Prioridade: filamento.critico > estoque.baixo
                if est_crit > 0 and saldo_post <= est_crit:
                    payload_alerta["estoque_critico"] = est_crit
                    disparar_webhook(EVENTO_FILAMENTO_CRITICO, payload_alerta)
                elif est_min > 0 and saldo_post <= est_min:
                    payload_alerta["estoque_minimo"] = est_min
                    disparar_webhook(EVENTO_ESTOQUE_BAIXO, payload_alerta)

        registrar_auditoria(operador, f"Movimentação {tipo} produto #{produto_id}: {quantidade} un.", "API")
        publicar_evento("estoque_atualizado", {
            "produto_id": produto_id,
            "tipo": tipo,
            "saldo_posterior": saldo_post
        })
        return jsonify({
            "status": "sucesso",
            "movimentacao_id": mov_id,
            "produto_id": produto_id,
            "tipo": tipo,
            "saldo_anterior": saldo_ant,
            "saldo_posterior": saldo_post
        })
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400


@app.route("/api/v1/pedidos", methods=["GET"])
@require_api_key(escopo="read")
def api_listar_pedidos():
    """
    Lista pedidos operacionais com filtros avançados de data, status, setor e turno
    ---
    tags:
      - Pedidos (Kanban)
    parameters:
      - name: status
        in: query
        type: string
        enum: [pendente, em_separacao, realizado, cancelado]
      - name: setor
        in: query
        type: string
      - name: turno
        in: query
        type: string
      - name: exportado
        in: query
        type: boolean
      - name: data_inicio
        in: query
        type: string
        description: "Filtro data/hora inicial no formato ISO (ex: 2026-11-01T00:00:00)"
      - name: data_fim
        in: query
        type: string
        description: "Filtro data/hora final no formato ISO (ex: 2026-11-30T23:59:59)"
      - name: limit
        in: query
        type: integer
        default: 50
      - name: offset
        in: query
        type: integer
        default: 0
    responses:
      200:
        description: Lista de pedidos e seus itens detalhados
    """
    status_param = request.args.get("status")
    setor_param = request.args.get("setor")
    turno_param = request.args.get("turno")
    equipamento_param = request.args.get("equipamento")
    exportado_param = request.args.get("exportado")
    data_inicio_param = request.args.get("data_inicio")
    data_fim_param = request.args.get("data_fim")
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))

    with get_db() as db:
        query = select(Pedido)
        if status_param:
            query = query.where(Pedido.status == status_param.lower())
        if setor_param:
            query = query.where(Pedido.setor_nome.ilike(f"%{setor_param}%"))
        if turno_param:
            query = query.where(Pedido.turno_nome.ilike(f"%{turno_param}%"))
        if equipamento_param:
            query = query.where(Pedido.equipamento.ilike(f"%{equipamento_param}%"))
        if exportado_param is not None:
            is_exp = exportado_param.lower() in ("true", "1", "t")
            query = query.where(Pedido.exportado == is_exp)
        if data_inicio_param:
            try:
                dt_ini = datetime.fromisoformat(data_inicio_param)
                query = query.where(Pedido.criado_em >= dt_ini)
            except Exception:
                pass
        if data_fim_param:
            try:
                dt_fim = datetime.fromisoformat(data_fim_param)
                query = query.where(Pedido.criado_em <= dt_fim)
            except Exception:
                pass

        pedidos = db.execute(query.order_by(desc(Pedido.id)).limit(limit).offset(offset)).scalars().all()

        resultado = []
        for ped in pedidos:
            resultado.append({
                "id": ped.id,
                "criado_em": ped.criado_em.isoformat() if ped.criado_em else None,
                "turno": ped.turno_nome,
                "setor": ped.setor_nome,
                "equipamento": ped.equipamento,
                "solicitante": ped.solicitante,
                "status": ped.status,
                "operador_separacao": ped.operador_separacao,
                "separado_em": ped.separado_em.isoformat() if ped.separado_em else None,
                "entregue_em": ped.entregue_em.isoformat() if ped.entregue_em else None,
                "exportado": ped.exportado,
                "itens": [
                    {
                        "codigo": item.codigo,
                        "produto": item.produto_descricao,
                        "qtd": float(item.qtd),
                        "medida": item.medida
                    }
                    for item in ped.itens
                ]
            })

        return jsonify({"total": len(resultado), "pedidos": resultado})


@app.route("/api/v1/pedidos/<int:pedido_id>/status", methods=["PATCH"])
@require_api_key(escopo="read_write")
def api_alterar_status_pedido(pedido_id: int):
    """
    Atualiza status do pedido no Kanban com baixa atômica de estoque (SELECT FOR UPDATE) e Webhooks
    ---
    tags:
      - Pedidos (Kanban)
    parameters:
      - name: pedido_id
        in: path
        type: integer
        required: true
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - status
          properties:
            status:
              type: string
              enum: [pendente, em_separacao, realizado, cancelado]
            operador:
              type: string
    responses:
      200:
        description: Status atualizado com sucesso
      404:
        description: Pedido não encontrado
    """
    dados = request.get_json(silent=True) or {}
    status_aliases = {
        "pendente": "pendente",
        "em_separacao": "em_separacao",
        "em_producao": "em_separacao",
        "realizado": "realizado",
        "concluido": "realizado",
        "cancelado": "cancelado",
    }
    novo_status = status_aliases.get(str(dados.get("status") or "").strip().lower(), "")
    operador = dados.get("operador", "Operador API")

    if novo_status not in ("pendente", "em_separacao", "realizado", "cancelado"):
        return jsonify({"status": "error", "message": "Status deve ser pendente, em_separacao (ou em_producao), realizado (ou concluido) ou cancelado."}), 400

    transicoes_permitidas = {
        "pendente": {"em_separacao", "realizado", "cancelado"},
        "em_separacao": {"pendente", "realizado", "cancelado"},
        "realizado": {"cancelado"},
        "cancelado": set(),
    }

    try:
        with get_db() as db:
            query_ped = select(Pedido).where(Pedido.id == pedido_id)
            if not DATABASE_URL.startswith("sqlite"):
                query_ped = query_ped.with_for_update()
            ped = db.execute(query_ped).scalar_one_or_none()
            if not ped:
                return jsonify({"status": "error", "message": "Pedido não encontrado."}), 404

            status_anterior = ped.status
            if novo_status == status_anterior:
                return jsonify({
                    "status": "sucesso",
                    "pedido_id": pedido_id,
                    "status_anterior": status_anterior,
                    "novo_status": novo_status,
                })

            if novo_status not in transicoes_permitidas.get(status_anterior, set()):
                return jsonify({
                    "status": "error",
                    "message": f"Transição de status inválida: '{status_anterior}' -> '{novo_status}'.",
                }), 409

            if novo_status == "cancelado" and status_anterior == "realizado":
                # Estorno atômico restrito a usuários 'master' ou 'cadastro' (validado ANTES de mutar ped.status)
                from core.security import papel_pode_estornar

                papel_req = str(dados.get("operador_papel") or "").strip().lower()
                if session.get("ti_usuario"):
                    if not papel_pode_estornar(session.get("ti_papel"), conta_master=bool(session.get("ti_master"))):
                        return jsonify({
                            "status": "error",
                            "code": 403,
                            "message": "Apenas usuários 'master' ou 'cadastro' podem cancelar pedidos já realizados (estorno de estoque).",
                        }), 403
                elif papel_req:
                    if not papel_pode_estornar(papel_req):
                        return jsonify({
                            "status": "error",
                            "code": 403,
                            "message": "Apenas usuários 'master' ou 'cadastro' podem cancelar pedidos já realizados (estorno de estoque).",
                        }), 403
                else:
                    adm_op = db.execute(
                        select(Admin).where(func.lower(Admin.usuario) == str(operador).strip().lower())
                    ).scalar_one_or_none()
                    if adm_op is not None and not papel_pode_estornar(adm_op.papel_efetivo, conta_master=bool(adm_op.conta_master)):
                        return jsonify({
                            "status": "error",
                            "code": 403,
                            "message": "Apenas usuários 'master' ou 'cadastro' podem cancelar pedidos já realizados (estorno de estoque).",
                        }), 403

            ped.status = novo_status
            agora = datetime.now()
            estoque_alterado = False

            if novo_status == "em_separacao":
                ped.operador_separacao = operador
                ped.separado_em = agora
            elif novo_status == "realizado":
                ped.entregue_em = agora
                if not ped.operador_separacao:
                    ped.operador_separacao = operador

                # Baixa atômica de estoque para cada item do pedido
                for item in ped.itens:
                    prod_id_alvo = item.produto_id
                    if not prod_id_alvo and item.codigo:
                        p_ref = db.execute(select(Produto).where(Produto.codigo_interno == item.codigo)).scalar_one_or_none()
                        prod_id_alvo = p_ref.id if p_ref else None
                    if prod_id_alvo:
                        estoque_alterado = True
                        _, novo_saldo = movimentar_estoque(
                            db=db,
                            produto_id=prod_id_alvo,
                            tipo="SAIDA",
                            quantidade=float(item.qtd),
                            operador=operador,
                            motivo=f"Baixa do Pedido #{pedido_id} ({ped.setor_nome})",
                            pedido_id=pedido_id
                        )
                        prod_item = db.execute(select(Produto).where(Produto.id == prod_id_alvo)).scalar_one_or_none()
                        if prod_item:
                            est_min = float(prod_item.estoque_minimo or 0)
                            est_crit = float(prod_item.estoque_critico or 0)
                            payload_alerta = {
                                "produto_id": prod_item.id,
                                "codigo": prod_item.codigo_interno,
                                "descricao": prod_item.descricao,
                                "saldo_atual": novo_saldo,
                                "unidade_medida": prod_item.unidade_medida,
                                "material_tipo": prod_item.material_tipo,
                                "pedido_id": pedido_id,
                                "equipamento": ped.equipamento,
                                "setor": ped.setor_nome,
                            }
                            # Prioridade: filamento.critico > estoque.baixo
                            if est_crit > 0 and novo_saldo <= est_crit:
                                payload_alerta["estoque_critico"] = est_crit
                                disparar_webhook(EVENTO_FILAMENTO_CRITICO, payload_alerta)
                            elif est_min > 0 and novo_saldo <= est_min:
                                payload_alerta["estoque_minimo"] = est_min
                                disparar_webhook(EVENTO_ESTOQUE_BAIXO, payload_alerta)

                disparar_webhook(EVENTO_PEDIDO_REALIZADO, {
                    "pedido_id": pedido_id,
                    "setor": ped.setor_nome,
                    "turno": ped.turno_nome,
                    "equipamento": ped.equipamento,
                    "operador": operador,
                    "entregue_em": agora.isoformat(),
                    "total_itens": len(ped.itens)
                })
            elif novo_status == "cancelado" and status_anterior == "realizado":
                # Estorno atômico de estoque ao cancelar pedido que já havia dado baixa
                for item in ped.itens:
                    prod_id_alvo = item.produto_id
                    if not prod_id_alvo and item.codigo:
                        p_ref = db.execute(select(Produto).where(Produto.codigo_interno == item.codigo)).scalar_one_or_none()
                        prod_id_alvo = p_ref.id if p_ref else None
                    if prod_id_alvo:
                        estoque_alterado = True
                        movimentar_estoque(
                            db=db,
                            produto_id=prod_id_alvo,
                            tipo="ENTRADA",
                            quantidade=float(item.qtd),
                            operador=operador,
                            motivo=f"Estorno automático por cancelamento do Pedido #{pedido_id} ({ped.setor_nome})",
                            pedido_id=pedido_id
                        )
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 409

    registrar_auditoria(operador, f"Alterou pedido #{pedido_id} de '{status_anterior}' para '{novo_status}'", "API")
    publicar_evento("pedido_atualizado", {"pedido_id": pedido_id, "novo_status": novo_status})
    if estoque_alterado:
        publicar_evento("estoque_atualizado", {"pedido_id": pedido_id})
    return jsonify({
        "status": "sucesso",
        "pedido_id": pedido_id,
        "status_anterior": status_anterior,
        "novo_status": novo_status
    })


@app.route("/api/v1/setores", methods=["GET"])
def api_listar_setores():
    """
    Lista setores/departamentos cadastrados no sistema (acesso com chave ou público para Web Tablet)
    ---
    tags:
      - Setores & Departamentos
    parameters:
      - name: ativo
        in: query
        type: boolean
        required: false
        description: Filtrar por status ativo (true/false)
    responses:
      200:
        description: Lista de setores cadastrados
    """
    token = extrair_token_requisicao()
    if token:
        valido, chave_obj, msg = validar_api_key(token, escopo_necessario="read")
        if not valido:
            code = 403 if chave_obj is not None else 401
            return jsonify({"status": "error", "code": code, "message": msg}), code

    ativo_param = request.args.get("ativo")
    with get_db() as db:
        query = select(Setor)
        if ativo_param is not None:
            is_ativo = ativo_param.lower() in ("true", "1", "t")
            query = query.where(Setor.ativo == is_ativo)
        setores = db.execute(query.order_by(Setor.nome)).scalars().all()
        return jsonify([
            {
                "id": s.id,
                "nome": s.nome,
                "ativo": s.ativo
            }
            for s in setores
        ])


@app.route("/api/v1/metricas", methods=["GET"])
@require_api_key(escopo="read")
def api_metricas_painel():
    """
    Retorna métricas operacionais consolidadas e KPIs de BI (consumo por setor/turno, tempo médio, alertas)
    ---
    tags:
      - Métricas & BI
    responses:
      200:
        description: Indicadores chave de desempenho e estatísticas consolidadas
    """
    with get_db() as db:
        # 1. Alertas de estoque crítico (esgotamento iminente de filamento)
        critico_estoque = db.execute(
            select(Produto)
            .where(Produto.ativo == True, Produto.estoque_atual <= Produto.estoque_critico, Produto.estoque_critico > 0)
            .order_by(Produto.estoque_atual)
        ).scalars().all()

        alertas_criticos = [
            {
                "id": p.id,
                "codigo": p.codigo_interno,
                "descricao": p.descricao,
                "material_tipo": p.material_tipo,
                "cor": p.cor,
                "estoque_atual": float(p.estoque_atual or 0),
                "estoque_critico": float(p.estoque_critico or 0),
                "unidade_medida": p.unidade_medida,
                "sensivel_umidade": bool(p.sensivel_umidade)
            }
            for p in critico_estoque
        ]

        # 2. Alertas de estoque abaixo do mínimo (ponto de reabastecimento)
        baixo_estoque = db.execute(
            select(Produto)
            .where(Produto.ativo == True, Produto.estoque_atual <= Produto.estoque_minimo, Produto.estoque_minimo > 0)
            .order_by(Produto.estoque_atual)
        ).scalars().all()

        alertas = [
            {
                "id": p.id,
                "codigo": p.codigo_interno,
                "descricao": p.descricao,
                "material_tipo": p.material_tipo,
                "estoque_atual": float(p.estoque_atual or 0),
                "estoque_minimo": float(p.estoque_minimo or 0),
                "unidade_medida": p.unidade_medida
            }
            for p in baixo_estoque
        ]

        # 3. Contagem de pedidos por status
        contagem_status_rows = db.execute(
            select(Pedido.status, func.count(Pedido.id)).group_by(Pedido.status)
        ).all()
        pedidos_por_status = {r[0]: int(r[1]) for r in contagem_status_rows}

        # 4. Consumo total por setor (departamento)
        consumo_setor_rows = db.execute(
            select(Pedido.setor_nome, func.sum(ItemPedido.qtd).label("total_unidades"))
            .join(ItemPedido, ItemPedido.pedido_id == Pedido.id)
            .where(Pedido.status != "cancelado")
            .group_by(Pedido.setor_nome)
            .order_by(desc("total_unidades"))
        ).all()
        consumo_por_setor = {r[0]: float(r[1] or 0) for r in consumo_setor_rows}

        # 5. Consumo total por turno operacional
        consumo_turno_rows = db.execute(
            select(Pedido.turno_nome, func.sum(ItemPedido.qtd).label("total_unidades"))
            .join(ItemPedido, ItemPedido.pedido_id == Pedido.id)
            .where(Pedido.status != "cancelado")
            .group_by(Pedido.turno_nome)
            .order_by(desc("total_unidades"))
        ).all()
        consumo_por_turno = {r[0]: float(r[1] or 0) for r in consumo_turno_rows}

        # 6. Tempo médio de atendimento/separação em minutos
        pedidos_concluidos = db.execute(
            select(Pedido.criado_em, Pedido.entregue_em)
            .where(Pedido.status == "realizado", Pedido.entregue_em != None, Pedido.criado_em != None)
        ).all()
        if pedidos_concluidos:
            diferencas_seg = [
                (entregue - criado).total_seconds()
                for criado, entregue in pedidos_concluidos
                if entregue and criado and (entregue >= criado)
            ]
            tempo_medio_minutos = round(sum(diferencas_seg) / len(diferencas_seg) / 60.0, 2) if diferencas_seg else 0.0
        else:
            tempo_medio_minutos = 0.0

        # 7. Top produtos mais requisitados
        top_produtos_rows = db.execute(
            select(ItemPedido.codigo, ItemPedido.produto_descricao, func.sum(ItemPedido.qtd).label("total"))
            .join(Pedido, Pedido.id == ItemPedido.pedido_id)
            .where(Pedido.status != "cancelado")
            .group_by(ItemPedido.codigo, ItemPedido.produto_descricao)
            .order_by(desc("total"))
            .limit(10)
        ).all()
        top_produtos = [
            {"codigo": r[0], "descricao": r[1], "quantidade_total": float(r[2] or 0)}
            for r in top_produtos_rows
        ]

        # 8. Consumo por equipamento (impressora/estação)
        consumo_equip_rows = db.execute(
            select(Pedido.equipamento, func.sum(ItemPedido.qtd).label("total_unidades"))
            .join(ItemPedido, ItemPedido.pedido_id == Pedido.id)
            .where(Pedido.status != "cancelado", Pedido.equipamento != None)
            .group_by(Pedido.equipamento)
            .order_by(desc("total_unidades"))
        ).all()
        consumo_por_equipamento = {r[0]: float(r[1] or 0) for r in consumo_equip_rows}

        # 9. Resumo de saúde da frota de impressoras 3D
        imps_ativas = db.execute(
            select(Impressora).where(Impressora.ativo == True).order_by(Impressora.codigo)
        ).scalars().all()
        frota_por_status: Dict[str, int] = {}
        filamento_alerta_count = 0
        for imp in imps_ativas:
            st_op = imp.status_operacional or "disponivel"
            frota_por_status[st_op] = frota_por_status.get(st_op, 0) + 1
            if imp.nivel_filamento_status in ("acabando", "sem_filamento"):
                filamento_alerta_count += 1

        frota_impressoras = {
            "total_ativas": len(imps_ativas),
            "por_status": frota_por_status,
            "filamento_acabando_ou_vazio": filamento_alerta_count,
            "impressoras": [_serializar_impressora(db, imp) for imp in imps_ativas]
        }

        return jsonify({
            "alertas_filamento_critico": alertas_criticos,
            "total_alertas_criticos": len(alertas_criticos),
            "alertas_estoque_baixo": alertas,
            "total_alertas_baixo_estoque": len(alertas),
            "pedidos_por_status": pedidos_por_status,
            "consumo_por_setor": consumo_por_setor,
            "consumo_por_turno": consumo_por_turno,
            "consumo_por_equipamento": consumo_por_equipamento,
            "tempo_medio_separacao_minutos": tempo_medio_minutos,
            "top_itens_consumidos": top_produtos,
            "frota_impressoras": frota_impressoras
        })


@app.route("/api/v1/impressoras", methods=["GET"])
@require_api_key(escopo="read")
def api_v1_listar_impressoras():
    """
    Lista a frota de impressoras 3D cadastradas com status operacional e filamento carregado
    ---
    tags:
      - Frota & Checklists 3D
    parameters:
      - name: ativo
        in: query
        type: boolean
        required: false
        description: "Filtrar impressoras ativas (true/false)"
      - name: status_operacional
        in: query
        type: string
        required: false
        description: "Filtrar por status (disponivel, imprimindo, alerta, manutencao, offline)"
      - name: tecnologia
        in: query
        type: string
        required: false
        description: "Filtrar por tecnologia (FDM ou SLA)"
    responses:
      200:
        description: Lista de impressoras cadastradas
      401:
        description: Chave de API ausente ou inválida
    """
    ativo_param = request.args.get("ativo")
    status_param = request.args.get("status_operacional")
    tec_param = request.args.get("tecnologia")

    with get_db() as db:
        query = select(Impressora)
        if ativo_param is not None:
            query = query.where(Impressora.ativo == (ativo_param.lower() in ("true", "1", "t")))
        if status_param:
            query = query.where(Impressora.status_operacional == status_param.strip().lower())
        if tec_param:
            query = query.where(Impressora.tecnologia == tec_param.strip().upper())

        imps = db.execute(query.order_by(Impressora.codigo)).scalars().all()
        return jsonify([_serializar_impressora(db, imp) for imp in imps])


def _cadastrar_impressora_payload(dados: Dict[str, Any], operador: str, origem: str):
    """Fluxo compartilhado de cadastro de impressora com enforcement de limite do plano SaaS."""
    codigo = str(dados.get("codigo") or "").strip().upper()
    nome = str(dados.get("nome") or "").strip()
    tecnologia = str(dados.get("tecnologia") or "FDM").strip().upper()
    status_op = str(dados.get("status_operacional") or "disponivel").strip().lower()

    if not codigo or not nome:
        return jsonify({"status": "error", "message": "Campos 'codigo' e 'nome' são obrigatórios."}), 400
    if tecnologia not in ("FDM", "SLA"):
        return jsonify({"status": "error", "message": "Tecnologia deve ser 'FDM' ou 'SLA'."}), 400
    if status_op not in ("disponivel", "imprimindo", "alerta", "manutencao", "offline"):
        return jsonify({"status": "error", "message": "status_operacional inválido."}), 400

    lic = obter_status_licenca()
    if lic.get("bloqueado"):
        return jsonify({
            "status": "error",
            "code": 402,
            "message": lic.get("mensagem") or "Licença expirada. Renove sua licença para cadastrar impressoras.",
        }), 402

    try:
        with get_db() as db:
            existente = db.execute(select(Impressora).where(Impressora.codigo == codigo)).scalar_one_or_none()
            if existente:
                return jsonify({"status": "error", "message": f"Já existe uma impressora com código '{codigo}'."}), 400

            quer_ativa = bool(dados.get("ativo", True))
            if quer_ativa:
                qtd_ativas = contar_impressoras_ativas(db)
                permitido, msg_lim = validar_limite_impressoras(qtd_ativas, lic)
                if not permitido:
                    return jsonify({
                        "status": "error",
                        "code": 403,
                        "message": msg_lim,
                    }), 403

            imp = Impressora(
                codigo=codigo,
                nome=nome,
                tecnologia=tecnologia,
                setor_id=int(dados["setor_id"]) if dados.get("setor_id") else None,
                filamento_atual_id=int(dados["filamento_atual_id"]) if dados.get("filamento_atual_id") else None,
                status_operacional=status_op,
                nivel_filamento_status=str(dados.get("nivel_filamento_status") or "suficiente").strip().lower(),
                ativo=quer_ativa
            )
            db.add(imp)
            db.flush()
            payload = _serializar_impressora(db, imp)
    except LimitePlanoExcedidoError as exc:
        status_http = int(getattr(exc, "status_http", 403) or 403)
        return jsonify({
            "status": "error",
            "code": status_http,
            "message": str(exc),
        }), status_http

    registrar_auditoria(operador, f"Cadastrou impressora [{codigo}] {nome} ({tecnologia})", origem)
    publicar_evento("frota_atualizada", {"impressora_id": payload["id"], "codigo": codigo})
    return jsonify({"status": "sucesso", "impressora": payload}), 201


@app.route("/api/v1/impressoras", methods=["POST"])
@require_api_key(escopo="read_write")
def api_v1_criar_impressora():
    """
    Cadastra uma nova impressora 3D na frota
    ---
    tags:
      - Frota & Checklists 3D
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - codigo
            - nome
          properties:
            codigo:
              type: string
              example: "IMP-FDM-04"
            nome:
              type: string
              example: "Bambu Lab P1S #04"
            tecnologia:
              type: string
              enum: [FDM, SLA]
            setor_id:
              type: integer
            filamento_atual_id:
              type: integer
            status_operacional:
              type: string
              enum: [disponivel, imprimindo, alerta, manutencao, offline]
    responses:
      201:
        description: Impressora cadastrada com sucesso
      400:
        description: Dados inválidos ou código duplicado
      403:
        description: Limite de impressoras do plano atingido ou plano sem acesso API Externa
    """
    dados = request.get_json(silent=True) or {}
    return _cadastrar_impressora_payload(dados, operador="API", origem="API")


@app.route("/api/v1/checklists", methods=["GET"])
@require_api_key(escopo="read")
def api_v1_listar_checklists():
    """
    Lista checklists operacionais de máquinas com filtros por impressora, estado, nível de filamento, turno e período
    ---
    tags:
      - Frota & Checklists 3D
    parameters:
      - name: impressora_id
        in: query
        type: integer
        required: false
      - name: estado_geral
        in: query
        type: string
        enum: [aprovada, atencao, reprovada]
        required: false
      - name: nivel_filamento
        in: query
        type: string
        enum: [suficiente, acabando, sem_filamento]
        required: false
      - name: turno
        in: query
        type: string
        required: false
      - name: data_inicio
        in: query
        type: string
        description: "Data/hora inicial em ISO (ex: 2026-11-01T00:00:00)"
      - name: data_fim
        in: query
        type: string
        description: "Data/hora final em ISO (ex: 2026-11-30T23:59:59)"
      - name: limit
        in: query
        type: integer
        default: 50
      - name: offset
        in: query
        type: integer
        default: 0
    responses:
      200:
        description: Histórico de inspeções e checklists de máquinas
    """
    imp_id_param = request.args.get("impressora_id")
    estado_param = request.args.get("estado_geral")
    nivel_param = request.args.get("nivel_filamento")
    turno_param = request.args.get("turno")
    data_inicio_param = request.args.get("data_inicio")
    data_fim_param = request.args.get("data_fim")
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))

    with get_db() as db:
        query = select(ChecklistMaquina)
        if imp_id_param:
            try:
                query = query.where(ChecklistMaquina.impressora_id == int(imp_id_param))
            except ValueError:
                pass
        if estado_param:
            query = query.where(ChecklistMaquina.estado_geral == estado_param.strip().lower())
        if nivel_param:
            query = query.where(ChecklistMaquina.nivel_filamento == nivel_param.strip().lower())
        if turno_param:
            query = query.where(ChecklistMaquina.turno_nome.ilike(f"%{turno_param.strip()}%"))
        if data_inicio_param:
            try:
                query = query.where(ChecklistMaquina.criado_em >= datetime.fromisoformat(data_inicio_param))
            except ValueError:
                pass
        if data_fim_param:
            try:
                query = query.where(ChecklistMaquina.criado_em <= datetime.fromisoformat(data_fim_param))
            except ValueError:
                pass

        rows = db.execute(
            query.order_by(desc(ChecklistMaquina.id)).limit(limit).offset(offset)
        ).scalars().all()

        imps_map = {
            imp.id: imp for imp in db.execute(select(Impressora)).scalars().all()
        }
        prods_map = {
            p.id: p for p in db.execute(select(Produto)).scalars().all()
        }

        resultado = []
        for c in rows:
            imp = imps_map.get(c.impressora_id)
            prod = prods_map.get(c.filamento_produto_id) if c.filamento_produto_id else None
            resultado.append({
                "id": c.id,
                "impressora_id": c.impressora_id,
                "impressora_codigo": imp.codigo if imp else None,
                "impressora_nome": imp.nome if imp else None,
                "turno_nome": c.turno_nome,
                "momento": c.momento,
                "operador": c.operador,
                "filamento_produto_id": c.filamento_produto_id,
                "filamento_codigo": prod.codigo_interno if prod else None,
                "filamento_descricao": prod.descricao if prod else None,
                "nivel_filamento": c.nivel_filamento,
                "peso_estimado_carretel_g": float(c.peso_estimado_carretel_g) if c.peso_estimado_carretel_g is not None else None,
                "temp_bico_atual": float(c.temp_bico_atual) if c.temp_bico_atual is not None else None,
                "temp_bico_alvo": float(c.temp_bico_alvo) if c.temp_bico_alvo is not None else None,
                "temp_mesa_atual": float(c.temp_mesa_atual) if c.temp_mesa_atual is not None else None,
                "temp_mesa_alvo": float(c.temp_mesa_alvo) if c.temp_mesa_alvo is not None else None,
                "temperatura_ok": bool(c.temperatura_ok),
                "nivelamento_ok": bool(c.nivelamento_ok),
                "limpeza_mesa_cuba_ok": bool(c.limpeza_mesa_cuba_ok),
                "extrusora_bico_ok": bool(c.extrusora_bico_ok),
                "correias_eixos_ok": bool(c.correias_eixos_ok),
                "estado_geral": c.estado_geral,
                "observacoes": c.observacoes,
                "criado_em": c.criado_em.isoformat() if c.criado_em else None,
            })

        return jsonify({"total": len(resultado), "checklists": resultado})


@app.route("/api/v1/auditoria", methods=["GET"])
@require_api_key(escopo="read")
def api_listar_auditoria():
    """
    Consulta o log de auditoria com filtros avançados de usuário e período
    ---
    tags:
      - Auditoria & Segurança
    parameters:
      - name: usuario
        in: query
        type: string
        description: Filtrar por nome do usuário
      - name: data_inicio
        in: query
        type: string
        description: "Data inicial no formato ISO (ex: 2026-11-01)"
      - name: data_fim
        in: query
        type: string
        description: "Data final no formato ISO (ex: 2026-11-30)"
      - name: limit
        in: query
        type: integer
        default: 50
      - name: offset
        in: query
        type: integer
        default: 0
    responses:
      200:
        description: Registros de auditoria encontrados
    """
    usuario_param = request.args.get("usuario")
    data_inicio_param = request.args.get("data_inicio")
    data_fim_param = request.args.get("data_fim")
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))

    with get_db() as db:
        query = select(Auditoria)
        if usuario_param:
            query = query.where(Auditoria.usuario.ilike(f"%{usuario_param}%"))
        if data_inicio_param:
            try:
                dt_ini = datetime.fromisoformat(data_inicio_param)
                query = query.where(Auditoria.data_hora >= dt_ini)
            except Exception:
                pass
        if data_fim_param:
            try:
                dt_fim = datetime.fromisoformat(data_fim_param)
                query = query.where(Auditoria.data_hora <= dt_fim)
            except Exception:
                pass

        registros = db.execute(query.order_by(desc(Auditoria.id)).limit(limit).offset(offset)).scalars().all()

        return jsonify([
            {
                "id": a.id,
                "data_hora": a.data_hora.isoformat() if a.data_hora else None,
                "usuario": a.usuario,
                "origem": a.origem,
                "acao": a.acao,
                "detalhes": json.loads(a.detalhes) if a.detalhes and a.detalhes.startswith(("{", "[")) else a.detalhes
            }
            for a in registros
        ])


# =====================================================================
# ENDPOINTS RESTful DE WEBHOOKS (/api/v1/webhooks)
# =====================================================================
@app.route("/api/v1/webhooks", methods=["GET"])
@require_api_key(escopo="read")
def api_listar_webhooks():
    """
    Lista webhooks de saída cadastrados para notificações assíncronas
    ---
    tags:
      - Webhooks de Integração
    parameters:
      - name: ativo
        in: query
        type: boolean
        required: false
        description: Filtrar por status ativo
      - name: evento
        in: query
        type: string
        required: false
        description: "Filtrar por evento específico (ex: pedido.criado)"
    responses:
      200:
        description: Lista de webhooks cadastrados
    """
    ativo_param = request.args.get("ativo")
    apenas_ativos = ativo_param.lower() in ("true", "1", "t") if ativo_param is not None else False
    evento_param = request.args.get("evento")

    webhooks = listar_webhooks(apenas_ativos=apenas_ativos, evento=evento_param)
    return jsonify([
        {
            "id": w.id,
            "nome": w.nome,
            "url": w.url,
            "eventos": [e.strip() for e in w.eventos.split(",")],
            "possui_secret": bool(w.secret_token),
            "ativo": w.ativo,
            "criado_em": w.criado_em.isoformat() if w.criado_em else None
        }
        for w in webhooks
    ])


@app.route("/api/v1/webhooks", methods=["POST"])
@require_api_key(escopo="read_write")
def api_criar_webhook():
    """
    Cadastra um novo webhook para receber notificações de eventos (pedido.criado, pedido.realizado, estoque.baixo)
    ---
    tags:
      - Webhooks de Integração
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - nome
            - url
            - eventos
          properties:
            nome:
              type: string
              example: "ERP Bling - Notificações"
            url:
              type: string
              example: "https://webhook.site/teste"
            eventos:
              type: array
              items:
                type: string
              example: ["pedido.criado", "pedido.realizado", "estoque.baixo"]
            secret_token:
              type: string
              example: "segredo_hmac_123"
    responses:
      201:
        description: Webhook cadastrado com sucesso
      400:
        description: Dados obrigatórios ausentes ou URL inválida
    """
    dados = request.get_json(silent=True) or {}
    nome = dados.get("nome", "").strip()
    url = dados.get("url", "").strip()
    eventos = dados.get("eventos")
    secret_token = dados.get("secret_token")

    if not nome or not url or not eventos:
        return jsonify({"status": "error", "message": "Campos 'nome', 'url' e 'eventos' são obrigatórios."}), 400

    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"status": "error", "message": "A URL do webhook deve iniciar com http:// ou https://"}), 400

    try:
        wh = criar_webhook(
            nome=nome,
            url=url,
            eventos=eventos,
            secret_token=secret_token,
            criado_por=getattr(request, "api_key_obj", None).nome if hasattr(request, "api_key_obj") else "API"
        )
        return jsonify({
            "status": "sucesso",
            "webhook_id": wh.id,
            "nome": wh.nome,
            "url": wh.url,
            "eventos": [e.strip() for e in wh.eventos.split(",")],
            "ativo": wh.ativo
        }), 201
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400


@app.route("/api/v1/webhooks/<int:webhook_id>", methods=["DELETE"])
@require_api_key(escopo="read_write")
def api_excluir_webhook(webhook_id: int):
    """
    Exclui um webhook cadastrado
    ---
    tags:
      - Webhooks de Integração
    parameters:
      - name: webhook_id
        in: path
        type: integer
        required: true
    responses:
      200:
        description: Webhook excluído
      404:
        description: Webhook não encontrado
    """
    removido = excluir_webhook(webhook_id, operador="API")
    if not removido:
        return jsonify({"status": "error", "message": "Webhook não encontrado."}), 404
    return jsonify({"status": "sucesso", "message": f"Webhook #{webhook_id} excluído com sucesso."})


@app.route("/api/v1/webhooks/<int:webhook_id>/testar", methods=["POST"])
@require_api_key(escopo="read_write")
def api_testar_webhook(webhook_id: int):
    """
    Dispara ping de teste síncrono para validar conectividade e assinatura HMAC-SHA256
    ---
    tags:
      - Webhooks de Integração
    parameters:
      - name: webhook_id
        in: path
        type: integer
        required: true
    responses:
      200:
        description: Ping entregue com sucesso
      502:
        description: Falha na entrega do ping
      404:
        description: Webhook não encontrado
    """
    with get_db() as db:
        wh = db.execute(select(Webhook).where(Webhook.id == webhook_id)).scalar_one_or_none()
        if not wh:
            return jsonify({"status": "error", "message": "Webhook não encontrado."}), 404
        url_teste = wh.url
        secret = wh.secret_token

    sucesso, code, msg = enviar_webhook_sincrono(
        url=url_teste,
        evento="teste.ping",
        dados={"mensagem": "Ping de teste originado da API SaaS de Estoque", "timestamp": datetime.now().isoformat()},
        secret_token=secret,
        timeout=5.0
    )

    return jsonify({
        "status": "sucesso" if sucesso else "falha",
        "http_code": code,
        "detalhes": msg,
        "url": url_teste
    }), 200 if sucesso else 502


# =====================================================================
# PORTAL WEB DE TI & OBSERVABILIDADE (/ti, /admin e /api/ti/*)
# =====================================================================
_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:,\d+)?)\s+\[([A-Z]+)\]\s*(.*)$")


def _formatar_uptime(segundos: int) -> str:
    dias, rem = divmod(max(0, int(segundos)), 86400)
    horas, rem = divmod(rem, 3600)
    minutos, segs = divmod(rem, 60)
    partes = []
    if dias:
        partes.append(f"{dias}d")
    if horas or dias:
        partes.append(f"{horas}h")
    partes.append(f"{minutos}m")
    partes.append(f"{segs}s")
    return " ".join(partes)


def _obter_ou_criar_csrf_token() -> str:
    token = session.get("ti_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["ti_csrf_token"] = token
    return token


def _obter_ip_cliente() -> str:
    # Nunca confiar em X-Forwarded-For sem proxy reverso confiável (evita bypass de rate limit)
    return (request.remote_addr or "127.0.0.1").strip()


def _verificar_rate_limit_login(ip: str) -> Tuple[bool, int]:
    """Limita a no máximo 10 falhas de login a cada 10 minutos por IP."""
    agora = time.time()
    janela = [ts for ts in _TI_LOGIN_FALHAS_IP.get(ip, []) if (agora - ts) < _TI_LOGIN_JANELA_SEG]
    if janela:
        _TI_LOGIN_FALHAS_IP[ip] = janela
    else:
        _TI_LOGIN_FALHAS_IP.pop(ip, None)
    return len(janela) >= _TI_LOGIN_MAX_FALHAS, len(janela)


def _registrar_falha_login_ip(ip: str) -> None:
    agora = time.time()
    if len(_TI_LOGIN_FALHAS_IP) > 1000:
        expirados = [
            k for k, v in _TI_LOGIN_FALHAS_IP.items()
            if not any((agora - ts) < _TI_LOGIN_JANELA_SEG for ts in v)
        ]
        for k in expirados:
            _TI_LOGIN_FALHAS_IP.pop(k, None)
    janela = [ts for ts in _TI_LOGIN_FALHAS_IP.get(ip, []) if (agora - ts) < _TI_LOGIN_JANELA_SEG]
    janela.append(agora)
    _TI_LOGIN_FALHAS_IP[ip] = janela


def require_ti_session(f):
    """Protege endpoints /api/ti/* exigindo sessão administrativa válida (com TTL e revalidação no banco) e CSRF em mutações."""
    @wraps(f)
    def decorated(*args, **kwargs):
        usuario_sess = session.get("ti_usuario")
        if not usuario_sess:
            return jsonify({
                "status": "error",
                "code": 401,
                "message": "Autenticação administrativa necessária. Faça login em /ti/login."
            }), 401

        # Valida expiração da sessão (REQ-009/A6)
        login_em_raw = session.get("ti_login_em")
        sessao_expirada = True
        if login_em_raw:
            try:
                idade_seg = (datetime.now() - datetime.fromisoformat(str(login_em_raw))).total_seconds()
                sessao_expirada = idade_seg < -60 or idade_seg > TI_SESSION_TTL_SEG
            except Exception:
                sessao_expirada = True
        if sessao_expirada:
            session.clear()
            return jsonify({
                "status": "error",
                "code": 401,
                "message": "Sessão administrativa expirada. Faça login novamente em /ti/login."
            }), 401

        # Revalida usuário no banco (revogação/bloqueio imediato)
        with get_db() as db:
            adm_db = db.execute(
                select(Admin).where(func.lower(Admin.usuario) == str(usuario_sess).strip().lower())
            ).scalar_one_or_none()
            if adm_db is None or bool(adm_db.bloqueado):
                session.clear()
                return jsonify({
                    "status": "error",
                    "code": 401,
                    "message": "Sessão invalidada: conta administrativa inexistente ou bloqueada."
                }), 401
            if not papel_pode_acessar_ti(adm_db.papel_efetivo, conta_master=bool(adm_db.conta_master)):
                session.clear()
                return jsonify({
                    "status": "error",
                    "code": 403,
                    "message": "Acesso negado: o Portal Web TI é exclusivo para usuários Master."
                }), 403
            session["ti_master"] = bool(adm_db.conta_master)
            session["ti_papel"] = adm_db.papel_efetivo

        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            esperado = session.get("ti_csrf_token") or ""
            recebido = (
                request.headers.get("X-CSRF-Token")
                or request.form.get("csrf_token")
                or ""
            ).strip()
            if not esperado or not recebido or not hmac.compare_digest(recebido, esperado):
                return jsonify({
                    "status": "error",
                    "code": 403,
                    "message": "Token CSRF ausente ou inválido. Recarregue o Portal de TI e tente novamente."
                }), 403

        return f(*args, **kwargs)
    return decorated


def _ler_logs_estruturados(
    caminho_log: str,
    nivel: str = "ALL",
    busca: str = "",
    limite: int = 200
) -> List[Dict[str, str]]:
    """
    Lê sistema.log agrupando tracebacks multi-linha na entrada pai
    e aplica filtros de severidade e busca textual.
    """
    if not os.path.exists(caminho_log):
        return []

    entradas: List[Dict[str, str]] = []
    try:
        with open(caminho_log, "r", encoding="utf-8", errors="replace") as f:
            linhas = f.readlines()[-4000:]  # Limita leitura para performance
    except OSError as exc:
        log.warning("Erro ao ler arquivo de log '%s': %s", caminho_log, exc)
        return []

    atual: Optional[Dict[str, str]] = None
    for linha in linhas:
        linha_limpa = linha.rstrip("\r\n")
        m = _LOG_LINE_RE.match(linha_limpa)
        if m:
            if atual is not None:
                entradas.append(atual)
            atual = {
                "timestamp": m.group(1),
                "nivel": m.group(2).upper(),
                "mensagem": m.group(3),
                "detalhes": ""
            }
        else:
            if atual is not None:
                atual["detalhes"] = (atual["detalhes"] + "\n" + linha_limpa).lstrip("\n")
            elif linha_limpa.strip():
                atual = {
                    "timestamp": "",
                    "nivel": "INFO",
                    "mensagem": linha_limpa,
                    "detalhes": ""
                }

    if atual is not None:
        entradas.append(atual)

    nivel_up = (nivel or "ALL").strip().upper()
    termo = (busca or "").strip().lower()

    filtradas = []
    for e in reversed(entradas):  # Mais recentes primeiro
        if nivel_up != "ALL":
            if nivel_up == "ERROR" and e["nivel"] not in ("ERROR", "CRITICAL"):
                continue
            elif nivel_up != "ERROR" and e["nivel"] != nivel_up:
                continue
        if termo:
            bloco = f"{e['timestamp']} {e['nivel']} {e['mensagem']} {e['detalhes']}".lower()
            if termo not in bloco:
                continue
        filtradas.append(e)
        if len(filtradas) >= limite:
            break

    return filtradas


@app.route("/api/ti/setup-master", methods=["POST"])
def api_ti_setup_master():
    """
    Endpoint de configuração inicial urgente do Usuário Master Principal.
    Permite criação não autenticada EXCLUSIVAMENTE a partir de localhost (127.0.0.1 / ::1)
    e enquanto existe_usuario_master() for False; retorna HTTP 403 caso contrário.
    """
    if _obter_ip_cliente() not in ("127.0.0.1", "::1"):
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "A criação inicial do Usuário Master só é permitida localmente no servidor (localhost)."
        }), 403

    if existe_usuario_master():
        return jsonify({
            "status": "error",
            "message": "Configuração inicial já concluída: já existe um Usuário Master principal cadastrado."
        }), 403

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        dados = request.form.to_dict()

    usuario = str(dados.get("usuario") or "").strip()
    senha = str(dados.get("senha") or "")
    confirmar = dados.get("confirmar_senha")
    if confirmar is not None and str(confirmar) != senha:
        return jsonify({"status": "error", "message": "As senhas informadas não coincidem."}), 400

    try:
        adm = criar_usuario_master_inicial(usuario, senha, origem="WEB")
        return jsonify({
            "status": "sucesso",
            "usuario": adm.usuario,
            "conta_master": True,
            "redirect": "/ti/login",
            "message": f"Usuário Master Principal '{adm.usuario}' criado com sucesso!"
        }), 201
    except PermissionError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        log.exception("Erro ao criar Usuário Master inicial via Portal TI: %s", exc)
        return jsonify({"status": "error", "message": f"Erro interno ao criar Usuário Master: {exc}"}), 500


@app.route("/ti/login", methods=["GET", "POST"])
def ti_login():
    """Tela e endpoint de login administrativo (ou onboarding urgente de Master) do Portal de TI."""
    if request.method == "GET":
        precisa_setup = not existe_usuario_master()
        if not precisa_setup and session.get("ti_usuario"):
            return redirect("/ti")
        ip_local = obter_ip_local()
        return render_template(
            "ti_portal.html",
            autenticado=False,
            precisa_setup_master=precisa_setup,
            usuario=None,
            conta_master=False,
            licenca_info=obter_status_licenca(),
            url_tablet=f"http://{ip_local}:{FLASK_PORT}",
            empresa_nome=obter_config("empresa_nome", "3D Print Farm SaaS - Gestão de Insumos"),
        )

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        dados = request.form.to_dict()

    usuario = str(dados.get("usuario") or "").strip()
    senha = str(dados.get("senha") or "")

    if not usuario or not senha:
        return jsonify({"status": "error", "message": "Informe usuário e senha."}), 400

    # Verifica se o usuário alvo é o Master (conta Master é IMUNE a bloqueio e rate-limit)
    eh_alvo_master = False
    with get_db() as db:
        adm_check = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == usuario.lower())
        ).scalar_one_or_none()
        if adm_check and adm_check.conta_master:
            eh_alvo_master = True

    ip_cliente = _obter_ip_cliente()
    # Rate limit temporário por IP aplica-se a todas as contas (inclusive Master),
    # mitigando força bruta sem nunca aplicar bloqueio permanente na conta Master no banco.
    bloqueado_ip, _ = _verificar_rate_limit_login(ip_cliente)
    if bloqueado_ip:
        registrar_auditoria(
            usuario or "anônimo",
            f"Rate limit excedido no login do Portal TI (IP: {ip_cliente})",
            origem="WEB"
        )
        return jsonify({
            "status": "error",
            "message": "Muitas tentativas de login falhas deste IP. Aguarde 10 minutos e tente novamente."
        }), 429

    ok_auth, adm_ok, msg_auth, code_auth = autenticar_admin(
        usuario=usuario,
        senha=senha,
        origem="WEB",
        detalhe_ip=ip_cliente,
    )
    if not ok_auth or adm_ok is None:
        _registrar_falha_login_ip(ip_cliente)
        return jsonify({"status": "error", "message": msg_auth}), code_auth

    _TI_LOGIN_FALHAS_IP.pop(ip_cliente, None)
    user_ok = adm_ok.usuario
    is_master = bool(adm_ok.conta_master)
    if not papel_pode_acessar_ti(adm_ok.papel_efetivo, conta_master=is_master):
        session.clear()
        registrar_auditoria(
            user_ok,
            f"Acesso negado ao Portal Web TI (papel={adm_ok.papel_efetivo}, IP={ip_cliente})",
            origem="WEB",
        )
        return jsonify({
            "status": "error",
            "message": "Acesso negado: o Portal Web TI é exclusivo para usuários Master."
        }), 403

    session["ti_usuario"] = user_ok
    session["ti_master"] = is_master
    session["ti_papel"] = adm_ok.papel_efetivo
    session["ti_login_em"] = datetime.now().isoformat()
    csrf_token = secrets.token_urlsafe(32)
    session["ti_csrf_token"] = csrf_token
    registrar_auditoria(user_ok, "Login bem-sucedido no Portal de TI & Observabilidade", origem="WEB")

    return jsonify({
        "status": "sucesso",
        "usuario": user_ok,
        "conta_master": is_master,
        "csrf_token": csrf_token,
        "redirect": "/ti"
    })


@app.route("/ti/logout", methods=["GET", "POST"])
def ti_logout():
    """Encerra a sessão administrativa do Portal de TI."""
    usuario = session.pop("ti_usuario", None)
    session.pop("ti_master", None)
    session.pop("ti_login_em", None)
    session.pop("ti_csrf_token", None)
    if usuario:
        registrar_auditoria(usuario, "Logout do Portal de TI & Observabilidade", origem="WEB")
    if request.method == "POST":
        return jsonify({"status": "sucesso", "redirect": "/ti/login"})
    return redirect("/ti/login")


@app.route("/ti", methods=["GET"])
@app.route("/admin", methods=["GET"])
def ti_portal_dashboard():
    """Renderiza o Portal de TI & Observabilidade (exclusivo para Master autenticado) ou onboarding urgente."""
    if not existe_usuario_master():
        session.clear()
        return redirect("/ti/login")
    usuario_sess = session.get("ti_usuario")
    if not usuario_sess:
        return redirect("/ti/login")
    with get_db() as db:
        adm_sess = db.execute(
            select(Admin).where(func.lower(Admin.usuario) == str(usuario_sess).strip().lower())
        ).scalar_one_or_none()
        if (
            adm_sess is None
            or bool(adm_sess.bloqueado)
            or not papel_pode_acessar_ti(adm_sess.papel_efetivo, conta_master=bool(adm_sess.conta_master))
        ):
            session.clear()
            return redirect("/ti/login")

    ip_local = obter_ip_local()
    csrf_token = _obter_ou_criar_csrf_token()
    return render_template(
        "ti_portal.html",
        autenticado=True,
        precisa_setup_master=False,
        usuario=session.get("ti_usuario"),
        conta_master=bool(session.get("ti_master")),
        csrf_token=csrf_token,
        licenca_info=obter_status_licenca(),
        url_tablet=f"http://{ip_local}:{FLASK_PORT}",
        empresa_nome=obter_config("empresa_nome", "3D Print Farm SaaS - Gestão de Insumos"),
    )


@app.route("/api/ti/impressoras", methods=["POST"])
@require_ti_session
def api_ti_criar_impressora():
    """Cadastra impressora 3D via Portal Administrativo /ti aplicando o limite do plano SaaS."""
    dados = request.get_json(silent=True) or {}
    usuario = str(session.get("ti_usuario") or "TI")
    return _cadastrar_impressora_payload(dados, operador=usuario, origem="WEB")


@app.route("/api/ti/licenca", methods=["GET", "POST"])
def api_ti_licenca():
    """
    Consulta status da licença SaaS offline (GET) ou ativa uma chave Ed25519 (POST).
    No POST, autoriza via:
    - Sessão autenticada de usuário Master (com X-CSRF-Token válido), OU
    - Credenciais Master diretas (usuario + senha) para ativação na tela /ti/login.
    """
    if request.method == "GET":
        return jsonify({"status": "sucesso", "licenca": obter_status_licenca()})

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        dados = request.form.to_dict()

    chave = str(dados.get("chave") or "").strip()
    if not chave:
        return jsonify({"status": "error", "message": "Informe a chave de licença (3DFARM.... ou 3DFARM-REV-...)."}), 400

    operador_ok = None
    if session.get("ti_usuario"):
        if not session.get("ti_master"):
            return jsonify({
                "status": "error",
                "message": "Apenas o Usuário Master pode ativar ou alterar a licença SaaS."
            }), 403
        # Valida CSRF para sessão autenticada
        token_sessao = session.get("ti_csrf_token") or ""
        token_req = (request.headers.get("X-CSRF-Token") or dados.get("csrf_token") or "").strip()
        if not token_sessao or not token_req or not hmac.compare_digest(token_sessao, token_req):
            return jsonify({"status": "error", "message": "Token CSRF ausente ou inválido."}), 403
        operador_ok = str(session.get("ti_usuario"))
    else:
        # Ativação direta a partir do formulário de login /ti usando credenciais Master
        ip_cliente = _obter_ip_cliente()
        bloqueado_ip, _ = _verificar_rate_limit_login(ip_cliente)
        if bloqueado_ip:
            registrar_auditoria(
                str(dados.get("usuario") or "anônimo"),
                f"Rate limit excedido em /api/ti/licenca (IP: {ip_cliente})",
                origem="WEB",
            )
            return jsonify({
                "status": "error",
                "message": "Muitas tentativas de autenticação falhas deste IP. Aguarde 10 minutos e tente novamente.",
            }), 429

        usuario = str(dados.get("usuario") or "").strip()
        senha = str(dados.get("senha") or "")
        if not usuario or not senha:
            return jsonify({
                "status": "error",
                "message": "Autentique-se como Master ou informe usuário e senha Master para ativar a licença."
            }), 401
        ok_auth, adm_ok, msg_auth, code_auth = autenticar_admin(
            usuario=usuario,
            senha=senha,
            origem="WEB",
            detalhe_ip=ip_cliente,
        )
        if not ok_auth or adm_ok is None:
            _registrar_falha_login_ip(ip_cliente)
            return jsonify({"status": "error", "message": msg_auth}), code_auth
        _TI_LOGIN_FALHAS_IP.pop(ip_cliente, None)
        if not adm_ok.is_master:
            return jsonify({
                "status": "error",
                "message": "Apenas o Usuário Master pode ativar a licença SaaS."
            }), 403
        operador_ok = adm_ok.usuario

    try:
        novo_status = ativar_licenca(chave, operador=operador_ok, origem="WEB")
        if novo_status.get("status") == "revogada":
            msg_ok = "Token de revogação aplicado. Licença revogada neste servidor."
        else:
            msg_ok = f"Licença Plano {novo_status['plano_nome']} ativada com sucesso!"
        return jsonify({
            "status": "sucesso",
            "message": msg_ok,
            "licenca": novo_status,
        })
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        log.exception("Erro ao ativar licença via /api/ti/licenca: %s", exc)
        return jsonify({"status": "error", "message": f"Erro interno ao ativar licença: {exc}"}), 500


@app.route("/api/ti/telemetria", methods=["GET"])
@require_ti_session
def api_ti_telemetria():
    """Retorna telemetria completa do sistema: banco, IA Gemini, rede, uptime, pedidos recentes e backup."""
    global _GEMINI_ULTIMA_LATENCIA

    db_ok, db_msg = testar_conexao_db()
    armazenamento = backup_service.obter_info_armazenamento_db()

    testar_ia = request.args.get("testar_ia", "").lower() in ("true", "1", "sim")
    if testar_ia:
        if not session.get("ti_master"):
            return jsonify({
                "status": "error",
                "message": "Apenas usuários Master podem validar a API do Gemini."
            }), 403
        _GEMINI_ULTIMA_LATENCIA = gemini_service.medir_latencia_gemini()
        gemini_info = _GEMINI_ULTIMA_LATENCIA
    elif _GEMINI_ULTIMA_LATENCIA is not None:
        gemini_info = _GEMINI_ULTIMA_LATENCIA
    else:
        chave_ok = bool(gemini_service.obter_chave_gemini())
        gemini_info = {
            "configurada": chave_ok,
            "online": None,
            "latencia_ms": None,
            "modelo": GEMINI_MODEL,
            "mensagem": "Chave configurada (clique em Testar Latência)" if chave_ok else "Chave GEMINI_API_KEY não configurada."
        }

    ultimos_pedidos = []
    with get_db() as db:
        pedidos_rows = db.execute(
            select(Pedido).order_by(desc(Pedido.id)).limit(10)
        ).scalars().all()
        for p in pedidos_rows:
            ultimos_pedidos.append({
                "id": p.id,
                "criado_em": p.criado_em.isoformat() if p.criado_em else None,
                "setor": p.setor_nome,
                "turno": p.turno_nome,
                "equipamento": p.equipamento,
                "solicitante": p.solicitante,
                "status": p.status,
                "total_itens": len(p.itens)
            })

    ip_local = obter_ip_local()
    uptime_seg = int((datetime.now() - _SERVER_START_TIME).total_seconds())

    return jsonify({
        "status": "sucesso",
        "banco": {
            "conectado": db_ok,
            "mensagem": db_msg,
            **armazenamento
        },
        "gemini": gemini_info,
        "servidor": {
            "ip_local": ip_local,
            "porta": FLASK_PORT,
            "url_tablet": f"http://{ip_local}:{FLASK_PORT}",
            "url_swagger": f"http://{ip_local}:{FLASK_PORT}/api/docs",
            "uptime_segundos": uptime_seg,
            "uptime_formatado": _formatar_uptime(uptime_seg),
            "iniciado_em": _SERVER_START_TIME.isoformat(),
            "timestamp": datetime.now().isoformat(),
            "usuario_ti": session.get("ti_usuario")
        },
        "ultimas_requisicoes": ultimos_pedidos,
        "backup": backup_service.obter_status_agendamento()
    })


@app.route("/api/ti/logs", methods=["GET"])
@require_ti_session
def api_ti_logs():
    """Retorna registros pesquisáveis de sistema.log com filtro por nível e tracebacks agrupados."""
    nivel = request.args.get("nivel", "ALL")
    busca = request.args.get("busca", "")
    try:
        limite = max(1, min(int(request.args.get("limite", 200)), 1000))
    except ValueError:
        limite = 200

    caminho_log = os.path.join(APP_DIR, "sistema.log")
    if not os.path.exists(caminho_log):
        caminho_log = "sistema.log"

    entradas = _ler_logs_estruturados(caminho_log, nivel=nivel, busca=busca, limite=limite)
    return jsonify({
        "status": "sucesso",
        "total": len(entradas),
        "nivel": nivel.upper(),
        "busca": busca,
        "logs": entradas
    })


@app.route("/api/ti/auditoria", methods=["GET"])
@require_ti_session
def api_ti_auditoria():
    """Consulta pesquisável da tabela auditoria para o Portal de TI."""
    busca = (request.args.get("busca") or "").strip()
    origem = (request.args.get("origem") or "").strip().upper()
    try:
        limite = max(1, min(int(request.args.get("limite", 100)), 500))
    except ValueError:
        limite = 100

    with get_db() as db:
        query = select(Auditoria)
        if origem and origem != "ALL":
            query = query.where(Auditoria.origem == origem)
        if busca:
            termo = f"%{busca}%"
            query = query.where(
                Auditoria.usuario.ilike(termo) |
                Auditoria.acao.ilike(termo) |
                Auditoria.detalhes.ilike(termo)
            )
        registros = db.execute(query.order_by(desc(Auditoria.id)).limit(limite)).scalars().all()

        return jsonify({
            "status": "sucesso",
            "total": len(registros),
            "registros": [
                {
                    "id": r.id,
                    "data_hora": r.data_hora.isoformat() if r.data_hora else None,
                    "usuario": r.usuario,
                    "origem": r.origem,
                    "acao": r.acao,
                    "detalhes": r.detalhes
                }
                for r in registros
            ]
        })


@app.route("/api/ti/backup/download", methods=["GET"])
@require_ti_session
def api_ti_backup_download():
    """Gera snapshot imediato (SQLite .db ou PostgreSQL .json) e faz download em 1 clique (exclusivo Master)."""
    if not session.get("ti_master"):
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "Apenas o Usuário Master pode baixar snapshots completos de backup."
        }), 403
    usuario = session.get("ti_usuario", "TI")
    try:
        info = backup_service.criar_snapshot_backup(prefixo="manual_ti", operador=usuario)
        registrar_auditoria(usuario, f"Gerou e baixou snapshot de backup: {info['arquivo']}", origem="WEB")
        return send_file(
            info["caminho"],
            as_attachment=True,
            download_name=info["arquivo"],
            mimetype="application/octet-stream" if info["formato"] == "sqlite" else "application/json"
        )
    except Exception as exc:
        log.exception("Erro ao gerar download de backup: %s", exc)
        return jsonify({"status": "error", "message": f"Falha ao gerar backup: {exc}"}), 500


@app.route("/api/ti/backup/restore", methods=["POST"])
@require_ti_session
def api_ti_backup_restore():
    """Recebe snapshot (.db ou .json), cria backup prévio de segurança, valida e restaura (exclusivo Master)."""
    if not session.get("ti_master"):
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "Apenas o Usuário Master pode restaurar backups do sistema."
        }), 403
    usuario = session.get("ti_usuario", "TI")
    arquivo = request.files.get("arquivo") or request.files.get("file")
    if not arquivo or not arquivo.filename:
        return jsonify({"status": "error", "message": "Nenhum arquivo de backup enviado."}), 400

    try:
        conteudo = arquivo.read(MAX_BACKUP_UPLOAD_BYTES + 1)
        if len(conteudo) > MAX_BACKUP_UPLOAD_BYTES:
            return jsonify({
                "status": "error",
                "code": 413,
                "message": f"Arquivo de backup excede o limite máximo permitido ({MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024)} MB)."
            }), 413
        resultado = backup_service.restaurar_snapshot_backup(
            conteudo_bytes=conteudo,
            nome_arquivo=arquivo.filename,
            operador=usuario
        )
        return jsonify({
            "status": "sucesso",
            "message": f"Backup '{arquivo.filename}' restaurado com sucesso!",
            "detalhes": resultado
        })
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        log.exception("Erro ao restaurar backup: %s", exc)
        return jsonify({"status": "error", "message": f"Erro ao restaurar backup: {exc}"}), 500


@app.route("/api/ti/backup/agendamento", methods=["POST"])
@require_ti_session
def api_ti_backup_agendamento():
    """Atualiza o horário diário (HH:MM) e status do agendador automático de backups."""
    usuario = session.get("ti_usuario", "TI")
    dados = request.get_json(silent=True) or {}
    horario = str(dados.get("horario") or "03:00").strip()
    ativo = bool(dados.get("ativo", True))

    try:
        status_novo = backup_service.configurar_agendamento_backup(horario=horario, ativo=ativo, operador=usuario)
        return jsonify({
            "status": "sucesso",
            "message": f"Agendamento atualizado ({'ATIVO' if ativo else 'INATIVO'} às {status_novo['horario']}).",
            "backup": status_novo
        })
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        log.exception("Erro ao salvar agendamento de backup: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ti/tablet-token/rotacionar", methods=["POST"])
@require_ti_session
def api_ti_rotacionar_token_tablet():
    """Rotaciona o token de pareamento de tablets (exclusivo Master), invalidando dispositivos antigos."""
    if not session.get("ti_master"):
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "Apenas o Usuário Master pode rotacionar o token de pareamento dos tablets.",
        }), 403
    usuario = str(session.get("ti_usuario") or "Master")
    novo_token = rotacionar_token_pareamento_tablet(operador=usuario)
    return jsonify({
        "status": "sucesso",
        "message": "Token de pareamento rotacionado com sucesso. Reescaneie o QR Code nos tablets autorizados.",
        "url_pareamento": f"{_url_base_tablet()}/parear?token={novo_token}",
    })


@app.route("/api/ti/qrcode.svg", methods=["GET"])
@require_ti_session
def api_ti_qrcode_svg():
    """Gera QR Code vetorial SVG offline apontando para <esquema>://<host>:<port>/parear?token=<token>."""
    token_pareamento = obter_ou_criar_token_pareamento_tablet()
    url_tablet = f"{_url_base_tablet()}/parear?token={token_pareamento}"
    svg = qrcode_offline.gerar_qrcode_svg(url_tablet)
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "no-store"})


# =====================================================================
# BARRAMENTO DE EVENTOS EM TEMPO REAL (SSE — SERVER-SENT EVENTS)
# =====================================================================
@app.route("/api/eventos/stream", methods=["GET"])
def api_eventos_stream():
    """Stream SSE em tempo real para Kanban Desktop e Tablets (zero polling de banco, com limite de conexões)."""
    global _SSE_CONEXOES_ATIVAS

    with _SSE_LOCK:
        if _SSE_CONEXOES_ATIVAS >= MAX_SSE_CONEXOES:
            return jsonify({
                "status": "error",
                "code": 429,
                "message": f"Limite máximo de conexões SSE simultâneas atingido ({MAX_SSE_CONEXOES})."
            }), 429
        _SSE_CONEXOES_ATIVAS += 1

    ultimo_raw = request.args.get("ultimo_id") or request.headers.get("Last-Event-ID")
    try:
        cursor_inicial = int(ultimo_raw) if ultimo_raw is not None else obter_ultimo_evento_id()
    except (ValueError, TypeError):
        cursor_inicial = obter_ultimo_evento_id()

    try:
        keepalive_sec = max(0.2, min(float(request.args.get("keepalive", 25.0)), 60.0))
    except (ValueError, TypeError):
        keepalive_sec = 25.0

    max_events_raw = request.args.get("max_events")
    try:
        max_events = int(max_events_raw) if max_events_raw is not None else None
    except (ValueError, TypeError):
        max_events = None

    @stream_with_context
    def gerar_stream():
        global _SSE_CONEXOES_ATIVAS
        try:
            cursor = cursor_inicial
            enviados = 0
            yield ": connected\n\n"
            while True:
                novo_id, evento = aguardar_evento(cursor, timeout=keepalive_sec)
                if evento is not None:
                    cursor = novo_id
                    payload_json = json.dumps(
                        {"id": evento["id"], "tipo": evento["tipo"], "dados": evento.get("dados", {})},
                        ensure_ascii=False,
                        default=str
                    )
                    yield f"id: {novo_id}\ndata: {payload_json}\n\n"
                    enviados += 1
                    if max_events is not None and enviados >= max_events:
                        break
                else:
                    yield ": keepalive\n\n"
                    if max_events is not None:
                        break
        finally:
            with _SSE_LOCK:
                _SSE_CONEXOES_ATIVAS = max(0, _SSE_CONEXOES_ATIVAS - 1)

    return Response(
        gerar_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
    )


@app.route("/api/eventos/publicar", methods=["POST"])
def api_eventos_publicar_interno():
    """
    Ponte interna para que mutações executadas pelo app Desktop (local ou em estações
    remotas na LAN via X-Internal-Token) disparem eventos SSE em tempo real.
    """
    eh_localhost = request.remote_addr in ("127.0.0.1", "::1")
    token_enviado = (request.headers.get("X-Internal-Token") or "").strip()
    token_esperado = str(INTERNAL_EVENT_TOKEN or "").strip()
    token_valido = bool(token_enviado and token_esperado and hmac.compare_digest(token_enviado, token_esperado))

    if not eh_localhost and not token_valido:
        return jsonify({
            "status": "error",
            "code": 403,
            "message": "Acesso negado: endpoint interno restrito a localhost ou clientes autenticados (X-Internal-Token)."
        }), 403

    dados = request.get_json(silent=True) or {}
    tipo = str(dados.get("tipo") or "").strip()
    if not tipo:
        return jsonify({"status": "error", "message": "Campo 'tipo' é obrigatório."}), 400

    payload_ev = dados.get("dados") if isinstance(dados.get("dados"), dict) else {}
    ev_id = publicar_evento(tipo, payload_ev)
    return jsonify({"status": "sucesso", "id": ev_id, "tipo": tipo})


# =====================================================================
# SINCRONIZAÇÃO SILENCIOSA DE LISTA DE REVOGAÇÃO (REVOGADOS.JSON — 12H)
# =====================================================================
REVOCATION_SYNC_INTERVAL_SEC = 12 * 3600
_REVOCATION_SYNC_INICIADO = False
_REVOCATION_SYNC_LOCK = threading.Lock()
_REVOCATION_STOP_EVENT = threading.Event()


def sincronizar_lista_revogacao_github(
    repo: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 12.0,
) -> Dict[str, Any]:
    """
    Delega a sincronização remota de revogados.json (tag dedicada 'revocation-list',
    asset ID + Accept: application/octet-stream + Bearer token) para core.licensing.sincronizar_revogados_remoto().
    """
    return sincronizar_revogados_remoto(
        repo=repo,
        token=token,
        timeout=timeout,
        salvar_arquivo_local=True,
        origem="WEB",
    )


def iniciar_sincronizador_revogacao() -> None:
    """Inicia thread daemon não-bloqueante que sincroniza revogados.json no startup e a cada 12 horas."""
    global _REVOCATION_SYNC_INICIADO
    with _REVOCATION_SYNC_LOCK:
        if _REVOCATION_SYNC_INICIADO:
            return
        _REVOCATION_SYNC_INICIADO = True

    def _loop_revogacao():
        while not _REVOCATION_STOP_EVENT.is_set():
            try:
                sincronizar_lista_revogacao_github()
            except Exception:
                pass
            if _REVOCATION_STOP_EVENT.wait(REVOCATION_SYNC_INTERVAL_SEC):
                break

    threading.Thread(target=_loop_revogacao, daemon=True, name="RevocationSyncWorker").start()


# =====================================================================
# INICIALIZAÇÃO DO SERVIDOR WEB
# =====================================================================
def iniciar_servidor():
    """Aplica migrações não-destrutivas, inicia agendador de backup e sobe o servidor WSGI Waitress."""
    try:
        resultado_mig = migrations.aplicar_migracoes_automaticas()
        log.info(
            "Migrações verificadas (schema v%s, app v%s, aplicadas: %s)",
            resultado_mig.get("versao_atual"),
            APP_VERSION,
            len(resultado_mig.get("migracoes_aplicadas", [])),
        )
    except Exception as exc:
        log.error("Falha ao aplicar migrações automáticas na inicialização: %s", exc)

    if not FLASK_SECRET_KEY_PERSISTIDA:
        log.warning(
            "AVISO DE SEGURANÇA: FLASK_SECRET_KEY não definida no arquivo .env (%s). "
            "Execute 'python setup_db.py' ou configure uma chave fixa de 64 caracteres para manter sessões "
            "do Portal TI entre reinícios e compartilhar X-Internal-Token com estações PainelKanban.exe.",
            os.path.join(APP_DIR, ".env"),
        )

    backup_service.iniciar_agendador_backup()
    iniciar_sincronizador_revogacao()
    ip_local = obter_ip_local()
    try:
        from waitress import serve as waitress_serve
        modo_wsgi = f"Waitress WSGI (Produção, {WAITRESS_THREADS} threads)"
    except ImportError:
        waitress_serve = None
        modo_wsgi = "Flask Dev Server (Fallback)"

    print("=" * 70)
    print(f"SERVIDOR WEB & API RESTful v{APP_VERSION} — {modo_wsgi}")
    print(f"[*] Acesso Tablet:          http://{ip_local}:{FLASK_PORT}")
    print(f"[*] Portal de TI & Logs:    http://{ip_local}:{FLASK_PORT}/ti")
    print(f"[*] Swagger Docs (OpenAPI): http://{ip_local}:{FLASK_PORT}/api/docs")
    print(f"[*] Loopback Local:         http://127.0.0.1:{FLASK_PORT}")
    print("=" * 70)
    log.info("Iniciando servidor HTTP em %s:%s (%s)", FLASK_HOST, FLASK_PORT, modo_wsgi)

    if waitress_serve is not None and not FLASK_DEBUG:
        waitress_serve(
            app,
            host=FLASK_HOST,
            port=FLASK_PORT,
            threads=WAITRESS_THREADS,
            channel_timeout=120,
        )
    else:
        app.run(host=FLASK_HOST, port=FLASK_PORT, debug=FLASK_DEBUG, use_reloader=False)


if __name__ == "__main__":
    iniciar_servidor()
