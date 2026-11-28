"""Tests for the retrieval eval and the retrieve.py split it depends on."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from avenue_mcp.rag import retrieve
from avenue_mcp.rag.evaluation import (
    Judgement,
    Question,
    Target,
    bootstrap_ci,
    judge,
    load_questions,
    pages_of,
    paired_wins,
    summarize,
    unmatched_targets,
)
from avenue_mcp.rag.store import Store

REPO = Path(__file__).resolve().parents[1]


def cite(course=1, file=None, thread=None, position=None, thread_id=None):
    return {
        "org_unit_id": course,
        "source_type": "discussion" if thread else "file",
        "file_name": file,
        "thread_name": thread,
        "thread_id": thread_id,
        "position": position,
    }


def q(*targets, qid="q", qtype="concept", course=1):
    return Question(qid, "query", qtype, course, tuple(targets))


# --- pages_of ----------------------------------------------------------------


@pytest.mark.parametrize(
    "position,expected",
    [
        ("p.3", [3]),
        ("p.2-p.3-p.5", [2, 3, 5]),
        ("slide 14", [14]),
        ("§ body", []),
        (None, []),
    ],
)
def test_pages_of(position, expected):
    assert pages_of(position) == expected


# --- Target ------------------------------------------------------------------


def test_file_target_matches_any_copy_case_insensitively():
    t = Target(course=1, file="gauss")
    assert t.matches(cite(file="lecture 6-Module 3-Gauss Law (I)-W.pdf"))
    assert t.matches(cite(file="Test Practice Lecture-Module 3 -Gauss'sLaw.pdf"))
    assert not t.matches(cite(file="Capacitance.pdf"))


def test_target_requires_same_course():
    assert not Target(course=1, file="outline").matches(cite(course=2, file="outline.pdf"))


def test_file_target_never_matches_a_thread_and_vice_versa():
    assert not Target(course=1, file="Lab").matches(cite(thread="Lab Admin"))
    assert not Target(course=1, thread="Lab").matches(cite(file="Lab.pdf"))
    assert Target(course=1, thread="Lab Admin").matches(cite(thread="Labs Technical/Lab Admin"))


def test_page_target_accepts_any_page_in_a_merged_span():
    t = Target(course=1, file="outline", pages=(4,))
    assert t.matches_page(cite(file="outline.pdf", position="p.3-p.4"))
    assert not t.matches_page(cite(file="outline.pdf", position="p.5"))
    assert not t.matches_page(cite(file="other.pdf", position="p.4"))


# --- judge / summarize ---------------------------------------------------------


def test_judge_ranks_and_distinct_docs():
    question = q(Target(course=1, file="outline", pages=(4,)))
    got = [
        cite(file="lecture.pdf", position="p.1"),
        cite(file="outline.pdf", position="p.2"),  # relevant doc, wrong page
        cite(file="lecture.pdf", position="p.2"),
        cite(file="outline.pdf", position="p.4"),  # relevant page
    ]
    j = judge(question, got)
    assert (j.first_rank, j.first_page_rank) == (2, 4)
    assert j.distinct_docs == 2
    assert j.returned == 4


def test_judge_miss():
    j = judge(q(Target(course=1, file="nope")), [cite(file="a.pdf")])
    assert j.first_rank is None and j.first_page_rank is None


def test_summarize_hit_mrr_and_page_hit():
    qs = [
        q(Target(1, file="a", pages=(1,)), qid="1"),
        q(Target(1, file="b"), qid="2"),
        q(Target(1, file="c"), qid="3"),
        q(Target(1, file="d", pages=(2,)), qid="4"),
    ]
    js = [
        Judgement(1, 1, 3, 8),
        Judgement(4, None, 5, 8),
        Judgement(None, None, 8, 8),
        Judgement(2, None, 4, 8),
    ]
    s = summarize(qs, js, resamples=200)
    assert s.hit[1] == pytest.approx(0.25)
    assert s.hit[3] == pytest.approx(0.50)
    assert s.hit[5] == pytest.approx(0.75)
    assert s.mrr == pytest.approx((1 + 0.25 + 0 + 0.5) / 4)
    # page hit counts only the two questions with page targets
    assert s.page_n == 2 and s.page_hit == pytest.approx(0.5)
    assert s.distinct_docs == pytest.approx(5.0)
    lo, hi = s.mrr_ci
    assert lo <= s.mrr <= hi


def test_bootstrap_ci_is_degenerate_for_constant_values():
    assert bootstrap_ci(np.ones(30)) == (1.0, 1.0)


def test_paired_wins():
    a = [Judgement(1, None, 1, 1), Judgement(None, None, 1, 1), Judgement(2, None, 1, 1)]
    b = [Judgement(2, None, 1, 1), Judgement(None, None, 1, 1), Judgement(1, None, 1, 1)]
    assert paired_wins(a, b) == (1, 1, 1)


# --- loading -----------------------------------------------------------------


def _write(tmp_path, lines):
    p = tmp_path / "q.jsonl"
    p.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines))
    return p


def test_load_questions_skips_comments(tmp_path):
    p = _write(
        tmp_path,
        [
            "// comment",
            {"id": "a", "query": "x", "course": None, "relevant": [{"course": 1, "file": "f"}]},
        ],
    )
    (only,) = load_questions(p)
    assert only.course is None and only.type == "untyped"


def test_load_questions_rejects_duplicates_and_ambiguous_targets(tmp_path):
    good = {"id": "a", "query": "x", "relevant": [{"course": 1, "file": "f"}]}
    with pytest.raises(ValueError, match="duplicate"):
        load_questions(_write(tmp_path, [good, good]))
    both = {"id": "b", "query": "x", "relevant": [{"course": 1, "file": "f", "thread": "t"}]}
    with pytest.raises(ValueError, match="exactly one"):
        load_questions(_write(tmp_path, [both]))


def test_unmatched_targets_flags_label_typos():
    docs = [cite(file="Outline.pdf"), cite(thread="Lab Admin")]
    good = q(Target(1, file="outline"), qid="ok")
    typo = q(Target(1, file="outlien"), qid="bad")
    assert [qid for qid, _ in unmatched_targets([good, typo], docs)] == ["bad"]


def test_shipped_question_set_is_well_formed():
    questions = load_questions(REPO / "evals" / "retrieval_questions.jsonl")
    assert len(questions) >= 80
    assert {"logistics", "concept", "paraphrase", "identifier", "discussion", "cross_course"} <= {
        x.type for x in questions
    }
    # a filtered question must target its own course, or the filter makes it unanswerable
    for x in questions:
        if x.course is not None:
            assert all(t.course == x.course for t in x.targets), x.id


# --- the retrieve.py split -----------------------------------------------------


class FakeEmbedder:
    """Deterministic 4-dim embedder: one axis per keyword."""

    AXES = ("gauss", "capacitor", "outline", "lab")

    def _vec(self, text: str) -> np.ndarray:
        v = np.array([text.lower().count(a) for a in self.AXES], dtype=np.float32) + 0.01
        return v / np.linalg.norm(v)

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "index.db")
    emb = FakeEmbedder()
    texts = {
        "gauss.pdf": ["gauss law for a sphere", "gauss flux through a closed surface"],
        "caps.pdf": ["capacitor in series", "capacitor energy"],
        "outline.pdf": ["course outline grading", "outline late penalty"],
    }
    for name, chunks in texts.items():
        doc_id = s.upsert_document(
            {"source_type": "file", "org_unit_id": 1, "course_name": "C", "topic_id": hash(name) % 10_000, "file_name": name}
        )
        s.add_chunks(
            doc_id,
            1,
            [
                {"text": t, "position": f"p.{i + 1}", "embedding": emb._vec(t)}
                for i, t in enumerate(chunks)
            ],
        )
    thread = s.upsert_document(
        {"source_type": "discussion", "org_unit_id": 1, "course_name": "C", "forum_id": 1, "thread_id": 9, "thread_name": "Lab Admin"}
    )
    s.add_chunks(
        thread, 1, [{"text": "lab gauss question", "author_role": "Student", "embedding": emb._vec("lab gauss question")}]
    )
    return s


def test_search_equals_fuse_of_both_legs(store):
    emb = FakeEmbedder()
    for query in ("gauss law", "capacitor", "late penalty outline", "lab"):
        vec = retrieve.vector_candidates(store, emb, query)
        kw = retrieve.keyword_candidates(store, query)
        fused = retrieve.fuse_and_rank(store, vec, kw, top_k=8)
        searched = retrieve.search(store, emb, query, top_k=8)
        assert [r.chunk_id for r in searched] == [r.chunk_id for r in fused]
        assert [r.score for r in searched] == [r.score for r in fused]


def test_single_leg_keeps_that_legs_order(store):
    kw = retrieve.keyword_candidates(store, "gauss")
    only_kw = retrieve.fuse_and_rank(store, [], kw, top_k=8, adjust=False)
    assert [r.chunk_id for r in only_kw] == kw[:8]


def test_adjust_flag_only_changes_penalized_rows(store):
    emb = FakeEmbedder()
    vec = retrieve.vector_candidates(store, emb, "gauss")
    kw = retrieve.keyword_candidates(store, "gauss")
    on = {r.chunk_id: r.score for r in retrieve.fuse_and_rank(store, vec, kw, adjust=True)}
    off = {r.chunk_id: r.score for r in retrieve.fuse_and_rank(store, vec, kw, adjust=False)}
    changed = {cid for cid in on if on[cid] != off[cid]}
    rows = store.hydrate(list(changed))
    assert changed and all(rows[c]["author_role"] == "Student" for c in changed)


# --- schema v2: document headings in the keyword index ---------------------------

from avenue_mcp.rag.store import SCHEMA_VERSION, heading_for  # noqa: E402


def test_heading_for_files_and_threads():
    f = {"source_type": "file", "course_name": "SE 3O03", "module_path": "Homework",
         "title": "Problem Set 2", "file_name": "hw2_3-4O03_26.pdf"}
    assert heading_for(f) == "SE 3O03 — Homework — Problem Set 2 — hw2_3-4O03_26.pdf"
    # a title equal to the file name is not repeated
    assert heading_for({**f, "title": "hw2_3-4O03_26.pdf", "module_path": None}) == (
        "SE 3O03 — hw2_3-4O03_26.pdf"
    )
    t = {"source_type": "discussion", "course_name": "CHEM", "forum_name": "Labs",
         "thread_name": "Lab Admin"}
    assert heading_for(t) == "CHEM — Labs — Lab Admin"


def test_keyword_leg_matches_on_file_name_only_with_heading(store):
    # "sphere" is in gauss.pdf's body; "caps" appears only in a file name.
    with_heading = retrieve.keyword_candidates(store, "caps")
    body_only = retrieve.keyword_candidates(store, "caps", use_heading=False)
    rows = store.hydrate(with_heading)
    assert with_heading and {rows[c]["file_name"] for c in with_heading} == {"caps.pdf"}
    assert body_only == []


def _make_v1_index(path):
    """A minimal schema-v1 database, as written by the previous release."""
    import sqlite3

    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE documents (doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL, org_unit_id INTEGER NOT NULL,
            course_name TEXT NOT NULL, topic_id INTEGER, module_path TEXT,
            file_name TEXT, mime_type TEXT, page_count INTEGER, content_hash TEXT,
            forum_id INTEGER, forum_name TEXT, thread_id INTEGER, thread_name TEXT,
            max_post_id INTEGER, title TEXT, last_modified TEXT, indexed_at TEXT,
            extraction_quality TEXT);
        CREATE TABLE chunks (chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id INTEGER NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
            org_unit_id INTEGER NOT NULL, position TEXT, author_role TEXT,
            posted_at TEXT, text TEXT NOT NULL, token_count INTEGER, embedding BLOB);
        CREATE VIRTUAL TABLE chunks_fts
            USING fts5(text, chunk_id UNINDEXED, tokenize='porter unicode61');
        CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO index_meta VALUES ('schema_version', '1');
        INSERT INTO documents(source_type, org_unit_id, course_name, topic_id, file_name)
            VALUES ('file', 7, 'SE 3O03', 1, 'hw2_3-4O03_26.pdf');
        INSERT INTO chunks(doc_id, org_unit_id, position, text) VALUES (1, 7, 'p.1', 'knapsack problem');
        INSERT INTO chunks(doc_id, org_unit_id, position, text) VALUES (1, 7, 'p.2', 'dynamic programming');
        INSERT INTO chunks_fts(text, chunk_id) VALUES ('knapsack problem', 1);
        INSERT INTO chunks_fts(text, chunk_id) VALUES ('dynamic programming', 2);
        """
    )
    conn.commit()
    conn.close()


def test_v1_index_migrates_in_place(tmp_path):
    path = tmp_path / "index.db"
    _make_v1_index(path)

    s = Store(path)

    assert s.get_meta("schema_version") == SCHEMA_VERSION == "2"
    # every chunk survives, and the body still matches as before
    assert [c for c, _ in s.fts_search("knapsack", 10)] == [1]
    # and the file name now matches every chunk of that file
    assert sorted(c for c, _ in s.fts_search("hw2", 10)) == [1, 2]
    # opening again is a no-op
    Store(path)
    assert sorted(c for c, _ in Store(path).fts_search("hw2", 10)) == [1, 2]


def test_deleting_a_document_clears_its_heading_rows(store):
    assert retrieve.keyword_candidates(store, "caps")
    with store.tx() as conn:
        doc_id = conn.execute(
            "SELECT doc_id FROM documents WHERE file_name='caps.pdf'"
        ).fetchone()["doc_id"]
    store.upsert_document(
        {"source_type": "file", "org_unit_id": 1, "course_name": "C",
         "topic_id": hash("caps.pdf") % 10_000, "file_name": "renamed.pdf"}
    )
    assert retrieve.keyword_candidates(store, "caps") == []
    assert doc_id  # same document row, chunks cleared by upsert
