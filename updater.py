"""
Atualizador Seguro Zero-Friction (updater.py -> AtualizadorEstoque.exe)
Maancore — Sistema 3D Print Farm

Fluxo automático ao dar duplo clique em AtualizadorEstoque.exe no servidor cliente:
1. Verifica se existe um arquivo local 'Maancore_Update_*.zip' no diretório atual (modo offline).
2. Caso contrário, consulta a última Release no GitHub (GITHUB_RELEASE_REPO + token opcional
   GITHUB_RELEASE_TOKEN no .env), compara com APP_VERSION, baixa o .zip e valida o SHA-256
   contra manifest.json.
3. Encerra ServidorEstoque.exe e PainelKanban.exe de forma segura.
4. Gera snapshot de backup datado em backups/ antes de qualquer alteração.
5. Extrai os binários atualizados preservando ESTRITAMENTE:
   .env, license.lic, backups/, Requisicoes_Exportadas/, Requisicoes_Rede/ e sistema.log*.
6. Executa migrações não-destrutivas de banco (migrations.aplicar_migracoes_automaticas()).
7. Reinicia ServidorEstoque.exe (e PainelKanban.exe caso estivesse em execução).
"""

import fnmatch
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple
import zipfile

from config import (
    APP_DIR,
    APP_VERSION,
    BRAND_DISPLAY,
    BRAND_SLOGAN,
    COR_BORDA,
    COR_DESTAQUE,
    COR_DESTAQUE_HOVER,
    COR_FUNDO,
    COR_PERIGO,
    COR_PRIMARIA,
    COR_PRIMARIA_HOVER,
    COR_SUCESSO,
    COR_SUPERFICIE,
    COR_SUPERFICIE_2,
    COR_TEXTO,
    COR_TEXTO_SUAVE,
    GITHUB_RELEASE_REPO,
    GITHUB_RELEASE_TOKEN,
    RESOURCE_DIR,
)

log = logging.getLogger("estoque.updater")

EXECUTAVEIS_GERENCIADOS = ("ServidorEstoque.exe", "PainelKanban.exe")

# Regras estritas de preservação: NUNCA sobrescrever credenciais, licença, backups, planilhas ou logs
ARQUIVOS_PRESERVADOS = {".env", "license.lic"}
PASTAS_PRESERVADAS = {"backups", "requisicoes_exportadas", "requisicoes_rede"}
PADROES_PRESERVADOS = ("sistema.log*",)


def _normalizar_segmento_win32(segmento: str) -> str:
    """
    Normaliza um segmento de caminho contra evasões Win32:
    - Remove sufixos NTFS Alternate Data Streams (ex.: '.env:$DATA').
    - Remove pontos e espaços finais (ex.: '.env.', '.env ', 'license.lic.').
    - Converte para minúsculas (case-insensitive Win32).
    """
    s = (segmento or "").strip()
    if ":" in s:
        s = s.split(":", 1)[0]
    s = s.rstrip(". ").strip()
    return s.lower()


def _normalizar_partes_relativas(rel_path: str) -> List[str]:
    limpo = (rel_path or "").replace("\\", "/").strip("/")
    if not limpo:
        return []
    return [p for p in limpo.split("/") if p and p != "."]


def _caminho_zip_eh_seguro(arcname: str) -> bool:
    """Valida se uma entrada de arquivo dentro do ZIP está livre de Zip-Slip, paths absolutos e ADS."""
    if not arcname:
        return False
    norm = arcname.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("~"):
        return False
    partes = [p for p in norm.split("/") if p]
    if not partes:
        return False
    for parte in partes:
        if parte in (".", "..") or ":" in parte or "\x00" in parte:
            return False
    return True


def deve_preservar_caminho(rel_path: str) -> bool:
    """
    Retorna True se o caminho relativo corresponder a qualquer arquivo ou diretório
    protegido que JAMAIS deve ser sobrescrito durante uma atualização (inclusive variações Win32).
    """
    partes = _normalizar_partes_relativas(rel_path)
    if not partes:
        return False

    partes_norm = [_normalizar_segmento_win32(p) for p in partes]
    nome_arquivo = partes_norm[-1]

    for parte in partes_norm:
        if parte in PASTAS_PRESERVADAS:
            return True

    if nome_arquivo in ARQUIVOS_PRESERVADOS:
        return True

    if nome_arquivo.startswith(".env.") and nome_arquivo != ".env.example":
        return True

    for padrao in PADROES_PRESERVADOS:
        if fnmatch.fnmatch(nome_arquivo, padrao.lower()):
            return True

    return False


