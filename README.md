# avenue2learn_mcp

An MCP server that lets Claude, or any other MCP client, read your D2L Brightspace courses: deadlines, grades, announcements, forum threads and course files. It also keeps a local search index over the files, so a question like "what's the late penalty in my systems course?" gets answered from the outline itself, with the file and page cited.

It works at two schools so far, both tested on real student accounts: McMaster (where Brightspace is called Avenue to Learn) and Carleton. A school is a profile in [`institutions.py`](src/avenue_mcp/institutions.py), not a separate code path, so adding another is mostly configuration.

We built it because the answer to most course questions is somewhere on Brightspace, spread across a dozen courses, and finding it means a lot of clicking.

## What it can do

17 read-only tools:

- **Courses and files:** list your courses, walk a course's content tree, read a file (PDF, Word, PowerPoint, HTML) as text, or render one page as an image so the model can look at a diagram.
- **Deadlines:** assignments and quizzes from every course in one list, in local time.
- **Grades:** your scores, plus a summary of what you'd need on the remaining work for a target grade. Brightspace doesn't expose gradebook rules like drop-the-lowest, so if the weights aren't available it says so instead of guessing.
- **Announcements, discussions, what's new:** recent instructor posts, forum threads, and everything posted since you last checked.
- **Class list:** instructors and TAs with contact details. Students are left out on purpose (see Privacy).
- **Search:** `sync_course_materials` downloads and indexes a course, and `search_course_materials` searches it. It's hybrid search: BM25 keywords plus embeddings, fused with reciprocal rank fusion.
- **Status:** which school it's connected to, whether the session is alive, and what's indexed.

Two limits we measured on both schools: the "my submissions" route is blocked for students even though D2L documents it as a learner route, so submission status shows as unknown; and the calendar returns no events, so deadlines come from the assignment and quiz routes instead.

There is one write tool, `submit_assignment`. It isn't registered unless you set `AVENUE_MCP_ENABLE_WRITES=1`, so by default the model can't see it at all. With it on, the first call is always a dry run showing what would be submitted, a real submit needs `confirm=True`, and every attempt is logged locally. It hasn't been used on a real assignment yet.

## How login works

D2L's official API needs an app registered by a Brightspace admin, which students can't get. So `avenue-mcp login` opens a real browser, you sign in with your school account and 2FA, and the server saves the session cookies. After that it calls the same REST endpoints Brightspace's own pages use, with exactly your permissions.

