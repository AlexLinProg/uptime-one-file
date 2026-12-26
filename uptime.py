#!/usr/bin/env python3
import argparse
import html
import os
import socket
import sqlite3
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

USER_AGENT = "uptime-one-file/0.1"


class ConfigError(Exception):
    pass


def load_config(path):
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path} not found, copy config.example.toml to start")
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")
    validate_config(cfg)
    return cfg


def validate_config(cfg):
    checks = cfg.get("check")
    if not isinstance(checks, list) or not checks:
        raise ConfigError("no [[check]] in config")
    keep = cfg.get("keep_days", 30)
    if not isinstance(keep, (int, float)) or keep < 1:
        raise ConfigError("keep_days must be 1 or more")
    seen = set()
    for i, check in enumerate(checks, 1):
        name = check.get("name")
        if not name:
            raise ConfigError(f"check #{i} has no name")
        if name in seen:
            # history is stored by name, two checks with one name would mix
            raise ConfigError(f"two checks are called '{name}'")
        seen.add(name)
        if "url" in check:
            url = check["url"]
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise ConfigError(f"'{name}': url must start with http:// or https://")
        elif "host" in check:
            if not isinstance(check["host"], str):
                raise ConfigError(f"'{name}': host must be text")
            port = check.get("port")
            if not isinstance(port, int) or not 0 < port < 65536:
                raise ConfigError(f"'{name}': port must be a number 1-65535")
        else:
            raise ConfigError(f"'{name}': need url, or host and port")
        timeout = check.get("timeout", cfg.get("timeout", 10))
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigError(f"'{name}': timeout must be a positive number")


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


def check_once(check, timeout):
    if "url" in check:
        return check_http(check["url"], timeout, check.get("expect"), check.get("keyword"))
    return check_tcp(check["host"], check["port"], timeout)


def run_check(check, timeout=10, retries=1, retry_delay=2):
    # one lost packet is not an outage, so try again before saying "down"
    timeout = check.get("timeout", timeout)
    result = check_once(check, timeout)
    for _ in range(retries):
        if result[0]:
            break
        time.sleep(retry_delay)
        result = check_once(check, timeout)
    return result


def open_db(path):
    # if one run is slow the next one from cron can start, wait for the lock instead of failing
    db = sqlite3.connect(path, timeout=30)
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


def delete_old(db, before):
    db.execute("DELETE FROM results WHERE ts < ?", (before,))
    db.commit()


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


def fmt_hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


DAY = 24 * 3600
WIDTH = 960
# space on the left for axis labels, bars use it too so both line up
LEFT = 56


