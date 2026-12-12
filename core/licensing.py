"""
Licenciamento SaaS 100% Offline com Assinatura Criptográfica Ed25519 (core.licensing)
Sistema SaaS de Gestão de Estoque e Requisições — Fazenda de Impressão 3D

Características de segurança e arquitetura:
- ZERO dependências ou chamadas de rede (100% offline).
- Verificação criptográfica assimétrica Ed25519 (chaves no formato 3DFARM.<payload>.<assinatura>).
- Período de Teste (Trial) automático de 14 dias na primeira inicialização (persistido em configuracoes).
- Vínculo opcional por hardware via Machine ID determinístico offline (HW-XXXX-XXXX).
- Planos SaaS suportados: TRIAL (3 impressoras), STARTER (5 impressoras), PRO (15 impressoras + IA),
  SCALE (35 impressoras + IA) e ENTERPRISE (ilimitado + IA + API externa + Webhooks).
- Cota de impressoras aplicada também na camada ORM (hooks before_insert/before_update em database.py)
  via LimitePlanoExcedidoError, garantindo zero bypass entre Desktop, Portal /ti e API.
"""

import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import platform
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import urllib.error
import urllib.request
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from core.audit import registrar_auditoria

log = logging.getLogger("estoque.licensing")

# Chave pública Ed25519 (32 bytes raw em Base64) usada para validar chaves emitidas pelo fornecedor.
# Embutida de forma fixa no código (nunca sobrescrevível via .env ou variáveis de ambiente).
PUBLIC_KEY_B64 = "SWIgF-M-NQti8ZqdJ8xgVlQMmhqrmkz28au1nmOSrts"

TRIAL_DIAS_PADRAO = 14
ALERTA_VENCIMENTO_DIAS = 15
CARENCIA_DIAS = 7

CONFIG_REVOGADOS_CACHE = "licenca_revogados_cache"
CONFIG_REVOGADA_INFO = "licenca_revogada_info"
PREFIXO_TOKEN_REVOGACAO = "3DFARM-REV-"

# Cache em memória para evitar re-consultas repetidas ao alternar telas na UI Desktop
_CACHED_MACHINE_ID: Optional[str] = None
_CACHED_STATUS_LICENCA: Optional[Dict[str, Any]] = None
_CACHED_STATUS_TS: float = 0.0
_CACHED_STATUS_CTX: Optional[tuple] = None
_STATUS_CACHE_TTL_SEG: float = 15.0

PLANOS_SAAS: Dict[str, Dict[str, Any]] = {
    "TRIAL": {
        "nome": "Trial (14 dias)",
        "max_impressoras": 3,
        "ia_padroes": False,
        "analise_ia": False,
        "api_externa": False,
        "webhooks": False,
    },
    "STARTER": {
        "nome": "Starter",
        "max_impressoras": 5,
        "ia_padroes": False,
        "analise_ia": False,
        "api_externa": False,
        "webhooks": False,
    },
    "PRO": {
        "nome": "Pro",
        "max_impressoras": 15,
        "ia_padroes": True,
        "analise_ia": True,
        "api_externa": False,
        "webhooks": False,
    },
    "SCALE": {
        "nome": "Scale",
        "max_impressoras": 35,
        "ia_padroes": True,
        "analise_ia": True,
        "api_externa": False,
        "webhooks": False,
    },
    "ENTERPRISE": {
        "nome": "Enterprise",
        "max_impressoras": None,  # Ilimitado
        "ia_padroes": True,
        "analise_ia": True,
        "api_externa": True,
        "webhooks": True,
    },
}


PLANOS_ILIMITADOS = frozenset({"ENTERPRISE"})

# Sugestão de upgrade exibida quando o limite de impressoras do plano é atingido
SUGESTOES_UPGRADE: Dict[str, str] = {
    "TRIAL": "STARTER, PRO ou SCALE",
    "STARTER": "PRO ou SCALE",
    "PRO": "SCALE ou ENTERPRISE",
    "SCALE": "ENTERPRISE",
}


class LimitePlanoExcedidoError(PermissionError):
    """
    Lançada quando cadastrar ou reativar uma impressora excederia o limite do plano SaaS ativo
    (ou quando a licença está bloqueada/expirada). Capturada pela UI Desktop (aviso amigável)
    e pelo Flask (HTTP 403/402 com JSON).
    """

    def __init__(
        self,
        mensagem: str,
        plano: Optional[str] = None,
        max_impressoras: Optional[int] = None,
        qtd_ativas: Optional[int] = None,
        status_http: int = 403,
    ):
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.plano = plano
        self.max_impressoras = max_impressoras
        self.qtd_ativas = qtd_ativas
        self.status_http = status_http

    def __str__(self) -> str:
        return self.mensagem


def obter_limite_impressoras(licenca: Optional[Dict[str, Any]]) -> Optional[int]:
    """
    Retorna o limite ESTRITO de impressoras ativas do plano:
    TRIAL=3, STARTER=5, PRO=15, SCALE=35, ENTERPRISE=None (ilimitado).
    Overrides antigos/obsoletos de 0 ou None no payload são IGNORADOS para qualquer plano
    que não seja explicitamente ENTERPRISE. Planos desconhecidos/inválidos caem no limite TRIAL.
    """
    lic = licenca if isinstance(licenca, dict) else {}
    plano = str(lic.get("plano") or "").strip().upper()
    if plano in PLANOS_ILIMITADOS:
        return None
    regras = PLANOS_SAAS.get(plano) or PLANOS_SAAS["TRIAL"]
    return int(regras["max_impressoras"])


def _formatar_limite_impressoras_texto(max_impressoras: Optional[int]) -> str:
    if max_impressoras is None or int(max_impressoras) <= 0:
        return "Impressoras ilimitadas"
    return f"Até {int(max_impressoras)} impressoras"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(texto: str) -> bytes:
    limpo = (texto or "").strip()
    pad = "=" * ((4 - len(limpo) % 4) % 4)
    return base64.urlsafe_b64decode((limpo + pad).encode("ascii"))


def normalizar_cnpj(cnpj: str) -> str:
    """Remove máscara e retorna apenas dígitos do CNPJ para comparação determinística."""
    return re.sub(r"\D", "", str(cnpj or ""))


def normalizar_machine_id(machine_id: str) -> str:
    """Normaliza Machine ID (.strip().upper()) para comparação determinística."""
    return str(machine_id or "").strip().upper()


