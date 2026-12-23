import logging
import os
import sys
import secrets
from typing import Optional
from dotenv import load_dotenv

_cfg_log = logging.getLogger("estoque.config")

# ==========================================
# RESOLUÇÃO DE DIRETÓRIOS (DEV vs PYINSTALLER)
# ==========================================
IS_FROZEN = getattr(sys, "frozen", False)
if IS_FROZEN:
    # Diretório externo persistente ao lado do executável (.env, backups, logs, planilhas)
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    # Diretório somente-leitura empacotado dentro do bundle PyInstaller (templates, static, assets, schema.sql)
    RESOURCE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = APP_DIR

# Alias de retrocompatibilidade apontando para o diretório externo persistente
BASE_DIR = APP_DIR

# Carrega variáveis de ambiente exclusivamente do .env externo (nunca empacotado no .exe)
load_dotenv(os.path.join(APP_DIR, ".env"))

# ==========================================
# CONSTANTES DE AMBIENTE & CONEXÃO
# ==========================================
APP_VERSION = "2.0.0"
_PLACEHOLDER_SECRET = "troque-por-uma-chave-aleatoria-segura-de-64-caracteres"
_PLACEHOLDER_INTERNAL_TOKEN = "troque-por-um-token-interno-aleatorio-de-64-caracteres"

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/estoque_saas")
PASTA_REDE_PADRAO = os.getenv("PASTA_REDE_PADRAO", os.path.join(APP_DIR, "Requisicoes_Exportadas"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5000"))
FLASK_DEBUG = os.getenv("FLASK_DEBUG", "false").strip().lower() in ("true", "1", "yes", "sim")
HTTPS_ENABLED = os.getenv("HTTPS_ENABLED", "false").strip().lower() in ("true", "1", "yes", "sim")
SERVER_HOSTNAME = os.getenv("SERVER_HOSTNAME", "").strip()
WAITRESS_THREADS = max(4, int(os.getenv("WAITRESS_THREADS", "32")))

_raw_secret = os.getenv("FLASK_SECRET_KEY", "").strip()
FLASK_SECRET_KEY_PERSISTIDA = bool(_raw_secret and _raw_secret != _PLACEHOLDER_SECRET)
if FLASK_SECRET_KEY_PERSISTIDA:
    FLASK_SECRET_KEY = _raw_secret
else:
    FLASK_SECRET_KEY = secrets.token_hex(32)
    _cfg_log.warning(
        "FLASK_SECRET_KEY não configurada no arquivo .env (%s). "
        "Usando chave efêmera em memória: sessões do Portal TI expirarão ao reiniciar.",
        os.path.join(APP_DIR, ".env"),
    )

_raw_internal_token = os.getenv("INTERNAL_EVENT_TOKEN", "").strip()
INTERNAL_EVENT_TOKEN_PERSISTIDO = bool(
    _raw_internal_token
    and _raw_internal_token != _PLACEHOLDER_INTERNAL_TOKEN
    and _raw_internal_token != FLASK_SECRET_KEY
)
if INTERNAL_EVENT_TOKEN_PERSISTIDO:
    INTERNAL_EVENT_TOKEN = _raw_internal_token
else:
    INTERNAL_EVENT_TOKEN = secrets.token_hex(32)
    _cfg_log.warning(
        "INTERNAL_EVENT_TOKEN não configurado (ou igual à FLASK_SECRET_KEY) no arquivo .env (%s). "
        "Usando token efêmero separado em memória para X-Internal-Token.",
        os.path.join(APP_DIR, ".env"),
    )

_raw_server_url = os.getenv("SERVER_URL", f"http://127.0.0.1:{FLASK_PORT}").strip().rstrip("/")
# Normaliza 'localhost' para '127.0.0.1' evitando atrasos de resolução IPv6 no Windows
if _raw_server_url.lower().startswith("http://localhost"):
    _raw_server_url = "http://127.0.0.1" + _raw_server_url[len("http://localhost"):]
elif _raw_server_url.lower().startswith("https://localhost"):
    _raw_server_url = "https://127.0.0.1" + _raw_server_url[len("https://localhost"):]
SERVER_URL = _raw_server_url

PASTA_ASSETS = os.path.join(RESOURCE_DIR, "assets")

# ---- Atualizador Automático & Lista de Revogação via GitHub Releases ----
DEFAULT_GITHUB_RELEASE_REPO = "theuss-slv/3d-print-farm-management-system"
REVOCATION_RELEASE_TAG = "revocation-list"
GITHUB_RELEASE_REPO = (os.getenv("GITHUB_RELEASE_REPO") or "").strip() or DEFAULT_GITHUB_RELEASE_REPO
GITHUB_RELEASE_TOKEN = (os.getenv("GITHUB_RELEASE_TOKEN") or "").strip()


def garantir_flask_secret_key_no_env(env_path: Optional[str] = None) -> str:
    """
    Garante que o arquivo .env possua uma FLASK_SECRET_KEY persistente (64 caracteres hex).
    Se o .env não existir e houver .env.example disponível, cria a partir do modelo.
    Preserva integralmente todas as demais variáveis (ex: DATABASE_URL, GEMINI_API_KEY).
    """
    caminho_env = env_path or os.path.join(APP_DIR, ".env")
    if not os.path.exists(caminho_env):
        for base_cand in (APP_DIR, RESOURCE_DIR):
            exemplo = os.path.join(base_cand, ".env.example")
            if os.path.isfile(exemplo):
                with open(exemplo, "r", encoding="utf-8") as f_ex:
                    conteudo_base = f_ex.read()
                with open(caminho_env, "w", encoding="utf-8") as f_out:
                    f_out.write(conteudo_base)
                break
        if not os.path.exists(caminho_env):
            with open(caminho_env, "w", encoding="utf-8") as f_out:
                f_out.write("")

    with open(caminho_env, "r", encoding="utf-8") as f:
        linhas = f.read().splitlines()

    encontrada_idx = -1
    valor_atual = ""
    for idx, linha in enumerate(linhas):
        stripped = linha.strip()
        if stripped.startswith("FLASK_SECRET_KEY="):
            encontrada_idx = idx
            valor_atual = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            break

    if valor_atual and valor_atual != _PLACEHOLDER_SECRET:
        return valor_atual

    nova_chave = secrets.token_hex(32)
    nova_linha = f"FLASK_SECRET_KEY={nova_chave}"
    if encontrada_idx >= 0:
        linhas[encontrada_idx] = nova_linha
    else:
        if linhas and linhas[-1].strip() != "":
            linhas.append("")
        linhas.append("# Chave secreta persistente gerada automaticamente")
        linhas.append(nova_linha)

    with open(caminho_env, "w", encoding="utf-8") as f:
        f.write("\n".join(linhas) + "\n")

    os.environ["FLASK_SECRET_KEY"] = nova_chave
    return nova_chave


def garantir_internal_event_token_no_env(env_path: Optional[str] = None) -> str:
    """
    Garante que o arquivo .env possua um INTERNAL_EVENT_TOKEN persistente (64 caracteres hex),
    estritamente separado da FLASK_SECRET_KEY, usado em X-Internal-Token para eventos SSE.
    """
    caminho_env = env_path or os.path.join(APP_DIR, ".env")
    if not os.path.exists(caminho_env):
        with open(caminho_env, "w", encoding="utf-8") as f_out:
            f_out.write("")

    with open(caminho_env, "r", encoding="utf-8") as f:
        linhas = f.read().splitlines()

    encontrada_idx = -1
    valor_atual = ""
    flask_secret_atual = ""
    for idx, linha in enumerate(linhas):
        stripped = linha.strip()
        if stripped.startswith("INTERNAL_EVENT_TOKEN="):
            encontrada_idx = idx
            valor_atual = stripped.split("=", 1)[1].strip().strip('"').strip("'")
        elif stripped.startswith("FLASK_SECRET_KEY="):
            flask_secret_atual = stripped.split("=", 1)[1].strip().strip('"').strip("'")

    if (
        valor_atual
        and valor_atual != _PLACEHOLDER_INTERNAL_TOKEN
        and valor_atual != flask_secret_atual
    ):
        return valor_atual

    novo_token = secrets.token_hex(32)
    nova_linha = f"INTERNAL_EVENT_TOKEN={novo_token}"
    if encontrada_idx >= 0:
        linhas[encontrada_idx] = nova_linha
    else:
        if linhas and linhas[-1].strip() != "":
            linhas.append("")
        linhas.append("# Token interno dedicado para eventos SSE (separado da FLASK_SECRET_KEY)")
        linhas.append(nova_linha)

    with open(caminho_env, "w", encoding="utf-8") as f:
        f.write("\n".join(linhas) + "\n")

    os.environ["INTERNAL_EVENT_TOKEN"] = novo_token
    return novo_token

# ==========================================
# METADADOS CORPORATIVOS — MAANCORE
# ==========================================
COMPANY_NAME = "Maancore"
BRAND_DISPLAY = "maancore"
BRAND_SLOGAN = "O núcleo por trás do seu software."
APP_NAME = os.getenv("APP_NAME", "Sistema 3D Print Farm")
APP_COPYRIGHT = "Copyright (c) 2026 Maancore. Todos os direitos reservados."

# ---- Configurações Gemini AI ----
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_API_KEY_ENV = "GEMINI_API_KEY"

# ---- Paleta Original do Produto: Fundo Claro + Verde Esmeralda Petróleo & Laranja ----
COR_PRIMARIA, COR_PRIMARIA_HOVER = "#0F766E", "#115E59"   # Verde Esmeralda Petróleo (headers, estrutura, ações primárias)
COR_DESTAQUE, COR_DESTAQUE_HOVER = "#EA580C", "#C2410C"   # Laranja Vibrante (CTAs, aba ativa, badges e realces)
COR_FUNDO = "#F4F7F6"                                     # Fundo claro geral (off-white com leve matiz esmeralda)
COR_SUPERFICIE = "#FFFFFF"                                # Cartões, painéis elevados e conteúdo da aba ativa
COR_SUPERFICIE_2 = "#E8EFEA"                              # Campos de input, abas inativas e linhas alternadas
COR_BORDA = "#CBD5E1"                                     # Bordas e divisórias nítidas
COR_TEXTO = "#0F172A"                                     # Texto principal escuro (alto contraste)
COR_TEXTO_SUAVE = "#475569"                               # Texto secundário / rótulos

COR_PERIGO, COR_PERIGO_HOVER = "#DC2626", "#B91C1C"       # Vermelho crítico
COR_SUCESSO, COR_SUCESSO_HOVER = "#059669", "#047857"     # Verde esmeralda confirmação
COR_ALERTA, COR_ALERTA_HOVER = "#D97706", "#B45309"       # Âmbar aviso

# ---- Segurança e Criptografia ----
SENHAS_PADRAO_INSEGURAS = {"admin123", "senha123"}
TAMANHO_MIN_SENHA = 8
ITERACOES_HASH = 260_000
