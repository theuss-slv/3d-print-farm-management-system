import threading
import time
import urllib.error
import urllib.request

from config import FLASK_PORT

# Erro capturado na thread do servidor (ex: OSError de porta em uso), exibido ao usuário no startup
_erro_servidor: list = []


def iniciar_flask():
    try:
        from servidor_web import iniciar_servidor
        iniciar_servidor()
    except Exception as e:
        _erro_servidor.append(e)
        print("Erro ao iniciar o servidor Web:", e)


def aguardar_servidor(thread: threading.Thread, timeout: float = 30.0) -> bool:
    """
    Aguarda o servidor responder HTTP em /api/v1/health.
    200 (saudável) ou 503 (banco degradado) indicam que o servidor está no ar.
    Retorna False se a thread do servidor morrer ou o tempo limite esgotar.
    """
    url = f"http://127.0.0.1:{FLASK_PORT}/api/v1/health"
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        if not thread.is_alive():
            return False
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return True
        except urllib.error.HTTPError:
            return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    return False


def _avisar_servidor_indisponivel() -> None:
    """Mostra aviso gráfico com root temporário, destruído antes da janela principal ser criada."""
    detalhe = _erro_servidor[0] if _erro_servidor else "tempo de inicialização esgotado"
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showwarning(
            "Servidor Web indisponível",
            f"O servidor para tablets não iniciou ({detalhe}).\n"
            f"Verifique se a porta {FLASK_PORT} não está em uso por outro programa.\n\n"
            "A interface desktop será aberta, mas tablets e o Kanban em tempo real não funcionarão.",
        )
        root.destroy()
    except Exception:
        pass


if __name__ == "__main__":
    # Inicia o servidor Web em thread secundária para escutar os tablets
    t = threading.Thread(target=iniciar_flask, daemon=True, name="ServidorWeb")
    t.start()

    # Aguarda o servidor ficar pronto (migrações concluídas e porta aberta) antes de subir a interface
    if not aguardar_servidor(t):
        _avisar_servidor_indisponivel()

    # Inicia a interface desktop principal do Windows
    import desktop_app
    desktop_app.main()
