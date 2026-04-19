# 2vibed2Voyager

Stdlib-only crawler + incremental full-text search with **search-while-indexing**.

- **Crawler**: threaded `urllib.request` fetch + `html.parser` link extraction (no external libraries)
- **Indexer/Search**: SQLite inverted index with **WAL mode** so reads stay responsive during writes
- **Result contract**: every search hit returns **`(relevant_url, origin_url, depth)`**

## Quick start

### Requirements
- **Python**: 3.10+ (tested with 3.12)

No third‑party packages are required.

### Run the CLI
From the repo root:

```bash
python main.py https://example.com 2
```

Tip: keep \(k\) small on large sites while testing.

Arguments:
- **`origin`**: seed URL (absolute `http(s)` URL)
- **`k`**: max crawl depth (0 = only the origin page)
- **`--db`**: SQLite index path (default: `index.sqlite3`)
- **`--workers`**: crawler worker threads (default: 8)
- **`--frontier-max`**: bounded in-memory frontier size (default: 50000)

When the program starts, it will prompt if it finds an existing index DB:
- **Resume**: keep `index.sqlite3` and continue adding/updating pages
- **Start fresh**: delete the DB plus its `-wal` and `-shm` files

### Search while indexing
While crawling runs in the background, the CLI stays interactive:

- Type a query and press Enter
- Type `:q` / `:quit` / `exit` to quit

Example output:

```
- https://example.com/faq  (origin=https://example.com, depth=1)
```

## Architecture (how it works)

### Components (mapped to the “agents”)
- **Aria (Architect)**: system design decisions (stdlib-only, producer/consumer, back-pressure) and the DB shape needed for the triple.
- **Cypher (Protocol Engineer)**: crawling mechanics—URL normalization, depth‑\(k\) traversal, “never crawl twice”, network hardening.
- **Lex (Data Specialist)**: SQLite schema + inverted index + ranking; guarantees the triple `(relevant_url, origin_url, depth)`.
- **Unit (Integration Lead)**: CLI UX, live dashboard counters, and resume/fresh control flow.

### Data flow
1. **Frontier queue** holds crawl jobs: `(relevant_url, origin_url, depth)`.
2. **Worker threads** fetch HTML with `urllib.request`, extract outlinks with `html.parser`.
3. Each fetched page is written immediately to SQLite via the indexer:
   - `pages` stores `relevant_url`, `origin_url`, `depth`, `fetched_at`
   - `terms` + `postings` store the inverted index (term frequencies)
4. The CLI calls `search(query)` at any time; reads use a **read-only connection** while writes continue.

### Why SQLite WAL mode
The index is configured with:
- `PRAGMA journal_mode=WAL;`
- `PRAGMA synchronous=NORMAL;`
- `PRAGMA busy_timeout=...;`

In WAL mode, **readers can proceed while the writer is appending** (common-case), enabling the core requirement: *search while indexing*.

## Project files
- `main.py`: CLI + dashboard + interactive search loop
- `crawler.py`: threaded crawler with bounded frontier + checkpoint snapshots
- `indexer.py`: WAL-enabled SQLite indexer and query-time ranking
- `schema.sql`: reference schema (kept in sync with `indexer.py`)

## Notes / limitations (MVP)
- Pages are fetched as raw HTML only (no JS rendering).
- Keyword extraction is a simple tokenizer over visible text (scripts/styles ignored).
- Crawl checkpointing snapshots visited/frontier state to `crawler_state.sqlite3` (currently a snapshot, not an auto-resume loader).
