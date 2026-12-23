"""
Aplicação Desktop Central de Separação de Pedidos (Kanban) e Painel Administrativo
Sistema SaaS de Gestão de Estoque e Requisições

Interface CustomTkinter integrada à arquitetura relacional PostgreSQL (SQLAlchemy 2.0+).
Possui:
1. Painel de Separação estilo Kanban com atualização instantânea via Server-Sent Events (SSE) e 3 colunas (Pendentes, Em Separação, Realizadas).
2. Baixa atômica de estoque em transação ACID com row-level lock ao concluir pedidos, emitindo alertas de estoque mínimo.
3. Painel Administrativo com abas de Insumos/Estoque, Setores/Turnos, Admins, Integrações de TI / API Keys e Auditoria.
4. Inteligência Gemini AI (gemini-2.5-flash) focada exclusivamente em captação e análise de padrões de pedidos por turno e horário no Painel Master.
"""

import os
import sys
import json
import time
import uuid
import secrets
import logging
from logging.handlers import RotatingFileHandler
import unicodedata
import threading
import socket
import urllib.request
import webbrowser
from datetime import datetime, date, time as dtime, timedelta
from contextlib import contextmanager

import customtkinter as ctk
from tkinter import ttk, filedialog
import tkinter.messagebox as messagebox
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from sqlalchemy import select, func, desc, text

from config import (
    APP_DIR, RESOURCE_DIR, APP_VERSION,
    COMPANY_NAME, BRAND_DISPLAY, APP_NAME, APP_COPYRIGHT,
    DATABASE_URL, PASTA_REDE_PADRAO, FLASK_PORT, SERVER_URL, INTERNAL_EVENT_TOKEN,
    GEMINI_MODEL, TAMANHO_MIN_SENHA, SENHAS_PADRAO_INSEGURAS,
    COR_PRIMARIA, COR_PRIMARIA_HOVER, COR_DESTAQUE, COR_DESTAQUE_HOVER,
    COR_FUNDO, COR_SUPERFICIE, COR_SUPERFICIE_2, COR_BORDA,
    COR_TEXTO, COR_TEXTO_SUAVE, COR_PERIGO, COR_PERIGO_HOVER,
    COR_SUCESSO, COR_SUCESSO_HOVER, COR_ALERTA, COR_ALERTA_HOVER
)
from core.security import (
    hash_senha, verificar_senha, validar_protecao_master, validar_forca_senha,
    normalizar_papel, PAPEL_MASTER, PAPEL_CADASTRO, PAPEL_OPERADOR,
)
from core.shifts import obter_turno_atual
from core.audit import registrar_auditoria
from core.realtime import publicar_evento, notificar_evento_sse
from core.licensing import (
    obter_status_licenca,
    verificar_licenca,
    sincronizar_revogados_remoto,
    obter_limite_impressoras,
    obter_marca_dagua_licenca,
    ativar_licenca,
    obter_machine_id,
    LimitePlanoExcedidoError,
)
from database import (
    get_db, testar_conexao_db, obter_config, salvar_config,
    movimentar_estoque, gerar_api_key,
    existe_usuario_master, criar_usuario_master_inicial, autenticar_admin,
    excluir_admin, alterar_status_admin, alterar_senha_admin,
    Produto, Setor, Turno, Admin, ApiKey, Pedido, ItemPedido, MovimentacaoEstoque, Auditoria,
    Webhook, listar_webhooks, criar_webhook, alternar_status_webhook, excluir_webhook,
    Impressora, ChecklistMaquina, remover_impressora, contar_impressoras_ativas
)
import gemini_service
import webhook_service
from webhook_service import (
    disparar_webhook, enviar_webhook_sincrono,
    EVENTO_PEDIDO_REALIZADO, EVENTO_ESTOQUE_BAIXO, EVENTO_FILAMENTO_CRITICO
)


