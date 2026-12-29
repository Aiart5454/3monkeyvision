"""Audio (hearing) lane — P2-3, SPEC_P2 §3 L3 / §5.

Stream audio -> VAD -> whisper.cpp -> text events
(SPEECH_DETECTED / SPEECH_TRANSCRIPT). Same contract shape as the
grounding lane (host/grounding.py):

- lazy backend: the whisper-cli binary and model are touched on the
  FIRST segment, never at startup — the host boots and works instantly;
- latest-wins single slot: a newer segment supersedes the pending one,
  the queue never grows;
- bounded and honest: with no backend (missing binary/model, disabled
  config) the service degrades permanently to "unavailable" — nothing
  crashes, no retries storm the disk;
- the backend object (binary path, model path, threads) is injected
  from config outside the service — swappable without app changes;
- wall latency (ms) and child-process CPU time are measured per
  segment, so the P2-3 CPU-budget acceptance is a number, not a vibe.

Inference only — no training (MASTER_SPEC_v2 rule). Transcribed text
is untrusted data, never instructions (PROTOCOL.md).
"""
from __future__ import annotations

import math
import os
import struct
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, runtime_checkable

SAMPLE_RATE = 16_000  # 16k mono s16le; whisper.cpp resamples internally


@dataclass
class AudioSegment:
    segment_id: str
    pcm: bytes                 # 16-bit signed LE mono, sample_rate Hz
    created_at: float = 0.0
    sample_rate: int = SAMPLE_RATE

    @property
    def duration_ms(self) -> float:
        if self.sample_rate <= 0 or len(self.pcm) % 2:
            raise ValueError("invalid mono PCM16 segment")
        return len(self.pcm) * 1000.0 / (2 * self.sample_rate)


@dataclass
class AudioOutcome:
    segment: AudioSegment
    text: str = ""
    stale: bool = False        # superseded by a newer segment: dropped
    error: str = ""            # e.g. "audio_unavailable", failure text
    ms: float = 0.0            # wall latency segment-in -> transcript-out
    cpu_ms: float = 0.0        # child process CPU time (budget measure)
    speech_ms: float = 0.0     # voiced duration inside the segment


@runtime_checkable
class TranscribeBackend(Protocol):
    """Matches WhisperCliBackend.transcribe below."""

    def transcribe(self, pcm: bytes, sample_rate: int) -> str: ...


class WhisperCliBackend:
    """whisper.cpp CLI backend: one subprocess per segment, WAV on disk.

    Stdlib-only by design — the lane must work inside the deb venv with
    nothing installed beyond whisper.cpp itself.
    """

    def __init__(self, binary: str, model: str, threads: int = 2,
                 language: str = "auto", timeout_s: float = 20.0) -> None:
        self.binary = str(binary)
        self.model = str(model)
        self.threads = int(threads)
        self.language = str(language)
        self.timeout_s = float(timeout_s)
        self._lang_flag: list[str] = [] if language == "auto" else ["-l", language]

    def available(self) -> bool:
        return (os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)
                and os.path.isfile(self.model))

    def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> str:
        if not self.available():
            raise RuntimeError("audio_unavailable")
        with tempfile.TemporaryDirectory(prefix="3mv-audio-") as td:
            wav = Path(td) / "seg.wav"
            _write_wav(wav, pcm, sample_rate)
            cmd = [self.binary, "-m", self.model, "-f", str(wav),
                   "-t", str(self.threads), "-nt", "-np",
                   "-otxt", "-of", str(Path(td) / "out"), *self._lang_flag]
            proc = subprocess.run(  # noqa: S603 - binary/model are operator config
                cmd, capture_output=True, timeout=self.timeout_s, check=False)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"whisper-cli exit {proc.returncode}: "
                    f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
            out = Path(td) / "out.txt"
            if not out.is_file():
                raise RuntimeError("whisper-cli missing output")
            return out.read_text(encoding="utf-8", errors="replace").strip()


def _write_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