def comparar_versoes_semver(v_remota: str, v_local: str) -> int:
    """
    Compara duas versões SemVer (ex: '2.1.0' vs '2.0.0').
    Retorna 1 se v_remota > v_local, 0 se iguais, -1 se v_remota < v_local.
    """
    def _parse(v: str) -> Tuple[int, int, int]:
        limpo = (v or "0.0.0").strip().lstrip("vV").split("-", 1)[0]
        nums = [int(x) for x in re.findall(r"\d+", limpo)[:3]]
        while len(nums) < 3:
            nums.append(0)
        return (nums[0], nums[1], nums[2])

    a = _parse(v_remota)
    b = _parse(v_local)
    if a > b:
        return 1
    if a < b:
        return -1
    return 0


def calcular_sha256_arquivo(caminho: str) -> str:
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloco)
    return h.hexdigest()


def localizar_zip_atualizacao_local(base_dir: Optional[str] = None) -> Optional[str]:
    """
    Procura por um arquivo local 'Maancore_Update_*.zip' exclusivamente em base_dir (ou APP_DIR),
    sem varrer os.getcwd() (evita sequestro de diretório de trabalho — C6).
    """
    pasta_alvo = os.path.abspath(base_dir or APP_DIR)
    if not os.path.isdir(pasta_alvo):
        return None

    candidatos = [
        c for c in glob.glob(os.path.join(pasta_alvo, "Maancore_Update_*.zip"))
        if os.path.isfile(c)
    ]
    if not candidatos:
        return None

    def _chave_ordenacao(caminho: str) -> Tuple[int, float]:
        nome = os.path.basename(caminho).lower()
        prioridade_latest = 1 if "latest" in nome else 0
        return (prioridade_latest, os.path.getmtime(caminho))

    candidatos.sort(key=_chave_ordenacao, reverse=True)
    return candidatos[0]


