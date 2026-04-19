from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

from crawler import Crawler
from indexer import search as search_index


def _enable_vt_mode_if_windows() -> bool:
    """
    Best-effort enable ANSI/VT sequences on Windows 10+ consoles.
    Returns True if VT sequences are likely supported/enabled.
    """
    if os.name != "nt":
        return True

    # Try enabling Virtual Terminal Processing using Win32 API (stdlib via ctypes).
    try:
        import ctypes  # noqa: PLC0415

        kernel32 = ctypes.windll.kernel32
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)) == 0:
            return False
        new_mode = mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        if kernel32.SetConsoleMode(handle, new_mode) == 0:
            return False
        return True
    except Exception:
        return False


def _prompt_resume_or_fresh(*, db_path: str) -> str:
    """
    Returns:
      - "resume": keep existing DB/index state
      - "fresh": delete existing DB (+ -wal/-shm if present) before continuing
    """
    p = Path(db_path)
    if not p.exists():
        return "resume"

    pages = _count_pages_indexed(db_path)
    if pages <= 0:
        # DB exists but empty/uninitialized; treat as resumable without prompting.
        return "resume"

    while True:
        choice = input(
            f"Found saved state in '{p.name}' ({pages} pages indexed). Resume or Start Fresh? [R/F]: "
        ).strip().lower()
        if choice in ("r", "resume", ""):
            return "resume"
        if choice in ("f", "fresh", "start", "start fresh", "start-fresh"):
            return "fresh"
        print("Please type 'R' to resume or 'F' to start fresh.")


def _delete_sqlite_state(db_path: str) -> None:
    p = Path(db_path)
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(p) + suffix).unlink(missing_ok=True)
        except TypeError:
            # Python < 3.8 compatibility: missing_ok not available (kept defensive)
            fp = Path(str(p) + suffix)
            if fp.exists():
                fp.unlink()


def _count_pages_indexed(db_path: str) -> int:
    deadline = time.time() + 1.0
    last_err: Exception | None = None
    p = Path(db_path).expanduser()
    try:
        p = p.resolve()
    except Exception:
        # If resolution fails, we still try best-effort below.
        pass

    def _connect_ro() -> sqlite3.Connection:
        # On Windows, sqlite "file:" URIs require forward slashes and a drive-aware form:
        #   file:/C:/path/to/db.sqlite3?mode=ro
        # Backslashes/spaces in a raw path can cause "unable to open database file".
        abs_posix = str(p).replace("\\", "/")
        if len(abs_posix) >= 2 and abs_posix[1] == ":":
            uri = f"file:/{abs_posix}?mode=ro"
            return sqlite3.connect(
                uri,
                uri=True,
                timeout=1.0,
                isolation_level=None,
                check_same_thread=True,
            )
        return sqlite3.connect(
            str(p),
            timeout=1.0,
            isolation_level=None,
            check_same_thread=True,
        )

    while time.time() < deadline:
        try:
            conn = _connect_ro()
            try:
                row = conn.execute("SELECT COUNT(*) FROM pages;").fetchone()
                return int(row[0] if row else 0)
            finally:
                conn.close()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if (
                "locked" in msg
                or "busy" in msg
                or "no such table" in msg
                or "unable to open database file" in msg
            ):
                last_err = e
                time.sleep(0.03)
                continue
            raise
        except sqlite3.Error as e:
            last_err = e
            time.sleep(0.03)
            continue
    if last_err is not None:
        return 0
    return 0


def _crawler_worker_count(prefix: str = "crawler-worker-") -> int:
    return sum(1 for t in threading.enumerate() if t.name.startswith(prefix) and t.is_alive())


