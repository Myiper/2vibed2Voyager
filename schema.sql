-- SQLite schema for search-while-indexing.
-- Keep this file in sync with the implementation.

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- One row per indexed page (the “relevant_url” is the page URL).
CREATE TABLE IF NOT EXISTS pages (
  page_id      INTEGER PRIMARY KEY,
  relevant_url TEXT    NOT NULL,      -- canonical URL of this page
  origin_url   TEXT    NOT NULL,      -- seed URL that produced this crawl
  depth        INTEGER NOT NULL CHECK (depth >= 0),
  fetched_at   INTEGER NOT NULL       -- unix epoch seconds
);

-- Never index the same relevant_url twice (never crawl twice rule).
CREATE UNIQUE INDEX IF NOT EXISTS ux_pages_relevant_url
ON pages(relevant_url);

-- Efficient filtering/grouping for returning (relevant_url, origin_url, depth).
CREATE INDEX IF NOT EXISTS ix_pages_origin_depth
ON pages(origin_url, depth);

-- Optional: if you frequently filter by depth alone.
CREATE INDEX IF NOT EXISTS ix_pages_depth
ON pages(depth);

-- Minimal inverted index (term -> page, with term frequency).
CREATE TABLE IF NOT EXISTS terms (
  term_id INTEGER PRIMARY KEY,
  term    TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_terms_term
ON terms(term);

CREATE TABLE IF NOT EXISTS postings (
  term_id INTEGER NOT NULL,
  page_id INTEGER NOT NULL,
  tf      INTEGER NOT NULL CHECK (tf > 0),
  PRIMARY KEY (term_id, page_id),
  FOREIGN KEY (term_id) REFERENCES terms(term_id) ON DELETE CASCADE,
  FOREIGN KEY (page_id) REFERENCES pages(page_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_postings_term
ON postings(term_id);

CREATE INDEX IF NOT EXISTS ix_postings_page
ON postings(page_id);

