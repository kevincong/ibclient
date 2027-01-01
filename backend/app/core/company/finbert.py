"""FinBERT (ProsusAI/finbert) tone of a headline: P(positive) - P(negative), -1 to +1.

It reads the words only: not whether the news surprises, how big it is or what the price has already done. As an
entry signal it did not make money (tested 2026-12-29: buying 15 minutes after a headline scoring 0.9, out the same day,
about broke even before fees), so nothing trades on it. Runs on the CPU, about 20 ms a headline.
Served to every algo by the backend (services/company/news_analysis_service.py). Needs requirements-news.txt; the model is pinned and loaded from safetensors only.
"""

import html
import os
from collections.abc import Sequence
from typing import Any

MODEL = "ProsusAI/finbert"
REVISION = "0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031"
BATCH = 32
MAX_TOKENS = 96  # a headline


def net(probabilities: Sequence[float], labels: dict[int, str]) -> float:
    """P(positive) - P(negative) by the model's own label names."""
    by_name = {labels[i].lower(): p for i, p in enumerate(probabilities)}
    return round(by_name["positive"] - by_name["negative"], 4)


class FinBert:
    """The model, loaded once when made: an ImportError or OSError means it can't be used here."""

    def __init__(self) -> None:
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self._torch = torch
        self._tokenizer: Any = AutoTokenizer.from_pretrained(MODEL, revision=REVISION)
        self._model: Any = AutoModelForSequenceClassification.from_pretrained(
            MODEL, revision=REVISION, use_safetensors=True
        ).eval()

    def score(self, headlines: Sequence[str]) -> list[float]:
        out: list[float] = []
        for i in range(0, len(headlines), BATCH):
            texts = [html.unescape(h) for h in headlines[i : i + BATCH]]
            batch = self._tokenizer(
                texts, return_tensors="pt", padding=True, truncation=True, max_length=MAX_TOKENS
            )
            with self._torch.no_grad():
                probabilities = self._model(**batch).logits.softmax(-1).tolist()
            out += [net(p, self._model.config.id2label) for p in probabilities]
        return out
