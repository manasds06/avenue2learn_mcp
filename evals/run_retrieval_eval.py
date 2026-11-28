"""Run the retrieval eval against a synced index.

    .venv/bin/python evals/run_retrieval_eval.py
    .venv/bin/python evals/run_retrieval_eval.py --failures      # list misses
    .venv/bin/python evals/run_retrieval_eval.py --index /path/to/index.db

Scores four configurations through the server's own code path
(avenue_mcp.rag.retrieve), so the numbers describe what an assistant would
actually be handed:

    bm25-body    keyword leg, chunk body only (schema v1 behaviour)
    bm25         keyword leg, body + document heading (schema v2)
    vector       embedding leg only
    rrf-body     both legs, keyword leg body-only (what v1 served)
    rrf          both legs, reciprocal rank fusion
    rrf+adjust   rrf plus the role/recency penalties  <- what the server runs

Writes one JSON results file under evals/results/. Opening a schema-v1 index
migrates it to v2, as the server would; pass --index on a copy to keep the
original untouched.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from avenue_mcp.config import Settings
from avenue_mcp.rag.embed import Embedder
from avenue_mcp.rag.evaluation import (
    KS,
    Judgement,
    Question,
    judge,
    load_questions,
    paired_wins,
    summarize,
    unmatched_targets,
)
from avenue_mcp.rag.retrieve import fuse_and_rank, keyword_candidates, vector_candidates
from avenue_mcp.rag.store import Store

HERE = Path(__file__).resolve().parent
TOP_K = 8  # tools/search.py's default -- what the assistant actually sees

CONFIGS = ("bm25-body", "bm25", "vector", "rrf-body", "rrf", "rrf+adjust")


def main(argv: list[str] | None = None) -> int:
    settings = Settings()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--index", type=Path, default=settings.index_path)
    ap.add_argument("--questions", type=Path, default=HERE / "retrieval_questions.jsonl")
    ap.add_argument("--failures", action="store_true", help="print every rrf+adjust miss")
    ap.add_argument("--out", type=Path, default=HERE / "results")
    args = ap.parse_args(argv)

    if not args.index.exists():
        print(f"no index at {args.index}; sync some courses first", file=sys.stderr)
        return 2

    store = Store(args.index)
    model = store.embed_model() or settings.embed_model
    embedder = Embedder(model)
    questions = load_questions(args.questions)

    documents = _documents(store)
    bad = unmatched_targets(questions, documents)
    if bad:
        for qid, t in bad:
            print(f"label error: {qid} target {t} matches no indexed document", file=sys.stderr)
        return 1

    stats = store.stats()
    print(
        f"index: {stats['documents']} documents, {stats['chunks']} chunks, model {model}\n"
        f"questions: {len(questions)}  top_k: {TOP_K}\n"
    )

    embedder.embed_query("warm up")  # model load is not query latency
    judgements: dict[str, list[Judgement]] = {c: [] for c in CONFIGS}
    rows: list[dict] = []
    lat = {"vector": [], "keyword": [], "end_to_end": []}

    for q in questions:
        t0 = time.perf_counter()
        vec = vector_candidates(store, embedder, q.query, org_unit_id=q.course)
        t1 = time.perf_counter()
        kw = keyword_candidates(store, q.query, org_unit_id=q.course)
        t2 = time.perf_counter()
        prod = fuse_and_rank(store, vec, kw, top_k=TOP_K, tz_name=settings.timezone)
        t3 = time.perf_counter()
        lat["vector"].append((t1 - t0) * 1000)
        lat["keyword"].append((t2 - t1) * 1000)
        lat["end_to_end"].append((t3 - t0) * 1000)

        kw_body = keyword_candidates(store, q.query, org_unit_id=q.course, use_heading=False)
        results = {
            "bm25-body": fuse_and_rank(store, [], kw_body, top_k=TOP_K, adjust=False),
            "bm25": fuse_and_rank(store, [], kw, top_k=TOP_K, adjust=False),
            "vector": fuse_and_rank(store, vec, [], top_k=TOP_K, adjust=False),
            "rrf-body": fuse_and_rank(store, vec, kw_body, top_k=TOP_K),
            "rrf": fuse_and_rank(store, vec, kw, top_k=TOP_K, adjust=False),
            "rrf+adjust": prod,
        }
        row = {"id": q.id, "query": q.query, "type": q.type}
        for cfg, res in results.items():
            j = judge(q, [r.citation for r in res])
            judgements[cfg].append(j)
            row[cfg] = {
                **asdict(j),
                "top3": [_label(r.citation) for r in res[:3]],
            }
        rows.append(row)

    summaries = {c: summarize(questions, judgements[c]) for c in CONFIGS}
    _print_overall(summaries)
    _print_by_type(questions, judgements)
    _print_paired(judgements)
    _print_latency(lat)
    if args.failures:
        _print_failures(rows)

    args.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = args.out / f"retrieval-{stamp}.json"
    out.write_text(
        json.dumps(
            {
                "run_at": datetime.now().isoformat(timespec="seconds"),
                "index": {k: stats[k] for k in ("documents", "chunks", "embed_model")},
                "top_k": TOP_K,
                "n_questions": len(questions),
                "summary": {c: asdict(s) for c, s in summaries.items()},
                "latency_ms": {k: _pct(v) for k, v in lat.items()},
                "per_question": rows,
            },
            indent=2,
        ),
        "utf-8",
    )
    print(f"\nwrote {out.relative_to(Path.cwd()) if out.is_relative_to(Path.cwd()) else out}")
    return 0


# --- helpers ----------------------------------------------------------------


def _documents(store: Store) -> list[dict]:
    with store.tx() as conn:
        rows = conn.execute(
            "SELECT org_unit_id, source_type, file_name, thread_name, thread_id "
            "FROM documents"
        ).fetchall()
    return [dict(r) for r in rows]


def _label(c: dict) -> str:
    name = c.get("file_name") or f"[thread] {c.get('thread_name')}"
    return f"{name} {c.get('position') or ''}".strip()


def _pct(values: list[float]) -> dict[str, float]:
    s = sorted(values)
    return {
        "p50": round(statistics.median(s), 2),
        "p95": round(s[min(len(s) - 1, int(0.95 * len(s)))], 2),
    }


def _print_overall(summaries: dict) -> None:
    head = ["config"] + [f"Hit@{k}" for k in KS] + ["MRR@8 (95% CI)", "Page@8", "Docs/8"]
    print("| " + " | ".join(head) + " |")
    print("|" + "|".join("---" for _ in head) + "|")
    for cfg, s in summaries.items():
        page = f"{s.page_hit:.2f} (n={s.page_n})" if s.page_hit is not None else "-"
        cells = (
            [f"`{cfg}`"]
            + [f"{s.hit[k]:.2f}" for k in KS]
            + [f"{s.mrr:.3f} ({s.mrr_ci[0]:.2f}–{s.mrr_ci[1]:.2f})", page, f"{s.distinct_docs:.1f}"]
        )
        print("| " + " | ".join(cells) + " |")


def _print_by_type(questions: list[Question], judgements: dict) -> None:
    types = sorted({q.type for q in questions})
    print("\nMRR@8 by question type")
    print("| type | n | " + " | ".join(f"`{c}`" for c in CONFIGS) + " |")
    print("|---|---|" + "|".join("---" for _ in CONFIGS) + "|")
    for t in types:
        idx = [i for i, q in enumerate(questions) if q.type == t]
        sub_q = [questions[i] for i in idx]
        cells = []
        for c in CONFIGS:
            s = summarize(sub_q, [judgements[c][i] for i in idx], resamples=10)
            cells.append(f"{s.mrr:.3f}")
        print(f"| {t} | {len(idx)} | " + " | ".join(cells) + " |")


def _print_paired(judgements: dict) -> None:
    print("\nPer-question comparison (better / tie / worse, by reciprocal rank)")
    for a, b in (
        ("bm25", "bm25-body"),
        ("rrf+adjust", "rrf-body"),
        ("rrf", "bm25"),
        ("rrf", "vector"),
        ("rrf+adjust", "rrf"),
    ):
        w, t, l = paired_wins(judgements[a], judgements[b])
        print(f"  {a:>10} vs {b:<9} {w:>3} / {t:>3} / {l:>3}")


def _print_latency(lat: dict) -> None:
    print("\nLatency per query (ms, warm model, brute-force vectors)")
    for k, v in lat.items():
        p = _pct(v)
        print(f"  {k:<11} p50 {p['p50']:>7.2f}   p95 {p['p95']:>7.2f}")


def _print_failures(rows: list[dict]) -> None:
    misses = [r for r in rows if r["rrf+adjust"]["first_rank"] is None]
    print(f"\nrrf+adjust misses ({len(misses)})")
    for r in misses:
        print(f"- [{r['type']}] {r['id']}: {r['query']}")
        for lbl in r["rrf+adjust"]["top3"]:
            print(f"    got: {lbl}")


if __name__ == "__main__":
    raise SystemExit(main())
