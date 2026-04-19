# Multi-Agent Workflow (Aria × Cypher × Lex × Unit)

This document captures how the “agent roles” mapped to concrete modules and decisions in the final implementation, with an emphasis on **stdlib-only Python** and **SQLite WAL mode** for search-while-indexing.

## Agent responsibilities → code ownership

- **Aria (Architect)** → system constraints + end-to-end shape
  - Locked in **native Python (stdlib-only)** as a non-negotiable constraint.
  - Chose a **producer–consumer** crawl pipeline with explicit **back-pressure**.
  - Required the integrity contract: search returns **`(relevant_url, origin_url, depth)`** for every hit.
  - Ensured persistence supports concurrent read/write via **SQLite + WAL**.

- **Cypher (Protocol Engineer)** → traversal, networking, and correctness
  - Implemented **URL normalization** (canonical-ish absolute `http(s)` URLs, no fragments).
  - Enforced depth-limited traversal: seed at depth 0, children at depth \(d+1\) up to \(k\).
  - Implemented “never crawl twice” within a run using a `seen` set guarded by a lock.
  - Hardened fetch: timeouts, content-type gating (index only `text/html`), response byte cap, and graceful error handling.
  - Implemented **back-pressure** using a bounded frontier: `Queue(maxsize=frontier_max)`.

- **Lex (Data Specialist)** → indexing + relevance + concurrent search
  - Built the SQLite schema and the inverted index (`pages`, `terms`, `postings`).
  - Implemented keyword extraction using `html.parser` + a minimal tokenizer.
  - Implemented ranking: match **any** query term, rank by `SUM(tf)` across matched terms.
  - Designed for **search during writes**:
    - writer connections in **WAL mode**
    - search uses a **read-only connection** (`mode=ro`) + a short retry loop for transient locks

- **Unit (Integration Lead)** → CLI and runtime visibility
  - Implemented `main.py` CLI: `origin`, `k`, `--db`, `--workers`, `--frontier-max`.
  - Added a **resume vs fresh** prompt when a non-empty DB is detected.
  - Added a live dashboard line: queue depth, live worker count, indexed page count.
  - Provided the interactive `search>` loop while indexing runs in a background thread.

## Interaction model (what talks to what)

### Crawl + index pipeline
1. **Unit** starts the system via `main.py`, spawns:
   - an indexing thread that calls `Crawler.index(origin, k)`
   - a dashboard thread that periodically reports queue/workers/pages
2. **Cypher**’s crawler worker threads:
   - fetch `text/html` via `urllib.request`
   - extract outlinks via `html.parser`
   - enqueue child jobs while respecting the bounded frontier
3. **Lex**’s indexer is invoked per fetched page:
   - write `pages(relevant_url, origin_url, depth, fetched_at)`
   - update inverted index (`terms`, `postings`)
4. **Unit**’s interactive loop calls Lex’s `search(query)` at any time, even while crawling is still inserting rows.

### Why “native Python” mattered
The core requirement was implemented without third-party dependencies:
- Networking: `urllib.request`, `urllib.parse`, `ssl`
- HTML parsing: `html.parser`
- Concurrency/back-pressure: `threading`, `queue.Queue(maxsize=...)`
- Storage: `sqlite3` with WAL

This constraint shaped the architecture:
- **Threads** were chosen because `urllib.request` is blocking.
- The frontier uses a bounded `Queue` to keep memory and sockets bounded.
- Text/link extraction stays simple and robust (no browser rendering; no external parsers).

## SQLite WAL decision (search while indexing)

The database layer is configured to support the “search while indexing” requirement:
- Writer connections enable:
  - `PRAGMA journal_mode=WAL;`
  - `PRAGMA synchronous=NORMAL;`
  - `PRAGMA busy_timeout=...;`
- Search uses a **read-only connection** to reduce interference and prevent accidental writes.

In practice, WAL allows:
- the crawler/indexer to keep appending changes
- the CLI to run queries against a stable snapshot concurrently

## Back-pressure: how we keep the crawl stable

Two explicit caps bound resource usage:
- **Bounded frontier queue**: prevents unbounded growth when pages have high fan-out.
- **Fixed worker pool**: caps concurrent in-flight requests and parser work.

This ensures the system degrades by slowing down (blocking on the frontier) instead of crashing due to memory or socket exhaustion.

## Persistence and integrity contract

The contract is enforced at the storage boundary:
- Every indexed page row stores:
  - `relevant_url` (the page’s canonical URL)
  - `origin_url` (the seed that led to this page)
  - `depth` (distance from the seed)
- Search returns results directly from `pages` as:
  - **`(relevant_url, origin_url, depth)`**