def status_bar(items, now, slots=96):
    # 96 slots = one bar for every 15 minutes of the last day
    start = now - DAY
    size = DAY / slots
    counts = [[0, 0] for _ in range(slots)]
    for ts, ok, *_ in items:
        i = min(int((ts - start) // size), slots - 1)
        if i >= 0:
            counts[i][1] += 1
            counts[i][0] += ok

    step = (WIDTH - LEFT) / slots
    bars = []
    for i, (good, total) in enumerate(counts):
        if total == 0:
            cls, text = "nodata", "no data"
        elif good == total:
            cls, text = "ok", f"all {total} checks ok"
        elif good == 0:
            cls, text = "bad", f"down, {total} checks failed"
        else:
            cls, text = "part", f"{total - good} of {total} checks failed"
        t0 = start + i * size
        tip = f"{fmt_hm(t0)}-{fmt_hm(t0 + size)}: {text}"
        bars.append(
            f'<rect class="{cls}" x="{LEFT + i * step + 1:.1f}" y="0" width="{step - 2:.1f}" height="28" rx="2">'
            f"<title>{tip}</title></rect>"
        )
    return (
        f'<svg class="bar" viewBox="0 0 {WIDTH} 28" role="img" aria-label="status for the last 24 hours">'
        + "".join(bars)
        + "</svg>"
    )


def nice_max(value):
    # round up to 1, 2 or 5 times 10^n, so the axis labels look normal
    n = 1
    while True:
        for k in (1, 2, 5):
            if value <= k * n:
                return k * n
        n *= 10


def fmt_ms(ms):
    return f"{ms / 1000:g} s" if ms >= 1000 else f"{ms:g} ms"


def response_chart(items, now, points=288):
    # average response time for every 5 minutes, failed checks are not counted
    start = now - DAY
    size = DAY / points
    sums = [[0.0, 0] for _ in range(points)]
    failed = [False] * points
    for ts, ok, ms, *_ in items:
        i = min(int((ts - start) // size), points - 1)
        if i < 0:
            continue
        if not ok:
            failed[i] = True
        elif ms is not None:
            sums[i][0] += ms
            sums[i][1] += 1
    avg = [s / n if n else None for s, n in sums]
    known = [v for v in avg if v is not None]
    if not known and not any(failed):
        return (f'<svg class="chart" viewBox="0 0 {WIDTH} 30" role="img" aria-label="no data">'
                f'<text class="tick" x="{LEFT}" y="20">no checks in the last 24 hours</text></svg>')

    h, left, top, bottom = 150, LEFT, 8, 22
    ph = h - top - bottom
    pw = WIDTH - left
    top_ms = nice_max(max(known) if known else 1)

    def x(i):
        return left + (i + 0.5) * pw / points

    def y(v):
        return top + ph - v / top_ms * ph

    out = []
    # red zones behind the line where some checks failed
    i = 0
    while i < points:
        if not failed[i]:
            i += 1
            continue
        j = i
        while j < points and failed[j]:
            j += 1
        x0 = left + i * pw / points
        x1 = left + j * pw / points
        tip = f"failures {fmt_hm(start + i * size)}-{fmt_hm(start + j * size)}"
        out.append(f'<rect class="fail" x="{x0:.1f}" y="{top}" width="{x1 - x0:.1f}" height="{ph}">'
                   f"<title>{tip}</title></rect>")
        i = j

    for frac in (0, 0.5, 1):
        gy = top + ph - frac * ph
        cls = "axis" if frac == 0 else "grid"
        out.append(f'<line class="{cls}" x1="{left}" x2="{WIDTH}" y1="{gy:.1f}" y2="{gy:.1f}"/>')
        out.append(f'<text class="tick" x="{left - 8}" y="{gy + 4:.1f}" text-anchor="end">'
                   f"{fmt_ms(top_ms * frac)}</text>")
    for hours in (24, 18, 12, 6, 0):
        tx = left + (DAY - hours * 3600) / DAY * pw
        anchor = "start" if hours == 24 else "end" if hours == 0 else "middle"
        out.append(f'<text class="tick" x="{tx:.1f}" y="{h - 4}" text-anchor="{anchor}">'
                   f"{fmt_hm(now - hours * 3600)}</text>")

    # gaps in data break the line instead of drawing a straight jump over them
    path = []
    pen_down = False
    for i, v in enumerate(avg):
        if v is None:
            pen_down = False
            continue
        path.append(f"{'L' if pen_down else 'M'}{x(i):.1f},{y(v):.1f}")
        pen_down = True
    if path:
        out.append(f'<path class="line" d="{" ".join(path)}"/>')

    # invisible strips over the chart, browser shows <title> on hover, no js needed
    step = pw / points
    for i, v in enumerate(avg):
        if v is None:
            continue
        tip = f"{fmt_hm(start + i * size)}: {v:.0f} ms"
        out.append(f'<rect class="hit" x="{left + i * step:.1f}" y="{top}" width="{step:.2f}" '
                   f'height="{ph}"><title>{tip}</title></rect>')

    return (
        f'<svg class="chart" viewBox="0 0 {WIDTH} {h}" role="img" '
        f'aria-label="response time for the last 24 hours">' + "".join(out) + "</svg>"
    )


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>{title}</title>
<style>
:root {{
  --page: #f9f9f7; --ink: #0b0b0b; --ink2: #52514e; --muted: #898781; --line: #e1e0d9;
  --axis: #c3c2b7; --series: #2a78d6;
  --good: #0ca30c; --good-text: #006300; --warn: #fab219; --bad: #d03b3b; --fail-zone: .15;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --page: #0d0d0d; --ink: #f0efec; --ink2: #c3c2b7; --line: #2c2c2a;
    --axis: #383835; --series: #3987e5; --good-text: #0ca30c; --fail-zone: .3;
  }}
}}
body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 960px; padding: 0 1rem;
  background: var(--page); color: var(--ink); }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; padding: .5rem; border-bottom: 1px solid var(--line); }}
