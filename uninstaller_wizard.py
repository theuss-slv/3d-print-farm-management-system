"""
Desinstalador Completo Automatizado (uninstaller_wizard.py -> DesinstaladorSistema.exe)
Maancore — Sistema 3D Print Farm

Remove integralmente o sistema e o PostgreSQL local sem busca manual de pastas:
- Trava dupla de segurança: checkbox de confirmação + digitação exata de 'DESINSTALAR'.
- Sequência automatizada em 4 etapas com barra de progresso e log em tempo real:
  1. Encerra processos ativos (ServidorEstoque.exe, PainelKanban.exe, AtualizadorEstoque.exe).
  2. Remove atalhos da Área de Trabalho, Menu Iniciar, Startup, Registro Run e regras de Firewall.
  3. Detecta, encerra, remove serviços e desinstala completamente o PostgreSQL + pastas Program Files/ProgramData.
  4. Remove toda a pasta de instalação (binários, .env, license.lic, backups, logs) e agenda
     script temporário em %TEMP% (espera 2s após saída) para auto-exclusão do próprio .exe e pasta raiz.
"""

import ctypes
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import winreg
except ImportError:
    winreg = None

try:
    from config import (
        APP_COPYRIGHT,
        APP_NAME,
        APP_VERSION,
        BRAND_DISPLAY,
        COR_BORDA,
        COR_DESTAQUE,
        COR_DESTAQUE_HOVER,
        COR_FUNDO,
        COR_PERIGO,
        COR_PERIGO_HOVER,
        COR_PRIMARIA,
        COR_PRIMARIA_HOVER,
        COR_SUCESSO,
        COR_SUPERFICIE,
        COR_SUPERFICIE_2,
        COR_TEXTO,
        COR_TEXTO_SUAVE,
        RESOURCE_DIR,
    )
except Exception:
    APP_NAME = "Sistema 3D Print Farm"
    APP_VERSION = "2.0.0"
    BRAND_DISPLAY = "maancore"
    APP_COPYRIGHT = "Copyright (c) 2026 Maancore. Todos os direitos reservados."
    COR_PRIMARIA = "#0F766E"
    COR_PRIMARIA_HOVER = "#115E59"
    COR_DESTAQUE = "#EA580C"
    COR_DESTAQUE_HOVER = "#C2410C"
    COR_FUNDO = "#F4F7F6"
    COR_SUPERFICIE = "#FFFFFF"
    COR_SUPERFICIE_2 = "#F8FAFC"
    COR_BORDA = "#CBD5E1"
    COR_TEXTO = "#0F172A"
    COR_TEXTO_SUAVE = "#475569"
    COR_PERIGO = "#DC2626"
    COR_PERIGO_HOVER = "#B91C1C"
    COR_SUCESSO = "#16A34A"
    RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


PALAVRA_CONFIRMACAO = "DESINSTALAR"
TEXTO_CHECKBOX_CONFIRMACAO = (
    "Confirmo que desejo apagar permanentemente todo o sistema, banco de dados e PostgreSQL"
)

PROCESSOS_SISTEMA = (
    "ServidorEstoque.exe",
    "PainelKanban.exe",
    "AtualizadorEstoque.exe",
)
PROCESSOS_POSTGRESQL = (
    "postgres.exe",
    "pg_ctl.exe",
    "pgAdmin4.exe",
)

ATALHOS_DESKTOP_PADRAO = (
    "Painel Kanban 3D.lnk",
    "ServidorEstoque3D.lnk",
    "Sistema 3D Print Farm.lnk",
    "Maancore 3D Print Farm.lnk",
)
ATALHOS_STARTUP_PADRAO = (
    "ServidorEstoque3D.lnk",
    "MaancoreServidor.lnk",
)
VALORES_REGISTRO_RUN = (
    "SistemaEstoque3D_Servidor",
    "MaancoreServidorEstoque",
    "Maancore3DPrintFarm",
)
REGRAS_FIREWALL_CONHECIDAS = (
    "Sistema Estoque 3D (Porta 5000)",
    "Maancore Sistema 3D (Porta 5000)",
    "Maancore ServidorEstoque (Porta 5000)",
)

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0
_CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0


def pode_habilitar_desinstalacao(confirmado: bool, texto_digitado: str) -> bool:
    """Trava dupla de segurança: exige checkbox marcado E digitação exata de 'DESINSTALAR'."""
    return bool(confirmado) and (texto_digitado or "").strip() == PALAVRA_CONFIRMACAO


