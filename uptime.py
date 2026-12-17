#!/usr/bin/env python3
import socket
import sqlite3
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

USER_AGENT = "uptime-one-file/0.1"


def load_config(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def short_error(e):
    # "<urlopen error [Errno 111] Connection refused>" -> "connection refused"
    if isinstance(e, urllib.error.URLError) and not isinstance(e.reason, str):
        e = e.reason
    if isinstance(e, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(e, socket.gaierror):
        return "dns error"
    if isinstance(e, OSError) and e.strerror:
        return e.strerror.lower()
    text = str(getattr(e, "reason", e)) or e.__class__.__name__
    return text[:200]


def code_is_ok(code, expect):
    if expect is None:
        return 200 <= code < 400
    if isinstance(expect, int):
        return code == expect
    return code in expect


def check_http(url, timeout=10, expect=None, keyword=None):
    start = time.monotonic()
    body = ""
    # some sites block the default python user agent
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
            if keyword:
                body = resp.read(1_000_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        # server answered, but with 4xx/5xx - keep the code, it is useful
        code = e.code
    except Exception as e:
        ms = (time.monotonic() - start) * 1000
        return False, ms, None, short_error(e)
    ms = (time.monotonic() - start) * 1000

    if not code_is_ok(code, expect):
        return False, ms, code, f"unexpected status {code}"
    if keyword and keyword not in body:
        return False, ms, code, f"no '{keyword}' on the page"
    return True, ms, code, None


def check_tcp(host, port, timeout=10):
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        ok, error = True, None
    except OSError as e:
        ok, error = False, short_error(e)
    ms = (time.monotonic() - start) * 1000
    return ok, ms, None, error


def run_check(check, timeout=10):
    timeout = check.get("timeout", timeout)
    if "url" in check:
        return check_http(check["url"], timeout, check.get("expect"), check.get("keyword"))
    return check_tcp(check["host"], check["port"], timeout)


def open_db(path):
    db = sqlite3.connect(path)
    db.execute("""
        CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY,
            ts INTEGER NOT NULL,
            name TEXT NOT NULL,
            ok INTEGER NOT NULL,
            ms REAL,
            code INTEGER,
            error TEXT
        )""")
    db.execute("CREATE INDEX IF NOT EXISTS results_name_ts ON results (name, ts)")
    return db


def save_result(db, ts, name, ok, ms, code, error):
    db.execute(
        "INSERT INTO results (ts, name, ok, ms, code, error) VALUES (?, ?, ?, ?, ?, ?)",
        (ts, name, int(ok), ms, code, error),
    )


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "config.toml"
    cfg = load_config(path)
    db = open_db(cfg.get("db", "uptime.db"))
    now = int(time.time())
    checks = cfg.get("check", [])
    timeout = cfg.get("timeout", 10)
    # one slow site should not hold the others, so run them at the same time
    with ThreadPoolExecutor(max_workers=min(16, len(checks) or 1)) as pool:
        results = list(pool.map(lambda c: run_check(c, timeout), checks))
    for check, (ok, ms, code, error) in zip(checks, results):
        save_result(db, now, check["name"], ok, ms, code, error)
        print(check["name"], "UP" if ok else "DOWN", f"{ms:.0f}ms", code or error or "")
    db.commit()
    db.close()


if __name__ == "__main__":
    main()
