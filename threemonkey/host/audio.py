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
import sys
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
    speech_end_at: float = 0.0  # monotonic ts of the last voiced block (P2-3 e2e)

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
    cpu_measured: bool = False  # False = no data (Windows: no resource module)
    speech_ms: float = 0.0     # voiced duration inside the segment
    e2e_ms: float = 0.0        # last voiced block -> event published (P2-3)


@runtime_checkable
class TranscribeBackend(Protocol):
    """Matches WhisperCliBackend.transcribe below."""

    def transcribe(self, pcm: bytes, sample_rate: int) -> str: ...


class WhisperCliBackend:
    """whisper.cpp CLI backend: one subprocess per segment, WAV on disk.

    Stdlib-only by design — the lane must work inside the deb venv with
    nothing installed beyond whisper.cpp itself. The running subprocess is
    tracked so ``cancel()`` can terminate a hung engine on stop().
    """

    def __init__(self, binary: str, model: str, threads: int = 2,
                 language: str = "auto", timeout_s: float = 20.0) -> None:
        self.binary = str(binary)
        self.model = str(model)
        self.threads = int(threads)
        self.language = str(language)
        self.timeout_s = float(timeout_s)
        self._lang_flag: list[str] = [] if language == "auto" else ["-l", language]
        self._proc_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self.last_cpu_ms: Optional[float] = None  # Windows GetProcessTimes

    def available(self) -> bool:
        return (os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)
                and os.path.isfile(self.model))

    def cancel(self) -> None:
        """Terminate the running whisper-cli process, bounded (best effort)."""
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            _terminate_proc(proc)

    def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> str:
        if not self.available():
            raise RuntimeError("audio_unavailable")
        with tempfile.TemporaryDirectory(prefix="3mv-audio-") as td:
            wav = Path(td) / "seg.wav"
            _write_wav(wav, pcm, sample_rate)
            cmd = [self.binary, "-m", self.model, "-f", str(wav),
                   "-t", str(self.threads), "-nt", "-np",
                   "-otxt", "-of", str(Path(td) / "out"), *self._lang_flag]
            proc = subprocess.Popen(  # noqa: S603 - binary/model are operator config
                cmd, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
            with self._proc_lock:
                self._proc = proc
            try:
                stderr = proc.communicate(timeout=self.timeout_s)[1]
            except subprocess.TimeoutExpired:
                _terminate_proc(proc)
                proc.communicate()  # reap; TemporaryDirectory cleanup follows
                raise RuntimeError(
                    f"whisper-cli timeout after {self.timeout_s:.0f}s")
            finally:
                with self._proc_lock:
                    if self._proc is proc:
                        self._proc = None
            self.last_cpu_ms = _win_child_cpu_ms(proc)  # None off Windows
            if proc.returncode != 0:
                raise RuntimeError(
                    f"whisper-cli exit {proc.returncode}: "
                    f"{(stderr or b'').decode('utf-8', 'replace')[:200]}")
            out = Path(td) / "out.txt"
            if not out.is_file():
                raise RuntimeError("whisper-cli missing output")
            return out.read_text(encoding="utf-8", errors="replace").strip()


def _terminate_proc(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001 - best effort cancel
        return
    try:
        proc.wait(timeout=1.0)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _win_child_cpu_ms(proc: subprocess.Popen) -> Optional[float]:
    """CPU time (user+kernel, ms) of one specific child process.

    Windows only, via GetProcessTimes on the still-open process handle
    (read before the Popen object is collected). Returns None elsewhere or
    on any failure — the caller reports "no data", never a fabricated 0.0.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        creation = FILETIME()
        exit_ = FILETIME()
        kernel = FILETIME()
        user = FILETIME()
        ok = ctypes.windll.kernel32.GetProcessTimes(  # type: ignore[attr-defined]
            wintypes.HANDLE(proc._handle),  # noqa: SLF001 - still open post-wait
            ctypes.byref(creation), ctypes.byref(exit_),
            ctypes.byref(kernel), ctypes.byref(user))
        if not ok:
            return None

        def _ft100ns(f: FILETIME) -> int:
            return (f.dwHighDateTime << 32) | f.dwLowDateTime

        return round((_ft100ns(kernel) + _ft100ns(user)) / 10000.0, 1)
    except Exception:  # noqa: BLE001 - best effort; None = no data
        return None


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
                 sample_rate: int = SAMPLE_RATE,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.cfg = cfg or VadConfig()
        self.sr = sample_rate
        self._clock = clock
        self._ring: list[bytes] = []          # pre-roll buffer
        self._ring_ms = 0.0
        self._speech = False
        self._cur: list[bytes] = []
        self._cur_ms = 0.0
        self._silence_ms = 0.0
        self._speech_ms = 0.0
        self._last_voiced_at = 0.0  # monotonic ts of last voiced block (P2-3)

    @property
    def last_voiced_at(self) -> float:
        return self._last_voiced_at

    def reset(self) -> None:
        """Discontinuity (input gap): drop the open segment WITHOUT flushing.

        Non-contiguous chunks must never be stitched into one segment, so a
        gap discards the partial one; the pre-roll ring is cleared too.
        """
        self._cur, self._cur_ms = [], 0.0
        self._silence_ms = 0.0
        self._speech = False
        self._speech_ms = 0.0
        self._ring, self._ring_ms = [], 0.0
        self._last_voiced_at = 0.0

    def _ms(self, pcm: bytes) -> float:
        return len(pcm) / self.sr / 2 * 1000.0  # 2 bytes per s16 sample

    def feed(self, pcm: bytes) -> list[bytes]:
        """Absorb a chunk; return list of completed speech segments (PCM)."""
        out: list[bytes] = []
        if not pcm:
            return out
        step_ms = self._ms(pcm)
        voiced = _rms(pcm) >= self.cfg.rms_threshold
        if voiced:
            self._last_voiced_at = self._clock()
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


def _delta_cpu_ms2(before, after) -> tuple[float, bool]:
    """(cpu_ms, measured). measured=False means "no data" — never a fake 0.0."""
    if before is None or after is None:
        return 0.0, False
    try:
        return round(((after.ru_utime + after.ru_stime)
                      - (before.ru_utime + before.ru_stime)) * 1000.0, 1), True
    except AttributeError:
        return 0.0, False


class AudioService:
    """Single-active-task transcription lane with lightweight degradation.

    Synchronous contract (kept for files, tests, replay):
    - submit(segment): one-shot submission -> AudioOutcome;
    - feed(pcm) / flush(): streaming chunks -> VAD -> outcomes, in order.

    One service instance allows ONE active engine call: every path takes the
    same engine slot (bounded acquire with engine_timeout_s, "engine_busy"
    error otherwise). State locks are never held across model inference,
    process waits or listener calls.

    Separate asynchronous path for live streams (mic capture, P2-3 task C):
    - start_worker() spawns one recognition worker;
    - offer(segment) keeps a single pending slot — the next completed segment
      replaces the pending one and bumps the "replaced" counter (individual
      PCM chunks are never dropped by this rule);
    - feed_async(pcm) = VAD feed -> offer (latest-wins recognition);
    - stop(timeout) is idempotent: refuses new offers, clears pending, wakes
      the worker, cancels the owned engine process, joins with a bounded wait.
      A generation number protects publication: results of a previous session
      are dropped, not emitted.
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
        engine_timeout_s: float = 30.0,
    ) -> None:
        self._backend = backend
        self._enabled = enabled and backend is not None
        self._vad = EnergyVad(vad, clock=clock)
        self._on_segment = on_segment
        self._on_detected = on_detected
        self._clock = clock
        self._usage = usage_reader or _child_usage
        self._engine_timeout_s = engine_timeout_s
        self._lock = threading.Lock()          # short critical sections only
        self._engine_slot = threading.Lock()   # ONE active engine call
        self._seq = 0
        self._current: Optional[AudioSegment] = None  # latest-wins slot
        self._stats = {"segments": 0, "transcribed": 0, "errors": 0,
                       "latency_ms_max": 0.0, "cpu_ms_max": 0.0,
                       "audio_ms_total": 0.0, "replaced": 0}
        # async live path (declared here so take()/offer() never race init)
        self._cv = threading.Condition()
        self._pending: Optional[AudioSegment] = None
        self._stopping = False
        self._generation = 0
        self._worker: Optional[threading.Thread] = None

    @property
    def lightweight(self) -> bool:
        return not self._enabled

    # ------------------------------------------------------------------ sync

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
        transcribed inline, in order. Returns the outcomes (empty while no
        speech). The VAD has a single owner: the caller of feed()/flush()."""
        if self.lightweight:
            return []
        return [self._transcribe(self._new_segment(p))
                for p in self._vad.feed(pcm)]

    def flush(self) -> list[AudioOutcome]:
        """End-of-stream: transcribe any open VAD segment."""
        if self.lightweight:
            return []
        return [self._transcribe(self._new_segment(p))
                for p in self._vad.flush()]

    def _new_segment(self, seg_pcm: bytes) -> AudioSegment:
        with self._lock:
            self._seq += 1
            segment = AudioSegment(segment_id=f"seg-{self._seq}",
                                   pcm=seg_pcm, created_at=self._clock(),
                                   speech_end_at=self._vad.last_voiced_at)
        self._detected(segment)
        return segment

    def mark_gap(self) -> None:
        """Input discontinuity: drop the open VAD segment WITHOUT flushing
        (non-contiguous chunks must not be stitched)."""
        self._vad.reset()

    # ------------------------------------------------------------------ async

    def start_worker(self) -> None:
        """Start (or reuse) the single recognition worker for live mode."""
        with self._cv:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopping = False
            self._generation += 1
            gen = self._generation
            self._worker = threading.Thread(
                target=self._worker_loop, args=(gen,),
                name="3mv-audio", daemon=True)
            self._worker.start()

    def offer(self, segment: AudioSegment) -> bool:
        """Latest-wins pending slot for live mode. Returns False when the
        service is stopping. Replacing a pending segment bumps "replaced"."""
        with self._cv:
            if self._stopping:
                return False
            if self._pending is not None:
                self._pending = segment
                with self._lock:
                    self._stats["replaced"] += 1
                self._cv.notify()
                return True
            self._pending = segment
            self._cv.notify()
            return True

    def take(self) -> Optional[AudioSegment]:
        """Worker side: wait for a pending segment or the stop signal."""
        with self._cv:
            self._cv.wait_for(lambda: self._stopping or self._pending is not None)
            if self._stopping:
                return None
            item, self._pending = self._pending, None
            return item

    def feed_async(self, pcm: bytes) -> None:
        """Live path: VAD segments go to the single pending slot (no inline
        recognition). Outcomes arrive via on_segment. Caller owns the VAD."""
        if self.lightweight:
            return
        for seg_pcm in self._vad.feed(pcm):
            self.offer(self._new_segment(seg_pcm))

    def _worker_loop(self, gen: int) -> None:
        while True:
            segment = self.take()
            if segment is None:
                return
            self._transcribe(segment, generation=gen)

    def stop(self, timeout: float = 5.0) -> None:
        """Idempotent stop: refuse offers, clear pending, wake worker, cancel
        the owned engine process, join with bounded wait, bump generation."""
        with self._cv:
            self._stopping = True
            self._pending = None
            self._generation += 1  # BEFORE cancel: in-flight results are stale
            self._cv.notify_all()
        cancel = getattr(self._backend, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001 - best-effort cancel
                pass
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)
        with self._cv:
            self._worker = None

    # ------------------------------------------------------------- shared core

    def _detected(self, segment: AudioSegment) -> None:
        if self._on_detected is not None:
            try:
                self._on_detected(segment)
            except Exception:  # noqa: BLE001 - listener must not kill lane
                pass

    def _transcribe(self, segment: AudioSegment,
                    generation: Optional[int] = None) -> AudioOutcome:
        t0 = self._clock()
        with self._lock:
            self._stats["segments"] += 1
        # ONE engine slot for every path; bounded wait, state lock NOT held
        if not self._engine_slot.acquire(timeout=self._engine_timeout_s):
            return self._finish(segment, "", f"engine_busy after "
                                             f"{self._engine_timeout_s:.0f}s",
                                0.0, False, t0, generation)
        cpu_ms, measured = 0.0, False
        try:
            before = self._usage()
            text = self._backend.transcribe(segment.pcm, segment.sample_rate)  # type: ignore[union-attr]
            cpu_ms, measured = _delta_cpu_ms2(before, self._usage())
            if not measured:
                bcpu = getattr(self._backend, "last_cpu_ms", None)
                if bcpu is not None:
                    cpu_ms, measured = float(bcpu), True  # e.g. GetProcessTimes
        except Exception as exc:  # noqa: BLE001 - honest degradation
            self._engine_slot.release()
            return self._finish(segment, "", f"{type(exc).__name__}: {exc}"[:200],
                                cpu_ms, measured, t0, generation)
        self._engine_slot.release()
        return self._finish(segment, text, "", cpu_ms, measured, t0, generation)

    def _finish(self, segment: AudioSegment, text: str, error: str,
                cpu_ms: float, measured: bool, t0: float,
                generation: Optional[int]) -> AudioOutcome:
        ms = round((self._clock() - t0) * 1000, 1)
        e2e_ms = 0.0
        if segment.speech_end_at > 0.0:
            e2e_ms = round(max(0.0, (self._clock() - segment.speech_end_at)
                               * 1000.0), 1)
        if generation is not None and generation != self._generation:
            # previous session's result: drop, publish nothing
            return AudioOutcome(segment=segment, error="superseded",
                                ms=ms, cpu_ms=cpu_ms, cpu_measured=measured,
                                e2e_ms=e2e_ms)
        try:
            duration_ms = segment.duration_ms
        except ValueError as exc:
            error = str(exc)
        if error:
            with self._lock:
                self._stats["errors"] += 1
        else:
            with self._lock:
                self._stats["transcribed"] += 1
                self._stats["audio_ms_total"] += duration_ms
        outcome = AudioOutcome(segment=segment, text=text, error=error, ms=ms,
                               cpu_ms=cpu_ms, cpu_measured=measured,
                               speech_ms=0.0, e2e_ms=e2e_ms)
        self._record(outcome)
        self._emit(outcome)  # never under a state lock (listener re-entry)
        return outcome

    def _record(self, outcome: AudioOutcome) -> None:
        with self._lock:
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
            snap = dict(self._stats)
        with self._cv:
            snap["pending"] = self._pending is not None
        return snap