def eh_administrador_windows() -> bool:
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def obter_diretorio_instalacao(base_dir: Optional[str] = None) -> str:
    """Resolve o diretório raiz da instalação do cliente onde DesinstaladorSistema.exe reside."""
    if base_dir:
        return os.path.abspath(base_dir)
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _eh_caminho_instalacao_seguro(pasta: str) -> bool:
    """
    Proteção contra exclusão catastrófica de pastas do sistema ou do perfil do usuário.
    Recusa unidades raiz (C:\\), Windows, Program Files, Users, Desktop, ou repositórios Git (.git).
    """
    if not pasta:
        return False
    norm = os.path.normcase(os.path.abspath(pasta)).rstrip("\\/")
    if len(norm) <= 3:  # ex: "c:" ou "/"
        return False

    proibidos = {
        os.path.normcase(os.path.abspath(p)).rstrip("\\/")
        for p in (
            os.environ.get("SystemRoot", r"C:\Windows"),
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("ProgramData", r"C:\ProgramData"),
            os.path.expanduser("~"),
            os.path.join(os.path.expanduser("~"), "Desktop"),
            os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop"),
            os.path.join(os.path.expanduser("~"), "Documents"),
            r"C:\Users",
        )
        if p
    }
    if norm in proibidos:
        return False
    if os.path.isdir(os.path.join(pasta, ".git")):
        return False
    return True