def obter_ip_local() -> str:
    """Retorna o endereço IP local da estação/servidor sem depender do módulo Flask."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)
if not any(isinstance(h, RotatingFileHandler) for h in _root_logger.handlers):
    _rot_handler = RotatingFileHandler(
        os.path.join(APP_DIR, "sistema.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8"
    )
    _rot_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    _root_logger.addHandler(_rot_handler)
log = logging.getLogger("estoque.desktop")


def notificar_evento_realtime(tipo: str, dados: dict = None) -> None:
    """
    Notifica o barramento SSE em memória e encaminha o POST HTTP para SERVER_URL
    em daemon thread assíncrona (timeout=1.5s) sem nunca travar a thread principal da UI.
    """
    try:
        notificar_evento_sse(
            tipo=tipo,
            dados=dados or {},
            server_url=SERVER_URL,
            internal_token=INTERNAL_EVENT_TOKEN,
            timeout=1.5,
        )
    except Exception:
        pass


ctk.set_appearance_mode("light")
ctk.set_default_color_theme("green")

janela = ctk.CTk()
janela.title("3D Print Farm SaaS - Gestão de Insumos")
for _ico_cand in (
    os.path.join(RESOURCE_DIR, "assets", "app.ico"),
    os.path.join(APP_DIR, "assets", "app.ico"),
):
    if os.path.isfile(_ico_cand):
        try:
            janela.iconbitmap(_ico_cand)
        except Exception:
            pass
        break

_MAANCORE_MINI_ICON_CTK = None


def _carregar_icone_maancore_mini(tamanho: int = 16):
    """Carrega o mini ícone 16x16 da Maancore (assets/maancore_icon.png) para assinatura discreta."""
    global _MAANCORE_MINI_ICON_CTK
    if _MAANCORE_MINI_ICON_CTK is not None:
        return _MAANCORE_MINI_ICON_CTK
    try:
        from PIL import Image

        for cand in (
            os.path.join(RESOURCE_DIR, "assets", "maancore_icon.png"),
            os.path.join(APP_DIR, "assets", "maancore_icon.png"),
            os.path.join(RESOURCE_DIR, "assets", "maancore_icon_256.png"),
            os.path.join(APP_DIR, "assets", "maancore_icon_256.png"),
        ):
            if os.path.isfile(cand):
                pil_img = Image.open(cand).convert("RGBA")
                _MAANCORE_MINI_ICON_CTK = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(tamanho, tamanho))
                return _MAANCORE_MINI_ICON_CTK
    except Exception:
        pass
    return None


def aplicar_tema():
    """Configura o tema Light Mode (Verde Esmeralda Petróleo + Laranja Vibrante) e estiliza tabelas."""
    T = ctk.ThemeManager.theme

    def ajustar(widget, **valores):
        T.setdefault(widget, {}).update({k: v for k, v in valores.items()})

    ajustar("CTk", fg_color=COR_FUNDO)
    ajustar("CTkToplevel", fg_color=COR_FUNDO)
    ajustar("CTkFrame", fg_color=COR_SUPERFICIE, top_fg_color=COR_SUPERFICIE_2, border_color=COR_BORDA)
    ajustar("CTkButton", fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, border_color=COR_BORDA,
            text_color="#FFFFFF", text_color_disabled=COR_TEXTO_SUAVE)
    ajustar("CTkEntry", fg_color=COR_SUPERFICIE_2, border_color=COR_BORDA, text_color=COR_TEXTO,
            placeholder_text_color=COR_TEXTO_SUAVE)
    ajustar("CTkTextbox", fg_color=COR_SUPERFICIE, border_color=COR_BORDA, text_color=COR_TEXTO)
    ajustar("CTkLabel", text_color=COR_TEXTO)
    ajustar("CTkOptionMenu", fg_color=COR_SUPERFICIE_2, button_color=COR_PRIMARIA, button_hover_color=COR_PRIMARIA_HOVER,
            text_color=COR_TEXTO, dropdown_fg_color=COR_SUPERFICIE, dropdown_hover_color=COR_SUPERFICIE_2,
            dropdown_text_color=COR_TEXTO)
    ajustar("CTkCheckBox", fg_color=COR_PRIMARIA, border_color=COR_BORDA, hover_color=COR_PRIMARIA_HOVER,
            checkmark_color="#FFFFFF", text_color=COR_TEXTO)
    ajustar("CTkScrollbar", button_color=COR_BORDA, button_hover_color=COR_TEXTO_SUAVE)
    ajustar("CTkScrollableFrame", fg_color=COR_SUPERFICIE, label_fg_color=COR_SUPERFICIE_2)
    ajustar("CTkTabview", fg_color=COR_SUPERFICIE, border_color=COR_BORDA,
            segmented_button_fg_color=COR_SUPERFICIE_2, segmented_button_selected_color=COR_DESTAQUE,
            segmented_button_selected_hover_color=COR_DESTAQUE_HOVER,
            segmented_button_unselected_color=COR_SUPERFICIE_2,
            segmented_button_unselected_hover_color=COR_BORDA, text_color=COR_TEXTO)

    estilo = ttk.Style(janela)
    estilo.theme_use("clam")
    estilo.configure("Treeview", background=COR_SUPERFICIE, fieldbackground=COR_SUPERFICIE,
                     foreground=COR_TEXTO, bordercolor=COR_BORDA, rowheight=28, borderwidth=1)
    estilo.map("Treeview", background=[("selected", COR_PRIMARIA)], foreground=[("selected", "#FFFFFF")])
    estilo.configure("Treeview.Heading", background=COR_PRIMARIA, foreground="#FFFFFF",
                     font=("Arial", 11, "bold"), relief="flat")
    estilo.map("Treeview.Heading", background=[("active", COR_PRIMARIA_HOVER)])


aplicar_tema()


def marca_sistema(parent, subtitulo=None):
    """Identificação visual original do produto em Verde Esmeralda Petróleo + Laranja Vibrante."""
    ctk.CTkLabel(parent, text="🖨️ 3D PRINT FARM SAAS", font=("Arial Black", 24, "bold"), text_color=COR_PRIMARIA).pack(pady=(28, 4))
    if subtitulo:
        ctk.CTkLabel(parent, text=subtitulo, font=("Arial", 13), text_color=COR_TEXTO_SUAVE).pack(pady=(2, 0))
    ctk.CTkFrame(parent, height=4, width=220, fg_color=COR_DESTAQUE, corner_radius=2).pack(pady=(10, 0))


def adicionar_rodape_marca_dagua(parent, use_grid: bool = False, row: int = 3, columnspan: int = 3):
    """Exibe assinatura discreta no canto inferior direito (mini ícone Maancore + licença) sem alterar o tema original."""
    texto_wm = obter_marca_dagua_licenca()
    rodape = ctk.CTkFrame(parent, fg_color="transparent", height=20)
    bloco_dir = ctk.CTkFrame(rodape, fg_color="transparent")
    bloco_dir.pack(side="right", padx=(0, 8), pady=(0, 2))
    mini_ico = _carregar_icone_maancore_mini(14)
    if mini_ico is not None:
        ctk.CTkLabel(bloco_dir, image=mini_ico, text="").pack(side="left", padx=(0, 5))
    ctk.CTkLabel(
        bloco_dir,
        text=texto_wm,
        font=("Segoe UI", 10),
        text_color="#94A3B8",
    ).pack(side="left")
    if use_grid:
        rodape.grid(row=row, column=0, columnspan=columnspan, sticky="ew", padx=6, pady=(0, 3))
    else:
        rodape.pack(side="bottom", fill="x", padx=6, pady=(0, 3))
    return rodape


def limpar_tela():
    janela.unbind("<Return>")
    janela.unbind("<F11>")
    janela.unbind("<Escape>")
    janela.attributes("-fullscreen", False)
    janela.state("normal")
    for widget in janela.winfo_children():
        widget.destroy()


def sem_acento(texto):
    return "".join(c for c in unicodedata.normalize("NFD", str(texto)) if unicodedata.category(c) != "Mn").lower()


# =====================================================================
# UTILITÁRIOS DE EXCEL
# =====================================================================
@contextmanager
def trava_arquivo(caminho, espera=10, obsoleta=60):
    lock = caminho + ".lock"
    inicio = time.time()
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > obsoleta:
                    os.remove(lock)
                    continue
            except OSError:
                pass
            if time.time() - inicio > espera:
                raise TimeoutError("Outro operador está gravando este arquivo. Tente novamente em instantes.")
            time.sleep(0.3)
    try:
        yield
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def aplicar_estilo(ws, larguras, coluna_esquerda):
    fundo = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    fonte = Font(color="FFFFFF", bold=True)
    borda = Border(left=Side(style="thin"), right=Side(style="thin"), top=Side(style="thin"), bottom=Side(style="thin"))
    centro = Alignment(horizontal="center", vertical="center")
    esquerda = Alignment(horizontal="left", vertical="center")
    for cell in ws[1]:
        cell.fill, cell.font, cell.alignment, cell.border = fundo, fonte, centro, borda
    for i, largura in enumerate(larguras, 1):
        ws.column_dimensions[get_column_letter(i)].width = largura
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(larguras)):
        for cell in row:
            cell.border = borda
            cell.alignment = esquerda if cell.column == coluna_esquerda else centro
    # Marca d'água calibrada no rodapé de impressão da planilha (não interfere nos dados tabulares)
    try:
        ws.oddFooter.center.text = obter_marca_dagua_licenca()
        ws.oddFooter.center.size = 8
        ws.oddFooter.center.color = "64748B"
        ws.oddFooter.right.text = APP_COPYRIGHT
        ws.oddFooter.right.size = 8
        ws.oddFooter.right.color = "64748B"
    except Exception:
        pass


# =====================================================================
# MODAL DE ATIVAÇÃO & GESTÃO DE LICENÇA SAAS (100% OFFLINE ED25519)
# =====================================================================
def _formatar_resumo_licenca_ui(lic: dict) -> tuple:
    """Retorna (texto_banner, cor_fundo, cor_borda, cor_texto, texto_botao, cor_botao, cor_hover, texto_pill)."""
    st = lic.get("status", "trial")
    dias = lic.get("dias_restantes", 0)
    plano_nome = lic.get("plano_nome", "Trial")
    cliente = lic.get("cliente", "Avaliação")
    exp_br = lic.get("expira_em_br", "—")
    max_imp = lic.get("max_impressoras")
    lim_txt = f"Até {max_imp} impressoras" if max_imp is not None else "Impressoras ilimitadas"

    if st == "trial":
        return (
            f"⏳ Período de Teste (Trial) — {dias} dia(s) restante(s) · {lim_txt}",
            "#FFFBEB",
            COR_ALERTA,
            "#92400E",
            "🔑 Validar / Ativar Licença",
            COR_DESTAQUE,
            COR_DESTAQUE_HOVER,
            f"⏳ Trial ({dias}d)",
        )
    if st in ("ativa", "alerta_vencimento"):
        prefixo = "✅ Licença Ativa" if st == "ativa" else "⚠️ Licença Próxima do Vencimento"
        return (
            f"{prefixo}: Plano {plano_nome} ({cliente}) — Válida até {exp_br}",
            "#F0FDFA" if st == "ativa" else "#FFF7ED",
            COR_PRIMARIA if st == "ativa" else COR_DESTAQUE,
            COR_PRIMARIA if st == "ativa" else "#9A3412",
            "🔑 Gerenciar Licença",
            COR_PRIMARIA,
            COR_PRIMARIA_HOVER,
            f"✅ Plano {plano_nome}",
        )
    if st == "revogada":
        return (
            "🚫 Licença Revogada pela Maancore — Entre em contato com o suporte",
            "#FEF2F2",
            COR_PERIGO,
            "#991B1B",
            "🔑 Inserir Nova Chave",
            COR_PERIGO,
            COR_PERIGO_HOVER,
            "🚫 Licença Revogada",
        )
    return (
        "⚠️ Licença Expirada — Insira uma chave válida para liberar novos pedidos",
        "#FEF2F2",
        COR_PERIGO,
        "#991B1B",
        "🔑 Ativar Chave Agora",
        COR_PERIGO,
        COR_PERIGO_HOVER,
        "⚠️ Licença Expirada",
    )


INTERVALO_VERIFICACAO_REVOGACAO_MS = 60_000
_TELA_REVOGADA_ATIVA = False
_MONITOR_REVOGACAO_AGENDADO = False


def deve_bloquear_ui_revogada(status_licenca=None):
    """Retorna (True, lic) quando a licença está em status == 'revogada', exigindo bloqueio imediato da UI."""
    lic = status_licenca if isinstance(status_licenca, dict) else verificar_licenca(forcar_atualizacao=True)
    bloqueado = str(lic.get("status") or "").strip().lower() == "revogada"
    return bloqueado, lic


def tela_licenca_revogada(lic=None):
    """
    Bloqueia imediatamente toda a interface do PainelKanban.exe (Login, Kanban e Admin)
    quando status == 'revogada', exibindo modal/tela bloqueante e permitindo apenas inserir nova chave.
    """
    global _TELA_REVOGADA_ATIVA
    lic_atual = lic if isinstance(lic, dict) else verificar_licenca(forcar_atualizacao=True)
    if _TELA_REVOGADA_ATIVA and janela.winfo_exists():
        return

    limpar_tela()
    _TELA_REVOGADA_ATIVA = True
    janela.geometry("620x520")
    janela.minsize(560, 460)
    janela.title("🚫 Licença Revogada — Maancore")

    marca_sistema(janela, "Acesso Bloqueado — Licenciamento Maancore")

    card = ctk.CTkFrame(
        janela,
        fg_color="#FEF2F2",
        border_color=COR_PERIGO,
        border_width=2,
        corner_radius=14,
    )
    card.pack(fill="both", expand=True, padx=36, pady=(14, 24))

    ctk.CTkLabel(
        card,
        text="🚫 Licença Revogada pela Maancore",
        font=("Arial", 20, "bold"),
        text_color="#991B1B",
    ).pack(pady=(26, 8), padx=20)

    ctk.CTkLabel(
        card,
        text="Licença Revogada pela Maancore — Entre em contato com o suporte.",
        font=("Arial", 14, "bold"),
        text_color="#B91C1C",
        wraplength=480,
        justify="center",
    ).pack(pady=(0, 10), padx=20)

    motivo_txt = str(lic_atual.get("mensagem") or "").strip()
    if motivo_txt:
        ctk.CTkLabel(
            card,
            text=motivo_txt,
            font=("Arial", 12),
            text_color=COR_TEXTO_SUAVE,
            wraplength=480,
            justify="center",
        ).pack(pady=(0, 14), padx=20)

    hw_id = str(lic_atual.get("machine_id") or obter_machine_id())
    ctk.CTkLabel(
        card,
        text=f"Machine ID deste servidor: {hw_id}",
        font=("Consolas", 13, "bold"),
        text_color="#7F1D1D",
    ).pack(pady=(0, 18))

    def _ao_reativar():
        global _TELA_REVOGADA_ATIVA
        bloq_agora, _ = deve_bloquear_ui_revogada()
        if not bloq_agora:
            _TELA_REVOGADA_ATIVA = False
            tela_login()

    btns = ctk.CTkFrame(card, fg_color="transparent")
    btns.pack(pady=(4, 20))
    ctk.CTkButton(
        btns,
        text="🔑 Inserir Nova Chave de Licença",
        font=("Arial", 13, "bold"),
        fg_color=COR_PRIMARIA,
        hover_color=COR_PRIMARIA_HOVER,
        text_color="#FFFFFF",
        height=40,
        width=240,
        command=lambda: abrir_modal_licenca(ao_ativar_callback=_ao_reativar, operador_atual="DESKTOP"),
    ).pack(side="left", padx=6)

    ctk.CTkButton(
        btns,
        text="Sair",
        font=("Arial", 13, "bold"),
        fg_color=COR_PERIGO,
        hover_color=COR_PERIGO_HOVER,
        text_color="#FFFFFF",
        height=40,
        width=110,
        command=janela.destroy,
    ).pack(side="left", padx=6)


def iniciar_monitor_revogacao_60s():
    """
    Agenda verificação periódica a cada 60 segundos (não-bloqueante) no PainelKanban.exe.
    Se a licença transitar para status == 'revogada', bloqueia imediatamente toda a UI.
    """
    global _MONITOR_REVOGACAO_AGENDADO
    if _MONITOR_REVOGACAO_AGENDADO:
        return
    _MONITOR_REVOGACAO_AGENDADO = True

    def _verificar_em_background():
        try:
            sincronizar_revogados_remoto(origem="DESKTOP", timeout=6.0)
        except Exception as exc:
            log.debug("Verificação remota periódica de revogação indisponível: %s", exc)
        try:
            bloqueado, lic_st = deve_bloquear_ui_revogada()
            if bloqueado and janela.winfo_exists():
                janela.after(0, lambda l=lic_st: tela_licenca_revogada(l))
        except Exception as exc:
            log.warning("Erro na verificação periódica de licença (60s): %s", exc)

    def _ciclo_60s():
        if not janela.winfo_exists():
            return
        threading.Thread(target=_verificar_em_background, daemon=True, name="LicenseRevocationMonitor").start()
        janela.after(INTERVALO_VERIFICACAO_REVOGACAO_MS, _ciclo_60s)

    janela.after(INTERVALO_VERIFICACAO_REVOGACAO_MS, _ciclo_60s)


def abrir_modal_licenca(ao_ativar_callback=None, operador_atual: str = "DESKTOP"):
    """Abre o diálogo de Ativação de Licença SaaS Offline (Ed25519) com Machine ID e colagem de chave."""
    lic = obter_status_licenca()
    txt_banner, bg_b, borda_b, fg_b, _, _, _, _ = _formatar_resumo_licenca_ui(lic)

    dlg = ctk.CTkToplevel(janela)
    dlg.title("🔑 Ativação de Licença SaaS (100% Offline)")
    dlg.geometry("580x500")
    dlg.minsize(520, 460)
    dlg.transient(janela)
    dlg.after(150, dlg.grab_set)

    topo = ctk.CTkFrame(dlg, fg_color=COR_PRIMARIA, corner_radius=0, height=58)
    topo.pack(fill="x")
    ctk.CTkLabel(
        topo,
        text="🔑 Ativação & Licenciamento SaaS (Ed25519 Offline)",
        font=("Arial", 16, "bold"),
        text_color="#FFFFFF",
    ).pack(side="left", padx=18, pady=14)

    corpo = ctk.CTkFrame(dlg, fg_color="transparent")
    corpo.pack(fill="both", expand=True, padx=20, pady=14)

    card_st = ctk.CTkFrame(corpo, fg_color=bg_b, border_color=borda_b, border_width=2, corner_radius=10)
    card_st.pack(fill="x", pady=(0, 12))
    ctk.CTkLabel(card_st, text=txt_banner, font=("Arial", 12, "bold"), text_color=fg_b, wraplength=500, justify="left").pack(anchor="w", padx=14, pady=(10, 4))
    max_imp_txt = f"{lic['max_impressoras']} impressoras" if lic.get("max_impressoras") is not None else "Ilimitado"
    recursos_txt = (
        f"Plano: {lic.get('plano')}  |  Validade: {lic.get('expira_em_br')}  |  "
        f"Frota: {max_imp_txt}  |  IA Padrões: {'Sim' if lic.get('ia_padroes') else 'Não'}  |  "
        f"API/Webhooks: {'Sim' if lic.get('api_externa') else 'Não'}"
    )
    ctk.CTkLabel(card_st, text=recursos_txt, font=("Arial", 11), text_color=COR_TEXTO_SUAVE, wraplength=500, justify="left").pack(anchor="w", padx=14, pady=(0, 10))

    # Machine ID + Copiar ID
    ctk.CTkLabel(corpo, text="Identificador de Hardware deste Servidor (Machine ID):", font=("Arial", 12, "bold"), text_color=COR_PRIMARIA).pack(anchor="w", pady=(2, 4))
    row_hw = ctk.CTkFrame(corpo, fg_color="transparent")
    row_hw.pack(fill="x", pady=(0, 12))
    entry_hw = ctk.CTkEntry(row_hw, font=("Consolas", 13, "bold"), height=36)
    entry_hw.pack(side="left", fill="x", expand=True, padx=(0, 8))
    entry_hw.insert(0, lic.get("machine_id") or obter_machine_id())
    entry_hw.configure(state="readonly")

    def copiar_hw():
        hw_val = lic.get("machine_id") or obter_machine_id()
        janela.clipboard_clear()
        janela.clipboard_append(hw_val)
        janela.update()
        messagebox.showinfo("Machine ID Copiado", f"Machine ID '{hw_val}' copiado para a área de transferência!", parent=dlg)

    ctk.CTkButton(row_hw, text="📋 Copiar ID", width=115, height=36, fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, command=copiar_hw).pack(side="right")

    # Campo para colar chave 3DFARM....
    ctk.CTkLabel(corpo, text="Cole a Chave de Licença (3DFARM.<payload>.<assinatura>):", font=("Arial", 12, "bold"), text_color=COR_TEXTO).pack(anchor="w", pady=(2, 4))
    txt_chave = ctk.CTkTextbox(corpo, height=110, font=("Consolas", 11), wrap="word")
    txt_chave.pack(fill="x", pady=(0, 12))
    txt_chave.focus()

    def confirmar_ativacao():
        chave_colada = txt_chave.get("1.0", "end").strip()
        if not chave_colada:
            return messagebox.showwarning("Chave Obrigatória", "Cole a chave de licença '3DFARM....' antes de ativar.", parent=dlg)
        try:
            novo_st = ativar_licenca(chave_colada, operador=operador_atual, origem="DESKTOP")
            if novo_st.get("status") == "revogada":
                messagebox.showwarning(
                    "Licença Revogada",
                    "Licença Revogada pela Maancore — Entre em contato com o suporte.",
                    parent=dlg,
                )
                dlg.destroy()
                tela_licenca_revogada(novo_st)
                return
            messagebox.showinfo(
                "Licença Ativada com Sucesso!",
                f"Plano {novo_st['plano_nome']} ativado para {novo_st['cliente']}.\n"
                f"Validade: {novo_st['expira_em_br']} ({novo_st['dias_restantes']} dia(s) restante(s)).",
                parent=dlg,
            )
            dlg.destroy()
            if callable(ao_ativar_callback):
                ao_ativar_callback()
        except ValueError as exc:
            messagebox.showerror("Chave Inválida", str(exc), parent=dlg)
        except Exception as exc:
            messagebox.showerror("Erro ao Ativar", f"Não foi possível ativar a licença:\n{exc}", parent=dlg)

    rodape = ctk.CTkFrame(corpo, fg_color="transparent")
    rodape.pack(fill="x")
    ctk.CTkButton(
        rodape,
        text="🔐 Ativar Licença Agora",
        font=("Arial", 13, "bold"),
        fg_color=COR_DESTAQUE,
        hover_color=COR_DESTAQUE_HOVER,
        text_color="#FFFFFF",
        height=40,
        command=confirmar_ativacao,
    ).pack(side="left", fill="x", expand=True, padx=(0, 8))
    ctk.CTkButton(
        rodape,
        text="Fechar",
        width=95,
        height=40,
        fg_color=COR_SUPERFICIE_2,
        text_color=COR_TEXTO,
        hover_color=COR_BORDA,
        command=dlg.destroy,
    ).pack(side="right")


# =====================================================================
# TELA 1: LOGIN DA ESTAÇÃO CENTRAL
# =====================================================================
def tela_login():
    global _TELA_REVOGADA_ATIVA
    bloqueado_rev, lic_rev = deve_bloquear_ui_revogada()
    if bloqueado_rev:
        tela_licenca_revogada(lic_rev)
        return
    _TELA_REVOGADA_ATIVA = False
    limpar_tela()
    janela.geometry("560x660")
    janela.minsize(520, 620)

    marca_sistema(janela, "Servidor Central de Requisições")

    # Card proeminente de status do Trial / Licença SaaS logo abaixo da marca
    lic = obter_status_licenca()
    txt_banner, bg_b, borda_b, fg_b, txt_btn_lic, cor_btn_lic, hover_btn_lic, _ = _formatar_resumo_licenca_ui(lic)

    card_lic = ctk.CTkFrame(janela, fg_color=bg_b, border_color=borda_b, border_width=2, corner_radius=10)
    card_lic.pack(fill="x", padx=32, pady=(10, 6))
    ctk.CTkLabel(
        card_lic,
        text=txt_banner,
        font=("Arial", 12, "bold"),
        text_color=fg_b,
        wraplength=460,
        justify="center",
    ).pack(padx=14, pady=(10, 6))
    ctk.CTkButton(
        card_lic,
        text=txt_btn_lic,
        font=("Arial", 12, "bold"),
        fg_color=cor_btn_lic,
        hover_color=hover_btn_lic,
        text_color="#FFFFFF",
        height=32,
        command=lambda: abrir_modal_licenca(ao_ativar_callback=tela_login, operador_atual="tela_login"),
    ).pack(pady=(0, 10))

    ctk.CTkLabel(janela, text="Operador do Almoxarifado", font=("Arial", 20, "bold")).pack(pady=(20, 12))

    campo_cracha = ctk.CTkEntry(janela, placeholder_text="Bipe seu crachá ou digite seu nome", width=320, height=40)
    campo_cracha.pack(pady=10)
    campo_cracha.focus()

    def fazer_login(event=None):
        operador = campo_cracha.get().strip()
        if not operador:
            return messagebox.showwarning("Atenção", "Por favor, identifique-se para gerenciar os pedidos!")

        turno, data_turno, _ = obter_turno_atual()
        tela_conferencia(operador, turno, data_turno)

    ctk.CTkButton(janela, text="Acessar Painel Central", font=("Arial", 16, "bold"), height=40, command=fazer_login).pack(pady=16)
    janela.bind("<Return>", fazer_login)

    adicionar_rodape_marca_dagua(janela)
    ctk.CTkButton(janela, text="⚙️ Acesso Administrativo", fg_color="transparent", text_color="gray", hover_color=COR_SUPERFICIE_2, command=tela_admin_login).pack(side="bottom", pady=(8, 4))


# =====================================================================
# TELA 0: CONFIGURAÇÃO INICIAL URGENTE — CRIAÇÃO DO USUÁRIO MASTER
# =====================================================================
def tela_setup_master_urgente():
    """Tela obrigatória de primeiro boot quando ainda não existe Usuário Master no banco."""
    limpar_tela()
    janela.geometry("560x610")
    janela.minsize(520, 560)
    janela.title("Configuração Inicial Urgente — Criar Usuário Master")

    banner_urg = ctk.CTkFrame(janela, fg_color=COR_DESTAQUE, corner_radius=0, height=58)
    banner_urg.pack(fill="x", padx=0, pady=0)
    ctk.CTkLabel(
        banner_urg,
        text="⚠️ CONFIGURAÇÃO INICIAL URGENTE — Crie o Usuário Master Principal",
        font=("Arial", 14, "bold"),
        text_color="#FFFFFF",
    ).pack(pady=16, padx=14)

    marca_sistema(janela, "Primeiro Acesso — Segurança e Controle Total")

    card = ctk.CTkFrame(janela, fg_color=COR_SUPERFICIE, border_color=COR_PRIMARIA, border_width=2, corner_radius=12)
    card.pack(fill="both", expand=True, padx=28, pady=(12, 22))

    aviso_txt = (
        "Nenhum administrador Master foi configurado ainda neste sistema.\n"
        "Esta conta terá controle total irreversível sobre usuários, API, backups e IA:\n"
        "• Não poderá ser excluída ou desativada por nenhum outro administrador.\n"
        "• É imune a bloqueios por tentativas incorretas de login.\n"
        "• Sua senha só poderá ser alterada pelo próprio Master autenticado."
    )
    ctk.CTkLabel(
        card,
        text=aviso_txt,
        font=("Arial", 11),
        text_color=COR_TEXTO_SUAVE,
        justify="left",
        wraplength=460,
    ).pack(anchor="w", padx=22, pady=(16, 12))

    ctk.CTkLabel(card, text="Usuário Master (mín. 4 caracteres, sem espaços):", font=("Arial", 12, "bold"), text_color=COR_PRIMARIA).pack(anchor="w", padx=22, pady=(4, 2))
    campo_user_m = ctk.CTkEntry(card, placeholder_text="ex: admin.master", height=38)
    campo_user_m.pack(fill="x", padx=22, pady=(0, 8))
    campo_user_m.focus()

    ctk.CTkLabel(card, text=f"Senha Master (mín. {TAMANHO_MIN_SENHA} caracteres):", font=("Arial", 12, "bold"), text_color=COR_PRIMARIA).pack(anchor="w", padx=22, pady=(4, 2))
    campo_senha_m = ctk.CTkEntry(card, placeholder_text="Defina uma senha forte", show="*", height=38)
    campo_senha_m.pack(fill="x", padx=22, pady=(0, 8))

    ctk.CTkLabel(card, text="Confirmar Senha:", font=("Arial", 12, "bold"), text_color=COR_PRIMARIA).pack(anchor="w", padx=22, pady=(4, 2))
    campo_conf_m = ctk.CTkEntry(card, placeholder_text="Repita a senha", show="*", height=38)
    campo_conf_m.pack(fill="x", padx=22, pady=(0, 14))

    def criar_master_e_iniciar(event=None):
        u = campo_user_m.get().strip()
        s = campo_senha_m.get()
        c = campo_conf_m.get()
        if not u or not s:
            return messagebox.showwarning("Campos Obrigatórios", "Preencha o Usuário Master e a Senha.")
        if s != c:
            return messagebox.showwarning("Senhas Diferentes", "A confirmação de senha não coincide.")
        try:
            adm = criar_usuario_master_inicial(u, s, origem="DESKTOP")
            messagebox.showinfo(
                "Usuário Master Criado!",
                f"Usuário Master Principal '{adm.usuario}' criado com sucesso!\n\n"
                f"O sistema está pronto para uso.",
            )
            tela_login()
        except (ValueError, PermissionError) as exc:
            messagebox.showerror("Erro na Configuração", str(exc))
        except Exception as exc:
            messagebox.showerror("Erro Inesperado", f"Falha ao criar Usuário Master:\n{exc}")

    ctk.CTkButton(
        card,
        text="🔐 Criar Usuário Master e Iniciar",
        font=("Arial", 14, "bold"),
        fg_color=COR_DESTAQUE,
        hover_color=COR_DESTAQUE_HOVER,
        text_color="#FFFFFF",
        height=44,
        command=criar_master_e_iniciar,
    ).pack(fill="x", padx=22, pady=(4, 16))
    janela.bind("<Return>", criar_master_e_iniciar)
    adicionar_rodape_marca_dagua(janela)


# =====================================================================
# TELA 2: LOGIN DO ADMIN
# =====================================================================
def tela_admin_login():
    if not existe_usuario_master():
        return tela_setup_master_urgente()

    limpar_tela()
    janela.geometry("400x520")
    marca_sistema(janela, "Painel Administrativo")
    ctk.CTkLabel(janela, text="Acesso Restrito", font=("Arial", 20, "bold"), text_color=COR_ALERTA).pack(pady=(25, 15))
    campo_user = ctk.CTkEntry(janela, placeholder_text="Usuário", width=250, height=40)
    campo_user.pack(pady=10)
    campo_user.focus()
    campo_senha = ctk.CTkEntry(janela, placeholder_text="Senha", show="*", width=250, height=40)
    campo_senha.pack(pady=10)

    estado_auth = {"em_andamento": False}

    def validar_admin(event=None):
        if estado_auth["em_andamento"]:
            return
        user_digitado = campo_user.get().strip()
        senha_digitada = campo_senha.get()
        if not user_digitado or not senha_digitada:
            return messagebox.showwarning("Aviso", "Preencha usuário e senha!")

        estado_auth["em_andamento"] = True
        btn_acessar.configure(state="disabled", text="Autenticando...")

        def _worker_auth():
            try:
                resultado = autenticar_admin(user_digitado, senha_digitada, origem="DESKTOP")
            except Exception as exc:
                resultado = (False, None, f"Erro ao autenticar: {exc}", 500)

            def _ao_finalizar_auth():
                estado_auth["em_andamento"] = False
                ok_auth, admin_obj, msg_auth, code_auth = resultado
                if ok_auth and admin_obj is not None:
                    threading.Thread(
                        target=lambda: registrar_auditoria(admin_obj.usuario, "Login administrativo bem-sucedido", "DESKTOP"),
                        daemon=True,
                    ).start()
                    papel_atual = admin_obj.papel_efetivo
                    if admin_obj.trocar_senha:
                        tela_trocar_senha(admin_obj.usuario, bool(admin_obj.is_master), papel_atual)
                    elif papel_atual == PAPEL_OPERADOR:
                        turno_op, data_turno_op, _ = obter_turno_atual()
                        tela_conferencia(admin_obj.usuario, turno_op, data_turno_op)
                    else:
                        tela_admin_painel(admin_obj.usuario, bool(admin_obj.is_master), papel_atual)
                    return
                if btn_acessar.winfo_exists():
                    btn_acessar.configure(state="normal", text="Acessar Painel")
                if code_auth == 403:
                    messagebox.showerror("Acesso Negado", msg_auth)
                else:
                    messagebox.showerror("Erro", msg_auth)

            try:
                janela.after(0, _ao_finalizar_auth)
            except Exception:
                estado_auth["em_andamento"] = False

        threading.Thread(target=_worker_auth, daemon=True, name="AdminAuthWorker").start()

    btn_acessar = ctk.CTkButton(janela, text="Acessar Painel", height=40, fg_color=COR_ALERTA, text_color="white", hover_color=COR_ALERTA_HOVER, command=validar_admin)
    btn_acessar.pack(pady=20)
    ctk.CTkButton(janela, text="Voltar", fg_color="transparent", border_width=1, border_color=COR_DESTAQUE, text_color=COR_DESTAQUE, hover_color=COR_SUPERFICIE_2, command=tela_login).pack(pady=10)
    janela.bind("<Return>", validar_admin)


# =====================================================================
# TELA: TROCA OBRIGATÓRIA DE SENHA
# =====================================================================
def tela_trocar_senha(usuario, is_master, papel=None):
    papel_efetivo = normalizar_papel(papel, conta_master=bool(is_master))
    limpar_tela()
    janela.geometry("400x450")
    ctk.CTkLabel(janela, text="Defina uma nova senha", font=("Arial", 20, "bold"), text_color=COR_ALERTA).pack(pady=(40, 10))
    ctk.CTkLabel(janela, text=f"Mínimo de {TAMANHO_MIN_SENHA} caracteres.", text_color="gray").pack(pady=(0, 20))
    campo_nova = ctk.CTkEntry(janela, placeholder_text="Nova senha", show="*", width=250, height=40)
    campo_nova.pack(pady=10)
    campo_nova.focus()
    campo_conf = ctk.CTkEntry(janela, placeholder_text="Confirmar nova senha", show="*", width=250, height=40)
    campo_conf.pack(pady=10)

    def salvar_nova_senha(event=None):
        nova = campo_nova.get().strip()
        if nova != campo_conf.get().strip():
            return messagebox.showwarning("Aviso", "As senhas não coincidem.")
        try:
            alterar_senha_admin(usuario, nova, usuario_executor=usuario, origem="DESKTOP")
        except (ValueError, PermissionError) as exc:
            return messagebox.showwarning("Aviso", str(exc))

        messagebox.showinfo("Sucesso", "Senha alterada com sucesso!")
        if papel_efetivo == PAPEL_OPERADOR:
            turno_op, data_turno_op, _ = obter_turno_atual()
            tela_conferencia(usuario, turno_op, data_turno_op)
        else:
            tela_admin_painel(usuario, is_master, papel_efetivo)

    ctk.CTkButton(janela, text="Salvar Senha", height=40, fg_color=COR_ALERTA, text_color="white", hover_color=COR_ALERTA_HOVER, command=salvar_nova_senha).pack(pady=20)
    ctk.CTkButton(janela, text="Cancelar", fg_color="transparent", border_width=1, border_color=COR_DESTAQUE, text_color=COR_DESTAQUE, hover_color=COR_SUPERFICIE_2, command=tela_login).pack(pady=10)
    janela.bind("<Return>", salvar_nova_senha)


# =====================================================================
# TELA 3: PAINEL ADMINISTRATIVO COM ABAS
# =====================================================================
def tela_admin_painel(usuario_atual, is_master, papel=None):
    papel_atual = normalizar_papel(papel, conta_master=bool(is_master))
    is_master = (papel_atual == PAPEL_MASTER)
    if papel_atual == PAPEL_OPERADOR:
        messagebox.showinfo(
            "Acesso Operacional",
            "Usuários com papel 'Operador' têm acesso exclusivo ao painel operacional (Kanban).",
        )
        turno_op, data_turno_op, _ = obter_turno_atual()
        tela_conferencia(usuario_atual, turno_op, data_turno_op)
        return

    bloqueado_rev, lic_rev = deve_bloquear_ui_revogada()
    if bloqueado_rev:
        tela_licenca_revogada(lic_rev)
        return
    limpar_tela()
    janela.geometry("1100x740")
    janela.minsize(980, 640)

    label_papel_header = "Master" if is_master else "Cadastro"
    cabecalho = ctk.CTkFrame(janela, fg_color="transparent")
    cabecalho.pack(fill="x", padx=20, pady=10)
    ctk.CTkLabel(cabecalho, text=f"⚙️ Painel de Controle ({usuario_atual} · {label_papel_header})", font=("Arial", 22, "bold"), text_color=COR_DESTAQUE).pack(side="left")

    def abrir_portal_ti_navegador():
        base_url = (SERVER_URL or "").strip().rstrip("/") or f"http://127.0.0.1:{FLASK_PORT}"
        url_ti = f"{base_url}/ti"
        try:
            webbrowser.open(url_ti)
            registrar_auditoria(usuario_atual, "Abriu Portal Web TI no navegador", "DESKTOP")
        except Exception as exc:
            messagebox.showerror("Erro ao Abrir Navegador", f"Não foi possível abrir o Portal Web TI ({url_ti}):\n{exc}")

    ctk.CTkButton(cabecalho, text="Sair do Painel", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, width=100, command=tela_login).pack(side="right")
    if is_master:
        ctk.CTkButton(
            cabecalho,
            text="🌐 Portal Web TI",
            font=("Arial", 13, "bold"),
            fg_color=COR_PRIMARIA,
            hover_color=COR_PRIMARIA_HOVER,
            text_color="#FFFFFF",
            command=abrir_portal_ti_navegador,
        ).pack(side="right", padx=(0, 10))

    # Faixa superior de status da licença SaaS no Painel Administrativo
    lic_adm = obter_status_licenca()
    txt_b_adm, bg_adm, borda_adm, fg_adm, txt_btn_adm, cor_btn_adm, hov_btn_adm, _ = _formatar_resumo_licenca_ui(lic_adm)
    banner_lic_adm = ctk.CTkFrame(janela, fg_color=bg_adm, border_color=borda_adm, border_width=1, corner_radius=8)
    banner_lic_adm.pack(fill="x", padx=20, pady=(0, 8))
    ctk.CTkLabel(banner_lic_adm, text=txt_b_adm, font=("Arial", 12, "bold"), text_color=fg_adm).pack(side="left", padx=12, pady=6)
    ctk.CTkButton(
        banner_lic_adm,
        text=txt_btn_adm,
        font=("Arial", 11, "bold"),
        fg_color=cor_btn_adm,
        hover_color=hov_btn_adm,
        text_color="#FFFFFF",
        height=28,
        command=lambda: abrir_modal_licenca(
            ao_ativar_callback=lambda: tela_admin_painel(usuario_atual, is_master, papel_atual),
            operador_atual=usuario_atual,
        ),
    ).pack(side="right", padx=10, pady=5)

    abas = ctk.CTkTabview(janela)
    abas.pack(fill="both", expand=True, padx=20, pady=(0, 20))

    # --- ABA 1: INSUMOS E ESTOQUE ---
    tab_produtos = abas.add("Insumos e Estoque")

    if is_master:
        frame_rede = ctk.CTkFrame(tab_produtos)
        frame_rede.pack(fill="x", padx=10, pady=(10, 5))
        ctk.CTkLabel(frame_rede, text="Caminho do Servidor (Rede):", font=("Arial", 13, "bold")).pack(side="left", padx=10, pady=8)
        campo_rede = ctk.CTkEntry(frame_rede, width=380)
        campo_rede.pack(side="left", padx=10, pady=8)
        campo_rede.insert(0, obter_config("caminho_rede", PASTA_REDE_PADRAO))

        def salvar_rede():
            novo_caminho = campo_rede.get().strip() or PASTA_REDE_PADRAO
            try:
                os.makedirs(novo_caminho, exist_ok=True)
                teste = os.path.join(novo_caminho, f".teste_{uuid.uuid4().hex}")
                with open(teste, "w") as f:
                    f.write("ok")
                os.remove(teste)
            except OSError as e:
                return messagebox.showerror("Caminho inválido", f"Não foi possível gravar em:\n{novo_caminho}\n\nErro: {e}")
            salvar_config("caminho_rede", novo_caminho, "Pasta de rede para exportação de planilhas")
            registrar_auditoria(usuario_atual, f"Alterou caminho de rede para {novo_caminho}")
            messagebox.showinfo("Rede Configurada", f"Arquivos Excel serão salvos em:\n{novo_caminho}")

        ctk.CTkButton(frame_rede, text="Salvar Caminho", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, command=salvar_rede).pack(side="left", padx=10, pady=8)

    # Frame divisor
    frame_corpo_prod = ctk.CTkFrame(tab_produtos, fg_color="transparent")
    frame_corpo_prod.pack(fill="both", expand=True, padx=10, pady=5)

    frame_cad_prod = ctk.CTkScrollableFrame(frame_corpo_prod, width=340)
    frame_cad_prod.pack(side="left", fill="y", padx=(0, 10), pady=5)

    ctk.CTkLabel(frame_cad_prod, text="Cadastrar Insumo 3D", font=("Arial", 15, "bold"), text_color=COR_DESTAQUE).pack(pady=(10, 6))
    campo_ci = ctk.CTkEntry(frame_cad_prod, placeholder_text="Código Interno (ex: 3D-013)", height=32)
    campo_ci.pack(fill="x", padx=12, pady=3)
    campo_cf = ctk.CTkEntry(frame_cad_prod, placeholder_text="Código Fornecedor (opcional)", height=32)
    campo_cf.pack(fill="x", padx=12, pady=3)
    campo_desc = ctk.CTkEntry(frame_cad_prod, placeholder_text="Descrição (ex: Filamento PLA+ Azul 1.75mm)", height=32)
    campo_desc.pack(fill="x", padx=12, pady=3)
    campo_cat = ctk.CTkEntry(frame_cad_prod, placeholder_text="Categoria (ex: Filamentos, Resinas)", height=32)
    campo_cat.pack(fill="x", padx=12, pady=3)

    frame_linha_mat = ctk.CTkFrame(frame_cad_prod, fg_color="transparent")
    frame_linha_mat.pack(fill="x", padx=12, pady=3)
    ctk.CTkLabel(frame_linha_mat, text="Material:", font=("Arial", 11)).pack(side="left")
    mat_var = ctk.StringVar(value="PLA")
    ctk.CTkOptionMenu(frame_linha_mat, values=["PLA", "PETG", "ABS", "TPU", "Resina", "Químico", "Hardware", "Embalagem", "Outro"], variable=mat_var, width=110, height=28).pack(side="left", padx=5)

    campo_cor = ctk.CTkEntry(frame_cad_prod, placeholder_text="Cor (ex: Preto, Branco, Cinza)", height=32)
    campo_cor.pack(fill="x", padx=12, pady=3)

    frame_linha_med = ctk.CTkFrame(frame_cad_prod, fg_color="transparent")
    frame_linha_med.pack(fill="x", padx=12, pady=3)
    ctk.CTkLabel(frame_linha_med, text="Medida:", font=("Arial", 11)).pack(side="left")
    med_var = ctk.StringVar(value="G")
    ctk.CTkOptionMenu(frame_linha_med, values=["G", "UN", "L", "KG", "ML", "CX", "PCT"], variable=med_var, width=85, height=28).pack(side="left", padx=5)

    campo_tara = ctk.CTkEntry(frame_cad_prod, placeholder_text="Tara Carretel Vazio em g (ex: 200)", height=32)
    campo_tara.pack(fill="x", padx=12, pady=3)

    campo_est_min = ctk.CTkEntry(frame_cad_prod, placeholder_text="Estoque Mínimo de Reposição (ex: 1000)", height=32)
    campo_est_min.pack(fill="x", padx=12, pady=3)

    campo_est_crit = ctk.CTkEntry(frame_cad_prod, placeholder_text="Estoque Crítico Runout (ex: 300)", height=32)
    campo_est_crit.pack(fill="x", padx=12, pady=3)

    campo_est_ini = ctk.CTkEntry(frame_cad_prod, placeholder_text="Estoque Inicial (ex: 2000)", height=32)
    campo_est_ini.pack(fill="x", padx=12, pady=3)

    check_umidade_var = ctk.IntVar(value=0)
    ctk.CTkCheckBox(frame_cad_prod, text="💧 Sensível à Umidade (Dry Box)", variable=check_umidade_var, font=("Arial", 11)).pack(anchor="w", padx=12, pady=4)

    frame_lista_prod = ctk.CTkFrame(frame_corpo_prod)
    frame_lista_prod.pack(side="right", fill="both", expand=True, pady=5)

    frame_filtro = ctk.CTkFrame(frame_lista_prod, fg_color="transparent")
    frame_filtro.pack(fill="x", padx=10, pady=(8, 4))
    campo_filtro = ctk.CTkEntry(frame_filtro, placeholder_text="🔎 Filtrar por código, descrição, material ou categoria", height=34)
    campo_filtro.pack(side="left", fill="x", expand=True, padx=(0, 10))

    col_admin = ("id", "codigo", "descricao", "material", "medida", "estoque", "minimo", "critico", "status")
    tabela_admin = ttk.Treeview(frame_lista_prod, columns=col_admin, show="headings", height=12)
    tabela_admin.heading("id", text="ID")
    tabela_admin.heading("codigo", text="Cód.")
    tabela_admin.heading("descricao", text="Descrição")
    tabela_admin.heading("material", text="Material")
    tabela_admin.heading("medida", text="UN")
    tabela_admin.heading("estoque", text="Estoque")
    tabela_admin.heading("minimo", text="Mínimo")
    tabela_admin.heading("critico", text="Crítico")
    tabela_admin.heading("status", text="Status")

    tabela_admin.column("id", width=35, anchor="center")
    tabela_admin.column("codigo", width=70, anchor="center")
    tabela_admin.column("descricao", width=220, anchor="w")
    tabela_admin.column("material", width=75, anchor="center")
    tabela_admin.column("medida", width=40, anchor="center")
    tabela_admin.column("estoque", width=70, anchor="center")
    tabela_admin.column("minimo", width=65, anchor="center")
    tabela_admin.column("critico", width=65, anchor="center")
    tabela_admin.column("status", width=85, anchor="center")
    tabela_admin.pack(fill="both", expand=True, padx=10, pady=5)

    def carregar_produtos(event=None):
        filtro = campo_filtro.get().strip().lower()
        tabela_admin.delete(*tabela_admin.get_children())
        with get_db() as db:
            query = select(Produto).order_by(Produto.descricao)
            produtos = db.execute(query).scalars().all()
            for p in produtos:
                texto_busca = f"{p.codigo_interno} {p.codigo_fornecedor or ''} {p.descricao} {p.categoria} {p.material_tipo or ''} {p.cor or ''}".lower()
                if not filtro or filtro in texto_busca:
                    est_val = float(p.estoque_atual or 0)
                    min_val = float(p.estoque_minimo or 0)
                    crit_val = float(p.estoque_critico or 0)
                    if not p.ativo:
                        alerta_status = "🔴 Inativo"
                    elif crit_val > 0 and est_val <= crit_val:
                        alerta_status = "🚨 CRÍTICO"
                    elif min_val > 0 and est_val <= min_val:
                        alerta_status = "⚠️ BAIXO"
                    else:
                        alerta_status = "🟢 OK"
                    tabela_admin.insert("", "end", values=(
                        p.id, p.codigo_interno, p.descricao, p.material_tipo or p.categoria,
                        p.unidade_medida, f"{est_val:g}", f"{min_val:g}", f"{crit_val:g}", alerta_status
                    ))

    campo_filtro.bind("<KeyRelease>", carregar_produtos)

    def salvar_produto():
        ci = campo_ci.get().strip()
        cf = campo_cf.get().strip() or None
        cd = campo_desc.get().strip()
        cat = campo_cat.get().strip() or "Filamentos"
        mat = mat_var.get()
        cor_p = campo_cor.get().strip() or None
        med = med_var.get()
        tara = float(campo_tara.get().replace(",", ".")) if campo_tara.get().strip() else 0.0
        est_min = float(campo_est_min.get().replace(",", ".")) if campo_est_min.get().strip() else 0.0
        est_crit = float(campo_est_crit.get().replace(",", ".")) if campo_est_crit.get().strip() else 0.0
        est_ini = float(campo_est_ini.get().replace(",", ".")) if campo_est_ini.get().strip() else 0.0
        sens_umid = bool(check_umidade_var.get())

        if not ci or not cd:
            return messagebox.showwarning("Aviso", "Código interno e descrição são obrigatórios!")

        with get_db() as db:
            existente = db.execute(select(Produto).where(Produto.codigo_interno == ci)).scalar_one_or_none()
            if existente:
                return messagebox.showerror("Erro", f"Já existe um insumo com o código '{ci}'!")

            novo = Produto(
                codigo_interno=ci,
                codigo_fornecedor=cf,
                descricao=cd,
                categoria=cat,
                material_tipo=mat,
                cor=cor_p,
                unidade_medida=med,
                peso_carretel_vazio_g=tara,
                estoque_atual=est_ini,
                estoque_minimo=est_min,
                estoque_critico=est_crit,
                sensivel_umidade=sens_umid,
                ativo=True
            )
            db.add(novo)

        registrar_auditoria(usuario_atual, f"Cadastrou insumo 3D [{ci}] {cd} ({mat})")
        notificar_evento_realtime("produto_atualizado", {"codigo": ci, "descricao": cd})
        for c in (campo_ci, campo_cf, campo_desc, campo_cat, campo_cor, campo_tara, campo_est_min, campo_est_crit, campo_est_ini):
            c.delete(0, "end")
        check_umidade_var.set(0)
        carregar_produtos()
        messagebox.showinfo("Sucesso", "Insumo cadastrado com sucesso!")

    def popup_movimentar_estoque():
        sel = tabela_admin.selection()
        if not sel:
            return messagebox.showwarning("Aviso", "Selecione um produto na lista para movimentar.")
        prod_id = int(tabela_admin.item(sel[0], "values")[0])
        prod_desc = tabela_admin.item(sel[0], "values")[2]

        # Carrega dados do produto para verificar tara do carretel e unidade
        with get_db() as db:
            produto_obj = db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one_or_none()
            tara_carretel = float(produto_obj.peso_carretel_vazio_g or 0.0) if produto_obj else 0.0
            unidade_produto = produto_obj.unidade_medida if produto_obj else "UN"

        dlg = ctk.CTkToplevel(janela)
        dlg.title(f"Movimentar Estoque · {prod_desc}")
        dlg.geometry("400x480")
        dlg.transient(janela)
        dlg.after(150, dlg.grab_set)

        ctk.CTkLabel(dlg, text="Movimentação de Estoque", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 5))
        ctk.CTkLabel(dlg, text=prod_desc, font=("Arial", 12), text_color=COR_TEXTO_SUAVE).pack(pady=(0, 8))

        tipo_mov_var = ctk.StringVar(value="ENTRADA")
        ctk.CTkOptionMenu(dlg, values=["ENTRADA", "SAIDA", "AJUSTE"], variable=tipo_mov_var, width=220, height=34).pack(pady=6)

        campo_qtd_mov = ctk.CTkEntry(dlg, placeholder_text=f"Quantidade ({unidade_produto})", width=220, height=34)
        campo_qtd_mov.pack(pady=6)

        campo_motivo_mov = ctk.CTkEntry(dlg, placeholder_text="Motivo (ex: Compra NF 123)", width=220, height=34)
        campo_motivo_mov.pack(pady=6)

        # Seção de pesagem por balança de bancada (apenas se houver tara cadastrada)
        usar_balanca_var = ctk.BooleanVar(value=False)
        frame_balanca = ctk.CTkFrame(dlg, fg_color="transparent")
        frame_balanca.pack(pady=4, fill="x", padx=20)

        if tara_carretel > 0:
            ctk.CTkCheckBox(
                frame_balanca,
                text=f"🔬 Pesagem em Balança de Bancada (Tara: {tara_carretel:g}g)",
                variable=usar_balanca_var,
                font=("Arial", 12),
                text_color=COR_ALERTA
            ).pack(anchor="w", pady=4)
            ctk.CTkLabel(
                frame_balanca,
                text="→ Insira o PESO BRUTO no campo Quantidade.\n   O sistema desconta a tara automaticamente.",
                font=("Arial", 11),
                text_color=COR_TEXTO_SUAVE
            ).pack(anchor="w", padx=18)

        def confirmar_mov():
            tipo = tipo_mov_var.get()
            qtd_txt = campo_qtd_mov.get().strip().replace(",", ".")
            motivo = campo_motivo_mov.get().strip() or "Ajuste manual no Painel Admin"
            try:
                qtd_val = float(qtd_txt)
            except ValueError:
                return messagebox.showerror("Erro", "Quantidade inválida!", parent=dlg)

            peso_bruto = qtd_val if usar_balanca_var.get() else None

            try:
                with get_db() as db:
                    _, saldo_novo = movimentar_estoque(
                        db=db,
                        produto_id=prod_id,
                        tipo=tipo,
                        quantidade=qtd_val,
                        operador=usuario_atual,
                        motivo=motivo,
                        peso_bruto=peso_bruto
                    )
                registrar_auditoria(usuario_atual, f"Movimentou estoque ({tipo}) produto #{prod_id}: {qtd_val} {'[balança]' if peso_bruto else ''}")
                notificar_evento_realtime("estoque_atualizado", {"produto_id": prod_id, "tipo": tipo, "saldo_novo": saldo_novo})
                dlg.destroy()
                carregar_produtos()
                un = unidade_produto
                messagebox.showinfo("Sucesso", f"Estoque atualizado!\nNovo saldo: {saldo_novo:g} {un}")
            except Exception as e:
                messagebox.showerror("Erro", f"Não foi possível movimentar:\n{e}", parent=dlg)

        ctk.CTkButton(dlg, text="Confirmar Movimentação", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=confirmar_mov).pack(pady=15)

    def desativar_produto():
        sel = tabela_admin.selection()
        if not sel:
            return messagebox.showwarning("Aviso", "Selecione um produto para desativar/excluir.")
        prod_id = int(tabela_admin.item(sel[0], "values")[0])
        prod_desc = tabela_admin.item(sel[0], "values")[2]

        if messagebox.askyesno("Confirmar", f"Deseja desativar o produto:\n{prod_desc}?"):
            with get_db() as db:
                p = db.execute(select(Produto).where(Produto.id == prod_id)).scalar_one_or_none()
                if p:
                    p.ativo = not p.ativo
            registrar_auditoria(usuario_atual, f"Alterou status ativo do produto #{prod_id}")
            notificar_evento_realtime("produto_atualizado", {"produto_id": prod_id})
            carregar_produtos()

    ctk.CTkButton(frame_cad_prod, text="Salvar Produto", font=("Arial", 13, "bold"), height=36, fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, command=salvar_produto).pack(pady=(12, 6), padx=15, fill="x")

    frame_acoes_tabela = ctk.CTkFrame(frame_lista_prod, fg_color="transparent")
    frame_acoes_tabela.pack(fill="x", padx=10, pady=(4, 8))
    ctk.CTkButton(frame_acoes_tabela, text="📦 Movimentar Estoque", fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=32, command=popup_movimentar_estoque).pack(side="left", padx=5)
    ctk.CTkButton(frame_acoes_tabela, text="Alternar Ativo / Inativo", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=32, command=desativar_produto).pack(side="left", padx=5)

    carregar_produtos()

    # --- ABA 2: SETORES E TURNOS ---
    if is_master:
        tab_setores_turnos = abas.add("Setores e Turnos")

        frame_esq_st = ctk.CTkFrame(tab_setores_turnos)
        frame_esq_st.pack(side="left", fill="both", expand=True, padx=10, pady=10)
        ctk.CTkLabel(frame_esq_st, text="Setores / Departamentos", font=("Arial", 15, "bold"), text_color=COR_DESTAQUE).pack(pady=10)

        tabela_setores = ttk.Treeview(frame_esq_st, columns=("id", "nome", "status"), show="headings", height=8)
        tabela_setores.heading("id", text="ID")
        tabela_setores.heading("nome", text="Nome do Setor")
        tabela_setores.heading("status", text="Status")
        tabela_setores.column("id", width=40, anchor="center")
        tabela_setores.column("nome", width=180, anchor="w")
        tabela_setores.column("status", width=80, anchor="center")
        tabela_setores.pack(fill="both", expand=True, padx=10, pady=5)

        def carregar_setores_tabela():
            tabela_setores.delete(*tabela_setores.get_children())
            with get_db() as db:
                setores = db.execute(select(Setor).order_by(Setor.nome)).scalars().all()
                for s in setores:
                    tabela_setores.insert("", "end", values=(s.id, s.nome, "🟢 Ativo" if s.ativo else "🔴 Inativo"))

        frame_add_setor = ctk.CTkFrame(frame_esq_st, fg_color="transparent")
        frame_add_setor.pack(fill="x", padx=10, pady=5)
        campo_novo_setor = ctk.CTkEntry(frame_add_setor, placeholder_text="Novo setor (ex: Pós-Cura UV)", height=32)
        campo_novo_setor.pack(side="left", fill="x", expand=True, padx=(0, 5))

        def add_setor():
            nome = campo_novo_setor.get().strip()
            if not nome:
                return
            with get_db() as db:
                db.add(Setor(nome=nome, ativo=True))
            registrar_auditoria(usuario_atual, f"Adicionou setor '{nome}'")
            notificar_evento_realtime("setor_atualizado", {"nome": nome, "acao": "criado"})
            campo_novo_setor.delete(0, "end")
            carregar_setores_tabela()

        def toggle_setor():
            sel = tabela_setores.selection()
            if not sel:
                return
            s_id = int(tabela_setores.item(sel[0], "values")[0])
            with get_db() as db:
                s = db.execute(select(Setor).where(Setor.id == s_id)).scalar_one_or_none()
                if s:
                    s.ativo = not s.ativo
            registrar_auditoria(usuario_atual, f"Alterou status setor #{s_id}")
            notificar_evento_realtime("setor_atualizado", {"setor_id": s_id, "acao": "status"})
            carregar_setores_tabela()

        ctk.CTkButton(frame_add_setor, text="Adicionar", width=80, height=32, command=add_setor).pack(side="right")
        ctk.CTkButton(frame_esq_st, text="Alternar Ativo / Inativo", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=30, command=toggle_setor).pack(pady=5)
        carregar_setores_tabela()

        # Turnos à direita
        frame_dir_st = ctk.CTkFrame(tab_setores_turnos)
        frame_dir_st.pack(side="right", fill="both", expand=True, padx=10, pady=10)
        ctk.CTkLabel(frame_dir_st, text="Turnos Operacionais", font=("Arial", 15, "bold"), text_color=COR_DESTAQUE).pack(pady=10)

        tabela_turnos = ttk.Treeview(frame_dir_st, columns=("id", "nome", "inicio", "fim", "status"), show="headings", height=8)
        tabela_turnos.heading("id", text="ID")
        tabela_turnos.heading("nome", text="Turno")
        tabela_turnos.heading("inicio", text="Início")
        tabela_turnos.heading("fim", text="Fim")
        tabela_turnos.heading("status", text="Status")
        tabela_turnos.column("id", width=40, anchor="center")
        tabela_turnos.column("nome", width=110, anchor="center")
        tabela_turnos.column("inicio", width=80, anchor="center")
        tabela_turnos.column("fim", width=80, anchor="center")
        tabela_turnos.column("status", width=70, anchor="center")
        tabela_turnos.pack(fill="both", expand=True, padx=10, pady=5)

        def carregar_turnos_tabela():
            tabela_turnos.delete(*tabela_turnos.get_children())
            with get_db() as db:
                turnos = db.execute(select(Turno).order_by(Turno.id)).scalars().all()
                for t in turnos:
                    tabela_turnos.insert("", "end", values=(
                        t.id, t.nome, t.hora_inicio.strftime("%H:%M"), t.hora_fim.strftime("%H:%M"),
                        "🟢 Ativo" if t.ativo else "🔴 Inativo"
                    ))

        def validar_horario_str(txt):
            try:
                parts = txt.strip().split(":")
                if len(parts) == 2:
                    h, m = int(parts[0]), int(parts[1])
                    if 0 <= h <= 23 and 0 <= m <= 59:
                        return dtime(h, m)
            except Exception:
                pass
            return None

        def popup_novo_turno():
            dlg = ctk.CTkToplevel(janela)
            dlg.title("Cadastrar Novo Turno")
            dlg.geometry("380x330")
            dlg.transient(janela)
            dlg.after(150, dlg.grab_set)

            ctk.CTkLabel(dlg, text="Novo Turno Operacional", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 10))

            campo_nome = ctk.CTkEntry(dlg, placeholder_text="Nome do Turno (ex: Madrugada)", width=240, height=34)
            campo_nome.pack(pady=6)

            campo_inicio = ctk.CTkEntry(dlg, placeholder_text="Horário de Início (HH:MM)", width=240, height=34)
            campo_inicio.pack(pady=6)

            campo_fim = ctk.CTkEntry(dlg, placeholder_text="Horário de Fim (HH:MM)", width=240, height=34)
            campo_fim.pack(pady=6)

            def salvar_novo():
                nome = campo_nome.get().strip()
                ini_str = campo_inicio.get().strip()
                fim_str = campo_fim.get().strip()

                if not nome:
                    return messagebox.showwarning("Aviso", "Informe o nome do turno.", parent=dlg)

                h_ini = validar_horario_str(ini_str)
                if not h_ini:
                    return messagebox.showerror("Erro", "Horário de início inválido! Use o formato HH:MM (ex: 06:00).", parent=dlg)

                h_fim = validar_horario_str(fim_str)
                if not h_fim:
                    return messagebox.showerror("Erro", "Horário de fim inválido! Use o formato HH:MM (ex: 14:00).", parent=dlg)

                with get_db() as db:
                    existente = db.execute(select(Turno).where(func.lower(Turno.nome) == nome.lower())).scalar_one_or_none()
                    if existente:
                        return messagebox.showerror("Erro", f"Já existe um turno cadastrado com o nome '{nome}'.", parent=dlg)

                    novo_t = Turno(nome=nome, hora_inicio=h_ini, hora_fim=h_fim, ativo=True)
                    db.add(novo_t)

                registrar_auditoria(usuario_atual, f"Cadastrou turno '{nome}' ({h_ini.strftime('%H:%M')} às {h_fim.strftime('%H:%M')})")
                dlg.destroy()
                carregar_turnos_tabela()
                messagebox.showinfo("Sucesso", f"Turno '{nome}' cadastrado com sucesso!")

            ctk.CTkButton(dlg, text="Salvar Turno", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=salvar_novo).pack(pady=15)

        def popup_editar_turno():
            sel = tabela_turnos.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um turno na tabela para editar.")
            t_id = int(tabela_turnos.item(sel[0], "values")[0])

            with get_db() as db:
                t = db.execute(select(Turno).where(Turno.id == t_id)).scalar_one_or_none()
                if not t:
                    return messagebox.showerror("Erro", "Turno não encontrado.")
                nome_atual = t.nome
                ini_atual = t.hora_inicio.strftime("%H:%M")
                fim_atual = t.hora_fim.strftime("%H:%M")

            dlg = ctk.CTkToplevel(janela)
            dlg.title(f"Editar Turno · #{t_id}")
            dlg.geometry("380x330")
            dlg.transient(janela)
            dlg.after(150, dlg.grab_set)

            ctk.CTkLabel(dlg, text=f"Editar Turno #{t_id}", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 10))

            campo_nome = ctk.CTkEntry(dlg, width=240, height=34)
            campo_nome.insert(0, nome_atual)
            campo_nome.pack(pady=6)

            campo_inicio = ctk.CTkEntry(dlg, width=240, height=34)
            campo_inicio.insert(0, ini_atual)
            campo_inicio.pack(pady=6)

            campo_fim = ctk.CTkEntry(dlg, width=240, height=34)
            campo_fim.insert(0, fim_atual)
            campo_fim.pack(pady=6)

            def salvar_edicao():
                nome = campo_nome.get().strip()
                ini_str = campo_inicio.get().strip()
                fim_str = campo_fim.get().strip()

                if not nome:
                    return messagebox.showwarning("Aviso", "Informe o nome do turno.", parent=dlg)

                h_ini = validar_horario_str(ini_str)
                if not h_ini:
                    return messagebox.showerror("Erro", "Horário de início inválido! Use o formato HH:MM (ex: 06:00).", parent=dlg)

                h_fim = validar_horario_str(fim_str)
                if not h_fim:
                    return messagebox.showerror("Erro", "Horário de fim inválido! Use o formato HH:MM (ex: 14:00).", parent=dlg)

                with get_db() as db:
                    existente = db.execute(select(Turno).where(func.lower(Turno.nome) == nome.lower(), Turno.id != t_id)).scalar_one_or_none()
                    if existente:
                        return messagebox.showerror("Erro", f"Já existe outro turno cadastrado com o nome '{nome}'.", parent=dlg)

                    t_db = db.execute(select(Turno).where(Turno.id == t_id)).scalar_one_or_none()
                    if not t_db:
                        return messagebox.showerror("Erro", "Turno não encontrado no banco de dados.", parent=dlg)

                    t_db.nome = nome
                    t_db.hora_inicio = h_ini
                    t_db.hora_fim = h_fim

                registrar_auditoria(usuario_atual, f"Editou turno #{t_id} ('{nome}', {h_ini.strftime('%H:%M')} às {h_fim.strftime('%H:%M')})")
                dlg.destroy()
                carregar_turnos_tabela()
                messagebox.showinfo("Sucesso", f"Turno #{t_id} atualizado com sucesso!")

            ctk.CTkButton(dlg, text="Salvar Alterações", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=salvar_edicao).pack(pady=15)

        def toggle_turno():
            sel = tabela_turnos.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um turno na tabela para alterar o status.")
            t_id = int(tabela_turnos.item(sel[0], "values")[0])
            with get_db() as db:
                t = db.execute(select(Turno).where(Turno.id == t_id)).scalar_one_or_none()
                if t:
                    t.ativo = not t.ativo
                    novo_status = "Ativo" if t.ativo else "Inativo"
                    registrar_auditoria(usuario_atual, f"Alterou status do turno #{t_id} para {novo_status}")
            carregar_turnos_tabela()

        frame_botoes_turno = ctk.CTkFrame(frame_dir_st, fg_color="transparent")
        frame_botoes_turno.pack(fill="x", padx=10, pady=5)
        ctk.CTkButton(frame_botoes_turno, text="➕ Novo Turno", fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=32, command=popup_novo_turno).pack(side="left", padx=(0, 4), expand=True, fill="x")
        ctk.CTkButton(frame_botoes_turno, text="✏️ Editar Turno", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=32, command=popup_editar_turno).pack(side="left", padx=4, expand=True, fill="x")
        ctk.CTkButton(frame_botoes_turno, text="Alternar Ativo / Inativo", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=32, command=toggle_turno).pack(side="left", padx=(4, 0), expand=True, fill="x")

        carregar_turnos_tabela()

    # --- ABA 3: ADMINISTRADORES ---
    if is_master:
        tab_users = abas.add("Administradores")
        frame_cad_user = ctk.CTkFrame(tab_users, width=340)
        frame_cad_user.pack(side="left", fill="y", padx=10, pady=10)
        frame_cad_user.pack_propagate(False)

        ctk.CTkLabel(frame_cad_user, text="Novo Usuário", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(20, 12))
        campo_novo_user = ctk.CTkEntry(frame_cad_user, placeholder_text="Usuário", height=38)
        campo_novo_user.pack(fill="x", padx=15, pady=8)
        campo_nova_senha = ctk.CTkEntry(frame_cad_user, placeholder_text="Senha temporária", show="*", height=38)
        campo_nova_senha.pack(fill="x", padx=15, pady=8)

        OPCOES_PAPEL = {
            "Operador — Kanban / Operação": PAPEL_OPERADOR,
            "Cadastro — Produtos / Impressoras": PAPEL_CADASTRO,
            "Master — Dono do Sistema": PAPEL_MASTER,
        }
        LABELS_PAPEL_TABELA = {
            PAPEL_MASTER: "👑 Master",
            PAPEL_CADASTRO: "📦 Cadastro",
            PAPEL_OPERADOR: "🖨️ Operador",
        }

        ctk.CTkLabel(frame_cad_user, text="Papel de Acesso:", font=("Arial", 12, "bold"), text_color=COR_TEXTO_SUAVE).pack(anchor="w", padx=15, pady=(10, 2))
        combo_papel_var = ctk.StringVar(value="Operador — Kanban / Operação")
        combo_papel = ctk.CTkOptionMenu(
            frame_cad_user,
            values=list(OPCOES_PAPEL.keys()),
            variable=combo_papel_var,
            height=36,
        )
        combo_papel.pack(fill="x", padx=15, pady=(2, 8))

        ctk.CTkLabel(
            frame_cad_user,
            text=(
                "• Operador: apenas Kanban / separação (sem estorno)\n"
                "• Cadastro: produtos, impressoras e estorno\n"
                "• Master: controle total (usuários, TI, backups)"
            ),
            font=("Arial", 11),
            text_color=COR_TEXTO_SUAVE,
            justify="left",
            wraplength=300,
        ).pack(anchor="w", padx=15, pady=(2, 8))

        frame_lista_user = ctk.CTkFrame(tab_users)
        frame_lista_user.pack(side="right", fill="both", expand=True, padx=10, pady=10)
        ctk.CTkLabel(frame_lista_user, text="Usuários Cadastrados", font=("Arial", 16, "bold")).pack(pady=10)

        tabela_users = ttk.Treeview(frame_lista_user, columns=("usuario", "status", "tipo", "trocar_senha"), show="headings", height=10)
        tabela_users.heading("usuario", text="Usuário")
        tabela_users.heading("status", text="Status")
        tabela_users.heading("tipo", text="Papel")
        tabela_users.heading("trocar_senha", text="Trocar Senha")
        tabela_users.column("usuario", width=160, anchor="w")
        tabela_users.column("status", width=110, anchor="center")
        tabela_users.column("tipo", width=130, anchor="center")
        tabela_users.column("trocar_senha", width=100, anchor="center")
        tabela_users.pack(fill="both", expand=True, padx=10, pady=10)

        admins_master_map = {}

        def carregar_users():
            admins_master_map.clear()
            tabela_users.delete(*tabela_users.get_children())
            with get_db() as db:
                admins = db.execute(select(Admin).order_by(Admin.id)).scalars().all()
                for a in admins:
                    papel_a = a.papel_efetivo
                    admins_master_map[a.usuario.lower()] = (papel_a == PAPEL_MASTER)
                    tabela_users.insert("", "end", values=(
                        a.usuario,
                        "🔴 BLOQUEADO" if a.bloqueado else "🟢 Ativo",
                        LABELS_PAPEL_TABELA.get(papel_a, papel_a),
                        "Sim" if a.trocar_senha else "Não"
                    ))
            atualizar_botoes_usuario()

        def add_user():
            u = campo_novo_user.get().strip().lower()
            s = campo_nova_senha.get().strip()
            papel_novo = OPCOES_PAPEL.get(combo_papel_var.get(), PAPEL_OPERADOR)
            eh_master_novo = (papel_novo == PAPEL_MASTER)
            if not u or not s:
                return messagebox.showwarning("Aviso", "Preencha usuário e senha!")
            try:
                validar_protecao_master(u, "recriar ou alterar")
            except PermissionError as e:
                return messagebox.showerror("Ação Negada", str(e))
            valida, msg_senha = validar_forca_senha(s)
            if not valida:
                return messagebox.showwarning("Aviso", msg_senha)

            with get_db() as db:
                existente = db.execute(select(Admin).where(func.lower(Admin.usuario) == u)).scalar_one_or_none()
                if existente:
                    return messagebox.showerror("Erro", "Este usuário já existe!")
                novo = Admin(
                    usuario=u,
                    senha_hash=hash_senha(s),
                    conta_master=eh_master_novo,
                    papel=papel_novo,
                    trocar_senha=True,
                )
                db.add(novo)

            campo_novo_user.delete(0, "end")
            campo_nova_senha.delete(0, "end")
            combo_papel_var.set("Operador — Kanban / Operação")
            registrar_auditoria(usuario_atual, f"Criou usuário '{u}' (papel={papel_novo})")
            carregar_users()
            messagebox.showinfo(
                "Sucesso",
                f"Usuário '{u}' ({LABELS_PAPEL_TABELA.get(papel_novo, papel_novo)}) criado com troca obrigatória de senha no primeiro acesso.",
            )

        def toggle_status_user():
            sel = tabela_users.selection()
            if not sel:
                return
            vals = tabela_users.item(sel[0], "values")
            u_sel = vals[0]
            esta_bloqueado = "BLOQUEADO" in str(vals[1])
            try:
                alterar_status_admin(u_sel, ativo=esta_bloqueado, usuario_executor=usuario_atual, origem="DESKTOP")
                carregar_users()
                messagebox.showinfo("Sucesso", f"Conta '{u_sel}' {'ativada/desbloqueada' if esta_bloqueado else 'desativada/bloqueada'}!")
            except (PermissionError, ValueError) as e:
                messagebox.showerror("Ação Negada", str(e))

        def popup_alterar_senha_user():
            sel = tabela_users.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um usuário na tabela.")
            u_sel = str(tabela_users.item(sel[0], "values")[0])
            eh_master_alvo = admins_master_map.get(u_sel.lower(), False)
            if eh_master_alvo and u_sel.lower() != usuario_atual.lower():
                return messagebox.showerror(
                    "Ação Negada",
                    "A senha do usuário Master só pode ser alterada por ele mesmo autenticado em sua própria conta.",
                )

            dlg_pwd = ctk.CTkToplevel(janela)
            dlg_pwd.title(f"Alterar Senha · {u_sel}")
            dlg_pwd.geometry("380x270")
            dlg_pwd.transient(janela)
            dlg_pwd.after(150, dlg_pwd.grab_set)

            ctk.CTkLabel(dlg_pwd, text=f"Nova Senha para '{u_sel}'", font=("Arial", 15, "bold"), text_color=COR_PRIMARIA).pack(pady=(18, 10))
            c_nova = ctk.CTkEntry(dlg_pwd, placeholder_text=f"Nova senha (mín. {TAMANHO_MIN_SENHA} chars)", show="*", width=260, height=36)
            c_nova.pack(pady=6)
            c_conf = ctk.CTkEntry(dlg_pwd, placeholder_text="Confirmar nova senha", show="*", width=260, height=36)
            c_conf.pack(pady=6)

            def confirmar_troca():
                nv = c_nova.get()
                if nv != c_conf.get():
                    return messagebox.showwarning("Aviso", "As senhas não coincidem.", parent=dlg_pwd)
                try:
                    alterar_senha_admin(u_sel, nv, usuario_executor=usuario_atual, origem="DESKTOP")
                    dlg_pwd.destroy()
                    carregar_users()
                    messagebox.showinfo("Sucesso", f"Senha da conta '{u_sel}' atualizada com sucesso!")
                except (PermissionError, ValueError) as exc:
                    messagebox.showerror("Ação Negada", str(exc), parent=dlg_pwd)

            ctk.CTkButton(dlg_pwd, text="Salvar Nova Senha", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=confirmar_troca).pack(pady=14)

        def del_user():
            sel = tabela_users.selection()
            if not sel:
                return
            u_sel = tabela_users.item(sel[0], "values")[0]
            if not messagebox.askyesno("Confirmar", f"Excluir administrador '{u_sel}'?"):
                return
            try:
                excluir_admin(u_sel, usuario_executor=usuario_atual, origem="DESKTOP")
                carregar_users()
            except PermissionError as e:
                messagebox.showerror("Ação Negada", str(e))

        ctk.CTkButton(frame_cad_user, text="Criar Conta", font=("Arial", 14, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=38, command=add_user).pack(pady=15, padx=15, fill="x")
        frame_botoes_user = ctk.CTkFrame(frame_lista_user, fg_color="transparent")
        frame_botoes_user.pack(fill="x", padx=10, pady=5)
        btn_toggle_user = ctk.CTkButton(frame_botoes_user, text="Ativar / Desativar", fg_color=COR_ALERTA, text_color="white", hover_color=COR_ALERTA_HOVER, command=toggle_status_user)
        btn_toggle_user.pack(side="left", padx=5)
        btn_senha_user = ctk.CTkButton(frame_botoes_user, text="🔑 Alterar Senha", fg_color=COR_PRIMARIA, text_color="white", hover_color=COR_PRIMARIA_HOVER, command=popup_alterar_senha_user)
        btn_senha_user.pack(side="left", padx=5)
        btn_del_user = ctk.CTkButton(frame_botoes_user, text="Excluir Conta", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, command=del_user)
        btn_del_user.pack(side="right", padx=5)

        def atualizar_botoes_usuario(event=None):
            sel = tabela_users.selection()
            if not sel:
                btn_toggle_user.configure(state="normal")
                btn_del_user.configure(state="normal")
                btn_senha_user.configure(state="normal")
                return
            u_sel = str(tabela_users.item(sel[0], "values")[0])
            eh_master_sel = admins_master_map.get(u_sel.lower(), False)
            if eh_master_sel:
                # Master não pode ser excluído nem desativado; senha só pelo próprio Master
                btn_toggle_user.configure(state="disabled")
                btn_del_user.configure(state="disabled")
                btn_senha_user.configure(state="normal" if u_sel.lower() == usuario_atual.lower() else "disabled")
            else:
                btn_toggle_user.configure(state="normal")
                btn_del_user.configure(state="normal")
                btn_senha_user.configure(state="normal")

        tabela_users.bind("<<TreeviewSelect>>", atualizar_botoes_usuario)
        carregar_users()

    # --- ABA 4: INTEGRAÇÕES TI & API KEYS & WEBHOOKS ---
    if is_master:
        tab_api = abas.add("Integrações TI & API")
        
        sub_abas_api = ctk.CTkTabview(tab_api)
        sub_abas_api.pack(fill="both", expand=True, padx=10, pady=5)
        
        tab_sub_keys = sub_abas_api.add("🔑 Chaves de API (REST)")
        tab_sub_webhooks = sub_abas_api.add("📡 Webhooks de Eventos")

        # --- SUB-ABA 1: CHAVES DE API ---
        frame_api_info = ctk.CTkFrame(tab_sub_keys, fg_color=COR_SUPERFICIE_2)
        frame_api_info.pack(fill="x", padx=15, pady=10)
        ip_ti = obter_ip_local()
        swagger_url = f"http://{ip_ti}:{FLASK_PORT}/api/docs"
        
        ctk.CTkLabel(frame_api_info, text="🔗 Documentação Swagger / OpenAPI:", font=("Arial", 13, "bold"), text_color=COR_DESTAQUE).pack(anchor="w", padx=12, pady=(10, 2))
        ctk.CTkLabel(frame_api_info, text=swagger_url, font=("Segoe UI", 12, "bold"), text_color=COR_TEXTO).pack(anchor="w", padx=12, pady=(0, 6))
        ctk.CTkLabel(frame_api_info, text="Autentique com 'X-API-Key: <token>' ou 'Authorization: Bearer <token>' para integração com ERP (TOTVS, SAP, Bling) e BI.", font=("Arial", 11), text_color=COR_TEXTO_SUAVE).pack(anchor="w", padx=12, pady=(0, 10))

        tabela_keys = ttk.Treeview(tab_sub_keys, columns=("id", "nome", "prefixo", "escopo", "status", "ultimo_uso", "criado_em"), show="headings", height=8)
        tabela_keys.heading("id", text="ID")
        tabela_keys.heading("nome", text="Nome da Chave")
        tabela_keys.heading("prefixo", text="Prefixo")
        tabela_keys.heading("escopo", text="Escopo")
        tabela_keys.heading("status", text="Status")
        tabela_keys.heading("ultimo_uso", text="Último Uso")
        tabela_keys.heading("criado_em", text="Criada Em")

        tabela_keys.column("id", width=40, anchor="center")
        tabela_keys.column("nome", width=180, anchor="w")
        tabela_keys.column("prefixo", width=120, anchor="center")
        tabela_keys.column("escopo", width=90, anchor="center")
        tabela_keys.column("status", width=90, anchor="center")
        tabela_keys.column("ultimo_uso", width=140, anchor="center")
        tabela_keys.column("criado_em", width=140, anchor="center")
        tabela_keys.pack(fill="both", expand=True, padx=15, pady=10)

        def carregar_api_keys():
            tabela_keys.delete(*tabela_keys.get_children())
            with get_db() as db:
                keys = db.execute(select(ApiKey).order_by(ApiKey.id.desc())).scalars().all()
                for k in keys:
                    tabela_keys.insert("", "end", values=(
                        k.id, k.nome, k.key_prefix + "...", k.escopo,
                        "🟢 Ativa" if k.ativo else "🔴 Revogada",
                        k.ultimo_uso.strftime("%d/%m/%Y %H:%M") if k.ultimo_uso else "Nunca",
                        k.criado_em.strftime("%d/%m/%Y %H:%M") if k.criado_em else ""
                    ))

        def popup_gerar_chave():
            dlg = ctk.CTkToplevel(janela)
            dlg.title("Gerar Nova Chave de API")
            dlg.geometry("420x300")
            dlg.transient(janela)
            dlg.after(150, dlg.grab_set)

            ctk.CTkLabel(dlg, text="Nova Chave de API (REST)", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 8))
            campo_nome_k = ctk.CTkEntry(dlg, placeholder_text="Nome da integração (ex: ERP Central)", width=300, height=36)
            campo_nome_k.pack(pady=8)

            escopo_k_var = ctk.StringVar(value="read")
            ctk.CTkOptionMenu(dlg, values=["read", "read_write"], variable=escopo_k_var, width=300, height=36).pack(pady=8)

            def criar_chave():
                nome_k = campo_nome_k.get().strip()
                if not nome_k:
                    return messagebox.showwarning("Aviso", "Informe um nome descritivo para a chave.", parent=dlg)
                escopo_k = escopo_k_var.get()
                raw_key, _ = gerar_api_key(nome=nome_k, escopo=escopo_k, criado_por=usuario_atual)
                dlg.destroy()
                carregar_api_keys()

                # Modal exibindo a chave gerada com botão de copiar
                dlg_key = ctk.CTkToplevel(janela)
                dlg_key.title("Chave de API Gerada!")
                dlg_key.geometry("480x280")
                dlg_key.transient(janela)
                dlg_key.after(150, dlg_key.grab_set)

                ctk.CTkLabel(dlg_key, text="⚠️ Chave Gerada com Sucesso!", font=("Arial", 16, "bold"), text_color=COR_SUCESSO).pack(pady=(15, 5))
                ctk.CTkLabel(dlg_key, text="Copie agora. Por segurança, ela não será exibida novamente:", font=("Arial", 11), text_color=COR_TEXTO_SUAVE).pack(pady=(0, 10))

                entry_key = ctk.CTkEntry(dlg_key, width=420, height=38, font=("Consolas", 12))
                entry_key.pack(pady=5)
                entry_key.insert(0, raw_key)
                entry_key.configure(state="readonly")

                def copiar():
                    janela.clipboard_clear()
                    janela.clipboard_append(raw_key)
                    janela.update()
                    messagebox.showinfo("Copiado", "Chave copiada para a área de transferência!", parent=dlg_key)

                ctk.CTkButton(dlg_key, text="📋 Copiar Chave", fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=36, command=copiar).pack(pady=12)

            ctk.CTkButton(dlg, text="Gerar Chave", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=criar_chave).pack(pady=15)

        def toggle_key():
            sel = tabela_keys.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione uma chave na lista.")
            k_id = int(tabela_keys.item(sel[0], "values")[0])
            with get_db() as db:
                k = db.execute(select(ApiKey).where(ApiKey.id == k_id)).scalar_one_or_none()
                if k:
                    k.ativo = not k.ativo
                    status_desc = "Ativou" if k.ativo else "Revogou"
            registrar_auditoria(usuario_atual, f"{status_desc} chave de API #{k_id}")
            carregar_api_keys()

        def del_key():
            sel = tabela_keys.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione uma chave para excluir.")
            k_id = int(tabela_keys.item(sel[0], "values")[0])
            if not messagebox.askyesno("Confirmar", f"Deseja excluir permanentemente a chave de API #{k_id}?"):
                return
            with get_db() as db:
                k = db.execute(select(ApiKey).where(ApiKey.id == k_id)).scalar_one_or_none()
                if k:
                    db.delete(k)
            registrar_auditoria(usuario_atual, f"Excluiu permanentemente a chave de API #{k_id}")
            carregar_api_keys()

        frame_acoes_keys = ctk.CTkFrame(tab_sub_keys, fg_color="transparent")
        frame_acoes_keys.pack(fill="x", padx=15, pady=(0, 10))
        ctk.CTkButton(frame_acoes_keys, text="➕ Nova Chave de API", font=("Arial", 12, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=34, command=popup_gerar_chave).pack(side="left", padx=5)
        ctk.CTkButton(frame_acoes_keys, text="Alternar Ativa / Revogada", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=34, command=toggle_key).pack(side="left", padx=5)
        ctk.CTkButton(frame_acoes_keys, text="🗑️ Excluir Chave", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, height=34, command=del_key).pack(side="left", padx=5)
        carregar_api_keys()

        # --- SUB-ABA 2: WEBHOOKS DE SAÍDA ---
        frame_wh_info = ctk.CTkFrame(tab_sub_webhooks, fg_color=COR_SUPERFICIE_2)
        frame_wh_info.pack(fill="x", padx=15, pady=10)
        ctk.CTkLabel(frame_wh_info, text="📡 Notificações em Tempo Real (Outgoing Webhooks):", font=("Arial", 13, "bold"), text_color=COR_DESTAQUE).pack(anchor="w", padx=12, pady=(10, 2))
        ctk.CTkLabel(frame_wh_info, text="Disparos assíncronos não-bloqueantes para eventos: 'pedido.criado', 'pedido.realizado' e 'estoque.baixo'.", font=("Arial", 11), text_color=COR_TEXTO_SUAVE).pack(anchor="w", padx=12, pady=(0, 10))

        tabela_webhooks = ttk.Treeview(tab_sub_webhooks, columns=("id", "nome", "url", "eventos", "status", "criado_em"), show="headings", height=8)
        tabela_webhooks.heading("id", text="ID")
        tabela_webhooks.heading("nome", text="Nome")
        tabela_webhooks.heading("url", text="URL do Endpoint")
        tabela_webhooks.heading("eventos", text="Eventos")
        tabela_webhooks.heading("status", text="Status")
        tabela_webhooks.heading("criado_em", text="Criado Em")

        tabela_webhooks.column("id", width=40, anchor="center")
        tabela_webhooks.column("nome", width=160, anchor="w")
        tabela_webhooks.column("url", width=250, anchor="w")
        tabela_webhooks.column("eventos", width=200, anchor="w")
        tabela_webhooks.column("status", width=90, anchor="center")
        tabela_webhooks.column("criado_em", width=130, anchor="center")
        tabela_webhooks.pack(fill="both", expand=True, padx=15, pady=10)

        def carregar_webhooks():
            tabela_webhooks.delete(*tabela_webhooks.get_children())
            webhooks = listar_webhooks(apenas_ativos=False)
            for w in webhooks:
                tabela_webhooks.insert("", "end", values=(
                    w.id, w.nome, w.url, w.eventos,
                    "🟢 Ativo" if w.ativo else "🔴 Inativo",
                    w.criado_em.strftime("%d/%m/%Y %H:%M") if w.criado_em else ""
                ))

        def popup_novo_webhook():
            dlg = ctk.CTkToplevel(janela)
            dlg.title("Cadastrar Novo Webhook")
            dlg.geometry("480x460")
            dlg.transient(janela)
            dlg.after(150, dlg.grab_set)

            ctk.CTkLabel(dlg, text="Novo Webhook de Notificação", font=("Arial", 16, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 8))
            
            campo_nome_wh = ctk.CTkEntry(dlg, placeholder_text="Nome descritivo (ex: Alerta Fazenda 3D / ERP)", width=380, height=36)
            campo_nome_wh.pack(pady=6)

            campo_url_wh = ctk.CTkEntry(dlg, placeholder_text="URL de destino (ex: https://meu-erp.com/webhook)", width=380, height=36)
            campo_url_wh.pack(pady=6)

            ctk.CTkLabel(dlg, text="Eventos a assinar:", font=("Arial", 12, "bold")).pack(anchor="w", padx=50, pady=(6, 2))
            check_criado_var = ctk.IntVar(value=1)
            check_realizado_var = ctk.IntVar(value=1)
            check_estoque_var = ctk.IntVar(value=1)
            check_critico_var = ctk.IntVar(value=1)

            frame_checks = ctk.CTkFrame(dlg, fg_color="transparent")
            frame_checks.pack(fill="x", padx=50, pady=2)
            ctk.CTkCheckBox(frame_checks, text="pedido.criado (Nova requisição)", variable=check_criado_var).pack(anchor="w", pady=2)
            ctk.CTkCheckBox(frame_checks, text="pedido.realizado (Fulfillment / Entrega)", variable=check_realizado_var).pack(anchor="w", pady=2)
            ctk.CTkCheckBox(frame_checks, text="estoque.baixo (Alerta de saldo mínimo)", variable=check_estoque_var).pack(anchor="w", pady=2)
            ctk.CTkCheckBox(frame_checks, text="filamento.critico (Alerta de runout crítico)", variable=check_critico_var).pack(anchor="w", pady=2)

            campo_secret_wh = ctk.CTkEntry(dlg, placeholder_text="Secret Token para assinatura HMAC (opcional)", width=380, height=36)
            campo_secret_wh.pack(pady=8)

            def salvar_webhook():
                nome_wh = campo_nome_wh.get().strip()
                url_wh = campo_url_wh.get().strip()
                secret_wh = campo_secret_wh.get().strip()

                if not nome_wh or not url_wh:
                    return messagebox.showwarning("Aviso", "Informe o nome e a URL do webhook.", parent=dlg)

                if not (url_wh.startswith("http://") or url_wh.startswith("https://")):
                    return messagebox.showerror("Erro", "A URL deve iniciar com http:// ou https://", parent=dlg)

                evs = []
                if check_criado_var.get():
                    evs.append("pedido.criado")
                if check_realizado_var.get():
                    evs.append("pedido.realizado")
                if check_estoque_var.get():
                    evs.append("estoque.baixo")
                if check_critico_var.get():
                    evs.append("filamento.critico")

                if not evs:
                    return messagebox.showwarning("Aviso", "Selecione pelo menos um evento a ser assinado.", parent=dlg)

                try:
                    criar_webhook(
                        nome=nome_wh,
                        url=url_wh,
                        eventos=evs,
                        secret_token=secret_wh if secret_wh else None,
                        criado_por=usuario_atual
                    )
                    dlg.destroy()
                    carregar_webhooks()
                    messagebox.showinfo("Sucesso", f"Webhook '{nome_wh}' cadastrado com sucesso!")
                except Exception as exc:
                    messagebox.showerror("Erro", f"Falha ao salvar webhook:\n{exc}", parent=dlg)

            ctk.CTkButton(dlg, text="Salvar Webhook", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, command=salvar_webhook).pack(pady=15)

        def testar_ping_webhook():
            sel = tabela_webhooks.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um webhook na lista para testar o envio de ping.")
            w_id = int(tabela_webhooks.item(sel[0], "values")[0])
            with get_db() as db:
                wh = db.execute(select(Webhook).where(Webhook.id == w_id)).scalar_one_or_none()
                if not wh:
                    return messagebox.showerror("Erro", "Webhook não encontrado.")
                url_wh = wh.url
                secret_wh = wh.secret_token

            sucesso, code, msg = enviar_webhook_sincrono(
                url=url_wh,
                evento="teste.ping",
                dados={"mensagem": "Ping de teste originado do Painel Desktop", "timestamp": datetime.now().isoformat()},
                secret_token=secret_wh,
                timeout=5.0
            )
            if sucesso:
                messagebox.showinfo("Teste de Ping Bem-Sucedido!", f"Conexão com o endpoint realizada com sucesso!\n\nStatus HTTP: {code}\nResposta: {msg}")
            else:
                messagebox.showerror("Falha no Teste de Ping", f"O servidor de destino não respondeu adequadamente.\n\nStatus HTTP: {code}\nDetalhes: {msg}")

        def toggle_webhook():
            sel = tabela_webhooks.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um webhook na lista.")
            w_id = int(tabela_webhooks.item(sel[0], "values")[0])
            alternar_status_webhook(w_id, operador=usuario_atual)
            carregar_webhooks()

        def del_webhook():
            sel = tabela_webhooks.selection()
            if not sel:
                return messagebox.showwarning("Aviso", "Selecione um webhook para excluir.")
            w_id = int(tabela_webhooks.item(sel[0], "values")[0])
            if not messagebox.askyesno("Confirmar", f"Deseja excluir permanentemente o Webhook #{w_id}?"):
                return
            excluir_webhook(w_id, operador=usuario_atual)
            carregar_webhooks()

        frame_acoes_wh = ctk.CTkFrame(tab_sub_webhooks, fg_color="transparent")
        frame_acoes_wh.pack(fill="x", padx=15, pady=(0, 10))
        ctk.CTkButton(frame_acoes_wh, text="➕ Novo Webhook", font=("Arial", 12, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=34, command=popup_novo_webhook).pack(side="left", padx=5)
        ctk.CTkButton(frame_acoes_wh, text="⚡ Testar Ping", font=("Arial", 12, "bold"), fg_color=COR_DESTAQUE, hover_color=COR_DESTAQUE_HOVER, height=34, command=testar_ping_webhook).pack(side="left", padx=5)
        ctk.CTkButton(frame_acoes_wh, text="Alternar Ativo / Inativo", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=34, command=toggle_webhook).pack(side="left", padx=5)
        ctk.CTkButton(frame_acoes_wh, text="🗑️ Excluir Webhook", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, height=34, command=del_webhook).pack(side="left", padx=5)
        carregar_webhooks()

    # --- ABA 5: AUDITORIA (CARREGAMENTO ASSÍNCRONO LAZY) ---
    carregar_auditoria_async = None
    if is_master:
        tab_audit = abas.add("Auditoria")
        tabela_audit = ttk.Treeview(tab_audit, columns=("data", "usuario", "origem", "acao"), show="headings")
        tabela_audit.heading("data", text="Data/Hora")
        tabela_audit.heading("usuario", text="Usuário")
        tabela_audit.heading("origem", text="Origem")
        tabela_audit.heading("acao", text="Ação Executada")

        tabela_audit.column("data", width=140, anchor="center")
        tabela_audit.column("usuario", width=120, anchor="w")
        tabela_audit.column("origem", width=90, anchor="center")
        tabela_audit.column("acao", width=550, anchor="w")
        tabela_audit.pack(fill="both", expand=True, padx=10, pady=10)

        def carregar_auditoria_async():
            def _worker():
                linhas = []
                try:
                    with get_db() as db:
                        logs_db = db.execute(select(Auditoria).order_by(Auditoria.id.desc()).limit(300)).scalars().all()
                        linhas = [
                            (
                                l.data_hora.strftime("%d/%m/%Y %H:%M:%S") if l.data_hora else "",
                                l.usuario,
                                l.origem,
                                l.acao,
                            )
                            for l in logs_db
                        ]
                except Exception as exc:
                    log.warning("Falha ao carregar auditoria em background: %s", exc)

                def _popular():
                    if not tabela_audit.winfo_exists():
                        return
                    tabela_audit.delete(*tabela_audit.get_children())
                    for row in linhas:
                        tabela_audit.insert("", "end", values=row)

                try:
                    janela.after(0, _popular)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True, name="LoadAuditWorker").start()

    # --- ABA 5.5: IMPRESSORAS & CHECKLISTS ---
    tab_frota = abas.add("Impressoras & Checklists")
    frame_frota_topo = ctk.CTkFrame(tab_frota, fg_color="transparent")
    frame_frota_topo.pack(fill="x", padx=12, pady=(8, 4))

    campo_imp_cod = ctk.CTkEntry(frame_frota_topo, placeholder_text="Código (ex: IMP-FDM-04)", width=155, height=32)
    campo_imp_cod.pack(side="left", padx=4)
    campo_imp_nome = ctk.CTkEntry(frame_frota_topo, placeholder_text="Nome (ex: Bambu Lab P1S #04)", width=220, height=32)
    campo_imp_nome.pack(side="left", padx=4)
    imp_tec_var = ctk.StringVar(value="FDM")
    ctk.CTkOptionMenu(frame_frota_topo, values=["FDM", "SLA"], variable=imp_tec_var, width=85, height=32).pack(side="left", padx=4)

    with get_db() as db:
        setores_frota = db.execute(select(Setor).where(Setor.ativo == True).order_by(Setor.nome)).scalars().all()
        mapa_setores_frota = {s.nome: s.id for s in setores_frota}
    nomes_setores_frota = list(mapa_setores_frota.keys()) or ["Fazenda FDM (Impressão)"]
    imp_setor_var = ctk.StringVar(value=nomes_setores_frota[0])
    ctk.CTkOptionMenu(frame_frota_topo, values=nomes_setores_frota, variable=imp_setor_var, width=210, height=32).pack(side="left", padx=4)

    frame_frota_hdr = ctk.CTkFrame(tab_frota, fg_color="transparent")
    frame_frota_hdr.pack(fill="x", padx=16, pady=(6, 2))
    ctk.CTkLabel(frame_frota_hdr, text="🖨️ Frota de Impressoras 3D", font=("Arial", 13, "bold"), text_color=COR_DESTAQUE).pack(side="left")
    lbl_cota_frota = ctk.CTkLabel(
        frame_frota_hdr,
        text="Carregando cota do plano...",
        font=("Arial", 11, "bold"),
        text_color=COR_PRIMARIA,
    )
    lbl_cota_frota.pack(side="right")

    col_imps = ("id", "codigo", "nome", "tec", "status", "filamento", "ativo")
    tabela_imps = ttk.Treeview(tab_frota, columns=col_imps, show="headings", height=5)
    tabela_imps.heading("id", text="ID")
    tabela_imps.heading("codigo", text="Código")
    tabela_imps.heading("nome", text="Impressora")
    tabela_imps.heading("tec", text="Tec.")
    tabela_imps.heading("status", text="Status Operacional")
    tabela_imps.heading("filamento", text="Nível Filamento")
    tabela_imps.heading("ativo", text="Ativa")
    tabela_imps.column("id", width=40, anchor="center")
    tabela_imps.column("codigo", width=110, anchor="center")
    tabela_imps.column("nome", width=230, anchor="w")
    tabela_imps.column("tec", width=55, anchor="center")
    tabela_imps.column("status", width=130, anchor="center")
    tabela_imps.column("filamento", width=130, anchor="center")
    tabela_imps.column("ativo", width=70, anchor="center")
    tabela_imps.pack(fill="x", padx=14, pady=4)

    frame_chk_hdr = ctk.CTkFrame(tab_frota, fg_color="transparent")
    frame_chk_hdr.pack(fill="x", padx=16, pady=(8, 2))
    ctk.CTkLabel(frame_chk_hdr, text="🔧 Últimos Checklists Operacionais", font=("Arial", 13, "bold"), text_color=COR_DESTAQUE).pack(side="left")
    filtro_chk_imp_var = ctk.StringVar(value="Todas as Impressoras")
    menu_chk_imp = ctk.CTkOptionMenu(
        frame_chk_hdr,
        values=["Todas as Impressoras"],
        variable=filtro_chk_imp_var,
        width=240,
        height=28,
        command=lambda _v: carregar_frota_e_checklists(),
    )
    menu_chk_imp.pack(side="right")

    col_chks = ("id", "data", "impressora", "operador", "momento", "filamento", "checks", "veredicto")
    tabela_chks = ttk.Treeview(tab_frota, columns=col_chks, show="headings", height=7)
    tabela_chks.heading("id", text="ID")
    tabela_chks.heading("data", text="Data/Hora")
    tabela_chks.heading("impressora", text="Impressora")
    tabela_chks.heading("operador", text="Operador")
    tabela_chks.heading("momento", text="Momento")
    tabela_chks.heading("filamento", text="Filamento")
    tabela_chks.heading("checks", text="Temp / Niv / Ext")
    tabela_chks.heading("veredicto", text="Veredicto")
    tabela_chks.column("id", width=40, anchor="center")
    tabela_chks.column("data", width=120, anchor="center")
    tabela_chks.column("impressora", width=165, anchor="w")
    tabela_chks.column("operador", width=115, anchor="w")
    tabela_chks.column("momento", width=105, anchor="center")
    tabela_chks.column("filamento", width=100, anchor="center")
    tabela_chks.column("checks", width=110, anchor="center")
    tabela_chks.column("veredicto", width=110, anchor="center")
    tabela_chks.pack(fill="both", expand=True, padx=14, pady=(4, 10))

    def carregar_frota_e_checklists():
        mapa_st = {
            "disponivel": "🟢 Disponível",
            "imprimindo": "🔵 Imprimindo",
            "alerta": "🟡 Alerta",
            "manutencao": "🔴 Manutenção",
            "offline": "⚫ Offline"
        }
        mapa_fil = {
            "suficiente": "🟢 Suficiente",
            "acabando": "🟡 Acabando",
            "sem_filamento": "🔴 Sem Filamento"
        }
        mapa_ver = {
            "aprovada": "✅ Aprovada",
            "atencao": "⚠️ Atenção",
            "reprovada": "🛑 Reprovada"
        }
        filtro_sel = filtro_chk_imp_var.get()

        def _worker():
            linhas_imps = []
            linhas_chks = []
            opcoes_imp_chk = ["Todas as Impressoras"]
            texto_cota = ""
            cor_cota = COR_PRIMARIA
            try:
                lic_cota = obter_status_licenca()
                lim_cota = obter_limite_impressoras(lic_cota)
                plano_cota = str(lic_cota.get("plano") or "TRIAL").upper()

                with get_db() as db:
                    imps = db.execute(select(Impressora).order_by(Impressora.codigo)).scalars().all()
                    qtd_ativas = contar_impressoras_ativas(db)
                    imp_nomes = {i.id: f"{i.nome} ({i.codigo})" for i in imps}
                    mapa_rotulo_id = {}
                    for i in imps:
                        rotulo = f"[{i.codigo}] {i.nome}"
                        opcoes_imp_chk.append(rotulo)
                        mapa_rotulo_id[rotulo] = i.id
                        linhas_imps.append((
                            i.id, i.codigo, i.nome, i.tecnologia,
                            mapa_st.get(i.status_operacional, i.status_operacional),
                            mapa_fil.get(i.nivel_filamento_status, i.nivel_filamento_status),
                            "🟢 Sim" if i.ativo else "🔴 Não"
                        ))
                    stmt_chks = select(ChecklistMaquina).order_by(ChecklistMaquina.id.desc()).limit(100)
                    if filtro_sel in mapa_rotulo_id:
                        stmt_chks = (
                            select(ChecklistMaquina)
                            .where(ChecklistMaquina.impressora_id == mapa_rotulo_id[filtro_sel])
                            .order_by(ChecklistMaquina.id.desc())
                            .limit(100)
                        )
                    chks = db.execute(stmt_chks).scalars().all()
                    for c in chks:
                        resumo_ok = f"{'✓' if c.temperatura_ok else '✗'} / {'✓' if c.nivelamento_ok else '✗'} / {'✓' if c.extrusora_bico_ok else '✗'}"
                        linhas_chks.append((
                            c.id,
                            c.criado_em.strftime("%d/%m/%Y %H:%M") if c.criado_em else "",
                            imp_nomes.get(c.impressora_id, f"ID {c.impressora_id}"),
                            c.operador,
                            c.momento,
                            mapa_fil.get(c.nivel_filamento, c.nivel_filamento),
                            resumo_ok,
                            mapa_ver.get(c.estado_geral, c.estado_geral)
                        ))

                if lim_cota is None:
                    texto_cota = f"Plano {plano_cota}: {qtd_ativas} impressora(s) ativa(s) (Ilimitado)"
                else:
                    texto_cota = f"Plano {plano_cota}: {qtd_ativas} / {lim_cota} impressoras ativas"
                    if qtd_ativas >= lim_cota:
                        cor_cota = COR_PERIGO
            except Exception as exc:
                log.warning("Falha ao carregar frota/checklists em background: %s", exc)

            def _popular():
                if not tabela_imps.winfo_exists() or not tabela_chks.winfo_exists():
                    return
                tabela_imps.delete(*tabela_imps.get_children())
                tabela_chks.delete(*tabela_chks.get_children())
                for r in linhas_imps:
                    tabela_imps.insert("", "end", values=r)
                for r in linhas_chks:
                    tabela_chks.insert("", "end", values=r)
                if menu_chk_imp.winfo_exists():
                    menu_chk_imp.configure(values=opcoes_imp_chk)
                    if filtro_chk_imp_var.get() not in opcoes_imp_chk:
                        filtro_chk_imp_var.set("Todas as Impressoras")
                if lbl_cota_frota.winfo_exists() and texto_cota:
                    lbl_cota_frota.configure(text=texto_cota, text_color=cor_cota)

            try:
                janela.after(0, _popular)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="LoadFrotaWorker").start()

    def cadastrar_impressora_desktop():
        cod = campo_imp_cod.get().strip().upper()
        nom = campo_imp_nome.get().strip()
        tec = imp_tec_var.get()
        sid = mapa_setores_frota.get(imp_setor_var.get())
        if not cod or not nom:
            return messagebox.showwarning("Aviso", "Informe código e nome da impressora.")
        try:
            with get_db() as db:
                if db.execute(select(Impressora).where(Impressora.codigo == cod)).scalar_one_or_none():
                    return messagebox.showerror("Erro", f"Já existe uma impressora com código '{cod}'.")
                db.add(Impressora(
                    codigo=cod, nome=nom, tecnologia=tec, setor_id=sid,
                    status_operacional="disponivel", nivel_filamento_status="suficiente", ativo=True
                ))
        except LimitePlanoExcedidoError as exc:
            return messagebox.showwarning("Limite do Plano Atingido", str(exc))
        registrar_auditoria(usuario_atual, f"Cadastrou impressora [{cod}] {nom} ({tec})")
        notificar_evento_realtime("frota_atualizada", {"codigo": cod, "nome": nom})
        campo_imp_cod.delete(0, "end")
        campo_imp_nome.delete(0, "end")
        carregar_frota_e_checklists()
        messagebox.showinfo("Sucesso", f"Impressora {nom} cadastrada!")

    def alternar_impressora_desktop():
        sel = tabela_imps.selection()
        if not sel:
            return messagebox.showwarning("Aviso", "Selecione uma impressora na tabela.")
        imp_id = int(tabela_imps.item(sel[0], "values")[0])
        novo_st = None
        try:
            with get_db() as db:
                imp = db.execute(select(Impressora).where(Impressora.id == imp_id)).scalar_one_or_none()
                if not imp:
                    return
                imp.ativo = not imp.ativo
                novo_st = "ativa" if imp.ativo else "inativa"
        except LimitePlanoExcedidoError as exc:
            return messagebox.showwarning("Limite do Plano Atingido", str(exc))
        if novo_st:
            registrar_auditoria(usuario_atual, f"Alterou status da impressora #{imp_id} para {novo_st}")
            notificar_evento_realtime("frota_atualizada", {"impressora_id": imp_id, "status": novo_st})
        carregar_frota_e_checklists()

    def remover_impressora_desktop():
        sel = tabela_imps.selection()
        if not sel:
            return messagebox.showwarning("Aviso", "Selecione uma impressora na tabela para remover.")
        vals = tabela_imps.item(sel[0], "values")
        imp_id = int(vals[0])
        imp_cod = str(vals[1])
        imp_nome = str(vals[2])
        if not messagebox.askyesno(
            "Confirmar Remoção de Impressora",
            f"Deseja remover permanentemente a impressora abaixo?\n\n"
            f"Código: {imp_cod}\n"
            f"Nome: {imp_nome}\n\n"
            f"ATENÇÃO: Esta ação não poderá ser desfeita e removerá também os checklists vinculados a esta máquina, "
            f"liberando a vaga na cota do seu plano.",
            icon="warning",
        ):
            return
        try:
            res_rem = remover_impressora(imp_id, operador=usuario_atual, origem="DESKTOP")
        except Exception as exc:
            return messagebox.showerror("Erro ao Remover Impressora", f"Não foi possível remover a impressora:\n{exc}")
        notificar_evento_realtime("frota_atualizada", {"impressora_id": imp_id, "acao": "removida", "codigo": imp_cod})
        filtro_chk_imp_var.set("Todas as Impressoras")
        carregar_frota_e_checklists()
        messagebox.showinfo(
            "Impressora Removida",
            f"Impressora [{res_rem['codigo']}] {res_rem['nome']} removida com sucesso!\n"
            f"Impressoras ativas restantes: {res_rem['total_ativas']}.",
        )

    ctk.CTkButton(frame_frota_topo, text="➕ Cadastrar", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, width=96, height=32, command=cadastrar_impressora_desktop).pack(side="left", padx=3)
    ctk.CTkButton(frame_frota_topo, text="Ativar/Desativar", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, width=108, height=32, command=alternar_impressora_desktop).pack(side="left", padx=3)
    ctk.CTkButton(frame_frota_topo, text="🗑️ Remover Impressora", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, text_color="#FFFFFF", width=148, height=32, command=remover_impressora_desktop).pack(side="left", padx=3)
    ctk.CTkButton(frame_frota_topo, text="🔄", width=34, height=32, command=carregar_frota_e_checklists).pack(side="right", padx=3)

    # --- ABA 6: INTELIGÊNCIA ARTIFICIAL (GEMINI) — RESTRITA A MASTER ---
    carregar_historico_padroes = None
    if is_master:
        tab_ia_admin = abas.add("Inteligência Artificial (Gemini)")
        frame_ia_topo = ctk.CTkFrame(tab_ia_admin, fg_color="transparent")
        frame_ia_topo.pack(fill="x", padx=20, pady=(8, 4))
        ctk.CTkLabel(
            frame_ia_topo,
            text="📊 Captação de Padrões de Pedidos por Turno e Horário (Gemini AI)",
            font=("Arial", 16, "bold"),
            text_color=COR_PRIMARIA,
        ).pack(anchor="w")
        ctk.CTkLabel(
            frame_ia_topo,
            text=f"Modelo ativo: {GEMINI_MODEL} | Detecção de picos horários, trocas de turno e consumo recorrente",
            font=("Arial", 11),
            text_color=COR_TEXTO_SUAVE,
        ).pack(anchor="w", pady=(2, 2))

        # Barra de configuração da chave Gemini
        frame_chave = ctk.CTkFrame(tab_ia_admin)
        frame_chave.pack(fill="x", padx=20, pady=(4, 6))
        ctk.CTkLabel(frame_chave, text="GEMINI_API_KEY:", font=("Arial", 12, "bold")).pack(side="left", padx=(12, 6), pady=8)

        campo_chave = ctk.CTkEntry(frame_chave, width=380, height=34, show="*")
        campo_chave.pack(side="left", padx=6, pady=8)
        chave_atual = gemini_service.obter_chave_gemini()
        if chave_atual:
            campo_chave.insert(0, chave_atual)

        def salvar_chave():
            nova_chave = campo_chave.get().strip()
            gemini_service.salvar_chave_gemini(nova_chave)
            registrar_auditoria(usuario_atual, "Atualizou chave da API Gemini")
            messagebox.showinfo("Sucesso", "Chave do Gemini salva com sucesso!")

        def testar_conexao():
            chave = campo_chave.get().strip()
            if not chave:
                return messagebox.showwarning("Aviso", "Informe uma chave de API antes de testar.")
            gemini_service.salvar_chave_gemini(chave)
            try:
                client = gemini_service.get_client()
                if not client:
                    return messagebox.showerror("Erro", "Não foi possível criar o cliente Gemini.")
                resp = client.models.generate_content(model=GEMINI_MODEL, contents="Diga 'OK' para teste de conexao.")
                messagebox.showinfo("Conexão Bem-Sucedida!", f"Comunicação com o Gemini 2.5 Flash realizada com sucesso!\n\nResposta do modelo: {resp.text}")
            except Exception as e:
                messagebox.showerror("Falha na Conexão", f"Erro ao testar a chave no Gemini:\n{e}")

        ctk.CTkButton(frame_chave, text="Salvar Chave", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=34, command=salvar_chave).pack(side="left", padx=5, pady=8)
        ctk.CTkButton(frame_chave, text="⚡ Testar Conexão", fg_color=COR_DESTAQUE, text_color="white", hover_color=COR_DESTAQUE_HOVER, height=34, command=testar_conexao).pack(side="left", padx=5, pady=8)

        # Barra de filtros de Captação de Padrões por Turno e Horário
        with get_db() as db:
            turnos_ia = [t.nome for t in db.execute(select(Turno).where(Turno.ativo == True).order_by(Turno.id)).scalars().all()]
            setores_ia = [s.nome for s in db.execute(select(Setor).where(Setor.ativo == True).order_by(Setor.nome)).scalars().all()]

        opcoes_turnos_ia = ["Todos os Turnos"] + turnos_ia
        opcoes_setores_ia = ["Todos os Setores"] + setores_ia

        frame_filtros_ia = ctk.CTkFrame(tab_ia_admin)
        frame_filtros_ia.pack(fill="x", padx=20, pady=(2, 6))

        ctk.CTkLabel(frame_filtros_ia, text="Turno:", font=("Arial", 12, "bold")).pack(side="left", padx=(12, 4), pady=8)
        turno_ia_var = ctk.StringVar(value="Todos os Turnos")
        ctk.CTkOptionMenu(frame_filtros_ia, values=opcoes_turnos_ia, variable=turno_ia_var, width=190, height=34).pack(side="left", padx=4, pady=8)

        ctk.CTkLabel(frame_filtros_ia, text="Setor:", font=("Arial", 12, "bold")).pack(side="left", padx=(10, 4), pady=8)
        setor_ia_var = ctk.StringVar(value="Todos os Setores")
        ctk.CTkOptionMenu(frame_filtros_ia, values=opcoes_setores_ia, variable=setor_ia_var, width=210, height=34).pack(side="left", padx=4, pady=8)

        # Relatório de Padrões (Turno & Faixa Horária)
        frame_relatorio_ia = ctk.CTkFrame(tab_ia_admin)
        frame_relatorio_ia.pack(fill="both", expand=True, padx=20, pady=(2, 6))

        ctk.CTkLabel(
            frame_relatorio_ia,
            text="Diagnóstico de Padrões por Turno e Faixa Horária",
            font=("Arial", 13, "bold"),
            text_color=COR_PRIMARIA,
        ).pack(anchor="w", padx=12, pady=(6, 2))
        caixa_padroes_ia = ctk.CTkTextbox(frame_relatorio_ia, font=("Segoe UI", 12), wrap="word", height=165)
        caixa_padroes_ia.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        caixa_padroes_ia.insert(
            "end",
            "Selecione um Turno e/ou Setor e clique em '🔍 Analisar Padrões por Turno/Horário' para gerar o relatório de picos horários, trocas de turno e consumo recorrente.\n",
        )

        # Histórico Consolidado por Turno e Faixa Horária (vw_historico_pedidos)
        frame_stats = ctk.CTkFrame(tab_ia_admin)
        frame_stats.pack(fill="both", expand=True, padx=20, pady=(2, 8))
        ctk.CTkLabel(
            frame_stats,
            text="Histórico Recente por Turno e Faixa Horária (vw_historico_pedidos)",
            font=("Arial", 13, "bold"),
            text_color=COR_DESTAQUE,
        ).pack(anchor="w", padx=12, pady=(6, 4))

        tabela_hist = ttk.Treeview(
            frame_stats,
            columns=("data", "faixa", "turno", "setor", "prod", "qtd"),
            show="headings",
            height=6,
        )
        for col, nome, larg, anc in (
            ("data", "Data/Hora", 125, "center"),
            ("faixa", "Faixa Horária", 185, "center"),
            ("turno", "Turno", 130, "center"),
            ("setor", "Setor", 160, "w"),
            ("prod", "Produto", 230, "w"),
            ("qtd", "Qtd", 65, "center"),
        ):
            tabela_hist.heading(col, text=nome)
            tabela_hist.column(col, width=larg, anchor=anc)
        tabela_hist.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        def carregar_historico_padroes():
            t_sel = None if turno_ia_var.get() == "Todos os Turnos" else turno_ia_var.get()
            s_sel = None if setor_ia_var.get() == "Todos os Setores" else setor_ia_var.get()

            def _worker():
                linhas = []
                try:
                    filtros_sql = []
                    params_sql = {}
                    if t_sel:
                        filtros_sql.append("turno = :turno")
                        params_sql["turno"] = t_sel
                    if s_sel:
                        filtros_sql.append("setor = :setor")
                        params_sql["setor"] = s_sel
                    where_sql = ("WHERE " + " AND ".join(filtros_sql)) if filtros_sql else ""
                    with get_db() as db:
                        rows = db.execute(
                            text(f"SELECT data_hora, turno, setor, produto, qtd FROM vw_historico_pedidos {where_sql} ORDER BY data_hora DESC LIMIT 150"),
                            params_sql,
                        ).fetchall()
                        for r in rows:
                            faixa_h = gemini_service.classificar_faixa_horario(r[0])
                            data_fmt = r[0].strftime("%d/%m/%Y %H:%M") if hasattr(r[0], "strftime") else str(r[0])[:16]
                            linhas.append((data_fmt, faixa_h, r[1], r[2], r[3], f"{float(r[4] or 0):g}"))
                except Exception as e:
                    log.warning("Histórico ainda não disponível: %s", e)

                def _popular():
                    if not tabela_hist.winfo_exists():
                        return
                    tabela_hist.delete(*tabela_hist.get_children())
                    for row in linhas:
                        tabela_hist.insert("", "end", values=row)

                try:
                    janela.after(0, _popular)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True, name="LoadHistIAWorker").start()

        def executar_analise_padroes_master():
            t_sel = None if turno_ia_var.get() == "Todos os Turnos" else turno_ia_var.get()
            s_sel = None if setor_ia_var.get() == "Todos os Setores" else setor_ia_var.get()
            carregar_historico_padroes()

            caixa_padroes_ia.delete("1.0", "end")
            caixa_padroes_ia.insert("end", "⏳ Analisando padrões de pedidos por turno e faixa horária...\n")
            btn_analisar_padroes.configure(state="disabled")

            def worker():
                resultado = gemini_service.analisar_padroes_pedidos(setor=s_sel, turno=t_sel)

                def atualizar_ui():
                    if caixa_padroes_ia.winfo_exists():
                        caixa_padroes_ia.delete("1.0", "end")
                        caixa_padroes_ia.insert("end", resultado)
                    if btn_analisar_padroes.winfo_exists():
                        btn_analisar_padroes.configure(state="normal")

                try:
                    janela.after(0, atualizar_ui)
                except Exception:
                    pass

            threading.Thread(target=worker, daemon=True).start()

        btn_analisar_padroes = ctk.CTkButton(
            frame_filtros_ia,
            text="🔍 Analisar Padrões por Turno/Horário",
            font=("Arial", 12, "bold"),
            fg_color=COR_PRIMARIA,
            hover_color=COR_PRIMARIA_HOVER,
            text_color="#FFFFFF",
            height=34,
            command=executar_analise_padroes_master,
        )
        btn_analisar_padroes.pack(side="left", padx=(10, 4), pady=8)
        ctk.CTkButton(
            frame_filtros_ia,
            text="🔄",
            width=36,
            height=34,
            fg_color=COR_SUPERFICIE_2,
            text_color=COR_TEXTO,
            hover_color=COR_BORDA,
            command=carregar_historico_padroes,
        ).pack(side="right", padx=(4, 12), pady=8)

    # --- ABA 7: LICENÇA & PLANO SAAS — RESTRITA A MASTER ---
    if is_master:
        tab_licenca = abas.add("🔑 Licença & Plano SaaS")
        lic_tab = obter_status_licenca()
        txt_b_tab, bg_tab, borda_tab, fg_tab, _, _, _, _ = _formatar_resumo_licenca_ui(lic_tab)

        card_status_lic = ctk.CTkFrame(tab_licenca, fg_color=bg_tab, border_color=borda_tab, border_width=2, corner_radius=10)
        card_status_lic.pack(fill="x", padx=20, pady=(14, 10))
        ctk.CTkLabel(card_status_lic, text=txt_b_tab, font=("Arial", 15, "bold"), text_color=fg_tab).pack(anchor="w", padx=16, pady=(12, 4))
        max_imp_tab = f"Até {lic_tab['max_impressoras']} impressoras" if lic_tab.get("max_impressoras") is not None else "Impressoras Ilimitadas"
        ctk.CTkLabel(
            card_status_lic,
            text=(
                f"Cliente: {lic_tab.get('cliente')}  |  Plano: {lic_tab.get('plano_nome')}  |  "
                f"Validade: {lic_tab.get('expira_em_br')} ({lic_tab.get('dias_restantes')} dia(s) restante(s))\n"
                f"Recursos: {max_imp_tab}  •  IA Padrões Turno/Horário: {'Habilitado' if lic_tab.get('ia_padroes') else 'Indisponível no plano'}  •  "
                f"API Externa & Webhooks: {'Habilitado' if lic_tab.get('api_externa') else 'Indisponível no plano'}"
            ),
            font=("Arial", 12),
            text_color=COR_TEXTO_SUAVE,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 12))

        frame_hw_tab = ctk.CTkFrame(tab_licenca)
        frame_hw_tab.pack(fill="x", padx=20, pady=6)
        ctk.CTkLabel(frame_hw_tab, text="Identificador do Servidor (Machine ID Offline):", font=("Arial", 13, "bold"), text_color=COR_PRIMARIA).pack(anchor="w", padx=14, pady=(10, 4))
        row_hw_tab = ctk.CTkFrame(frame_hw_tab, fg_color="transparent")
        row_hw_tab.pack(fill="x", padx=14, pady=(0, 12))
        ent_hw_tab = ctk.CTkEntry(row_hw_tab, font=("Consolas", 13, "bold"), height=36)
        ent_hw_tab.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ent_hw_tab.insert(0, lic_tab.get("machine_id") or obter_machine_id())
        ent_hw_tab.configure(state="readonly")

        def copiar_hw_tab():
            hw_val = lic_tab.get("machine_id") or obter_machine_id()
            janela.clipboard_clear()
            janela.clipboard_append(hw_val)
            janela.update()
            messagebox.showinfo("Copiado", f"Machine ID '{hw_val}' copiado para a área de transferência!")

        ctk.CTkButton(row_hw_tab, text="📋 Copiar Machine ID", width=160, height=36, fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, command=copiar_hw_tab).pack(side="right")

        frame_ativ_tab = ctk.CTkFrame(tab_licenca)
        frame_ativ_tab.pack(fill="both", expand=True, padx=20, pady=(6, 14))
        ctk.CTkLabel(frame_ativ_tab, text="Ativar ou Renovar Chave de Licença Offline (Ed25519):", font=("Arial", 13, "bold"), text_color=COR_DESTAQUE).pack(anchor="w", padx=14, pady=(10, 4))
        txt_chave_tab = ctk.CTkTextbox(frame_ativ_tab, font=("Consolas", 11), height=110, wrap="word")
        txt_chave_tab.pack(fill="x", padx=14, pady=(0, 10))

        def ativar_chave_aba():
            chave_val = txt_chave_tab.get("1.0", "end").strip()
            if not chave_val:
                return messagebox.showwarning("Aviso", "Cole a chave '3DFARM.<payload>.<assinatura>' antes de ativar.")
            try:
                novo_st = ativar_licenca(chave_val, operador=usuario_atual, origem="DESKTOP")
                messagebox.showinfo(
                    "Licença Ativada!",
                    f"Plano {novo_st['plano_nome']} ativado para {novo_st['cliente']}!\n"
                    f"Validade: {novo_st['expira_em_br']}.",
                )
                tela_admin_painel(usuario_atual, is_master, papel_atual)
            except ValueError as exc:
                messagebox.showerror("Chave Inválida", str(exc))

        ctk.CTkButton(
            frame_ativ_tab,
            text="🔐 Validar e Ativar Licença",
            font=("Arial", 13, "bold"),
            fg_color=COR_DESTAQUE,
            hover_color=COR_DESTAQUE_HOVER,
            text_color="#FFFFFF",
            height=40,
            command=ativar_chave_aba,
        ).pack(anchor="w", padx=14, pady=(0, 14))

    # Carregamento lazy assíncrono das abas pesadas somente quando selecionadas
    abas_carregadas = set()

    def _ao_trocar_aba_admin():
        aba_atual = abas.get()
        if aba_atual in abas_carregadas:
            return
        abas_carregadas.add(aba_atual)
        if aba_atual == "Auditoria" and callable(carregar_auditoria_async):
            carregar_auditoria_async()
        elif aba_atual == "Impressoras & Checklists":
            carregar_frota_e_checklists()
        elif aba_atual == "Inteligência Artificial (Gemini)" and callable(carregar_historico_padroes):
            carregar_historico_padroes()

    abas.configure(command=_ao_trocar_aba_admin)
    adicionar_rodape_marca_dagua(janela)


# =====================================================================
# TELA 4: PAINEL DE CONFERÊNCIA KANBAN
# =====================================================================
def buscar_produtos(termo, limite=50):
    with get_db() as db:
        query = select(Produto).where(Produto.ativo == True)
        produtos = db.execute(query).scalars().all()

    termo_limpo = sem_acento(termo)
    achados = []
    for p in produtos:
        if p.codigo_interno == termo or p.codigo_fornecedor == termo:
            return [(p.descricao, p.codigo_interno, p.id)]
        texto = sem_acento(f"{p.descricao} {p.codigo_interno} {p.codigo_fornecedor or ''}")
        if all(w in texto for w in termo_limpo.split()):
            achados.append((p.descricao, p.codigo_interno, p.id))
    return achados[:limite]


def tela_conferencia(nome_operador, turno, data_turno):
    bloqueado_rev, lic_rev = deve_bloquear_ui_revogada()
    if bloqueado_rev:
        tela_licenca_revogada(lic_rev)
        return
    limpar_tela()
    janela.geometry("1260x800")
    janela.minsize(1000, 640)
    janela.title("Central de Separação de Insumos 3D (Kanban)")
    janela.update_idletasks()

    janela.bind("<F11>", lambda e: janela.attributes("-fullscreen", not janela.attributes("-fullscreen")))
    janela.bind("<Escape>", lambda e: janela.attributes("-fullscreen", False))

    with get_db() as db:
        setores = [s.nome for s in db.execute(select(Setor).where(Setor.ativo == True).order_by(Setor.nome)).scalars().all()]
    if not setores:
        setores = ["Fazenda FDM (Impressão)", "Laboratório Resina (SLA/DLP)", "Pós-Processamento e Acabamento"]

    estado_tela = {
        "ativa": True,
        "sse_conectado": False,
        "sse_resp": None,
        "reload_agendado": False,
    }

    janela.grid_rowconfigure(0, weight=0)  # cabeçalho
    janela.grid_rowconfigure(1, weight=0)  # banner alertas
    janela.grid_rowconfigure(2, weight=1)  # kanban
    janela.grid_rowconfigure(3, weight=0)  # rodapé marca d'água
    janela.grid_columnconfigure(0, weight=1)
    janela.grid_columnconfigure(1, weight=1)
    janela.grid_columnconfigure(2, weight=1)
    adicionar_rodape_marca_dagua(janela, use_grid=True, row=3, columnspan=3)

    # ------------------------------------------------------------------
    # BANNER DE ALERTAS DE ESTOQUE CRÍTICO / BAIXO
    # ------------------------------------------------------------------
    banner_frame = ctk.CTkFrame(janela, fg_color=COR_PERIGO, corner_radius=0, height=36)
    banner_frame.grid(row=1, column=0, columnspan=3, sticky="ew", padx=0, pady=0)
    banner_label = ctk.CTkLabel(banner_frame, text="", font=("Arial", 12, "bold"), text_color="#FFFFFF")
    banner_label.pack(side="left", padx=16, pady=6)
    banner_frame.grid_remove()  # Escondido por padrão

    def atualizar_banner_alertas():
        """Verifica produtos com estoque crítico ou abaixo do mínimo e exibe o banner."""
        try:
            with get_db() as db:
                criticos = db.execute(
                    select(Produto)
                    .where(Produto.ativo == True, Produto.estoque_atual <= Produto.estoque_critico, Produto.estoque_critico > 0)
                ).scalars().all()
                baixos = db.execute(
                    select(Produto)
                    .where(
                        Produto.ativo == True,
                        Produto.estoque_atual <= Produto.estoque_minimo,
                        Produto.estoque_minimo > 0,
                        Produto.estoque_atual > Produto.estoque_critico
                    )
                ).scalars().all()

            if criticos:
                nomes_crit = ", ".join(f"{p.descricao[:30]} ({float(p.estoque_atual or 0):g} {p.unidade_medida})" for p in criticos[:3])
                txt = f"🚨 FILAMENTO CRÍTICO: {nomes_crit}"
                if len(criticos) > 3:
                    txt += f"  +{len(criticos)-3} outros"
                banner_label.configure(text=txt, text_color="#FFFFFF")
                banner_frame.configure(fg_color=COR_PERIGO)
                banner_frame.grid()
            elif baixos:
                nomes_baixo = ", ".join(f"{p.descricao[:30]}" for p in baixos[:3])
                txt = f"⚠️ Estoque Abaixo do Mínimo: {nomes_baixo}"
                if len(baixos) > 3:
                    txt += f"  +{len(baixos)-3} outros"
                banner_label.configure(text=txt, text_color="#FFFFFF")
                banner_frame.configure(fg_color=COR_DESTAQUE)
                banner_frame.grid()
            else:
                banner_frame.grid_remove()
        except Exception:
            pass
        atualizar_indicador_frota()

    def atualizar_indicador_frota():
        """Atualiza o indicador compacto de saúde da frota de impressoras no cabeçalho do Kanban."""
        try:
            with get_db() as db:
                imps = db.execute(select(Impressora).where(Impressora.ativo == True)).scalars().all()
            qtd_ok = sum(1 for i in imps if i.status_operacional in ("disponivel", "imprimindo"))
            qtd_alerta = sum(1 for i in imps if i.status_operacional == "alerta")
            qtd_manut = sum(1 for i in imps if i.status_operacional in ("manutencao", "offline"))
            if "lbl_frota_status" in estado_tela and estado_tela["lbl_frota_status"].winfo_exists():
                cor_txt = COR_PERIGO if qtd_manut > 0 else (COR_DESTAQUE if qtd_alerta > 0 else COR_PRIMARIA)
                estado_tela["lbl_frota_status"].configure(
                    text=f"🖨️ Frota: {qtd_ok} OK • {qtd_alerta} Alerta • {qtd_manut} Manutenção",
                    text_color=cor_txt
                )
        except Exception:
            pass

    # -------------------------------------------------------------
    # REGRA CRÍTICA: BAIXA DE ESTOQUE ATÔMICA AO REALIZAR PEDIDO
    # -------------------------------------------------------------
    def marcar_pedido_como_realizado(pedido_id):
        alertas_criticos = []
        alertas_minimo = []
        equipamento_ped = None
        with get_db() as db:
            query_ped = select(Pedido).where(Pedido.id == pedido_id)
            if not DATABASE_URL.startswith("sqlite"):
                query_ped = query_ped.with_for_update()
            ped = db.execute(query_ped).scalar_one_or_none()
            if not ped:
                return messagebox.showerror("Erro", "Pedido não encontrado.")
            if ped.status == "realizado":
                return

            ped.status = "realizado"
            ped.entregue_em = datetime.now()
            equipamento_ped = ped.equipamento
            if not ped.operador_separacao:
                ped.operador_separacao = nome_operador

            for item in ped.itens:
                if item.produto_id:
                    try:
                        mov, saldo_post = movimentar_estoque(
                            db=db,
                            produto_id=item.produto_id,
                            tipo="SAIDA",
                            quantidade=float(item.qtd),
                            operador=nome_operador,
                            motivo=f"Baixa Pedido #{pedido_id} ({ped.setor_nome})",
                            pedido_id=pedido_id
                        )
                        prod = db.execute(select(Produto).where(Produto.id == item.produto_id)).scalar_one_or_none()
                        if prod:
                            est_min = float(prod.estoque_minimo or 0)
                            est_crit = float(prod.estoque_critico or 0)
                            if est_crit > 0 and saldo_post <= est_crit:
                                alertas_criticos.append(
                                    f"🚨 {prod.descricao}: saldo CRÍTICO {saldo_post:g} {prod.unidade_medida} (crítico: {est_crit:g})"
                                )
                                disparar_webhook(EVENTO_FILAMENTO_CRITICO, {
                                    "produto_id": prod.id,
                                    "codigo": prod.codigo_interno,
                                    "descricao": prod.descricao,
                                    "material_tipo": prod.material_tipo,
                                    "cor": prod.cor,
                                    "saldo_atual": saldo_post,
                                    "estoque_critico": est_crit,
                                    "unidade_medida": prod.unidade_medida,
                                    "pedido_id": pedido_id,
                                    "equipamento": equipamento_ped
                                })
                            elif est_min > 0 and saldo_post <= est_min:
                                alertas_minimo.append(
                                    f"• {prod.descricao}: saldo {saldo_post:g} {prod.unidade_medida} (mínimo: {est_min:g})"
                                )
                                disparar_webhook(EVENTO_ESTOQUE_BAIXO, {
                                    "produto_id": prod.id,
                                    "codigo": prod.codigo_interno,
                                    "descricao": prod.descricao,
                                    "material_tipo": prod.material_tipo,
                                    "saldo_atual": saldo_post,
                                    "estoque_minimo": est_min,
                                    "unidade_medida": prod.unidade_medida,
                                    "pedido_id": pedido_id,
                                    "equipamento": equipamento_ped
                                })
                    except Exception as exc:
                        log.error("Erro na baixa de estoque do item %s: %s", item.codigo, exc)

        disparar_webhook(EVENTO_PEDIDO_REALIZADO, {
            "pedido_id": pedido_id,
            "equipamento": equipamento_ped,
            "operador": nome_operador,
            "entregue_em": datetime.now().isoformat()
        })
        registrar_auditoria(nome_operador, f"Concluiu e baixou estoque do Pedido #{pedido_id}")
        notificar_evento_realtime("pedido_atualizado", {"pedido_id": pedido_id, "status": "realizado"})
        notificar_evento_realtime("estoque_atualizado", {"pedido_id": pedido_id})
        recarregar_kanban()

        if alertas_criticos or alertas_minimo:
            msg_alertas = ""
            if alertas_criticos:
                msg_alertas += "RISCO IMINENTE DE ESGOTAMENTO (RUNOUT):\n" + "\n".join(alertas_criticos) + "\n\n"
            if alertas_minimo:
                msg_alertas += "Abaixo do estoque mínimo de reposição:\n" + "\n".join(alertas_minimo)
            messagebox.showwarning("Alerta de Estoque — Fazenda 3D!", msg_alertas.strip())

    # ==========================================
    # MODAL: DETALHES COMPLETOS DO PEDIDO
    # ==========================================
    def abrir_detalhes_pedido(pedido_id):
        with get_db() as db:
            p = db.execute(select(Pedido).where(Pedido.id == pedido_id)).scalar_one_or_none()
            if not p:
                return messagebox.showerror("Erro", "Pedido não encontrado!")

            pid = p.id
            pdata = p.criado_em.strftime("%d/%m/%Y %H:%M:%S") if p.criado_em else ""
            pturno = p.turno_nome
            psetor = p.setor_nome
            pequip = p.equipamento
            psol = p.solicitante
            pstatus = p.status
            pop_sep = p.operador_separacao
            pdata_sep = p.separado_em.strftime("%H:%M:%S") if p.separado_em else ""
            pdata_ent = p.entregue_em.strftime("%H:%M:%S") if p.entregue_em else ""
            itens = [(it.codigo, it.produto_descricao, float(it.qtd), it.medida) for it in p.itens]

        dlg = ctk.CTkToplevel(janela)
        dlg.title(f"Pedido #{pid} · {psetor}")
        dlg.geometry("640x540")
        dlg.minsize(560, 480)
        dlg.transient(janela)
        dlg.after(150, dlg.grab_set)

        cor_status = {"pendente": COR_PRIMARIA, "em_separacao": COR_DESTAQUE, "realizado": COR_SUCESSO}.get(pstatus, COR_TEXTO)
        nome_status = {"pendente": "🚨 PENDENTE", "em_separacao": "⏳ EM SEPARAÇÃO", "realizado": "✅ REALIZADO"}.get(pstatus, pstatus.upper())

        header = ctk.CTkFrame(dlg, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(15, 5))
        ctk.CTkLabel(header, text=f"Pedido #{pid} — {psetor}", font=("Arial Black", 18, "bold"), text_color=COR_TEXTO).pack(side="left")
        ctk.CTkLabel(header, text=f" {nome_status} ", font=("Arial", 12, "bold"), text_color="white", fg_color=cor_status, corner_radius=6).pack(side="right")

        meta_frame = ctk.CTkFrame(dlg, fg_color=COR_SUPERFICIE)
        meta_frame.pack(fill="x", padx=20, pady=8)
        info_txt = f"📅 Criado em: {pdata} | {pturno} | Origem: {psol}"
        if pequip:
            info_txt += f"\n🖨️ Equipamento / Impressora: {pequip}"
        if pop_sep:
            info_txt += f"\n👤 Separador: {pop_sep} (Início: {pdata_sep or 'N/A'})"
        if pdata_ent:
            info_txt += f" | Concluído em: {pdata_ent}"
        ctk.CTkLabel(meta_frame, text=info_txt, font=("Arial", 11), text_color=COR_TEXTO_SUAVE, justify="left").pack(anchor="w", padx=12, pady=8)

        ctk.CTkLabel(dlg, text="Itens Solicitados:", font=("Arial", 13, "bold")).pack(anchor="w", padx=20, pady=(6, 2))
        colunas_det = ("cod", "prod", "qtd", "med")
        tabela_det = ttk.Treeview(dlg, columns=colunas_det, show="headings", height=8)
        tabela_det.heading("cod", text="Cód.")
        tabela_det.heading("prod", text="Insumo / Descrição")
        tabela_det.heading("qtd", text="Qtd")
        tabela_det.heading("med", text="Medida")
        tabela_det.column("cod", width=80, anchor="center")
        tabela_det.column("prod", width=300, anchor="w")
        tabela_det.column("qtd", width=70, anchor="center")
        tabela_det.column("med", width=80, anchor="center")
        tabela_det.pack(fill="both", expand=True, padx=20, pady=5)

        total_unid = sum(float(it[2]) for it in itens)
        for it in itens:
            tabela_det.insert("", "end", values=it)

        ctk.CTkLabel(dlg, text=f"Total: {len(itens)} produtos distintos | {total_unid:g} unidades no total", font=("Arial", 12, "bold"), text_color=COR_DESTAQUE).pack(anchor="e", padx=22, pady=(2, 10))

        btn_box = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_box.pack(fill="x", padx=20, pady=(5, 15))

        def avancar_para_separacao():
            with get_db() as db:
                ped = db.execute(select(Pedido).where(Pedido.id == pid)).scalar_one_or_none()
                if ped:
                    ped.status = "em_separacao"
                    ped.operador_separacao = nome_operador
                    ped.separado_em = datetime.now()
            notificar_evento_realtime("pedido_atualizado", {"pedido_id": pid, "status": "em_separacao"})
            dlg.destroy()
            recarregar_kanban()

        def acao_realizar():
            dlg.destroy()
            marcar_pedido_como_realizado(pid)

        def voltar_para_pendente():
            with get_db() as db:
                ped = db.execute(select(Pedido).where(Pedido.id == pid)).scalar_one_or_none()
                if ped:
                    ped.status = "pendente"
                    ped.operador_separacao = None
                    ped.separado_em = None
            notificar_evento_realtime("pedido_atualizado", {"pedido_id": pid, "status": "pendente"})
            dlg.destroy()
            recarregar_kanban()

        def cancelar_pedido():
            if messagebox.askyesno("Confirmar", f"Deseja realmente cancelar o Pedido #{pid}?", parent=dlg):
                with get_db() as db:
                    ped = db.execute(select(Pedido).where(Pedido.id == pid)).scalar_one_or_none()
                    if ped:
                        if ped.status == "realizado":
                            messagebox.showerror(
                                "Permissão Negada",
                                "Pedidos já realizados só podem ser cancelados (estorno) por usuários 'master' ou 'cadastro'.",
                                parent=dlg,
                            )
                            return
                        ped.status = "cancelado"
                registrar_auditoria(nome_operador, f"Cancelou Pedido #{pid}")
                notificar_evento_realtime("pedido_atualizado", {"pedido_id": pid, "status": "cancelado"})
                dlg.destroy()
                recarregar_kanban()

        if pstatus == "pendente":
            ctk.CTkButton(btn_box, text="▶️ Iniciar Separação", font=("Arial", 14, "bold"), fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=38, command=avancar_para_separacao).pack(side="left", padx=5)
            ctk.CTkButton(btn_box, text="Cancelar Pedido", fg_color=COR_PERIGO, hover_color=COR_PERIGO_HOVER, height=38, command=cancelar_pedido).pack(side="right", padx=5)
        elif pstatus == "em_separacao":
            ctk.CTkButton(btn_box, text="✅ Finalizar e Entregar", font=("Arial", 14, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=38, command=acao_realizar).pack(side="left", padx=5)
            ctk.CTkButton(btn_box, text="↩️ Voltar para Pendente", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=38, command=voltar_para_pendente).pack(side="left", padx=5)
            ctk.CTkButton(btn_box, text="Fechar", width=80, height=38, command=dlg.destroy).pack(side="right", padx=5)
        else:
            ctk.CTkButton(btn_box, text="Fechar", width=90, height=38, command=dlg.destroy).pack(side="right", padx=5)

    # ==========================================
    # MODAL: NOVO PEDIDO MANUAL (DESKTOP)
    # ==========================================
    def abrir_novo_pedido():
        popup = ctk.CTkToplevel(janela)
        popup.title("Lançar Novo Pedido Manual")
        popup.geometry("680x580")
        popup.minsize(600, 500)
        popup.transient(janela)
        popup.after(150, popup.grab_set)

        ctk.CTkLabel(popup, text="➕ Novo Pedido de Insumos", font=("Arial Black", 18, "bold"), text_color=COR_DESTAQUE).pack(pady=(15, 10))

        frame_top = ctk.CTkFrame(popup, fg_color="transparent")
        frame_top.pack(fill="x", padx=20, pady=5)
        ctk.CTkLabel(frame_top, text="Setor:", font=("Arial", 13, "bold")).pack(side="left", padx=(0, 8))
        setor_manual_var = ctk.StringVar(value=setores[0] if setores else "Fazenda FDM (Impressão)")
        ctk.CTkOptionMenu(frame_top, values=setores, variable=setor_manual_var, width=220).pack(side="left", padx=(0, 12))
        campo_equip_manual = ctk.CTkEntry(frame_top, placeholder_text="🖨️ Impressora / Estação (opcional)", width=240, height=30)
        campo_equip_manual.pack(side="left", fill="x", expand=True)

        frame_add = ctk.CTkFrame(popup, fg_color=COR_SUPERFICIE)
        frame_add.pack(fill="x", padx=20, pady=10)

        campo_cod = ctk.CTkEntry(frame_add, placeholder_text="Bipe código ou digite nome do insumo", width=220, height=36)
        campo_cod.pack(side="left", padx=10, pady=10)
        campo_qtd_manual = ctk.CTkEntry(frame_add, placeholder_text="Qtd", width=70, height=36)
        campo_qtd_manual.pack(side="left", padx=5, pady=10)
        tipo_med_var = ctk.StringVar(value="G")
        ctk.CTkOptionMenu(frame_add, values=["G", "UN", "L", "KG", "ML", "CX"], variable=tipo_med_var, width=75, height=36).pack(side="left", padx=5, pady=10)

        itens_temporarios = []

        col_m = ("cod", "prod", "qtd", "med")
        tab_m = ttk.Treeview(popup, columns=col_m, show="headings", height=8)
        tab_m.heading("cod", text="Cód.")
        tab_m.heading("prod", text="Produto")
        tab_m.heading("qtd", text="Qtd")
        tab_m.heading("med", text="Medida")
        tab_m.column("cod", width=80, anchor="center")
        tab_m.column("prod", width=320, anchor="w")
        tab_m.column("qtd", width=70, anchor="center")
        tab_m.column("med", width=80, anchor="center")
        tab_m.pack(fill="both", expand=True, padx=20, pady=5)

        def adicionar_item_manual():
            termo = campo_cod.get().strip()
            qtd_txt = campo_qtd_manual.get().strip()
            if not termo or not qtd_txt:
                return messagebox.showwarning("Aviso", "Preencha produto e quantidade!", parent=popup)
            try:
                qtd_val = float(qtd_txt.replace(",", "."))
                if qtd_val <= 0:
                    raise ValueError
            except ValueError:
                return messagebox.showerror("Erro", "Quantidade inválida!", parent=popup)

            encontrados = buscar_produtos(termo)
            if not encontrados:
                return messagebox.showerror("Erro", "Produto não encontrado!", parent=popup)

            desc_p, ci_p, id_p = encontrados[0]
            med = tipo_med_var.get()
            itens_temporarios.append({"produto_id": id_p, "codigo": ci_p, "descricao": desc_p, "quantidade": qtd_val, "medida": med})
            tab_m.insert("", "end", values=(ci_p, desc_p, qtd_val, med))
            campo_cod.delete(0, "end")
            campo_qtd_manual.delete(0, "end")
            campo_cod.focus()

        campo_cod.bind("<Return>", lambda e: campo_qtd_manual.focus())
        campo_qtd_manual.bind("<Return>", lambda e: adicionar_item_manual())
        ctk.CTkButton(frame_add, text="Adicionar", fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=36, width=90, command=adicionar_item_manual).pack(side="left", padx=10, pady=10)

        def salvar_pedido_manual():
            if not itens_temporarios:
                return messagebox.showwarning("Aviso", "Adicione ao menos um item ao pedido!", parent=popup)

            st = setor_manual_var.get()
            equip_val = campo_equip_manual.get().strip() or None
            with get_db() as db:
                setor_obj = db.execute(select(Setor).where(Setor.nome == st)).scalar_one_or_none()
                novo_p = Pedido(
                    criado_em=datetime.now(),
                    turno_nome=turno,
                    setor_id=setor_obj.id if setor_obj else None,
                    setor_nome=st,
                    equipamento=equip_val,
                    solicitante=f"Manual - {nome_operador}",
                    status="pendente",
                    exportado=False
                )
                db.add(novo_p)
                db.flush()

                for it in itens_temporarios:
                    db.add(ItemPedido(
                        pedido_id=novo_p.id,
                        produto_id=it["produto_id"],
                        codigo=it["codigo"],
                        produto_descricao=it["descricao"],
                        qtd=it["quantidade"],
                        medida=it["medida"]
                    ))
                novo_pid = novo_p.id

            registrar_auditoria(nome_operador, f"Criou manualmente Pedido #{novo_pid} para {st}")
            notificar_evento_realtime("pedido_criado", {"pedido_id": novo_pid, "setor": st})
            popup.destroy()
            recarregar_kanban()
            messagebox.showinfo("Sucesso", f"Pedido #{novo_pid} adicionado à coluna Pendentes!")

        frame_bottom = ctk.CTkFrame(popup, fg_color="transparent")
        frame_bottom.pack(fill="x", padx=20, pady=(5, 15))
        ctk.CTkButton(frame_bottom, text="🚀 Lançar Pedido na Central", font=("Arial", 14, "bold"), fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=40, command=salvar_pedido_manual).pack(side="left", fill="x", expand=True, padx=(0, 10))
        ctk.CTkButton(frame_bottom, text="Cancelar", fg_color=COR_SUPERFICIE_2, text_color=COR_TEXTO, hover_color=COR_BORDA, height=40, width=100, command=popup.destroy).pack(side="right")

    # ==========================================
    # EXPORTAÇÃO E FECHAMENTO DE TURNO (EXCEL)
    # ==========================================
    def exportar_realizados_excel():
        with get_db() as db:
            query = select(Pedido).where(Pedido.status == "realizado", Pedido.exportado == False).order_by(Pedido.id)
            pedidos_realizados = db.execute(query).scalars().all()

            if not pedidos_realizados:
                return messagebox.showinfo("Exportar Realizados", "Não há pedidos na coluna 'Realizadas' aguardando exportação.")

            pedidos_ids = [p.id for p in pedidos_realizados]
            dados_exportacao = []
            for ped in pedidos_realizados:
                for item in ped.itens:
                    dados_exportacao.append({
                        "pedido_id": ped.id,
                        "data_hora": ped.criado_em.strftime("%d/%m/%Y %H:%M:%S") if ped.criado_em else "",
                        "setor": ped.setor_nome,
                        "equipamento": ped.equipamento or "-",
                        "solicitante": ped.solicitante,
                        "operador": ped.operador_separacao or nome_operador,
                        "hora_entrega": ped.entregue_em.strftime("%H:%M:%S") if ped.entregue_em else "",
                        "codigo": item.codigo,
                        "produto": item.produto_descricao,
                        "qtd": float(item.qtd),
                        "medida": item.medida
                    })

        msg_confirm = (
            f"Deseja exportar e arquivar {len(pedidos_ids)} pedido(s) realizado(s)?\n\n"
            f"Eles serão consolidados na planilha do turno no servidor e a coluna 'Realizadas' será limpa para o próximo fluxo."
        )
        if not messagebox.askyesno("Confirmar Exportação", msg_confirm):
            return

        pasta_destino = obter_config("caminho_rede", PASTA_REDE_PADRAO)
        try:
            os.makedirs(pasta_destino, exist_ok=True)
        except OSError as e:
            return messagebox.showerror("Erro de Rede", f"Não foi possível acessar a pasta:\n{pasta_destino}\nErro: {e}")

        agora = datetime.now()
        arquivo = os.path.join(pasta_destino, f"Requisicao_{data_turno.strftime('%d-%m-%Y')}_{turno.replace(' ', '_')}.xlsx")
        temp = arquivo + ".tmp"

        try:
            with trava_arquivo(arquivo):
                if os.path.exists(arquivo):
                    wb = openpyxl.load_workbook(arquivo)
                    ws_resumo = wb["Resumo Consolidado"] if "Resumo Consolidado" in wb.sheetnames else wb.create_sheet("Resumo Consolidado", 0)
                    ws_hist = wb["Histórico de Retiradas"] if "Histórico de Retiradas" in wb.sheetnames else wb.create_sheet("Histórico de Retiradas")
                else:
                    wb = openpyxl.Workbook()
                    ws_resumo = wb.active
                    ws_resumo.title = "Resumo Consolidado"
                    ws_resumo.append(["Código Interno", "Produto", "Qtd Total", "Medida", "Setor Destino"])
                    ws_hist = wb.create_sheet("Histórico de Retiradas")
                    ws_hist.append(["Data", "Hora Entrega", "Pedido #", "Operador", "Código Interno", "Produto", "Qtd", "Medida", "Setor Destino", "Equipamento / Impressora"])

                resumo = {}
                for row in ws_resumo.iter_rows(min_row=2, values_only=True):
                    if row[0] is not None:
                        chave = (str(row[0]), str(row[4]), str(row[3]))
                        resumo[chave] = [row[1], float(row[2])]

                for d in dados_exportacao:
                    ws_hist.append([
                        agora.strftime("%d/%m/%Y"),
                        d["hora_entrega"] or agora.strftime("%H:%M:%S"),
                        f"#{d['pedido_id']}",
                        d["operador"],
                        str(d["codigo"]),
                        d["produto"],
                        d["qtd"],
                        d["medida"],
                        d["setor"],
                        d["equipamento"]
                    ])
                    chave = (str(d["codigo"]), str(d["setor"]), str(d["medida"]))
                    if chave in resumo:
                        resumo[chave][1] += d["qtd"]
                    else:
                        resumo[chave] = [d["produto"], d["qtd"]]

                ws_resumo.delete_rows(2, max(ws_resumo.max_row, 2))
                for (cod, st_nom, med_nom), (prod_nom, qtd_tot) in sorted(resumo.items(), key=lambda kv: (kv[0][1], kv[0][0])):
                    ws_resumo.append([cod, prod_nom, qtd_tot, med_nom, st_nom])

                aplicar_estilo(ws_resumo, [15, 35, 12, 10, 24], coluna_esquerda=2)
                aplicar_estilo(ws_hist, [12, 12, 10, 15, 15, 35, 10, 10, 22, 24], coluna_esquerda=6)
                wb.properties.creator = COMPANY_NAME
                wb.properties.title = f"{APP_NAME} — Relatório de Turno ({turno})"
                wb.properties.subject = obter_marca_dagua_licenca()
                wb.properties.keywords = f"{COMPANY_NAME}, {BRAND_DISPLAY}, 3D Print Farm"
                wb.save(temp)
                os.replace(temp, arquivo)

            with get_db() as db:
                for pid in pedidos_ids:
                    p = db.execute(select(Pedido).where(Pedido.id == pid)).scalar_one_or_none()
                    if p:
                        p.exportado = True

            registrar_auditoria(nome_operador, f"Exportou {len(pedidos_ids)} pedidos para Excel ({arquivo})")
            notificar_evento_realtime("pedido_atualizado", {"acao": "exportado", "total": len(pedidos_ids)})
            recarregar_kanban()
            messagebox.showinfo("Sucesso!", f"Excel consolidado com sucesso em:\n{arquivo}\n\n{len(pedidos_ids)} pedido(s) arquivado(s) e coluna limpa!")

        except Exception as e:
            log.exception("Erro ao exportar realizados")
            messagebox.showerror("Erro na Exportação", f"Não foi possível gravar o Excel:\n{e}")
        finally:
            if os.path.exists(temp):
                try:
                    os.remove(temp)
                except OSError:
                    pass

    # ==========================================
    # CONSTRUÇÃO DO CABEÇALHO SUPERIOR
    # ==========================================
    cabecalho = ctk.CTkFrame(janela, fg_color=COR_SUPERFICIE, corner_radius=0, height=60)
    cabecalho.grid(row=0, column=0, columnspan=3, sticky="ew", padx=0, pady=0)

    cab_esq = ctk.CTkFrame(cabecalho, fg_color="transparent")
    cab_esq.pack(side="left", padx=15, pady=8)

    info_box = ctk.CTkFrame(cab_esq, fg_color="transparent")
    info_box.pack(side="left")
    ctk.CTkLabel(info_box, text="Central de Separação de Pedidos (Kanban)", font=("Arial Black", 16, "bold"), text_color=COR_PRIMARIA).pack(anchor="w")
    lbl_meta_operador = ctk.CTkLabel(
        info_box,
        text=f"👤 {nome_operador}  |  🕒 {turno} ({data_turno.strftime('%d/%m/%Y')})  |  ⚡ Tempo Real (SSE)",
        font=("Arial", 11),
        text_color=COR_TEXTO_SUAVE
    )
    lbl_meta_operador.pack(anchor="w")
    estado_tela["lbl_meta_operador"] = lbl_meta_operador
    lbl_frota_status = ctk.CTkLabel(info_box, text="🖨️ Frota: carregando...", font=("Arial", 11, "bold"), text_color=COR_PRIMARIA)
    lbl_frota_status.pack(anchor="w")
    estado_tela["lbl_frota_status"] = lbl_frota_status

    # Pill clicável de status da Licença / Trial no cabeçalho do Kanban
    lic_kanban = obter_status_licenca()
    _, bg_k, borda_k, fg_k, _, _, _, pill_txt_k = _formatar_resumo_licenca_ui(lic_kanban)

    def _atualizar_pill_licenca_kanban():
        if not btn_pill_lic_kanban.winfo_exists():
            return
        lic_now = obter_status_licenca()
        _, bg_n, borda_n, fg_n, _, _, _, pill_n = _formatar_resumo_licenca_ui(lic_now)
        btn_pill_lic_kanban.configure(text=pill_n, fg_color=bg_n, border_color=borda_n, text_color=fg_n)

    btn_pill_lic_kanban = ctk.CTkButton(
        info_box,
        text=pill_txt_k,
        font=("Arial", 10, "bold"),
        fg_color=bg_k,
        hover_color=COR_SUPERFICIE_2,
        border_color=borda_k,
        border_width=1,
        text_color=fg_k,
        height=22,
        width=120,
        corner_radius=10,
        command=lambda: abrir_modal_licenca(ao_ativar_callback=_atualizar_pill_licenca_kanban, operador_atual=nome_operador),
    )
    btn_pill_lic_kanban.pack(anchor="w", pady=(2, 0))

    cab_dir = ctk.CTkFrame(cabecalho, fg_color="transparent")
    cab_dir.pack(side="right", padx=15, pady=8)

    ctk.CTkButton(cab_dir, text="📊 Exportar Realizados", font=("Arial", 13, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=34, command=exportar_realizados_excel).pack(side="left", padx=6)
    ctk.CTkButton(cab_dir, text="➕ Novo Pedido", font=("Arial", 12, "bold"), fg_color=COR_SUPERFICIE_2, border_color=COR_DESTAQUE, border_width=1, text_color=COR_DESTAQUE, hover_color=COR_BORDA, height=34, command=abrir_novo_pedido).pack(side="left", padx=6)

    def sair():
        estado_tela["ativa"] = False
        timer_id = estado_tela.pop("fallback_after_id", None)
        if timer_id is not None:
            try:
                janela.after_cancel(timer_id)
            except Exception:
                pass
        resp_ativo = estado_tela.get("sse_resp")
        estado_tela["sse_resp"] = None
        if resp_ativo is not None:
            def _fechar_sse(r=resp_ativo):
                try:
                    r.close()
                except Exception:
                    pass
            threading.Thread(target=_fechar_sse, daemon=True, name="CloseSSEWorker").start()
        tela_login()

    ctk.CTkButton(cab_dir, text="Sair / Trocar", font=("Arial", 11), fg_color="transparent", border_width=1, border_color=COR_PERIGO, text_color=COR_PERIGO, hover_color=COR_SUPERFICIE_2, width=90, height=34, command=sair).pack(side="left", padx=(6, 0))

    # ==========================================
    # COLUNAS DO KANBAN
    # ==========================================
    colunas_container = ctk.CTkFrame(janela, fg_color="transparent")
    colunas_container.grid(row=2, column=0, columnspan=3, sticky="nsew", padx=12, pady=10)
    colunas_container.grid_rowconfigure(0, weight=1)
    colunas_container.grid_columnconfigure(0, weight=1)
    colunas_container.grid_columnconfigure(1, weight=1)
    colunas_container.grid_columnconfigure(2, weight=1)

    # 1. PENDENTES
    col_pend = ctk.CTkFrame(colunas_container, fg_color=COR_SUPERFICIE, border_color=COR_BORDA, border_width=1, corner_radius=10)
    col_pend.grid(row=0, column=0, sticky="nsew", padx=6, pady=4)
    col_pend.grid_rowconfigure(1, weight=1)
    col_pend.grid_columnconfigure(0, weight=1)

    hdr_pend = ctk.CTkFrame(col_pend, fg_color=COR_SUPERFICIE_2, height=42, corner_radius=8)
    hdr_pend.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
    ctk.CTkLabel(hdr_pend, text="🚨 PENDENTES", font=("Arial Black", 14, "bold"), text_color=COR_PERIGO).pack(side="left", padx=12, pady=6)
    badge_pend = ctk.CTkLabel(hdr_pend, text=" 0 ", font=("Arial", 12, "bold"), text_color="white", fg_color=COR_PRIMARIA, corner_radius=10)
    badge_pend.pack(side="right", padx=12, pady=6)
    scroll_pend = ctk.CTkScrollableFrame(col_pend, fg_color="transparent")
    scroll_pend.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)

    # 2. EM SEPARAÇÃO
    col_sep = ctk.CTkFrame(colunas_container, fg_color=COR_SUPERFICIE, border_color=COR_BORDA, border_width=1, corner_radius=10)
    col_sep.grid(row=0, column=1, sticky="nsew", padx=6, pady=4)
    col_sep.grid_rowconfigure(1, weight=1)
    col_sep.grid_columnconfigure(0, weight=1)

    hdr_sep = ctk.CTkFrame(col_sep, fg_color=COR_SUPERFICIE_2, height=42, corner_radius=8)
    hdr_sep.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
    ctk.CTkLabel(hdr_sep, text="⏳ EM SEPARAÇÃO", font=("Arial Black", 14, "bold"), text_color=COR_DESTAQUE).pack(side="left", padx=12, pady=6)
    badge_sep = ctk.CTkLabel(hdr_sep, text=" 0 ", font=("Arial", 12, "bold"), text_color="white", fg_color=COR_DESTAQUE, corner_radius=10)
    badge_sep.pack(side="right", padx=12, pady=6)
    scroll_sep = ctk.CTkScrollableFrame(col_sep, fg_color="transparent")
    scroll_sep.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)

    # 3. REALIZADAS
    col_real = ctk.CTkFrame(colunas_container, fg_color=COR_SUPERFICIE, border_color=COR_BORDA, border_width=1, corner_radius=10)
    col_real.grid(row=0, column=2, sticky="nsew", padx=6, pady=4)
    col_real.grid_rowconfigure(1, weight=1)
    col_real.grid_columnconfigure(0, weight=1)

    hdr_real = ctk.CTkFrame(col_real, fg_color=COR_SUPERFICIE_2, height=42, corner_radius=8)
    hdr_real.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
    ctk.CTkLabel(hdr_real, text="✅ REALIZADAS", font=("Arial Black", 14, "bold"), text_color=COR_SUCESSO).pack(side="left", padx=12, pady=6)
    badge_real = ctk.CTkLabel(hdr_real, text=" 0 ", font=("Arial", 12, "bold"), text_color="white", fg_color=COR_SUCESSO, corner_radius=10)
    badge_real.pack(side="right", padx=12, pady=6)
    scroll_real = ctk.CTkScrollableFrame(col_real, fg_color="transparent")
    scroll_real.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)

    # ==========================================
    # CARREGAMENTO E ATUALIZAÇÃO DOS CARDS
    # ==========================================
    def recarregar_kanban():
        for widget in scroll_pend.winfo_children():
            widget.destroy()
        for widget in scroll_sep.winfo_children():
            widget.destroy()
        for widget in scroll_real.winfo_children():
            widget.destroy()

        pedidos_dados = []
        with get_db() as db:
            query = (
                select(Pedido)
                .where(Pedido.exportado == False, Pedido.status != "cancelado")
                .order_by(Pedido.id.desc())
            )
            pedidos_lista = db.execute(query).scalars().all()

            for p in pedidos_lista:
                total_itens = len(p.itens)
                total_unid = sum(float(it.qtd) for it in p.itens)
                previa = [f"{it.produto_descricao} ({float(it.qtd):g} {it.medida})" for it in p.itens]
                pedidos_dados.append({
                    "id": p.id,
                    "data_hora": p.criado_em.strftime("%d/%m/%Y %H:%M:%S") if p.criado_em else "",
                    "turno": p.turno_nome,
                    "setor": p.setor_nome,
                    "equipamento": p.equipamento,
                    "solicitante": p.solicitante,
                    "status": p.status,
                    "operador_separacao": p.operador_separacao,
                    "data_hora_separacao": p.separado_em.strftime("%H:%M:%S") if p.separado_em else "",
                    "data_hora_entrega": p.entregue_em.strftime("%H:%M:%S") if p.entregue_em else "",
                    "total_itens": total_itens,
                    "total_unid": total_unid,
                    "previa": previa
                })

        contadores = {"pendente": 0, "em_separacao": 0, "realizado": 0}

        for ped in pedidos_dados:
            pid = ped["id"]
            pdata = ped["data_hora"]
            psetor = ped["setor"]
            pequip = ped["equipamento"]
            pstatus = ped["status"]
            pop_sep = ped["operador_separacao"]
            pdata_ent = ped["data_hora_entrega"]
            total_itens = ped["total_itens"]
            total_unid = ped["total_unid"]
            previa = ped["previa"]

            contadores[pstatus] = contadores.get(pstatus, 0) + 1

            if pstatus == "pendente":
                parent_col = scroll_pend
                cor_borda = COR_PRIMARIA
            elif pstatus == "em_separacao":
                parent_col = scroll_sep
                cor_borda = COR_DESTAQUE
            else:
                parent_col = scroll_real
                cor_borda = COR_SUCESSO

            card = ctk.CTkFrame(parent_col, fg_color=COR_SUPERFICIE_2, border_color=cor_borda, border_width=2, corner_radius=8)
            card.pack(fill="x", padx=6, pady=6)

            top_line = ctk.CTkFrame(card, fg_color="transparent")
            top_line.pack(fill="x", padx=10, pady=(8, 2))
            ctk.CTkLabel(top_line, text=f"#{pid} · {psetor}", font=("Arial", 13, "bold"), text_color=COR_TEXTO).pack(side="left")
            hora_str = pdata.split(" ")[1][:5] if " " in pdata else pdata
            ctk.CTkLabel(top_line, text=f"🕒 {hora_str}", font=("Arial", 11), text_color=COR_DESTAQUE if pstatus == "em_separacao" else COR_TEXTO_SUAVE).pack(side="right")

            if pequip:
                ctk.CTkLabel(card, text=f"🖨️ {pequip}", font=("Arial", 11, "bold"), text_color=COR_DESTAQUE, anchor="w").pack(fill="x", padx=10, pady=(0, 2))

            mid_line = ctk.CTkFrame(card, fg_color="transparent")
            mid_line.pack(fill="x", padx=10, pady=(0, 4))
            ctk.CTkLabel(mid_line, text=f"📦 {total_itens} itens | {total_unid:g} un", font=("Arial", 11, "bold"), text_color=COR_TEXTO_SUAVE).pack(side="left")

            if previa:
                prev_box = ctk.CTkFrame(card, fg_color="transparent")
                prev_box.pack(fill="x", padx=10, pady=2)
                for item_str in previa[:2]:
                    ctk.CTkLabel(prev_box, text=f"• {item_str}", font=("Arial", 11), text_color=COR_TEXTO, anchor="w").pack(fill="x")
                if len(previa) > 2:
                    ctk.CTkLabel(prev_box, text=f"... +{len(previa)-2} outro(s) item(ns)", font=("Arial", 10), text_color=COR_TEXTO_SUAVE, anchor="w").pack(fill="x")

            action_line = ctk.CTkFrame(card, fg_color="transparent")
            action_line.pack(fill="x", padx=8, pady=(4, 8))

            if pstatus == "pendente":
                def iniciar_rapido(p_id=pid):
                    with get_db() as db:
                        p_obj = db.execute(select(Pedido).where(Pedido.id == p_id)).scalar_one_or_none()
                        if p_obj:
                            p_obj.status = "em_separacao"
                            p_obj.operador_separacao = nome_operador
                            p_obj.separado_em = datetime.now()
                    notificar_evento_realtime("pedido_atualizado", {"pedido_id": p_id, "status": "em_separacao"})
                    recarregar_kanban()

                ctk.CTkButton(action_line, text="▶️ Iniciar Separação", font=("Arial", 12, "bold"), fg_color=COR_PRIMARIA, hover_color=COR_PRIMARIA_HOVER, height=28, command=iniciar_rapido).pack(side="left", fill="x", expand=True, padx=(0, 4))
                ctk.CTkButton(action_line, text="🔍 Itens", width=60, height=28, fg_color=COR_SUPERFICIE, text_color=COR_TEXTO, border_width=1, border_color=COR_BORDA, hover_color=COR_BORDA, command=lambda p_id=pid: abrir_detalhes_pedido(p_id)).pack(side="right")

            elif pstatus == "em_separacao":
                ctk.CTkButton(action_line, text="✅ Finalizar e Entregar", font=("Arial", 12, "bold"), fg_color=COR_SUCESSO, hover_color=COR_SUCESSO_HOVER, height=28, command=lambda p_id=pid: marcar_pedido_como_realizado(p_id)).pack(side="left", fill="x", expand=True, padx=(0, 4))
                ctk.CTkButton(action_line, text="🔍 Itens", width=60, height=28, fg_color=COR_SUPERFICIE, text_color=COR_TEXTO, border_width=1, border_color=COR_BORDA, hover_color=COR_BORDA, command=lambda p_id=pid: abrir_detalhes_pedido(p_id)).pack(side="right")

            else:
                hora_ent = pdata_ent[:5] if pdata_ent else ""
                ctk.CTkLabel(action_line, text=f"✓ Entregue {hora_ent}", font=("Arial", 11, "bold"), text_color=COR_SUCESSO).pack(side="left", padx=4)
                ctk.CTkButton(action_line, text="👁️ Detalhes", width=75, height=28, fg_color=COR_SUPERFICIE, text_color=COR_TEXTO, border_width=1, border_color=COR_BORDA, hover_color=COR_BORDA, command=lambda p_id=pid: abrir_detalhes_pedido(p_id)).pack(side="right")

        badge_pend.configure(text=f" {contadores['pendente']} ")
        badge_sep.configure(text=f" {contadores['em_separacao']} ")
        badge_real.configure(text=f" {contadores['realizado']} ")
        atualizar_banner_alertas()

    # ==========================================
    # ATUALIZAÇÃO INSTANTÂNEA VIA SSE (SERVER-SENT EVENTS)
    # ==========================================
    def atualizar_status_sse_ui(conectado: bool):
        if not estado_tela.get("ativa") or not janela.winfo_exists():
            return
        lbl = estado_tela.get("lbl_meta_operador")
        if lbl and lbl.winfo_exists():
            status_txt = "⚡ Tempo Real (SSE)" if conectado else "🔄 Reconectando (SSE)..."
            lbl.configure(text=f"👤 {nome_operador}  |  🕒 {turno} ({data_turno.strftime('%d/%m/%Y')})  |  {status_txt}")

    def agendar_reload_kanban():
        if not estado_tela.get("ativa") or estado_tela.get("reload_agendado"):
            return
        estado_tela["reload_agendado"] = True

        def _executar():
            estado_tela["reload_agendado"] = False
            if estado_tela.get("ativa") and janela.winfo_exists():
                recarregar_kanban()

        try:
            janela.after(0, _executar)
        except Exception:
            estado_tela["reload_agendado"] = False

    def consumir_sse_kanban():
        ultimo_id = None
        while estado_tela.get("ativa"):
            url = f"{SERVER_URL}/api/eventos/stream"
            if ultimo_id is not None:
                url += f"?ultimo_id={ultimo_id}"
            try:
                req = urllib.request.Request(url, headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"})
                with urllib.request.urlopen(req, timeout=35) as resp:
                    estado_tela["sse_resp"] = resp
                    estado_tela["sse_conectado"] = True
                    try:
                        janela.after(0, lambda: atualizar_status_sse_ui(True))
                    except Exception:
                        pass

                    for raw_line in resp:
                        if not estado_tela.get("ativa"):
                            break
                        linha = raw_line.decode("utf-8", errors="ignore").strip()
                        if not linha or linha.startswith(":"):
                            continue
                        if linha.startswith("id:"):
                            try:
                                ultimo_id = int(linha[3:].strip())
                            except ValueError:
                                pass
                        elif linha.startswith("data:"):
                            try:
                                payload_ev = json.loads(linha[5:].strip())
                                if isinstance(payload_ev, dict) and payload_ev.get("id"):
                                    ultimo_id = int(payload_ev["id"])
                            except Exception:
                                pass
                            agendar_reload_kanban()
            except Exception as exc:
                if estado_tela.get("ativa"):
                    log.debug("SSE Kanban desconectado (%s); tentando reconectar...", exc)
            finally:
                estado_tela["sse_resp"] = None
                estado_tela["sse_conectado"] = False
                if estado_tela.get("ativa"):
                    try:
                        janela.after(0, lambda: atualizar_status_sse_ui(False))
                    except Exception:
                        pass

            # Aguarda 3s antes de tentar reconectar (interrompível se sair da tela)
            for _ in range(10):
                if not estado_tela.get("ativa"):
                    break
                time.sleep(0.3)

    def fallback_sync_30s():
        """Sincronização leve de fallback (30s) executada apenas quando o SSE estiver offline."""
        estado_tela["fallback_after_id"] = None
        if not estado_tela.get("ativa") or not janela.winfo_exists():
            return
        if not estado_tela.get("sse_conectado"):
            try:
                recarregar_kanban()
            except Exception as e:
                log.warning("Falha no fallback 30s do Kanban: %s", e)
        if estado_tela.get("ativa"):
            estado_tela["fallback_after_id"] = janela.after(30000, fallback_sync_30s)

    recarregar_kanban()
    threading.Thread(target=consumir_sse_kanban, daemon=True).start()
    estado_tela["fallback_after_id"] = janela.after(30000, fallback_sync_30s)


# =====================================================================
# INICIALIZAÇÃO DA APLICAÇÃO DESKTOP
# =====================================================================
def main():
    """Valida a conexão com o banco de dados PostgreSQL antes de abrir a interface gráfica."""
    db_ok, msg_erro = testar_conexao_db()
    if not db_ok:
        messagebox.showerror(
            "Falha de Conexão com o Banco",
            f"Não foi possível estabelecer conexão com o banco de dados configurado.\n\n"
            f"Erro retornado:\n{msg_erro}\n\n"
            f"Certifique-se de que o serviço do PostgreSQL está em execução e que as "
            f"credenciais no arquivo .env (DATABASE_URL) estão corretas.\n"
            f"Execute 'python setup_db.py' para inicializar o schema caso seja a primeira execução."
        )
        janela.destroy()
        sys.exit(1)

    # Sincronização inicial rápida de revogados.json + verificação imediata de revogação no startup
    t_sync_ini = threading.Thread(
        target=lambda: sincronizar_revogados_remoto(origem="DESKTOP", timeout=5.0),
        daemon=True,
        name="StartupRevocationSync",
    )
    t_sync_ini.start()
    t_sync_ini.join(timeout=2.5)

    iniciar_monitor_revogacao_60s()

    bloqueado_rev, lic_rev = deve_bloquear_ui_revogada()
    if bloqueado_rev:
        tela_licenca_revogada(lic_rev)
    elif not existe_usuario_master():
        tela_setup_master_urgente()
    else:
        tela_login()
    janela.mainloop()


if __name__ == "__main__":
    main()
