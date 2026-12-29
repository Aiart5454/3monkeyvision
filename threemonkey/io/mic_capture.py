"""Microphone capture adapter (P2-3, task C) — opt-in, local consent only.

Pipeline: source -> bounded PCM queue -> VAD (AudioService.feed_async) ->
single pending slot -> engine worker -> standard runtime events.

Consent model:
- ``THREEMONKEY_AUDIO=1`` only prepares the audio *service*;
- opening the device requires a SEPARATE explicit local consent (an object
  with ``.granted`` set by the operator, e.g. ``THREEMONKEY_MIC_CAPTURE=1``
  wired in app.py) AND a visible indicator;
- by default the microphone is closed; there is no remote enable path.

The device callback only copies bytes and enqueues (bounded, non-blocking).
Overflow counts drops and marks a discontinuity so the VAD never stitches
non-contiguous chunks into one segment. No whisper, disk or Tk calls happen
on the callback thread.

Stop order (local stop / consent revoke / shutdown):
1. forbid publication and capture (``_closing`` flag),
2. stop the source,
3. drain and clear queues, reset VAD WITHOUT flushing,
4. join worker threads (bounded).

``app.py`` calls ``runtime.stop()`` before lane cleanup, so cleanup must not
depend on a live runtime. Partial startup registers cleanup as it goes.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from .base import ConsentError, IoError

SAMPLE_RATE = 16_000
BLOCK_SAMPLES = 320          # 20 ms @ 16 kHz mono s16le
QUEUE_BLOCKS = 25            # 0.5 s of slack before drops are counted


@runtime_checkable
class MicSource(Protocol):
    """Swappable microphone source (real device or test fake)."""

    def start(self, on_pcm: Callable[[bytes], None]) -> None: ...

    def stop(self) -> None: ...


class SoundDeviceMicSource:
    """sounddevice RawInputStream: int16, mono, 16 kHz, 320-sample blocks.

    sounddevice is an extra — imported lazily so the package starts without
    it. A device that refuses the format raises IoError with the reason and
    only the audio lane is disabled (never the whole host).
    """

    def __init__(self, samplerate: int = SAMPLE_RATE,
                 blocksize: int = BLOCK_SAMPLES) -> None:
        self.samplerate = samplerate
        self.blocksize = blocksize
        self._stream: Any = None

    def start(self, on_pcm: Callable[[bytes], None]) -> None:
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise IoError(
                "sounddevice not installed: microphone capture unavailable "
                "(pip install sounddevice)") from exc

        def _callback(indata, frames, time_info, status):  # noqa: ANN001
            # device thread: copy bytes ONLY, never block, never transcribe
            on_pcm(bytes(indata))

        try:
            self._stream = sd.RawInputStream(
                samplerate=self.samplerate, channels=1, dtype="int16",
                blocksize=self.blocksize, callback=_callback)
            self._stream.start()
        except Exception as exc:
            self._stream = None
            raise IoError(f"microphone device refused capture: {exc}") from exc

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
        except Exception:  # noqa: BLE001 - best effort
            pass
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - best effort
            pass


class MicCapture:
    """Bounded-queue microphone adapter in front of an AudioService.

    Parameters
    ----------
    service: AudioService
        Owner of the VAD and the engine; ``mark_gap()`` is used on overflow.
    source: MicSource
        Injectable for tests (fake tone/silence sources).
    consent: object with ``.granted``
        Explicit LOCAL consent. None or not-granted -> ConsentError on start.
    indicator: io.base.Indicator or None
        Must be visible while the device is open; reflects real device state.
    """

    def __init__(self, service, *, source: Optional[MicSource] = None,
                 consent: Optional[Any] = None,
                 indicator: Optional[Any] = None,
                 queue_blocks: int = QUEUE_BLOCKS) -> None:
        self._service = service
        self._source: MicSource = source or SoundDeviceMicSource()
        self._consent = consent
        self._indicator = indicator
        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue(
            maxsize=queue_blocks)
        self._thread: Optional[threading.Thread] = None
        self._closing = False          # step 1 of stop: forbid publication
        self._started = False
        self.drops = 0                 # overflowed blocks (counted, honest)
        self.gaps = 0                  # discontinuities marked into the VAD
        self.blocks = 0                # blocks delivered to the service

    # -- lifecycle ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._started and not self._closing

    def start(self) -> None:
        if self._started and self._thread is not None \
                and self._thread.is_alive():
            return  # idempotent
        # Restart after stop() is a NEW session: consent + indicator are
        # re-checked below, the closing flag only guards the old one.
        self._closing = False
        if self._consent is None or not getattr(self._consent, "granted", False):
            raise ConsentError(
                "microphone requires explicit local consent "
                "(THREEMONKEY_MIC_CAPTURE=1 on the host)")
        if self._indicator is None:
            raise ConsentError(
                "no visible indicator: microphone capture refused")
        # order matters: source first, then indicator, then worker — so a
        # failure anywhere leaves nothing half-open (cleanup registered below)
        self._source.start(self._on_pcm)
        try:
            self._indicator.show()
        except Exception as exc:  # noqa: BLE001
            self._safe_source_stop()
            raise IoError(f"indicator failed to show: {exc}") from exc
        self._started = True
        self._thread = threading.Thread(target=self._run,
                                        name="3mv-mic", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Idempotent. Order: forbid -> source stop -> drain/clear -> join."""
        self._closing = True                      # 1. publication forbidden
        self._safe_source_stop()                  # 2. source down
        self._drain_and_reset()                   # 3. queues + VAD, no flush
        thread = self._thread                     # 4. threads out
        self._thread = None
        self._started = False
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if self._indicator is not None:
            try:
                self._indicator.hide()
            except Exception:  # noqa: BLE001 - best effort
                pass

    # -- internals ---------------------------------------------------------

    def _on_pcm(self, data: bytes) -> None:
        """Device callback: copy + bounded enqueue ONLY."""
        if self._closing:
            return
        self.blocks += 1
        try:
            self._q.put_nowait(bytes(data))
        except queue.Full:
            self.drops += 1
            self._mark_gap()

    def _mark_gap(self) -> None:
        """Overflow: tell the service the stream is discontinuous."""
        self.gaps += 1
        mark = getattr(self._service, "mark_gap", None)
        if callable(mark):
            try:
                mark()
            except Exception:  # noqa: BLE001 - lane must survive
                pass

    def _run(self) -> None:
        while not self._closing:
            try:
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None or self._closing:
                break
            try:
                self._service.feed_async(item)
            except Exception:  # noqa: BLE001 - honest degradation, lane lives
                pass

    def _safe_source_stop(self) -> None:
        try:
            self._source.stop()
        except Exception:  # noqa: BLE001 - best effort
            pass

    def _drain_and_reset(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        # VAD reset WITHOUT flush: an open partial segment must not be
        # transcribed from non-contiguous or half-captured audio
        reset = getattr(self._service, "mark_gap", None)
        if callable(reset):
            try:
                reset()
            except Exception:  # noqa: BLE001
                pass

    def stats(self) -> dict:
        return {"running": self.running, "blocks": self.blocks,
                "drops": self.drops, "gaps": self.gaps,
                "queued": self._q.qsize()}


class LocalConsent:
    """Explicit local consent object: granted only by an operator flag."""

    def __init__(self, granted: bool) -> None:
        self.granted = bool(granted)