th {{ color: var(--ink2); font-weight: 600; }}
.up {{ color: var(--good-text); }}
.down {{ color: var(--bad); font-weight: bold; }}
.stale {{ color: var(--ink2); font-weight: bold; }}
.summary {{ font-size: 1.25rem; margin: 0; }}
.updated {{ color: var(--ink2); }}
h2 {{ font-size: 1.1rem; margin: 2rem 0 .5rem; }}
h2 small {{ color: var(--ink2); font-weight: normal; }}
svg {{ display: block; width: 100%; height: auto; }}
.bar .ok {{ fill: var(--good); }}
.bar .part {{ fill: var(--warn); }}
.bar .bad {{ fill: var(--bad); }}
.bar .nodata {{ fill: var(--line); }}
.chart {{ margin-top: .6rem; }}
.chart .grid {{ stroke: var(--line); stroke-width: 1; }}
.chart .axis {{ stroke: var(--axis); stroke-width: 1; }}
.chart .tick {{ fill: var(--muted); font-size: 12px; }}
.chart .line {{ fill: none; stroke: var(--series); stroke-width: 2; stroke-linejoin: round; }}
.chart .fail {{ fill: var(--bad); fill-opacity: var(--fail-zone); }}
.chart .hit {{ fill: transparent; }}
.chart .hit:hover {{ fill: var(--ink); fill-opacity: .06; }}
.legend {{ color: var(--ink2); font-size: .85rem; margin: .4rem 0 0; }}
.legend i {{ display: inline-block; width: .7rem; height: .7rem; border-radius: 2px; margin: 0 .3rem 0 .8rem; }}
</style>
</head>
<body>
<h1>{title}</h1>
{summary}
<p class="updated">Updated {updated}</p>
<table>
<tr><th>Name</th><th>Target</th><th>Status</th><th>Response</th><th>Uptime 24h</th><th>Last check</th></tr>
{rows}
</table>
{sections}
</body>
</html>
"""

LEGEND = (
    '<p class="legend">last 24 hours, one bar = 15 min'
    '<i style="background:var(--good)"></i>up'
    '<i style="background:var(--warn)"></i>some checks failed'
    '<i style="background:var(--bad)"></i>down'
    '<i style="background:var(--line)"></i>no data</p>'
)


def render_report(checks, history, now, title="Uptime", stale_after=600):
    rows = []
    sections = []
    down = []
    stale = []
    no_data = 0
    for check in checks:
        name = check["name"]
        items = history.get(name, [])
        sections.append(
            f"<h2>{html.escape(name)} <small>{fmt_percent(uptime_percent(items))}</small></h2>"
            + status_bar(items, now)
            + response_chart(items, now)
        )
        if items:
            ts, ok, ms, code, error = items[-1]
            status = '<span class="up">UP</span>' if ok else '<span class="down">DOWN</span>'
            if error:
                status += " " + html.escape(error)
            # time of a failed check is mostly the timeout, not useful
            resp = f"{ms:.0f} ms" if ok else ""
            last = fmt_time(ts)
            if not ok:
                down.append(name)
            if now - ts > stale_after:
                # cron stopped or the run hangs, the old status can lie
                status = f'<span class="stale">OLD</span> last result {(now - ts) // 60} min ago'
                resp = ""
                stale.append(name)
        else:
            status, resp, last = "no data", "", ""
            no_data += 1
        rows.append(
            f"<tr><td>{html.escape(name)}</td><td>{html.escape(target_of(check))}</td>"
            f"<td>{status}</td><td>{resp}</td><td>{fmt_percent(uptime_percent(items))}</td>"
            f"<td>{last}</td></tr>"
        )
    if down:
        summary = f'<p class="summary down">{len(down)} of {len(checks)} down: {html.escape(", ".join(down))}</p>'
    elif stale:
        summary = f'<p class="summary stale">{len(stale)} not checked for a while: {html.escape(", ".join(stale))}</p>'
    elif no_data:
        summary = f'<p class="summary">{len(checks) - no_data} up, {no_data} without data yet</p>'
    else:
        summary = f'<p class="summary up">All {len(checks)} checks are up</p>'
    return PAGE.format(
        title=html.escape(title),
        summary=summary,
        updated=fmt_time(now),
        rows="\n".join(rows),
        sections=LEGEND + "\n" + "\n".join(sections),
    )


def run_all(db, cfg, now, quiet=False):
    checks = cfg.get("check", [])
    timeout = cfg.get("timeout", 10)
    retries = cfg.get("retries", 1)
    delay = cfg.get("retry_delay", 2)
    # one slow site should not hold the others, so run them at the same time
    with ThreadPoolExecutor(max_workers=min(16, len(checks) or 1)) as pool:
        results = list(pool.map(lambda c: run_check(c, timeout, retries, delay), checks))
    for check, (ok, ms, code, error) in zip(checks, results):
        save_result(db, now, check["name"], ok, ms, code, error)
        if not (quiet and ok):
            print(check["name"], "UP" if ok else "DOWN", f"{ms:.0f}ms", code or error or "")
    db.commit()
    return [check["name"] for check, result in zip(checks, results) if not result[0]]


def main():
    parser = argparse.ArgumentParser(description="Check sites and ports, write a static status page.")
    parser.add_argument("-c", "--config", default="config.toml")
    parser.add_argument("--no-check", action="store_true", help="only rebuild the page from history")
    parser.add_argument("-q", "--quiet", action="store_true", help="print only checks that are down")
    args = parser.parse_args()

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)
    db = open_db(cfg.get("db", "uptime.db"))
    now = int(time.time())
    checks = cfg.get("check", [])
    down = []
    if not args.no_check:
        down = run_all(db, cfg, now, args.quiet)
        # a check every minute is ~1500 rows a day per check, old ones are not shown anyway
        delete_old(db, now - cfg.get("keep_days", 30) * DAY)

    history = load_history(db, now - 24 * 3600)
    page = render_report(checks, history, now, cfg.get("title", "Uptime"), cfg.get("stale_after", 600))
    write_page(cfg.get("report", "status.html"), page)
    db.close()
    # not 0 when something is down, so cron or a wrapper script can react
    if down:
        sys.exit(1)


def write_page(path, page):
    # write next to it and rename, so a web server never shows half a page
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
