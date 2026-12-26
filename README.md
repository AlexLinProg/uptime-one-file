# uptime-one-file

Small uptime monitor in one Python file. It checks your sites and ports, keeps the history in SQLite
and makes one static `status.html` with the status and charts for the last day.

I wanted something for my own servers without a dashboard, a database server or a docker container.
Just a script and cron. Nothing is sent anywhere, the page stays on your machine (or on your web server, if you put it there).

## What it does

- HTTP and HTTPS checks: status code, expected code (for example 401 on an admin page), text on the page
- plain TCP port checks, for things without http (postgres, ssh, smtp...)
- a failed check is tried once more before it counts as down
- history in `uptime.db`, older than 30 days is deleted
- `status.html` with a table, uptime for 24 hours, a status bar (one bar = 15 min)
  and a response time chart with failures marked red
- hover on a bar or on the chart to see the time and the value, no JavaScript
- dark theme if your system uses it
- exit code 1 when something is down

## How to run

Python 3.11 or newer, no packages to install.

1. copy `config.example.toml` to `config.toml` and put your sites and ports there
2. `python3 uptime.py`
3. open `status.html` in a browser

Other options:

```
python3 uptime.py -c other.toml   # another config
python3 uptime.py --no-check      # only rebuild the page from history
python3 uptime.py -q              # print only checks that are down
```

## Cron

Every minute:

```
* * * * * cd /path/to/uptime-one-file && python3 uptime.py -q
```

With `-q` there is output only when something is down. If local mail works on the server, cron sends this output
to you, so you get a simple alert for free)

## Settings

All in `config.toml`, the example has comments.

- `db`, `report` - where to keep the history and the page
- `title` - title of the page
- `timeout` - seconds, for all checks or for one check
- `retries`, `retry_delay` - how many times to try again and the pause between tries
- `keep_days` - how long to keep the history
- `stale_after` - seconds, if the last result is older, the page shows OLD instead of an old status

One check:

```toml
[[check]]
name = "blog"
url = "https://blog.example.com"
keyword = "Welcome"    # optional, text that must be on the page
expect = [200, 301]    # optional, by default any 2xx/3xx is ok

[[check]]
name = "postgres"
host = "db.lan"
port = 5432
```

The name is used to store the history. If you rename a check, its old history is not shown anymore.

## Tests

```
python3 -m unittest discover -s tests
```

They use a local http server and sockets only, no internet needed.

## What's next

Maybe a check for SSL certificate expiry and a week view. For now I keep it small.
