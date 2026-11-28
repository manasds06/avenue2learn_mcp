# avenue2learn_mcp

An MCP server for Avenue to Learn, McMaster's Brightspace (D2L) site. It lets Claude, or any other MCP client, read my courses: deadlines, grades, announcements, forum threads and course files. It also keeps a local search index over the files, so questions like "what's the late penalty in 2C03?" get answered from the outline itself, with the file and page cited.

I built it because the answers to most of my course questions were somewhere on Avenue, spread across a dozen courses, and finding them meant a lot of clicking.

## What it can do

17 tools, all read-only:

- **Courses and files:** list enrolled courses, walk a course's content tree, read a file (PDF, Word, PowerPoint, HTML) as text, or render one page as an image so the model can look at a diagram.
- **Deadlines:** assignments and quizzes across every course in one list, converted to Toronto time.
- **Grades:** your scores per course, plus a summary that works out what you need on the remaining work for a target grade. Brightspace doesn't expose gradebook rules like drop-the-lowest, so if the weights aren't available it says so instead of guessing.
- **Announcements, discussions, what's new:** recent instructor posts, forum threads, and everything posted since you last checked.
- **Class list:** instructors and TAs with contact details. Students are left out on purpose (see Privacy).
- **Search:** `sync_course_materials` downloads and indexes a course; `search_course_materials` searches it. Search is hybrid: BM25 keyword search and embeddings, fused with reciprocal rank fusion.
- **Status:** whether the session is alive and what's indexed.

There is one write tool, `submit_assignment`. It isn't registered unless you set `AVENUE_MCP_ENABLE_WRITES=1`, so by default the model can't see it at all. With it on, the first call is always a dry run that shows what would be submitted, an actual submit needs `confirm=True`, and every attempt is logged locally. I haven't used it on a real assignment.

## How login works

D2L's official API needs an app registered by a Brightspace admin, which students can't get. So `avenue-mcp login` opens a real browser, you sign in with your MacID and 2FA, and the server saves the session cookies. After that it calls the same REST endpoints Avenue's own web pages use, with exactly your permissions.

Sessions last about 6.8 hours (measured, not what I expected; I'd assumed a day), so you log in again roughly twice a day. Search still works while logged out, since the index is on disk.

A few things I only found by testing against a real logged-in account:

- Brightspace is at `avenue.cllmcmaster.ca`. `avenue.mcmaster.ca` is just a landing page.
- The calendar endpoint rejects timestamps without milliseconds and returns the same 400 error as when the parameter is missing.
- A 403 with an HTML body doesn't mean your session expired; some course routes return it on a live session. The client now checks whether the session is alive before telling you to log in again.
- The "my submissions" route is blocked for students even though D2L documents it as a learner route. Assignments now say their submission status is unknown instead of wrongly claiming you haven't submitted.

## Privacy

- No AI model runs inside the server. It fetches and parses; your MCP client does the reasoning.
- Course files are indexed locally, with local embeddings (`bge-small-en-v1.5` via fastembed) in SQLite under `~/.avenue-mcp/`. Nothing is uploaded except what your MCP client sends to its own model.
- The class list route returns the full roster to students, with names and emails for every student in the course. The tool returns only instructors and TAs, plus a student count, so a lecture hall's personal information doesn't get sent to a model provider.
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

Log in, then check it worked:

```bash
.venv/bin/avenue-mcp login
.venv/bin/avenue-mcp status
```

Add it to your MCP client. For Claude Desktop or Claude Code:

```json
{
  "mcpServers": {
    "avenue": {
      "command": "/absolute/path/to/avenue2learn_mcp/.venv/bin/avenue-mcp",
      "args": ["serve"]
    }
  }
}
```

Then ask it to sync a course before searching it. The first sync downloads the embedding model (about 130 MB).

Rendering PowerPoint slides as images needs LibreOffice (`brew install --cask libreoffice` on macOS). PDFs work without it.

Commands:

| Command | What it does |
|---|---|
| `avenue-mcp login` | Sign in through a browser and save the session |
| `avenue-mcp status` | Session and index state (`--offline` skips the network) |
| `avenue-mcp serve` | Run the server over stdio (your MCP client does this) |
| `avenue-mcp logout` | Delete the saved session |
| `avenue-mcp reindex --course ID` | Clear a course's index so it gets rebuilt |

Settings are environment variables prefixed with `AVENUE_MCP_` (see `src/avenue_mcp/config.py`).

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

314 tests, no network needed. They include a mock Brightspace that runs every tool twice: once with every route allowed, and once with the instructor-only routes returning 403, so the fallback paths actually get tested.

## Retrieval evaluation

`evals/` scores search against 97 labelled questions over my own synced courses (12 courses, 434 documents, 8,048 chunks), using the server's own ranking code at its default `top_k=8`:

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
- Instructor posts are supposed to rank higher, but every indexed post has an unknown author role, so that boost never applies.
- Many lectures are indexed two or three times because instructors upload duplicates.

I drafted the first question set with an AI assistant from the index, then checked each one against the chunk text. Real questions are better, so I add the ones I actually ask to `evals/retrieval_questions.jsonl`.

## Use it responsibly

This is a study aid for material you already have access to. Your instructor's AI policy applies; check the course outline. Run it for your own account only, not on behalf of anyone else, and don't redistribute course materials, which belong to the instructors. It isn't approved by McMaster; real API access would have to come through UTS.

Not affiliated with McMaster University or D2L. "Avenue to Learn", "Brightspace" and "D2L" belong to their owners.
