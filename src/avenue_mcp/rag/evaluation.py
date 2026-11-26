"""Retrieval evaluation: question sets, relevance judging, and metrics.

Pure functions only -- no index, no embedder -- so the scoring logic is unit
tested on its own and the runner (evals/run_retrieval_eval.py) stays thin.

Relevance is judged at the DOCUMENT level, by regex over file or thread name,
because Avenue routinely holds two or three copies of the same lecture (the
instructor's, the section's, a re-upload). A label naming one exact file would
mark a correct hit on its twin as a miss. A label is a regex so one entry can
accept every copy.

Page targets are optional and stricter: a question about the 1ZC3 grading
scheme is only fully answered if the chunk from page 4 of the outline comes
back, not just any chunk of the outline.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

KS = (1, 3, 5, 8)


@dataclass(frozen=True)
class Target:
    course: int
    file: str | None = None  # regex over file_name
    thread: str | None = None  # regex over thread_name
    pages: tuple[int, ...] = ()

    def matches(self, citation: dict[str, Any]) -> bool:
        if citation.get("org_unit_id") != self.course:
            return False
        if self.file is not None:
            name = citation.get("file_name") or ""
            return citation.get("source_type") == "file" and bool(
                re.search(self.file, name, re.IGNORECASE)
            )
        if self.thread is not None:
            name = citation.get("thread_name") or ""
            return citation.get("source_type") == "discussion" and bool(
                re.search(self.thread, name, re.IGNORECASE)
            )
        return False

    def matches_page(self, citation: dict[str, Any]) -> bool:
        if not self.pages or not self.matches(citation):
            return False
        return bool(set(pages_of(citation.get("position"))) & set(self.pages))


@dataclass(frozen=True)
class Question:
    id: str
    query: str
    type: str
    course: int | None  # search filter; None searches every course
    targets: tuple[Target, ...]

    @property
    def has_pages(self) -> bool:
        return any(t.pages for t in self.targets)


def load_questions(path: Path) -> list[Question]:
    out: list[Question] = []
    seen: set[str] = set()
    for lineno, line in enumerate(Path(path).read_text("utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        raw = json.loads(line)
        qid = raw["id"]
        if qid in seen:
            raise ValueError(f"line {lineno}: duplicate question id {qid!r}")
        seen.add(qid)
        targets = []
        for t in raw["relevant"]:
            if ("file" in t) == ("thread" in t):
                raise ValueError(f"{qid}: each target needs exactly one of file/thread")
            targets.append(
                Target(
                    course=int(t["course"]),
                    file=t.get("file"),
                    thread=t.get("thread"),
                    pages=tuple(int(p) for p in t.get("pages", ())),
                )
            )
        if not targets:
            raise ValueError(f"{qid}: no relevant targets")
        out.append(
            Question(
                id=qid,
                query=raw["query"],
                type=raw.get("type", "untyped"),
                course=raw.get("course"),
                targets=tuple(targets),
            )
        )
    return out


def unmatched_targets(
    questions: Iterable[Question], documents: Sequence[dict[str, Any]]
) -> list[tuple[str, Target]]:
    """Targets that match no indexed document -- almost always a label typo,
    and silently scoring them as misses would understate every config."""
    bad = []
    for q in questions:
        for t in q.targets:
            if not any(t.matches(d) for d in documents):
                bad.append((q.id, t))
    return bad


def pages_of(position: str | None) -> list[int]:
    """All page/slide numbers in a position string.

    Chunks that span pages carry positions like 'p.2-p.3-p.5'; every page in
    the span counts, not just the first.
    """
    if not position:
        return []
    return [int(n) for n in re.findall(r"(?:p\.|slide\s*)(\d+)", position, re.IGNORECASE)]


@dataclass
class Judgement:
    first_rank: int | None  # 1-based rank of the first relevant chunk
    first_page_rank: int | None  # same, but requiring a page target
    distinct_docs: int  # unique documents among the returned chunks
    returned: int


def judge(question: Question, citations: Sequence[dict[str, Any]]) -> Judgement:
    first = first_page = None
    docs = set()
    for rank, c in enumerate(citations, start=1):
        docs.add(
            (c.get("org_unit_id"), c.get("source_type"), c.get("file_name"), c.get("thread_id"))
        )
        if first is None and any(t.matches(c) for t in question.targets):
            first = rank
        if first_page is None and any(t.matches_page(c) for t in question.targets):
            first_page = rank
    return Judgement(first, first_page, len(docs), len(citations))


@dataclass
class Summary:
    n: int
    hit: dict[int, float]
    mrr: float
    mrr_ci: tuple[float, float]
    page_hit: float | None  # over questions with page targets only
    page_n: int
    distinct_docs: float
    extra: dict[str, Any] = field(default_factory=dict)


def reciprocal_rank(rank: int | None) -> float:
    return 0.0 if rank is None else 1.0 / rank


def summarize(
    questions: Sequence[Question],
    judgements: Sequence[Judgement],
    *,
    k_max: int = 8,
    seed: int = 0,
    resamples: int = 2000,
) -> Summary:
    if len(questions) != len(judgements):
        raise ValueError("questions and judgements differ in length")
    n = len(judgements)
    if n == 0:
        return Summary(0, {k: 0.0 for k in KS}, 0.0, (0.0, 0.0), None, 0, 0.0)

    ranks = [j.first_rank for j in judgements]
    hit = {
        k: sum(1 for r in ranks if r is not None and r <= k) / n for k in KS if k <= k_max
    }
    rr = np.array([reciprocal_rank(r) for r in ranks])
    paged = [j for q, j in zip(questions, judgements) if q.has_pages]
    page_hit = (
        sum(1 for j in paged if j.first_page_rank is not None) / len(paged) if paged else None
    )
    return Summary(
        n=n,
        hit=hit,
        mrr=float(rr.mean()),
        mrr_ci=bootstrap_ci(rr, seed=seed, resamples=resamples),
        page_hit=page_hit,
        page_n=len(paged),
        distinct_docs=float(np.mean([j.distinct_docs for j in judgements])),
    )


def bootstrap_ci(
    values: np.ndarray, *, seed: int = 0, resamples: int = 2000, alpha: float = 0.05
) -> tuple[float, float]:
    """Percentile bootstrap CI of the mean. With ~80 questions the interval
    is wide, and reporting it keeps a 0.02 difference from being read as a win."""
    if values.size == 0:
        return (0.0, 0.0)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, values.size, size=(resamples, values.size))
    means = values[idx].mean(axis=1)
    return (float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2)))


def paired_wins(a: Sequence[Judgement], b: Sequence[Judgement]) -> tuple[int, int, int]:
    """(a better, tie, b better) by reciprocal rank, per question."""
    better = tie = worse = 0
    for x, y in zip(a, b):
        rx, ry = reciprocal_rank(x.first_rank), reciprocal_rank(y.first_rank)
        if rx > ry:
            better += 1
        elif rx < ry:
            worse += 1
        else:
            tie += 1
    return better, tie, worse
