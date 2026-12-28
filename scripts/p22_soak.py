"""P2-2 acceptance soak: 10 min real screen + driven activity.

Runs the full perception stack (MSS capture -> change detect -> cell grid ->
RapidOCR on changed cells only) on a live X11 desktop, drives activity via
xdotool, and records:
  - every cell_changed / element event with wall-clock time
  - event latency: pipeline took_ms + capture->emit delta (p95 gate < 1.5 s)
  - OCR invocations vs frames with no change (static cells => zero OCR work)

Usage: DISPLAY=:99 python3 scripts/p22_soak.py [minutes]
Output: JSON log at /tmp/p22_soak.json (or $P22_SOAK_OUT).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from threemonkey.io.mss_capture import MSSCapture  # noqa: E402
from threemonkey.perception.cells import CellConfig  # noqa: E402
from threemonkey.perception.changes import Frame  # noqa: E402
from threemonkey.perception.ocr import RapidOCRBackend  # noqa: E402
from threemonkey.perception.pipeline import PipelineConfig, VisionPipeline  # noqa: E402

OUT = Path(os.environ.get("P22_SOAK_OUT", "/tmp/p22_soak.json"))


class CountingOCR:
    """Wraps a backend; counts invocations and measures per-call time."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.calls = 0
        self.total_ms = 0.0

    def recognize(self, image):
        t0 = time.monotonic()
        out = self.inner.recognize(image)
        self.total_ms += (time.monotonic() - t0) * 1000
        self.calls += 1
        return out


class ActivityDriver:
    """Drives visible screen activity so the soak isn't a static screen.

    Spawns a tkinter window whose label text/color changes every few seconds
    (tk is installed; xterm is not).
    """

    def __init__(self):
        self.proc: subprocess.Popen | None = None

    _TK = (
        "import tkinter as tk, random\n"
        "r = tk.Tk(); r.title('p22-soak'); r.geometry('420x260+300+200')\n"
        "lbl = tk.Label(r, text='', font=('Monospace', 28), bg='#202020', fg='#C5A059')\n"
        "lbl.pack(expand=True, fill='both')\n"
        "i = 0\n"
        "def tick():\n"
        "    global i\n"
        "    i += 1\n"
        "    lbl.config(text=f'SOAK {i:04d}\\n' + 'x' * random.randint(1, 24))\n"
        "    r.after(1500, tick)\n"
        "tick(); r.mainloop()\n"
    )

    def start(self):
        env = dict(os.environ)
        self.proc = subprocess.Popen([sys.executable, "-c", self._TK],
                                     env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)

    def run(self):
        pass  # tkinter window drives changes itself; nothing to poke

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def main() -> int:
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    duration = minutes * 60
    capture = MSSCapture()
    disp = capture.displays()[0]
    ocr = CountingOCR(RapidOCRBackend())
    pipe = VisionPipeline(
        PipelineConfig(ocr_enabled=True, cells=CellConfig(), full_refresh_ms=0),
        ocr_backend=ocr,
    )
    driver = ActivityDriver()
    driver.start()

    log = {"started": time.time(), "minutes": minutes, "events": [],
           "frames": 0, "changed_frames": 0, "static_frames_no_ocr": 0,
           "ocr_calls": 0, "latencies_ms": []}
    t_end = time.time() + duration
    t_next_activity = time.time() + 2.0
    while time.time() < t_end:
        t0 = time.monotonic()
        shot = capture.grab(disp.id)
        img = np.frombuffer(shot.data, np.uint8).reshape(
            shot.height, shot.width, 3)[:, :, ::-1]
        res = pipe.process(Frame(0, shot.timestamp, img))
        log["frames"] += 1
        if res.change.rois:
            log["changed_frames"] += 1
        else:
            # no change AND no OCR this frame => static cells cost zero
            if not res.ocr_used:
                log["static_frames_no_ocr"] += 1
        now = time.monotonic()
        for ev in res.events:
            # latency gate: capture-to-emit for this event
            lat = (now - t0) * 1000
            log["latencies_ms"].append(round(lat, 1))
            log["events"].append({
                "t": round(time.time(), 3),
                "event": ev.get("event"),
                "cell_id": ev.get("cell_id"),
                "latency_ms": round(lat, 1),
                "pipeline_took_ms": res.took_ms,
            })
        if time.time() >= t_next_activity:
            try:
                driver.run()
            except Exception as exc:  # activity is best-effort
                log.setdefault("activity_errors", []).append(str(exc))
            t_next_activity = time.time() + 20.0
        elapsed = time.monotonic() - t0
        time.sleep(max(0.0, 0.1 - elapsed))  # ~10 fps

    log["ocr_calls"] = ocr.calls
    log["ocr_total_ms"] = round(ocr.total_ms, 1)
    lats = sorted(log.pop("latencies_ms"))
    if lats:
        log["latency_p95_ms"] = lats[int(len(lats) * 0.95) - 1]
        log["latency_max_ms"] = lats[-1]
    log["finished"] = time.time()
    driver.stop()
    log["verdict"] = {
        "p95_lt_1500ms": log.get("latency_p95_ms", 1e9) < 1500,
        "static_no_ocr": log["static_frames_no_ocr"] > 0,
    }
    OUT.write_text(json.dumps(log, ensure_ascii=False, indent=1))
    capture.close()
    print(json.dumps({k: v for k, v in log.items() if k != "events"},
                     ensure_ascii=False, indent=1))
    return 0 if all(log["verdict"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())