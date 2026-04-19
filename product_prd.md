# Product PRD — 2vibed2Voyager (Multi-Agent Crawler & Search)

## 1) Problem Statement
We need a web crawler that **indexes pages while it is still crawling** ("search-while-indexing") and supports large crawls without exhausting memory, file descriptors, or network resources.

Key constraints:
- **Implementation**: **Python 3.10+** using **stdlib only** (`urllib.request`, `urllib.parse`, `ssl`, `html.parser`, `re`, `sqlite3`, `threading`, `queue`; optional `asyncio` only for orchestration).
- **Library policy**: **no external crawling/scraping libraries** for core crawl logic (no Scrapy / Selenium / Playwright / BeautifulSoup / Requests).
- **Persistence**: **SQLite** via Python `sqlite3` to support concurrent reads (search) while crawling is writing.
- **Integrity**: every indexed page must store **`origin_url`** and **`depth`** so search can return the triple **`(relevant_url, origin_url, depth)`**.

## 2) Goals / Non-Goals
- **Goals**
  - Crawl from one or more seed URLs up to a max depth \(k\).
  - Never crawl the same normalized URL twice.
  - Extract text + links, build a searchable index incrementally.
  - Provide search results while crawling is ongoing.
  - Remain stable under large-scale crawls via explicit back-pressure.

- **Non-goals (for MVP)**
  - Full browser rendering (no JS execution).
  - Perfect content extraction/boilerplate removal.
  - Distributed crawling across multiple machines.

## 3) System Overview (Producer-Consumer)
We use a decoupled pipeline:
- **Producer**: URL frontier (queue) emits crawl jobs `(url, origin_url, depth)`.
- **Consumers (fetch workers)**: fetch + parse HTML, extract text + outlinks.
- **Indexer**: writes page metadata + tokens/terms to SQLite as soon as each page completes.
- **Searcher**: reads SQLite at any time and returns `(relevant_url, origin_url, depth)` with ranking.

The architecture is intentionally built so indexing and search do not depend on crawl completion.

## 4) Concurrency Model: Threads + bounded queues (stdlib-only)
### Decision
Because `urllib.request` is blocking, the default design is:
- a **bounded** `queue.Queue(maxsize=frontierMaxSize)` as the in-memory frontier
- a **fixed** worker pool of `threading.Thread` to fetch/parse pages
- SQLite writes performed by the indexer using **thread-local connections** (one per worker thread) with short transactions

This is a classic producer–consumer pipeline using only Python stdlib.

### Optional note on `asyncio`
`asyncio` is **not required**. If used, it is only as an orchestration layer that submits blocking fetch/parse work via an executor (i.e., it does not magically make `urllib.request` non-blocking).

### When additional offloading is allowed
If CPU-bound processing becomes a bottleneck (measured), we may offload specific steps to:
- `ThreadPoolExecutor` (if it releases the GIL enough / simplicity wins), or
- `multiprocessing` / `ProcessPoolExecutor` for heavy CPU work

This must not violate "search-while-indexing"; the indexer must continue committing results incrementally.

## 5) Back-Pressure Strategy (Large-Scale Crawl)
Back-pressure is enforced at *multiple choke points* so the system remains stable under high fan-out and slow downstream components.

### 5.1 Bounded Frontier (blocking `queue.Queue`)
- Use `frontier = queue.Queue(maxsize=frontierMaxSize)`.
- When producers (link discoverers) attempt to enqueue and the queue is full, they **block** (or time out and take an alternate action).
- This is the primary in-memory back-pressure mechanism in Python terms.

### 5.2 Bounded In-Flight Fetches (worker count or `threading.Semaphore`)
- Cap in-flight fetches by:
  - a fixed number of worker threads, and/or
  - a `threading.Semaphore(maxConcurrentFetches)` acquired before `urlopen()` and released after parsing
- This controls socket usage and keeps pressure proportional to system capacity.

### 5.3 “Never Crawl Twice” (within a run)
Within a single run, dedup is enforced by a lock-guarded in-memory set of normalized URLs. This prevents repeated enqueues during high fan-out crawls. (Persistent dedup across restarts is a recommended production upgrade.)

### 5.5 DB Write Back-Pressure (Commit Discipline)
SQLite writes can become the bottleneck. The crawler must slow down rather than accumulating unbounded “to-write” buffers.
- Use **small, frequent transactions** (batch size configurable) in the indexer/writer thread.
- If write latency increases, back-pressure should propagate by:
  - letting producer threads block on the bounded queues, and/or
  - reducing effective fetch concurrency (fewer workers or a smaller semaphore)

