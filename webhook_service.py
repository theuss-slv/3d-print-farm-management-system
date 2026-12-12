"""
Serviço de Notificações de Saída via Webhooks (Outgoing Webhooks Engine)
Sistema SaaS de Gestão de Estoque e Requisições

Permite integração assíncrona desacoplada com ERPs (TOTVS, SAP, Bling), WMS e BI.
Recursos:
1. Despachante não-bloqueante em background (Daemon Threads com timeout curto de 5s).
2. Assinatura criptográfica HMAC-SHA256 no cabeçalho 'X-Webhook-Signature' quando secret_token configurado.
3. Notificações para: 'pedido.criado', 'pedido.realizado', 'estoque.baixo'.
"""

import ipaddress
import json
import logging
import socket
import threading
import hashlib
import hmac
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, List

log = logging.getLogger("estoque.webhook")

# Eventos suportados pelo sistema
EVENTO_PEDIDO_CRIADO = "pedido.criado"
EVENTO_PEDIDO_REALIZADO = "pedido.realizado"
EVENTO_ESTOQUE_BAIXO = "estoque.baixo"
EVENTO_FILAMENTO_CRITICO = "filamento.critico"
EVENTO_CHECKLIST_REALIZADO = "checklist.realizado"
EVENTO_MAQUINA_ALERTA = "maquina.alerta"

EVENTOS_DISPONIVEIS = [
    EVENTO_PEDIDO_CRIADO,
    EVENTO_PEDIDO_REALIZADO,
    EVENTO_ESTOQUE_BAIXO,
    EVENTO_FILAMENTO_CRITICO,
    EVENTO_CHECKLIST_REALIZADO,
    EVENTO_MAQUINA_ALERTA,
]


def calcular_assinatura(payload_bytes: bytes, secret: str) -> str:
    """Calcula o digest hexadecimal HMAC-SHA256 do corpo da requisição."""
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Bloqueia qualquer redirecionamento HTTP (3xx) para evitar bypass de proteção SSRF."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirecionamento HTTP ({code}) bloqueado por política anti-SSRF.",
            headers,
            fp,
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _ip_eh_proibido_ssrf(ip_str: str) -> bool:
    """Retorna True se o IP for privado, loopback, link-local, reservado, multicast ou não especificado."""
    ip_obj = ipaddress.ip_address(ip_str)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validar_url_webhook(url: str) -> str:
    """
    Valida URL de webhook contra SSRF (REQ-009/A8):
    - Permite apenas http:// ou https:// com host não vazio.
    - Rejeita localhost, domínios .local/.internal e IPs privados/loopback/link-local/metadata.
    - Resolve DNS e valida todos os endereços retornados antes do envio.
    """
    url_limpa = (url or "").strip()
    parsed = urllib.parse.urlparse(url_limpa)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL de webhook inválida: use apenas esquemas http:// ou https://.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL de webhook inválida: hostname ausente.")
    if host in ("localhost", "ip6-localhost", "metadata.google.internal") or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"URL de webhook bloqueada por política anti-SSRF (host interno): {host}")

    # Se for IP literal, valida diretamente
    try:
        if _ip_eh_proibido_ssrf(host):
            raise ValueError(f"URL de webhook bloqueada por política anti-SSRF (IP interno/reservado): {host}")
        return url_limpa
    except ValueError as exc:
        if "anti-SSRF" in str(exc):
            raise

    # Resolve DNS e valida todos os IPs retornados
    porta = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, porta, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Não foi possível resolver o host do webhook '{host}': {exc}")

    if not infos:
        raise ValueError(f"Host do webhook '{host}' não retornou endereços IP válidos.")

    for _, _, _, _, sockaddr in infos:
        ip_res = sockaddr[0]
        if _ip_eh_proibido_ssrf(ip_res):
            raise ValueError(f"URL de webhook bloqueada por política anti-SSRF (DNS resolveu para IP interno): {host}")

    return url_limpa


def _enviar_http(
    url: str,
    payload_bytes: bytes,
    evento: str,
    secret_token: Optional[str] = None,
    timeout: float = 5.0
) -> Tuple[bool, int, str]:
    """Executa a requisição HTTP POST para o endpoint do webhook com proteção anti-SSRF e sem redirects."""
    try:
        url_segura = validar_url_webhook(url)
    except ValueError as exc:
        log.warning("Webhook bloqueado por política anti-SSRF [%s]: %s", evento, exc)
        return False, 0, str(exc)

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "Estoque-SaaS-Webhook/1.0",
        "X-Webhook-Event": evento,
    }
    if secret_token:
        headers["X-Webhook-Signature"] = calcular_assinatura(payload_bytes, secret_token)

    req = urllib.request.Request(url_segura, data=payload_bytes, headers=headers, method="POST")
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as response:
            status = response.getcode()
            log.info("Webhook enviado com sucesso para %s [%s]: HTTP %d", url_segura, evento, status)
            return True, status, f"Sucesso (HTTP {status})"
    except urllib.error.HTTPError as exc:
        status = exc.code
        log.warning("Webhook falhou para %s [%s]: HTTP %d", url_segura, evento, status)
        return False, status, f"Falha HTTP {status}"
    except Exception as exc:
        log.warning("Erro de conexão no webhook para %s [%s]: %s", url_segura, evento, exc)
        return False, 0, "Erro de conexão ou timeout no envio do webhook."


def enviar_webhook_sincrono(
    url: str,
    evento: str,
    dados: Dict[str, Any],
    secret_token: Optional[str] = None,
    timeout: float = 5.0
) -> Tuple[bool, int, str]:
    """
    Envia webhook de forma síncrona.
    Útil para testes imediatos de conectividade (ping) no painel de administração e API.
    """
    envelope = {
        "event": evento,
        "timestamp": datetime.now().isoformat(),
        "data": dados
    }
    raw_json = json.dumps(envelope, ensure_ascii=False, default=str).encode("utf-8")
    return _enviar_http(url, raw_json, evento, secret_token, timeout=timeout)


def _worker_disparo_assincrono(evento: str, dados: Dict[str, Any]):
    """Thread worker que pesquisa webhooks ativos inscritos no evento e realiza o envio."""
    try:
        from database import listar_webhooks
        destinos = listar_webhooks(apenas_ativos=True, evento=evento)
        if not destinos:
            return

        envelope = {
            "event": evento,
            "timestamp": datetime.now().isoformat(),
            "data": dados
        }
        raw_json = json.dumps(envelope, ensure_ascii=False, default=str).encode("utf-8")

        for wh in destinos:
            t = threading.Thread(
                target=_enviar_http,
                args=(wh.url, raw_json, evento, wh.secret_token, 5.0),
                daemon=True,
                name=f"WebhookWorker-{wh.id}-{evento}"
            )
            t.start()
    except Exception as exc:
        log.error("Falha inesperada no despachante de webhooks: %s", exc)


def disparar_webhook(evento: str, dados: Dict[str, Any]) -> None:
    """
    Dispara notificação para todos os webhooks ativos inscritos no evento informado.
    Execução completamente não-bloqueante em segundo plano (Daemon Thread).
    """
    thread = threading.Thread(
        target=_worker_disparo_assincrono,
        args=(evento, dados),
        daemon=True,
        name=f"WebhookDispatcher-{evento}"
    )
    thread.start()
