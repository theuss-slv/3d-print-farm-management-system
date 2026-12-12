"""
Ponto de Entrada do Executável Servidor (ServidorEstoque.exe)
Compilado via PyInstaller com --onedir e --noconsole.

Responsabilidades:
1. Garantir streams stdout/stderr seguros em modo --noconsole (sem janela de terminal).
2. Validar conectividade com o banco de dados configurado no .env externo (APP_DIR).
3. Aplicar migrações automáticas não-destrutivas (migrations.aplicar_migracoes_automaticas).
4. Iniciar o servidor WSGI Waitress / Flask (servidor_web.iniciar_servidor).
"""

import io
import logging
import os
import sys
from logging.handlers import RotatingFileHandler


def _garantir_streams_noconsole() -> None:
    """Em builds --noconsole do PyInstaller no Windows, sys.stdout/sys.stderr podem ser None."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _exibir_erro_fatal(titulo: str, mensagem: str) -> None:
    """Mostra diálogo gráfico de erro quando disponível (ambiente Windows desktop)."""
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(titulo, mensagem)
        root.destroy()
    except Exception:
        pass


def main() -> None:
    _garantir_streams_noconsole()

    from config import APP_DIR, APP_VERSION
    from database import testar_conexao_db
    import migrations
    import servidor_web

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        handler = RotatingFileHandler(
            os.path.join(APP_DIR, "sistema.log"),
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        root_logger.addHandler(handler)

    log = logging.getLogger("estoque.server_entry")
    log.info("Iniciando ServidorEstoque v%s (APP_DIR=%s)", APP_VERSION, APP_DIR)

    ok_db, msg_erro = testar_conexao_db()
    if not ok_db:
        detalhe = (
            f"Não foi possível conectar ao banco de dados configurado em:\n"
            f"{os.path.join(APP_DIR, '.env')}\n\n"
            f"Erro: {msg_erro}\n\n"
            f"Verifique se o serviço PostgreSQL está ativo e se DATABASE_URL está correto."
        )
        log.error("Falha de conexão com o banco ao iniciar ServidorEstoque: %s", msg_erro)
        _exibir_erro_fatal("ServidorEstoque — Falha de Conexão", detalhe)
        sys.exit(1)

    try:
        res_mig = migrations.aplicar_migracoes_automaticas()
        log.info("Migrações automáticas concluídas: %s", res_mig)
    except Exception as exc:
        log.exception("Erro ao executar migrações automáticas: %s", exc)
        _exibir_erro_fatal(
            "ServidorEstoque — Erro de Migração",
            f"Erro ao validar/atualizar o schema do banco de dados:\n\n{exc}",
        )
        sys.exit(1)

    try:
        servidor_web.iniciar_servidor()
    except Exception as exc:
        log.exception("Falha fatal no servidor WSGI: %s", exc)
        _exibir_erro_fatal("ServidorEstoque — Erro Fatal", f"O servidor foi encerrado com erro:\n\n{exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
