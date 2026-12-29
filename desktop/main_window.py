"""3monkey_vision main window (spec §207 / P1).

Tk-only (no new dependencies), one window, five tabs:
Live / State / Events / Models / Diagnostics. Explicit host status,
Start/Stop/Pause, one-time pairing code, RU/EN switch. The Live video
viewer is opt-in and independent from the semantic engine — turning it
off never touches capture-to-state.

Run:  python desktop/main_window.py [--mock]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threemonkey import __version__
from threemonkey.host.runtime import HostRuntime, HostStatus

TEXT = {
    "ru": {
        "title": "3monkey_vision",
        "start": "Старт", "stop": "Стоп", "pause": "Пауза", "resume": "Продолжить",
        "pair": "Парный код", "pair_none": "сервер не запущен",
        "pairing": "Код (одноразовый)", "lang": "EN",
        "status": "Статус", "device": "Устройство", "version": "Версия",
        "tab_live": "Экран", "tab_state": "Состояние", "tab_events": "События",
        "tab_models": "Модели", "tab_diag": "Диагностика",
        "video_on": "Видео (независимо от семантики)",
        "video_off": "Видео выключено — семантика работает",
        "video_nov": "Видео недоступно",
        "all": "Все", "clear": "Очистить", "filter": "Фильтр",
        "col_id": "ID", "col_role": "Роль", "col_label": "Метка", "col_box": "Границы",
        "col_time": "Время", "col_type": "Тип", "col_detail": "Подробности",
        "json": "JSON", "no_elements": "нет элементов",
        "ocr": "OCR", "grounding": "Grounding", "bench": "Бенчмарк",
        "cpu": "CPU (load)", "ram": "RAM", "fps_cap": "FPS захват",
        "fps_an": "FPS анализ", "revision": "Ревизия", "elements_n": "Элементов",
        "dropped": "Отброшено по лимиту", "stop_lat": "Задержка стопа, мс",
        "errors": "Ошибки", "none": "—", "stopped_msg": "Остановлено",
        "tab_agents": "Агенты", "agents_refresh": "Обновить",
        "agents_revoke": "Отозвать доступ", "mcp_json": "MCP JSON",
        "col_token": "Токен", "col_scopes": "Права", "col_expires": "Истекает, с",
        "col_status": "Статус", "status_active": "активен",
        "status_revoked": "отозван", "status_expired": "истёк",
        "net_host": "Хост", "net_port": "Порт", "net_tls": "TLS (защищённый транспорт)",
        "net_apply": "Применить", "conn_log": "Журнал подключений",
        "copy": "Копировать", "close_btn": "Закрыть",
        "transport_none": "транспорт не запущен",
        "no_agents": "нет авторизованных агентов",
        "first_conn": "Первое подключение агента",
        "first_conn_ask": "Разрешить этому агенту доступ к рабочему столу?",
    },
    "en": {
        "title": "3monkey_vision",
        "start": "Start", "stop": "Stop", "pause": "Pause", "resume": "Resume",
        "pair": "Pairing code", "pair_none": "server not running",
        "pairing": "Code (one-time)", "lang": "RU",
        "status": "Status", "device": "Device", "version": "Version",
        "tab_live": "Live", "tab_state": "State", "tab_events": "Events",
        "tab_models": "Models", "tab_diag": "Diagnostics",
        "video_on": "Video (independent of semantics)",
        "video_off": "Video off — semantics keep running",
        "video_nov": "Video unavailable",
        "all": "All", "clear": "Clear", "filter": "Filter",
        "col_id": "ID", "col_role": "Role", "col_label": "Label", "col_box": "Bounds",
        "col_time": "Time", "col_type": "Type", "col_detail": "Detail",
        "json": "JSON", "no_elements": "no elements",
        "ocr": "OCR", "grounding": "Grounding", "bench": "Benchmark",
        "cpu": "CPU (load)", "ram": "RAM", "fps_cap": "Capture FPS",
        "fps_an": "Analysis FPS", "revision": "Revision", "elements_n": "Elements",
        "dropped": "Dropped over cap", "stop_lat": "Stop latency, ms",
        "errors": "Errors", "none": "—", "stopped_msg": "Stopped",
        "tab_agents": "Agents", "agents_refresh": "Refresh",
        "agents_revoke": "Revoke access", "mcp_json": "MCP JSON",
        "col_token": "Token", "col_scopes": "Scopes", "col_expires": "Expires, s",
        "col_status": "Status", "status_active": "active",
        "status_revoked": "revoked", "status_expired": "expired",
        "net_host": "Host", "net_port": "Port", "net_tls": "TLS (secure transport)",
        "net_apply": "Apply", "conn_log": "Connection log",
        "copy": "Copy", "close_btn": "Close",
        "transport_none": "transport not running",
        "no_agents": "no authorized agents",
        "first_conn": "First agent connection",
        "first_conn_ask": "Allow this agent to access the desktop?",
    },
}

STATUS_COLORS = {
    "STOPPED": "#888888", "OBSERVING": "#2e7d32", "CONTROLLED": "#c62828",
    "PAUSED": "#f9a825", "ERROR": "#b71c1c",
}


_TAB_BUILDERS = (
    ("_tab_live", "tab_live"), ("_tab_state", "tab_state"),
    ("_tab_events", "tab_events"), ("_tab_agents", "tab_agents"),
    ("_tab_models", "tab_models"), ("_tab_diag", "tab_diag"),
)


def _app_data_dir() -> Path:
    """Per-user app data dir (TLS material, future caches). Zero-config:
    created on demand, never requires the user to edit files."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA")
                    or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME")
                    or Path.home() / ".local" / "share")
    d = base / "3monkey_vision"
    d.mkdir(parents=True, exist_ok=True)
    return d