def _run_silencioso(cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _obter_pastas_atalhos_windows() -> Dict[str, List[str]]:
    pastas: Dict[str, List[str]] = {"desktop": [], "start_menu": [], "startup": []}
    if os.name != "nt":
        return pastas

    candidatos_desktop = [
        os.path.join(os.path.expanduser("~"), "Desktop"),
        os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop"),
        os.path.join(os.environ.get("PUBLIC", os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "Users", "Public")), "Desktop"),
    ]
    try:
        res = _run_silencioso(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"], timeout=8)
        desk_ps = (res.stdout or "").strip()
        if desk_ps:
            candidatos_desktop.insert(0, desk_ps)
    except Exception:
        pass
    pastas["desktop"] = list(dict.fromkeys(os.path.abspath(p) for p in candidatos_desktop if p and os.path.isdir(p)))

    appdata = os.environ.get("APPDATA", "")
    progdata = os.environ.get("ProgramData", r"C:\ProgramData")
    candidatos_menu = [
        os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(progdata, "Microsoft", "Windows", "Start Menu", "Programs"),
    ]
    pastas["start_menu"] = list(dict.fromkeys(os.path.abspath(p) for p in candidatos_menu if p and os.path.isdir(p)))

    candidatos_startup = [
        os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"),
        os.path.join(progdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"),
    ]
    pastas["startup"] = list(dict.fromkeys(os.path.abspath(p) for p in candidatos_startup if p and os.path.isdir(p)))
    return pastas


def descobrir_servicos_postgresql() -> List[str]:
    """Detecta serviços Windows do PostgreSQL (postgresql*) via Registro e 'sc query'."""
    servicos = set()
    if os.name != "nt":
        return []

    # 1. Registro HKLM\SYSTEM\CurrentControlSet\Services
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services") as key:
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if sub.lower().startswith("postgresql"):
                        servicos.add(sub)
        except OSError:
            pass

        # 2. Registro HKLM\SOFTWARE\PostgreSQL\Services
        for reg_path in (r"SOFTWARE\PostgreSQL\Services", r"SOFTWARE\WOW6432Node\PostgreSQL\Services"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
                    idx = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(key, idx)
                            idx += 1
                        except OSError:
                            break
                        if sub:
                            servicos.add(sub)
            except OSError:
                pass

    # 3. Fallback via sc query state= all
    try:
        res = _run_silencioso(["sc", "query", "state=", "all"], timeout=15)
        for linha in (res.stdout or "").splitlines():
            m = re.match(r"^\s*SERVICE_NAME\s*:\s*(\S+)", linha, flags=re.IGNORECASE)
            if m and m.group(1).lower().startswith("postgresql"):
                servicos.add(m.group(1))
    except Exception:
        pass

    return sorted(servicos)


def descobrir_instalacoes_postgresql() -> Tuple[List[str], List[str]]:
    """
    Detecta diretórios de instalação/dados do PostgreSQL e executáveis uninstall-postgresql.exe
    via Registro (HKLM\\SOFTWARE\\PostgreSQL) e pastas padrão em Program Files / ProgramData.
    Retorna (desinstaladores_exe, diretorios_pg).
    """
    desinstaladores = set()
    diretorios = set()

    if os.name == "nt" and winreg is not None:
        for base_reg in (
            r"SOFTWARE\PostgreSQL\Installations",
            r"SOFTWARE\WOW6432Node\PostgreSQL\Installations",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_reg) as root_k:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(root_k, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(root_k, sub_name) as sub_k:
                                for val_name in ("Base Directory", "Data Directory"):
                                    try:
                                        val, _ = winreg.QueryValueEx(sub_k, val_name)
                                        if val and os.path.exists(str(val)):
                                            abs_val = os.path.abspath(str(val))
                                            diretorios.add(abs_val)
                                            uninst = os.path.join(abs_val, "uninstall-postgresql.exe")
                                            if os.path.isfile(uninst):
                                                desinstaladores.add(uninst)
                                    except OSError:
                                        pass
                        except OSError:
                            pass
            except OSError:
                pass

    raizes_pg = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "PostgreSQL"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "PostgreSQL"),
        os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "PostgreSQL"),
    ]
    for raiz in raizes_pg:
        if os.path.isdir(raiz):
            abs_r = os.path.abspath(raiz)
            diretorios.add(abs_r)
            for cand in glob.glob(os.path.join(abs_r, "*", "uninstall-postgresql.exe")):
                if os.path.isfile(cand):
                    desinstaladores.add(os.path.abspath(cand))
            uninst_raiz = os.path.join(abs_r, "uninstall-postgresql.exe")
            if os.path.isfile(uninst_raiz):
                desinstaladores.add(os.path.abspath(uninst_raiz))

    return sorted(desinstaladores), sorted(diretorios)


def descobrir_regras_firewall() -> List[str]:
    """Identifica regras de Firewall do Windows criadas para o sistema (Maancore* / Sistema Estoque 3D / porta 5000)."""
    regras = set(REGRAS_FIREWALL_CONHECIDAS)
    if os.name != "nt":
        return sorted(regras)

    try:
        res = _run_silencioso(["netsh", "advfirewall", "firewall", "show", "rule", "name=all"], timeout=15)
        regra_atual = ""
        for linha in (res.stdout or "").splitlines():
            m_nome = re.match(r"^\s*(?:Rule Name|Nome da Regra)\s*:\s*(.+)$", linha, flags=re.IGNORECASE)
            if m_nome:
                regra_atual = m_nome.group(1).strip()
                low = regra_atual.lower()
                if low.startswith("maancore") or "estoque 3d" in low or "servidorestoque" in low:
                    regras.add(regra_atual)
    except Exception:
        pass
    return sorted(regras)


def descobrir_alvos_desinstalacao(
    base_dir: Optional[str] = None,
    incluir_sistema: bool = True,
) -> Dict[str, Any]:
    """
    Modo somente-leitura (dry-run safe): descobre todos os processos, atalhos, entradas de Startup,
    regras de Firewall, serviços/diretórios PostgreSQL e diretório da aplicação sem apagar nenhum arquivo.
    """
    pasta_inst = obter_diretorio_instalacao(base_dir)
    alvos_atalhos: List[str] = []
    reg_autostart: List[str] = []
    regras_fw: List[str] = []
    pg_servicos: List[str] = []
    pg_uninst: List[str] = []
    pg_dirs: List[str] = []

    if incluir_sistema:
        pastas_sh = _obter_pastas_atalhos_windows()
        for d in pastas_sh["desktop"]:
            for nome_lnk in ATALHOS_DESKTOP_PADRAO:
                p = os.path.join(d, nome_lnk)
                if os.path.isfile(p):
                    alvos_atalhos.append(p)
            for p in glob.glob(os.path.join(d, "Maancore*.lnk")):
                if os.path.isfile(p) and p not in alvos_atalhos:
                    alvos_atalhos.append(p)

        for sm in pastas_sh["start_menu"]:
            for padrao in ("Maancore*", "Sistema 3D*", "Painel Kanban 3D*"):
                for p in glob.glob(os.path.join(sm, padrao)):
                    if os.path.exists(p) and p not in alvos_atalhos:
                        alvos_atalhos.append(p)

        for st in pastas_sh["startup"]:
            for nome_lnk in ATALHOS_STARTUP_PADRAO:
                p = os.path.join(st, nome_lnk)
                if os.path.isfile(p) and p not in alvos_atalhos:
                    alvos_atalhos.append(p)

        if os.name == "nt" and winreg is not None:
            chave_run = r"Software\Microsoft\Windows\CurrentVersion\Run"
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, chave_run, 0, winreg.KEY_READ) as key:
                    idx = 0
                    while True:
                        try:
                            nome_val, val_data, _ = winreg.EnumValue(key, idx)
                            idx += 1
                        except OSError:
                            break
                        low_n = str(nome_val).lower()
                        low_v = str(val_data).lower()
                        if (
                            nome_val in VALORES_REGISTRO_RUN
                            or low_n.startswith("maancore")
                            or "servidorestoque" in low_v
                            or "painelkanban" in low_v
                        ):
                            reg_autostart.append(str(nome_val))
            except OSError:
                pass

        regras_fw = descobrir_regras_firewall()
        pg_servicos = descobrir_servicos_postgresql()
        pg_uninst, pg_dirs = descobrir_instalacoes_postgresql()

    itens_app: List[str] = []
    if os.path.isdir(pasta_inst):
        for nome in (
            "ServidorEstoque",
            "PainelKanban",
            "AtualizadorEstoque.exe",
            "AssistenteInstalacao.exe",
            "DesinstaladorSistema.exe",
            ".env",
            ".env.example",
            "license.lic",
            "revogados.json",
            "backups",
            "Requisicoes_Exportadas",
            "Requisicoes_Rede",
            "sistema.log",
        ):
            cand = os.path.join(pasta_inst, nome)
            if os.path.exists(cand):
                itens_app.append(cand)

    return {
        "pasta_instalacao": pasta_inst,
        "pasta_segura_para_remocao": _eh_caminho_instalacao_seguro(pasta_inst),
        "itens_instalacao_detectados": itens_app,
        "processos": list(PROCESSOS_SISTEMA),
        "atalhos": sorted(set(alvos_atalhos)),
        "registro_autostart": sorted(set(reg_autostart)),
        "regras_firewall": regras_fw,
        "postgresql_servicos": pg_servicos,
        "postgresql_desinstaladores": pg_uninst,
        "postgresql_diretorios": pg_dirs,
    }


