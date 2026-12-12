"""
Pipeline Automatizado de Empacotamento & Publicação de Releases SaaS (scripts/publicar_release.py)
Maancore — Sistema 3D Print Farm

Executa o fluxo oficial completo em 5 estágios:
1. Version Bump: incrementa APP_VERSION em config.py (--bump patch|minor|major ou --version X.Y.Z)
   e atualiza build/version_info.txt.
2. Portão de Testes Obrigatório: executa test_system.py (e test_e2e_auditoria_completa.py se presente).
   Em caso de falha, reverte APP_VERSION em config.py e aborta imediatamente.
3. Build Ofuscado & Anti-Vazamento: executa build_executables.py para gerar os 4 executáveis Maancore
   em dist/Pacote_Cliente/ e valida via validar_pacote_cliente_limpo("dist/Pacote_Cliente").
4. ZIP de Atualização & Manifesto: empacota ServidorEstoque/ e PainelKanban/ (excluindo estritamente
   .env, .env.example e license.lic) em dist/Maancore_Update_v{NEW_VERSION}.zip com manifest.json
   interno + dist/manifest.json e duplica para dist/Maancore_Update_LATEST.zip.
5. GitHub Release Automático (gh): faz commit do bump de versão, cria tag v{NEW_VERSION}, envia para
   origin e executa 'gh release create' se o GitHub CLI estiver instalado e autenticado (caso contrário,
   imprime aviso amigável mantendo os arquivos .zip prontos em dist/).
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple
import zipfile

# Garante importação limpa dos módulos do projeto independente do CWD
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

ROOT_DIR = str(PROJECT_ROOT)
CONFIG_PATH = os.path.join(ROOT_DIR, "config.py")
DIST_DIR = os.path.join(ROOT_DIR, "dist")
BUILD_DIR = os.path.join(ROOT_DIR, "build")
PACOTE_CLIENTE_DIR = os.path.join(DIST_DIR, "Pacote_Cliente")
VERSION_INFO_PATH = os.path.join(BUILD_DIR, "version_info.txt")

# Arquivos e pastas estritamente bloqueados dentro do ZIP de atualização
ARQUIVOS_EXCLUIDOS_ZIP = {
    ".env",
    ".env.example",
    "license.lic",
    "private_license_key.pem",
    "clientes_emitidos.json",
}
PASTAS_EXCLUIDAS_ZIP = {
    "_fornecedor_privado",
    "backups",
    "requisicoes_exportadas",
    "requisicoes_rede",
    "scripts",
    "__pycache__",
}


def localizar_binario_opcional(nome: str, candidatos_windows: List[str]) -> Optional[str]:
    encontrado = shutil.which(nome)
    if encontrado:
        return encontrado
    for caminho in candidatos_windows:
        expandido = os.path.expandvars(caminho)
        if os.path.isfile(expandido):
            return expandido
    return None


def obter_git_exe() -> Optional[str]:
    return localizar_binario_opcional(
        "git",
        [
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
            r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe",
        ],
    )


def obter_gh_exe() -> Optional[str]:
    return localizar_binario_opcional(
        "gh",
        [
            r"C:\Program Files\GitHub CLI\gh.exe",
            r"%LOCALAPPDATA%\Programs\GitHub CLI\gh.exe",
            r"%USERPROFILE%\scoop\shims\gh.exe",
        ],
    )


def ler_app_version_config(config_path: str = CONFIG_PATH) -> str:
    """Lê a constante APP_VERSION atual diretamente de config.py."""
    with open(config_path, "r", encoding="utf-8") as f:
        conteudo = f.read()
    m = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', conteudo)
    if not m:
        raise RuntimeError(f"Constante APP_VERSION não encontrada em {config_path}.")
    return m.group(1).strip()


def validar_versao_semver(raw_version: str) -> str:
    versao = (raw_version or "").strip().lstrip("vV")
    if not re.match(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$", versao):
        raise ValueError(f"Versão SemVer inválida: '{raw_version}'. Use formato X.Y.Z (ex: 2.0.1).")
    return versao


def calcular_nova_versao(versao_atual: str, bump: str = "patch", versao_explicita: Optional[str] = None) -> str:
    """Incrementa versão SemVer (patch/minor/major) ou valida a versão explícita fornecida."""
    if versao_explicita:
        return validar_versao_semver(versao_explicita)

    base = validar_versao_semver(versao_atual).split("-", 1)[0]
    major, minor, patch = (int(x) for x in base.split("."))
    modo = (bump or "patch").strip().lower()
    if modo == "major":
        return f"{major + 1}.0.0"
    if modo == "minor":
        return f"{major}.{minor + 1}.0"
    if modo == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Modo de bump inválido: '{bump}'. Use patch, minor ou major.")


def atualizar_app_version_config(nova_versao: str, config_path: str = CONFIG_PATH) -> None:
    """Atualiza APP_VERSION = '...' em config.py."""
    with open(config_path, "r", encoding="utf-8") as f:
        conteudo = f.read()
    novo_conteudo, qtd = re.subn(
        r'(APP_VERSION\s*=\s*["\'])([^"\']+)(["\'])',
        rf"\g<1>{nova_versao}\g<3>",
        conteudo,
        count=1,
    )
    if qtd != 1:
        raise RuntimeError(f"Não foi possível atualizar APP_VERSION em {config_path}.")
    with open(config_path, "w", encoding="utf-8") as f:
        f.write(novo_conteudo)
    print(f"[+] APP_VERSION atualizado em {config_path} -> {nova_versao}")


def atualizar_version_info_txt(nova_versao: str, destino: str = VERSION_INFO_PATH) -> str:
    """Regenera build/version_info.txt com os metadados Maancore para a nova versão."""
    import build_executables as bld

    bld.APP_VERSION = nova_versao
    gerado = bld.gerar_version_file_windows(
        nome_exe="Maancore3DPrintFarm",
        descricao=bld.DEFAULT_FILE_DESCRIPTION,
        caminho_saida=destino,
    )
    print(f"[+] Metadados Windows PE atualizados: {gerado} (v{nova_versao}.0)")
    return gerado


def calcular_sha256_arquivo(caminho: str) -> str:
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloco)
    return h.hexdigest()


def calcular_sha256_bytes(dados: bytes) -> str:
    return hashlib.sha256(dados).hexdigest()


def _deve_excluir_do_zip(rel_path: str, nome_arquivo: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    low = nome_arquivo.lower()
    if low in ARQUIVOS_EXCLUIDOS_ZIP or low.startswith("sistema.log") or low.endswith(".key") or low.endswith(".py"):
        return True
    if low.endswith(".pem") and not norm.endswith("/_internal/certifi/cacert.pem"):
        return True
    partes = [p for p in norm.split("/") if p]
    if any(p in PASTAS_EXCLUIDAS_ZIP for p in partes[:-1]):
        return True
    return False


def empacotar_release_zip(
    versao: str,
    notes: str,
    pacote_cliente_dir: str = PACOTE_CLIENTE_DIR,
    dist_dir: str = DIST_DIR,
) -> Dict[str, str]:
    """
    Empacota ServidorEstoque/ e PainelKanban/ (excluindo .env, .env.example e license.lic)
    em dist/Maancore_Update_v{versao}.zip contendo manifest.json interno, copia para
    dist/Maancore_Update_LATEST.zip e grava dist/manifest.json com o SHA-256 do ZIP final.
    """
    os.makedirs(dist_dir, exist_ok=True)
    asset_name = f"Maancore_Update_v{versao}.zip"
    zip_versionado = os.path.join(dist_dir, asset_name)
    zip_latest = os.path.join(dist_dir, "Maancore_Update_LATEST.zip")
    manifesto_externo_path = os.path.join(dist_dir, "manifest.json")

    subpastas_update = ("ServidorEstoque", "PainelKanban")
    encontrou_subpasta = False
    arquivos_para_zip: List[Tuple[str, str]] = []

    for sub in subpastas_update:
        pasta_sub = os.path.join(pacote_cliente_dir, sub)
        if not os.path.isdir(pasta_sub):
            continue
        encontrou_subpasta = True
        for raiz, dirs, arquivos in os.walk(pasta_sub):
            dirs[:] = sorted(d for d in dirs if d.lower() not in PASTAS_EXCLUIDAS_ZIP)
            for arq in sorted(arquivos):
                abs_path = os.path.join(raiz, arq)
                arcname = os.path.relpath(abs_path, pacote_cliente_dir).replace("\\", "/")
                if _deve_excluir_do_zip(arcname, arq):
                    continue
                arquivos_para_zip.append((abs_path, arcname))

    if not encontrou_subpasta or not arquivos_para_zip:
        raise RuntimeError(
            f"Pastas ServidorEstoque/ e/ou PainelKanban/ não encontradas ou vazias em {pacote_cliente_dir}."
        )

    files_sha256: Dict[str, str] = {}
    for abs_path, arcname in arquivos_para_zip:
        files_sha256[arcname] = calcular_sha256_arquivo(abs_path)

    payload_canonical = json.dumps(files_sha256, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload_sha256 = calcular_sha256_bytes(payload_canonical)
    released_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    manifesto_interno = {
        "version": versao,
        "released_at": released_at,
        "asset_name": asset_name,
        "sha256": payload_sha256,
        "payload_sha256": payload_sha256,
        "notes": notes,
        "files_count": len(files_sha256),
        "files_sha256": files_sha256,
    }

    if os.path.exists(zip_versionado):
        os.remove(zip_versionado)

    with zipfile.ZipFile(zip_versionado, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for abs_path, arcname in arquivos_para_zip:
            zf.write(abs_path, arcname)
        zf.writestr(
            "manifest.json",
            json.dumps(manifesto_interno, indent=2, ensure_ascii=False) + "\n",
        )

    zip_sha256 = calcular_sha256_arquivo(zip_versionado)
    shutil.copy2(zip_versionado, zip_latest)

    manifesto_externo = {
        "version": versao,
        "released_at": released_at,
        "asset_name": asset_name,
        "sha256": zip_sha256,
        "payload_sha256": payload_sha256,
        "notes": notes,
    }
    with open(manifesto_externo_path, "w", encoding="utf-8") as f:
        json.dump(manifesto_externo, f, indent=2, ensure_ascii=False)
        f.write("\n")

    tam_mb = os.path.getsize(zip_versionado) / (1024 * 1024)
    print(f"[+] Pacote ZIP gerado: {zip_versionado} ({len(arquivos_para_zip)} arquivos, {tam_mb:.2f} MB)")
    print(f"[+] Cópia LATEST salva: {zip_latest}")
    print(f"    ZIP SHA-256:     {zip_sha256}")
    print(f"    Payload SHA-256: {payload_sha256}")

    return {
        "version": versao,
        "released_at": released_at,
        "asset_name": asset_name,
        "zip_path": zip_versionado,
        "latest_zip_path": zip_latest,
        "manifest_path": manifesto_externo_path,
        "zip_sha256": zip_sha256,
        "payload_sha256": payload_sha256,
    }


def executar_comando(cmd: List[str], descricao: str, capturar: bool = False) -> subprocess.CompletedProcess:
    print(f"\n[*] {descricao}")
    print("    >", " ".join(cmd))
    res = subprocess.run(cmd, cwd=ROOT_DIR, capture_output=capturar, text=True)
    if capturar:
        if res.stdout:
            print(res.stdout.strip())
        if res.stderr:
            print(res.stderr.strip(), file=sys.stderr)
    if res.returncode != 0:
        raise RuntimeError(f"Falha em '{descricao}' (código de saída {res.returncode}).")
    return res


def executar_portao_testes() -> None:
    """Executa obrigatoriamente test_system.py e (se presente) test_e2e_auditoria_completa.py."""
    executar_comando(
        [sys.executable, "-m", "unittest", "test_system.py", "-v"],
        "2/5 Executando suíte obrigatória test_system.py",
    )
    e2e_path = os.path.join(ROOT_DIR, "test_e2e_auditoria_completa.py")
    if os.path.isfile(e2e_path):
        executar_comando(
            [sys.executable, "-m", "unittest", "test_e2e_auditoria_completa.py", "-v"],
            "2/5 Executando auditoria ponta a ponta test_e2e_auditoria_completa.py",
        )


def publicar_git_e_github_release(
    versao: str,
    notes: str,
    zip_path: str,
    manifest_path: str,
) -> Optional[str]:
    """
    Faz commit do bump de APP_VERSION, cria tag v{versao}, envia para origin e publica
    via GitHub CLI (gh). Se offline ou sem autenticação no gh, imprime aviso claro sem abortar.
    """
    tag = f"v{versao}"
    git_exe = obter_git_exe()
    gh_exe = obter_gh_exe()

    if not git_exe or not os.path.isdir(os.path.join(ROOT_DIR, ".git")):
        print("[!] Aviso: Git não encontrado ou repositório .git ausente. Mantendo ZIP pronto em dist/.")
        return None

    try:
        executar_comando([git_exe, "add", "config.py"], "5/5 Preparando commit de bump de versão (config.py)")
        diff_check = subprocess.run([git_exe, "diff", "--cached", "--quiet"], cwd=ROOT_DIR)
        if diff_check.returncode != 0:
            executar_comando([git_exe, "commit", "-m", f"chore(release): {tag}"], f"Criando commit {tag}")
        else:
            print(f"[*] config.py já estava na versão {versao}; commit de bump dispensado.")

        executar_comando([git_exe, "tag", "-f", "-a", tag, "-m", f"Maancore {tag}"], f"Criando tag Git {tag}")
        executar_comando([git_exe, "push", "origin", "HEAD", "--tags"], f"Enviando commit e tag {tag} para origin")
    except Exception as exc:
        print(f"[!] Aviso (Git offline/push falhou): {exc}")
        print(f"    O pacote de atualização permanece pronto para distribuição manual em: {zip_path}")
        return None

    if not gh_exe:
        print("[!] Aviso: GitHub CLI (gh) não está instalado. O pacote ZIP ficou pronto em dist/.")
        return None

    auth_res = subprocess.run([gh_exe, "auth", "status"], cwd=ROOT_DIR, capture_output=True, text=True)
    if auth_res.returncode != 0:
        print("[!] Aviso: GitHub CLI (gh) não está autenticado (execute 'gh auth login').")
        print(f"    O pacote ZIP permanece pronto para upload manual em: {zip_path}")
        return None

    try:
        res_rel = executar_comando(
            [
                gh_exe,
                "release",
                "create",
                tag,
                zip_path,
                manifest_path,
                "--title",
                f"Maancore {tag}",
                "--notes",
                notes,
            ],
            f"Publicando GitHub Release Maancore {tag}",
            capturar=True,
        )
        linhas = [ln.strip() for ln in (res_rel.stdout or "").splitlines() if ln.strip()]
        return linhas[-1] if linhas else None
    except Exception as exc:
        print(f"[!] Aviso: Não foi possível publicar o GitHub Release ({exc}).")
        print(f"    O pacote ZIP permanece pronto para uso local/manual em: {zip_path}")
        return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pipeline automatizado de release Maancore (bump -> testes -> build -> zip -> GitHub Release)."
    )
    parser.add_argument(
        "--bump",
        choices=["patch", "minor", "major"],
        default="patch",
        help="Tipo de incremento SemVer quando --version não for informado (padrão: patch).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Versão SemVer explícita (ex: 2.1.0). Sobrescreve --bump.",
    )
    parser.add_argument(
        "--notes",
        default="Atualização de estabilidade, segurança e melhorias operacionais — Maancore.",
        help="Notas da release gravadas no manifest.json e no GitHub Release.",
    )
    parser.add_argument(
        "--skip-github",
        action="store_true",
        help="Gera apenas os binários e o .zip local sem executar git push ou gh release create.",
    )
    args = parser.parse_args(argv)

    versao_anterior = ler_app_version_config()
    nova_versao = calcular_nova_versao(versao_anterior, bump=args.bump, versao_explicita=args.version)
    notes = args.notes.strip()

    print("=" * 74)
    print(f"PIPELINE DE RELEASE MAANCORE — v{versao_anterior} -> v{nova_versao}")
    print("=" * 74)

    # 1. Version Bump (config.py + build/version_info.txt)
    atualizar_app_version_config(nova_versao)
    try:
        atualizar_version_info_txt(nova_versao)
        # 2. Portão de testes obrigatório (aborta e reverte versão se falhar)
        executar_portao_testes()
    except Exception as exc:
        print(f"\n[ERRO] Portão de qualidade falhou: {exc}")
        print(f"[*] Revertendo APP_VERSION em config.py para {versao_anterior}...")
        atualizar_app_version_config(versao_anterior)
        return 1

    # 3. Build ofuscado e validação anti-vazamento
    executar_comando(
        [sys.executable, "build_executables.py"],
        "3/5 Compilando os 4 executáveis Maancore protegidos (build_executables.py)",
    )
    import build_executables as bld

    bld.validar_pacote_cliente_limpo(PACOTE_CLIENTE_DIR, exigir_executaveis=True)
    print("[+] validar_pacote_cliente_limpo('dist/Pacote_Cliente') aprovado.")

    # 4. Empacotamento do ZIP de atualização + manifest.json + LATEST
    print("\n[*] 4/5 Empacotando ZIP de atualização e manifesto SHA-256...")
    info_zip = empacotar_release_zip(versao=nova_versao, notes=notes)

    # 5. Git commit/tag/push + GitHub Release (com fallback limpo se offline/sem gh)
    url_release = None
    if not args.skip_github:
        url_release = publicar_git_e_github_release(
            versao=nova_versao,
            notes=notes,
            zip_path=info_zip["zip_path"],
            manifest_path=info_zip["manifest_path"],
        )

    print("\n" + "=" * 74)
    print(f"[OK] RELEASE MAANCORE v{nova_versao} CONCLUÍDA!")
    print(f"  ZIP Versionado: {info_zip['zip_path']}")
    print(f"  ZIP Latest:     {info_zip['latest_zip_path']}")
    print(f"  Manifesto:      {info_zip['manifest_path']}")
    if url_release:
        print(f"  GitHub Release: {url_release}")
    else:
        print("  GitHub Release: Não publicado (modo offline / --skip-github / gh não autenticado)")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
