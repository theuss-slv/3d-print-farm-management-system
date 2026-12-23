"""
Assistente Visual de Implantação e Configuração de Servidor (installer_wizard.py)
Compilado como AssistenteInstalacao.exe (--onefile --noconsole --uac-admin)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Elimina qualquer edição manual de .env, pgAdmin ou Firewall do Windows na máquina cliente:
- Etapa 1: Papel desta Máquina (Servidor Principal vs Estação de Bancada Kanban)
- Etapa 2: Banco de Dados PostgreSQL (auto-detecção porta 5432, criação automática do banco
           via psycopg2 e instalação silenciosa EDB Windows x64 quando ausente)
- Etapa 3: Configuração Automática (.env com FLASK_SECRET_KEY segura preservada, regra
           Firewall porta 5000, atalho Desktop, auto-start Windows, inicialização do
           ServidorEstoque.exe + healthcheck e QR Code escaneável para tablets)
"""

import ctypes
import glob
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import winreg  # type: ignore
except ImportError:
    winreg = None  # type: ignore

# =====================================================================
# RESOLUÇÃO DE DIRETÓRIOS (DEV vs PYINSTALLER --onefile)
# =====================================================================
IS_FROZEN = getattr(sys, "frozen", False)
if IS_FROZEN:
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RESOURCE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = APP_DIR

# =====================================================================
# PALETA ORIGINAL DO PRODUTO (PETROL EMERALD #0F766E & ORANGE #EA580C)
# =====================================================================
BRAND_DISPLAY = "maancore"
BRAND_SLOGAN = "O núcleo por trás do seu software."

COR_PRIMARIA = "#0F766E"
COR_PRIMARIA_HOVER = "#115E59"
COR_DESTAQUE = "#EA580C"
COR_DESTAQUE_HOVER = "#C2410C"
COR_FUNDO = "#F4F7F6"
COR_SUPERFICIE = "#FFFFFF"
COR_SUPERFICIE_2 = "#E8EFEA"
COR_BORDA = "#CBD5E1"
COR_TEXTO = "#0F172A"
COR_TEXTO_SUAVE = "#475569"
COR_SUCESSO = "#059669"
COR_PERIGO = "#DC2626"
COR_ALERTA = "#D97706"