def _canonical_revogados_bytes(
    revoked_machine_ids: List[str],
    revoked_cnpjs: List[str],
    updated_at: str,
) -> bytes:
    corpo = {
        "revoked_cnpjs": list(revoked_cnpjs),
        "revoked_machine_ids": list(revoked_machine_ids),
        "updated_at": str(updated_at),
    }
    return json.dumps(corpo, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")


def assinar_lista_revogacao(
    revoked_machine_ids: List[str],
    revoked_cnpjs: List[str],
    private_key: Ed25519PrivateKey,
    updated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Gera e assina criptograficamente com Ed25519 o arquivo revogados.json contendo
    revoked_machine_ids, revoked_cnpjs, updated_at e signature (Base64url).
    """
    mids = sorted({
        normalizar_machine_id(m)
        for m in (revoked_machine_ids or [])
        if normalizar_machine_id(m) and normalizar_machine_id(m) != "*"
    })
    cnpjs = sorted({
        normalizar_cnpj(c)
        for c in (revoked_cnpjs or [])
        if normalizar_cnpj(c)
    })
    ts = (updated_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")).strip()
    assinatura = private_key.sign(_canonical_revogados_bytes(mids, cnpjs, ts))
    return {
        "revoked_machine_ids": mids,
        "revoked_cnpjs": cnpjs,
        "updated_at": ts,
        "signature": _b64url_encode(assinatura),
    }


def validar_lista_revogacao(dados: Union[str, bytes, Dict[str, Any]]) -> Dict[str, Any]:
    """
    Valida criptograficamente uma lista revogados.json contra a chave pública Ed25519
    embutida (PUBLIC_KEY_B64). Rejeita qualquer arquivo sem assinatura ou adulterado.
    """
    if isinstance(dados, bytes):
        try:
            obj = json.loads(dados.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"JSON da lista de revogação inválido: {exc}")
    elif isinstance(dados, str):
        try:
            obj = json.loads(dados)
        except Exception as exc:
            raise ValueError(f"JSON da lista de revogação inválido: {exc}")
    elif isinstance(dados, dict):
        obj = dados
    else:
        raise ValueError("Lista de revogação deve ser dict, str ou bytes JSON.")

    if not isinstance(obj, dict):
        raise ValueError("Estrutura de revogados.json inválida (esperado objeto JSON).")

    sig_b64 = str(obj.get("signature") or "").strip()
    if not sig_b64:
        raise ValueError("Lista de revogação sem assinatura criptográfica Ed25519.")

    mids_raw = obj.get("revoked_machine_ids")
    cnpjs_raw = obj.get("revoked_cnpjs")
    updated_at = str(obj.get("updated_at") or "").strip()
    if not isinstance(mids_raw, list) or not isinstance(cnpjs_raw, list) or not updated_at:
        raise ValueError("Campos obrigatórios ausentes em revogados.json (revoked_machine_ids, revoked_cnpjs, updated_at).")

    # Mantém a exata ordem/conteúdo enviado para que qualquer adulteração invalide a assinatura
    mids_exact = [str(x) for x in mids_raw]
    cnpjs_exact = [str(x) for x in cnpjs_raw]

    try:
        assinatura_bytes = _b64url_decode(sig_b64)
        pub = _carregar_chave_publica()
        pub.verify(assinatura_bytes, _canonical_revogados_bytes(mids_exact, cnpjs_exact, updated_at))
    except InvalidSignature:
        raise ValueError("Assinatura Ed25519 de revogados.json inválida ou arquivo adulterado.")
    except Exception as exc:
        raise ValueError(f"Falha ao verificar assinatura de revogados.json: {exc}")

    return {
        "revoked_machine_ids": [normalizar_machine_id(m) for m in mids_exact if normalizar_machine_id(m) and normalizar_machine_id(m) != "*"],
        "revoked_cnpjs": [normalizar_cnpj(c) for c in cnpjs_exact if normalizar_cnpj(c)],
        "updated_at": updated_at,
        "signature": sig_b64,
        "raw": {
            "revoked_machine_ids": mids_exact,
            "revoked_cnpjs": cnpjs_exact,
            "updated_at": updated_at,
            "signature": sig_b64,
        },
    }


def assinar_token_revogacao(
    private_key: Ed25519PrivateKey,
    machine_id: str = "*",
    cnpj: str = "",
    motivo: str = "Licença revogada pelo fornecedor.",
    emitida_em: Optional[str] = None,
) -> str:
    """
    Emite token offline imediato de revogação no formato:
    3DFARM-REV-<payload_b64url>.<assinatura_ed25519_b64url>
    """
    hw_norm = (machine_id or "*").strip().upper() or "*"
    cnpj_norm = normalizar_cnpj(cnpj)
    if hw_norm == "*" and not cnpj_norm:
        raise ValueError("Informe ao menos um Machine ID ou CNPJ para emitir o token de revogação.")

    ts = (emitida_em or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")).strip()
    payload = {
        "tipo": "revogacao",
        "machine_id": hw_norm,
        "cnpj": cnpj_norm,
        "motivo": (motivo or "Licença revogada pelo fornecedor.").strip(),
        "emitida_em": ts,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    assinatura = private_key.sign(f"{PREFIXO_TOKEN_REVOGACAO}{payload_b64}".encode("ascii"))
    return f"{PREFIXO_TOKEN_REVOGACAO}{payload_b64}.{_b64url_encode(assinatura)}"


def validar_token_revogacao(
    token: str,
    machine_id_atual: Optional[str] = None,
    cnpj_atual: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Valida criptograficamente um token de revogação offline (3DFARM-REV-<payload>.<sig>)
    contra a chave pública Ed25519. Rejeita tokens adulterados ou destinados a outro cliente.
    """
    token_limpo = (token or "").strip()
    if not token_limpo.startswith(PREFIXO_TOKEN_REVOGACAO):
        raise ValueError("Formato de token de revogação inválido (esperado prefixo '3DFARM-REV-').")

    corpo = token_limpo[len(PREFIXO_TOKEN_REVOGACAO):]
    if "." not in corpo:
        raise ValueError("Token de revogação malformado (assinatura ausente).")

    payload_b64, sig_b64 = corpo.split(".", 1)
    try:
        assinatura_bytes = _b64url_decode(sig_b64)
        payload_bytes = _b64url_decode(payload_b64)
        pub = _carregar_chave_publica()
        pub.verify(assinatura_bytes, f"{PREFIXO_TOKEN_REVOGACAO}{payload_b64}".encode("ascii"))
    except InvalidSignature:
        raise ValueError("Assinatura digital Ed25519 do token de revogação inválida.")
    except Exception as exc:
        raise ValueError(f"Erro ao verificar token de revogação: {exc}")

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Payload JSON do token de revogação inválido: {exc}")

    if not isinstance(payload, dict) or payload.get("tipo") != "revogacao":
        raise ValueError("Payload do token de revogação inválido.")

    hw_alvo = str(payload.get("machine_id") or "*").strip().upper()
    cnpj_alvo = normalizar_cnpj(payload.get("cnpj") or "")
    hw_local = (machine_id_atual or obter_machine_id()).strip().upper()
    cnpj_local = normalizar_cnpj(cnpj_atual or "")

    bate_hw = hw_alvo not in ("", "*") and hw_alvo == hw_local
    bate_cnpj = bool(cnpj_alvo) and bool(cnpj_local) and cnpj_alvo == cnpj_local
    if not (bate_hw or bate_cnpj):
        raise ValueError(
            f"Token de revogação não corresponde a este servidor "
            f"(alvo MachineID={hw_alvo or '*'}, CNPJ={cnpj_alvo or '—'}; local={hw_local})."
        )

    return {
        "machine_id": hw_alvo,
        "cnpj": cnpj_alvo,
        "motivo": str(payload.get("motivo") or "Licença revogada pelo fornecedor.").strip(),
        "emitida_em": str(payload.get("emitida_em") or "").strip(),
        "token": token_limpo,
    }


def obter_caminho_revogados_local() -> str:
    """Retorna o caminho padrão de revogados.json na pasta da aplicação (APP_DIR)."""
    from config import APP_DIR

    return os.path.join(APP_DIR, "revogados.json")


def _corresponde_lista_revogacao(
    lista_validada: Dict[str, Any],
    hw_local: str,
    cnpj_ativo: str = "",
) -> bool:
    hw_norm = normalizar_machine_id(hw_local)
    cnpj_norm = normalizar_cnpj(cnpj_ativo)
    mids_norm = {normalizar_machine_id(m) for m in (lista_validada.get("revoked_machine_ids") or [])}
    cnpjs_norm = {normalizar_cnpj(c) for c in (lista_validada.get("revoked_cnpjs") or [])}
    if hw_norm and hw_norm in mids_norm:
        return True
    if cnpj_norm and cnpj_norm in cnpjs_norm:
        return True
    return False


def verificar_revogacao_local(
    hw_local: str,
    cnpj_ativo: str = "",
    revogados_cache_json: str = "",
    revogada_info_json: str = "",
    caminho_arquivo_local: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Verifica criptograficamente (100% offline) se o servidor (Machine ID ou CNPJ) está revogado
    usando: (1) arquivo local revogados.json, (2) cache assinado no banco e (3) estado persistido
    com prova Ed25519 (lista assinada ou token 3DFARM-REV-).
    Qualquer dado não assinado ou adulterado é ignorado com segurança.
    """
    # 1) Arquivo local revogados.json (ex: baixado em background ou copiado manualmente)
    arq_local = caminho_arquivo_local if caminho_arquivo_local is not None else obter_caminho_revogados_local()
    if arq_local and os.path.isfile(arq_local):
        try:
            with open(arq_local, "rb") as fh:
                validada = validar_lista_revogacao(fh.read())
            if _corresponde_lista_revogacao(validada, hw_local, cnpj_ativo):
                return {
                    "revogada": True,
                    "motivo": "Licença constante na lista oficial de revogação assinada (revogados.json).",
                    "updated_at": validada["updated_at"],
                    "proof_type": "revocation_list",
                    "proof": validada["raw"],
                }
        except Exception as exc:
            log.warning("Arquivo local revogados.json ignorado (assinatura inválida/corrompida): %s", exc)

    # 2) Cache assinado em configuracoes[licenca_revogados_cache]
    if revogados_cache_json:
        try:
            validada_db = validar_lista_revogacao(revogados_cache_json)
            if _corresponde_lista_revogacao(validada_db, hw_local, cnpj_ativo):
                return {
                    "revogada": True,
                    "motivo": "Licença constante na lista oficial de revogação assinada.",
                    "updated_at": validada_db["updated_at"],
                    "proof_type": "revocation_list",
                    "proof": validada_db["raw"],
                }
        except Exception as exc:
            log.warning("Cache DB licenca_revogados_cache ignorado (assinatura inválida): %s", exc)

    # 3) Estado revogado persistido localmente com prova criptográfica (sobrevive offline / sem arquivo)
    if revogada_info_json:
        try:
            info = json.loads(revogada_info_json)
            if isinstance(info, dict) and info.get("revogada"):
                ptype = str(info.get("proof_type") or "").strip()
                proof = info.get("proof")
                if ptype == "token" and isinstance(proof, str):
                    dados_tok = validar_token_revogacao(proof, machine_id_atual=hw_local, cnpj_atual=cnpj_ativo)
                    return {
                        "revogada": True,
                        "motivo": dados_tok.get("motivo") or "Licença revogada via token criptográfico.",
                        "updated_at": dados_tok.get("emitida_em") or info.get("updated_at") or "",
                        "proof_type": "token",
                        "proof": proof,
                    }
                if ptype == "revocation_list" and isinstance(proof, dict):
                    validada_proof = validar_lista_revogacao(proof)
                    if _corresponde_lista_revogacao(validada_proof, hw_local, cnpj_ativo):
                        return {
                            "revogada": True,
                            "motivo": str(info.get("motivo") or "Licença revogada pelo fornecedor."),
                            "updated_at": validada_proof["updated_at"],
                            "proof_type": "revocation_list",
                            "proof": validada_proof["raw"],
                        }
        except Exception as exc:
            log.warning("Estado licenca_revogada_info ignorado (prova criptográfica inválida): %s", exc)

    return None


def obter_machine_id() -> str:
    """
    Gera um identificador determinístico 100% offline da máquina/servidor no formato HW-XXXX-XXXX.
    Resultado cacheado em memória (_CACHED_MACHINE_ID) após a primeira leitura.
    Não realiza qualquer chamada de rede.
    """
    global _CACHED_MACHINE_ID
    if _CACHED_MACHINE_ID is not None:
        return _CACHED_MACHINE_ID

    partes = [
        platform.system() or "OS",
        platform.machine() or "ARCH",
        platform.node() or "HOST",
        hex(uuid.getnode()),
    ]
    digest = hashlib.sha256("|".join(partes).encode("utf-8")).hexdigest().upper()
    _CACHED_MACHINE_ID = f"HW-{digest[:4]}-{digest[4:8]}"
    return _CACHED_MACHINE_ID


def invalidar_cache_licenca() -> None:
    """Limpa imediatamente o cache de 15s de obter_status_licenca()."""
    global _CACHED_STATUS_LICENCA, _CACHED_STATUS_TS, _CACHED_STATUS_CTX
    _CACHED_STATUS_LICENCA = None
    _CACHED_STATUS_TS = 0.0
    _CACHED_STATUS_CTX = None


def _carregar_chave_publica() -> Ed25519PublicKey:
    b64_val = PUBLIC_KEY_B64.strip()
    norm = b64_val.replace("+", "-").replace("/", "_")
    pad = "=" * ((4 - len(norm) % 4) % 4)
    raw = base64.urlsafe_b64decode((norm + pad).encode("ascii"))
    if len(raw) != 32:
        raise ValueError("Chave pública Ed25519 inválida (esperados 32 bytes).")
    return Ed25519PublicKey.from_public_bytes(raw)


def assinar_chave_licenca(payload: Dict[str, Any], private_key: Ed25519PrivateKey) -> str:
    """
    Utilitário offline para emissão/teste de chaves assinadas no formato:
    3DFARM.<payload_b64url>.<assinatura_ed25519_b64url>
    """
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    assinatura = private_key.sign(payload_b64.encode("ascii"))
    sig_b64 = _b64url_encode(assinatura)
    return f"3DFARM.{payload_b64}.{sig_b64}"


def extrair_chave_publica_b64(private_key: Ed25519PrivateKey) -> str:
    """Extrai a chave pública Ed25519 raw (32 bytes) em Base64url a partir de uma chave privada."""
    raw_pub = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return _b64url_encode(raw_pub)


def validar_chave_licenca(chave: str, machine_id_atual: Optional[str] = None) -> Dict[str, Any]:
    """
    Valida criptograficamente uma chave de licença offline (3DFARM.<payload>.<signature>)
    usando Ed25519, sem acesso à internet.
    Retorna o payload decodificado e normalizado em caso de sucesso; lança ValueError caso inválida.
    """
    chave_limpa = (chave or "").strip()
    partes = chave_limpa.split(".")
    if len(partes) != 3 or partes[0] != "3DFARM":
        raise ValueError("Formato de chave inválido. A chave deve iniciar com '3DFARM.<payload>.<assinatura>'.")

    _, payload_b64, sig_b64 = partes
    try:
        assinatura_bytes = _b64url_decode(sig_b64)
        payload_bytes = _b64url_decode(payload_b64)
    except Exception as exc:
        raise ValueError(f"Codificação Base64 da licença corrompida: {exc}")

    try:
        pub = _carregar_chave_publica()
        pub.verify(assinatura_bytes, payload_b64.encode("ascii"))
    except InvalidSignature:
        raise ValueError("Assinatura digital Ed25519 inválida. Chave adulterada ou não autorizada.")
    except Exception as exc:
        raise ValueError(f"Erro ao verificar assinatura da licença: {exc}")

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Payload JSON da licença inválido: {exc}")

    if not isinstance(payload, dict):
        raise ValueError("Payload da licença deve ser um objeto JSON válido.")

    plano = str(payload.get("plano") or "").strip().upper()
    if plano not in ("STARTER", "PRO", "SCALE", "ENTERPRISE"):
        raise ValueError(f"Plano de licença inválido: '{plano}'. Use STARTER, PRO, SCALE ou ENTERPRISE.")

    cliente = str(payload.get("cliente") or "").strip()
    if not cliente:
        raise ValueError("Payload da licença não informa o nome do cliente.")

    expira_str = str(payload.get("expira_em") or "").strip()
    try:
        expira_dt = date.fromisoformat(expira_str[:10])
    except ValueError:
        raise ValueError("Data de expiração inválida na licença (esperado YYYY-MM-DD).")

    hw_alvo = str(payload.get("machine_id") or "*").strip().upper()
    hw_local = (machine_id_atual or obter_machine_id()).strip().upper()
    if hw_alvo not in ("", "*") and hw_alvo != hw_local:
        raise ValueError(
            f"Licença vinculada a outro servidor (esperado {hw_alvo}, este servidor é {hw_local})."
        )

    regras_plano = PLANOS_SAAS[plano]
    # Limite estrito por plano: ignora overrides obsoletos (0/None = "ilimitado") fora do ENTERPRISE
    max_imp = obter_limite_impressoras({"plano": plano})

    ia_ok = bool(payload.get("analise_ia", payload.get("ia_padroes", regras_plano["analise_ia"])))

    return {
        "cliente": cliente,
        "cnpj": str(payload.get("cnpj") or "").strip(),
        "plano": plano,
        "plano_nome": regras_plano["nome"],
        "expira_em": expira_dt.isoformat(),
        "expira_em_br": expira_dt.strftime("%d/%m/%Y"),
        "machine_id_licenca": hw_alvo,
        "max_impressoras": max_imp,
        "limite_impressoras_texto": _formatar_limite_impressoras_texto(max_imp),
        "ia_padroes": ia_ok,
        "analise_ia": ia_ok,
        "api_externa": bool(payload.get("api_externa", regras_plano["api_externa"])),
        "webhooks": bool(payload.get("webhooks", regras_plano["webhooks"])),
    }


def _obter_ou_iniciar_trial_data() -> date:
    """Lê 'trial_iniciado_em' em configuracoes; se ausente, registra a data atual no primeiro startup."""
    hoje = date.today()
    try:
        from database import obter_config, salvar_config

        salvo = obter_config("trial_iniciado_em", "").strip()
        if salvo:
            return date.fromisoformat(salvo[:10])
        salvar_config(
            "trial_iniciado_em",
            hoje.isoformat(),
            "Data de início do período de avaliação (Trial 14 dias)",
        )
    except Exception as exc:
        log.warning("Não foi possível persistir trial_iniciado_em: %s", exc)
    return hoje


def obter_status_licenca(forcar_atualizacao: bool = False) -> Dict[str, Any]:
    """
    Calcula 100% offline o estado atual da licença ou do período Trial de 14 dias.
    Cacheado em memória por 15 segundos (invalidado imediatamente ao ativar nova licença).
    Status possíveis: 'trial', 'ativa', 'alerta_vencimento', 'carencia', 'expirada'.
    """
    global _CACHED_STATUS_LICENCA, _CACHED_STATUS_TS, _CACHED_STATUS_CTX

    hoje = date.today()
    ctx_atual = (
        hoje.isoformat(),
        PUBLIC_KEY_B64,
        os.getenv("DATABASE_URL", ""),
    )
    agora_mono = time.monotonic()
    if (
        not forcar_atualizacao
        and _CACHED_STATUS_LICENCA is not None
        and _CACHED_STATUS_CTX == ctx_atual
        and (agora_mono - _CACHED_STATUS_TS) < _STATUS_CACHE_TTL_SEG
    ):
        return dict(_CACHED_STATUS_LICENCA)

    hw_local = obter_machine_id()
    chave_salva = ""
    revogados_cache_json = ""
    revogada_info_json = ""
    try:
        from database import obter_config

        chave_salva = obter_config("licenca_chave", "").strip()
        revogados_cache_json = obter_config(CONFIG_REVOGADOS_CACHE, "").strip()
        revogada_info_json = obter_config(CONFIG_REVOGADA_INFO, "").strip()
    except Exception as exc:
        log.warning("Erro ao consultar configurações de licença no banco: %s", exc)

    def _persistir_revogacao(rev_info: Dict[str, Any]) -> None:
        try:
            from database import salvar_config

            novo_json = json.dumps(rev_info, ensure_ascii=False, sort_keys=True)
            if novo_json != revogada_info_json:
                salvar_config(
                    CONFIG_REVOGADA_INFO,
                    novo_json,
                    "Estado de revogação criptográfica da licença (persistido localmente)",
                )
        except Exception as exc:
            log.warning("Falha ao persistir estado de revogação no banco: %s", exc)

    resultado = _montar_status_licenca(
        chave_salva,
        _obter_ou_iniciar_trial_data,
        hoje,
        hw_local,
        revogados_cache_json=revogados_cache_json,
        revogada_info_json=revogada_info_json,
        persistir_revogacao=_persistir_revogacao,
    )

    _CACHED_STATUS_LICENCA = dict(resultado)
    _CACHED_STATUS_TS = agora_mono
    _CACHED_STATUS_CTX = ctx_atual
    return resultado


def _contexto_cache_licenca(hoje: date) -> tuple:
    return (
        hoje.isoformat(),
        PUBLIC_KEY_B64,
        os.getenv("DATABASE_URL", ""),
    )


def obter_status_licenca_por_conexao(connection: Any) -> Dict[str, Any]:
    """
    Calcula o status da licença reutilizando a MESMA conexão SQL da transação em andamento
    (usado pelos hooks SQLAlchemy before_insert/before_update de Impressora).
    Evita abrir uma segunda sessão/conexão no meio de um flush (deadlocks em SQLite/StaticPool)
    e nunca escreve no banco. Reaproveita o cache de 15s quando válido.
    """
    hoje = date.today()
    if (
        _CACHED_STATUS_LICENCA is not None
        and _CACHED_STATUS_CTX == _contexto_cache_licenca(hoje)
        and (time.monotonic() - _CACHED_STATUS_TS) < _STATUS_CACHE_TTL_SEG
    ):
        return dict(_CACHED_STATUS_LICENCA)

    from sqlalchemy import text as _sql_text

    valores: Dict[str, str] = {}
    try:
        rows = connection.execute(
            _sql_text(
                "SELECT chave, valor FROM configuracoes WHERE chave IN "
                "('licenca_chave', 'trial_iniciado_em', 'licenca_revogados_cache', 'licenca_revogada_info')"
            )
        ).fetchall()
        valores = {str(r[0]): str(r[1] or "") for r in rows}
    except Exception as exc:
        log.warning("Falha ao ler licença via conexão ativa: %s", exc)

    def _inicio_trial() -> date:
        salvo = valores.get("trial_iniciado_em", "").strip()
        try:
            return date.fromisoformat(salvo[:10]) if salvo else hoje
        except ValueError:
            return hoje

    return _montar_status_licenca(
        valores.get("licenca_chave", "").strip(),
        _inicio_trial,
        hoje,
        obter_machine_id(),
        revogados_cache_json=valores.get(CONFIG_REVOGADOS_CACHE, "").strip(),
        revogada_info_json=valores.get(CONFIG_REVOGADA_INFO, "").strip(),
        persistir_revogacao=None,
    )


def _montar_status_licenca(
    chave_salva: str,
    obter_inicio_trial: Any,
    hoje: date,
    hw_local: str,
    revogados_cache_json: str = "",
    revogada_info_json: str = "",
    persistir_revogacao: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Monta o dicionário de status (ativa/alerta/carência/expirada/revogada/trial) a partir da chave salva."""
    resultado: Dict[str, Any]
    dados_lic: Optional[Dict[str, Any]] = None
    erro_chave: Optional[str] = None

    if chave_salva:
        try:
            dados_lic = validar_chave_licenca(chave_salva, machine_id_atual=hw_local)
        except ValueError as exc:
            erro_chave = str(exc)

    cnpj_ativo = str((dados_lic or {}).get("cnpj") or "").strip()
    rev_info = verificar_revogacao_local(
        hw_local=hw_local,
        cnpj_ativo=cnpj_ativo,
        revogados_cache_json=revogados_cache_json,
        revogada_info_json=revogada_info_json,
    )
    if rev_info is not None:
        if persistir_revogacao is not None:
            persistir_revogacao(rev_info)
        motivo_rev = str(rev_info.get("motivo") or "Licença revogada pelo fornecedor.").strip()
        return {
            "status": "revogada",
            "plano": (dados_lic or {}).get("plano") or "REVOGADA",
            "plano_nome": (dados_lic or {}).get("plano_nome") or "Licença Revogada",
            "cliente": (dados_lic or {}).get("cliente") or "Acesso Revogado",
            "cnpj": cnpj_ativo,
            "expira_em": (dados_lic or {}).get("expira_em"),
            "expira_em_br": (dados_lic or {}).get("expira_em_br") or "—",
            "dias_restantes": 0,
            "machine_id": hw_local,
            "max_impressoras": 0,
            "limite_impressoras_texto": "Revogada",
            "ia_padroes": False,
            "analise_ia": False,
            "api_externa": False,
            "webhooks": False,
            "bloqueado": True,
            "chave_configurada": bool(chave_salva),
            "revogada_em": rev_info.get("updated_at") or "",
            "mensagem": f"Licença REVOGADA. {motivo_rev}".strip(),
        }

    if chave_salva:
        if dados_lic is not None:
            dados = dados_lic
            expira_dt = date.fromisoformat(dados["expira_em"])
            dias_restantes = (expira_dt - hoje).days

            if dias_restantes > ALERTA_VENCIMENTO_DIAS:
                status = "ativa"
                bloqueado = False
                msg = f"Licença Ativa: Plano {dados['plano_nome']} ({dados['cliente']}) — Válida até {dados['expira_em_br']}."
            elif 0 <= dias_restantes <= ALERTA_VENCIMENTO_DIAS:
                status = "alerta_vencimento"
                bloqueado = False
                msg = (
                    f"Licença vence em {dias_restantes} dia(s) ({dados['expira_em_br']}) — "
                    f"Plano {dados['plano_nome']} ({dados['cliente']})."
                )
            elif -CARENCIA_DIAS <= dias_restantes < 0:
                status = "carencia"
                bloqueado = False
                dias_carencia = CARENCIA_DIAS + dias_restantes
                msg = (
                    f"Licença em período de carência ({dias_carencia} dia(s) restantes antes do bloqueio) — "
                    f"Renove o Plano {dados['plano_nome']}."
                )
            else:
                status = "expirada"
                bloqueado = True
                msg = f"Licença expirada em {dados['expira_em_br']}. Insira uma nova chave válida para continuar."

            resultado = {
                "status": status,
                "plano": dados["plano"],
                "plano_nome": dados["plano_nome"],
                "cliente": dados["cliente"],
                "cnpj": dados.get("cnpj", ""),
                "expira_em": dados["expira_em"],
                "expira_em_br": dados["expira_em_br"],
                "dias_restantes": max(0, dias_restantes),
                "machine_id": hw_local,
                "max_impressoras": dados["max_impressoras"],
                "limite_impressoras_texto": dados["limite_impressoras_texto"],
                "ia_padroes": dados["ia_padroes"],
                "analise_ia": dados["analise_ia"],
                "api_externa": dados["api_externa"],
                "webhooks": dados["webhooks"],
                "bloqueado": bloqueado,
                "chave_configurada": True,
                "mensagem": msg,
            }
        else:
            resultado = {
                "status": "expirada",
                "plano": "INVALIDA",
                "plano_nome": "Chave Inválida",
                "cliente": "Não Licenciado",
                "cnpj": "",
                "expira_em": None,
                "expira_em_br": "—",
                "dias_restantes": 0,
                "machine_id": hw_local,
                "max_impressoras": 0,
                "limite_impressoras_texto": "Bloqueado",
                "ia_padroes": False,
                "analise_ia": False,
                "api_externa": False,
                "webhooks": False,
                "bloqueado": True,
                "chave_configurada": True,
                "mensagem": f"Chave de licença inválida: {erro_chave}",
            }
    else:
        # Sem chave instalada -> Trial automático de 14 dias
        inicio_trial = obter_inicio_trial()
        fim_trial = inicio_trial + timedelta(days=TRIAL_DIAS_PADRAO)
        dias_restantes = (fim_trial - hoje).days
        regras_trial = PLANOS_SAAS["TRIAL"]

        if dias_restantes >= 0:
            status = "trial"
            bloqueado = False
            msg = (
                f"Período de Teste (Trial) — {dias_restantes} dia(s) restante(s) · "
                f"Até {regras_trial['max_impressoras']} impressoras."
            )
        else:
            status = "expirada"
            bloqueado = True
            msg = "Período de Teste (14 dias) encerrado. Insira uma chave de licença válida para continuar."

        resultado = {
            "status": status,
            "plano": "TRIAL",
            "plano_nome": regras_trial["nome"],
            "cliente": "Avaliação Gratuita",
            "cnpj": "",
            "expira_em": fim_trial.isoformat(),
            "expira_em_br": fim_trial.strftime("%d/%m/%Y"),
            "dias_restantes": max(0, dias_restantes),
            "machine_id": hw_local,
            "max_impressoras": regras_trial["max_impressoras"],
            "limite_impressoras_texto": _formatar_limite_impressoras_texto(regras_trial["max_impressoras"]),
            "ia_padroes": regras_trial["ia_padroes"],
            "analise_ia": regras_trial["analise_ia"],
            "api_externa": regras_trial["api_externa"],
            "webhooks": regras_trial["webhooks"],
            "bloqueado": bloqueado,
            "chave_configurada": False,
            "mensagem": msg,
        }

    return resultado


def aplicar_lista_revogacao(
    dados: Union[str, bytes, Dict[str, Any]],
    origem: str = "DESKTOP",
    salvar_arquivo_local: bool = False,
    caminho_arquivo_local: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Valida criptograficamente uma lista revogados.json (Ed25519), salva em cache local/banco
    e, caso o Machine ID ou CNPJ deste servidor conste na lista, persiste imediatamente o
    estado 'revogada' para bloqueio permanente mesmo offline.
    Lança ValueError se a assinatura for ausente ou inválida.
    """
    validada = validar_lista_revogacao(dados)
    raw_json = json.dumps(validada["raw"], indent=2, ensure_ascii=False)

    from database import obter_config, salvar_config

    salvar_config(
        CONFIG_REVOGADOS_CACHE,
        raw_json,
        f"Cache assinado de revogados.json (atualizado em {validada['updated_at']})",
    )

    if salvar_arquivo_local:
        destino = caminho_arquivo_local or obter_caminho_revogados_local()
        try:
            os.makedirs(os.path.dirname(os.path.abspath(destino)), exist_ok=True)
            with open(destino, "w", encoding="utf-8") as fh:
                fh.write(raw_json + "\n")
        except OSError as exc:
            log.warning("Não foi possível gravar revogados.json local em %s: %s", destino, exc)

    hw_local = obter_machine_id()
    cnpj_ativo = ""
    chave_salva = obter_config("licenca_chave", "").strip()
    if chave_salva:
        try:
            cnpj_ativo = str(validar_chave_licenca(chave_salva, machine_id_atual=hw_local).get("cnpj") or "")
        except ValueError:
            cnpj_ativo = ""

    revogado_aqui = _corresponde_lista_revogacao(validada, hw_local, cnpj_ativo)
    if revogado_aqui:
        rev_info = {
            "revogada": True,
            "motivo": "Licença constante na lista oficial de revogação assinada (revogados.json).",
            "updated_at": validada["updated_at"],
            "proof_type": "revocation_list",
            "proof": validada["raw"],
        }
        salvar_config(
            CONFIG_REVOGADA_INFO,
            json.dumps(rev_info, ensure_ascii=False, sort_keys=True),
            "Estado de revogação criptográfica da licença (persistido localmente)",
        )
        registrar_auditoria(
            "sistema",
            f"Licença revogada criptograficamente via revogados.json (MachineID={hw_local}, updated_at={validada['updated_at']})",
            origem=origem,
        )

    invalidar_cache_licenca()
    return {
        "valido": True,
        "revogado_neste_servidor": revogado_aqui,
        "updated_at": validada["updated_at"],
        "total_machine_ids": len(validada["revoked_machine_ids"]),
        "total_cnpjs": len(validada["revoked_cnpjs"]),
    }


def carregar_revogados_arquivo_local(
    caminho: Optional[str] = None,
    origem: str = "DESKTOP",
) -> Optional[Dict[str, Any]]:
    """Carrega e aplica um arquivo revogados.json local, lançando ValueError se adulterado."""
    alvo = caminho or obter_caminho_revogados_local()
    if not alvo or not os.path.isfile(alvo):
        return None
    with open(alvo, "rb") as fh:
        conteudo = fh.read()
    return aplicar_lista_revogacao(conteudo, origem=origem, salvar_arquivo_local=False)


def aplicar_token_revogacao(
    token: str,
    operador: str = "master",
    origem: str = "WEB",
) -> Dict[str, Any]:
    """
    Aplica um token offline imediato (3DFARM-REV-<payload>.<assinatura>), validando Ed25519,
    persistindo o estado 'revogada' no banco e bloqueando o servidor imediatamente.
    """
    from database import obter_config, salvar_config

    hw_local = obter_machine_id()
    cnpj_ativo = ""
    chave_salva = obter_config("licenca_chave", "").strip()
    if chave_salva:
        try:
            cnpj_ativo = str(validar_chave_licenca(chave_salva, machine_id_atual=hw_local).get("cnpj") or "")
        except ValueError:
            cnpj_ativo = ""

    dados_tok = validar_token_revogacao(token, machine_id_atual=hw_local, cnpj_atual=cnpj_ativo)
    rev_info = {
        "revogada": True,
        "motivo": dados_tok["motivo"],
        "updated_at": dados_tok["emitida_em"],
        "proof_type": "token",
        "proof": dados_tok["token"],
    }
    salvar_config(
        CONFIG_REVOGADA_INFO,
        json.dumps(rev_info, ensure_ascii=False, sort_keys=True),
        f"Licença revogada via token offline ({dados_tok['emitida_em']})",
    )
    invalidar_cache_licenca()
    registrar_auditoria(
        operador or "sistema",
        f"Aplicou token criptográfico de revogação (MachineID={hw_local}): {dados_tok['motivo']}",
        origem=origem,
    )
    return obter_status_licenca(forcar_atualizacao=True)


def verificar_licenca(forcar_atualizacao: bool = False) -> Dict[str, Any]:
    """
    Ponto único de verificação de licença: checa arquivo local revogados.json,
    cache assinado e estado revogado persistido ANTES de retornar status ativo,
    retornando status='revogada' e bloqueado=True imediatamente em caso de revogação.
    """
    return obter_status_licenca(forcar_atualizacao=forcar_atualizacao)


def sincronizar_revogados_remoto(
    repo: Optional[str] = None,
    token: Optional[str] = None,
    tag: Optional[str] = None,
    timeout: float = 12.0,
    salvar_arquivo_local: bool = True,
    origem: str = "WEB",
) -> Dict[str, Any]:
    """
    Sincroniza a lista criptográfica de revogação (revogados.json) a partir da tag dedicada
    'revocation-list' via GitHub Releases API (compatível com repositórios públicos e privados).
    Fluxo:
      1. Verifica eventual revogados.json já presente localmente (offline).
      2. GET https://api.github.com/repos/{repo}/releases/tags/revocation-list
      3. Localiza o asset 'revogados.json' pelo asset ID e baixa seu binário via
         GET https://api.github.com/repos/{repo}/releases/assets/{asset_id}
         com cabeçalho 'Accept: application/octet-stream' (+ 'Authorization: Bearer <token>').
      4. Valida assinatura Ed25519 via aplicar_lista_revogacao() e persiste o bloqueio se revogado.
    Registra claramente qualquer erro HTTP/rede no log do servidor sem derrubar a aplicação.
    """
    from config import (
        APP_VERSION,
        DEFAULT_GITHUB_RELEASE_REPO,
        GITHUB_RELEASE_REPO,
        GITHUB_RELEASE_TOKEN,
        REVOCATION_RELEASE_TAG,
    )

    resultado: Dict[str, Any] = {
        "ok": False,
        "origem": None,
        "revogado_neste_servidor": False,
        "erro": None,
    }

    # 1. Aplica eventual revogados.json já presente em APP_DIR (offline)
    try:
        res_local = carregar_revogados_arquivo_local(origem=origem)
        if res_local:
            resultado.update({"ok": True, "origem": "local", **res_local})
    except Exception as exc:
        log.warning("revogados.json local ignorado (assinatura inválida/corrompida): %s", exc)

    repo_limpo = (repo if repo is not None else GITHUB_RELEASE_REPO or "").strip() or DEFAULT_GITHUB_RELEASE_REPO
    if "/" not in repo_limpo:
        msg = f"GITHUB_RELEASE_REPO inválido ('{repo_limpo}'); esperado formato 'dono/repositorio'."
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado

    tag_limpa = (tag or REVOCATION_RELEASE_TAG or "revocation-list").strip()
    token_limpo = (token if token is not None else GITHUB_RELEASE_TOKEN or "").strip()

    headers_api = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Maancore-Licensing/{APP_VERSION}",
    }
    if token_limpo:
        headers_api["Authorization"] = f"Bearer {token_limpo}"

    url_release = f"https://api.github.com/repos/{repo_limpo}/releases/tags/{tag_limpa}"
    try:
        req_rel = urllib.request.Request(url_release, headers=headers_api, method="GET")
        with urllib.request.urlopen(req_rel, timeout=timeout) as resp_rel:
            dados_rel = json.loads(resp_rel.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        dica = ""
        if exc.code in (401, 403, 404) and not token_limpo:
            dica = " (se o repositório for privado, configure GITHUB_RELEASE_TOKEN no .env)"
        msg = f"HTTP {exc.code} ao consultar {url_release}{dica}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado
    except urllib.error.URLError as exc:
        msg = f"Falha de rede/DNS ao consultar {url_release}: {exc.reason}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado
    except Exception as exc:
        msg = f"Erro inesperado ao consultar {url_release}: {exc}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado

    asset_alvo = None
    for asset in dados_rel.get("assets") or []:
        if str(asset.get("name") or "").strip().lower() == "revogados.json":
            asset_alvo = asset
            break

    if not asset_alvo:
        msg = f"Asset 'revogados.json' não encontrado na release '{tag_limpa}' de {repo_limpo}."
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado

    asset_id = asset_alvo.get("id")
    if asset_id is not None:
        url_download = f"https://api.github.com/repos/{repo_limpo}/releases/assets/{asset_id}"
    else:
        url_download = str(asset_alvo.get("url") or asset_alvo.get("browser_download_url") or "").strip()

    if not url_download:
        msg = f"Asset 'revogados.json' sem URL/ID de download na release '{tag_limpa}'."
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado

    headers_dl = {
        "Accept": "application/octet-stream",
        "User-Agent": f"Maancore-Licensing/{APP_VERSION}",
    }
    if token_limpo:
        headers_dl["Authorization"] = f"Bearer {token_limpo}"

    try:
        req_dl = urllib.request.Request(url_download, headers=headers_dl, method="GET")
        with urllib.request.urlopen(req_dl, timeout=timeout) as resp_dl:
            conteudo_bytes = resp_dl.read()
    except urllib.error.HTTPError as exc:
        msg = f"HTTP {exc.code} ao baixar asset revogados.json ({url_download})"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado
    except urllib.error.URLError as exc:
        msg = f"Falha de rede ao baixar asset revogados.json ({url_download}): {exc.reason}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado
    except Exception as exc:
        msg = f"Erro inesperado ao baixar asset revogados.json: {exc}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
        return resultado

    try:
        res_remoto = aplicar_lista_revogacao(
            conteudo_bytes,
            origem=origem,
            salvar_arquivo_local=salvar_arquivo_local,
        )
        resultado.update({"ok": True, "origem": "github", "erro": None, **res_remoto})
        if res_remoto.get("revogado_neste_servidor"):
            log.warning(
                "[Revogação Remota] Licença deste servidor REVOGADA via %s (tag=%s, updated_at=%s).",
                repo_limpo,
                tag_limpa,
                res_remoto.get("updated_at"),
            )
        else:
            log.info(
                "[Revogação Remota] revogados.json sincronizado com sucesso (%s, tag=%s, IDs=%d, CNPJs=%d).",
                repo_limpo,
                tag_limpa,
                res_remoto.get("total_machine_ids", 0),
                res_remoto.get("total_cnpjs", 0),
            )
    except ValueError as exc:
        msg = f"revogados.json remoto rejeitado na verificação Ed25519: {exc}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg
    except Exception as exc:
        msg = f"Erro ao aplicar revogados.json remoto: {exc}"
        log.warning("[Revogação Remota] %s", msg)
        resultado["erro"] = msg

    return resultado


def validar_e_salvar_licenca(chave: str, operador: str = "master", origem: str = "DESKTOP") -> Dict[str, Any]:
    """
    Valida uma chave de licença Ed25519 offline (ou token de revogação 3DFARM-REV-...),
    persiste em configuracoes, invalida o cache imediatamente e registra em auditoria.
    Retorna o novo dicionário de obter_status_licenca().
    """
    chave_limpa = (chave or "").strip()
    if chave_limpa.startswith(PREFIXO_TOKEN_REVOGACAO):
        return aplicar_token_revogacao(chave_limpa, operador=operador, origem=origem)

    dados_validos = validar_chave_licenca(chave_limpa)

    from database import obter_config, salvar_config

    hw_local = obter_machine_id()
    rev_cache = obter_config(CONFIG_REVOGADOS_CACHE, "").strip()
    if verificar_revogacao_local(
        hw_local=hw_local,
        cnpj_ativo=dados_validos.get("cnpj", ""),
        revogados_cache_json=rev_cache,
        revogada_info_json="",
    ):
        raise ValueError(
            "Esta licença ou servidor consta na lista oficial de revogação assinada e não pode ser ativada."
        )

    salvar_config(
        "licenca_chave",
        chave_limpa,
        f"Licença SaaS Ed25519 ({dados_validos['plano']} — {dados_validos['cliente']})",
    )
    salvar_config(CONFIG_REVOGADA_INFO, "", "Estado de revogação limpo após ativação de nova licença válida")
    invalidar_cache_licenca()
    registrar_auditoria(
        operador or "sistema",
        f"Ativou licença SaaS Plano {dados_validos['plano']} ({dados_validos['cliente']}, válida até {dados_validos['expira_em_br']})",
        origem=origem,
    )
    return obter_status_licenca(forcar_atualizacao=True)


# Alias retrocompatível
ativar_licenca = validar_e_salvar_licenca


def obter_marca_dagua_licenca(status_licenca: Optional[Dict[str, Any]] = None) -> str:
    """
    Retorna a marca d'água corporativa calibrada da Maancore de acordo com o estado da licença:
    - Licenciada ('ativa', 'alerta_vencimento', 'carencia'):
      'maancore • Licenciado para {cliente} (CNPJ: {cnpj})'
    - Revogada ('revogada'):
      'maancore • O núcleo por trás do seu software. (Licença Revogada)'
    - Trial ou Expirada:
      'maancore • O núcleo por trás do seu software. (Avaliação)'
    """
    from config import BRAND_DISPLAY, BRAND_SLOGAN

    lic = status_licenca if isinstance(status_licenca, dict) else obter_status_licenca()
    st = str(lic.get("status") or "").strip().lower()
    if st in ("ativa", "alerta_vencimento", "carencia"):
        cliente = str(lic.get("cliente") or "Cliente").strip()
        cnpj = str(lic.get("cnpj") or "Não informado").strip() or "Não informado"
        return f"{BRAND_DISPLAY} • Licenciado para {cliente} (CNPJ: {cnpj})"
    if st == "revogada":
        return f"{BRAND_DISPLAY} • {BRAND_SLOGAN} (Licença Revogada)"
    return f"{BRAND_DISPLAY} • {BRAND_SLOGAN} (Avaliação)"


def validar_limite_impressoras(
    qtd_ativas_atual: int,
    status_licenca: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Valida se o plano atual permite cadastrar mais uma impressora ativa.
    Limites oficiais: TRIAL=3, STARTER=5, PRO=15, SCALE=35, ENTERPRISE=Ilimitado (None/0).
    Retorna (permitido: bool, mensagem: str).
    """
    lic = status_licenca if isinstance(status_licenca, dict) else obter_status_licenca()
    if lic.get("bloqueado"):
        return False, lic.get("mensagem") or "Licença expirada. Renove sua licença para cadastrar impressoras."

    max_imp = obter_limite_impressoras(lic)
    if max_imp is not None and int(qtd_ativas_atual) >= int(max_imp):
        return False, montar_mensagem_limite_plano(lic, max_imp)
    return True, "OK"


def montar_mensagem_limite_plano(lic: Dict[str, Any], max_imp: Optional[int] = None) -> str:
    """Mensagem amigável padronizada exibida na UI Desktop e nas respostas HTTP 403."""
    plano = str(lic.get("plano") or "TRIAL").strip().upper()
    if plano not in PLANOS_SAAS:
        plano = "TRIAL"
    limite = max_imp if max_imp is not None else obter_limite_impressoras(lic)
    sugestao = SUGESTOES_UPGRADE.get(plano, "ENTERPRISE")
    return (
        f"Limite do plano {plano} atingido (máximo de {int(limite or 0)} impressoras). "
        f"Faça upgrade para o plano {sugestao}."
    )


def verificar_cota_impressoras(
    qtd_ativas_atual: int,
    status_licenca: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Versão estrita de validar_limite_impressoras(): lança LimitePlanoExcedidoError
    (HTTP 403 para limite atingido, 402 para licença bloqueada/expirada).
    """
    lic = status_licenca if isinstance(status_licenca, dict) else obter_status_licenca()
    permitido, msg = validar_limite_impressoras(qtd_ativas_atual, lic)
    if permitido:
        return
    raise LimitePlanoExcedidoError(
        msg,
        plano=str(lic.get("plano") or "").upper() or None,
        max_impressoras=obter_limite_impressoras(lic),
        qtd_ativas=int(qtd_ativas_atual),
        status_http=402 if lic.get("bloqueado") else 403,
    )


def recurso_habilitado(
    recurso: str,
    status_licenca: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Verifica se um recurso comercial está habilitado no plano atual:
    - 'analise_ia' / 'ia_padroes' / 'ia': PRO, SCALE, ENTERPRISE
    - 'api_externa' / 'api' / 'webhooks': exclusivo ENTERPRISE
    """
    lic = status_licenca if isinstance(status_licenca, dict) else obter_status_licenca()
    if lic.get("bloqueado"):
        return False

    chave = (recurso or "").strip().lower()
    if chave in ("analise_ia", "ia_padroes", "ia"):
        return bool(lic.get("analise_ia", lic.get("ia_padroes", False)))
    if chave in ("api_externa", "api", "x_api_key"):
        return bool(lic.get("api_externa", False))
    if chave in ("webhooks", "webhook"):
        return bool(lic.get("webhooks", False))
    return False