class MainWindow(tk.Tk):
    def __init__(self, runtime: HostRuntime, lang: str = "ru",
                 transport: "_HostTransport | None" = None,
                 transport_port: int = 8765) -> None:
        super().__init__()
        self.runtime = runtime
        self.lang = lang
        self._event_seq = 0
        self._video = False
        self._video_thread = None
        # Audit P0 (single entry point): the transport server starts
        # automatically with the app — the user never runs GUI and server
        # separately. An injected transport (tests) is used as-is.
        self._transport = transport
        if self._transport is None:
            self._transport = _HostTransport(
                runtime, on_session=self._on_agent_session,
                port=transport_port)
            self._transport.start()
        self._agent_log: list[str] = []
        self.title(self.t("title"))
        self.geometry("980x680")
        self._build_topbar()
        self._build_tabs()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(250, self._tick)

    # -- helpers ----------------------------------------------------------
    def t(self, key: str) -> str:
        return TEXT[self.lang].get(key, key)

    def _retext(self, widget: tk.Widget) -> None:
        """Re-render static labels after a language switch."""
        for child in widget.winfo_children():
            key = getattr(child, "_i18n", None)
            if key:
                try:
                    child.config(text=self.t(key))
                except tk.TclError:
                    pass
            self._retext(child)

    def _label(self, parent, key: str, **kw) -> ttk.Label:
        lab = ttk.Label(parent, text=self.t(key), **kw)
        lab._i18n = key
        return lab

    # -- top bar ----------------------------------------------------------
    def _build_topbar(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=6)
        self.status_var = tk.StringVar(value=self.t("stopped_msg"))
        self.status_lab = tk.Label(bar, textvariable=self.status_var,
                                   fg="#888888", font=("TkDefaultFont", 11, "bold"))
        self.status_lab.pack(side="left", padx=(0, 14))
        self.info_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.info_var).pack(side="left")
        self.transport_var = tk.StringVar(value=self.t("transport_none"))
        ttk.Label(bar, textvariable=self.transport_var,
                  foreground="#555555").pack(side="left", padx=10)
        self.start_btn = ttk.Button(bar, command=self.on_start)
        self.start_btn.pack(side="right", padx=2)
        self.start_btn._i18n = "start"
        self.pause_btn = ttk.Button(bar, command=self.on_pause)
        self.pause_btn.pack(side="right", padx=2)
        self.stop_btn = ttk.Button(bar, command=self.on_stop)
        self.stop_btn.pack(side="right", padx=2)
        self.pair_btn = ttk.Button(bar, command=self.on_pair)
        self.pair_btn.pack(side="right", padx=2)
        self.lang_btn = ttk.Button(bar, command=self.on_lang)
        self.lang_btn.pack(side="left", padx=14)
        self._refresh_topbar()

    def _refresh_topbar(self) -> None:
        st = self.runtime.status.value.upper()  # enum values are lowercase
        self.status_var.set(st)
        self.status_lab.config(fg=STATUS_COLORS.get(st, "#888888"))
        try:
            stats = self.runtime.stats()
            dev = stats.get("device_id", socket.gethostname())
        except Exception:
            dev = socket.gethostname()
        self.info_var.set(f"{self.t('device')}: {dev}  |  {self.t('version')}: {__version__}")
        tp = self._transport
        if tp is not None and tp.url:
            self.transport_var.set(f"{tp.url}  |  {self.t('pairing')}: {tp.code[:8]}…")
        elif tp is not None and tp.error:
            self.transport_var.set(f"ERROR: {tp.error}")
        else:
            self.transport_var.set(self.t("transport_none"))
        self.pause_btn.config(text=self.t("resume") if st == "CONTROLLED" else self.t("pause"))
        self.start_btn.config(text=self.t("stop") if st != "STOPPED" else self.t("start"))

    # -- tabs ---------------------------------------------------------------
    def _build_tabs(self) -> None:
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        for meth_name, key in _TAB_BUILDERS:
            before = len(self.nb.tabs())
            getattr(self, meth_name)()
            _TAB_KEY[self.nb.tabs()[before]] = key

    def _tab_live(self) -> None:
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_live"))
        fr._i18n = "tab_live"
        self.video_var = tk.BooleanVar(value=False)
        chk = ttk.Checkbutton(fr, variable=self.video_var, command=self.on_video_toggle)
        chk.pack(anchor="w", padx=6, pady=4)
        chk._i18n = "video_on"
        self.video_note = self._label(fr, "video_off")
        self.video_note.pack(anchor="w", padx=6)
        self.canvas = tk.Canvas(fr, background="#202020", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)
        self._photo = None

    def _tab_state(self) -> None:
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_state"))
        fr._i18n = "tab_state"
        cols = ("id", "role", "label", "box")
        self.state_tree = ttk.Treeview(fr, columns=cols, show="headings", height=12)
        for c, key, w in zip(cols, ("col_id", "col_role", "col_label", "col_box"),
                             (220, 110, 260, 160)):
            self.state_tree.heading(c, text=self.t(key))
            self.state_tree.column(c, width=w)
        self.state_tree.pack(fill="both", expand=False, padx=6, pady=(6, 0))
        self.json_text = tk.Text(fr, height=8, wrap="none")
        self.json_text.pack(fill="both", expand=True, padx=6, pady=6)
        self.json_text.config(state="disabled")

    def _tab_events(self) -> None:
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_events"))
        fr._i18n = "tab_events"
        bar = ttk.Frame(fr)
        bar.pack(fill="x", padx=6, pady=4)
        self._label(bar, "filter").pack(side="left")
        self.event_filter = ttk.Combobox(bar, values=[self.t("all")], width=24,
                                         state="readonly")
        self.event_filter.set(self.t("all"))
        self.event_filter.pack(side="left", padx=6)
        self.event_filter.bind("<<ComboboxSelected>>", lambda _e: self._render_events())
        ttk.Button(bar, text=self.t("clear"), command=self._clear_events).pack(side="left")
        cols = ("time", "type", "detail")
        self.event_tree = ttk.Treeview(fr, columns=cols, show="headings", height=18)
        for c, key, w in zip(cols, ("col_time", "col_type", "col_detail"), (90, 180, 560)):
            self.event_tree.heading(c, text=self.t(key))
            self.event_tree.column(c, width=w)
        self.event_tree.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self._events: list[dict] = []

    def _tab_agents(self) -> None:
        """Audit P0: authorized-agent management, access revocation,
        first-connection log, ready-made MCP JSON, network settings."""
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_agents"))
        fr._i18n = "tab_agents"
        cols = ("token", "scopes", "expires", "status")
        self.agents_tree = ttk.Treeview(fr, columns=cols, show="headings",
                                        height=6)
        for c, key, w in zip(cols, ("col_token", "col_scopes", "col_expires",
                                    "col_status"), (260, 180, 100, 110)):
            self.agents_tree.heading(c, text=self.t(key))
            self.agents_tree.column(c, width=w)
        self.agents_tree.pack(fill="x", padx=6, pady=(6, 0))
        bar = ttk.Frame(fr)
        bar.pack(fill="x", padx=6, pady=4)
        ttk.Button(bar, text=self.t("agents_refresh"),
                   command=self._render_agents).pack(side="left")
        ttk.Button(bar, text=self.t("agents_revoke"),
                   command=self._revoke_selected).pack(side="left", padx=6)
        ttk.Button(bar, text=self.t("mcp_json"),
                   command=self._show_mcp_json).pack(side="left")
        # -- network settings (zero-config secure transport) ----------------
        net = ttk.LabelFrame(fr, text=self.t("net_host"))
        net.pack(fill="x", padx=6, pady=4)
        self.net_host_var = tk.StringVar(value="127.0.0.1")
        self.net_port_var = tk.StringVar(value="8765")
        self.net_tls_var = tk.BooleanVar(value=False)
        ttk.Label(net, text=self.t("net_host") + ":").grid(row=0, column=0,
                                                            padx=(6, 2), pady=4)
        host_cb = ttk.Combobox(net, textvariable=self.net_host_var, width=14,
                               values=["127.0.0.1", "0.0.0.0"], state="readonly")
        host_cb.grid(row=0, column=1, sticky="w")
        ttk.Label(net, text=self.t("net_port") + ":").grid(row=0, column=2,
                                                            padx=(12, 2))
        ttk.Entry(net, textvariable=self.net_port_var, width=8).grid(
            row=0, column=3, sticky="w")
        ttk.Checkbutton(net, text=self.t("net_tls"),
                        variable=self.net_tls_var).grid(row=0, column=4,
                                                         padx=12)
        ttk.Button(net, text=self.t("net_apply"),
                   command=self._apply_network).grid(row=0, column=5, padx=6)
        # -- connection log ---------------------------------------------------
        self._label(fr, "conn_log").pack(anchor="w", padx=6)
        self.conn_text = tk.Text(fr, height=6, wrap="word")
        self.conn_text.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.conn_text.config(state="disabled")

    def _tab_models(self) -> None:
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_models"))
        fr._i18n = "tab_models"
        self.models_text = tk.Text(fr, height=20, wrap="word")
        self.models_text.pack(fill="both", expand=True, padx=6, pady=6)
        self.models_text.config(state="disabled")

    def _tab_diag(self) -> None:
        fr = ttk.Frame(self.nb)
        self.nb.add(fr, text=self.t("tab_diag"))
        fr._i18n = "tab_diag"
        grid = ttk.Frame(fr)
        grid.pack(fill="x", padx=6, pady=6)
        self.diag_vars = {}
        rows = (("cpu", "cpu"), ("ram", "ram"), ("fps_cap", "fps_cap"),
                ("fps_an", "fps_an"), ("revision", "revision"),
                ("elements_n", "elements_n"), ("dropped", "dropped"),
                ("stop_lat", "stop_lat"))
        for i, (key, _alias) in enumerate(rows):
            self._label(grid, key).grid(row=i, column=0, sticky="w", padx=(0, 10))
            var = tk.StringVar(value=self.t("none"))
            self.diag_vars[key] = var
            ttk.Label(grid, textvariable=var).grid(row=i, column=1, sticky="w")
        self._label(fr, "errors").pack(anchor="w", padx=6)
        self.err_text = tk.Text(fr, height=10, wrap="word")
        self.err_text.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.err_text.config(state="disabled")

    # -- actions -------------------------------------------------------------
    def on_start(self) -> None:
        if self.runtime.status is HostStatus.STOPPED:
            self.runtime.start()
        else:
            self.runtime.stop()
        self._refresh_topbar()

    def on_pause(self) -> None:
        if self.runtime.status is HostStatus.CONTROLLED:
            self.runtime.resume()
        else:
            self.runtime.pause()
        self._refresh_topbar()

    def on_stop(self) -> None:
        self.runtime.stop()
        self._refresh_topbar()

    def on_pair(self) -> None:
        """Re-issue a fresh one-time pairing code (transport auto-starts
        with the app; this button only rotates the code)."""
        tp = self._transport
        if tp is None:
            self.status_var.set(f"ERROR: {self.t('transport_none')}")
            return
        code = tp.reissue_code()
        if not code:
            self.status_var.set(f"ERROR: {tp.error or self.t('transport_none')}")
            return
        self.status_var.set(f"{self.t('pairing')}: {code} ({tp.url})")
        self._agent_log.append(
            f"{time.strftime('%H:%M:%S')}  new code issued for {tp.url}")

    def _on_agent_session(self, info: dict) -> None:
        """Transport-thread hook: an agent session authenticated. Thread-safe
        by construction — only appends; rendering happens in _tick."""
        mark = " (first connection)" if info.get("paired_now") else ""
        self._agent_log.append(
            f"{time.strftime('%H:%M:%S')}  session {info.get('session_id', '')[:8]}…"
            f" token {info.get('token_id', '')[:8]}…{mark}")
        del self._agent_log[:-100]
        if info.get("paired_now"):
            # First connection after pairing — ask the owner (TЗ: подтверждение
            # первого подключения). Scheduled on the Tk thread: this hook runs
            # on the transport thread.
            try:
                self.after(0, lambda i=dict(info): self._confirm_first_connection(i))
            except Exception:
                pass

    def _confirm_first_connection(self, info: dict) -> None:
        """Modal allow/deny for the first connection; deny = revoke the token."""
        from tkinter import messagebox
        scopes = ", ".join(info.get("scopes", []) or [])
        allow = messagebox.askyesno(
            self.t("title"),
            f"{self.t('first_conn')}\n\n"
            f"session: {str(info.get('session_id', ''))[:12]}…\n"
            f"scopes: {scopes}\n\n{self.t('first_conn_ask')}",
            parent=self)
        if allow:
            self._agent_log.append(f"{time.strftime('%H:%M:%S')}  first connection confirmed")
        else:
            tp = self._transport
            if tp is not None and tp.server is not None:
                tp.server.tokens.revoke_token_id(info.get("token_id"))
            self._agent_log.append(f"{time.strftime('%H:%M:%S')}  first connection DENIED")

    def _render_agents(self) -> None:
        tp = self._transport
        tree = getattr(self, "agents_tree", None)
        if tree is None:
            return
        rows = []
        if tp is not None and tp.server is not None:
            try:
                rows = tp.server.tokens.list_tokens()
            except Exception:
                rows = []
        tree.delete(*tree.get_children())
        for r in rows:
            status = (self.t("status_revoked") if r["revoked"]
                      else self.t("status_expired") if r["expired"]
                      else self.t("status_active"))
            tree.insert("", "end", iid=r["token_id"], values=(
                r["token_id"][:16], ", ".join(r["scopes"]),
                r["expires_in_s"], status))
        if not rows:
            tree.insert("", "end", values=(self.t("no_agents"), "", "", ""))
        self.conn_text.config(state="normal")
        self.conn_text.delete("1.0", "end")
        self.conn_text.insert("1.0", "\n".join(reversed(self._agent_log[-30:]))
                              or self.t("none"))
        self.conn_text.config(state="disabled")

    def _revoke_selected(self) -> None:
        """Audit P0: instant access revocation from the host UI."""
        tp = self._transport
        sel = self.agents_tree.selection()
        if tp is None or tp.server is None or not sel:
            return
        for token_id in sel:
            tp.server.tokens.revoke_token_id(token_id)
            self._agent_log.append(
                f"{time.strftime('%H:%M:%S')}  access revoked for token {token_id[:8]}…")
        self._render_agents()

    def _show_mcp_json(self) -> None:
        """Ready-made client config: paste into the agent's MCP settings."""
        tp = self._transport
        if tp is None:
            return
        payload = tp.mcp_json()
        dlg = tk.Toplevel(self)
        dlg.title(self.t("mcp_json"))
        dlg.geometry("640x360")
        text = tk.Text(dlg, wrap="none")
        text.pack(fill="both", expand=True, padx=6, pady=6)
        text.insert("1.0", payload)
        text.config(state="disabled")

        def _copy() -> None:
            self.clipboard_clear()
            self.clipboard_append(payload)

        bar = ttk.Frame(dlg)
        bar.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(bar, text=self.t("copy"), command=_copy).pack(side="left")
        ttk.Button(bar, text=self.t("close_btn"),
                   command=dlg.destroy).pack(side="right")

    def _apply_network(self) -> None:
        """Re-point the transport (host/port/TLS). Remote binds require TLS —
        enforced by validate_bind; certificates are generated automatically."""
        tp = self._transport
        if tp is None:
            return
        host = self.net_host_var.get().strip() or "127.0.0.1"
        try:
            port = int(self.net_port_var.get().strip() or "8765")
        except ValueError:
            self.status_var.set("ERROR: port")
            return
        tls = bool(self.net_tls_var.get())
        try:
            tp.apply_network(host=host, port=port, tls=tls)
        except Exception as exc:
            self.status_var.set(f"ERROR: {exc}")
            return
        self._render_agents()

    def on_lang(self) -> None:
        self.lang = "en" if self.lang == "ru" else "ru"
        for tab in self.nb.tabs():
            key = _TAB_KEY.get(tab)
            if key:
                self.nb.tab(tab, text=self.t(key))
        self._retext(self)
        self.event_filter["values"] = [self.t("all")] + sorted(
            {e.get("type", "") for e in self._events})
        self.event_filter.set(self.t("all"))
        self._refresh_topbar()

    def on_video_toggle(self) -> None:
        self._video = bool(self.video_var.get())
        self.video_note.config(text=self.t("video_on") if self._video else self.t("video_off"))
        if self._video and self._video_thread is None:
            self._video_thread = _VideoLoop(self)
            self._video_thread.start()

    # -- polling --------------------------------------------------------------
    def _tick(self) -> None:
        try:
            self._refresh_topbar()
            self._render_state()
            self._render_events()
            self._render_agents()
            self._render_models()
            self._render_diag()
        except Exception:
            pass  # a diagnostic GUI must never kill the window
        self.after(250, self._tick)

    def _render_state(self) -> None:
        snap = self.runtime.snapshot()
        self.state_tree.delete(*self.state_tree.get_children())
        for el in snap.elements[:500]:
            b = el.bounds
            self.state_tree.insert("", "end", values=(
                el.id, el.role, el.label or "", f"{b.x},{b.y} {b.width}x{b.height}"))
        payload = json.dumps({"revision": snap.revision,
                              "elements": len(snap.elements)}, ensure_ascii=False)
        self.json_text.config(state="normal")
        self.json_text.delete("1.0", "end")
        self.json_text.insert("1.0", payload)
        self.json_text.config(state="disabled")

    def _render_events(self) -> None:
        try:
            batch = self.runtime.events_since(self._event_seq)
            self._events.extend(batch.get("events", []))
            self._event_seq = batch.get("sequence", self._event_seq)
            del self._events[:-500]
        except Exception:
            pass
        sel = self.event_filter.get()
        self.event_tree.delete(*self.event_tree.get_children())
        shown = 0
        for ev in reversed(self._events):
            if sel and sel != self.t("all") and ev.get("type") != sel:
                continue
            self.event_tree.insert("", "end", values=(
                time.strftime("%H:%M:%S", time.localtime(ev.get("created_at", time.time()))),
                ev.get("type", ""), json.dumps(ev.get("data", {}), ensure_ascii=False)[:160]))
            shown += 1
            if shown >= 300:
                break

    def _clear_events(self) -> None:
        self._events.clear()
        self.event_tree.delete(*self.event_tree.get_children())

    def _render_models(self) -> None:
        try:
            stats = self.runtime.stats()
        except Exception:
            return
        lines = [
            f"{self.t('ocr')}: enabled={stats.get('ocr_enabled')} {json.dumps(stats.get('ocr', {}), ensure_ascii=False)}",
            f"{self.t('grounding')}: {json.dumps(stats.get('grounding', {}), ensure_ascii=False)[:300]}",
            f"{self.t('bench')}: benchmarks/ (repo) — see docs/IMPLEMENTATION_STATUS.md",
        ]
        self.models_text.config(state="normal")
        self.models_text.delete("1.0", "end")
        self.models_text.insert("1.0", "\n".join(lines))
        self.models_text.config(state="disabled")

    def _render_diag(self) -> None:
        try:
            stats = self.runtime.stats()
        except Exception:
            return
        try:
            load = os.getloadavg()[0]
        except (OSError, AttributeError):
            # Windows: os.getloadavg отсутствует (P2-3 приёмка на ноуте)
            load = float("nan")
        ram = self.t("none")
        try:
            with open("/proc/meminfo") as fh:
                mem = {k.split(":")[0]: int(k.split(":")[1]) for k in
                       (l.strip() for l in fh) if ":" in k}
            ram = f"{(mem['MemTotal'] - mem['MemAvailable']) // 1024} / " \
                  f"{mem['MemTotal'] // 1024} MiB"
        except Exception:
            # Windows: GlobalMemoryStatusEx через ctypes (P2-3 приёмка на ноуте)
            try:
                import ctypes

                class _MSX(ctypes.Structure):
                    _fields_ = [("dwLength", ctypes.c_ulong),
                                ("dwMemoryLoad", ctypes.c_ulong),
                                ("ullTotalPhys", ctypes.c_ulonglong),
                                ("ullAvailPhys", ctypes.c_ulonglong),
                                ("ullTotalPageFile", ctypes.c_ulonglong),
                                ("ullAvailPageFile", ctypes.c_ulonglong),
                                ("ullTotalVirtual", ctypes.c_ulonglong),
                                ("ullAvailVirtual", ctypes.c_ulonglong),
                                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

                msx = _MSX()
                msx.dwLength = ctypes.sizeof(_MSX)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(msx))
                gib = 1024 ** 3
                ram = (f"{(msx.ullTotalPhys - msx.ullAvailPhys) // gib} / "
                       f"{msx.ullTotalPhys // gib} GiB")
            except Exception:
                pass
        vals = {
            "cpu": f"{load:.2f}",
            "ram": ram,
            "fps_cap": stats.get("capture", {}).get("fps_ema", self.t("none")),
            "fps_an": stats.get("analysis", {}).get("fps_ema", self.t("none")),
            "revision": stats.get("revision", self.t("none")),
            "elements_n": stats.get("elements", self.t("none")),
            "dropped": stats.get("elements_dropped_over_cap", self.t("none")),
            "stop_lat": stats.get("stop_latency_ms", self.t("none")),
        }
        for key, var in self.diag_vars.items():
            var.set(str(vals.get(key, self.t("none"))))
        errs = stats.get("errors", [])
        self.err_text.config(state="normal")
        self.err_text.delete("1.0", "end")
        self.err_text.insert("1.0", "\n".join(
            f"{time.strftime('%H:%M:%S', time.localtime(e.get('at', 0)))}  {e.get('message', '')}"
            for e in errs) or self.t("none"))
        self.err_text.config(state="disabled")

    def close(self) -> None:
        self._video = False
        if self._transport is not None:
            self._transport.stop()
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        self.destroy()


