from __future__ import annotations

import ssl
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from queue import Empty, Queue
from typing import Iterable, Optional

from indexer import save_to_index


@dataclass(frozen=True)
class CrawlJob:
    relevant_url: str
    origin_url: str
    depth: int


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        for k, v in attrs:
            if k.lower() == "href" and v:
                self.links.append(v)


class Crawler:
    """
    Threaded, back-pressured crawler using urllib.request (stdlib-only).

    Back-pressure is enforced via:
      - A bounded frontier Queue(maxsize=frontier_max_size)
      - A fixed-size worker pool (max_workers) which caps concurrent in-flight fetches
    """

    def __init__(
        self,
        *,
        max_workers: int = 16,
        frontier_max_size: int = 50_000,
        request_timeout_s: float = 10.0,
        max_response_bytes: int = 2 * 1024 * 1024,
        user_agent: str = "2vibed2Voyager/0.1 (urllib)",
        allow_insecure_ssl: bool = False,
        checkpoint_every_s: float = 30.0,
        checkpoint_db_path: str = "crawler_state.sqlite3",
    ) -> None:
        if max_workers <= 0:
            raise ValueError("max_workers must be > 0")
        if frontier_max_size <= 0:
            raise ValueError("frontier_max_size must be > 0")
        if request_timeout_s <= 0:
            raise ValueError("request_timeout_s must be > 0")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be > 0")
        if checkpoint_every_s <= 0:
            raise ValueError("checkpoint_every_s must be > 0")

        self._max_workers = max_workers
        self._frontier: Queue[Optional[CrawlJob]] = Queue(maxsize=frontier_max_size)
        self._request_timeout_s = request_timeout_s
        self._max_response_bytes = max_response_bytes
        self._user_agent = user_agent
        self._checkpoint_every_s = checkpoint_every_s
        self._checkpoint_db_path = checkpoint_db_path

        self._ssl_context = (
            ssl._create_unverified_context()
            if allow_insecure_ssl
            else ssl.create_default_context()
        )

        self._seen_lock = threading.Lock()
        self._seen: set[str] = set()

        self._stop_checkpoint = threading.Event()
        self._checkpoint_thread: Optional[threading.Thread] = None

        self._stats_lock = threading.Lock()
        self._fetched_pages = 0
        self._enqueued_urls = 0
        self._failed_fetches = 0

    def index(self, origin: str, k: int) -> None:
        """
        Crawl from origin up to depth k (inclusive).
        For now, "indexing" is a dummy save() that prints discovered links.
        """
        if k < 0:
            raise ValueError("k must be >= 0")

        origin_norm = self._normalize_url(origin, base=None)
        if origin_norm is None:
            raise ValueError("origin must be a valid absolute http(s) URL")

        self._mark_seen(origin_norm)
        self._frontier.put(CrawlJob(relevant_url=origin_norm, origin_url=origin_norm, depth=0))

        self._stop_checkpoint.clear()
        self._checkpoint_thread = threading.Thread(
            target=self._checkpoint_loop,
            name="crawler-checkpoint",
            daemon=True,
        )
        self._checkpoint_thread.start()

        threads = [
            threading.Thread(
                target=self._worker_loop,
                name=f"crawler-worker-{i}",
                args=(k,),
                daemon=False,
            )
            for i in range(self._max_workers)
        ]
        for t in threads:
            t.start()

        self._frontier.join()

        for _ in threads:
            self._frontier.put(None)
        for t in threads:
            t.join()

        self._stop_checkpoint.set()
        if self._checkpoint_thread is not None:
            self._checkpoint_thread.join(timeout=2.0)
        self._checkpoint_once()

    def stats(self) -> dict[str, int]:
        with self._stats_lock:
            return {
                "fetched_pages": self._fetched_pages,
                "enqueued_urls": self._enqueued_urls,
                "failed_fetches": self._failed_fetches,
                "seen_urls": len(self._seen),
                "frontier_size": self._frontier.qsize(),
            }

    def save(self, job: CrawlJob, *, html: str, discovered: Iterable[str]) -> None:
        """
        Persist the required triple (relevant_url, origin_url, depth) plus an inverted index
        into SQLite (WAL-enabled) so search can run while crawling is ongoing.
        """
        save_to_index(
            relevant_url=job.relevant_url,
            origin_url=job.origin_url,
            depth=job.depth,
            html=html,
        )

    def _worker_loop(self, max_depth: int) -> None:
        while True:
            try:
                job = self._frontier.get(timeout=0.5)
            except Empty:
                continue

            if job is None:
                self._frontier.task_done()
                return

            try:
                if job.depth > max_depth:
                    continue

                html = self._fetch_html(job.relevant_url)
                if html is None:
                    continue

                discovered = self._extract_and_normalize_links(
                    html=html,
                    base_url=job.relevant_url,
                )

                self.save(job, html=html, discovered=discovered)

                next_depth = job.depth + 1
                if next_depth <= max_depth:
                    for child in discovered:
                        if self._mark_seen(child):
                            self._frontier.put(
                                CrawlJob(
                                    relevant_url=child,
                                    origin_url=job.origin_url,
                                    depth=next_depth,
                                ),
                                block=True,
                            )
                            with self._stats_lock:
                                self._enqueued_urls += 1
            finally:
                self._frontier.task_done()

    def _fetch_html(self, url: str) -> Optional[str]:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self._user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Connection": "close",
            },
            method="GET",
        )

        try:
            with urllib.request.urlopen(
                req,
                timeout=self._request_timeout_s,
                context=self._ssl_context,
            ) as resp:
                ctype = resp.headers.get("Content-Type", "") or ""
                if "text/html" not in ctype.lower():
                    return None

                raw = self._read_with_cap(resp, self._max_response_bytes)
                if raw is None:
                    return None

                encoding = resp.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(encoding, errors="replace")
                except LookupError:
                    text = raw.decode("utf-8", errors="replace")

                with self._stats_lock:
                    self._fetched_pages += 1
                return text
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            with self._stats_lock:
                self._failed_fetches += 1
            return None

    @staticmethod
    def _read_with_cap(resp, max_bytes: int) -> Optional[bytes]:
        buf = bytearray()
        chunk_size = 32 * 1024
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            buf += chunk
            if len(buf) > max_bytes:
                return None
        return bytes(buf)

    def _extract_and_normalize_links(self, *, html: str, base_url: str) -> list[str]:
        parser = _LinkExtractor()
        try:
            parser.feed(html)
        except Exception:
            return []

        out: list[str] = []
        for href in parser.links:
            norm = self._normalize_url(href, base=base_url)
            if norm is None:
                continue
            out.append(norm)

        # Preserve order while removing duplicates within the page
        seen_local: set[str] = set()
        uniq: list[str] = []
        for u in out:
            if u in seen_local:
                continue
            seen_local.add(u)
            uniq.append(u)
        return uniq

    def _mark_seen(self, url: str) -> bool:
        with self._seen_lock:
            if url in self._seen:
                return False
            self._seen.add(url)
            return True

    def _checkpoint_loop(self) -> None:
        last = 0.0
        while not self._stop_checkpoint.is_set():
            now = time.time()
            if now - last >= self._checkpoint_every_s:
                self._checkpoint_once()
                last = now
            self._stop_checkpoint.wait(0.5)

    def _checkpoint_once(self) -> None:
        # Snapshot visited
        with self._seen_lock:
            visited = list(self._seen)

        # Snapshot frontier (Queue internals are guarded by its mutex)
        with self._frontier.mutex:
            frontier_items = [j for j in list(self._frontier.queue) if j is not None]

        conn = sqlite3.connect(self._checkpoint_db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=2000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crawler_state_meta (
                  id INTEGER PRIMARY KEY CHECK (id = 1),
                  updated_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crawler_state_visited (
                  url TEXT PRIMARY KEY
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crawler_state_frontier (
                  relevant_url TEXT NOT NULL,
                  origin_url   TEXT NOT NULL,
                  depth        INTEGER NOT NULL
                );
                """
            )

            with conn:
                conn.execute("DELETE FROM crawler_state_visited;")
                conn.executemany(
                    "INSERT INTO crawler_state_visited(url) VALUES (?);",
                    [(u,) for u in visited],
                )

                conn.execute("DELETE FROM crawler_state_frontier;")
                conn.executemany(
                    "INSERT INTO crawler_state_frontier(relevant_url, origin_url, depth) VALUES (?, ?, ?);",
                    [(j.relevant_url, j.origin_url, j.depth) for j in frontier_items],
                )

                conn.execute(
                    "INSERT INTO crawler_state_meta(id, updated_at) VALUES (1, ?) "
                    "ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at;",
                    (time.time(),),
                )
        finally:
            conn.close()

    @staticmethod
    def _normalize_url(raw_url: str, base: Optional[str]) -> Optional[str]:
        """
        Normalize into a canonical-ish absolute http(s) URL.
        - Resolves relative URLs against base when provided
        - Drops fragments
        - Normalizes scheme/host case
        - Removes default ports
        - Filters non-http(s) schemes (mailto:, javascript:, data:, etc.)
        """
        if base:
            raw_url = urllib.parse.urljoin(base, raw_url)

        raw_url, _frag = urllib.parse.urldefrag(raw_url)
        try:
            parts = urllib.parse.urlsplit(raw_url)
        except ValueError:
            return None

        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https"):
            return None

        if not parts.netloc:
            return None

        hostname = (parts.hostname or "").lower()
        if not hostname:
            return None

        port = parts.port
        default_port = 80 if scheme == "http" else 443
        netloc = hostname
        if port and port != default_port:
            netloc = f"{hostname}:{port}"

        path = parts.path or "/"
        # Collapse empty path to /
        if not path.startswith("/"):
            path = "/" + path

        return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


if __name__ == "__main__":
    # Simple manual run:
    #   python crawler.py https://example.com 1
    import sys

    if len(sys.argv) < 3:
        print("Usage: python crawler.py <origin_url> <depth_k>")
        raise SystemExit(2)

    origin_arg = sys.argv[1]
    k_arg = int(sys.argv[2])
    c = Crawler(max_workers=8, frontier_max_size=10_000)
    start = time.time()
    c.index(origin_arg, k_arg)
    end = time.time()
    print(f"Done in {end - start:.2f}s. Stats: {c.stats()}")