def consultar_ultima_release_github(
    repo: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    Consulta a última GitHub Release em https://api.github.com/repos/{repo}/releases/latest.
    Suporta repositórios públicos ou privados (via GITHUB_RELEASE_TOKEN read-only).
    """
    repo_limpo = (repo or GITHUB_RELEASE_REPO or "").strip()
    if not repo_limpo or "/" not in repo_limpo:
        raise ValueError("GITHUB_RELEASE_REPO não configurado no formato 'dono/repositorio'.")

    token_limpo = (token if token is not None else GITHUB_RELEASE_TOKEN).strip()
    url = f"https://api.github.com/repos/{repo_limpo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Maancore-Updater/{APP_VERSION}",
    }
    if token_limpo:
        headers["Authorization"] = f"Bearer {token_limpo}"

    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dados = json.loads(resp.read().decode("utf-8"))

    tag_name = str(dados.get("tag_name") or "").strip()
    versao = tag_name.lstrip("vV")
    notes = str(dados.get("body") or "").strip()
    assets = dados.get("assets") or []

    zip_asset = None
    manifest_asset = None
    for a in assets:
        nome = str(a.get("name") or "")
        if nome.lower().endswith(".zip") and ("maancore_update_" in nome.lower() or "update_" in nome.lower()):
            zip_asset = a
        elif nome.lower() == "manifest.json":
            manifest_asset = a

    if not zip_asset:
        for a in assets:
            if str(a.get("name") or "").lower().endswith(".zip"):
                zip_asset = a
                break

    if not zip_asset:
        raise RuntimeError(f"Nenhum asset .zip de atualização encontrado na release '{tag_name}'.")

    return {
        "repo": repo_limpo,
        "tag_name": tag_name,
        "version": versao,
        "notes": notes,
        "html_url": dados.get("html_url") or "",
        "zip_name": zip_asset.get("name") or f"Maancore_Update_v{versao}.zip",
        "zip_download_url": zip_asset.get("browser_download_url") or "",
        "zip_api_url": zip_asset.get("url") or "",
        "manifest_download_url": manifest_asset.get("browser_download_url") if manifest_asset else None,
        "manifest_api_url": manifest_asset.get("url") if manifest_asset else None,
    }


def baixar_asset_github(
    download_url: str,
    destino: str,
    token: Optional[str] = None,
    api_url: Optional[str] = None,
    timeout: float = 120.0,
) -> str:
    """Baixa um asset do GitHub Releases (usa API octet-stream quando autenticado para repos privados)."""
    token_limpo = (token if token is not None else GITHUB_RELEASE_TOKEN).strip()
    alvo_url = api_url if (token_limpo and api_url) else download_url
    headers = {"User-Agent": f"Maancore-Updater/{APP_VERSION}"}
    if token_limpo:
        headers["Authorization"] = f"Bearer {token_limpo}"
        if api_url and alvo_url == api_url:
            headers["Accept"] = "application/octet-stream"

    os.makedirs(os.path.dirname(os.path.abspath(destino)), exist_ok=True)
    req = urllib.request.Request(alvo_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(destino, "wb") as out:
        while True:
            bloco = resp.read(256 * 1024)
            if not bloco:
                break
            out.write(bloco)
    return destino


def _mensagem_canonica_manifesto(manifesto: Dict[str, Any]) -> bytes:
    """Serializa de forma determinística os campos autenticados do manifest.json."""
    corpo = {
        "version": str(manifesto.get("version") or ""),
        "payload_sha256": str(manifesto.get("payload_sha256") or manifesto.get("sha256") or "").strip().lower(),
        "files_sha256": manifesto.get("files_sha256") or {},
    }
    return json.dumps(corpo, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def assinar_manifesto_atualizacao(manifesto: Dict[str, Any], private_key: Any) -> Dict[str, Any]:
    """Assina criptograficamente um manifest.json de atualização com Ed25519."""
    import base64

    assinatura = private_key.sign(_mensagem_canonica_manifesto(manifesto))
    sig_b64 = base64.urlsafe_b64encode(assinatura).decode("ascii").rstrip("=")
    assinado = dict(manifesto)
    assinado["signature_ed25519"] = sig_b64
    return assinado


def verificar_assinatura_manifesto_atualizacao(manifesto: Dict[str, Any]) -> bool:
    """Valida a assinatura Ed25519 do manifest.json contra a chave pública embutida em core.licensing."""
    import base64
    from cryptography.exceptions import InvalidSignature
    from core.licensing import _carregar_chave_publica

    sig_b64 = str(manifesto.get("signature_ed25519") or "").strip()
    if not sig_b64:
        raise ValueError("Manifesto de atualização sem assinatura criptográfica Ed25519 (signature_ed25519).")

    norm = sig_b64.replace("+", "-").replace("/", "_")
    pad = "=" * ((4 - len(norm) % 4) % 4)
    try:
        sig_bytes = base64.urlsafe_b64decode((norm + pad).encode("ascii"))
    except Exception as exc:
        raise ValueError(f"Assinatura Ed25519 do manifesto malformada: {exc}")

    try:
        pub = _carregar_chave_publica()
        pub.verify(sig_bytes, _mensagem_canonica_manifesto(manifesto))
    except InvalidSignature:
        raise ValueError("Assinatura digital Ed25519 do manifesto de atualização inválida ou adulterada.")
    return True


def verificar_integridade_zip(
    zip_path: str,
    expected_zip_sha256: Optional[str] = None,
    exigir_assinatura: bool = True,
) -> Dict[str, Any]:
    """
    Valida criptograficamente o pacote ZIP de atualização:
    1. Se expected_zip_sha256 for informado, valida o SHA-256 do arquivo .zip.
    2. Lê o manifest.json interno, valida assinatura Ed25519 (quando exigir_assinatura=True),
       rejeita qualquer arquivo no ZIP fora de files_sha256 ou com path traversal,
       e valida todos os digests SHA-256 individuais e do payload canônico.
    Lança ValueError em caso de corrupção, arquivo não listado ou adulteração.
    """
    if not os.path.isfile(zip_path):
        raise FileNotFoundError(f"Pacote ZIP de atualização não encontrado: {zip_path}")

    if expected_zip_sha256:
        real_zip_sha = calcular_sha256_arquivo(zip_path)
        if real_zip_sha.lower() != expected_zip_sha256.strip().lower():
            raise ValueError(
                f"Falha na verificação SHA-256 do arquivo ZIP! "
                f"Esperado={expected_zip_sha256}, Calculado={real_zip_sha}"
            )

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos_arquivos = [info for info in zf.infolist() if not info.is_dir()]
        nomes = set(zf.namelist())
        if "manifest.json" not in nomes:
            raise ValueError("Pacote ZIP inválido: 'manifest.json' não encontrado no interior do arquivo.")

        manifesto = json.loads(zf.read("manifest.json").decode("utf-8"))
        files_sha = manifesto.get("files_sha256")
        if not isinstance(files_sha, dict) or not files_sha:
            raise ValueError("Pacote ZIP inválido: 'files_sha256' ausente ou vazio no manifest.json.")

        # 1. Valida caminhos seguros e bloqueia arquivos extras não declarados no manifest.json
        for info in infos_arquivos:
            arcname = info.filename
            if arcname == "manifest.json":
                continue
            if not _caminho_zip_eh_seguro(arcname):
                raise ValueError(f"Caminho inseguro (Zip-Slip/ADS) detectado no ZIP: {arcname}")
            if arcname not in files_sha:
                raise ValueError(f"Arquivo não listado no manifest.json detectado no ZIP: {arcname}")

        # 2. Valida hashes de cada arquivo declarado
        for arcname, expected_hash in files_sha.items():
            if not _caminho_zip_eh_seguro(arcname):
                raise ValueError(f"Caminho inseguro listado no manifest.json: {arcname}")
            if arcname not in nomes:
                raise ValueError(f"Arquivo listado no manifest.json ausente no ZIP: {arcname}")
            atual_hash = hashlib.sha256(zf.read(arcname)).hexdigest()
            if atual_hash.lower() != str(expected_hash).strip().lower():
                raise ValueError(f"SHA-256 divergente para '{arcname}' dentro do pacote de atualização.")

        canonical = json.dumps(files_sha, sort_keys=True, separators=(",", ":")).encode("utf-8")
        calc_payload = hashlib.sha256(canonical).hexdigest()
        esperado_payload = str(manifesto.get("payload_sha256") or manifesto.get("sha256") or "").strip().lower()
        if not esperado_payload or calc_payload != esperado_payload:
            raise ValueError(
                f"SHA-256 do payload no manifest.json inválido! "
                f"Esperado={esperado_payload}, Calculado={calc_payload}"
            )

        # 3. Valida assinatura criptográfica Ed25519 do manifesto
        if exigir_assinatura:
            verificar_assinatura_manifesto_atualizacao(manifesto)

    return manifesto


def extrair_zip_atualizacao_segura(
    zip_path: str,
    destino_dir: str,
    callback_log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Extrai exclusivamente os arquivos listados no manifest.json de um ZIP para destino_dir,
    preservando estritamente arquivos protegidos (incluindo variações Win32) e bloqueando
    path traversal (Zip-Slip) ou arquivos não declarados no manifest.json.
    """
    os.makedirs(destino_dir, exist_ok=True)
    destino_abs = os.path.abspath(destino_dir)
    exe_atual = os.path.abspath(sys.executable).lower() if getattr(sys, "frozen", False) else ""

    copiados: List[str] = []
    ignorados: List[str] = []
    erros: List[str] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        if "manifest.json" not in zf.namelist():
            raise ValueError("Pacote ZIP inválido: 'manifest.json' ausente.")
        manifesto = json.loads(zf.read("manifest.json").decode("utf-8"))
        files_sha = manifesto.get("files_sha256")
        if not isinstance(files_sha, dict) or not files_sha:
            raise ValueError("Pacote ZIP inválido: 'files_sha256' ausente ou vazio.")

        permitidos = set(files_sha.keys())

        for info in zf.infolist():
            if info.is_dir():
                continue
            if info.filename == "manifest.json":
                continue

            if not _caminho_zip_eh_seguro(info.filename):
                raise ValueError(f"Extração bloqueada — caminho inseguro no ZIP: {info.filename}")

            if info.filename not in permitidos:
                raise ValueError(f"Extração bloqueada — arquivo não listado no manifest.json: {info.filename}")

            rel_norm = info.filename.replace("\\", "/").lstrip("/")
            if deve_preservar_caminho(rel_norm):
                ignorados.append(rel_norm)
                if callback_log:
                    callback_log(f"🛡️ Preservado item protegido: {rel_norm}")
                continue

            dst_path = os.path.abspath(os.path.join(destino_abs, *rel_norm.split("/")))
            if os.path.commonpath([destino_abs, dst_path]) != destino_abs or dst_path == destino_abs:
                raise ValueError(f"Extração bloqueada — destino fora do diretório alvo: {rel_norm}")

            if exe_atual and dst_path.lower() == exe_atual:
                ignorados.append(rel_norm)
                continue

            try:
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                with zf.open(info, "r") as src_f, open(dst_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
                copiados.append(rel_norm)
            except Exception as exc:
                msg = f"{rel_norm}: {exc}"
                erros.append(msg)
                if callback_log:
                    callback_log(f"⚠️ Erro ao extrair {msg}")

    return {"copiados": copiados, "ignorados": ignorados, "erros": erros}


def copiar_pacote_atualizacao(
    origem_dir: str,
    destino_dir: str,
    callback_log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Copia todos os arquivos e subpastas (incluindo binários e _internal/) de origem_dir
    para destino_dir, pulando estritamente arquivos/pastas protegidos e o próprio
    AtualizadorEstoque.exe em execução.
    """
    if not os.path.isdir(origem_dir):
        raise FileNotFoundError(f"Pasta de atualização não encontrada: {origem_dir}")

    os.makedirs(destino_dir, exist_ok=True)
    copiados: List[str] = []
    ignorados: List[str] = []
    erros: List[str] = []

    exe_atual = os.path.abspath(sys.executable).lower() if getattr(sys, "frozen", False) else ""

    for raiz, dirs, arquivos in os.walk(origem_dir):
        rel_raiz = os.path.relpath(raiz, origem_dir)
        rel_raiz = "" if rel_raiz == "." else rel_raiz

        dirs_filtrados = []
        for d in dirs:
            rel_d = os.path.join(rel_raiz, d) if rel_raiz else d
            if deve_preservar_caminho(rel_d):
                ignorados.append(rel_d.replace("\\", "/") + "/")
                if callback_log:
                    callback_log(f"🛡️ Preservado diretório protegido: {rel_d}")
            else:
                dirs_filtrados.append(d)
        dirs[:] = dirs_filtrados

        for nome_arq in arquivos:
            rel_arq = os.path.join(rel_raiz, nome_arq) if rel_raiz else nome_arq
            rel_norm = rel_arq.replace("\\", "/")

            if deve_preservar_caminho(rel_norm):
                ignorados.append(rel_norm)
                if callback_log:
                    callback_log(f"🛡️ Preservado arquivo protegido: {rel_norm}")
                continue

            src_path = os.path.join(raiz, nome_arq)
            dst_path = os.path.join(destino_dir, rel_arq)

            if exe_atual and os.path.abspath(dst_path).lower() == exe_atual:
                ignorados.append(rel_norm)
                if callback_log:
                    callback_log(f"⏭️ Pulando executável atual em execução: {rel_norm}")
                continue

            try:
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                shutil.copy2(src_path, dst_path)
                copiados.append(rel_norm)
            except Exception as exc:
                msg = f"{rel_norm}: {exc}"
                erros.append(msg)
                if callback_log:
                    callback_log(f"⚠️ Erro ao copiar {msg}")

    return {"copiados": copiados, "ignorados": ignorados, "erros": erros}


def processo_em_execucao(nome_exe: str) -> bool:
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {nome_exe}", "/NH"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        )
        return nome_exe.lower() in (res.stdout or "").lower()
    except Exception:
        return False


def encerrar_processo(nome_exe: str) -> bool:
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["taskkill", "/F", "/IM", nome_exe],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=15,
        )
        return res.returncode == 0
    except Exception:
        return False


def localizar_executavel_para_reinicio(base_dir: str, nome_exe: str) -> Optional[str]:
    nome_pasta = os.path.splitext(nome_exe)[0]
    candidatos = [
        os.path.join(base_dir, nome_exe),
        os.path.join(base_dir, nome_pasta, nome_exe),
    ]
    for cand in candidatos:
        if os.path.isfile(cand):
            return cand
    return None


def reiniciar_executavel(caminho_exe: str) -> bool:
    try:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [caminho_exe],
            cwd=os.path.dirname(caminho_exe),
            creationflags=flags if os.name == "nt" else 0,
            close_fds=True,
        )
        return True
    except Exception as exc:
        log.warning("Não foi possível reiniciar %s: %s", caminho_exe, exc)
        return False


def criar_backup_pre_update() -> Dict[str, Any]:
    """Gera snapshot de segurança datado em backups/ antes da substituição de binários."""
    import backup_service

    return backup_service.criar_snapshot_backup(prefixo="pre_update", operador="atualizador")


def executar_migracoes_pos_update() -> Dict[str, Any]:
    """Executa migrações não-destrutivas de banco de dados após a extração dos binários."""
    import migrations

    return migrations.aplicar_migracoes_automaticas()


def _garantir_streams_noconsole() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def iniciar_interface_atualizador() -> None:
    """Abre a janela de atualização zero-friction (tema original Esmeralda Petróleo & Laranja)."""
    _garantir_streams_noconsole()
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"Atualizador Seguro — 3D Print Farm SaaS v{APP_VERSION}")
    root.geometry("720x540")
    root.minsize(620, 470)
    root.configure(bg=COR_FUNDO)

    for cand_ico in (
        os.path.join(RESOURCE_DIR, "assets", "app.ico"),
        os.path.join(APP_DIR, "assets", "app.ico"),
    ):
        if os.path.isfile(cand_ico):
            try:
                root.iconbitmap(cand_ico)
            except Exception:
                pass
            break

    estilo = ttk.Style(root)
    estilo.theme_use("clam")
    estilo.configure(
        "Esmeralda.Horizontal.TProgressbar",
        troughcolor=COR_SUPERFICIE_2,
        background=COR_PRIMARIA,
        bordercolor=COR_BORDA,
        lightcolor=COR_PRIMARIA,
        darkcolor=COR_PRIMARIA_HOVER,
        thickness=18,
    )

    topo = tk.Frame(root, bg=COR_PRIMARIA, height=74)
    topo.pack(fill="x")
    topo.pack_propagate(False)
    tk.Label(
        topo,
        text="🔄 Atualizador Seguro — 3D Print Farm SaaS",
        font=("Segoe UI", 16, "bold"),
        bg=COR_PRIMARIA,
        fg="#FFFFFF",
    ).pack(anchor="w", padx=20, pady=(12, 2))
    tk.Label(
        topo,
        text=f"Versão instalada: v{APP_VERSION}  ·  Diretório: {APP_DIR}",
        font=("Segoe UI", 9),
        bg=COR_PRIMARIA,
        fg="#CCFBF1",
    ).pack(anchor="w", padx=20)

    corpo = tk.Frame(root, bg=COR_FUNDO, padx=20, pady=14)
    corpo.pack(fill="both", expand=True)

    zip_local_inicial = localizar_zip_atualizacao_local(APP_DIR) or ""
    origem_var = tk.StringVar(value=zip_local_inicial)
    status_var = tk.StringVar(
        value=(
            f"Pacote offline detectado: {os.path.basename(zip_local_inicial)}"
            if zip_local_inicial
            else f"Modo automático online (GitHub: {GITHUB_RELEASE_REPO}) ou selecione um .zip local."
        )
    )

    frame_origem = tk.Frame(corpo, bg=COR_SUPERFICIE, highlightbackground=COR_BORDA, highlightthickness=1, padx=12, pady=10)
    frame_origem.pack(fill="x", pady=(0, 12))
    tk.Label(
        frame_origem,
        text="Origem da Atualização (Automático via GitHub Releases ou Maancore_Update_*.zip local):",
        font=("Segoe UI", 10, "bold"),
        bg=COR_SUPERFICIE,
        fg=COR_PRIMARIA,
    ).pack(anchor="w")

    linha_origem = tk.Frame(frame_origem, bg=COR_SUPERFICIE)
    linha_origem.pack(fill="x", pady=(6, 0))
    tk.Entry(
        linha_origem,
        textvariable=origem_var,
        font=("Segoe UI", 10),
        bg=COR_SUPERFICIE_2,
        fg=COR_TEXTO,
        relief="flat",
        bd=6,
    ).pack(side="left", fill="x", expand=True, padx=(0, 8))

    def selecionar_zip():
        escolhido = filedialog.askopenfilename(
            title="Selecione um pacote Maancore_Update_*.zip (opcional)",
            initialdir=APP_DIR,
            filetypes=[("Pacote de Atualização Maancore", "*.zip"), ("Todos os arquivos", "*.*")],
            parent=root,
        )
        if escolhido:
            origem_var.set(escolhido)
            status_var.set(f"Pacote local selecionado: {os.path.basename(escolhido)}")

    btn_procurar = tk.Button(
        linha_origem,
        text="📦 Selecionar .zip...",
        font=("Segoe UI", 9, "bold"),
        bg=COR_PRIMARIA,
        fg="#FFFFFF",
        activebackground=COR_PRIMARIA_HOVER,
        activeforeground="#FFFFFF",
        relief="flat",
        padx=12,
        pady=6,
        cursor="hand2",
        command=selecionar_zip,
    )
    btn_procurar.pack(side="right")

    tk.Label(corpo, textvariable=status_var, font=("Segoe UI", 10, "bold"), bg=COR_FUNDO, fg=COR_TEXTO).pack(anchor="w", pady=(0, 6))
    barra = ttk.Progressbar(corpo, style="Esmeralda.Horizontal.TProgressbar", mode="determinate", maximum=100)
    barra.pack(fill="x", pady=(0, 12))

    frame_log = tk.Frame(corpo, bg=COR_SUPERFICIE, highlightbackground=COR_BORDA, highlightthickness=1)
    frame_log.pack(fill="both", expand=True, pady=(0, 12))
    txt_log = tk.Text(
        frame_log,
        font=("Consolas", 9),
        bg=COR_SUPERFICIE,
        fg=COR_TEXTO,
        relief="flat",
        padx=10,
        pady=8,
        state="disabled",
        wrap="word",
    )
    scroll = ttk.Scrollbar(frame_log, command=txt_log.yview)
    txt_log.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    txt_log.pack(side="left", fill="both", expand=True)

    def escrever_log(msg: str) -> None:
        def _append():
            txt_log.configure(state="normal")
            txt_log.insert("end", f"{msg}\n")
            txt_log.see("end")
            txt_log.configure(state="disabled")

        root.after(0, _append)

    def atualizar_progresso(valor: int, texto: str) -> None:
        def _upd():
            barra["value"] = valor
            status_var.set(texto)

        root.after(0, _upd)

    rodape = tk.Frame(corpo, bg=COR_FUNDO)
    rodape.pack(fill="x")

    btn_iniciar = tk.Button(
        rodape,
        text="⚡ Verificar e Atualizar Agora",
        font=("Segoe UI", 11, "bold"),
        bg=COR_DESTAQUE,
        fg="#FFFFFF",
        activebackground=COR_DESTAQUE_HOVER,
        activeforeground="#FFFFFF",
        relief="flat",
        padx=18,
        pady=9,
        cursor="hand2",
    )
    btn_iniciar.pack(side="left")

    tk.Button(
        rodape,
        text="Fechar",
        font=("Segoe UI", 10),
        bg=COR_SUPERFICIE_2,
        fg=COR_TEXTO,
        relief="flat",
        padx=16,
        pady=9,
        cursor="hand2",
        command=root.destroy,
    ).pack(side="right")

    # Assinatura discreta Maancore no canto inferior direito
    tk.Label(
        root,
        text=f"{BRAND_DISPLAY} • {BRAND_SLOGAN}",
        font=("Segoe UI", 8),
        bg=COR_FUNDO,
        fg="#94A3B8",
    ).pack(anchor="e", padx=14, pady=(0, 4))

    def executar_fluxo_atualizacao():
        btn_iniciar.configure(state="disabled")
        btn_procurar.configure(state="disabled")

        def worker():
            temp_dl_dir = None
            resumo_backup = "Não gerado"
            processos_para_reiniciar: List[str] = []
            reiniciados: List[str] = []
            versao_aplicada = ""
            try:
                origem_escolhida = origem_var.get().strip()
                zip_alvo = None
                expected_zip_sha = None

                # 1. Localiza pacote offline (.zip ou pasta) OU baixa do GitHub Releases
                atualizar_progresso(10, "1/6 Localizando pacote de atualização...")
                if origem_escolhida and os.path.isfile(origem_escolhida) and origem_escolhida.lower().endswith(".zip"):
                    zip_alvo = origem_escolhida
                    escrever_log(f"📦 Modo Offline: usando ZIP local '{zip_alvo}'")
                elif origem_escolhida and os.path.isdir(origem_escolhida):
                    escrever_log(f"📁 Modo Pasta Local: usando diretório '{origem_escolhida}'")
                else:
                    zip_auto = localizar_zip_atualizacao_local(APP_DIR)
                    if zip_auto:
                        zip_alvo = zip_auto
                        escrever_log(f"📦 Pacote offline encontrado automaticamente: {zip_alvo}")
                    else:
                        escrever_log(f"🌐 Consultando última release no GitHub ({GITHUB_RELEASE_REPO})...")
                        rel = consultar_ultima_release_github()
                        versao_remota = rel["version"]
                        escrever_log(f"🔎 Release encontrada: v{versao_remota} ({rel['zip_name']})")
                        if comparar_versoes_semver(versao_remota, APP_VERSION) <= 0:
                            atualizar_progresso(100, f"✅ Sistema já está na versão mais recente (v{APP_VERSION}).")
                            escrever_log(f"✅ Nenhuma atualização necessária (instalada: v{APP_VERSION}, remota: v{versao_remota}).")
                            root.after(
                                0,
                                lambda: messagebox.showinfo(
                                    "Sistema Atualizado",
                                    f"O sistema já está na versão mais recente (v{APP_VERSION}).",
                                    parent=root,
                                ),
                            )
                            return

                        temp_dl_dir = tempfile.mkdtemp(prefix="maancore_update_dl_")
                        if rel.get("manifest_download_url"):
                            m_path = os.path.join(temp_dl_dir, "manifest.json")
                            baixar_asset_github(
                                rel["manifest_download_url"],
                                m_path,
                                api_url=rel.get("manifest_api_url"),
                            )
                            with open(m_path, "r", encoding="utf-8") as fm:
                                m_ext = json.load(fm)
                            expected_zip_sha = m_ext.get("sha256")
                            escrever_log(f"🔐 Manifesto da release obtido (SHA-256 esperado: {str(expected_zip_sha)[:16]}...)")

                        atualizar_progresso(22, f"Baixando {rel['zip_name']}...")
                        zip_alvo = os.path.join(temp_dl_dir, rel["zip_name"])
                        baixar_asset_github(
                            rel["zip_download_url"],
                            zip_alvo,
                            api_url=rel.get("zip_api_url"),
                        )
                        escrever_log(f"⬇️ Download concluído: {rel['zip_name']}")

                # 2. Verificação criptográfica SHA-256 do pacote ZIP
                if zip_alvo:
                    atualizar_progresso(32, "2/6 Validando integridade SHA-256 contra manifest.json...")
                    manifesto = verificar_integridade_zip(zip_alvo, expected_zip_sha256=expected_zip_sha)
                    versao_aplicada = str(manifesto.get("version") or "nova")
                    escrever_log(f"✅ Integridade SHA-256 verificada com sucesso! Versão do pacote: v{versao_aplicada}")

                # 3. Backup de segurança em backups/
                atualizar_progresso(45, "3/6 Criando backup de segurança em backups/...")
                try:
                    snap = criar_backup_pre_update()
                    resumo_backup = f"{snap['arquivo']} ({snap['tamanho_mb']} MB)"
                    escrever_log(f"💾 Backup pre_update salvo: {resumo_backup}")
                except Exception as exc_bkp:
                    resumo_backup = f"Aviso: {exc_bkp}"
                    escrever_log(f"⚠️ Backup automático pulado: {exc_bkp}")

                # 4. Encerrar processos em execução
                atualizar_progresso(58, "4/6 Encerrando ServidorEstoque.exe e PainelKanban.exe...")
                for exe_nome in EXECUTAVEIS_GERENCIADOS:
                    if processo_em_execucao(exe_nome):
                        processos_para_reiniciar.append(exe_nome)
                        ok_kill = encerrar_processo(exe_nome)
                        escrever_log(f"🛑 Processo {exe_nome} encerrado ({'OK' if ok_kill else 'aviso'}).")
                    else:
                        escrever_log(f"ℹ️ Processo {exe_nome} não estava em execução.")
                if processos_para_reiniciar:
                    time.sleep(1.5)

                # 5. Extração / cópia segura preservando .env e license.lic
                atualizar_progresso(75, "5/6 Extraindo binários atualizados (preservando .env e license.lic)...")
                if zip_alvo:
                    res_copia = extrair_zip_atualizacao_segura(zip_alvo, APP_DIR, callback_log=escrever_log)
                else:
                    res_copia = copiar_pacote_atualizacao(origem_escolhida, APP_DIR, callback_log=escrever_log)
                escrever_log(
                    f"✅ Arquivos atualizados: {len(res_copia['copiados'])} | "
                    f"Preservados: {len(res_copia['ignorados'])} | Erros: {len(res_copia['erros'])}"
                )

                # 6. Migrações de banco + reinício automático do ServidorEstoque.exe
                atualizar_progresso(88, "6/6 Executando migrações de banco e reiniciando serviços...")
                try:
                    res_mig = executar_migracoes_pos_update()
                    escrever_log(f"🗄️ Migrações concluídas: schema v{res_mig.get('versao_atual')}")
                except Exception as exc_mig:
                    escrever_log(f"⚠️ Aviso nas migrações de banco: {exc_mig}")

                # Garante que ServidorEstoque.exe sempre seja reiniciado após o update
                if "ServidorEstoque.exe" not in processos_para_reiniciar:
                    processos_para_reiniciar.insert(0, "ServidorEstoque.exe")

                for exe_nome in processos_para_reiniciar:
                    caminho = localizar_executavel_para_reinicio(APP_DIR, exe_nome)
                    if caminho and reiniciar_executavel(caminho):
                        reiniciados.append(exe_nome)
                        escrever_log(f"🚀 Iniciado: {exe_nome}")

                atualizar_progresso(100, f"✅ Atualização v{versao_aplicada or APP_VERSION} concluída!")
                resumo_final = (
                    f"Atualização concluída com sucesso!\n\n"
                    f"• Versão aplicada: v{versao_aplicada or APP_VERSION}\n"
                    f"• Backup de segurança: {resumo_backup}\n"
                    f"• Arquivos atualizados: {len(res_copia['copiados'])}\n"
                    f"• Itens preservados (.env, license.lic, backups, logs): {len(res_copia['ignorados'])}\n"
                    f"• Serviços iniciados: {', '.join(reiniciados) if reiniciados else 'Nenhum encontrado'}"
                )
                root.after(0, lambda: messagebox.showinfo("Atualização Concluída", resumo_final, parent=root))
            except Exception as exc:
                atualizar_progresso(0, f"❌ Falha na atualização: {exc}")
                escrever_log(f"❌ ERRO: {exc}")
                root.after(
                    0,
                    lambda: messagebox.showerror("Erro na Atualização", f"Não foi possível concluir a atualização:\n\n{exc}", parent=root),
                )
            finally:
                if temp_dl_dir and os.path.isdir(temp_dl_dir):
                    shutil.rmtree(temp_dl_dir, ignore_errors=True)
                root.after(0, lambda: btn_iniciar.configure(state="normal"))
                root.after(0, lambda: btn_procurar.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    btn_iniciar.configure(command=executar_fluxo_atualizacao)

    escrever_log("🛡️ Arquivos e diretórios estritamente preservados durante o update:")
    escrever_log("   • .env e license.lic (credenciais, SERVER_URL e licença)")
    escrever_log("   • backups/, Requisicoes_Exportadas/, Requisicoes_Rede/ e sistema.log*")
    escrever_log("-" * 68)
    if zip_local_inicial:
        escrever_log(f"✔ Modo offline pronto: {zip_local_inicial}")
    else:
        escrever_log(f"🌐 Modo online pronto: consultará GitHub Releases em '{GITHUB_RELEASE_REPO}'.")

    root.mainloop()


if __name__ == "__main__":
    iniciar_interface_atualizador()
