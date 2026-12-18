#!/usr/bin/env python3
import argparse
import html
import socket
import sqlite3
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


def target_of(check):
    if "url" in check:
        return check["url"]
    return f"{check['host']}:{check['port']}"


def load_history(db, since):
    history = {}
    rows = db.execute(
        "SELECT name, ts, ok, ms, code, error FROM results WHERE ts >= ? ORDER BY ts",
        (since,),
    )
    for name, ts, ok, ms, code, error in rows:
        history.setdefault(name, []).append((ts, bool(ok), ms, code, error))
    return history


def uptime_percent(items):
    if not items:
        return None
    good = sum(1 for item in items if item[1])
    return good * 100 / len(items)


def fmt_percent(p):
    if p is None:
        return ""
    if p == 100:
        return "100%"
    # 99.999 should not turn into 100.00
    return f"{int(p * 100) / 100:.2f}%"


def fmt_time(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 960px; padding: 0 1rem; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; padding: .5rem; border-bottom: 1px solid #ddd; }}
.up {{ color: #0a7a0a; }}
.down {{ color: #c62828; font-weight: bold; }}
</style>
</head>
<body>
<h1>{title}</h1>
<p>Updated {updated}</p>
<table>
<tr><th>Name</th><th>Target</th><th>Status</th><th>Response</th><th>Uptime 24h</th><th>Last check</th></tr>
{rows}
</table>
</body>
</html>
"""


def render_report(checks, history, now, title="Uptime"):
    rows = []
    for check in checks:
        name = check["name"]
        items = history.get(name, [])
        if items:
            ts, ok, ms, code, error = items[-1]
            status = '<span class="up">UP</span>' if ok else '<span class="down">DOWN</span>'
            if error:
                status += " " + html.escape(error)
            resp = f"{ms:.0f} ms"
            last = fmt_time(ts)
        else:
            status, resp, last = "no data", "", ""
        rows.append(
            f"<tr><td>{html.escape(name)}</td><td>{html.escape(target_of(check))}</td>"
            f"<td>{status}</td><td>{resp}</td><td>{fmt_percent(uptime_percent(items))}</td>"
            f"<td>{last}</td></tr>"
        )
    return PAGE.format(title=html.escape(title), updated=fmt_time(now), rows="\n".join(rows))


def run_all(db, checks, now, timeout):
    # one slow site should not hold the others, so run them at the same time
    with ThreadPoolExecutor(max_workers=min(16, len(checks) or 1)) as pool:
        results = list(pool.map(lambda c: run_check(c, timeout), checks))
    for check, (ok, ms, code, error) in zip(checks, results):
        save_result(db, now, check["name"], ok, ms, code, error)
        print(check["name"], "UP" if ok else "DOWN", f"{ms:.0f}ms", code or error or "")
    db.commit()


def main():
    parser = argparse.ArgumentParser(description="Check sites and ports, write a static status page.")
    parser.add_argument("-c", "--config", default="config.toml")
    parser.add_argument("--no-check", action="store_true", help="only rebuild the page from history")
    args = parser.parse_args()

    cfg = load_config(args.config)
    db = open_db(cfg.get("db", "uptime.db"))
    now = int(time.time())
    checks = cfg.get("check", [])
    if not args.no_check:
        run_all(db, checks, now, cfg.get("timeout", 10))

    history = load_history(db, now - 24 * 3600)
    page = render_report(checks, history, now, cfg.get("title", "Uptime"))
    with open(cfg.get("report", "status.html"), "w", encoding="utf-8") as f:
        f.write(page)
    db.close()


if __name__ == "__main__":
    main()
