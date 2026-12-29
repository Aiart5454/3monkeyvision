"""P2-2 приёмка v2: verify-клики в headed-сессии + токен-экономика снапшота.

verify = функциональное подтверждение: клик по «Один/Плюс/Два/Равно»,
результат «Отображать как 3» прочитан из UIA-дерева (ноль скриншотов).
Экономия: default vs compact vs compact+interactive_only vs skeleton.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/home/gmk/3monkeyvision-repo")
sys.path.insert(0, str(REPO))

from threemonkey.integrations.agent_desktop import AgentDesktopBridge, AgentDesktopError

LOCAL_PORT = 18877
SSH_KEY = str(Path.home() / ".ssh" / "id_ed25519_windows")
LAPTOP = "артём@100.125.42.0"


def open_tunnel() -> subprocess.Popen:
    proc = subprocess.Popen(
        ["ssh", "-i", SSH_KEY, "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
         "-o", "ExitOnForwardFailure=yes", "-N",
         "-L", f"{LOCAL_PORT}:127.0.0.1:8877", LAPTOP],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        try:
            socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=2).close()
            return proc
        except OSError:
            time.sleep(0.5)
    proc.kill()
    raise AgentDesktopError("cannot reach relay through tunnel")


def main() -> int:
    tunnel = open_tunnel()
    try:
        bridge = AgentDesktopBridge.connect(port=LOCAL_PORT, timeout=20)

        # --- 1. чистое состояние: закрыть все калькуляторы ---
        try:
            subprocess.run(
                ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", LAPTOP,
                 "taskkill /f /im CalculatorApp.exe >nul 2>&1 & "
                 "taskkill /f /im Calculator.exe >nul 2>&1"],
                capture_output=True, timeout=30)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)

        # --- 2. запуск + клики ---
        launch = bridge.call("desktop_launch", {"app": "calc.exe"})
        pid = (launch.get("data") or {}).get("pid")
        print(f"launch: pid={pid}")
        time.sleep(3)

        results = {}
        for name in ("Один", "Плюс", "Два", "Равно"):
            hit = bridge.find_by_name(name, app="CalculatorApp")
            if not hit:
                results[name] = "NOT_FOUND"
                continue
            res = bridge.click(hit["ref_id"])
            step = ((res.get("data") or {}).get("steps") or [{}])[0]
            results[name] = (f"delivered={step.get('outcome')}/"
                             f"verified={step.get('verified')}")
            time.sleep(0.8)
        print("--- клики (headed-сессия, live-монитор) ---")
        for k, v in results.items():
            print(f"  {k}: {v}")

        # --- 3. verify результата из UIA ---
        time.sleep(1)
        result = bridge.find_by_name("Отображать как 3", app="CalculatorApp")
        print(f"\nverify 'Отображать как 3': {'FOUND' if result else 'NOT FOUND'}")

        # --- 4. токен-экономика снапшота ---
        print("\n--- снапшот CalculatorApp ---")
        modes = {
            "default": {},
            "compact": {"compact": True},
            "compact+i": {"compact": True, "interactive_only": True},
            "skeleton": {"skeleton": True},
            "compact+i+d3": {"compact": True, "interactive_only": True,
                             "max_depth": 3},
        }
        sizes = {}
        for label, opts in modes.items():
            s = bridge.call("desktop_snapshot", dict({"app": "CalculatorApp"}, **opts))
            raw = json.dumps(s, ensure_ascii=False)
            # считаем только полезную нагрузку (data), не обёртку MCP
            payload = json.dumps(s.get("data", s), ensure_ascii=False)
            sizes[label] = (len(payload), max(1, len(payload) // 4))
            print(f"  {label:14s}: {len(payload):6d} симв., ~{sizes[label][1]:5d} токенов")

        base = sizes["default"][1]
        best = min(sizes.values(), key=lambda x: x[1])
        saving = 100 * (base - best[1]) // base if base else 0
        print(f"  лучшая экономия: {saving}% ({best[1]} токенов vs {base})")

        # --- 5. cleanup ---
        try:
            subprocess.run(
                ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", LAPTOP,
                 "taskkill /f /im CalculatorApp.exe >nul 2>&1"],
                capture_output=True, timeout=30)
        except Exception:  # noqa: BLE001
            pass

        ok = (all("succeeded" in str(v) for v in results.values())
              and result is not None
              and saving >= 50)
        print("\nP2-2_ACCEPTANCE_" + ("OK" if ok else "FAIL"))
        return 0 if ok else 1
    finally:
        tunnel.kill()


if __name__ == "__main__":
    raise SystemExit(main())