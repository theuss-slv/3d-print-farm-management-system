"""
Trilha de Auditoria Imutável (core.audit)
Centraliza o registro de ações operacionais, administrativas e de API na tabela auditoria.
"""

import json
import logging
from datetime import datetime
from typing import Any

log = logging.getLogger("estoque.audit")


ORIGENS_AUDITORIA_VALIDAS = {"DESKTOP", "WEB", "API"}


def registrar_auditoria(usuario: str, acao: str, origem: str = "DESKTOP", detalhes: Any = None) -> None:
    """Registra uma ação de auditoria imutável no banco de dados e no log rotativo."""
    origem_norm = str(origem or "DESKTOP").strip().upper()
    if origem_norm not in ORIGENS_AUDITORIA_VALIDAS:
        origem_norm = "DESKTOP"

    detalhes_str = None
    if detalhes is not None:
        if isinstance(detalhes, (dict, list)):
            detalhes_str = json.dumps(detalhes, ensure_ascii=False, default=str)
        else:
            detalhes_str = str(detalhes)

    try:
        from database import get_db, Auditoria

        with get_db() as db:
            aud = Auditoria(
                data_hora=datetime.now(),
                usuario=usuario or "anônimo",
                origem=origem_norm,
                acao=acao,
                detalhes=detalhes_str
            )
            db.add(aud)
        log.info("AUDITORIA [%s][%s]: %s", origem_norm, usuario, acao)
    except Exception as exc:
        log.error("Falha ao registrar auditoria: %s", exc)
