"""Off-loop RapidFuzz typo scoring and shared heavy-CPU semaphore (AGENTS.md #9)."""

from __future__ import annotations

from collections.abc import Sequence

from rapidfuzz import fuzz

from backend.db.search.text import _WORD_TOKEN_RE
from backend.heavy_cpu import get_heavy_cpu_semaphore as get_heavy_cpu_semaphore

def _score_fuzzy_candidates_sync(
    normalized_query: str,
    query_tokens: Sequence[str],
    candidates: Sequence[tuple[str, str, str]],
    threshold: float,
    limit: int,
) -> list[tuple[str, float]]:
    """CPU-bound RapidFuzz typo scorer executed outside the event loop via `asyncio.to_thread`."""
    scored: list[tuple[str, float]] = []
    for item_id, search_text, norm_title in candidates:
        haystack = search_text or norm_title
        if not haystack:
            continue

        haystack_tokens = _WORD_TOKEN_RE.findall(haystack)
        if query_tokens and haystack_tokens:
            # Every query token must fuzzy-match at least one word in the item (prevents unrelated partial hits)
            per_token_best: list[float] = []
            for q_tok in query_tokens:
                best_tok_score = max(
                    fuzz.ratio(q_tok, h_tok) for h_tok in haystack_tokens
                )
                if len(q_tok) >= 4:
                    prefix_scores = [
                        fuzz.ratio(q_tok, h_tok[: len(q_tok) + 1])
                        for h_tok in haystack_tokens
                        if len(h_tok) >= len(q_tok)
                    ]
                    if prefix_scores:
                        best_tok_score = max(best_tok_score, max(prefix_scores))
                per_token_best.append(best_tok_score)
            token_avg = sum(per_token_best) / len(per_token_best)
            token_min = min(per_token_best)
        else:
            token_avg = 0.0
            token_min = 0.0

        wratio_title = fuzz.WRatio(normalized_query, norm_title) if norm_title else 0.0
        best_score = max(token_avg, wratio_title * 0.95)

        if token_min >= threshold - 10.0 and best_score >= threshold:
            scored.append((item_id, float(best_score)))

    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]
