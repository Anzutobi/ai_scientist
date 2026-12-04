"""Reviewer implementations used after candidate-answer generation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from .contracts import AnswerAction, ReviewResult


class ReviewerError(RuntimeError):
    """Raised when a reviewer cannot produce a valid decision."""


class NoopReviewer:
    """Accept every candidate answer without additional validation."""

    def review(
        self,
        *,
        question: str,
        answer: AnswerAction,
        history: Sequence[Mapping[str, Any]],
        workspace: Path,
    ) -> ReviewResult:
        """Return an explicit accepted decision for the reviewer boundary."""

        return ReviewResult(accepted=True)