def _forcar_remocao_pasta(caminho: str) -> Tuple[bool, str]:
    if not os.path.exists(caminho):
        return True, "Já inexistente"
    try:
        if os.path.isfile(caminho) or os.path.islink(caminho):
            os.chmod(caminho, 0o777)
            os.remove(caminho)
            return True, "Arquivo removido"
        shutil.rmtree(caminho, ignore_errors=False)
        return True, "Diretório removido"
    except Exception:
        if os.name == "nt":
            try:
                _run_silencioso(["cmd", "/c", "rmdir", "/s", "/q", caminho], timeout=30)
            except Exception:
                pass
        if not os.path.exists(caminho):
            return True, "Removido via rmdir"
        return False, f"Ainda bloqueado (será removido na limpeza final): {caminho}"


ITENS_INSTALACAO_MAANCORE = {
    "servidorestoque",
    "painelkanban",
    "assistenteinstalacao.exe",
    "atualizadorestoque.exe",
    "desinstaladorsistema.exe",
    ".env",
    ".env.example",
    "license.lic",
    "assets",
    "templates",
    "static",
    "core",
    "scripts",
}
SERVICOS_POSTGRESQL_MAANCORE_PREFIXOS = ("postgresql-estoque", "maancore-postgres")


def _eh_item_instalacao_maancore(nome_item: str, remover_backups: bool = False) -> bool:
    """Allowlist estrita dos arquivos/pastas pertencentes à instalação do Maancore (C7)."""
    low = (nome_item or "").strip().lower()
    if not low:
        return False
    if low == "backups":
        return bool(remover_backups)
    if low in ITENS_INSTALACAO_MAANCORE:
        return True
    if low.startswith("sistema.log"):
        return True
    return False


def _eh_servico_postgresql_maancore(nome_servico: str) -> bool:
    low = (nome_servico or "").strip().lower()
    return any(low == p or low.startswith(p) for p in SERVICOS_POSTGRESQL_MAANCORE_PREFIXOS)


