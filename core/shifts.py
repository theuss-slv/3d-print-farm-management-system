"""
Resolução Dinâmica de Turnos Operacionais (core.shifts)
Suporta turnos regulares e noturnos com virada de meia-noite (overnight rollover),
além de fallback determinístico caso o banco esteja indisponível.
"""

import logging
from datetime import datetime, date, timedelta
from typing import Optional, Tuple

from sqlalchemy import select

log = logging.getLogger("estoque.shifts")


def obter_turno_atual() -> Tuple[str, date, Optional[int]]:
    """
    Resolve o turno operacional ativo dinamicamente a partir da tabela turnos,
    com suporte completo a virada de dia/madrugada (ex: Turno 3).
    Retorna (nome_turno, data_referencia, turno_id).
    """
    agora = datetime.now()
    hora_atual = agora.time()

    try:
        from database import get_db, Turno

        with get_db() as db:
            turnos_ativos = db.execute(
                select(Turno).where(Turno.ativo == True).order_by(Turno.id)
            ).scalars().all()

            for t in turnos_ativos:
                if t.hora_inicio <= t.hora_fim:
                    if t.hora_inicio <= hora_atual <= t.hora_fim:
                        return t.nome, agora.date(), t.id
                else:
                    if hora_atual >= t.hora_inicio or hora_atual <= t.hora_fim:
                        data_ref = agora.date() - timedelta(days=1) if hora_atual <= t.hora_fim else agora.date()
                        return t.nome, data_ref, t.id
    except Exception as exc:
        log.warning("Erro ao consultar turnos no banco: %s. Utilizando cálculo estático.", exc)

    # Fallback determinístico caso o banco esteja inacessível ou sem turnos
    minutos = agora.hour * 60 + agora.minute
    if 330 <= minutos <= 860:  # 05:30 às 14:20
        return "Turno 1", agora.date(), None
    elif 861 <= minutos <= 1360:  # 14:21 às 22:40
        return "Turno 2", agora.date(), None
    else:  # 22:41 às 05:29
        data_ref = agora.date() - timedelta(days=1) if minutos < 330 else agora.date()
        return "Turno 3", data_ref, None
