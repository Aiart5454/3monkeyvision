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

# P2-4 caption task: DETAILED_CAPTION gives a compact description; the
# grounding-v4 checkpoint (Florence-2 base fine-tune) answers it natively.
CAPTION_TASK = "<DETAILED_CAPTION>"
# Acceptance (SPEC_P2 §5): a changed-cell description stays < 500 tokens.
# max_new_tokens=96 makes that a structural guarantee, not a hope.
CAPTION_MAX_NEW_TOKENS = 96

# SPEC_P2 §5: description < 500 tokens; clamp cap = 499 (host.caption owns
# the constant; caption.py imports stdlib only, so no import cycle).
from ..host.caption import MAX_DESCRIPTION_TOKENS  # noqa: E402


@dataclass(frozen=True)
class GroundingResult:
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 normalized 0..1
    text: str
    ms: float


@dataclass(frozen=True)
class CaptionResult:
    """P2-4: short VLM description of one image region."""
    text: str
    ms: float
    tokens: int  # ACTUAL generated new-token count — structural "< 500" guarantee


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
        gen, ms, _n = self._generate(jpeg, instruction, self.max_new_tokens)
        txt = gen
        nums = [int(x) for x in LOC_RE.findall(txt)]
        if len(nums) < 4:
            return None
        x1, y1, x2, y2 = (max(0.0, min(1.0, v / 1000.0)) for v in nums[:4])
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        return GroundingResult(box=(x1, y1, x2, y2), text=txt.strip(), ms=ms)

    def caption(self, jpeg: bytes, max_new_tokens: int | None = None) -> CaptionResult:
        """P2-4 VLM fallback: describe a cell crop as short text.

        Uses the SAME checkpoint as the grounding lane (Florence-2 base
        fine-tune answers the native <DETAILED_CAPTION> task) — no extra
        weights, no extra VRAM. max_new_tokens is clamped to 1..499 so a
        description is always < 500 tokens (SPEC_P2 §5), and the reported
        token count is the ACTUAL generated length (verified against the
        model's own generation, not a word-split guess).
        Lazy: loads the model on first call, like ground().
        """
        ntok = max(1, min(int(max_new_tokens or CAPTION_MAX_NEW_TOKENS),
                          MAX_DESCRIPTION_TOKENS - 1))
        txt, ms, n_new = self._generate(jpeg, CAPTION_TASK, ntok)
        # strip Florence-2 control tokens the decoder emits around text
        clean = re.sub(r"</?s>", "", txt)
        clean = re.sub(r"<[^>]+>", "", clean).strip()
        return CaptionResult(text=clean, ms=ms, tokens=n_new)

    def _generate(self, jpeg: bytes, prompt: str,
                  max_new_tokens: int) -> tuple[str, float, int]:
        """Shared greedy-generate path: (decoded_text, ms, new_tokens).

        new_tokens is the generated length from the model itself
        (gen.shape[1] - prompt length) — the tokenizer-verified count
        behind the structural "< 500 tokens" guarantee.
        """
        if self._model is None:
            self.warm()
        from PIL import Image

        torch = self._torch
        t0 = time.monotonic()
        img = Image.open(io.BytesIO(jpeg)).convert("RGB")
        inputs = self._proc(text=prompt, images=img, return_tensors="pt")
        pixel_values = inputs.pop("pixel_values", None)
        input_ids = inputs["input_ids"].to(self.device)
        attention_mask = inputs["attention_mask"].to(self.device)
        prompt_len = input_ids.shape[1]
        gen_kwargs: dict = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "max_new_tokens": max_new_tokens,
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
        # encoder-decoder (Florence-2/BART): generate returns ONLY the new
        # decoder tokens; decoder-only: gen includes the prompt
        if getattr(self._model.config, "is_encoder_decoder", False):
            n_new = int(gen.shape[1])
        else:
            n_new = int(gen.shape[1]) - prompt_len
        return txt, (time.monotonic() - t0) * 1000.0, max(0, n_new)