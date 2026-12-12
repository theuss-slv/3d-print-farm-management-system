"""
Script de Build de Produção com Proteção de Código-Fonte & Metadados Maancore (build_executables.py)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Pipeline oficial de empacotamento em ./dist/Pacote_Cliente/:
1. Limpa build/ e dist/Pacote_Cliente/ e garante assets/app.ico + assets/maancore_icon.png.
2. Gera build/version_info.txt com metadados Windows PE da Maancore.
3. Estagia módulos proprietários em build/obfuscated/ (PyArmor quando suportado ou bytecode
   otimizado .pyc optimize=2 sem código-fonte .py legível).
4. Compila os 4 executáveis finais diretamente em ./dist/Pacote_Cliente/:
   - dist/Pacote_Cliente/ServidorEstoque/ServidorEstoque.exe  (--onedir --noconsole)
   - dist/Pacote_Cliente/PainelKanban/PainelKanban.exe        (--onedir --noconsole)
   - dist/Pacote_Cliente/AtualizadorEstoque.exe               (--onefile --noconsole)
   - dist/Pacote_Cliente/AssistenteInstalacao.exe             (--onefile --noconsole --uac-admin)
   - dist/Pacote_Cliente/.env.example                         (template limpo, ZERO .env real)
5. Executa auditoria anti-vazamento validar_pacote_cliente_limpo("dist/Pacote_Cliente").
"""

import argparse
import importlib.util
import os
import py_compile
import shutil
import subprocess
import sys
from typing import List, Optional, Tuple

from config import APP_COPYRIGHT, APP_NAME, APP_VERSION, COMPANY_NAME


ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(ROOT_DIR, "dist")
BUILD_DIR = os.path.join(ROOT_DIR, "build")
OBFUSCATED_DIR = os.path.join(BUILD_DIR, "obfuscated")
LAUNCHERS_DIR = os.path.join(BUILD_DIR, "launchers")
VERSION_INFO_PATH = os.path.join(BUILD_DIR, "version_info.txt")
PACOTE_CLIENTE_DIR = os.path.join(DIST_DIR, "Pacote_Cliente")
DATA_SEP = ";" if os.name == "nt" else ":"

DEFAULT_FILE_DESCRIPTION = "Sistema de Gestão e Controle de Produção — Maancore"

# Módulos proprietários a estagiar/proteger em build/obfuscated/
PROPRIETARY_ROOT_FILES = (
    "config.py",
    "database.py",
    "migrations.py",
    "servidor_web.py",
    "desktop_app.py",
    "gemini_service.py",
    "installer_wizard.py",
    "uninstaller_wizard.py",
    "backup_service.py",
    "qrcode_offline.py",
    "webhook_service.py",
    "setup_db.py",
    "server_entry.py",
    "client_entry.py",
    "updater_entry.py",
    "updater.py",
    "main.py",
)

ARQUIVOS_PERMITIDOS_RAIZ_PACOTE = {
    "assistenteinstalacao.exe",
    "atualizadorestoque.exe",
    "desinstaladorsistema.exe",
    ".env.example",
}
ARQUIVOS_PROIBIDOS_EXATOS = {
    ".env",
    "license.lic",
    "private_license_key.pem",
    "clientes_emitidos.json",
    "agents.md",
    "claude.md",
}
EXTENSOES_PROIBIDAS = (".pem", ".key", ".py", ".lic", ".db", ".sqlite", ".sqlite3")
PASTAS_PROIBIDAS = {
    "_fornecedor_privado",
    "backups",
    "requisicoes_exportadas",
    "requisicoes_rede",
    "scripts",
    "__pycache__",
    ".claude",
    ".agent",
    ".agents",
    ".antigravity",
}


def _add_data(src_rel: str, dst_rel: str) -> List[str]:
    src_abs = os.path.join(ROOT_DIR, src_rel)
    if not os.path.exists(src_abs):
        return []
    return ["--add-data", f"{src_abs}{DATA_SEP}{dst_rel}"]


