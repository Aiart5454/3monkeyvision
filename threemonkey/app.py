"""3monkey_vision host supervisor entry point (P1-3 packaging).

    python -m threemonkey.app [--mock] [--port N] [--stop-file PATH]

Foreground only: starts no background service, never autostarts, and the
transport refuses non-loopback binds without TLS (spec §10). In --mock
mode the whole chain runs on scripted frames + a recording motor; in real
mode the host observes through the platform capture adapter. The control
lane (P0-2) is opt-in via THREEMONKEY_CONTROL=1 on Windows: it wires
WindowsMotorBackend (SendInput) over the factory's guarded pointer +
consent gate; without the flag (or off Windows) the host stays
observing-only — never ship an unverified injection path in an installer.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path

from .host.config import HostConfig
from .transport.auth import TokenStore
from .transport.server import TransportConfig, TransportServer


def _demo_frame():
    """Scripted mock frame: black screen with two bright controls."""
    import numpy as np
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    img[60:100, 80:220] = (200, 200, 200)
    img[200:260, 300:420] = (180, 180, 180)
    return img


def _say(line: str) -> None:
    """Write one banner line to stdout when there is one.

    A windowed PyInstaller build (console=False) has no usable stdout:
    sys.stdout is None or carries an invalid handle -> OSError EINVAL on
    flush(). The host must not die because the banner cannot be printed.
    """
    stream = getattr(sys, "stdout", None)
    if stream is None:
        return
    try:
        stream.write(line + "\n")
        stream.flush()
    except Exception:
        pass


def build_runtime(mock: bool, stop_file: Path | None):
    """Return (runtime, cleanup_calls, mode_note). Raises IoError on
    unsupported/headless/Wayland-only real hosts — with guidance, never
    silently."""
    from .host.runtime import HostRuntime

    cfg = HostConfig()
    cfg.capture.fps = 30.0
    cfg.perception.change_detection_fps = 20.0

    if mock:
        from .host.mocks import FakeIndicator, MockCapture, MockMotor
        runtime = HostRuntime(
            cfg, capture=MockCapture([_demo_frame()]),
            motor=MockMotor(), indicator=FakeIndicator(),
        )
        return runtime, [], "mock (scripted frames, recording motor)"

    from .io import factory
    from .io.base import IoError
    from .io.indicator import Indicator, NullIndicator
    from .perception.ocr import make_backend
    # One indicator + ONE ConsentGate shared by policy, pointer and motor:
    # the lease must be granted on the same gate the pointer checks.
    ind_note = ""
    ind = Indicator()
    try:
        ind.start()
    except IoError as exc:
        # Tk unavailable (e.g. deb venv whose interpreter lacks tkinter):
        # degrade to observe-only instead of crashing the host. The gate
        # still refuses control — NullIndicator.show() raises ConsentError
        # ("no visible indicator -> no control", SECURITY.md). A real
        # control lane on Windows re-raises: there the indicator is bundled.
        if os.environ.get("THREEMONKEY_CONTROL") == "1" and sys.platform == "win32":
            raise
        ind = NullIndicator()
        ind_note = f"; indicator unavailable ({type(exc).__name__}) — observe-only"
    capture, pointer, gate, hotkey = factory.make_stack(
        stop_file=stop_file, indicator=ind)

    # Lane cleanup hooks (auto-labeler, captioner, ...). build_runtime
    # returns them alongside the base cleanup(); main() calls each.
    lane_cleanup: list = []

    def cleanup() -> None:
        for fn in (hotkey and hotkey.stop, gate.stop,
                   pointer.close, capture.close, ind.close):
            try:
                if fn is not None:
                    fn()
            except Exception:
                pass

    # Audit P0-3: real OCR backend wired into the runtime (lazy import,
    # honest degradation when rapidocr/weights are missing).
    ocr_backend = make_backend()
    ocr_note = ("; OCR: rapidocr" if ocr_backend is not None
                else "; OCR UNAVAILABLE — change detection only")

    # P0-2 control lane: opt-in via THREEMONKEY_CONTROL=1. On Windows the
    # motor backend wraps the factory's guarded pointer + consent gate;
    # lease/kill policy stays in the gate (base.ConsentGate), not here.
    motor = None
    control_note = ""
    if os.environ.get("THREEMONKEY_CONTROL") == "1":
        if sys.platform == "win32":
            from .io.windows_motor import WindowsMotorBackend
            motor = WindowsMotorBackend(pointer, gate)
            control_note = ("; control lane: WindowsMotorBackend (SendInput,"
                            " lease-gated via THREEMONKEY_CONTROL=1)")
        else:
            control_note = ("; THREEMONKEY_CONTROL=1 ignored on "
                            f"{sys.platform}: control lane is Windows-only")

    runtime = HostRuntime(cfg, capture=capture, motor=motor, indicator=ind,
                          gate=gate, ocr_backend=ocr_backend)
    # Grounding lane (owner audit §5): opt-in via THREEMONKEY_GROUNDING_DIR
    # pointing at a Florence-2 grounding checkpoint (grounding-v4). The
    # model loads lazily on the first GROUND call, so startup stays immediate.
    grounding_note = ""
    gdir = os.environ.get("THREEMONKEY_GROUNDING_DIR", "").strip()
    if gdir and runtime.grounding is None:
        try:
            from .host.grounding import GroundingService
            from .pointer.backend import Florence2Backend
            backend = Florence2Backend(
                model_dir=gdir,
                device=(os.environ.get("THREEMONKEY_GROUNDING_DEVICE", "")
                        .strip() or "cpu"),
            )
            runtime.grounding = GroundingService(
                backend, enabled=True,
                current_epoch=lambda: runtime._geometry_epoch,
            )
            grounding_note = f"; grounding: Florence-2 ({os.path.basename(gdir)})"
            # S2 streaming branch: continuous auto-refine lane.
            if (cfg.grounding.auto
                    or os.environ.get("THREEMONKEY_GROUNDING_AUTO", "").strip() == "1"):
                from .host.auto_label import AutoLabeler
                labeler = AutoLabeler(runtime, runtime.grounding,
                                      batch=cfg.grounding.auto_batch)
                runtime.auto_labeler = labeler
                labeler.start()
                lane_cleanup.append(labeler.stop)
                grounding_note += "; auto-label: on"
        except Exception as exc:  # noqa: BLE001 - honest degradation
            grounding_note = f"; grounding DISABLED: {type(exc).__name__}: {exc}"

    # P2-3 audio lane (SPEC_P2 §3 L3): opt-in via THREEMONKEY_AUDIO=1 with
    # THREEMONKEY_AUDIO_BIN (whisper-cli) and THREEMONKEY_AUDIO_MODEL (ggml).
    # Lazy + honest: missing binary/model degrades to unavailable, never crashes.
    audio_note = ""
    if os.environ.get("THREEMONKEY_AUDIO", "").strip() == "1":
        try:
            from .host.audio import AudioService, VadConfig, WhisperCliBackend
            from .protocol.events import EventType
            abin = os.environ.get("THREEMONKEY_AUDIO_BIN", "").strip()
            amodel = os.environ.get("THREEMONKEY_AUDIO_MODEL", "").strip()
            at = os.environ.get("THREEMONKEY_AUDIO_THREADS", "").strip()
            backend = WhisperCliBackend(
                binary=abin or cfg.audio.binary,
                model=amodel or cfg.audio.model,
                threads=int(at) if at else cfg.audio.threads,
                language=os.environ.get("THREEMONKEY_AUDIO_LANG", "").strip()
                         or cfg.audio.language,
            )
            if not backend.available():
                audio_note = "; audio DISABLED: whisper-cli/model not found"
            else:
                acfg = cfg.audio

                def _on_speech(segment):
                    runtime._emit(EventType.SPEECH_DETECTED, 0,
                                  {"segment_id": segment.segment_id,
                                   "audio_ms": round(segment.duration_ms, 1)})

                def _on_transcript(outcome):
                    if outcome.error:
                        runtime._emit(EventType.ERROR_DETECTED, 0,
                                      {"source_lane": "audio",
                                       "message": outcome.error})
                        return
                    runtime._emit(EventType.SPEECH_TRANSCRIPT, 0,
                                  {"segment_id": outcome.segment.segment_id,
                                   "text": outcome.text,
                                   "latency_ms": outcome.ms,
                                   "cpu_ms": outcome.cpu_ms,
                                   "cpu_measured": outcome.cpu_measured,
                                   "e2e_ms": outcome.e2e_ms})

                runtime.audio = AudioService(
                    backend, enabled=True,
                    vad=VadConfig(rms_threshold=acfg.vad_rms_threshold,
                                  min_speech_ms=acfg.vad_min_speech_ms,
                                  min_silence_ms=acfg.vad_min_silence_ms,
                                  pre_roll_ms=acfg.vad_pre_roll_ms,
                                  max_segment_s=acfg.vad_max_segment_s),
                    on_segment=_on_transcript, on_detected=_on_speech)
                runtime.audio.start_worker()  # recognition worker (live mode)
                audio_note = (f"; audio: whisper.cpp ({Path(amodel or acfg.model).name}"
                              f", {backend.threads}t)")
                # P2-3 task C: microphone capture. THREEMONKEY_AUDIO=1 only
                # prepares the service; opening the device needs a SEPARATE
                # explicit local consent (THREEMONKEY_MIC_CAPTURE=1) and the
                # visible indicator. Default: closed. No remote enable path.
                if os.environ.get("THREEMONKEY_MIC_CAPTURE", "").strip() == "1":
                    try:
                        from .io.mic_capture import LocalConsent, MicCapture
                        mic = MicCapture(runtime.audio,
                                         consent=LocalConsent(True),
                                         indicator=ind)
                        mic.start()
                        runtime.mic = mic
                        lane_cleanup.append(mic.stop)
                        lane_cleanup.append(runtime.audio.stop)
                        audio_note += "; mic: capturing (local consent)"
                    except Exception as mic_exc:  # noqa: BLE001 - honest
                        audio_note += (f"; mic DISABLED: "
                                       f"{type(mic_exc).__name__}: {mic_exc}")
                else:
                    audio_note += "; mic: closed (THREEMONKEY_MIC_CAPTURE=1 to open)"
        except Exception as exc:  # noqa: BLE001 - honest degradation
            audio_note = f"; audio DISABLED: {type(exc).__name__}: {exc}"

    # P2-4 caption lane (SPEC_P2 §3 L2): opt-in via THREEMONKEY_VLM=1.
    # Reuses the SAME Florence-2 checkpoint as grounding (no extra
    # weights); descriptions of changed cells, capped < 500 tokens.
    vlm_note = ""
    if os.environ.get("THREEMONKEY_VLM", "").strip() == "1":
        try:
            from .host.caption import CaptionService
            from .protocol.events import EventType as _ET
            vdir = (os.environ.get("THREEMONKEY_VLM_DIR", "").strip()
                    or os.environ.get("THREEMONKEY_GROUNDING_DIR", "").strip())
            if not vdir:
                vlm_note = "; vlm DISABLED: THREEMONKEY_VLM_DIR/_GROUNDING_DIR not set"
            elif not Path(vdir).is_dir():
                vlm_note = f"; vlm DISABLED: model dir not found: {vdir}"
            else:
                from .pointer.backend import Florence2Backend
                ccfg = cfg.caption
                backend = Florence2Backend(
                    model_dir=vdir,
                    device=(os.environ.get("THREEMONKEY_GROUNDING_DEVICE", "").strip()
                            or "cpu"))

                def _on_caption(payload):
                    if payload.get("error"):
                        runtime._emit(_ET.ERROR_DETECTED, 0,
                                      {"source_lane": "caption",
                                       "message": payload["error"]})
                        return
                    runtime._emit(_ET.CELL_DESCRIBED, 0, dict(payload))

                runtime.captioner = CaptionService(
                    backend,
                    cooldown_s=float(os.environ.get("THREEMONKEY_VLM_COOLDOWN", "")
                                     or ccfg.cooldown_s),
                    batch=int(os.environ.get("THREEMONKEY_VLM_BATCH", "")
                              or ccfg.batch),
                    max_tokens=max(1, min(int(os.environ.get(
                        "THREEMONKEY_VLM_MAX_TOKENS", "") or ccfg.max_tokens),
                        499)),  # SPEC_P2: < 500 tokens, structurally
                    emit=_on_caption)
                runtime.captioner.start()
                lane_cleanup.append(runtime.captioner.stop)
                vlm_note = f"; vlm: Florence-2 captions ({Path(vdir).name})"
        except Exception as exc:  # noqa: BLE001 - honest degradation
            vlm_note = f"; vlm DISABLED: {type(exc).__name__}: {exc}"
    note = (("real capture; observing only" if motor is None
             else "real capture; control lane active")
            + control_note + ind_note + ocr_note + grounding_note + audio_note
            + vlm_note)
    return runtime, [cleanup, *lane_cleanup], note


async def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="3monkey-vision",
        description="3monkey_vision host supervisor (foreground, loopback)",
    )
    parser.add_argument("--mock", action="store_true",
                        help="scripted frames + recording motor (no GUI needed)")
    parser.add_argument("--port", type=int, default=8765,
                        help="transport port (0 = ephemeral)")
    parser.add_argument("--stop-file", default="",
                        help="path whose existence halts the host (kill switch)")
    args = parser.parse_args(argv)

    stop_file = Path(args.stop_file) if args.stop_file else None
    runtime, cleanup, mode_note = build_runtime(args.mock, stop_file)

    tokens = TokenStore()
    server = TransportServer(
        runtime, tokens=tokens,
        config=TransportConfig(port=args.port),  # loopback default; TLS gate enforced
    )
    await server.start()
    code = server.pairing.issue()
    url = f"ws://127.0.0.1:{server.port}"

    _say("3monkey_vision host")
    _say(f"  mode:      {mode_note}")
    _say(f"  transport: {url}")
    _say(f"  pairing code (one-time): {code}")
    _say("  MCP bridge credentials (env, never CLI):")
    _say(f"    THREEMONKEY_URL={url}")
    _say(f"    THREEMONKEY_PAIRING_CODE={code}")
    _say("  remote access: wss:// with certificate over LAN/Tailscale;")
    _say("    non-loopback binds without TLS are refused.")
    if not args.mock and os.environ.get("THREEMONKEY_CONTROL") != "1":
        _say("  NOTE: observing only; set THREEMONKEY_CONTROL=1 to enable"
             " the control lane (Windows).")
    _say("  Ctrl+C stops the host.")

    runtime.start()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass  # e.g. Windows proactor without add_signal_handler
    try:
        while not stopped.is_set():
            if stop_file is not None and stop_file.exists():
                break
            if runtime.status.name == "STOPPED":
                break
            try:
                await asyncio.wait_for(stopped.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                continue  # poll tick — the host must stay up, not exit
    finally:
        await server.stop()
        runtime.stop()
        for fn in cleanup:
            fn()
    return 0


def main() -> int:
    try:
        return asyncio.run(run())
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # IoError guidance etc. — clear text, no traceback
        stream = getattr(sys, "stderr", None)
        try:
            if stream is not None:
                stream.write(f"error: {exc}\n")
                stream.flush()
        except Exception:
            pass
        return 2


if __name__ == "__main__":
    raise SystemExit(main())