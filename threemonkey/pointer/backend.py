"""Florence-2 grounding backend for the pointer lane.

Loads the project's fine-tuned grounding checkpoint (grounding-v4:
Florence-2 base fine-tuned on GroundUI-18K, instruction -> <loc_N> x4 box).
Torch/transformers are imported lazily so the server package stays importable
without them (tests use a fake backend).

The parsing here mirrors the verified training-side path (train_grounding.py /
reload_test.py): greedy generate, regex <loc_(\\d+)> over the decoded text,
values quantized to 0..1000 and divided by 1000.
"""
from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass
from typing import Any

LOC_RE = re.compile(r"<loc_(\d+)>")


@dataclass(frozen=True)
class GroundingResult:
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 normalized 0..1
    text: str
    ms: float


class Florence2Backend:
    def __init__(self, model_dir: str, device: str = "cpu", max_new_tokens: int = 16):
        self.model_dir = str(model_dir)
        self.device = device
        self.max_new_tokens = max_new_tokens
        self._model: Any = None
        self._proc: Any = None
        self._torch: Any = None

    def warm(self) -> None:
        """Load model + processor (idempotent). Raises ImportError if extras missing."""
        if self._model is not None:
            return
        import torch
        from transformers import AutoProcessor
        from transformers.models.florence2.modeling_florence2 import (
            Florence2ForConditionalGeneration,
        )

        self._torch = torch
        self._proc = AutoProcessor.from_pretrained(self.model_dir)
        model = Florence2ForConditionalGeneration.from_pretrained(self.model_dir)
        if self.device.startswith("cuda"):
            model = model.to(self.device).to(torch.bfloat16)
        else:
            model = model.to(self.device)
        self._model = model.eval()

    def ground(self, jpeg: bytes, instruction: str) -> GroundingResult | None:
        """Ground an instruction on a JPEG frame.

        Returns GroundingResult with the normalized box, or None when the
        model produced no loc tokens (nothing found / refusal-ish output).
        """
        if self._model is None:
            self.warm()
        from PIL import Image

        torch = self._torch
        t0 = time.monotonic()
        img = Image.open(io.BytesIO(jpeg)).convert("RGB")
        inputs = self._proc(text=instruction, images=img, return_tensors="pt")
        pixel_values = inputs.pop("pixel_values", None)
        input_ids = inputs["input_ids"].to(self.device)
        attention_mask = inputs["attention_mask"].to(self.device)
        gen_kwargs: dict = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "max_new_tokens": self.max_new_tokens,
            "do_sample": False,
        }
        if pixel_values is not None:
            gen_kwargs["pixel_values"] = pixel_values.to(self.device)
        with torch.no_grad():
            if self.device.startswith("cuda"):
                with torch.autocast("cuda", dtype=torch.bfloat16):
                    gen = self._model.generate(**gen_kwargs)
            else:
                gen = self._model.generate(**gen_kwargs)
        txt = self._proc.batch_decode(gen, skip_special_tokens=False)[0]
        ms = (time.monotonic() - t0) * 1000.0
        nums = [int(x) for x in LOC_RE.findall(txt)]
        if len(nums) < 4:
            return None
        x1, y1, x2, y2 = (max(0.0, min(1.0, v / 1000.0)) for v in nums[:4])
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        return GroundingResult(box=(x1, y1, x2, y2), text=txt.strip(), ms=ms)