### 5.6 Timeouts + Size Caps
To avoid pathological pages:
- Per-request timeout via `urllib.request.urlopen(..., timeout=seconds)`.
- Max response size cap while reading (stop after N bytes, even if the server continues streaming).
- Content-type gating (index only `text/html` for MVP).

## 6) Networking / SSL (stdlib-only)
- **TLS verification default**: use `ssl.create_default_context()` so certificates are verified by default.
- **Custom CA (optional)**: allow `ctx.load_verify_locations(cafile=...)` for enterprise/self-hosted roots.
- **Insecure mode (optional, never default)**: support a flag that disables verification only for debugging; it must be explicit and off by default.

## 7) Link Extraction & HTML Parsing
- **HTML parsing**: extract links/text using `html.parser` (or minimal targeted `re` where safe).
- **Prohibited**: BeautifulSoup / Scrapy / Selenium / Playwright or any non-stdlib HTML/crawling stack for core logic.

## 8) Database Schema (Lex needs this for search triples)
SQLite must support **concurrent read/write** so search remains responsive while the crawler is writing. The implementation must:

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000; -- value configurable
```

And it must use **short write transactions** (small batches, frequent commits) so readers are not blocked for long.

Below is the minimum schema to satisfy search-while-indexing and the required triple.

### 8.1 Core Tables
#### `pages`
Stores the source-of-truth required triple for every indexed page. **The search triple comes from this table**.

**Standardized DDL**: use the exact SQL in `schema.sql` (repo root). At minimum it defines:
- `pages(relevant_url, origin_url, depth, fetched_at)` with `UNIQUE(relevant_url)` to enforce “never crawl twice”
- an index on `(origin_url, depth)` to efficiently return/filter/group by crawl provenance

Column intent (as standardized in `schema.sql`):
- `relevant_url` TEXT NOT NULL (canonical/normalized URL of this page)
- `origin_url` TEXT NOT NULL (seed URL that produced this crawl)
- `depth` INTEGER NOT NULL (depth from origin/seed)
- `fetched_at` INTEGER NOT NULL (timestamp)

**Indexes**
- UNIQUE(`relevant_url`)
- INDEX(`origin_url`, `depth`)

#### `terms`
Dictionary of normalized tokens.
- `id` INTEGER PRIMARY KEY
- `term` TEXT NOT NULL UNIQUE

**Index**
- UNIQUE(`term`)

#### `postings`
Inverted index mapping terms to pages with lightweight scoring signals.
- `term_id` INTEGER NOT NULL REFERENCES `terms`(`id`)
- `page_id` INTEGER NOT NULL REFERENCES `pages`(`id`)
- `tf` INTEGER NOT NULL               (term frequency in page)
- `positions` BLOB or TEXT            (optional; omit for MVP if not needed)
- PRIMARY KEY (`term_id`, `page_id`)

**Indexes**
- INDEX(`page_id`)

This schema allows Lex to compute relevance scores while still returning the required triple by joining through `pages`.

### 8.2 Crawl checkpointing (implemented)
The crawler periodically snapshots crawl state to `crawler_state.sqlite3` in WAL mode:
- visited URL set
- in-memory frontier contents
- last update timestamp

This is currently a checkpoint snapshot (useful for inspection/visibility). Loading checkpoints to resume crawl traversal is a recommended follow-up.

## 9) Search Contract / Integrity
Given a query string, `search()` returns a ranked list of:
- `relevant_url`
- `origin_url`
- `depth`

Contract note: **`search(query)` must return exactly** `(relevant_url, origin_url, depth)` **from `pages`**. The inverted index may reference `page_id`, but the required triple must always be sourced from `pages`.

## 10) Python Implementation Notes (Aria baseline)
- **Networking**: use `urllib.request` + `urllib.parse`; normalize URLs before dedup checks.
- **Timeouts/limits**: always set `urlopen(..., timeout=...)` and enforce a byte cap while reading responses.
- **HTML parsing**: use `html.parser` (or minimal `re`) for link extraction and text.
- **SQLite access model**: enable WAL + busy timeout; keep write transactions short. Search must use separate read connections (read-only where possible).
- **Resilience**: network/parse errors must not crash the crawl; mark `frontier.status='failed'` and continue.
- **Note (MVP)**: the crawler handles fetch failures by counting them and skipping the page; a durable per-URL status table is a recommended follow-up for production.
- **Search-while-indexing**: commit frequently in small batches so readers remain responsive under write load.

## 11) Aria Acceptance Checklist
- [ ] Architecture remains producer-consumer with explicit back-pressure.
- [ ] Crawl dedup prevents repeated work within a run.
- [ ] Search endpoint returns `(relevant_url, origin_url, depth)` during active crawling.
- [ ] No non-Python stack references; all components are implementable with Python 3.10+ stdlib + `sqlite3` only.