Sessions last about 6.8 hours (we measured it; we'd assumed a day), so you log in again roughly twice a day. Search keeps working while you're logged out, since the index is on disk.

## What we learned testing against real accounts

Mocks didn't catch most of the real bugs. Some examples:

- **Adding a second school found four bugs, all silent.** Each was an assumption about a response's shape that held at McMaster and broke at Carleton. Carleton's content listing has no `Url` field, so no file was ever indexed there, and its forum posts have no role field. Nothing errored; the answers were just wrong. The mock now serves both shapes, and breaking any of the shape fixes turns tests red on the Carleton shape.
- **One bug fooled the tests too.** `list_courses` read `IsActive`, `StartDate` and `EndDate` from the wrong object, so every course looked current and the term filter did nothing (43 courses back to Fall 2024). The mock had the same mistake, so the tests passed. Reading real tool output caught it. The lesson: mock data should come from D2L's documented schema or a captured response, not from what the code expects.
- **A 403 doesn't always mean you're logged out.** Some course routes return a 403 with an HTML page on a live session. The client now checks whether the session is alive before asking you to log in again.
- **The calendar rejects timestamps without milliseconds,** and returns the same 400 error as when the parameter is missing.

Full findings: [`docs/08`](docs/08-api-probe-results.md) (McMaster) and [`docs/09`](docs/09-carleton-probe-results.md) (Carleton).

## Privacy

- No AI model runs inside the server. It fetches and parses; your MCP client does the reasoning.
- Course files are indexed locally with local embeddings (`bge-small-en-v1.5` via fastembed) in SQLite under `~/.avenue-mcp/<school>/`. Nothing is uploaded except what your MCP client sends to its own model.
- The class list route returns the full roster to students, with names and emails, at both schools. The tool returns only instructors and TAs plus a student count, so a lecture hall's personal information doesn't get sent to a model provider. The roster is only used internally to label forum posts by role, like "Instructor".
- Session files are kept out of git and out of debug logs, and tests check both.
- The session file is as good as being logged in. Don't commit or share it.

## Setup

Needs Python 3.11+.

```bash
git clone https://github.com/manasds06/avenue2learn_mcp.git
cd avenue2learn_mcp
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/playwright install chromium   # only used for login
```

On Windows, use `.venv\Scripts\` instead of `.venv/bin/`.

Pick your school, log in, and check it worked:

```bash
export AVENUE_MCP_INSTITUTION=mcmaster   # or carleton
.venv/bin/avenue-mcp login
.venv/bin/avenue-mcp status
```

Add it to your MCP client. For Claude Desktop or Claude Code:

```json
{
  "mcpServers": {
    "brightspace": {
      "command": "/absolute/path/to/avenue2learn_mcp/.venv/bin/avenue-mcp",
      "args": ["serve"],
      "env": { "AVENUE_MCP_INSTITUTION": "mcmaster" }
    }
  }
}
```

At two schools? Add two entries with different names and institutions. Their sessions and indexes are stored separately.

For a school that isn't listed, set `AVENUE_MCP_BASE_URL` and `AVENUE_MCP_LOGIN_URL` yourself. Every route will be marked unverified until someone tests it there, rather than assuming it behaves like McMaster or Carleton.

Ask your assistant to sync a course before searching it. The first sync downloads the embedding model (about 130 MB).

Rendering PowerPoint slides as images needs LibreOffice (`brew install --cask libreoffice`, `sudo apt install libreoffice-impress`, or `winget install TheDocumentFoundation.LibreOffice`). PDFs work without it.

Commands:

| Command | What it does |
|---|---|
| `avenue-mcp login` | Sign in through a browser and save the session |
| `avenue-mcp status` | School, session and index state (`--offline` skips the network) |
| `avenue-mcp serve` | Run the server over stdio (your MCP client does this) |
| `avenue-mcp logout` | Delete the saved session |
| `avenue-mcp reindex --course ID` | Clear a course's index so it gets rebuilt (`--all` for everything) |

Other settings are environment variables prefixed with `AVENUE_MCP_` (see [`config.py`](src/avenue_mcp/config.py)).

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

444 tests, no network needed. The mock Brightspace in [`tests/test_integration_tools.py`](tests/test_integration_tools.py) runs every tool with all routes allowed and again with the instructor-only routes returning 403, and serves data in both the McMaster and Carleton shapes.

`scripts/` has live probes and smoke tests: `probe_unauth.py` needs no login, `probe.py --course ID` needs one.

## Retrieval evaluation

`evals/` scores search against 97 labelled questions over 12 synced McMaster courses (434 documents, 8,048 chunks), using the server's own ranking code at its default `top_k=8`:

```bash
.venv/bin/python evals/run_retrieval_eval.py --failures
```

It compares BM25 only, embeddings only and the fused ranking, and reports Hit@k, MRR with a bootstrap 95% CI, per-question paired comparisons and latency. Results go to `evals/results/`. Relevance is judged per document by regex, so a duplicate copy of a lecture still counts as a hit.

The first run showed keyword search doing badly when the query names a document ("2021 practice exam answer key", "Test 1 2011 solutions"): MRR 0.57 on those. The embeddings already saw file names, because a file header is prepended before embedding, but the keyword index only had the chunk text. So schema v2 adds a heading column (course, module, title, file or thread name) to the keyword index. Old indexes migrate in place when opened, with no re-download or re-embedding.

| Configuration | Hit@1 | Hit@8 | MRR@8 (95% CI) | Misses |
|---|---|---|---|---|
| Before: fused, keywords on chunk text only | 0.74 | 0.94 | 0.805 (0.73–0.87) | 6 |
| **After: fused, keywords include headings** | **0.78** | **0.97** | **0.842** (0.78–0.90) | **3** |
| BM25 only, before → after | 0.67 → 0.74 | 0.91 → 0.94 | 0.745 → 0.801 | |
| Embeddings only (unchanged) | 0.75 | 0.97 | 0.829 | |

- Per question, the change wins 11, ties 84 and loses 2 (sign test p = 0.02). The confidence intervals overlap, so the paired comparison is the real evidence.
- Keyword MRR on name lookups went from 0.57 to 0.80. Paraphrased questions didn't improve (0.70 → 0.69).
- Fused search now edges out embeddings alone, but not significantly (p = 0.69).
- Queries take 11 ms at p50 and 16 ms at p95.

Still not fixed:

- The 3 remaining misses are abbreviations ("homework 2" vs `hw2`, "winter 2025" vs `W25`) and one outline page.
- Many lectures are indexed two or three times because instructors upload duplicates.

The question set was drafted with an AI assistant from the index, then each question was checked against the chunk text. Real questions are better, so add the ones you actually ask to `evals/retrieval_questions.jsonl`.

## What's left

- Two routes are still untested: McMaster's forum topics and posts (the course we probed had empty forums), and assignment feedback at both schools.
- Test a third school, checking response shapes as well as permissions, since that's where the silent bugs were.
- `sync_course_materials` labels quiz links as "unsupported file type". The counts are right; only the label is misleading.

Design notes, the full API route table and the roadmap are in [`docs/`](docs/00-overview.md).

## Use it responsibly

This is a study aid for material you already have access to. Your instructor's AI policy applies; check the course outline. Run it for your own account only, not on behalf of anyone else, and don't redistribute course materials, which belong to the instructors. It isn't approved by any school; real API access would have to come through your university's IT department.

Not affiliated with McMaster University, Carleton University or D2L. "Avenue to Learn", "Brightspace" and "D2L" belong to their owners.
