from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._ignore_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._ignore_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript") and self._ignore_depth > 0:
            self._ignore_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        if data:
            self._chunks.append(data)

    def text(self) -> str:
        return " ".join(self._chunks)


_WORD_RE = re.compile(r"[A-Za-z0-9]{2,}")


def extract_keywords(html: str) -> Counter[str]:
    """
    Extract simple keywords from HTML using stdlib only.
    Returns term frequency counts (lowercased).
    """
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:
        return Counter()

    text = parser.text().lower()
    return Counter(_WORD_RE.findall(text))


class Indexer:
    """
    SQLite-backed indexer designed for concurrent reads during writes.

    - WAL mode: allows readers (search) while writer (crawler) inserts.
    - Thread-local connections: crawler workers can call save concurrently.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._local = threading.local()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            isolation_level=None,  # autocommit; we manage transactions explicitly
            check_same_thread=True,
        )
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _connect_readonly(self) -> sqlite3.Connection:
        # Read-only connection helps avoid writer/reader interference.
        # WAL still allows readers during writes, but this prevents accidental writes in search().
        conn = sqlite3.connect(
            f"file:{self._db_path}?mode=ro",
            uri=True,
            timeout=1.0,
            isolation_level=None,
            check_same_thread=True,
        )
        conn.execute("PRAGMA busy_timeout=1000;")
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _init_db(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pages (
                  page_id      INTEGER PRIMARY KEY,
                  relevant_url TEXT    NOT NULL,
                  origin_url   TEXT    NOT NULL,
                  depth        INTEGER NOT NULL CHECK (depth >= 0),
                  fetched_at   INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_pages_relevant_url ON pages(relevant_url);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_pages_origin_depth ON pages(origin_url, depth);"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS ix_pages_depth ON pages(depth);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS terms (
                  term_id INTEGER PRIMARY KEY,
                  term    TEXT NOT NULL
                );
                """
            )
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_terms_term ON terms(term);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS postings (
                  term_id INTEGER NOT NULL,
                  page_id INTEGER NOT NULL,
                  tf      INTEGER NOT NULL CHECK (tf > 0),
                  PRIMARY KEY (term_id, page_id),
                  FOREIGN KEY (term_id) REFERENCES terms(term_id) ON DELETE CASCADE,
                  FOREIGN KEY (page_id) REFERENCES pages(page_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS ix_postings_term ON postings(term_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_postings_page ON postings(page_id);")
        finally:
            conn.close()

    def save_to_index(self, *, relevant_url: str, origin_url: str, depth: int, html: str) -> None:
        """
        Persist the triple (relevant_url, origin_url, depth) and an inverted index mapping
        extracted keywords -> relevant_url.
        """
        keywords = extract_keywords(html)
        if not keywords:
            keywords = Counter()

        conn = self._get_conn()
        now = int(time.time())

        conn.execute("BEGIN;")
        try:
            conn.execute(
                """
                INSERT INTO pages(relevant_url, origin_url, depth, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(relevant_url) DO UPDATE SET
                  origin_url = excluded.origin_url,
                  depth = excluded.depth,
                  fetched_at = excluded.fetched_at;
                """,
                (relevant_url, origin_url, depth, now),
            )
            page_id = conn.execute(
                "SELECT page_id FROM pages WHERE relevant_url = ?;", (relevant_url,)
            ).fetchone()[0]

            if keywords:
                conn.execute("DELETE FROM postings WHERE page_id = ?;", (page_id,))

                for term, tf in keywords.items():
                    conn.execute(
                        "INSERT INTO terms(term) VALUES (?) ON CONFLICT(term) DO NOTHING;",
                        (term,),
                    )
                    term_id = conn.execute(
                        "SELECT term_id FROM terms WHERE term = ?;", (term,)
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT INTO postings(term_id, page_id, tf) VALUES (?, ?, ?);",
                        (term_id, page_id, int(tf)),
                    )

            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    def search(self, query: str, *, limit: int = 20) -> list[tuple[str, str, int]]:
        """
        Return a list of (relevant_url, origin_url, depth).

        Keyword-matching algorithm:
        - Tokenize query into keywords.
        - Find pages that match ANY query term via postings.
        - Rank by sum(tf) across matched terms (simple, fast baseline).

        Concurrency:
        - Uses a read-only SQLite connection (WAL-friendly).
        - Retries briefly on transient "database is locked".
        """
        q_terms = [t.lower() for t in _WORD_RE.findall(query or "")]
        if not q_terms or limit <= 0:
            return []

        placeholders = ",".join("?" for _ in q_terms)
        sql = f"""
            SELECT p.relevant_url, p.origin_url, p.depth, SUM(po.tf) AS score
            FROM terms t
            JOIN postings po ON po.term_id = t.term_id
            JOIN pages p ON p.page_id = po.page_id
            WHERE t.term IN ({placeholders})
            GROUP BY p.page_id
            ORDER BY score DESC, p.depth ASC, p.relevant_url ASC
            LIMIT ?;
        """
        params = [*q_terms, int(limit)]

        # Small retry loop to be robust to edge-case locking moments.
        deadline = time.time() + 1.0
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            try:
                conn = self._connect_readonly()
                try:
                    rows = conn.execute(sql, params).fetchall()
                finally:
                    conn.close()
                return [(r[0], r[1], int(r[2])) for r in rows]
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if "locked" in msg or "busy" in msg:
                    last_err = e
                    time.sleep(0.03)
                    continue
                raise

        if last_err is not None:
            return []
        return []


_DEFAULT_INDEXER: Optional[Indexer] = None
_DEFAULT_LOCK = threading.Lock()


def get_indexer(db_path: str | Path = "index.sqlite3") -> Indexer:
    global _DEFAULT_INDEXER
    with _DEFAULT_LOCK:
        if _DEFAULT_INDEXER is None:
            _DEFAULT_INDEXER = Indexer(db_path)
        return _DEFAULT_INDEXER


def save_to_index(*, relevant_url: str, origin_url: str, depth: int, html: str, db_path: str | Path = "index.sqlite3") -> None:
    get_indexer(db_path).save_to_index(
        relevant_url=relevant_url,
        origin_url=origin_url,
        depth=depth,
        html=html,
    )


def search(query: str, *, limit: int = 20, db_path: str | Path = "index.sqlite3") -> list[tuple[str, str, int]]:
    return get_indexer(db_path).search(query, limit=limit)