def gerar_script_autoexclusao_temp(pasta_instalacao: str) -> str:
    """
    Cria um script .bat em %TEMP% que aguarda 2 segundos após a saída de DesinstaladorSistema.exe,
    remove apenas o próprio DesinstaladorSistema.exe e remove a pasta raiz somente se estiver vazia.
    """
    pasta_abs = os.path.abspath(pasta_instalacao)
    if not _eh_caminho_instalacao_seguro(pasta_abs):
        raise ValueError(f"Recusado agendar auto-exclusão para caminho protegido: {pasta_abs}")

    exe_desinst = os.path.join(pasta_abs, "DesinstaladorSistema.exe")
    bat_path = os.path.join(tempfile.gettempdir(), f"maancore_uninstall_cleanup_{os.getpid()}.bat")
    conteudo = (
        "@echo off\r\n"
        "chcp 65001 >nul 2>&1\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        "for /l %%i in (1,1,4) do (\r\n"
        f'    if exist "{exe_desinst}" del /f /q "{exe_desinst}" >nul 2>&1\r\n'
        f'    if exist "{pasta_abs}" rmdir "{pasta_abs}" >nul 2>&1\r\n'
        "    timeout /t 1 /nobreak >nul\r\n"
        ")\r\n"
        'del /f /q "%~f0" >nul 2>&1\r\n'
    )
    with open(bat_path, "w", encoding="utf-8") as fh:
        fh.write(conteudo)
    return bat_path


def executar_desinstalacao_completa(
    base_dir: Optional[str] = None,
    dry_run: bool = False,
    callback_progresso: Optional[Callable[[float, str], None]] = None,
    callback_log: Optional[Callable[[str], None]] = None,
    agendar_autoexclusao: bool = True,
    remover_postgresql: bool = False,
    remover_backups: bool = False,
) -> Dict[str, Any]:
    """
    Executa a sequência completa de desinstalação em 4 etapas (ou apenas simula se dry_run=True).
    """
    def _log(msg: str) -> None:
        if callback_log:
            callback_log(msg)

    def _prog(valor: float, etapa: str) -> None:
        if callback_progresso:
            callback_progresso(valor, etapa)

    alvos = descobrir_alvos_desinstalacao(base_dir=base_dir, incluir_sistema=True)
    resumo: Dict[str, Any] = {
        "dry_run": dry_run,
        "alvos": alvos,
        "script_autoexclusao": None,
        "avisos": [],
    }

    if dry_run:
        _prog(1.0, "Simulação (dry-run) concluída — nenhum arquivo foi removido.")
        _log(f"[DRY-RUN] Pasta alvo: {alvos['pasta_instalacao']} (segura={alvos['pasta_segura_para_remocao']})")
        _log(f"[DRY-RUN] Serviços PostgreSQL detectados: {alvos['postgresql_servicos']}")
        _log(f"[DRY-RUN] Pastas PostgreSQL detectadas: {alvos['postgresql_diretorios']}")
        return resumo

    # ------------------------------------------------------------------
    # ETAPA 1: ENCERRAR PROCESSOS EM EXECUÇÃO
    # ------------------------------------------------------------------
    _prog(0.10, "Etapa 1/4 — Encerrando processos do sistema...")
    _log("[1/4] Encerrando processos ativos do sistema...")
    if os.name == "nt":
        for proc in PROCESSOS_SISTEMA:
            try:
                _run_silencioso(["taskkill", "/F", "/IM", proc, "/T"], timeout=15)
                _log(f"  ✓ Comando de encerramento enviado: {proc}")
            except Exception as exc:
                _log(f"  ! Aviso ao encerrar {proc}: {exc}")
        time.sleep(0.8)
    _prog(0.25, "Etapa 1/4 concluída.")

    # ------------------------------------------------------------------
    # ETAPA 2: ATALHOS, STARTUP E FIREWALL DO WINDOWS
    # ------------------------------------------------------------------
    _prog(0.30, "Etapa 2/4 — Removendo atalhos, Startup e regras de Firewall...")
    _log("[2/4] Limpando atalhos (Área de Trabalho, Menu Iniciar, Startup), Registro Run e Firewall...")

    for atalho in alvos["atalhos"]:
        ok, msg = _forcar_remocao_pasta(atalho)
        _log(f"  {'✓' if ok else '!'} Atalho: {atalho} ({msg})")

    if os.name == "nt" and winreg is not None:
        chave_run = r"Software\Microsoft\Windows\CurrentVersion\Run"
        nomes_run = sorted(set(list(VALORES_REGISTRO_RUN) + alvos["registro_autostart"]))
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, chave_run, 0, winreg.KEY_SET_VALUE) as key:
                for nome_val in nomes_run:
                    try:
                        winreg.DeleteValue(key, nome_val)
                        _log(f"  ✓ Auto-start removido do Registro: {nome_val}")
                    except FileNotFoundError:
                        pass
        except OSError as exc:
            _log(f"  ! Aviso ao limpar Registro Run: {exc}")

    if os.name == "nt":
        for regra in alvos["regras_firewall"]:
            try:
                res_fw = _run_silencioso(
                    ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={regra}"],
                    timeout=15,
                )
                if res_fw.returncode == 0:
                    _log(f"  ✓ Regra de Firewall removida: {regra}")
            except Exception as exc:
                _log(f"  ! Aviso ao remover regra de Firewall '{regra}': {exc}")
    _prog(0.45, "Etapa 2/4 concluída.")

    # ------------------------------------------------------------------
    # ETAPA 3: POSTGRESQL (OPCIONAL E RESTRITO AO SERVIÇO DO MAANCORE — C7)
    # ------------------------------------------------------------------
    _prog(0.50, "Etapa 3/4 — Verificando serviço PostgreSQL do Maancore...")
    if remover_postgresql and os.name == "nt":
        _log("[3/4] Removendo exclusivamente serviços PostgreSQL dedicados ao Maancore...")
        servicos_maancore = [s for s in alvos["postgresql_servicos"] if _eh_servico_postgresql_maancore(s)]
        for svc in servicos_maancore:
            try:
                _run_silencioso(["sc", "stop", svc], timeout=25)
                time.sleep(1.0)
                _run_silencioso(["sc", "delete", svc], timeout=15)
                _log(f"  ✓ Serviço Windows Maancore removido: {svc}")
            except Exception as exc:
                _log(f"  ! Aviso ao remover serviço {svc}: {exc}")
        if not servicos_maancore:
            _log("  • Nenhum serviço PostgreSQL exclusivo do Maancore encontrado; demais instâncias preservadas.")
    else:
        _log("[3/4] PostgreSQL preservado por segurança (remover_postgresql=False).")
    _prog(0.80, "Etapa 3/4 concluída.")

    # ------------------------------------------------------------------
    # ETAPA 4: REMOÇÃO SELETIVA DA INSTALAÇÃO MAANCORE (ALLOWLIST — C7)
    # ------------------------------------------------------------------
    _prog(0.85, "Etapa 4/4 — Removendo arquivos da instalação Maancore...")
    pasta_inst = alvos["pasta_instalacao"]
    _log(f"[4/4] Removendo exclusivamente itens Maancore em: {pasta_inst}")

    if not _eh_caminho_instalacao_seguro(pasta_inst):
        aviso = f"Diretório '{pasta_inst}' bloqueado pela trava de segurança anti-exclusão acidental."
        resumo["avisos"].append(aviso)
        _log(f"  ⚠️ {aviso}")
        _prog(1.0, "Concluído com aviso de segurança de diretório.")
        return resumo

    exe_atual = os.path.abspath(sys.executable).lower() if getattr(sys, "frozen", False) else ""
    removidos: List[str] = []
    preservados: List[str] = []
    if os.path.isdir(pasta_inst):
        for item in sorted(os.listdir(pasta_inst)):
            alvo_item = os.path.join(pasta_inst, item)
            if exe_atual and os.path.abspath(alvo_item).lower() == exe_atual:
                continue
            if not _eh_item_instalacao_maancore(item, remover_backups=remover_backups):
                preservados.append(item)
                _log(f"  🛡️ Preservado (fora do escopo Maancore): {item}")
                continue
            ok, msg = _forcar_remocao_pasta(alvo_item)
            if ok:
                removidos.append(item)
            _log(f"  {'✓' if ok else '•'} {item}: {msg}")
    resumo["removidos"] = removidos
    resumo["preservados"] = preservados

    if agendar_autoexclusao and os.name == "nt":
        bat_path = gerar_script_autoexclusao_temp(pasta_inst)
        resumo["script_autoexclusao"] = bat_path
        _log(f"  ✓ Script de auto-exclusão preparado em %TEMP%: {bat_path}")

    _prog(1.0, "Desinstalação concluída! Finalizando limpeza da pasta raiz...")
    return resumo


