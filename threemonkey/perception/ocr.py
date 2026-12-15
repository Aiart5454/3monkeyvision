"""OCR adapter (T0 decision: RapidOCR PP-OCRv5 eslav mobile, ONNXRuntime).

The backend is injected, so tests and the zero-dep core never need the model.
RapidOCRBackend is imported lazily and fails honestly (OCRUnavailable) when
the package or model is missing — no fabricated text, ever.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np

from threemonkey.protocol.state import Bounds


class OCRUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class TextBlock:
    bounds: Bounds
    text: str
    score: float
    source: str = "rapidocr"


class OCRBackend(Protocol):
    name: str

    def recognize(self, image: np.ndarray) -> list[TextBlock]: ...


class RapidOCRBackend:
    """PP-OCRv5 mobile with the eslav language model (RU/UK/BE/EN), per T0 audit."""

    name = "rapidocr"

    def __init__(self, lang: str = "eslav") -> None:
        try:
            from rapidocr import RapidOCR
            from rapidocr.utils.typings import LangRec, ModelType, OCRVersion
        except ImportError as e:
            raise OCRUnavailable(f"rapidocr not installed: {e}") from e
        try:
            self._ocr = RapidOCR(params={
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.lang_type": getattr(LangRec, lang.upper(), LangRec.ESLAV),
                "Rec.model_type": ModelType.MOBILE,
            })
        except Exception as e:  # model download failure, unsupported combo, ...
            raise OCRUnavailable(f"RapidOCR init failed: {e}") from e

    def recognize(self, image: np.ndarray) -> list[TextBlock]:
        try:
            res = self._ocr(image)
        except Exception as e:
            raise OCRUnavailable(f"RapidOCR inference failed: {e}") from e
        blocks: list[TextBlock] = []
        boxes = getattr(res, "boxes", None)
        txts = getattr(res, "txts", None) or ()
        scores = getattr(res, "scores", None)
        if boxes is None or txts is None:
            return blocks
        try:
            n = len(txts)
        except TypeError:
            return blocks
        for i in range(n):
            pts = np.asarray(boxes[i], dtype=float)
            x1, y1 = float(pts[:, 0].min()), float(pts[:, 1].min())
            x2, y2 = float(pts[:, 0].max()), float(pts[:, 1].max())
            score = float(scores[i]) if scores is not None else 0.0
            blocks.append(TextBlock(
                bounds=Bounds(x=int(x1), y=int(y1),
                              width=max(1, int(x2 - x1)), height=max(1, int(y2 - y1))),
                text=str(txts[i]).strip(),
                score=round(score, 4),
            ))
        return blocks


def make_backend(prefer: str = "rapidocr") -> OCRBackend | None:
    """Factory returning None when no backend is available (honest fallback)."""
    if prefer != "rapidocr":
        return None
    try:
        return RapidOCRBackend()
    except OCRUnavailable:
        return None