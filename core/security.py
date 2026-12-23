"""
Núcleo de Segurança e Criptografia (core.security)
Compartilhado entre a aplicação Desktop (CustomTkinter) e o Servidor Web/API (Flask).
"""

import hashlib
import hmac
import secrets
from typing import Optional, Tuple

from config import ITERACOES_HASH, TAMANHO_MIN_SENHA, SENHAS_PADRAO_INSEGURAS


def hash_senha(senha: str) -> str:
    """Gera hash criptográfico seguro PBKDF2-HMAC-SHA256 com salt aleatório de 16 bytes."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), salt, ITERACOES_HASH)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verificar_senha(senha: str, hash_armazenado: str) -> bool:
    """Valida uma senha em texto puro contra o hash PBKDF2 armazenado em tempo constante."""
    try:
        partes = hash_armazenado.split("$")
        if len(partes) != 3 or partes[0] != "pbkdf2":
            return False
        salt = bytes.fromhex(partes[1])
        dk_esperado = partes[2]
        dk_calculado = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), salt, ITERACOES_HASH).hex()
        return hmac.compare_digest(dk_calculado, dk_esperado)
    except Exception:
        return False


PAPEL_MASTER = "master"
PAPEL_CADASTRO = "cadastro"
PAPEL_OPERADOR = "operador"
PAPEIS_VALIDOS = (PAPEL_MASTER, PAPEL_CADASTRO, PAPEL_OPERADOR)


def normalizar_papel(papel: Optional[str], conta_master: bool = False) -> str:
    """Normaliza o papel RBAC para um dos 3 perfis oficiais: master, cadastro ou operador."""
    if conta_master:
        return "master"
    p = (papel or "").strip().lower()
    if p in PAPEIS_VALIDOS:
        return p
    return "operador"


def papel_pode_estornar(papel: Optional[str], conta_master: bool = False) -> bool:
    """Apenas 'master' e 'cadastro' podem cancelar pedido já realizado (estorno de estoque)."""
    return normalizar_papel(papel, conta_master=conta_master) in ("master", "cadastro")


def papel_pode_gerenciar_cadastros(papel: Optional[str], conta_master: bool = False) -> bool:
    """Apenas 'master' e 'cadastro' podem gerenciar produtos, impressoras, setores, turnos e ajustes de estoque."""
    return normalizar_papel(papel, conta_master=conta_master) in ("master", "cadastro")


def papel_pode_acessar_ti(papel: Optional[str], conta_master: bool = False) -> bool:
    """Apenas 'master' pode acessar gestão de usuários, backups, licença, API Keys, webhooks e Portal TI."""
    return normalizar_papel(papel, conta_master=conta_master) == "master"


def validar_protecao_master(
    usuario_alvo: str,
    acao: str = "modificar",
    is_master: Optional[bool] = None,
) -> None:
    """
    Proteção dinâmica do Usuário Master Principal (admin.conta_master / is_master == True):
    impede exclusão, desativação, rebaixamento ou alteração não autorizada da conta Master
    cadastrada no banco de dados (fail-closed em caso de erro de consulta ao banco).
    """
    alvo_protegido = bool(is_master) if is_master is not None else False
    if is_master is None and usuario_alvo and usuario_alvo.strip():
        alvo_norm = usuario_alvo.strip().lower()
        try:
            from sqlalchemy import func, select
            from database import get_db, Admin

            with get_db() as db:
                adm = db.execute(
                    select(Admin).where(func.lower(Admin.usuario) == alvo_norm)
                ).scalar_one_or_none()
                if adm is not None and bool(adm.conta_master):
                    alvo_protegido = True
        except Exception as exc:
            # Fail-closed: nunca liberar operação sensível se a verificação do Master falhar
            raise PermissionError(
                f"Não foi possível verificar a proteção da conta Master (fail-closed): {exc}"
            ) from exc

    if alvo_protegido:
        acao_low = (acao or "").strip().lower()
        if any(k in acao_low for k in ("exclu", "desativ", "bloque", "remover", "delet")):
            raise PermissionError("O usuário Master principal não pode ser excluído ou desativado.")
        raise PermissionError(
            f"A conta Master principal '{usuario_alvo}' é protegida pelo núcleo de segurança "
            f"e não pode ser {acao_low or 'modific'}ada desta forma."
        )


def validar_forca_senha(senha: str) -> Tuple[bool, str]:
    """
    Valida requisitos mínimos de segurança de senha com base em
    TAMANHO_MIN_SENHA e SENHAS_PADRAO_INSEGURAS.
    Retorna (valida: bool, mensagem: str).
    """
    senha_limpa = (senha or "").strip()
    if len(senha_limpa) < TAMANHO_MIN_SENHA:
        return False, f"A senha deve ter ao menos {TAMANHO_MIN_SENHA} caracteres."
    if senha_limpa.lower() in {s.lower() for s in SENHAS_PADRAO_INSEGURAS}:
        return False, "Escolha uma senha diferente das senhas padrão inseguras."
    return True, "Senha válida."
