"""
Barramento de Eventos em Tempo Real (core.realtime)
Implementa Pub/Sub thread-safe em memória usando threading.Condition para
alimentar streams Server-Sent Events (SSE) sem polling de banco de dados.
"""

from collections import deque
from datetime import datetime
import json
import threading
from typing import Any, Deque, Dict, Optional, Tuple
import urllib.request


class EventBus:
    """Broadcaster Pub/Sub thread-safe com histórico circular para entregas sem perda."""

    def __init__(self, max_historico: int = 200):
        self._cond = threading.Condition()
        self._seq: int = 0
        self._historico: Deque[Dict[str, Any]] = deque(maxlen=max_historico)

    @property
    def ultimo_id(self) -> int:
        with self._cond:
            return self._seq

    def publicar_evento(self, tipo: str, dados: Optional[Dict[str, Any]] = None) -> int:
        """Publica um novo evento e acorda imediatamente todos os assinantes aguardando."""
        with self._cond:
            self._seq += 1
            evento = {
                "id": self._seq,
                "tipo": str(tipo or "atualizacao").strip(),
                "dados": dados or {},
                "timestamp": datetime.now().isoformat(),
            }
            self._historico.append(evento)
            self._cond.notify_all()
            return self._seq

    def aguardar_evento(
        self,
        ultimo_id: int,
        timeout: float = 25.0
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        """
        Bloqueia até que um evento com id > ultimo_id esteja disponível ou até o timeout.
        Retorna (novo_id, evento_dict) ou (ultimo_id, None) em caso de timeout.
        """
        with self._cond:
            proximo = self._buscar_proximo_bloqueado(ultimo_id)
            if proximo is not None:
                return int(proximo["id"]), proximo

            self._cond.wait(timeout=timeout)
            proximo = self._buscar_proximo_bloqueado(ultimo_id)
            if proximo is not None:
                return int(proximo["id"]), proximo

            return ultimo_id, None

    def _buscar_proximo_bloqueado(self, ultimo_id: int) -> Optional[Dict[str, Any]]:
        if self._seq <= ultimo_id:
            return None
        for ev in self._historico:
            if ev["id"] > ultimo_id:
                return ev
        return None


# Instância singleton global compartilhada no processo
event_bus = EventBus()


def publicar_evento(tipo: str, dados: Optional[Dict[str, Any]] = None) -> int:
    """Atalho para publicar um evento no barramento global."""
    return event_bus.publicar_evento(tipo, dados)


def aguardar_evento(ultimo_id: int, timeout: float = 25.0) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Atalho para aguardar o próximo evento posterior a ultimo_id."""
    return event_bus.aguardar_evento(ultimo_id, timeout=timeout)


def obter_ultimo_evento_id() -> int:
    """Retorna o ID sequencial do último evento publicado no barramento."""
    return event_bus.ultimo_id


def publicar_evento_sse(
    tipo: str,
    dados: Optional[Dict[str, Any]] = None,
    server_url: Optional[str] = None,
    internal_token: Optional[str] = None,
    timeout: float = 1.5,
) -> int:
    """
    Publica no barramento em memória imediatamente e dispara o POST HTTP para
    SERVER_URL/api/eventos/publicar em daemon thread assíncrona com timeout curto (1.5s),
    garantindo zero travamento na thread principal da interface Desktop.
    """
    payload_dados = dados or {}
    ev_id = event_bus.publicar_evento(tipo, payload_dados)

    url_base = (server_url or "").strip().rstrip("/")
    if not url_base:
        try:
            from config import SERVER_URL, FLASK_SECRET_KEY
            url_base = SERVER_URL
            if internal_token is None:
                internal_token = FLASK_SECRET_KEY
        except Exception:
            url_base = ""

    if url_base:
        def _post_bg() -> None:
            try:
                body = json.dumps({"tipo": tipo, "dados": payload_dados}).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if internal_token:
                    headers["X-Internal-Token"] = internal_token
                req = urllib.request.Request(
                    f"{url_base}/api/eventos/publicar",
                    data=body,
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=timeout):
                    pass
            except Exception:
                pass

        threading.Thread(target=_post_bg, daemon=True, name=f"SSEPublish-{tipo}").start()

    return ev_id


# Alias descritivo
notificar_evento_sse = publicar_evento_sse