def _dashboard_loop(
    *,
    crawler: Crawler,
    db_path: str,
    stop: threading.Event,
    print_lock: threading.Lock,
    vt_enabled: bool,
    interval_s: float = 1.0,
) -> None:
    while not stop.is_set():
        st = crawler.stats()
        queue_depth = int(st.get("frontier_size", 0))
        alive_workers = _crawler_worker_count()
        indexed_pages = _count_pages_indexed(db_path)

        with print_lock:
            if vt_enabled:
                # Status line is kept directly above the prompt line:
                # move cursor up 1 line, clear, write status, move back down.
                sys.stdout.write("\x1b[1A")  # cursor up
                sys.stdout.write("\r\x1b[2K")  # clear line
                sys.stdout.write(
                    f"queue={queue_depth} | workers_alive={alive_workers} | pages_indexed={indexed_pages}"
                )
                sys.stdout.write("\n")  # return to prompt line
                sys.stdout.flush()
            else:
                # Fallback: print periodic status lines (won't overwrite input safely everywhere).
                print(
                    f"[status] queue={queue_depth} | workers_alive={alive_workers} | pages_indexed={indexed_pages}",
                    flush=True,
                )
        stop.wait(interval_s)

    with print_lock:
        if vt_enabled:
            # Ensure we end on a clean line
            sys.stdout.write("\n")
            sys.stdout.flush()


def _run_indexing(*, crawler: Crawler, origin: str, k: int, done: threading.Event) -> None:
    try:
        crawler.index(origin, k)
    finally:
        done.set()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="2vibed2Voyager: crawl + search (search while indexing).")
    p.add_argument("origin", help="Origin URL to start crawling from (absolute http(s) URL).")
    p.add_argument("k", type=int, help="Max crawl depth (k >= 0).")
    p.add_argument("--db", default="index.sqlite3", help="SQLite DB path (default: index.sqlite3).")
    p.add_argument("--workers", type=int, default=8, help="Crawler worker threads (default: 8).")
    p.add_argument(
        "--frontier-max",
        type=int,
        default=50_000,
        help="Max queued URLs (back-pressure) (default: 50000).",
    )
    args = p.parse_args(argv)

    db_path = str(Path(args.db))

    mode = _prompt_resume_or_fresh(db_path=db_path)
    if mode == "fresh":
        _delete_sqlite_state(db_path)

    crawler = Crawler(max_workers=int(args.workers), frontier_max_size=int(args.frontier_max))

    indexing_done = threading.Event()
    dashboard_stop = threading.Event()
    print_lock = threading.Lock()
    vt_enabled = _enable_vt_mode_if_windows()

    index_thread = threading.Thread(
        target=_run_indexing,
        name="index-thread",
        kwargs={"crawler": crawler, "origin": args.origin, "k": int(args.k), "done": indexing_done},
        daemon=True,
    )
    index_thread.start()

    dash_thread = threading.Thread(
        target=_dashboard_loop,
        name="dashboard-thread",
        kwargs={
            "crawler": crawler,
            "db_path": db_path,
            "stop": dashboard_stop,
            "print_lock": print_lock,
            "vt_enabled": vt_enabled,
        },
        daemon=True,
    )

    with print_lock:
        if vt_enabled:
            # Reserve a dedicated status line above the prompt.
            print("queue=? | workers_alive=? | pages_indexed=?", flush=True)
        print(
            "\nInteractive search is ready. Type a query and press Enter.\n"
            "- Empty line: no-op\n"
            "- ':q' / ':quit' / 'exit': quit\n",
            flush=True,
        )

    dash_thread.start()

    try:
        while True:
            try:
                q = input("search> ").strip()
            except (EOFError, KeyboardInterrupt):
                break

            if not q:
                if indexing_done.is_set():
                    with print_lock:
                        print("(indexing finished)", flush=True)
                continue

            if q.lower() in (":q", ":quit", "quit", "exit"):
                break

            results = search_index(q, limit=20, db_path=db_path)
            with print_lock:
                if vt_enabled:
                    # Keep output below the status line, above next prompt.
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                if not results:
                    print("(no matches)", flush=True)
                else:
                    for relevant_url, origin_url, depth in results:
                        print(f"- {relevant_url}  (origin={origin_url}, depth={depth})")
    finally:
        dashboard_stop.set()
        dash_thread.join(timeout=2.0)

    with print_lock:
        if indexing_done.is_set():
            print("Bye. (indexing completed)", flush=True)
        else:
            print("Bye. (indexing still running in background thread)", flush=True)
            print("Tip: let it finish or rerun later to continue searching.", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

