#!/usr/bin/env python3
import sys
import time
import tomllib
import urllib.request


def load_config(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def check_http(url, timeout=10):
    start = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            code = resp.status
        ok = 200 <= code < 400
        error = None
    except Exception as e:
        code = None
        ok = False
        error = str(e)
    ms = (time.monotonic() - start) * 1000
    return ok, ms, code, error


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "config.toml"
    cfg = load_config(path)
    for check in cfg.get("check", []):
        ok, ms, code, error = check_http(check["url"])
        print(check["name"], "UP" if ok else "DOWN", f"{ms:.0f}ms", code or error)


if __name__ == "__main__":
    main()