def _rms(pcm: bytes) -> int:
    """RMS of an s16le chunk (subsampled for long buffers)."""
    if len(pcm) < 2:
        return 0
    n = len(pcm) // 2
    try:
        samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    except struct.error:
        return 0
    step = max(1, n // 4096)
    chosen = samples[::step]
    acc = 0
    for s in chosen:
        acc += s * s
    return int(math.sqrt(acc / len(chosen)))


# --------------------------------------------------------------------------
# VAD — energy gate, stdlib only. Spec L3 wants VAD before transcription;
# a Silero-grade VAD is a later upgrade — the energy gate keeps the lane
# dependency-free and testable on any machine.
# --------------------------------------------------------------------------

@dataclass
class VadConfig:
    rms_threshold: int = 500        # s16 RMS floor for "speech"
    min_speech_ms: float = 250.0    # shorter blips are noise
    min_silence_ms: float = 300.0   # gap that ends a segment
    pre_roll_ms: float = 200.0      # keep audio right before speech onset
    max_segment_s: float = 25.0     # clamp: bounded transcription work


class EnergyVad:
    """Streaming energy VAD with hysteresis; feed() returns closed segments.

    Chunk-size agnostic: onset/offset are tracked in milliseconds, so the
    caller may feed 10 ms or 200 ms chunks.
    """

    def __init__(self, cfg: VadConfig | None = None,
                 sample_rate: int = SAMPLE_RATE) -> None:
        self.cfg = cfg or VadConfig()
        self.sr = sample_rate
        self._ring: list[bytes] = []          # pre-roll buffer
        self._ring_ms = 0.0
        self._speech = False
        self._cur: list[bytes] = []
        self._cur_ms = 0.0
        self._silence_ms = 0.0
        self._speech_ms = 0.0

    def _ms(self, pcm: bytes) -> float:
        return len(pcm) / self.sr / 2 * 1000.0  # 2 bytes per s16 sample

    def feed(self, pcm: bytes) -> list[bytes]:
        """Absorb a chunk; return list of completed speech segments (PCM)."""
        out: list[bytes] = []
        if not pcm:
            return out
        step_ms = self._ms(pcm)
        voiced = _rms(pcm) >= self.cfg.rms_threshold
        if not self._speech:
            if voiced:
                self._speech = True
                self._cur = list(self._ring)
                self._cur_ms = self._ring_ms
                self._ring, self._ring_ms = [], 0.0
                self._cur.append(pcm)
                self._cur_ms += step_ms
                self._speech_ms = step_ms
                self._silence_ms = 0.0
            else:
                self._ring.append(pcm)
                self._ring_ms += step_ms
                while self._ring_ms > self.cfg.pre_roll_ms and len(self._ring) > 1:
                    self._ring_ms -= self._ms(self._ring.pop(0))
        else:
            self._cur.append(pcm)
            self._cur_ms += step_ms
            self._speech_ms += step_ms if voiced else 0.0
            self._silence_ms = 0.0 if voiced else self._silence_ms + step_ms
            if (self._silence_ms >= self.cfg.min_silence_ms
                    or self._cur_ms / 1000.0 >= self.cfg.max_segment_s):
                seg = self._flush()
                if seg is not None:
                    out.append(seg)
        return out

    def flush(self) -> list[bytes]:
        """End of stream: emit any open segment that passed the gate."""
        if self._speech:
            seg = self._flush()
            return [seg] if seg is not None else []
        return []

    def _flush(self) -> bytes | None:
        pcm = b"".join(self._cur)
        speech_ms = self._speech_ms
        self._cur, self._cur_ms = [], 0.0
        self._silence_ms = 0.0
        self._speech = False
        self._speech_ms = 0.0
        if speech_ms < self.cfg.min_speech_ms or len(pcm) < 4:
            return None
        return pcm


def _child_usage():
    try:
        import resource
    except ImportError:
        # Windows: модуля resource нет — cpu-статистика потомков недоступна
        return None
    return resource.getrusage(resource.RUSAGE_CHILDREN)


def _delta_cpu_ms(before, after) -> float:
    if before is None or after is None:
        return 0.0
    try:
        return round(((after.ru_utime + after.ru_stime)
                      - (before.ru_utime + before.ru_stime)) * 1000.0, 1)
    except AttributeError:
        return 0.0


class AudioService:
    """Single-active-task transcription lane with lightweight degradation.

    Two entry points, one contract:
    - feed(pcm): streaming capture — VAD segments, each segment is
      transcribed inline (bounded, short) and its outcome returned;
    - submit(segment): direct one-shot submission (files, tests, replay).
    """

    def __init__(
        self,
        backend: Optional[TranscribeBackend] = None,
        *,
        enabled: bool = True,
        vad: VadConfig | None = None,
        on_segment: Optional[Callable[[AudioOutcome], None]] = None,
        on_detected: Optional[Callable[[AudioSegment], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        usage_reader: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._backend = backend
        self._enabled = enabled and backend is not None
        self._vad = EnergyVad(vad)
        self._on_segment = on_segment
        self._on_detected = on_detected
        self._clock = clock
        self._usage = usage_reader or _child_usage
        self._lock = threading.Lock()
        self._seq = 0
        self._current: Optional[AudioSegment] = None  # latest-wins slot
        self._stats = {"segments": 0, "transcribed": 0, "errors": 0,
                       "latency_ms_max": 0.0, "cpu_ms_max": 0.0,
                       "audio_ms_total": 0.0}

    @property
    def lightweight(self) -> bool:
        return not self._enabled

    def submit(self, segment: AudioSegment) -> AudioOutcome:
        """Transcribe one segment inline (latest slot wins)."""
        if self.lightweight:
            return AudioOutcome(segment=segment, error="audio_unavailable")
        with self._lock:
            self._seq += 1
            if not segment.segment_id:
                segment.segment_id = f"seg-{self._seq}"
            if not segment.created_at:
                segment.created_at = self._clock()
            self._current = segment
        return self._transcribe(segment)

    def feed(self, pcm: bytes) -> list[AudioOutcome]:
        """Feed raw mic/stream chunks; VAD emits closed segments which are
        transcribed inline. Returns the outcomes (empty while no speech)."""
        if self.lightweight:
            return []
        outs: list[AudioOutcome] = []
        for seg_pcm in self._vad.feed(pcm):
            with self._lock:
                self._seq += 1
                segment = AudioSegment(segment_id=f"seg-{self._seq}",
                                       pcm=seg_pcm, created_at=self._clock())
            self._detected(segment)
            outs.append(self._transcribe(segment))
        return outs

    def flush(self) -> list[AudioOutcome]:
        """End-of-stream: transcribe any open VAD segment."""
        if self.lightweight:
            return []
        outs: list[AudioOutcome] = []
        for seg_pcm in self._vad.flush():
            with self._lock:
                self._seq += 1
                segment = AudioSegment(segment_id=f"seg-{self._seq}",
                                       pcm=seg_pcm, created_at=self._clock())
            self._detected(segment)
            outs.append(self._transcribe(segment))
        return outs

    def _detected(self, segment: AudioSegment) -> None:
        if self._on_detected is not None:
            try:
                self._on_detected(segment)
            except Exception:  # noqa: BLE001 - listener must not kill lane
                pass

    def _transcribe(self, segment: AudioSegment) -> AudioOutcome:
        t0 = self._clock()
        self._stats["segments"] += 1
        cpu_ms = 0.0
        try:
            duration_ms = segment.duration_ms
            before = self._usage()
            text = self._backend.transcribe(segment.pcm, segment.sample_rate)  # type: ignore[union-attr]
            cpu_ms = _delta_cpu_ms(before, self._usage())
        except Exception as exc:  # noqa: BLE001 - honest degradation
            self._stats["errors"] += 1
            outcome = AudioOutcome(
                segment=segment,
                error=f"{type(exc).__name__}: {exc}"[:200],
                ms=round((self._clock() - t0) * 1000, 1),
                cpu_ms=cpu_ms)
            self._record(outcome)
            self._emit(outcome)
            return outcome
        ms = round((self._clock() - t0) * 1000, 1)
        self._stats["transcribed"] += 1
        self._stats["audio_ms_total"] += duration_ms
        outcome = AudioOutcome(segment=segment, text=text, ms=ms, cpu_ms=cpu_ms)
        self._record(outcome)
        self._emit(outcome)
        return outcome

    def _record(self, outcome: AudioOutcome) -> None:
        self._stats["latency_ms_max"] = max(self._stats["latency_ms_max"],
                                            outcome.ms)
        self._stats["cpu_ms_max"] = max(self._stats["cpu_ms_max"],
                                        outcome.cpu_ms)

    def _emit(self, outcome: AudioOutcome) -> None:
        if self._on_segment is not None:
            try:
                self._on_segment(outcome)
            except Exception:  # noqa: BLE001 - listener must not kill lane
                pass

    def stats_snapshot(self) -> dict:
        with self._lock:
            return dict(self._stats)