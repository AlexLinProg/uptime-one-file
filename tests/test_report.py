import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uptime  # noqa: E402

NOW = 1_700_000_000
DAY = uptime.DAY


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.db = uptime.open_db(":memory:")

    def tearDown(self):
        self.db.close()

    def test_save_and_load(self):
        uptime.save_result(self.db, NOW - 120, "web", True, 12.5, 200, None)
        uptime.save_result(self.db, NOW - 60, "web", False, 3.0, None, "timeout")
        uptime.save_result(self.db, NOW - 60, "db", True, 1.0, None, None)
        history = uptime.load_history(self.db, NOW - DAY)
        self.assertEqual(history["web"], [
            (NOW - 120, True, 12.5, 200, None),
            (NOW - 60, False, 3.0, None, "timeout"),
        ])
        self.assertEqual(len(history["db"]), 1)

    def test_load_only_since(self):
        uptime.save_result(self.db, NOW - 2 * DAY, "web", True, 1, 200, None)
        uptime.save_result(self.db, NOW - 10, "web", True, 1, 200, None)
        self.assertEqual(len(uptime.load_history(self.db, NOW - DAY)["web"]), 1)

    def test_delete_old(self):
        for days in (40, 31, 29, 1):
            uptime.save_result(self.db, NOW - days * DAY, "web", True, 1, 200, None)
        uptime.delete_old(self.db, NOW - 30 * DAY)
        left = [row[0] for row in self.db.execute("SELECT ts FROM results ORDER BY ts")]
        self.assertEqual(left, [NOW - 29 * DAY, NOW - DAY])


class FormatTest(unittest.TestCase):
    def test_uptime_percent(self):
        self.assertIsNone(uptime.uptime_percent([]))
        items = [(0, True), (0, True), (0, True), (0, False)]
        self.assertEqual(uptime.uptime_percent(items), 75)

    def test_fmt_percent(self):
        self.assertEqual(uptime.fmt_percent(None), "")
        self.assertEqual(uptime.fmt_percent(100), "100%")
        self.assertEqual(uptime.fmt_percent(99.999), "99.99%")
        self.assertEqual(uptime.fmt_percent(50), "50.00%")

    def test_nice_max(self):
        self.assertEqual(uptime.nice_max(0), 1)
        self.assertEqual(uptime.nice_max(7), 10)
        self.assertEqual(uptime.nice_max(130), 200)
        self.assertEqual(uptime.nice_max(400), 500)
        self.assertEqual(uptime.nice_max(1000), 1000)

    def test_fmt_ms(self):
        self.assertEqual(uptime.fmt_ms(200), "200 ms")
        self.assertEqual(uptime.fmt_ms(1500), "1.5 s")

    def test_target(self):
        self.assertEqual(uptime.target_of({"url": "https://a.test"}), "https://a.test")
        self.assertEqual(uptime.target_of({"host": "db", "port": 5432}), "db:5432")


def minutes(n, ok=True, ms=20.0, end=NOW):
    # one result every minute, the last one at "end"
    return [(end - i * 60, ok, ms, 200 if ok else None, None if ok else "timeout")
            for i in range(n - 1, -1, -1)]


class ChartTest(unittest.TestCase):
    def test_status_bar_has_all_slots(self):
        svg = uptime.status_bar(minutes(30), NOW)
        self.assertEqual(svg.count("<rect"), 96)
        self.assertEqual(svg.count('class="ok"'), 2)
        self.assertEqual(svg.count('class="nodata"'), 94)

    def test_status_bar_down_and_part(self):
        items = minutes(15, ok=False, end=NOW - 3600) + minutes(10) + minutes(5, ok=False)[-5:]
        items = sorted(items)
        svg = uptime.status_bar(items, NOW)
        self.assertIn('class="bad"', svg)
        self.assertIn('class="part"', svg)

    def test_old_items_are_ignored(self):
        svg = uptime.status_bar(minutes(5, end=NOW - 2 * DAY), NOW)
        self.assertEqual(svg.count('class="nodata"'), 96)

    def test_chart_without_data(self):
        svg = uptime.response_chart([], NOW)
        self.assertIn("no checks in the last 24 hours", svg)

    def test_chart_with_data(self):
        svg = uptime.response_chart(minutes(120) + minutes(3, ok=False, end=NOW - 7200), NOW)
        self.assertIn('class="line"', svg)
        self.assertIn('class="fail"', svg)
        self.assertNotIn("no checks", svg)


class ReportTest(unittest.TestCase):
    checks = [
        {"name": "web", "url": "https://a.test"},
        {"name": "db <main>", "host": "db.lan", "port": 5432},
    ]

    def test_all_up(self):
        page = uptime.render_report(self.checks, {"web": minutes(10), "db <main>": minutes(10)}, NOW, "My <servers>")
        self.assertIn("All 2 checks are up", page)
        # names come from the config, they must not break the page
        self.assertIn("db &lt;main&gt;", page)
        self.assertIn("My &lt;servers&gt;", page)
        self.assertNotIn("<main>", page)

    def test_down(self):
        history = {"web": minutes(10) + minutes(1, ok=False, end=NOW + 1), "db <main>": minutes(10)}
        page = uptime.render_report(self.checks, history, NOW + 1)
        self.assertIn("1 of 2 down: web", page)
        self.assertIn('<span class="down">DOWN</span> timeout', page)

    def test_no_data(self):
        page = uptime.render_report(self.checks, {"web": minutes(10)}, NOW)
        self.assertIn("1 up, 1 without data yet", page)

    def test_stale(self):
        history = {"web": minutes(10), "db <main>": minutes(10)}
        page = uptime.render_report(self.checks, history, NOW + 3600, stale_after=600)
        self.assertIn("2 not checked for a while", page)
        self.assertIn('<span class="stale">OLD</span> last result 60 min ago', page)

    def test_write_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "status.html")
            uptime.write_page(path, "first")
            uptime.write_page(path, "second")
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "second")
            self.assertEqual(os.listdir(tmp), ["status.html"])


if __name__ == "__main__":
    unittest.main()