def _add_icon_se_existir() -> List[str]:
    ico = os.path.join(ROOT_DIR, "assets", "app.ico")
    if os.path.isfile(ico):
        return ["--icon", ico]
    return []


def _parse_versao_tupla(versao: str) -> Tuple[int, int, int, int]:
    partes = []
    for p in str(versao or "2.0.0").split("."):
        dig = "".join(ch for ch in p if ch.isdigit())
        partes.append(int(dig) if dig else 0)
    while len(partes) < 4:
        partes.append(0)
    return tuple(partes[:4])


def gerar_version_file_windows(
    nome_exe: str = "Sistema3DPrintFarm",
    descricao: str = DEFAULT_FILE_DESCRIPTION,
    caminho_saida: str = VERSION_INFO_PATH,
) -> str:
    """
    Gera arquivo PyInstaller VSVersionInfo com metadados oficiais da Maancore
    (CompanyName, ProductName, FileDescription, LegalCopyright e FileVersion/ProductVersion).
    """
    v_tuple = _parse_versao_tupla(APP_VERSION)
    v_str = ".".join(str(x) for x in v_tuple)
    conteudo = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v_tuple},
    prodvers={v_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '041604B0',
          [
            StringStruct('CompanyName', '{COMPANY_NAME}'),
            StringStruct('FileDescription', '{descricao}'),
            StringStruct('FileVersion', '{v_str}'),
            StringStruct('InternalName', '{nome_exe}'),
            StringStruct('LegalCopyright', '{APP_COPYRIGHT}'),
            StringStruct('OriginalFilename', '{nome_exe}.exe'),
            StringStruct('ProductName', '{APP_NAME}'),
            StringStruct('ProductVersion', '{v_str}'),
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [1046, 1200])])
  ]
)
"""
    os.makedirs(os.path.dirname(os.path.abspath(caminho_saida)), exist_ok=True)
    with open(caminho_saida, "w", encoding="utf-8") as f:
        f.write(conteudo)
    return caminho_saida


def _add_version_file() -> List[str]:
    if os.name != "nt":
        return []
    if not os.path.isfile(VERSION_INFO_PATH):
        gerar_version_file_windows(
            nome_exe="Maancore3DPrintFarm",
            descricao=DEFAULT_FILE_DESCRIPTION,
            caminho_saida=VERSION_INFO_PATH,
        )
    return ["--version-file", VERSION_INFO_PATH]


def garantir_icones_maancore() -> None:
    """Garante que assets/app.ico e assets/maancore_icon.png existam antes da compilação."""
    app_ico = os.path.join(ROOT_DIR, "assets", "app.ico")
    icon_png = os.path.join(ROOT_DIR, "assets", "maancore_icon.png")
    if os.path.isfile(app_ico) and os.path.isfile(icon_png):
        print(f"[+] Assets Maancore verificados: {app_ico} e {icon_png}")
        return

    script_icone = os.path.join(ROOT_DIR, "scripts", "gerar_icone_maancore.py")
    if not os.path.isfile(script_icone):
        raise FileNotFoundError(f"Gerador de ícones Maancore ausente: {script_icone}")
    print("[*] Gerando ícones oficiais High-DPI Maancore...")
    res = subprocess.run([sys.executable, script_icone], cwd=ROOT_DIR)
    if res.returncode != 0 or not os.path.isfile(app_ico):
        raise RuntimeError("Falha ao gerar assets/app.ico via scripts/gerar_icone_maancore.py.")


def limpar_diretorios_build(apenas_wizard: bool = False) -> None:
    """Remove artefatos anteriores de build/ e dist/Pacote_Cliente/ para garantir build limpo."""
    if apenas_wizard:
        for pasta in (OBFUSCATED_DIR, LAUNCHERS_DIR, os.path.join(BUILD_DIR, "AssistenteInstalacao")):
            if os.path.isdir(pasta):
                shutil.rmtree(pasta, ignore_errors=True)
        os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)
        return

    for alvo in (BUILD_DIR, PACOTE_CLIENTE_DIR):
        if os.path.isdir(alvo):
            print(f"[*] Limpando diretório anterior: {alvo}")
            shutil.rmtree(alvo)
    os.makedirs(BUILD_DIR, exist_ok=True)
    os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)


def _criar_launchers_stubs() -> dict:
    """Cria stubs mínimos de 2 linhas em build/launchers/ que importam os módulos protegidos de build/obfuscated/."""
    os.makedirs(LAUNCHERS_DIR, exist_ok=True)
    stubs = {
        "servidor": (
            "launch_servidor.py",
            "import server_entry\nif __name__ == '__main__':\n    server_entry.main()\n",
        ),
        "kanban": (
            "launch_kanban.py",
            "import client_entry\nif __name__ == '__main__':\n    client_entry.main()\n",
        ),
        "atualizador": (
            "launch_atualizador.py",
            "import updater\nif __name__ == '__main__':\n    updater.iniciar_interface_atualizador()\n",
        ),
        "assistente": (
            "launch_assistente.py",
            "import installer_wizard\nif __name__ == '__main__':\n    installer_wizard.iniciar_wizard_gui()\n",
        ),
        "desinstalador": (
            "launch_desinstalador.py",
            "import uninstaller_wizard\nif __name__ == '__main__':\n    uninstaller_wizard.iniciar_desinstalador_gui()\n",
        ),
    }
    caminhos = {}
    for chave, (nome_arq, codigo) in stubs.items():
        destino = os.path.join(LAUNCHERS_DIR, nome_arq)
        with open(destino, "w", encoding="utf-8") as f:
            f.write(codigo)
        caminhos[chave] = destino
    return caminhos


def preparar_codigo_ofuscado() -> str:
    """
    Estagia todos os módulos proprietários (e pacote core/) em build/obfuscated/:
    1. Tenta ofuscação via PyArmor ('pyarmor gen') quando disponível e compatível.
    2. Caso contrário, compila todos os .py em bytecode otimizado stripped (.pyc, optimize=2)
       e remove 100% dos arquivos .py legíveis de build/obfuscated/.
    Exclui estritamente _fornecedor_privado/, *.pem, .env, test_*.py, scripts/ e __pycache__/.
    """
    if os.path.isdir(OBFUSCATED_DIR):
        shutil.rmtree(OBFUSCATED_DIR)
    os.makedirs(OBFUSCATED_DIR, exist_ok=True)

    staged_files: List[str] = []
    for rel_py in PROPRIETARY_ROOT_FILES:
        src = os.path.join(ROOT_DIR, rel_py)
        if os.path.isfile(src):
            dst = os.path.join(OBFUSCATED_DIR, rel_py)
            shutil.copy2(src, dst)
            staged_files.append(dst)

    core_src = os.path.join(ROOT_DIR, "core")
    core_dst = os.path.join(OBFUSCATED_DIR, "core")
    if os.path.isdir(core_src):
        os.makedirs(core_dst, exist_ok=True)
        for arq in sorted(os.listdir(core_src)):
            if arq.endswith(".py") and not arq.startswith("test_"):
                src = os.path.join(core_src, arq)
                dst = os.path.join(core_dst, arq)
                shutil.copy2(src, dst)
                staged_files.append(dst)

    # Tentativa 1: PyArmor (se instalado e compatível com a versão Python ativa)
    tem_pyarmor = bool(shutil.which("pyarmor") or importlib.util.find_spec("pyarmor"))
    if tem_pyarmor:
        pyarmor_out = os.path.join(BUILD_DIR, "pyarmor_out")
        if os.path.isdir(pyarmor_out):
            shutil.rmtree(pyarmor_out)
        cmd_pyarmor = [
            sys.executable, "-m", "pyarmor.cli", "gen",
            "-O", pyarmor_out,
            "-r", OBFUSCATED_DIR,
        ]
        res_pa = subprocess.run(cmd_pyarmor, cwd=BUILD_DIR, capture_output=True, text=True)
        if res_pa.returncode == 0 and os.path.isdir(pyarmor_out):
            shutil.rmtree(OBFUSCATED_DIR)
            shutil.move(pyarmor_out, OBFUSCATED_DIR)
            print(f"[+] Código-fonte ofuscado via PyArmor em {OBFUSCATED_DIR}")
            return "pyarmor"
        print("[!] PyArmor indisponível/incompatível neste Python; aplicando fallback bytecode otimizado (.pyc optimize=2).")
        if os.path.isdir(pyarmor_out):
            shutil.rmtree(pyarmor_out, ignore_errors=True)

    # Tentativa 2 (Fallback seguro): compilação para .pyc stripped (optimize=2) + deleção de todos os .py
    compilados = 0
    for py_path in staged_files:
        rel_nome = os.path.relpath(py_path, OBFUSCATED_DIR).replace("\\", "/")
        pyc_path = os.path.splitext(py_path)[0] + ".pyc"
        py_compile.compile(
            py_path,
            cfile=pyc_path,
            dfile=f"<maancore:{rel_nome}>",
            optimize=2,
            doraise=True,
        )
        os.remove(py_path)
        compilados += 1

    # Remove quaisquer __pycache__ ou .py residuais dentro de build/obfuscated/
    for raiz, dirs, arquivos in os.walk(OBFUSCATED_DIR):
        for d in list(dirs):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(raiz, d), ignore_errors=True)
                dirs.remove(d)
        for arq in arquivos:
            if arq.endswith(".py"):
                os.remove(os.path.join(raiz, arq))

    restantes_py = [
        os.path.join(r, f)
        for r, _, fs in os.walk(OBFUSCATED_DIR)
        for f in fs
        if f.endswith(".py")
    ]
    if restantes_py:
        raise RuntimeError(f"Falha na proteção: arquivos .py ainda existem em build/obfuscated/: {restantes_py}")

    print(
        f"[+] Proteção bytecode concluída: {compilados} módulos compilados em .pyc (optimize=2) "
        f"e 0 arquivos .py legíveis em {OBFUSCATED_DIR}"
    )
    return "pyc_optimize_2"


def _executar_pyinstaller(args: List[str], titulo: str) -> None:
    cmd = [sys.executable, "-OO", "-m", "PyInstaller"] + args
    env = os.environ.copy()
    env["PYTHONOPTIMIZE"] = "2"
    print("=" * 72)
    print(f"[BUILD] {titulo}")
    print(" ".join(cmd))
    print("=" * 72)
    # Executa com cwd=OBFUSCATED_DIR para garantir que PyInstaller resolva apenas os módulos protegidos
    res = subprocess.run(cmd, cwd=OBFUSCATED_DIR, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"Falha ao compilar {titulo} (código {res.returncode}).")


def build_servidor_estoque(launcher_py: str) -> None:
    args = [
        "--name", "ServidorEstoque",
        "--onedir",
        "--noconsole",
        "--noconfirm",
        "--clean",
        "--paths", OBFUSCATED_DIR,
        "--distpath", PACOTE_CLIENTE_DIR,
        "--workpath", os.path.join(BUILD_DIR, "ServidorEstoque"),
        "--specpath", os.path.join(BUILD_DIR, "specs"),
        "--collect-data", "flasgger",
        "--hidden-import", "config",
        "--hidden-import", "database",
        "--hidden-import", "migrations",
        "--hidden-import", "servidor_web",
        "--hidden-import", "server_entry",
        "--hidden-import", "backup_service",
        "--hidden-import", "qrcode_offline",
        "--hidden-import", "webhook_service",
        "--hidden-import", "gemini_service",
        "--hidden-import", "core",
        "--hidden-import", "core.security",
        "--hidden-import", "core.shifts",
        "--hidden-import", "core.audit",
        "--hidden-import", "core.realtime",
        "--hidden-import", "core.licensing",
        "--hidden-import", "waitress",
        "--hidden-import", "flask",
        "--hidden-import", "flasgger",
        "--hidden-import", "sqlalchemy",
        "--hidden-import", "sqlalchemy.dialects.postgresql",
        "--hidden-import", "sqlalchemy.dialects.sqlite",
        "--hidden-import", "psycopg2",
        "--hidden-import", "psycopg2.sql",
        "--hidden-import", "cryptography",
        "--hidden-import", "openpyxl",
        "--hidden-import", "dotenv",
        "--hidden-import", "google.genai",
        "--exclude-module", "customtkinter",
        "--exclude-module", "pytest",
        "--exclude-module", "unittest",
    ]
    args += _add_icon_se_existir()
    args += _add_version_file()
    args += _add_data("templates", "templates")
    args += _add_data("static", "static")
    args += _add_data("assets", "assets")
    args += _add_data("schema.sql", ".")
    args.append(launcher_py)
    _executar_pyinstaller(args, "ServidorEstoque.exe (--onedir --noconsole -> dist/Pacote_Cliente/)")


def build_painel_kanban(launcher_py: str) -> None:
    args = [
        "--name", "PainelKanban",
        "--onedir",
        "--noconsole",
        "--noconfirm",
        "--clean",
        "--paths", OBFUSCATED_DIR,
        "--distpath", PACOTE_CLIENTE_DIR,
        "--workpath", os.path.join(BUILD_DIR, "PainelKanban"),
        "--specpath", os.path.join(BUILD_DIR, "specs"),
        "--collect-data", "customtkinter",
        "--collect-submodules", "customtkinter",
        "--collect-submodules", "qrcode",
        "--collect-submodules", "PIL",
        "--hidden-import", "config",
        "--hidden-import", "database",
        "--hidden-import", "desktop_app",
        "--hidden-import", "client_entry",
        "--hidden-import", "gemini_service",
        "--hidden-import", "webhook_service",
        "--hidden-import", "core",
        "--hidden-import", "core.security",
        "--hidden-import", "core.shifts",
        "--hidden-import", "core.audit",
        "--hidden-import", "core.realtime",
        "--hidden-import", "core.licensing",
        "--hidden-import", "PIL._tkinter_finder",
        "--hidden-import", "PIL.ImageTk",
        "--hidden-import", "openpyxl",
        "--hidden-import", "psycopg2",
        "--hidden-import", "sqlalchemy",
        "--hidden-import", "sqlalchemy.dialects.postgresql",
        "--hidden-import", "sqlalchemy.dialects.sqlite",
        "--hidden-import", "cryptography",
        "--hidden-import", "dotenv",
        "--hidden-import", "google.genai",
        "--exclude-module", "flask",
        "--exclude-module", "flasgger",
        "--exclude-module", "waitress",
    ]
    args += _add_icon_se_existir()
    args += _add_version_file()
    args += _add_data("assets", "assets")
    args.append(launcher_py)
    _executar_pyinstaller(args, "PainelKanban.exe (--onedir --noconsole -> dist/Pacote_Cliente/)")


def build_atualizador_estoque(launcher_py: str) -> None:
    args = [
        "--name", "AtualizadorEstoque",
        "--onefile",
        "--noconsole",
        "--noconfirm",
        "--clean",
        "--paths", OBFUSCATED_DIR,
        "--distpath", PACOTE_CLIENTE_DIR,
        "--workpath", os.path.join(BUILD_DIR, "AtualizadorEstoque"),
        "--specpath", os.path.join(BUILD_DIR, "specs"),
        "--hidden-import", "updater",
        "--hidden-import", "updater_entry",
        "--hidden-import", "migrations",
        "--hidden-import", "backup_service",
        "--hidden-import", "database",
        "--hidden-import", "config",
        "--hidden-import", "psycopg2",
        "--hidden-import", "sqlalchemy",
        "--hidden-import", "sqlalchemy.dialects.postgresql",
        "--hidden-import", "sqlalchemy.dialects.sqlite",
        "--hidden-import", "dotenv",
        "--hidden-import", "core",
        "--hidden-import", "core.security",
        "--hidden-import", "core.shifts",
        "--hidden-import", "core.audit",
        "--hidden-import", "core.licensing",
        "--exclude-module", "customtkinter",
        "--exclude-module", "flask",
        "--exclude-module", "flasgger",
        "--exclude-module", "waitress",
        "--exclude-module", "google.genai",
        "--exclude-module", "openpyxl",
    ]
    args += _add_icon_se_existir()
    args += _add_version_file()
    args += _add_data("assets", "assets")
    args.append(launcher_py)
    _executar_pyinstaller(args, "AtualizadorEstoque.exe (--onefile --noconsole -> dist/Pacote_Cliente/)")


def build_assistente_instalacao(launcher_py: str) -> None:
    """Compila installer_wizard protegido como AssistenteInstalacao.exe em dist/Pacote_Cliente/."""
    os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)
    args = [
        "--name", "AssistenteInstalacao",
        "--onefile",
        "--noconsole",
        "--uac-admin",
        "--noconfirm",
        "--clean",
        "--paths", OBFUSCATED_DIR,
        "--distpath", PACOTE_CLIENTE_DIR,
        "--workpath", os.path.join(BUILD_DIR, "AssistenteInstalacao"),
        "--specpath", os.path.join(BUILD_DIR, "specs"),
        "--collect-all", "customtkinter",
        "--collect-submodules", "qrcode",
        "--collect-submodules", "PIL",
        "--hidden-import", "installer_wizard",
        "--hidden-import", "qrcode_offline",
        "--hidden-import", "psycopg2",
        "--hidden-import", "psycopg2.sql",
        "--hidden-import", "PIL._tkinter_finder",
        "--hidden-import", "PIL.ImageTk",
        "--exclude-module", "flask",
        "--exclude-module", "flasgger",
        "--exclude-module", "waitress",
        "--exclude-module", "google.genai",
        "--exclude-module", "openpyxl",
    ]
    args += _add_icon_se_existir()
    args += _add_version_file()
    args += _add_data("assets", "assets")
    args.append(launcher_py)
    _executar_pyinstaller(
        args,
        "AssistenteInstalacao.exe (--onefile --noconsole --uac-admin -> dist/Pacote_Cliente/)",
    )


def build_desinstalador_sistema(launcher_py: str) -> None:
    """Compila uninstaller_wizard protegido como DesinstaladorSistema.exe em dist/Pacote_Cliente/."""
    os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)
    args = [
        "--name", "DesinstaladorSistema",
        "--onefile",
        "--noconsole",
        "--uac-admin",
        "--noconfirm",
        "--clean",
        "--paths", OBFUSCATED_DIR,
        "--distpath", PACOTE_CLIENTE_DIR,
        "--workpath", os.path.join(BUILD_DIR, "DesinstaladorSistema"),
        "--specpath", os.path.join(BUILD_DIR, "specs"),
        "--collect-all", "customtkinter",
        "--hidden-import", "uninstaller_wizard",
        "--hidden-import", "config",
        "--exclude-module", "flask",
        "--exclude-module", "flasgger",
        "--exclude-module", "waitress",
        "--exclude-module", "sqlalchemy",
        "--exclude-module", "psycopg2",
        "--exclude-module", "google.genai",
        "--exclude-module", "openpyxl",
    ]
    args += _add_icon_se_existir()
    args += _add_version_file()
    args += _add_data("assets", "assets")
    args.append(launcher_py)
    _executar_pyinstaller(
        args,
        "DesinstaladorSistema.exe (--onefile --noconsole --uac-admin -> dist/Pacote_Cliente/)",
    )


def copiar_env_example() -> None:
    origem = os.path.join(ROOT_DIR, ".env.example")
    if os.path.isfile(origem):
        os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)
        dst_pacote = os.path.join(PACOTE_CLIENTE_DIR, ".env.example")
        shutil.copy2(origem, dst_pacote)
        print(f"[+] Copiado template limpo: {dst_pacote}")


def montar_pacote_cliente() -> str:
    """Garante que dist/Pacote_Cliente/ possua .env.example e estrutura limpa pronta para entrega."""
    os.makedirs(PACOTE_CLIENTE_DIR, exist_ok=True)
    copiar_env_example()
    return PACOTE_CLIENTE_DIR


def _eh_bundle_ca_publico_certifi(rel_path: str, abs_path: str) -> bool:
    """Permite apenas o bundle público de CAs raiz _internal/certifi/cacert.pem (sem chaves privadas)."""
    norm = rel_path.replace("\\", "/").lower()
    if not norm.endswith("/_internal/certifi/cacert.pem"):
        return False
    try:
        with open(abs_path, "rb") as f:
            conteudo = f.read()
        return b"PRIVATE KEY" not in conteudo
    except OSError:
        return False


def validar_pacote_cliente_limpo(pasta: str = PACOTE_CLIENTE_DIR, exigir_executaveis: bool = False) -> bool:
    """
    Auditoria anti-vazamento e integridade de dist/Pacote_Cliente/:
    - Permite explicitamente AssistenteInstalacao.exe, AtualizadorEstoque.exe,
      ServidorEstoque/, PainelKanban/, .env.example e o bundle público _internal/certifi/cacert.pem.
    - Bloqueia estritamente qualquer código-fonte .py legível, _fornecedor_privado/,
      clientes_emitidos.json, chaves *.pem / *.key, backups/, logs sistema.log*
      e qualquer arquivo .env pré-preenchido.
    """
    if not os.path.isdir(pasta):
        raise FileNotFoundError(f"Diretório do pacote cliente não encontrado: {pasta}")

    violacoes: List[str] = []
    for raiz, dirs, arquivos in os.walk(pasta):
        for d in dirs:
            if d.lower() in PASTAS_PROIBIDAS:
                violacoes.append(os.path.relpath(os.path.join(raiz, d), pasta))
        for arq in arquivos:
            arq_low = arq.lower()
            abs_arq = os.path.join(raiz, arq)
            rel = os.path.relpath(abs_arq, pasta)
            if arq_low in ARQUIVOS_PERMITIDOS_RAIZ_PACOTE and os.path.abspath(raiz) == os.path.abspath(pasta):
                continue
            if arq_low.endswith(".pem") and _eh_bundle_ca_publico_certifi(rel, abs_arq):
                continue
            if (
                arq_low in ARQUIVOS_PROIBIDOS_EXATOS
                or (arq_low.startswith(".env.") and arq_low != ".env.example")
                or arq_low.endswith(EXTENSOES_PROIBIDAS)
                or arq_low.startswith("sistema.log")
            ):
                violacoes.append(rel)

    if violacoes:
        raise RuntimeError(
            "BLOQUEIO ANTI-VAZAMENTO em Pacote_Cliente: arquivos/pastas proibidos detectados: "
            + ", ".join(sorted(violacoes))
        )

    if exigir_executaveis:
        exes = [
            os.path.join(pasta, "ServidorEstoque", "ServidorEstoque.exe"),
            os.path.join(pasta, "PainelKanban", "PainelKanban.exe"),
            os.path.join(pasta, "AtualizadorEstoque.exe"),
            os.path.join(pasta, "AssistenteInstalacao.exe"),
            os.path.join(pasta, "DesinstaladorSistema.exe"),
            os.path.join(pasta, ".env.example"),
        ]
        ausentes = [p for p in exes if not os.path.isfile(p) or os.path.getsize(p) <= 0]
        if ausentes:
            raise FileNotFoundError(f"Artefatos obrigatórios ausentes ou vazios: {ausentes}")

    return True


def validar_artefatos() -> None:
    esperados = [
        os.path.join(PACOTE_CLIENTE_DIR, "ServidorEstoque", "ServidorEstoque.exe"),
        os.path.join(PACOTE_CLIENTE_DIR, "PainelKanban", "PainelKanban.exe"),
        os.path.join(PACOTE_CLIENTE_DIR, "AtualizadorEstoque.exe"),
        os.path.join(PACOTE_CLIENTE_DIR, "AssistenteInstalacao.exe"),
        os.path.join(PACOTE_CLIENTE_DIR, "DesinstaladorSistema.exe"),
        os.path.join(PACOTE_CLIENTE_DIR, ".env.example"),
    ]
    print("\n" + "=" * 72)
    print("RESUMO DOS ARTEFATOS GERADOS EM ./dist/Pacote_Cliente/")
    print("=" * 72)
    faltantes = []
    for caminho in esperados:
        if os.path.isfile(caminho) and os.path.getsize(caminho) > 0:
            tam_mb = os.path.getsize(caminho) / (1024 * 1024)
            print(f"  [OK] {os.path.relpath(caminho, ROOT_DIR)} ({tam_mb:.2f} MB)")
        else:
            print(f"  [ERRO] AUSENTE OU VAZIO: {caminho}")
            faltantes.append(caminho)

    if faltantes:
        raise FileNotFoundError(f"Artefatos ausentes após build: {faltantes}")

    validar_pacote_cliente_limpo(PACOTE_CLIENTE_DIR, exigir_executaveis=True)
    print(
        "[+] validar_pacote_cliente_limpo('dist/Pacote_Cliente') aprovado "
        "(0 .py, 0 .env, 0 .pem, 0 _fornecedor_privado, 0 clientes_emitidos.json)."
    )


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Build de produção protegido dos 4 executáveis Windows (Maancore).")
    parser.add_argument(
        "--only-wizard",
        action="store_true",
        help="Compila apenas AssistenteInstalacao.exe a partir de build/obfuscated/.",
    )
    parser.add_argument(
        "--only-kanban",
        action="store_true",
        help="Recompila apenas PainelKanban.exe a partir de build/obfuscated/ e revalida Pacote_Cliente.",
    )
    parser.add_argument(
        "--only-updater",
        action="store_true",
        help="Recompila apenas AtualizadorEstoque.exe a partir de build/obfuscated/ e revalida Pacote_Cliente.",
    )
    parser.add_argument(
        "--only-uninstaller",
        action="store_true",
        help="Compila apenas DesinstaladorSistema.exe a partir de build/obfuscated/ e revalida Pacote_Cliente.",
    )
    args = parser.parse_args(argv)

    parcial = args.only_wizard or args.only_kanban or args.only_updater or args.only_uninstaller
    limpar_diretorios_build(apenas_wizard=parcial)
    garantir_icones_maancore()
    os.makedirs(os.path.join(BUILD_DIR, "specs"), exist_ok=True)
    gerar_version_file_windows(
        nome_exe="Maancore3DPrintFarm",
        descricao=DEFAULT_FILE_DESCRIPTION,
        caminho_saida=VERSION_INFO_PATH,
    )
    print(f"[+] Metadados PE Maancore gerados: {VERSION_INFO_PATH}")

    modo_prot = preparar_codigo_ofuscado()
    launchers = _criar_launchers_stubs()
    print(f"[*] Modo de proteção ativo: {modo_prot}")

    if args.only_kanban:
        kanban_dir = os.path.join(PACOTE_CLIENTE_DIR, "PainelKanban")
        if os.path.isdir(kanban_dir):
            shutil.rmtree(kanban_dir)
        build_painel_kanban(launchers["kanban"])
    elif args.only_updater:
        build_atualizador_estoque(launchers["atualizador"])
    elif args.only_wizard:
        build_assistente_instalacao(launchers["assistente"])
    elif args.only_uninstaller:
        build_desinstalador_sistema(launchers["desinstalador"])
    else:
        build_servidor_estoque(launchers["servidor"])
        build_painel_kanban(launchers["kanban"])
        build_atualizador_estoque(launchers["atualizador"])
        build_assistente_instalacao(launchers["assistente"])
        build_desinstalador_sistema(launchers["desinstalador"])

    copiar_env_example()
    validar_artefatos()
    print("\n[+] Build completo de produção dos 5 executáveis Maancore concluído com sucesso!")


if __name__ == "__main__":
    main()
