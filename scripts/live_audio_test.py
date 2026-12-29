#!/usr/bin/env python3
"""P2-3 live acceptance: whisper.cpp audio lane on a real machine.

Feeds real speech (jfk.wav, 11 s) through EnergyVad -> AudioService ->
WhisperCliBackend and checks the SPEC_P2 acceptance criteria:

- speech -> text event (SPEECH_TRANSCRIPT payload) produced;
- per-segment wall latency < 2000 ms;
- CPU budget measured (child-process CPU ms, RSS not tracked here);
- model small (laptop-class) by default; large-v3-turbo is EVO-X2-only.

Env:
  THREEMONKEY_TEST_WHISPER_BIN  (default ~/whisper.cpp/build/bin/whisper-cli)
  THREEMONKEY_TEST_WHISPER_MODEL(default ~/models/whisper/ggml-small.bin)
  THREEMONKEY_TEST_AUDIO_WAV    (default ~/whisper.cpp/samples/jfk.wav)
Exit code 0 = acceptance passed.
"""
from __future__ import annotations

import os
import math
import sys
import time
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from threemonkey.host.audio import (AudioSegment, AudioService,  # noqa: E402
                                    VadConfig, WhisperCliBackend)
from threemonkey.protocol.events import Event, EventType  # noqa: E402

BIN = os.environ.get("THREEMONKEY_TEST_WHISPER_BIN",
                     str(Path.home() / "whisper.cpp/build/bin/whisper-cli"))
MODEL = os.environ.get("THREEMONKEY_TEST_WHISPER_MODEL",
                       str(Path.home() / "models/whisper/ggml-small.bin"))
WAV = os.environ.get("THREEMONKEY_TEST_AUDIO_WAV",
                     str(Path.home() / "whisper.cpp/samples/jfk.wav"))
RATE = 16000
LATENCY_BUDGET_MS = 2000.0


def load_wav_mono16k(path: str) -> bytes:
    import numpy as np

    with wave.open(path, "rb") as wf:
        sr, ch, n = wf.getframerate(), wf.getnchannels(), wf.getnframes()
        if (ch not in (1, 2) or wf.getsampwidth() != 2 or not n
                or wf.getcomptype() != "NONE" or not 8000 <= sr <= 192000):
            raise ValueError("expected nonempty PCM16 mono/stereo WAV, 8–192 kHz")
        pcm = wf.readframes(n)
    if len(pcm) != n * ch * 2:
        raise ValueError("truncated WAV")
    samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, ch).mean(axis=1)
    if sr != RATE:
        from scipy.signal import resample_poly
        g = math.gcd(sr, RATE)
        samples = resample_poly(samples, RATE // g, sr // g)
    return np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()


def main() -> int:
    backend = WhisperCliBackend(BIN, MODEL, threads=4)
    if not backend.available():
        print(f"FAIL: binary/model missing: {BIN} / {MODEL}")
        return 2
    print(f"bin:   {BIN}")
    print(f"model: {MODEL} ({Path(MODEL).stat().st_size/1e6:.0f} MB)")

    events: list[Event] = []
    svc = AudioService(
        backend,
        vad=VadConfig(rms_threshold=300, min_speech_ms=250,
                      min_silence_ms=400, pre_roll_ms=200,
                      max_segment_s=25),
        on_detected=lambda seg: events.append(
            Event.make(EventType.SPEECH_DETECTED, 0,
                       segment_id=seg.segment_id)),
        on_segment=lambda out: events.append(
            Event.make(EventType.SPEECH_TRANSCRIPT, 0,
                       segment_id=out.segment.segment_id, text=out.text,
                       latency_ms=out.ms, cpu_ms=out.cpu_ms,
                       error=out.error)),
    )

    try:
        pcm = load_wav_mono16k(WAV)
    except (OSError, EOFError, ValueError, wave.Error, ImportError) as exc:
        print(f"FAIL: WAV input or dependency: {exc}")
        return 2
    dur_s = len(pcm) / 2 / RATE
    print(f"audio: {WAV} ({dur_s:.1f} s, 16k mono)")

    # stream it in 200 ms chunks like a mic would
    chunk = int(RATE * 0.2) * 2
    t_start = time.monotonic()
    first_event_ms: float | None = None
    for i in range(0, len(pcm), chunk):
        svc.feed(pcm[i:i+chunk])
    svc.flush()
    total_s = time.monotonic() - t_start

    transcripts = [e for e in events if e.event == EventType.SPEECH_TRANSCRIPT]
    detected = [e for e in events if e.event == EventType.SPEECH_DETECTED]
    # total_s can round to 0.0 on fast machines with tiny fixtures (stub
    # backend + <1 s wav): guard the realtime ratio instead of dividing.
    ratio = dur_s / total_s if total_s > 0 else float("inf")
    print(f"\nevents: detected={len(detected)} transcripts={len(transcripts)} "
          f"wall={total_s:.2f} s for {dur_s:.1f} s audio "
          f"({ratio:.1f}x realtime)")
    for e in transcripts:
        d = e.data
        print(f"  [{d.get('latency_ms')} ms wall | {d.get('cpu_ms')} ms cpu] "
              f"{d.get('text', '')[:80]}")
        if first_event_ms is None:
            first_event_ms = d.get("latency_ms")

    st = svc.stats_snapshot()
    print(f"\nstats: {st}")
    ok = True
    if not transcripts:
        print("FAIL: no transcript events")
        ok = False
    for e in transcripts:
        d = e.data
        if d.get("error"):
            print(f"FAIL: transcript errored: {d['error']}")
            ok = False
        if not str(d.get("text") or "").strip():
            print("FAIL: empty transcript for speech fixture")
            ok = False
        lat = d.get("latency_ms", 1e9)
        if not math.isfinite(lat) or not 0 <= lat < LATENCY_BUDGET_MS:
            print(f"FAIL: latency {lat} ms >= {LATENCY_BUDGET_MS} ms budget")
            ok = False
    if ok:
        print(f"\nP2-3_ACCEPTANCE_OK: {len(transcripts)} transcript(s), "
              f"max latency {st['latency_ms_max']} ms, "
              f"max cpu {st['cpu_ms_max']} ms, "
              f"{ratio:.1f}x realtime")
    else:
        print("\nP2-3_ACCEPTANCE_FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())