def lancar_script_autoexclusao(bat_path: Optional[str]) -> None:
    """Inicia o script temporário de auto-exclusão em modo desanexado imediatamente antes de sair."""
    if not bat_path or not os.path.isfile(bat_path) or os.name != "nt":
        return
    try:
        subprocess.Popen(
            ["cmd", "/c", bat_path],
            cwd=tempfile.gettempdir(),
            creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW,
            close_fds=True,
        )
    except Exception:
        pass


def iniciar_desinstalador_gui() -> None:
    """Abre a interface gráfica do Desinstalador Completo Automatizado (CustomTkinter + Maancore)."""
    import customtkinter as ctk
    import tkinter.messagebox as messagebox

    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("green")

    app = ctk.CTk()
    app.title(f"🗑️ Desinstalador Completo — {APP_NAME}")
    app.geometry("700x640")
    app.minsize(640, 580)
    app.configure(fg_color=COR_FUNDO)

    # Aplica ícone Maancore na janela se disponível
    for base_ico in (RESOURCE_DIR, obter_diretorio_instalacao()):
        ico_path = os.path.join(base_ico, "assets", "app.ico")
        if os.path.isfile(ico_path):
            try:
                app.iconbitmap(ico_path)
                break
            except Exception:
                pass

    # Cabeçalho (tema Petrol Emerald / Alerta Destrutivo)
    topo = ctk.CTkFrame(app, fg_color=COR_PRIMARIA, corner_radius=0, height=74)
    topo.pack(fill="x")
    ctk.CTkLabel(
        topo,
        text=f"🗑️ Desinstalador Completo — {APP_NAME}",
        font=("Arial", 18, "bold"),
        text_color="#FFFFFF",
    ).pack(anchor="w", padx=20, pady=(12, 2))
    admin_txt = "Privilégios de Administrador ativos (UAC)" if eh_administrador_windows() else "Aviso: execute como Administrador para remover serviços/Firewall"
    ctk.CTkLabel(
        topo,
        text=f"v{APP_VERSION} · {admin_txt}",
        font=("Arial", 11),
        text_color="#CCFBF1",
    ).pack(anchor="w", padx=20, pady=(0, 10))

    corpo = ctk.CTkFrame(app, fg_color=COR_SUPERFICIE, border_color=COR_BORDA, border_width=1, corner_radius=12)
    corpo.pack(fill="both", expand=True, padx=18, pady=(14, 10))

    # Aviso de ação irreversível + resumo do que será removido
    card_aviso = ctk.CTkFrame(corpo, fg_color="#FEF2F2", border_color=COR_PERIGO, border_width=1, corner_radius=10)
    card_aviso.pack(fill="x", padx=16, pady=(14, 10))
    ctk.CTkLabel(
        card_aviso,
        text="⚠️ ATENÇÃO — REMOÇÃO PERMANENTE E IRREVERSÍVEL",
        font=("Arial", 13, "bold"),
        text_color="#991B1B",
    ).pack(anchor="w", padx=14, pady=(10, 4))

    pasta_alvo = obter_diretorio_instalacao()
    ctk.CTkLabel(
        card_aviso,
        text=(
            "Esta operação encerrará e apagará permanentemente:\n"
            "• Todos os executáveis do sistema (ServidorEstoque, PainelKanban, Atualizador, Assistente)\n"
            "• Configurações (.env), licença (license.lic), backups locais e logs\n"
            "• Atalhos da Área de Trabalho, Menu Iniciar, Startup do Windows e regras de Firewall (porta 5000)\n"
            "• Serviço Windows, bancos de dados e instalação completa do PostgreSQL local\n"
            f"• Pasta raiz da instalação: {pasta_alvo}"
        ),
        font=("Arial", 11),
        text_color="#7F1D1D",
        justify="left",
        wraplength=600,
    ).pack(anchor="w", padx=14, pady=(0, 10))

    # Trava dupla de segurança
    var_confirma = ctk.BooleanVar(value=False)

    def _atualizar_trava(*_args) -> None:
        ok = pode_habilitar_desinstalacao(var_confirma.get(), ent_palavra.get())
        btn_desinstalar.configure(
            state="normal" if ok else "disabled",
            fg_color=COR_PERIGO if ok else COR_BORDA,
            text_color="#FFFFFF" if ok else COR_TEXTO_SUAVE,
        )

    chk_confirma = ctk.CTkCheckBox(
        corpo,
        text=TEXTO_CHECKBOX_CONFIRMACAO,
        variable=var_confirma,
        font=("Arial", 12, "bold"),
        text_color=COR_TEXTO,
        fg_color=COR_PERIGO,
        hover_color=COR_PERIGO_HOVER,
        command=_atualizar_trava,
    )
    chk_confirma.pack(anchor="w", padx=16, pady=(4, 8))

    row_confirm = ctk.CTkFrame(corpo, fg_color="transparent")
    row_confirm.pack(fill="x", padx=16, pady=(0, 10))
    ctk.CTkLabel(
        row_confirm,
        text=f"Digite {PALAVRA_CONFIRMACAO} para liberar:",
        font=("Arial", 12, "bold"),
        text_color=COR_PERIGO,
    ).pack(side="left", padx=(0, 10))
    ent_palavra = ctk.CTkEntry(
        row_confirm,
        placeholder_text=PALAVRA_CONFIRMACAO,
        width=220,
        height=34,
        fg_color=COR_SUPERFICIE_2,
        text_color=COR_TEXTO,
    )
    ent_palavra.pack(side="left")
    ent_palavra.bind("<KeyRelease>", _atualizar_trava)

    # Barra de progresso e log em tempo real
    lbl_etapa = ctk.CTkLabel(
        corpo,
        text="Aguardando confirmação dupla para iniciar.",
        font=("Arial", 11, "bold"),
        text_color=COR_PRIMARIA,
    )
    lbl_etapa.pack(anchor="w", padx=16, pady=(2, 4))

    barra = ctk.CTkProgressBar(corpo, height=14, progress_color=COR_DESTAQUE)
    barra.set(0.0)
    barra.pack(fill="x", padx=16, pady=(0, 8))

    txt_log = ctk.CTkTextbox(
        corpo,
        font=("Consolas", 10),
        height=175,
        fg_color=COR_SUPERFICIE_2,
        text_color=COR_TEXTO,
        wrap="word",
    )
    txt_log.pack(fill="both", expand=True, padx=16, pady=(0, 12))
    txt_log.insert("1.0", f"Pronto. Pasta de instalação detectada: {pasta_alvo}\n")
    txt_log.configure(state="disabled")

    def _append_log(linha: str) -> None:
        def _ui():
            if not txt_log.winfo_exists():
                return
            txt_log.configure(state="normal")
            txt_log.insert("end", linha + "\n")
            txt_log.see("end")
            txt_log.configure(state="disabled")

        app.after(0, _ui)

    def _set_progresso(val: float, texto: str) -> None:
        def _ui():
            if barra.winfo_exists():
                barra.set(max(0.0, min(1.0, float(val))))
            if lbl_etapa.winfo_exists():
                lbl_etapa.configure(text=texto)

        app.after(0, _ui)

    def acao_desinstalar() -> None:
        if not pode_habilitar_desinstalacao(var_confirma.get(), ent_palavra.get()):
            return
        if not messagebox.askyesno(
            "Última Confirmação",
            "Tem certeza absoluta que deseja remover permanentemente TODO o sistema, "
            "o banco de dados e o PostgreSQL deste computador?",
            icon="warning",
        ):
            return

        btn_desinstalar.configure(state="disabled", text="⏳ Desinstalando...")
        btn_cancelar.configure(state="disabled")
        chk_confirma.configure(state="disabled")
        ent_palavra.configure(state="disabled")

        def _worker():
            try:
                res = executar_desinstalacao_completa(
                    base_dir=pasta_alvo,
                    dry_run=False,
                    callback_progresso=_set_progresso,
                    callback_log=_append_log,
                    agendar_autoexclusao=True,
                )
                bat_cleanup = res.get("script_autoexclusao")

                def _concluir():
                    avisos = res.get("avisos") or []
                    if avisos:
                        messagebox.showwarning(
                            "Desinstalação Concluída com Avisos",
                            "Processo concluído com avisos:\n\n" + "\n".join(avisos),
                        )
                    else:
                        messagebox.showinfo(
                            "Desinstalação Concluída",
                            "O sistema e o PostgreSQL foram removidos com sucesso.\n"
                            "Esta janela será fechada e a pasta raiz será apagada automaticamente em 2 segundos.",
                        )
                    lancar_script_autoexclusao(bat_cleanup)
                    app.destroy()

                app.after(0, _concluir)
            except Exception as exc:
                def _erro():
                    messagebox.showerror("Erro na Desinstalação", f"Ocorreu um erro:\n{exc}")
                    btn_cancelar.configure(state="normal")
                    _atualizar_trava()

                app.after(0, _erro)

        threading.Thread(target=_worker, daemon=True, name="UninstallWorker").start()

    rodape = ctk.CTkFrame(corpo, fg_color="transparent")
    rodape.pack(fill="x", padx=16, pady=(0, 14))

    btn_desinstalar = ctk.CTkButton(
        rodape,
        text="🗑️ Desinstalar Tudo Agora",
        font=("Arial", 13, "bold"),
        fg_color=COR_BORDA,
        hover_color=COR_PERIGO_HOVER,
        text_color=COR_TEXTO_SUAVE,
        height=40,
        state="disabled",
        command=acao_desinstalar,
    )
    btn_desinstalar.pack(side="left", fill="x", expand=True, padx=(0, 10))

    btn_cancelar = ctk.CTkButton(
        rodape,
        text="Cancelar",
        font=("Arial", 12, "bold"),
        fg_color=COR_SUPERFICIE_2,
        text_color=COR_TEXTO,
        hover_color=COR_BORDA,
        width=120,
        height=40,
        command=app.destroy,
    )
    btn_cancelar.pack(side="right")

    # Assinatura discreta Maancore no canto inferior direito
    barra_wm = ctk.CTkFrame(app, fg_color="transparent")
    barra_wm.pack(fill="x", padx=18, pady=(0, 8))
    ctk.CTkLabel(
        barra_wm,
        text=f"{BRAND_DISPLAY} · {APP_COPYRIGHT}",
        font=("Arial", 9),
        text_color=COR_TEXTO_SUAVE,
    ).pack(side="right")

    app.mainloop()


if __name__ == "__main__":
    iniciar_desinstalador_gui()
