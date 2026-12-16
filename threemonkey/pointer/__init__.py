"""Pointer lane: instruction -> grounded coordinates -> mouse action chunk.

Wire-compatible with the Dexter-1 VLA protocol (vendored in _protocol/, see
_protocol/PROVENANCE.md), so dexter-client-based tools (e.g. Freefall) can
drive it. Backed by the project's Florence-2 grounding model (grounding-v4).

Usage:
    python -m threemonkey.pointer --model-dir /path/to/grounding-v4
"""
from threemonkey.pointer.backend import Florence2Backend, GroundingResult
from threemonkey.pointer.runner import (
    ChunkConfig,
    bbox_center,
    synthesize_click_chunk,
)
from threemonkey.pointer.server import PointerServer, ServerTuning

__all__ = [
    "ChunkConfig",
    "Florence2Backend",
    "GroundingResult",
    "PointerServer",
    "ServerTuning",
    "bbox_center",
    "synthesize_click_chunk",
]