PLACEHOLDER_SECRET = "troque-por-uma-chave-aleatoria-segura-de-64-caracteres"
FIREWALL_RULE_NAME = "Sistema Estoque 3D (Porta 5000)"
AUTOSTART_REG_NAME = "SistemaEstoque3D_Servidor"
EDB_POSTGRES_DOWNLOAD_URL = os.getenv(
    "EDB_POSTGRES_DOWNLOAD_URL",
    "https://get.enterprisedb.com/postgresql/postgresql-16.6-1-windows-x64.exe",
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0


# =====================================================================
# FUNÇÕES AUXILIARES PURAS (TESTÁVEIS SEM INTERFACE GRÁFICA)
# =====================================================================

def eh_administrador_windows() -> bool:
    """Retorna True se o processo estiver elevado como Administrador no Windows (ou em sistemas POSIX)."""
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def detectar_ip_lan() -> str:
    """
    Detecta o endereço IPv4 local da máquina na rede LAN sem exigir internet ativa.
    Usa socket UDP (não envia pacotes) com fallback seguro para hostname e 127.0.0.1.
    """
    candidatos_destino = [("10.255.255.255", 1), ("192.168.1.1", 80), ("8.8.8.8", 80)]
    for destino in candidatos_destino:
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect(destino)
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                return ip
        except Exception:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

    try:
        ip_host = socket.gethostbyname(socket.gethostname())
        if ip_host and not ip_host.startswith("127.") and ip_host != "0.0.0.0":
            return ip_host
    except Exception:
        pass

    return "127.0.0.1"


def verificar_porta_tcp(host: str = "127.0.0.1", porta: int = 5432, timeout: float = 1.2) -> bool:
    """Verifica rapidamente se há serviço escutando na porta TCP informada."""
    try:
        with socket.create_connection((host, int(porta)), timeout=timeout):
            return True
    except Exception:
        return False


def normalizar_server_url(raw_url: str, porta_padrao: int = 5000) -> str:
    """
    Normaliza entradas como '192.168.1.50', '192.168.1.50:5000', 'http://localhost:5000/'
    para uma URL limpa sem barra final (ex: 'http://192.168.1.50:5000').
    """
    url = (raw_url or "").strip()
    if not url:
        return f"http://127.0.0.1:{porta_padrao}"

    if "://" not in url:
        url = f"http://{url}"

    parsed = urllib.parse.urlparse(url)
    esquema = parsed.scheme.lower() if parsed.scheme else "http"
    host = parsed.hostname or "127.0.0.1"
    if host.lower() == "localhost":
        host = "127.0.0.1"
    porta = parsed.port or porta_padrao
    caminho = (parsed.path or "").rstrip("/")
    return f"{esquema}://{host}:{porta}{caminho}"


def testar_saude_servidor(server_url: str, timeout: float = 4.0) -> Tuple[bool, str, Dict[str, Any]]:
    """Executa GET <server_url>/api/v1/health e valida resposta HTTP 200."""
    base = normalizar_server_url(server_url)
    endpoint = f"{base}/api/v1/health"
    req = urllib.request.Request(endpoint, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", resp.getcode())
            raw_body = resp.read().decode("utf-8", errors="replace")
            dados: Dict[str, Any] = {}
            try:
                dados = json.loads(raw_body) if raw_body else {}
            except Exception:
                dados = {"raw": raw_body}
            if status == 200:
                versao = dados.get("versao") or dados.get("version") or ""
                extra = f" (v{versao})" if versao else ""
                return True, f"Servidor online em {endpoint}{extra}", dados
            return False, f"Servidor respondeu HTTP {status} em {endpoint}", dados
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code} ao consultar {endpoint}: {e.reason}", {}
    except Exception as e:
        return False, f"Não foi possível conectar em {endpoint}: {e}", {}


def montar_database_url(
    usuario: str,
    senha: str,
    host: str = "127.0.0.1",
    porta: int = 5432,
    nome_banco: str = "estoque_3d",
) -> str:
    """Constrói string SQLAlchemy PostgreSQL com codificação segura de credenciais."""
    u = urllib.parse.quote_plus((usuario or "postgres").strip())
    s = urllib.parse.quote_plus(senha or "")
    h = (host or "127.0.0.1").strip()
    if h.lower() == "localhost":
        h = "127.0.0.1"
    b = (nome_banco or "estoque_3d").strip()
    return f"postgresql+psycopg2://{u}:{s}@{h}:{int(porta)}/{b}"


def ler_valor_env(env_path: str, chave: str) -> str:
    """Lê o valor de uma variável específica de um arquivo .env existente."""
    if not env_path or not os.path.isfile(env_path):
        return ""
    alvo = f"{chave}="
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for linha in f:
                s = linha.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith(alvo):
                    val = s.split("=", 1)[1].strip().strip('"').strip("'")
                    return val
    except Exception:
        return ""
    return ""


def _obter_secret_existente(caminhos: List[str]) -> str:
    for caminho in caminhos:
        val = ler_valor_env(caminho, "FLASK_SECRET_KEY")
        if val and val != PLACEHOLDER_SECRET and len(val) >= 32:
            return val
    return ""


def _obter_internal_token_existente(caminhos: List[str], secret_proibido: str = "") -> str:
    placeholder_tok = "troque-por-um-token-interno-aleatorio-de-64-caracteres"
    for caminho in caminhos:
        val = ler_valor_env(caminho, "INTERNAL_EVENT_TOKEN")
        if val and val != placeholder_tok and val != secret_proibido and len(val) >= 32:
            return val
    return ""


def renderizar_conteudo_env(
    database_url: str,
    server_url: str,
    flask_secret_key: str = "",
    gemini_api_key: str = "",
    flask_port: int = 5000,
    waitress_threads: int = 32,
    pasta_rede: str = "./Requisicoes_Exportadas",
    internal_event_token: str = "",
    incluir_flask_secret: bool = True,
    https_enabled: bool = False,
    server_hostname: str = "",
) -> str:
    """Renderiza conteúdo limpo e padronizado de arquivo .env."""
    linhas = [
        "# =====================================================================",
        "# Configurações de Ambiente — 3D Print Farm SaaS",
        "# Gerado automaticamente pelo AssistenteInstalacao.exe",
        "# =====================================================================",
        "",
        f"DATABASE_URL={database_url}",
        f"PASTA_REDE_PADRAO={pasta_rede}",
        f"GEMINI_API_KEY={(gemini_api_key or '').strip()}",
        "",
        "FLASK_HOST=0.0.0.0",
        f"FLASK_PORT={int(flask_port)}",
        "FLASK_DEBUG=false",
        f"HTTPS_ENABLED={'true' if https_enabled else 'false'}",
        f"SERVER_HOSTNAME={(server_hostname or '').strip()}",
        f"WAITRESS_THREADS={max(4, int(waitress_threads))}",
        "",
        f"SERVER_URL={normalizar_server_url(server_url, porta_padrao=int(flask_port))}",
    ]
    if incluir_flask_secret and flask_secret_key:
        linhas.append(f"FLASK_SECRET_KEY={flask_secret_key}")
    if internal_event_token:
        linhas.append(f"INTERNAL_EVENT_TOKEN={internal_event_token}")
    linhas.append("")
    return "\n".join(linhas)


def gerar_arquivos_env(
    base_dir: str,
    papel: str,
    database_url: str = "",
    server_url: str = "http://127.0.0.1:5000",
    gemini_api_key: str = "",
    flask_port: int = 5000,
    waitress_threads: int = 32,
    flask_secret_key: Optional[str] = None,
    internal_event_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Gera arquivos .env limpos para a implantação preservando FLASK_SECRET_KEY e INTERNAL_EVENT_TOKEN.
    - papel == 'servidor': grava ServidorEstoque/.env (com FLASK_SECRET_KEY + INTERNAL_EVENT_TOKEN)
      e PainelKanban/.env (apenas INTERNAL_EVENT_TOKEN, sem distribuir FLASK_SECRET_KEY).
    - papel == 'estacao':  grava PainelKanban/.env apontando para o IP LAN do servidor
      (apenas INTERNAL_EVENT_TOKEN, nunca FLASK_SECRET_KEY).
    """
    papel_norm = (papel or "servidor").strip().lower()
    if papel_norm not in ("servidor", "estacao"):
        raise ValueError(f"Papel inválido: {papel!r}. Use 'servidor' ou 'estacao'.")

    env_servidor = os.path.join(base_dir, "ServidorEstoque", ".env")
    env_kanban = os.path.join(base_dir, "PainelKanban", ".env")
    env_raiz = os.path.join(base_dir, ".env")

    chave_preservada = False
    if flask_secret_key and flask_secret_key.strip() and flask_secret_key.strip() != PLACEHOLDER_SECRET:
        secret_final = flask_secret_key.strip()
    else:
        existente = _obter_secret_existente([env_servidor, env_raiz])
        if existente:
            secret_final = existente
            chave_preservada = True
        else:
            secret_final = secrets.token_hex(32)

    token_preservado = False
    if internal_event_token and internal_event_token.strip() and internal_event_token.strip() != secret_final:
        token_final = internal_event_token.strip()
    else:
        tok_existente = _obter_internal_token_existente([env_servidor, env_kanban, env_raiz], secret_proibido=secret_final)
        if tok_existente:
            token_final = tok_existente
            token_preservado = True
        else:
            token_final = secrets.token_hex(32)

    db_final = (database_url or "").strip()
    if not db_final:
        db_final = (
            ler_valor_env(env_servidor, "DATABASE_URL")
            or ler_valor_env(env_kanban, "DATABASE_URL")
            or ler_valor_env(env_raiz, "DATABASE_URL")
            or "postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/estoque_3d"
        )

    url_final = (
        f"http://127.0.0.1:{int(flask_port)}"
        if papel_norm == "servidor"
        else normalizar_server_url(server_url, porta_padrao=int(flask_port))
    )

    conteudo_servidor = renderizar_conteudo_env(
        database_url=db_final,
        server_url=url_final,
        flask_secret_key=secret_final,
        gemini_api_key=gemini_api_key,
        flask_port=flask_port,
        waitress_threads=waitress_threads,
        internal_event_token=token_final,
        incluir_flask_secret=True,
    )
    conteudo_estacao = renderizar_conteudo_env(
        database_url=db_final,
        server_url=url_final,
        flask_secret_key="",
        gemini_api_key=gemini_api_key,
        flask_port=flask_port,
        waitress_threads=waitress_threads,
        internal_event_token=token_final,
        incluir_flask_secret=False,
    )

    escritos: List[str] = []
    if papel_norm == "servidor":
        os.makedirs(os.path.dirname(env_servidor), exist_ok=True)
        with open(env_servidor, "w", encoding="utf-8") as f:
            f.write(conteudo_servidor)
        escritos.append(env_servidor)

    os.makedirs(os.path.dirname(env_kanban), exist_ok=True)
    with open(env_kanban, "w", encoding="utf-8") as f:
        f.write(conteudo_estacao)
    escritos.append(env_kanban)

    return {
        "papel": papel_norm,
        "secret_key": secret_final if papel_norm == "servidor" else "",
        "secret_preservada": chave_preservada,
        "internal_event_token": token_final,
        "internal_token_preservado": token_preservado,
        "server_url": url_final,
        "database_url": db_final,
        "arquivos_escritos": escritos,
    }


def testar_e_criar_banco_postgresql(
    usuario: str,
    senha: str,
    porta: int = 5432,
    nome_banco: str = "estoque_3d",
    host: str = "127.0.0.1",
) -> Tuple[bool, str]:
    """
    Conecta ao banco de manutenção 'postgres' via psycopg2, cria o banco <nome_banco>
    caso não exista e valida a conexão direta no banco criado.
    """
    nome_limpo = (nome_banco or "").strip()
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", nome_limpo):
        return (
            False,
            "Nome do banco inválido. Use apenas letras, números e underscore (ex: estoque_3d).",
        )

    try:
        import psycopg2
        from psycopg2 import sql
    except ImportError as e:
        return False, f"Driver psycopg2 não disponível: {e}"

    criado_agora = False
    conn_maint = None
    try:
        conn_maint = psycopg2.connect(
            host=host,
            port=int(porta),
            dbname="postgres",
            user=(usuario or "postgres").strip(),
            password=senha,
            connect_timeout=5,
        )
        conn_maint.autocommit = True
        with conn_maint.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (nome_limpo,))
            existe = cur.fetchone() is not None
            if not existe:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(nome_limpo)))
                criado_agora = True
    except Exception as e:
        return False, f"Falha ao conectar/criar banco no PostgreSQL ({host}:{porta}): {e}"
    finally:
        if conn_maint is not None:
            try:
                conn_maint.close()
            except Exception:
                pass

    conn_alvo = None
    try:
        conn_alvo = psycopg2.connect(
            host=host,
            port=int(porta),
            dbname=nome_limpo,
            user=(usuario or "postgres").strip(),
            password=senha,
            connect_timeout=5,
        )
        with conn_alvo.cursor() as cur:
            cur.execute("SELECT current_database(), version()")
            db_ok, ver = cur.fetchone()
        acao = "criado e verificado" if criado_agora else "localizado e verificado"
        ver_curta = str(ver).split(",")[0] if ver else "PostgreSQL"
        return True, f"Banco '{db_ok}' {acao} com sucesso! ({ver_curta})"
    except Exception as e:
        return False, f"Banco criado, mas erro ao validar conexão em '{nome_limpo}': {e}"
    finally:
        if conn_alvo is not None:
            try:
                conn_alvo.close()
            except Exception:
                pass


def localizar_instalador_postgresql(base_dir: Optional[str] = None) -> Optional[str]:
    """Procura por um instalador local postgresql-*-windows-x64.exe."""
    raiz = base_dir or APP_DIR
    pastas = [
        raiz,
        os.path.join(raiz, "instaladores"),
        os.path.join(raiz, "installers"),
        os.path.dirname(raiz),
        os.getcwd(),
        os.path.join(os.path.expanduser("~"), "Downloads"),
    ]
    padroes = ["postgresql-*-windows-x64.exe", "postgresql*windows*x64*.exe"]
    for pasta in pastas:
        if not pasta or not os.path.isdir(pasta):
            continue
        for padrao in padroes:
            encontrados = sorted(glob.glob(os.path.join(pasta, padrao)), reverse=True)
            for arq in encontrados:
                if os.path.isfile(arq) and os.path.getsize(arq) > 10 * 1024 * 1024:
                    return arq
    return None


def instalar_postgresql_silencioso(
    senha_superusuario: str,
    porta: int = 5432,
    base_dir: Optional[str] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    Localiza um instalador local postgresql-*-windows-x64.exe ou baixa o instalador
    oficial da EDB (se online) e executa instalação silenciosa na porta configurada.
    """
    if os.name != "nt":
        return False, "Instalação automática do PostgreSQL suportada apenas no Windows."

    if not senha_superusuario or len(senha_superusuario) < 4:
        return False, "Informe uma senha com pelo menos 4 caracteres para o superusuário 'postgres'."

    def _log(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    instalador = localizar_instalador_postgresql(base_dir=base_dir)
    temp_baixado = None

    if instalador:
        _log(f"Instalador local encontrado: {os.path.basename(instalador)}")
    else:
        _log("Instalador local não encontrado. Baixando PostgreSQL oficial (EDB Windows x64)...")
        try:
            temp_dir = tempfile.mkdtemp(prefix="pg_edb_setup_")
            temp_baixado = os.path.join(temp_dir, "postgresql-16-windows-x64.exe")
            req = urllib.request.Request(
                EDB_POSTGRES_DOWNLOAD_URL,
                headers={"User-Agent": "SistemaEstoque3D-Installer/2.0"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp, open(temp_baixado, "wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                baixado = 0
                ultimo_pct = -1
                while True:
                    bloco = resp.read(256 * 1024)
                    if not bloco:
                        break
                    out.write(bloco)
                    baixado += len(bloco)
                    if total > 0:
                        pct = int((baixado * 100) / total)
                        if pct >= ultimo_pct + 5:
                            ultimo_pct = pct
                            mb_b = baixado / (1024 * 1024)
                            mb_t = total / (1024 * 1024)
                            _log(f"Baixando PostgreSQL EDB: {pct}% ({mb_b:.1f} / {mb_t:.1f} MB)...")
            instalador = temp_baixado
            _log("Download concluído. Iniciando instalação silenciosa...")
        except Exception as e:
            return (
                False,
                "Não foi possível baixar o instalador do PostgreSQL automaticamente "
                f"({e}). Coloque 'postgresql-*-windows-x64.exe' ao lado do AssistenteInstalacao.exe e tente novamente.",
            )

    cmd = [
        instalador,
        "--mode",
        "unattended",
        "--unattendedmodeui",
        "minimal",
        "--superpassword",
        senha_superusuario,
        "--serverport",
        str(int(porta)),
    ]
    try:
        _log("Executando instalador silencioso do PostgreSQL (pode levar 2 a 4 minutos)...")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if res.returncode != 0:
            detalhe = (res.stderr or res.stdout or "").strip()[:240]
            return False, f"Instalador PostgreSQL retornou código {res.returncode}. {detalhe}"

        _log("Aguardando serviço PostgreSQL iniciar na porta configurada...")
        for _ in range(15):
            if verificar_porta_tcp("127.0.0.1", int(porta), timeout=1.0):
                return True, f"PostgreSQL instalado e ativo na porta {porta}!"
            time.sleep(1.5)
        return False, f"Instalação concluída, mas a porta {porta} ainda não respondeu. Verifique o serviço Windows."
    except Exception as e:
        return False, f"Erro durante a instalação do PostgreSQL: {e}"
    finally:
        if temp_baixado and os.path.exists(temp_baixado):
            try:
                shutil.rmtree(os.path.dirname(temp_baixado), ignore_errors=True)
            except Exception:
                pass


def configurar_firewall_windows(
    porta: int = 5000,
    nome_regra: str = FIREWALL_RULE_NAME,
) -> Tuple[bool, str]:
    """Adiciona regra de entrada no Firewall do Windows para a porta do servidor."""
    if os.name != "nt":
        return True, "Regra de Firewall do Windows ignorada (sistema não-Windows)."

    # Remove regra anterior com mesmo nome para evitar duplicatas
    subprocess.run(
        ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={nome_regra}"],
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
    )

    cmd = [
        "netsh",
        "advfirewall",
        "firewall",
        "add",
        "rule",
        f"name={nome_regra}",
        "dir=in",
        "action=allow",
        "protocol=TCP",
        f"localport={int(porta)}",
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=20,
        )
        if res.returncode == 0:
            return True, f"Regra de Firewall '{nome_regra}' (TCP {porta}) criada com sucesso."
        err = (res.stderr or res.stdout or "").strip()
        return False, f"Falha ao criar regra no Firewall (execute como Administrador): {err}"
    except Exception as e:
        return False, f"Erro ao executar netsh advfirewall: {e}"


def _resolver_icone_app(base_dir: str) -> Optional[str]:
    candidatos = [
        os.path.join(base_dir, "assets", "app.ico"),
        os.path.join(base_dir, "PainelKanban", "_internal", "assets", "app.ico"),
        os.path.join(base_dir, "ServidorEstoque", "_internal", "assets", "app.ico"),
        os.path.join(RESOURCE_DIR, "assets", "app.ico"),
    ]
    for c in candidatos:
        if os.path.isfile(c):
            return c
    return None


def _criar_atalho_lnk_windows(
    caminho_lnk: str,
    alvo: str,
    diretorio_trabalho: str,
    descricao: str,
    icone_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Cria atalho .lnk do Windows usando WScript.Shell via PowerShell (sem pywin32)."""
    if os.name != "nt":
        return True, "Atalho .lnk ignorado fora do Windows."

    def _esc(val: str) -> str:
        return val.replace("'", "''")

    linhas_ps = [
        "$WshShell = New-Object -ComObject WScript.Shell",
        f"$Shortcut = $WshShell.CreateShortcut('{_esc(caminho_lnk)}')",
        f"$Shortcut.TargetPath = '{_esc(alvo)}'",
        f"$Shortcut.WorkingDirectory = '{_esc(diretorio_trabalho)}'",
        f"$Shortcut.Description = '{_esc(descricao)}'",
    ]
    if icone_path and os.path.isfile(icone_path):
        linhas_ps.append(f"$Shortcut.IconLocation = '{_esc(icone_path)}'")
    linhas_ps.append("$Shortcut.Save()")

    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "; ".join(linhas_ps)],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=20,
        )
        if res.returncode == 0 and os.path.isfile(caminho_lnk):
            return True, f"Atalho criado em {caminho_lnk}"
        return False, f"Não foi possível criar atalho: {(res.stderr or res.stdout).strip()}"
    except Exception as e:
        return False, f"Erro ao criar atalho: {e}"


def criar_atalho_area_de_trabalho(
    base_dir: str,
    nome_atalho: str = "Painel Kanban 3D",
) -> Tuple[bool, str]:
    """Cria atalho na Área de Trabalho do Windows para PainelKanban.exe."""
    if os.name != "nt":
        return True, "Criação de atalho ignorada fora do Windows."

    alvo = os.path.join(base_dir, "PainelKanban", "PainelKanban.exe")
    if not os.path.isfile(alvo):
        return False, f"Executável não encontrado para criar atalho: {alvo}"

    try:
        res_desk = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
        )
        desktop_dir = (res_desk.stdout or "").strip()
    except Exception:
        desktop_dir = ""

    if not desktop_dir or not os.path.isdir(desktop_dir):
        desktop_dir = os.path.join(os.path.expanduser("~"), "Desktop")

    os.makedirs(desktop_dir, exist_ok=True)
    caminho_lnk = os.path.join(desktop_dir, f"{nome_atalho}.lnk")
    icone = _resolver_icone_app(base_dir)
    return _criar_atalho_lnk_windows(
        caminho_lnk=caminho_lnk,
        alvo=alvo,
        diretorio_trabalho=os.path.dirname(alvo),
        descricao="Painel Kanban Desktop — Sistema 3D Print Farm",
        icone_path=icone,
    )


def configurar_autostart_servidor(
    base_dir: str,
    habilitar: bool = True,
) -> Tuple[bool, str]:
    """Configura ou remove o início automático de ServidorEstoque.exe no login do Windows."""
    if os.name != "nt":
        return True, "Inicialização automática ignorada fora do Windows."

    servidor_exe = os.path.join(base_dir, "ServidorEstoque", "ServidorEstoque.exe")
    if habilitar and not os.path.isfile(servidor_exe):
        return False, f"ServidorEstoque.exe não encontrado em {servidor_exe}."

    if winreg is not None:
        chave_run = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, chave_run, 0, winreg.KEY_SET_VALUE) as key:
                if habilitar:
                    winreg.SetValueEx(key, AUTOSTART_REG_NAME, 0, winreg.REG_SZ, f'"{servidor_exe}"')
                    return True, "Auto-inicialização do ServidorEstoque.exe registrada no login do Windows."
                try:
                    winreg.DeleteValue(key, AUTOSTART_REG_NAME)
                except FileNotFoundError:
                    pass
                return True, "Auto-inicialização do ServidorEstoque.exe desativada."
        except Exception:
            pass

    # Fallback para pasta Inicializar (Startup)
    startup_dir = os.path.join(
        os.environ.get("APPDATA", ""),
        "Microsoft",
        "Windows",
        "Start Menu",
        "Programs",
        "Startup",
    )
    lnk_startup = os.path.join(startup_dir, "ServidorEstoque3D.lnk")
    if habilitar:
        os.makedirs(startup_dir, exist_ok=True)
        return _criar_atalho_lnk_windows(
            caminho_lnk=lnk_startup,
            alvo=servidor_exe,
            diretorio_trabalho=os.path.dirname(servidor_exe),
            descricao="Servidor Central — Sistema 3D Print Farm",
            icone_path=_resolver_icone_app(base_dir),
        )
    if os.path.exists(lnk_startup):
        try:
            os.remove(lnk_startup)
        except Exception:
            pass
    return True, "Auto-inicialização desativada."


def iniciar_servidor_e_aguardar(
    base_dir: str,
    porta: int = 5000,
    timeout_seg: int = 25,
) -> Tuple[bool, str]:
    """
    Inicia ServidorEstoque.exe em processo desacoplado e aguarda http://127.0.0.1:<porta>/api/v1/health
    responder HTTP 200 OK.
    """
    url_local = f"http://127.0.0.1:{int(porta)}"
    ok_ja, msg_ja, _ = testar_saude_servidor(url_local, timeout=2.0)
    if ok_ja:
        return True, f"Servidor já estava em execução. {msg_ja}"

    servidor_exe = os.path.join(base_dir, "ServidorEstoque", "ServidorEstoque.exe")
    if not os.path.isfile(servidor_exe):
        return False, f"ServidorEstoque.exe não encontrado em {servidor_exe}."

    try:
        kwargs: Dict[str, Any] = {
            "cwd": os.path.dirname(servidor_exe),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        subprocess.Popen([servidor_exe], **kwargs)
    except Exception as e:
        return False, f"Falha ao iniciar ServidorEstoque.exe: {e}"

    limite = time.monotonic() + max(5, int(timeout_seg))
    ultimo_erro = "Aguardando inicialização..."
    while time.monotonic() < limite:
        ok, msg, _ = testar_saude_servidor(url_local, timeout=2.0)
        if ok:
            return True, msg
        ultimo_erro = msg
        time.sleep(0.8)

    return False, f"Servidor iniciado, mas /api/v1/health não respondeu em {timeout_seg}s ({ultimo_erro})."


def gerar_imagem_qrcode_pil(url: str, tamanho_px: int = 210):
    """Gera uma imagem PIL.Image RGB contendo o QR Code escaneável da URL fornecida."""
    from PIL import Image

    try:
        import qrcode  # type: ignore

        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=3,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF").convert("RGB")
        return img.resize((tamanho_px, tamanho_px), Image.NEAREST)
    except ImportError:
        # Fallback offline em Python puro caso o pacote qrcode não esteja disponível
        from qrcode_offline import gerar_matriz_qrcode

        matriz = gerar_matriz_qrcode(url)
        borda = 3
        n = len(matriz)
        dim = n + 2 * borda
        img = Image.new("RGB", (dim, dim), "#FFFFFF")
        px = img.load()
        cor_escura = (15, 23, 42)
        for r, linha in enumerate(matriz):
            for c, val in enumerate(linha):
                if val:
                    px[c + borda, r + borda] = cor_escura
        return img.resize((tamanho_px, tamanho_px), Image.NEAREST)


# =====================================================================
# INTERFACE VISUAL CUSTOMTKINTER (WIZARD 3 ETAPAS)
# =====================================================================

def iniciar_wizard_gui(base_dir: Optional[str] = None) -> None:
    import customtkinter as ctk
    from tkinter import messagebox

    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("green")

    raiz_instalacao = base_dir or APP_DIR

    class AssistenteInstalacaoApp(ctk.CTk):
        def __init__(self) -> None:
            super().__init__()
            self.title("Assistente de Implantação — Sistema 3D Print Farm")
            self.geometry("880x700")
            self.minsize(820, 650)
            self.configure(fg_color=COR_FUNDO)

            icone = _resolver_icone_app(raiz_instalacao)
            if icone:
                try:
                    self.iconbitmap(icone)
                except Exception:
                    pass

            # Estado compartilhado entre etapas
            self.etapa_atual = 1
            self.var_papel = ctk.StringVar(value="servidor")
            self.var_server_lan = ctk.StringVar(value=f"http://{detectar_ip_lan()}:5000")
            self.var_pg_user = ctk.StringVar(value="postgres")
            self.var_pg_pass = ctk.StringVar(value="")
            self.var_pg_port = ctk.StringVar(value="5432")
            self.var_pg_db = ctk.StringVar(value="estoque_3d")
            self.var_mostrar_senha = ctk.BooleanVar(value=False)
            self.var_gemini_key = ctk.StringVar(value="")
            self.var_autostart = ctk.BooleanVar(value=True)
            self.var_atalho = ctk.BooleanVar(value=True)

            self.pg_detectado = False
            self.banco_validado = False
            self.instalacao_em_andamento = False
            self.instalacao_concluida = False
            self._qr_ctk_image = None
            self._ultimo_url_rede = ""

            self._construir_estrutura()
            self._renderizar_etapa(1)
            self._centralizar_janela()

        def _centralizar_janela(self) -> None:
            self.update_idletasks()
            w = self.winfo_width()
            h = self.winfo_height()
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 2)
            self.geometry(f"{w}x{h}+{x}+{y}")

        def _construir_estrutura(self) -> None:
            # ---- Cabeçalho Original Petrol Emerald ----
            self.header = ctk.CTkFrame(self, fg_color=COR_PRIMARIA, corner_radius=0, height=92)
            self.header.pack(fill="x", side="top")
            self.header.pack_propagate(False)

            hdr_inner = ctk.CTkFrame(self.header, fg_color="transparent")
            hdr_inner.pack(fill="both", expand=True, padx=26, pady=14)

            hdr_left = ctk.CTkFrame(hdr_inner, fg_color="transparent")
            hdr_left.pack(side="left", fill="y")

            ctk.CTkLabel(
                hdr_left,
                text="Assistente de Implantação — Sistema 3D Print Farm",
                font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
                text_color="#FFFFFF",
            ).pack(anchor="w")

            subtitulo_adm = (
                "Modo Administrador ativo • Configuração automática sem edição manual"
                if eh_administrador_windows()
                else "Aviso: sem elevação de Administrador (regras de Firewall podem exigir UAC)"
            )
            ctk.CTkLabel(
                hdr_left,
                text=subtitulo_adm,
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color="#CCFBF1",
            ).pack(anchor="w", pady=(2, 0))

            # Indicador de etapas
            self.step_bar = ctk.CTkFrame(hdr_inner, fg_color="transparent")
            self.step_bar.pack(side="right", fill="y")
            self.step_pills: Dict[int, ctk.CTkLabel] = {}
            for num, rotulo in [(1, "1. Papel"), (2, "2. Banco PG"), (3, "3. Conclusão")]:
                lbl = ctk.CTkLabel(
                    self.step_bar,
                    text=rotulo,
                    font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                    fg_color="#115E59",
                    text_color="#CCFBF1",
                    corner_radius=14,
                    padx=12,
                    pady=6,
                )
                lbl.pack(side="left", padx=4, pady=14)
                self.step_pills[num] = lbl

            # ---- Rodapé de Navegação ----
            self.footer = ctk.CTkFrame(
                self,
                fg_color=COR_SUPERFICIE,
                corner_radius=0,
                height=68,
                border_width=1,
                border_color=COR_BORDA,
            )
            self.footer.pack(fill="x", side="bottom")
            self.footer.pack_propagate(False)

            footer_inner = ctk.CTkFrame(self.footer, fg_color="transparent")
            footer_inner.pack(fill="both", expand=True, padx=26, pady=12)

            self.lbl_rodape_dir = ctk.CTkLabel(
                footer_inner,
                text=f"Pasta alvo: {raiz_instalacao}",
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color=COR_TEXTO_SUAVE,
            )
            self.lbl_rodape_dir.pack(side="left")

            btns_nav = ctk.CTkFrame(footer_inner, fg_color="transparent")
            btns_nav.pack(side="right")

            self.btn_voltar = ctk.CTkButton(
                btns_nav,
                text="← Voltar",
                width=110,
                height=38,
                fg_color=COR_SUPERFICIE_2,
                hover_color=COR_BORDA,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                command=self._voltar_etapa,
            )
            self.btn_voltar.pack(side="left", padx=(0, 10))

            self.btn_avancar = ctk.CTkButton(
                btns_nav,
                text="Avançar →",
                width=150,
                height=38,
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                command=self._avancar_etapa,
            )
            self.btn_avancar.pack(side="left")

            # Assinatura discreta Maancore no canto inferior direito (não bloqueante)
            wm_bar = ctk.CTkFrame(self, fg_color=COR_FUNDO, corner_radius=0, height=20)
            wm_bar.pack(fill="x", side="bottom")
            wm_right = ctk.CTkFrame(wm_bar, fg_color="transparent")
            wm_right.pack(side="right", padx=12, pady=(0, 2))
            try:
                from PIL import Image

                for cand_png in (
                    os.path.join(raiz_instalacao, "assets", "maancore_icon.png"),
                    os.path.join(RESOURCE_DIR, "assets", "maancore_icon.png"),
                ):
                    if os.path.isfile(cand_png):
                        pil_mini = Image.open(cand_png).convert("RGBA")
                        self._mini_maancore_img = ctk.CTkImage(light_image=pil_mini, dark_image=pil_mini, size=(14, 14))
                        ctk.CTkLabel(wm_right, image=self._mini_maancore_img, text="").pack(side="left", padx=(0, 5))
                        break
            except Exception:
                pass
            ctk.CTkLabel(
                wm_right,
                text=f"{BRAND_DISPLAY} • {BRAND_SLOGAN}",
                font=ctk.CTkFont(family="Segoe UI", size=10),
                text_color="#94A3B8",
            ).pack(side="left")

            # ---- Corpo principal com scroll ----
            self.body = ctk.CTkScrollableFrame(
                self,
                fg_color=COR_FUNDO,
                corner_radius=0,
            )
            self.body.pack(fill="both", expand=True, padx=20, pady=14)

        def _atualizar_pills(self) -> None:
            for num, pill in self.step_pills.items():
                if num == self.etapa_atual:
                    pill.configure(fg_color=COR_DESTAQUE, text_color="#FFFFFF")
                elif num < self.etapa_atual:
                    pill.configure(fg_color=COR_SUCESSO, text_color="#FFFFFF")
                else:
                    pill.configure(fg_color="#115E59", text_color="#CCFBF1")

        def _limpar_corpo(self) -> None:
            for w in self.body.winfo_children():
                w.destroy()

        def _renderizar_etapa(self, etapa: int) -> None:
            self.etapa_atual = etapa
            self._atualizar_pills()
            self._limpar_corpo()

            if etapa == 1:
                self._renderizar_etapa_1()
            elif etapa == 2:
                self._renderizar_etapa_2()
            else:
                self._renderizar_etapa_3()

        # =============================================================
        # ETAPA 1 — PAPEL DESTA MÁQUINA
        # =============================================================
        def _renderizar_etapa_1(self) -> None:
            self.btn_voltar.configure(state="disabled")
            self.btn_avancar.configure(
                state="normal",
                text="Avançar →",
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                command=self._avancar_etapa,
            )

            ctk.CTkLabel(
                self.body,
                text="Etapa 1 — Qual é o papel desta máquina?",
                font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", pady=(4, 4))

            ctk.CTkLabel(
                self.body,
                text="Selecione abaixo se este computador hospedará o Servidor Central e o Banco PostgreSQL ou se será uma Estação de Bancada.",
                font=ctk.CTkFont(family="Segoe UI", size=13),
                text_color=COR_TEXTO_SUAVE,
                wraplength=780,
                justify="left",
            ).pack(anchor="w", pady=(0, 14))

            # Card 1: Servidor Principal
            card_srv = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=2,
                border_color=COR_PRIMARIA,
            )
            card_srv.pack(fill="x", pady=(0, 12))
            self._card_srv = card_srv

            rb_srv = ctk.CTkRadioButton(
                card_srv,
                text="Servidor Principal (Servidor + Kanban)",
                variable=self.var_papel,
                value="servidor",
                font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
                text_color=COR_TEXTO,
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                command=self._ao_trocar_papel,
            )
            rb_srv.pack(anchor="w", padx=18, pady=(14, 4))

            ctk.CTkLabel(
                card_srv,
                text=(
                    "Configura o PostgreSQL local, libera a porta 5000 no Firewall do Windows, "
                    "inicia o ServidorEstoque.exe e define SERVER_URL=http://127.0.0.1:5000."
                ),
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=COR_TEXTO_SUAVE,
                wraplength=740,
                justify="left",
            ).pack(anchor="w", padx=44, pady=(0, 14))

            # Card 2: Estação de Bancada
            card_est = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=1,
                border_color=COR_BORDA,
            )
            card_est.pack(fill="x", pady=(0, 12))
            self._card_est = card_est

            rb_est = ctk.CTkRadioButton(
                card_est,
                text="Estação de Bancada (Apenas Painel Kanban)",
                variable=self.var_papel,
                value="estacao",
                font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
                text_color=COR_TEXTO,
                fg_color=COR_DESTAQUE,
                hover_color=COR_DESTAQUE_HOVER,
                command=self._ao_trocar_papel,
            )
            rb_est.pack(anchor="w", padx=18, pady=(14, 4))

            ctk.CTkLabel(
                card_est,
                text=(
                    "Conecta o PainelKanban.exe a um Servidor Principal já instalado na rede local. "
                    "Basta informar o IP LAN do servidor e testar a conexão."
                ),
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=COR_TEXTO_SUAVE,
                wraplength=740,
                justify="left",
            ).pack(anchor="w", padx=44, pady=(0, 12))

            # Sub-painel da Estação (IP LAN + teste /api/v1/health)
            self.frame_estacao_ip = ctk.CTkFrame(
                card_est,
                fg_color=COR_SUPERFICIE_2,
                corner_radius=10,
            )
            ctk.CTkLabel(
                self.frame_estacao_ip,
                text="Endereço / IP do Servidor Principal na Rede Local (SERVER_URL):",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", padx=14, pady=(12, 4))

            row_ip = ctk.CTkFrame(self.frame_estacao_ip, fg_color="transparent")
            row_ip.pack(fill="x", padx=14, pady=(0, 8))

            self.entry_server_lan = ctk.CTkEntry(
                row_ip,
                textvariable=self.var_server_lan,
                placeholder_text="http://192.168.1.50:5000",
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Consolas", size=13),
            )
            self.entry_server_lan.pack(side="left", fill="x", expand=True, padx=(0, 10))

            self.btn_testar_lan = ctk.CTkButton(
                row_ip,
                text="🔌 Testar Conexão (/api/v1/health)",
                height=36,
                fg_color=COR_DESTAQUE,
                hover_color=COR_DESTAQUE_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                command=self._testar_conexao_estacao_async,
            )
            self.btn_testar_lan.pack(side="right")

            self.lbl_status_lan = ctk.CTkLabel(
                self.frame_estacao_ip,
                text="Dica: informe o IP exibido no Servidor Principal (ex: http://192.168.0.10:5000).",
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=COR_TEXTO_SUAVE,
                wraplength=700,
                justify="left",
            )
            self.lbl_status_lan.pack(anchor="w", padx=14, pady=(0, 12))

            self._ao_trocar_papel()

        def _ao_trocar_papel(self) -> None:
            eh_servidor = self.var_papel.get() == "servidor"
            if eh_servidor:
                self._card_srv.configure(border_width=2, border_color=COR_PRIMARIA)
                self._card_est.configure(border_width=1, border_color=COR_BORDA)
                self.frame_estacao_ip.pack_forget()
            else:
                self._card_srv.configure(border_width=1, border_color=COR_BORDA)
                self._card_est.configure(border_width=2, border_color=COR_DESTAQUE)
                self.frame_estacao_ip.pack(fill="x", padx=18, pady=(0, 14))

        def _testar_conexao_estacao_async(self) -> None:
            raw = self.var_server_lan.get().strip()
            url_norm = normalizar_server_url(raw)
            self.var_server_lan.set(url_norm)
            self.btn_testar_lan.configure(state="disabled", text="Testando...")
            self.lbl_status_lan.configure(text=f"Consultando {url_norm}/api/v1/health...", text_color=COR_ALERTA)

            def _worker() -> None:
                ok, msg, _ = testar_saude_servidor(url_norm, timeout=5.0)

                def _ui() -> None:
                    if not self.winfo_exists():
                        return
                    self.btn_testar_lan.configure(state="normal", text="🔌 Testar Conexão (/api/v1/health)")
                    if ok:
                        self.lbl_status_lan.configure(text=f"✅ {msg}", text_color=COR_SUCESSO)
                    else:
                        self.lbl_status_lan.configure(text=f"❌ {msg}", text_color=COR_PERIGO)

                self.after(0, _ui)

            threading.Thread(target=_worker, daemon=True, name="TestarLanWorker").start()

        # =============================================================
        # ETAPA 2 — BANCO DE DADOS POSTGRESQL (SERVIDOR PRINCIPAL)
        # =============================================================
        def _renderizar_etapa_2(self) -> None:
            self.btn_voltar.configure(state="normal")
            self.btn_avancar.configure(
                state="normal",
                text="Avançar →",
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                command=self._avancar_etapa,
            )

            ctk.CTkLabel(
                self.body,
                text="Etapa 2 — Banco de Dados PostgreSQL Local",
                font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", pady=(4, 4))

            ctk.CTkLabel(
                self.body,
                text="Configure o acesso ao PostgreSQL desta máquina. O assistente cria o banco de dados automaticamente ou instala o PostgreSQL caso ainda não exista.",
                font=ctk.CTkFont(family="Segoe UI", size=13),
                text_color=COR_TEXTO_SUAVE,
                wraplength=780,
                justify="left",
            ).pack(anchor="w", pady=(0, 12))

            # Banner de detecção de porta 5432
            self.banner_pg = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=10,
                border_width=1,
                border_color=COR_BORDA,
            )
            self.banner_pg.pack(fill="x", pady=(0, 12))

            b_row = ctk.CTkFrame(self.banner_pg, fg_color="transparent")
            b_row.pack(fill="x", padx=16, pady=12)

            self.lbl_pg_detect = ctk.CTkLabel(
                b_row,
                text="⏳ Verificando se o PostgreSQL está ativo em 127.0.0.1:5432...",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                text_color=COR_ALERTA,
            )
            self.lbl_pg_detect.pack(side="left")

            ctk.CTkButton(
                b_row,
                text="↻ Redetectar",
                width=110,
                height=32,
                fg_color=COR_SUPERFICIE_2,
                hover_color=COR_BORDA,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                command=self._detectar_postgres_async,
            ).pack(side="right")

            # Card de credenciais
            card_form = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=1,
                border_color=COR_BORDA,
            )
            card_form.pack(fill="x", pady=(0, 12))

            grid = ctk.CTkFrame(card_form, fg_color="transparent")
            grid.pack(fill="x", padx=18, pady=16)
            grid.grid_columnconfigure(0, weight=1)
            grid.grid_columnconfigure(1, weight=1)

            # Linha 1: Usuário e Senha
            ctk.CTkLabel(
                grid,
                text="Usuário PostgreSQL",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).grid(row=0, column=0, sticky="w", padx=(0, 10))
            ctk.CTkLabel(
                grid,
                text="Senha do PostgreSQL",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).grid(row=0, column=1, sticky="w", padx=(10, 0))

            ctk.CTkEntry(
                grid,
                textvariable=self.var_pg_user,
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
            ).grid(row=1, column=0, sticky="ew", padx=(0, 10), pady=(4, 12))

            pass_frame = ctk.CTkFrame(grid, fg_color="transparent")
            pass_frame.grid(row=1, column=1, sticky="ew", padx=(10, 0), pady=(4, 12))

            self.entry_pg_pass = ctk.CTkEntry(
                pass_frame,
                textvariable=self.var_pg_pass,
                show="•",
                placeholder_text="Senha do usuário postgres",
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
            )
            self.entry_pg_pass.pack(side="left", fill="x", expand=True)

            def _toggle_senha() -> None:
                self.entry_pg_pass.configure(show="" if self.var_mostrar_senha.get() else "•")

            ctk.CTkCheckBox(
                pass_frame,
                text="Ver",
                variable=self.var_mostrar_senha,
                width=52,
                checkbox_width=18,
                checkbox_height=18,
                fg_color=COR_PRIMARIA,
                command=_toggle_senha,
            ).pack(side="right", padx=(8, 0))

            # Linha 2: Porta e Nome do Banco
            ctk.CTkLabel(
                grid,
                text="Porta",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).grid(row=2, column=0, sticky="w", padx=(0, 10))
            ctk.CTkLabel(
                grid,
                text="Nome do Banco de Dados",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).grid(row=2, column=1, sticky="w", padx=(10, 0))

            ctk.CTkEntry(
                grid,
                textvariable=self.var_pg_port,
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
            ).grid(row=3, column=0, sticky="ew", padx=(0, 10), pady=(4, 4))

            ctk.CTkEntry(
                grid,
                textvariable=self.var_pg_db,
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
            ).grid(row=3, column=1, sticky="ew", padx=(10, 0), pady=(4, 4))

            # Botões de ação PostgreSQL
            acoes_pg = ctk.CTkFrame(card_form, fg_color="transparent")
            acoes_pg.pack(fill="x", padx=18, pady=(0, 14))

            self.btn_testar_pg = ctk.CTkButton(
                acoes_pg,
                text="🔍 Testar & Criar Banco Automaticamente",
                height=40,
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                command=self._testar_criar_banco_async,
            )
            self.btn_testar_pg.pack(side="left", padx=(0, 12))

            self.btn_instalar_pg = ctk.CTkButton(
                acoes_pg,
                text="⬇️ Instalar PostgreSQL Automaticamente",
                height=40,
                fg_color=COR_DESTAQUE,
                hover_color=COR_DESTAQUE_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                command=self._instalar_postgres_async,
            )
            self.btn_instalar_pg.pack(side="left")

            self.lbl_pg_feedback = ctk.CTkLabel(
                card_form,
                text="Informe a senha do PostgreSQL e clique em 'Testar & Criar Banco Automaticamente'.",
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=COR_TEXTO_SUAVE,
                wraplength=760,
                justify="left",
            )
            self.lbl_pg_feedback.pack(anchor="w", padx=18, pady=(0, 14))

            self._detectar_postgres_async()

        def _ler_porta_pg(self) -> int:
            try:
                p = int(self.var_pg_port.get().strip() or "5432")
                return p if 1 <= p <= 65535 else 5432
            except Exception:
                return 5432

        def _detectar_postgres_async(self) -> None:
            porta = self._ler_porta_pg()
            if hasattr(self, "lbl_pg_detect") and self.lbl_pg_detect.winfo_exists():
                self.lbl_pg_detect.configure(
                    text=f"⏳ Verificando PostgreSQL em 127.0.0.1:{porta}...",
                    text_color=COR_ALERTA,
                )

            def _worker() -> None:
                ativo = verificar_porta_tcp("127.0.0.1", porta, timeout=1.2)
                self.pg_detectado = ativo

                def _ui() -> None:
                    if not self.winfo_exists() or not hasattr(self, "lbl_pg_detect") or not self.lbl_pg_detect.winfo_exists():
                        return
                    if ativo:
                        self.lbl_pg_detect.configure(
                            text=f"🟢 PostgreSQL detectado e ativo em 127.0.0.1:{porta}",
                            text_color=COR_SUCESSO,
                        )
                    else:
                        self.lbl_pg_detect.configure(
                            text=f"🟠 PostgreSQL não detectado em 127.0.0.1:{porta} — use 'Instalar PostgreSQL Automaticamente'",
                            text_color=COR_DESTAQUE,
                        )

                self.after(0, _ui)

            threading.Thread(target=_worker, daemon=True, name="DetectarPGWorker").start()

        def _testar_criar_banco_async(self) -> None:
            usuario = self.var_pg_user.get().strip() or "postgres"
            senha = self.var_pg_pass.get()
            porta = self._ler_porta_pg()
            banco = self.var_pg_db.get().strip() or "estoque_3d"

            if not senha:
                self.lbl_pg_feedback.configure(
                    text="⚠️ Digite a senha do usuário PostgreSQL antes de testar.",
                    text_color=COR_ALERTA,
                )
                return

            self.btn_testar_pg.configure(state="disabled", text="Testando...")
            self.lbl_pg_feedback.configure(
                text=f"Conectando em 127.0.0.1:{porta} e verificando banco '{banco}'...",
                text_color=COR_ALERTA,
            )

            def _worker() -> None:
                ok, msg = testar_e_criar_banco_postgresql(
                    usuario=usuario,
                    senha=senha,
                    porta=porta,
                    nome_banco=banco,
                )
                self.banco_validado = ok

                def _ui() -> None:
                    if not self.winfo_exists() or not self.btn_testar_pg.winfo_exists():
                        return
                    self.btn_testar_pg.configure(state="normal", text="🔍 Testar & Criar Banco Automaticamente")
                    if ok:
                        self.pg_detectado = True
                        self.lbl_pg_detect.configure(
                            text=f"🟢 PostgreSQL validado em 127.0.0.1:{porta} (banco '{banco}' pronto)",
                            text_color=COR_SUCESSO,
                        )
                        self.lbl_pg_feedback.configure(text=f"✅ {msg}", text_color=COR_SUCESSO)
                    else:
                        self.lbl_pg_feedback.configure(text=f"❌ {msg}", text_color=COR_PERIGO)

                self.after(0, _ui)

            threading.Thread(target=_worker, daemon=True, name="TestarPGWorker").start()

        def _instalar_postgres_async(self) -> None:
            senha = self.var_pg_pass.get()
            porta = self._ler_porta_pg()
            if not senha or len(senha) < 4:
                messagebox.showwarning(
                    "Senha Necessária",
                    "Informe no campo 'Senha do PostgreSQL' a senha desejada para o superusuário 'postgres' (mínimo 4 caracteres) antes de instalar.",
                )
                return

            self.btn_instalar_pg.configure(state="disabled", text="Instalando PostgreSQL...")
            self.btn_testar_pg.configure(state="disabled")
            self.lbl_pg_feedback.configure(
                text="⏳ Preparando instalação silenciosa do PostgreSQL...",
                text_color=COR_ALERTA,
            )

            def _progresso(msg: str) -> None:
                self.after(
                    0,
                    lambda m=msg: self.lbl_pg_feedback.configure(text=f"⏳ {m}", text_color=COR_ALERTA)
                    if self.winfo_exists() and self.lbl_pg_feedback.winfo_exists()
                    else None,
                )

            def _worker() -> None:
                ok, msg = instalar_postgresql_silencioso(
                    senha_superusuario=senha,
                    porta=porta,
                    base_dir=raiz_instalacao,
                    progress_cb=_progresso,
                )

                def _ui() -> None:
                    if not self.winfo_exists() or not self.btn_instalar_pg.winfo_exists():
                        return
                    self.btn_instalar_pg.configure(state="normal", text="⬇️ Instalar PostgreSQL Automaticamente")
                    self.btn_testar_pg.configure(state="normal")
                    if ok:
                        self.pg_detectado = True
                        self.lbl_pg_detect.configure(
                            text=f"🟢 PostgreSQL instalado e ativo em 127.0.0.1:{porta}",
                            text_color=COR_SUCESSO,
                        )
                        self.lbl_pg_feedback.configure(text=f"✅ {msg}", text_color=COR_SUCESSO)
                        # Já cria o banco automaticamente após instalar
                        self._testar_criar_banco_async()
                    else:
                        self.lbl_pg_feedback.configure(text=f"❌ {msg}", text_color=COR_PERIGO)

                self.after(0, _ui)

            threading.Thread(target=_worker, daemon=True, name="InstalarPGWorker").start()

        # =============================================================
        # ETAPA 3 — CONFIGURAÇÃO AUTOMÁTICA (.ENV, FIREWALL, ATALHOS & REDE)
        # =============================================================
        def _renderizar_etapa_3(self) -> None:
            eh_servidor = self.var_papel.get() == "servidor"
            self.btn_voltar.configure(state="normal")
            self.btn_avancar.configure(
                state="normal",
                text="🚀 Concluir Instalação e Configurar Tudo",
                width=290,
                fg_color=COR_DESTAQUE,
                hover_color=COR_DESTAQUE_HOVER,
                command=self._executar_instalacao_async,
            )

            ctk.CTkLabel(
                self.body,
                text="Etapa 3 — Configuração Automática (.env, Firewall, Atalhos & Rede)",
                font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", pady=(4, 4))

            resumo_papel = (
                "Servidor Principal (ServidorEstoque + PainelKanban)"
                if eh_servidor
                else f"Estação de Bancada (PainelKanban → {normalizar_server_url(self.var_server_lan.get())})"
            )
            ctk.CTkLabel(
                self.body,
                text=f"Modo selecionado: {resumo_papel}",
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                text_color=COR_PRIMARIA,
            ).pack(anchor="w", pady=(0, 12))

            # Card de opções adicionais
            card_opt = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=1,
                border_color=COR_BORDA,
            )
            card_opt.pack(fill="x", pady=(0, 12))

            ctk.CTkLabel(
                card_opt,
                text="Chave Google Gemini AI (Opcional — Planos PRO / ENTERPRISE):",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", padx=18, pady=(14, 4))

            ctk.CTkEntry(
                card_opt,
                textvariable=self.var_gemini_key,
                placeholder_text="AIza... (deixe em branco se não utilizar agora)",
                height=36,
                fg_color="#FFFFFF",
                border_color=COR_BORDA,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Consolas", size=12),
            ).pack(fill="x", padx=18, pady=(0, 10))

            ctk.CTkCheckBox(
                card_opt,
                text="Criar atalho 'Painel Kanban 3D' na Área de Trabalho do Windows",
                variable=self.var_atalho,
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Segoe UI", size=12),
            ).pack(anchor="w", padx=18, pady=(2, 6))

            if eh_servidor:
                ctk.CTkCheckBox(
                    card_opt,
                    text="Iniciar ServidorEstoque.exe automaticamente ao fazer login no Windows",
                    variable=self.var_autostart,
                    fg_color=COR_PRIMARIA,
                    hover_color=COR_PRIMARIA_HOVER,
                    text_color=COR_TEXTO,
                    font=ctk.CTkFont(family="Segoe UI", size=12),
                ).pack(anchor="w", padx=18, pady=(0, 14))
            else:
                ctk.CTkFrame(card_opt, height=8, fg_color="transparent").pack()

            # Checklist ao vivo
            card_chk = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=1,
                border_color=COR_BORDA,
            )
            card_chk.pack(fill="x", pady=(0, 12))

            ctk.CTkLabel(
                card_chk,
                text="Checklist de Implantação Automática",
                font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
                text_color=COR_TEXTO,
            ).pack(anchor="w", padx=18, pady=(12, 8))

            self.checklist_labels: Dict[str, ctk.CTkLabel] = {}
            itens_chk = [
                ("env", "1. Gerar FLASK_SECRET_KEY (64 chars hex) e gravar arquivos .env"),
            ]
            if eh_servidor:
                itens_chk.append(("firewall", "2. Liberar porta TCP 5000 no Firewall do Windows"))
                itens_chk.append(("atalhos", "3. Criar atalho na Área de Trabalho e configurar auto-inicialização"))
                itens_chk.append(("servidor", "4. Iniciar ServidorEstoque.exe e validar /api/v1/health"))
            else:
                itens_chk.append(("atalhos", "2. Criar atalho 'Painel Kanban 3D' na Área de Trabalho"))
                itens_chk.append(("servidor", "3. Validar comunicação final com o Servidor Principal"))

            for chave, texto in itens_chk:
                lbl = ctk.CTkLabel(
                    card_chk,
                    text=f"⬜ {texto}",
                    font=ctk.CTkFont(family="Segoe UI", size=12),
                    text_color=COR_TEXTO_SUAVE,
                    wraplength=760,
                    justify="left",
                )
                lbl.pack(anchor="w", padx=20, pady=3)
                self.checklist_labels[chave] = lbl

            ctk.CTkFrame(card_chk, height=10, fg_color="transparent").pack()

            # Container reservado para o painel final (URL LAN + QR Code)
            self.frame_resultado_final = ctk.CTkFrame(
                self.body,
                fg_color=COR_SUPERFICIE,
                corner_radius=12,
                border_width=2,
                border_color=COR_PRIMARIA,
            )

        def _atualizar_item_checklist(self, chave: str, icone: str, texto: str, cor: str) -> None:
            def _ui() -> None:
                lbl = self.checklist_labels.get(chave)
                if lbl is not None and lbl.winfo_exists():
                    lbl.configure(text=f"{icone} {texto}", text_color=cor)

            self.after(0, _ui)

        def _executar_instalacao_async(self) -> None:
            if self.instalacao_em_andamento:
                return
            self.instalacao_em_andamento = True
            self.btn_voltar.configure(state="disabled")
            self.btn_avancar.configure(state="disabled", text="⏳ Configurando...")

            eh_servidor = self.var_papel.get() == "servidor"
            gemini_key = self.var_gemini_key.get().strip()
            criar_atalho = bool(self.var_atalho.get())
            habilitar_autostart = bool(self.var_autostart.get()) and eh_servidor

            if eh_servidor:
                db_url = montar_database_url(
                    usuario=self.var_pg_user.get().strip() or "postgres",
                    senha=self.var_pg_pass.get(),
                    host="127.0.0.1",
                    porta=self._ler_porta_pg(),
                    nome_banco=self.var_pg_db.get().strip() or "estoque_3d",
                )
                srv_url = "http://127.0.0.1:5000"
            else:
                db_url = ""
                srv_url = normalizar_server_url(self.var_server_lan.get())

            def _worker() -> None:
                sucesso_geral = True
                try:
                    # 1. Arquivos .env
                    self._atualizar_item_checklist("env", "⏳", "Gerando arquivos .env e FLASK_SECRET_KEY...", COR_ALERTA)
                    res_env = gerar_arquivos_env(
                        base_dir=raiz_instalacao,
                        papel="servidor" if eh_servidor else "estacao",
                        database_url=db_url,
                        server_url=srv_url,
                        gemini_api_key=gemini_key,
                        flask_port=5000,
                    )
                    nota_sec = "preservada" if res_env["secret_preservada"] else "gerada (64 hex)"
                    nomes_env = ", ".join(os.path.relpath(p, raiz_instalacao) for p in res_env["arquivos_escritos"])
                    self._atualizar_item_checklist(
                        "env",
                        "✅",
                        f"Arquivos .env gravados ({nomes_env}) • FLASK_SECRET_KEY {nota_sec}",
                        COR_SUCESSO,
                    )

                    # 2. Firewall (Servidor Principal)
                    if eh_servidor:
                        self._atualizar_item_checklist("firewall", "⏳", "Configurando Firewall do Windows (TCP 5000)...", COR_ALERTA)
                        ok_fw, msg_fw = configurar_firewall_windows(porta=5000)
                        self._atualizar_item_checklist(
                            "firewall",
                            "✅" if ok_fw else "⚠️",
                            msg_fw,
                            COR_SUCESSO if ok_fw else COR_ALERTA,
                        )

                    # 3. Atalhos & Auto-start
                    self._atualizar_item_checklist("atalhos", "⏳", "Configurando atalho na Área de Trabalho...", COR_ALERTA)
                    msgs_at: List[str] = []
                    ok_at_total = True
                    if criar_atalho:
                        ok_d, msg_d = criar_atalho_area_de_trabalho(raiz_instalacao)
                        msgs_at.append(msg_d)
                        ok_at_total = ok_at_total and ok_d
                    else:
                        msgs_at.append("Atalho na Área de Trabalho desmarcado")

                    if eh_servidor:
                        ok_as, msg_as = configurar_autostart_servidor(raiz_instalacao, habilitar=habilitar_autostart)
                        msgs_at.append(msg_as)
                        ok_at_total = ok_at_total and ok_as

                    self._atualizar_item_checklist(
                        "atalhos",
                        "✅" if ok_at_total else "⚠️",
                        " | ".join(msgs_at),
                        COR_SUCESSO if ok_at_total else COR_ALERTA,
                    )

                    # 4. Iniciar Servidor / Validar saúde
                    if eh_servidor:
                        self._atualizar_item_checklist("servidor", "⏳", "Iniciando ServidorEstoque.exe e aguardando /api/v1/health...", COR_ALERTA)
                        ok_srv, msg_srv = iniciar_servidor_e_aguardar(raiz_instalacao, porta=5000, timeout_seg=25)
                        self._atualizar_item_checklist(
                            "servidor",
                            "✅" if ok_srv else "⚠️",
                            msg_srv,
                            COR_SUCESSO if ok_srv else COR_ALERTA,
                        )
                        url_para_tablets = f"http://{detectar_ip_lan()}:5000"
                    else:
                        self._atualizar_item_checklist("servidor", "⏳", f"Validando conexão com {srv_url}...", COR_ALERTA)
                        ok_srv, msg_srv, _ = testar_saude_servidor(srv_url, timeout=5.0)
                        self._atualizar_item_checklist(
                            "servidor",
                            "✅" if ok_srv else "⚠️",
                            msg_srv,
                            COR_SUCESSO if ok_srv else COR_ALERTA,
                        )
                        url_para_tablets = srv_url

                    self._ultimo_url_rede = url_para_tablets
                except Exception as e:
                    sucesso_geral = False
                    self._atualizar_item_checklist("env", "❌", f"Erro inesperado na implantação: {e}", COR_PERIGO)
                    url_para_tablets = f"http://{detectar_ip_lan()}:5000"

                def _finalizar_ui() -> None:
                    self.instalacao_em_andamento = False
                    self.instalacao_concluida = sucesso_geral
                    if not self.winfo_exists():
                        return
                    self.btn_voltar.configure(state="normal")
                    self.btn_avancar.configure(
                        state="normal",
                        text="Fechar Assistente",
                        width=170,
                        fg_color=COR_PRIMARIA,
                        hover_color=COR_PRIMARIA_HOVER,
                        command=self.destroy,
                    )
                    self._exibir_painel_conclusao(url_para_tablets, eh_servidor)

                self.after(0, _finalizar_ui)

            threading.Thread(target=_worker, daemon=True, name="ExecutarInstalacaoWorker").start()

        def _exibir_painel_conclusao(self, url_rede: str, eh_servidor: bool) -> None:
            for w in self.frame_resultado_final.winfo_children():
                w.destroy()

            self.frame_resultado_final.pack(fill="x", pady=(0, 12))

            inner = ctk.CTkFrame(self.frame_resultado_final, fg_color="transparent")
            inner.pack(fill="x", padx=18, pady=16)

            col_esq = ctk.CTkFrame(inner, fg_color="transparent")
            col_esq.pack(side="left", fill="both", expand=True, padx=(0, 16))

            ctk.CTkLabel(
                col_esq,
                text="✅ Implantação Concluída!",
                font=ctk.CTkFont(family="Segoe UI", size=17, weight="bold"),
                text_color=COR_SUCESSO,
            ).pack(anchor="w")

            texto_desc = (
                "Aponte a câmera dos tablets da fábrica para o QR Code ao lado ou acesse a URL de rede abaixo. "
                "No primeiro acesso, o sistema exibirá a tela de criação do Usuário Master."
                if eh_servidor
                else "Estação de Bancada configurada! Utilize o atalho 'Painel Kanban 3D' ou o botão abaixo para abrir."
            )
            ctk.CTkLabel(
                col_esq,
                text=texto_desc,
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=COR_TEXTO_SUAVE,
                wraplength=490,
                justify="left",
            ).pack(anchor="w", pady=(6, 10))

            url_box = ctk.CTkFrame(col_esq, fg_color=COR_SUPERFICIE_2, corner_radius=8)
            url_box.pack(fill="x", pady=(0, 10))

            ctk.CTkLabel(
                url_box,
                text="URL do Servidor na Rede Local (Tablets & Portal TI):",
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=COR_TEXTO_SUAVE,
            ).pack(anchor="w", padx=12, pady=(8, 2))

            ctk.CTkLabel(
                url_box,
                text=url_rede,
                font=ctk.CTkFont(family="Consolas", size=16, weight="bold"),
                text_color=COR_PRIMARIA,
            ).pack(anchor="w", padx=12, pady=(0, 8))

            row_btns = ctk.CTkFrame(col_esq, fg_color="transparent")
            row_btns.pack(anchor="w", pady=(2, 0))

            def _copiar_url() -> None:
                self.clipboard_clear()
                self.clipboard_append(url_rede)
                btn_copy.configure(text="✓ Copiado!")
                self.after(2000, lambda: btn_copy.configure(text="📋 Copiar URL") if btn_copy.winfo_exists() else None)

            btn_copy = ctk.CTkButton(
                row_btns,
                text="📋 Copiar URL",
                width=125,
                height=34,
                fg_color=COR_PRIMARIA,
                hover_color=COR_PRIMARIA_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                command=_copiar_url,
            )
            btn_copy.pack(side="left", padx=(0, 8))

            ctk.CTkButton(
                row_btns,
                text="🌐 Abrir Portal Web",
                width=145,
                height=34,
                fg_color=COR_SUPERFICIE_2,
                hover_color=COR_BORDA,
                text_color=COR_TEXTO,
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                command=lambda: webbrowser.open(url_rede),
            ).pack(side="left", padx=(0, 8))

            kanban_exe = os.path.join(raiz_instalacao, "PainelKanban", "PainelKanban.exe")
            if os.path.isfile(kanban_exe):
                def _abrir_kanban() -> None:
                    kwargs: Dict[str, Any] = {"cwd": os.path.dirname(kanban_exe)}
                    if os.name == "nt":
                        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                    subprocess.Popen([kanban_exe], **kwargs)

                ctk.CTkButton(
                    row_btns,
                    text="▶ Abrir Painel Kanban",
                    width=160,
                    height=34,
                    fg_color=COR_DESTAQUE,
                    hover_color=COR_DESTAQUE_HOVER,
                    text_color="#FFFFFF",
                    font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                    command=_abrir_kanban,
                ).pack(side="left")

            # Coluna direita: QR Code escaneável
            col_dir = ctk.CTkFrame(inner, fg_color="#FFFFFF", corner_radius=10, border_width=1, border_color=COR_BORDA)
            col_dir.pack(side="right", padx=(8, 0))

            try:
                pil_qr = gerar_imagem_qrcode_pil(url_rede, tamanho_px=190)
                self._qr_ctk_image = ctk.CTkImage(light_image=pil_qr, dark_image=pil_qr, size=(190, 190))
                ctk.CTkLabel(col_dir, image=self._qr_ctk_image, text="").pack(padx=12, pady=(12, 4))
                ctk.CTkLabel(
                    col_dir,
                    text="Escaneie no Tablet",
                    font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                    text_color=COR_TEXTO_SUAVE,
                ).pack(pady=(0, 10))
            except Exception as e:
                ctk.CTkLabel(
                    col_dir,
                    text=f"QR Code indisponível:\n{e}",
                    font=ctk.CTkFont(family="Segoe UI", size=11),
                    text_color=COR_PERIGO,
                    wraplength=170,
                ).pack(padx=12, pady=12)

        # =============================================================
        # NAVEGAÇÃO ENTRE ETAPAS
        # =============================================================
        def _voltar_etapa(self) -> None:
            if self.instalacao_em_andamento:
                return
            if self.etapa_atual == 3:
                if self.var_papel.get() == "estacao":
                    self._renderizar_etapa(1)
                else:
                    self._renderizar_etapa(2)
            elif self.etapa_atual == 2:
                self._renderizar_etapa(1)

        def _avancar_etapa(self) -> None:
            if self.instalacao_em_andamento:
                return
            if self.etapa_atual == 1:
                if self.var_papel.get() == "estacao":
                    raw = self.var_server_lan.get().strip()
                    if not raw:
                        messagebox.showwarning("Endereço Obrigatório", "Informe o IP do Servidor Principal na rede local.")
                        return
                    self.var_server_lan.set(normalizar_server_url(raw))
                    self._renderizar_etapa(3)
                else:
                    self._renderizar_etapa(2)
            elif self.etapa_atual == 2:
                if not self.var_pg_pass.get():
                    prosseguir = messagebox.askyesno(
                        "Senha em Branco",
                        "Você ainda não informou a senha do PostgreSQL. Deseja avançar mesmo assim?",
                    )
                    if not prosseguir:
                        return
                self._renderizar_etapa(3)

    app = AssistenteInstalacaoApp()
    app.mainloop()


if __name__ == "__main__":
    iniciar_wizard_gui()
