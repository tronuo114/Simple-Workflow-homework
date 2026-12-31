"""工作面板视觉主题：深色工作台配色与 ttk 控件样式。

从 ``panel.py`` 拆出，让界面逻辑与视觉样式分离，便于后续统一调整配色。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

# 视觉主题：背景 / 卡片 / 边框 / 文本 / 强调色
BG = "#0b0f14"
SURFACE = "#111821"
CARD = "#151d28"
CARD_HOVER = "#1c2635"
BORDER = "#263244"
TEXT = "#e6edf3"
MUTED = "#8b98a9"
ACCENT = "#4c8dff"
ACCENT_ACTIVE = "#6aa1ff"
DANGER = "#f85149"
DANGER_ACTIVE = "#ff6b63"
SUCCESS = "#3fb950"

UI_FONT = ("Microsoft YaHei UI", 10)
MONO_FONT = ("Consolas", 9)


def apply_theme(root: tk.Misc) -> None:
    """配置 ttk 样式；clam 主题在 Windows 上也能稳定应用自定义深色配色。"""
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure(".", font=UI_FONT, background=BG, foreground=TEXT)
    style.configure("Card.TFrame", background=CARD)
    style.configure("Header.TFrame", background=BG)
    style.configure("Title.TLabel", background=BG, foreground=TEXT,
                    font=("Microsoft YaHei UI", 14, "bold"))
    style.configure("Subtitle.TLabel", background=BG, foreground=MUTED,
                    font=("Microsoft YaHei UI", 9))
    style.configure("Hint.TLabel", background=BG, foreground=MUTED,
                    font=("Microsoft YaHei UI", 9))
    style.configure("Card.TLabel", background=CARD, foreground=TEXT)
    style.configure("CardHint.TLabel", background=CARD, foreground=MUTED,
                    font=("Microsoft YaHei UI", 9))
    style.configure("Card.TCheckbutton", background=CARD, foreground=TEXT,
                    font=UI_FONT, focuscolor=CARD)
    style.map("Card.TCheckbutton",
              background=[("active", CARD)], foreground=[("active", TEXT)])
    style.configure("Card.TSpinbox", fieldbackground="#0d141d", background=CARD,
                    foreground=TEXT, arrowcolor=TEXT, bordercolor=BORDER,
                    lightcolor=CARD, darkcolor=CARD, padding=3)
    style.map("Card.TSpinbox", fieldbackground=[("readonly", "#0d141d")])
    style.configure("Send.TButton", font=("Microsoft YaHei UI", 10, "bold"),
                    background=ACCENT, foreground="#ffffff", bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT, padding=(14, 8),
                    focuscolor=ACCENT)
    style.map("Send.TButton",
              background=[("disabled", "#2a3444"), ("pressed", ACCENT_ACTIVE),
                          ("active", ACCENT_ACTIVE)],
              foreground=[("disabled", "#6b7686")],
              bordercolor=[("disabled", "#2a3444")],
              lightcolor=[("disabled", "#2a3444")],
              darkcolor=[("disabled", "#2a3444")])
    style.configure("Stop.TButton", font=("Microsoft YaHei UI", 10, "bold"),
                    background="#2a1a1d", foreground="#ff9b95", bordercolor="#4a2a2e",
                    lightcolor="#2a1a1d", darkcolor="#2a1a1d", padding=(14, 8),
                    focuscolor="#2a1a1d")
    style.map("Stop.TButton",
              background=[("disabled", "#1a2029"), ("pressed", "#4a2227"),
                          ("active", "#3a2226")],
              foreground=[("disabled", "#5b6675")],
              bordercolor=[("disabled", "#263244")],
              lightcolor=[("disabled", "#1a2029")],
              darkcolor=[("disabled", "#1a2029")])
    style.configure("Ghost.TButton", font=("Microsoft YaHei UI", 9),
                    background=CARD, foreground=TEXT, bordercolor=BORDER,
                    lightcolor=CARD, darkcolor=CARD, padding=(10, 6),
                    focuscolor=CARD)
    style.map("Ghost.TButton",
              background=[("pressed", "#222e3f"), ("active", CARD_HOVER)],
              foreground=[("active", "#ffffff")],
              bordercolor=[("active", "#3a4a60")],
              lightcolor=[("active", CARD_HOVER)],
              darkcolor=[("active", CARD_HOVER)])
    style.configure("Dark.Vertical.TScrollbar", background=CARD,
                    troughcolor=BG, bordercolor=BG, arrowcolor=MUTED,
                    lightcolor=CARD, darkcolor=CARD)


__all__ = [
    "BG", "SURFACE", "CARD", "CARD_HOVER", "BORDER", "TEXT", "MUTED",
    "ACCENT", "ACCENT_ACTIVE", "DANGER", "DANGER_ACTIVE", "SUCCESS",
    "UI_FONT", "MONO_FONT", "apply_theme",
]
