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
    },
}

STATUS_COLORS = {
    "STOPPED": "#888888", "OBSERVING": "#2e7d32", "CONTROLLED": "#c62828",
    "PAUSED": "#f9a825", "ERROR": "#b71c1c",
}


_TAB_BUILDERS = (
    ("_tab_live", "tab_live"), ("_tab_state", "tab_state"),
    ("_tab_events", "tab_events"), ("_tab_models", "tab_models"),
    ("_tab_diag", "tab_diag"),
)


class MainWindow(tk.Tk):
    def __init__(self, runtime: HostRuntime, lang: str = "ru") -> None:
        super().__init__()
        self.runtime = runtime
        self.lang = lang
        self._event_seq = 0
        self._video = False
        self._video_thread = None
        self._transport = None  # lazy pairing server thread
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
        """One-time pairing code from a loopback transport server (lazy)."""
        if self._transport is None:
            try:
                self._transport = _PairingServer(self.runtime)
                self._transport.start()
            except Exception as exc:
                self.status_var.set(f"ERROR: {exc}")
                return
        self.status_var.set(f"{self.t('pairing')}: {self._transport.code} "
                            f"({self._transport.url})")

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
        except OSError:
            load = float("nan")
        ram = self.t("none")
        try:
            with open("/proc/meminfo") as fh:
                mem = {k.split(":")[0]: int(k.split(":")[1]) for k in
                       (l.strip() for l in fh) if ":" in k}
            ram = f"{(mem['MemTotal'] - mem['MemAvailable']) // 1024} / " \
                  f"{mem['MemTotal'] // 1024} MiB"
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


class _PairingServer:
    """Loopback transport server for the Pair button (opt-in, foreground)."""

    def __init__(self, runtime: HostRuntime) -> None:
        from threemonkey.transport.auth import TokenStore
        from threemonkey.transport.server import TransportConfig, TransportServer
        self._asyncio = asyncio
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        server = TransportServer(runtime, tokens=TokenStore(),
                                 config=TransportConfig(port=0))
        self._start_coro = server
        self.code = ""
        self.url = ""

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        server = self._start_coro
        self._loop.run_until_complete(server.start())
        self.code = server.pairing.issue()
        self.url = f"ws://127.0.0.1:{server.port}"
        self._loop.run_forever()

    def start(self) -> None:
        self._thread.start()
        deadline = time.time() + 5
        while not self.code and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass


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