"""P0 main-window gate: the window must build with an AUTO-STARTED transport
(server and GUI share one entry point), cycle Start/Stop against a mock
runtime, switch RU/EN, issue/rotate one-time pairing codes, manage authorized
agents (list/revoke) and produce a ready-made MCP JSON."""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
os.environ.setdefault("DISPLAY", ":99")
sys.path.insert(0, str(REPO / "desktop"))


def _display_ready() -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter
        probe = tkinter.Tk()
        probe.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_display_ready(), "no usable DISPLAY for Tk")
class MainWindowGateTests(unittest.TestCase):

    def _window(self):
        from threemonkey.app import build_runtime
        import main_window
        runtime, _cleanup, _note = build_runtime(mock=True, stop_file=None)
        # ephemeral transport port: tests must never fight over 8765
        win = main_window.MainWindow(runtime, transport_port=0)
        # Tk objects form reference cycles. If such a cycle is left for a
        # later GC, whichever thread collects it finalizes the Tcl interpreter
        # and aborts the process ("Tcl_AsyncDelete: async handler deleted by
        # the wrong thread" — ubuntu CI died this way inside a worker thread's
        # GC). So drop EVERY reference and collect right here, on the main
        # thread that created the interpreter. The holder is used because a
        # closure over `win` itself would keep the window alive during
        # gc.collect() and defeat the whole thing.
        holder = [win]

        def _cleanup_win():
            import gc
            holder[0].close()
            holder[0] = None
            gc.collect()

        self.addCleanup(_cleanup_win)
        return win

    def test_six_tabs_and_status_cycle(self):
        win = self._window()
        win.update()
        self.assertEqual(len(win.nb.tabs()), 6)
        self.assertEqual(win.runtime.status.value.upper(), "STOPPED")
        win.on_start()
        win.update()
        self.assertEqual(win.runtime.status.value.upper(), "OBSERVING")
        win.on_start()  # Start button acts as Stop while running
        win.update()
        self.assertEqual(win.runtime.status.value.upper(), "STOPPED")

    def test_transport_auto_starts_with_the_app(self):
        """Audit P0: the user must not run GUI and server separately —
        the transport is up (URL + one-time code) before any button press."""
        win = self._window()
        deadline = time.time() + 6
        while not getattr(win._transport, "url", "") and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        tp = win._transport
        self.assertTrue(tp.url, f"transport did not auto-start: {tp.error}")
        self.assertTrue(tp.url.startswith("ws://127.0.0.1:"))
        self.assertRegex(tp.code, r"^[0-9a-f]{16,}$")

    def test_language_switch_retexts(self):
        win = self._window()
        win.update()
        self.assertEqual(win.start_btn.cget("text"), "Старт")
        win.on_lang()
        win.update()
        self.assertEqual(win.start_btn.cget("text"), "Start")
        self.assertIn("Live", [win.nb.tab(t, "text") for t in win.nb.tabs()])
        self.assertIn("Agents", [win.nb.tab(t, "text") for t in win.nb.tabs()])

    def test_render_passes_do_not_raise(self):
        win = self._window()
        win.update()
        win._render_state()
        win._render_events()
        win._render_agents()
        win._render_models()
        win._render_diag()
        win.update()

    def test_pair_button_rotates_one_time_code(self):
        win = self._window()
        deadline = time.time() + 6
        while not getattr(win._transport, "code", "") and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        old = win._transport.code
        win.on_pair()
        new = win._transport.code
        self.assertTrue(new and new != old, "Pair must rotate the code")
        self.assertRegex(new, r"^[0-9a-f]{16,}$")
        self.assertTrue(win._transport.url.startswith("ws://127.0.0.1:"))

    def test_agents_tab_lists_issues_and_revokes(self):
        """Audit P0: authorized-agent management + access revocation."""
        win = self._window()
        tp = win._transport
        deadline = time.time() + 6
        while tp.server is None and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        self.assertIsNotNone(tp.server, "transport server never came up")
        server = tp.server
        from threemonkey.transport.auth import Scope
        raw, session = server.tokens.issue(
            [Scope.OBSERVE.value], ttl_seconds=120)
        win._render_agents()
        win.update()
        iids = win.agents_tree.get_children()
        self.assertIn(session.token_id, iids)
        # revoke through the UI action path
        win.agents_tree.selection_set(session.token_id)
        win._revoke_selected()
        win.update()
        listed = {r["token_id"]: r for r in server.tokens.list_tokens()}
        self.assertTrue(listed[session.token_id]["revoked"])
        # raw token must never surface in the UI
        tree_blob = " ".join(
            str(v) for iid in win.agents_tree.get_children()
            for v in win.agents_tree.item(iid, "values"))
        self.assertNotIn(raw, tree_blob)

    def test_mcp_json_is_ready_to_paste(self):
        win = self._window()
        tp = win._transport
        deadline = time.time() + 6
        while not tp.url and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        cfg = json.loads(tp.mcp_json())
        srv = cfg["mcpServers"]["3monkey_vision"]
        self.assertEqual(srv["args"], ["-m", "threemonkey.integrations.mcp_bridge"])
        self.assertEqual(srv["env"]["THREEMONKEY_URL"], tp.url)
        self.assertRegex(srv["env"]["THREEMONKEY_PAIRING_CODE"], r"^[0-9a-f]{16,}$")

    def test_remote_bind_without_tls_is_refused(self):
        """Audit rule: never expose an unauthenticated server externally —
        validate_bind must refuse 0.0.0.0 without TLS material."""
        win = self._window()
        tp = win._transport
        deadline = time.time() + 6
        while not tp.url and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        win.net_host_var.set("0.0.0.0")
        win.net_port_var.set("0")
        win.net_tls_var.set(False)
        win._apply_network()
        self.assertIn("ERROR", win.status_var.get())
        # restore a working loopback transport for the remaining assertions
        win.net_host_var.set("127.0.0.1")
        win.net_tls_var.set(False)
        win._apply_network()
        self.assertTrue(win._transport.url.startswith("ws://127.0.0.1:"))


    def test_first_connection_confirmation_deny_revokes_token(self):
        """TZ: подтверждение первого подключения — deny отзывает токен."""
        win = self._window()
        tp = win._transport
        deadline = time.time() + 6
        while tp.server is None and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        self.assertIsNotNone(tp.server)
        from threemonkey.transport.auth import Scope
        raw, session = tp.server.tokens.issue([Scope.OBSERVE.value], ttl_seconds=120)
        import tkinter.messagebox as mb
        orig = mb.askyesno
        mb.askyesno = lambda *a, **k: False
        try:
            win._confirm_first_connection({
                "session_id": session.session_id,
                "token_id": session.token_id,
                "scopes": list(session.scopes)})
        finally:
            mb.askyesno = orig
        listed = {r["token_id"]: r for r in tp.server.tokens.list_tokens()}
        self.assertTrue(listed[session.token_id]["revoked"])

if __name__ == "__main__":
    unittest.main()