_TAB_KEY = {}  # tab widget -> i18n key, filled in _build_tabs


class _HostTransport:
    """Host-side transport, auto-started with the app (audit P0: one entry
    point — the user never runs GUI and server separately).

    Owns the token store, issues one-time pairing codes, reports agent
    sessions to the UI, and can be re-pointed at another host/port/TLS from
    the network settings (remote binds require TLS; certificates are
    generated automatically — no manual config)."""

    def __init__(self, runtime: HostRuntime, on_session=None, *,
                 host: str = "127.0.0.1", port: int = 8765,
                 tls: bool = False) -> None:
        from threemonkey.transport.auth import TokenStore
        self.runtime = runtime
        self._on_session_cb = on_session
        self._host = host
        self._port = port
        self._tls = tls
        self.tokens = TokenStore()
        self.code = ""
        self.url = ""
        self.error = ""
        self.server = None
        self._loop = None
        self._thread = None

    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.time() + 5
        while not (self.code or self.error) and time.time() < deadline:
            time.sleep(0.05)
        return not self.error

    def _make_server(self):
        from threemonkey.transport.server import TransportConfig, TransportServer
        cfg_kwargs = {}
        if self._tls:
            from threemonkey.transport.tls import ensure_app_cert
            cert, key = ensure_app_cert(_app_data_dir(), host=self._host)
            cfg_kwargs = {"certfile": str(cert), "keyfile": str(key)}
        return TransportServer(
            self.runtime, tokens=self.tokens,
            config=TransportConfig(host=self._host, port=self._port,
                                   **cfg_kwargs),
            on_session=self._hook)

    def _run(self) -> None:
        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            server = self._make_server()
            try:
                self._loop.run_until_complete(server.start())
            except OSError:
                # fixed port busy (e.g. second instance): fall back to an
                # ephemeral port instead of dying — zero-config wins
                if self._port == 0:
                    raise
                self._port = 0
                server = self._make_server()
                self._loop.run_until_complete(server.start())
            self.server = server
            self.code = server.pairing.issue()
            scheme = "wss" if self._tls else "ws"
            self.url = f"{scheme}://{self._host}:{server.port}"
            self._loop.run_forever()
        except Exception as exc:
            self.error = str(exc)

    def _hook(self, session, info: dict) -> None:
        if self._on_session_cb is not None:
            try:
                self._on_session_cb(info)
            except Exception:
                pass  # UI hook failures must never kill a session

    def reissue_code(self) -> str:
        if self.server is None:
            return ""
        code = self.server.pairing.issue()
        self.code = code
        return code

    def apply_network(self, *, host: str, port: int, tls: bool) -> None:
        """Stop, re-point and restart. Raises on invalid config (e.g. a
        remote bind without TLS — validate_bind refuses it)."""
        self.stop()
        self._host, self._port, self._tls = host, port, tls
        self.code = self.url = self.error = ""
        self.server = None
        if not self.start():
            raise RuntimeError(self.error or "transport failed to start")

    def mcp_json(self) -> str:
        """Ready-to-paste client config for threemonkey.integrations.mcp_bridge."""
        code = self.reissue_code() or self.code
        return json.dumps({
            "mcpServers": {
                "3monkey_vision": {
                    "command": "python",
                    "args": ["-m", "threemonkey.integrations.mcp_bridge"],
                    "env": {
                        "THREEMONKEY_URL": self.url,
                        "THREEMONKEY_PAIRING_CODE": code,
                    },
                }
            }
        }, ensure_ascii=False, indent=2)

    def stop(self) -> None:
        loop, server = self._loop, self.server
        if loop is None:
            return

        async def _shutdown():
            if server is not None:
                try:
                    await server.stop()
                except Exception:
                    pass

        try:
            fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
        except Exception:
            fut = None

        def _halt(_f=None):
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass

        if fut is not None:
            fut.add_done_callback(_halt)  # close sockets before halting
        else:
            _halt()


