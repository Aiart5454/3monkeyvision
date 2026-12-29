"""Host configuration — exact defaults from MASTER_SPEC_v2 §3-4.

These are initial targets, not measured results; adjust only on the
basis of measurements. TOML is optional — defaults are usable as-is.
Parse with tomllib (stdlib, Python 3.11+).
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class CaptureConfig:
    fps: float = 20.0            # target frame rate
    queue_size: int = 1          # frame queue, latest-wins
    stale_frame_ms: float = 500.0  # frames older than this are dropped


@dataclass
class PerceptionConfig:
    change_detection_fps: float = 10.0
    full_refresh_ms: float = 5000.0
    max_elements: int = 512      # hard scene cap; never accumulate unbounded
    cells: bool = True           # L1 cell grid: OCR only on changed cells


@dataclass
class OcrConfig:
    asynchronous: bool = True
    workers: int = 1
    queue_size: int = 2          # coalesced job queue (drop-oldest)
    min_confidence: float = 0.65
    max_rois: int = 8            # OCR budget per frame, largest ROIs first
    debounce_ms: float = 180.0


@dataclass
class TrackingConfig:
    match_iou: float = 0.30
    ambiguous_iou: float = 0.60
    confirmed_absence_count: int = 2


@dataclass
class MotorConfig:
    control_hz: float = 30.0
    click_hold_ms: int = 60
    command_timeout_ms: int = 5000
    verification_timeout_ms: int = 3000
    max_retries: int = 1         # transient injection failures only
    max_commands_per_session: int = 1024
    max_queued: int = 64         # bounded command queue
    max_scroll_steps: int = 20   # clamp per scroll command


@dataclass
class EventsConfig:
    buffer_size: int = 256


@dataclass
class SafetyConfig:
    emergency_stop_target_ms: int = 200
    require_local_consent: bool = True
    require_visible_indicator: bool = True


@dataclass
class ResourcesConfig:
    target_ram_mb: int = 2048
    cpu_first: bool = True
    inference_threads: int = 2


@dataclass
class GroundingConfig:
    """Grounding-v4 (Florence-2) lane — owner audit 17.12.2026 §5.

    Disabled by default = lightweight geometry-only mode. model_dir points
    at swappable weights: replacing the weights needs no app rebuild.
    """
    enabled: bool = False
    model_dir: str = ""
    device: str = "cpu"
    max_new_tokens: int = 16
    timeout_ms: int = 5000
    # S2 streaming branch: continuous auto-refine lane (THREEMONKEY_GROUNDING_AUTO=1)
    auto: bool = False
    auto_batch: int = 3  # max elements refined per scene update


@dataclass
class CaptionConfig:
    """P2-4 VLM cell-description lane (SPEC_P2 §3 L2, §5).

    Uses the SAME Florence-2 checkpoint as grounding-v4 (no extra
    weights); token cap is structural (< 500). Disabled by default.
    """
    enabled: bool = False
    cooldown_s: float = 30.0   # per-cell re-description cooldown
    batch: int = 2             # bounded descriptions per scene update
    max_tokens: int = 96       # hard cap; never above MAX_DESCRIPTION_TOKENS


@dataclass
class AudioConfig:
    """P2-3 audio/hearing lane (SPEC_P2 §3 L3, §5).

    Disabled by default; whisper.cpp binary + model are operator config,
    swappable without app rebuild. Latency/CPU measured per segment.
    """
    enabled: bool = False
    binary: str = ""            # whisper-cli (or compatible) executable
    model: str = ""             # ggml-*.bin (small/base recommended for laptops)
    threads: int = 2            # cpu_first: bound inference threads
    language: str = "auto"
    timeout_ms: int = 20000
    # VAD (energy gate) — SPEC P2-3 acceptance: speech -> event < 2 s
    vad_rms_threshold: int = 500
    vad_min_speech_ms: float = 250.0
    vad_min_silence_ms: float = 300.0
    vad_pre_roll_ms: float = 200.0
    vad_max_segment_s: float = 25.0


@dataclass
class HostConfig:
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    perception: PerceptionConfig = field(default_factory=PerceptionConfig)
    ocr: OcrConfig = field(default_factory=OcrConfig)
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    motor: MotorConfig = field(default_factory=MotorConfig)
    events: EventsConfig = field(default_factory=EventsConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    resources: ResourcesConfig = field(default_factory=ResourcesConfig)
    grounding: GroundingConfig = field(default_factory=GroundingConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    caption: CaptionConfig = field(default_factory=CaptionConfig)
    device_id: str = "3mv-host"
    lease_seconds: float = 60.0  # control lease lifetime; must be renewed

    _SECTIONS = {
        "capture": CaptureConfig,
        "perception": PerceptionConfig,
        "ocr": OcrConfig,
        "tracking": TrackingConfig,
        "motor": MotorConfig,
        "events": EventsConfig,
        "safety": SafetyConfig,
        "resources": ResourcesConfig,
        "grounding": GroundingConfig,
        "audio": AudioConfig,
        "caption": CaptionConfig,
    }

    @classmethod
    def from_toml(cls, path: str | Path) -> "HostConfig":
        """Parse a TOML config; unknown sections/keys are rejected loudly.

        The normal user never edits this file (MASTER_SPEC_v2 §9); it
        exists for diagnostics and reproducible test rigs.
        """
        with open(path, "rb") as fh:
            raw: dict[str, Any] = tomllib.load(fh)
        known = set(cls._SECTIONS) | {"device_id", "lease_seconds"}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown config sections/keys: {sorted(unknown)}")
        kwargs: dict[str, Any] = {}
        for name, klass in cls._SECTIONS.items():
            section = raw.get(name)
            if section is None:
                continue
            if not isinstance(section, dict):
                raise ValueError(f"config section {name!r} must be a table")
            fields = {f for f in klass.__dataclass_fields__}
            bad = set(section) - fields
            if bad:
                raise ValueError(f"config section {name!r} has unknown keys: {sorted(bad)}")
            kwargs[name] = klass(**section)
        if "device_id" in raw:
            kwargs["device_id"] = str(raw["device_id"])
        if "lease_seconds" in raw:
            kwargs["lease_seconds"] = float(raw["lease_seconds"])
        return cls(**kwargs)