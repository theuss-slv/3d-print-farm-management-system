"""
Ponto de Entrada do Executável Cliente Desktop (PainelKanban.exe)
Compilado via PyInstaller com --onedir e --noconsole.

Inicializa a interface CustomTkinter do Painel de Separação Kanban e Administração,
conectada ao banco configurado no .env externo e ao servidor central via SERVER_URL.
"""

import os
import sys


def _garantir_streams_noconsole() -> None:
    """Evita falhas de escrita em stdout/stderr quando empacotado com --noconsole."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> None:
    _garantir_streams_noconsole()
    import desktop_app

    desktop_app.main()


if __name__ == "__main__":
    main()