class _VideoLoop(threading.Thread):
    """Opt-in live frames on the Live tab; independent of the semantic engine."""

    def __init__(self, win: MainWindow) -> None:
        super().__init__(daemon=True)
        self.win = win

    def run(self) -> None:
        try:
            import mss
            import numpy as np
            from PIL import Image, ImageTk
        except Exception:
            self.win.video_var.set(False)
            self.win.video_note.config(text=self.win.t("video_nov"))
            return
        try:
            cap = mss.mss()
            mon = cap.monitors[1] if len(cap.monitors) > 1 else cap.monitors[0]
        except Exception:
            self.win.video_note.config(text=self.win.t("video_nov"))
            return
        while self.win._video:
            try:
                img = np.array(cap.grab(mon))
                pil = Image.fromarray(img[:, :, :3]).resize((940, 500))
                self._photo = ImageTk.PhotoImage(pil)
                self.win.after(0, self._draw, mon, img.shape)
            except Exception:
                break
            time.sleep(0.2)
        self.win._video_thread = None

    def _draw(self, mon, shape) -> None:
        win = self.win
        win.canvas.delete("all")
        win.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        try:
            snap = win.runtime.snapshot()
            if snap.elements and snap.displays:
                dw = snap.displays[0].width or 1
                dh = snap.displays[0].height or 1
                sx, sy = 940 / dw, 500 / dh
                for el in snap.elements[:200]:
                    b = el.bounds
                    x1, y1 = b.x * sx, b.y * sy
                    x2, y2 = (b.x + b.width) * sx, (b.y + b.height) * sy
                    win.canvas.create_rectangle(x1, y1, x2, y2, outline="#c5a059")
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="3monkey_vision main window")
    parser.add_argument("--mock", action="store_true",
                        help="scripted frames instead of real capture")
    args = parser.parse_args()

    from threemonkey.app import build_runtime
    runtime, cleanup, _note = build_runtime(args.mock, None)

    def shutdown():
        for fn in cleanup:
            try:
                fn()
            except Exception:
                pass
        runtime.shutdown()

    win = MainWindow(runtime)
    try:
        win.mainloop()
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())