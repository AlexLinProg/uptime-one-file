import http.server
import socket
import sys
import threading
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uptime  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/teapot":
            code, body = 418, b"no"
        else:
            code, body = 200, b"all good here"
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def free_port():
    # bind to port 0, the system gives a free one, then close it
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HttpCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_up(self):
        ok, ms, code, error = uptime.check_http(self.base + "/")
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIsNone(error)
        self.assertGreaterEqual(ms, 0)

    def test_error_code_is_kept(self):
        ok, _, code, error = uptime.check_http(self.base + "/teapot")
        self.assertFalse(ok)
        self.assertEqual(code, 418)
        self.assertEqual(error, "unexpected status 418")

    def test_expected_code(self):
        ok, _, code, _ = uptime.check_http(self.base + "/teapot", expect=418)
        self.assertTrue(ok)
        ok, _, _, _ = uptime.check_http(self.base + "/teapot", expect=[401, 418])
        self.assertTrue(ok)
        ok, _, _, error = uptime.check_http(self.base + "/", expect=401)
        self.assertFalse(ok)

    def test_keyword(self):
        ok, _, _, _ = uptime.check_http(self.base + "/", keyword="good")
        self.assertTrue(ok)
        ok, _, code, error = uptime.check_http(self.base + "/", keyword="bad")
        self.assertFalse(ok)
        self.assertEqual(code, 200)
        self.assertEqual(error, "no 'bad' on the page")

    def test_nobody_listens(self):
        ok, _, code, error = uptime.check_http(f"http://127.0.0.1:{free_port()}/", timeout=2)
        self.assertFalse(ok)
        self.assertIsNone(code)
        self.assertEqual(error, "connection refused")


class TcpCheckTest(unittest.TestCase):
    def test_open_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            ok, _, _, error = uptime.check_tcp("127.0.0.1", s.getsockname()[1], timeout=2)
        self.assertTrue(ok)
        self.assertIsNone(error)

    def test_closed_port(self):
        ok, _, _, error = uptime.check_tcp("127.0.0.1", free_port(), timeout=2)
        self.assertFalse(ok)
        self.assertEqual(error, "connection refused")


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.calls = 0
        self.real = uptime.check_once

    def tearDown(self):
        uptime.check_once = self.real

    def fake(self, answers):
        def check_once(check, timeout):
            self.calls += 1
            return answers[min(self.calls, len(answers)) - 1]
        uptime.check_once = check_once

    def test_second_try_wins(self):
        self.fake([(False, 1, None, "timeout"), (True, 1, 200, None)])
        ok, *_ = uptime.run_check({"name": "a"}, retries=1, retry_delay=0)
        self.assertTrue(ok)
        self.assertEqual(self.calls, 2)

    def test_no_retry_when_up(self):
        self.fake([(True, 1, 200, None)])
        uptime.run_check({"name": "a"}, retries=3, retry_delay=0)
        self.assertEqual(self.calls, 1)

    def test_gives_up(self):
        self.fake([(False, 1, None, "timeout")])
        ok, *_ = uptime.run_check({"name": "a"}, retries=2, retry_delay=0)
        self.assertFalse(ok)
        self.assertEqual(self.calls, 3)


def cfg(text):
    return tomllib.loads(text)


class ConfigTest(unittest.TestCase):
    def assertBad(self, text, part):
        with self.assertRaises(uptime.ConfigError) as e:
            uptime.validate_config(cfg(text))
        self.assertIn(part, str(e.exception))

    def test_example_config_is_valid(self):
        path = Path(__file__).resolve().parent.parent / "config.example.toml"
        uptime.load_config(path)

    def test_no_checks(self):
        self.assertBad('title = "x"', "no [[check]]")

    def test_no_name(self):
        self.assertBad('[[check]]\nhost = "h"\nport = 1', "has no name")

    def test_same_name(self):
        self.assertBad('[[check]]\nname = "a"\nhost = "h"\nport = 1\n'
                       '[[check]]\nname = "a"\nhost = "h"\nport = 2', "two checks")

    def test_bad_port(self):
        self.assertBad('[[check]]\nname = "a"\nhost = "h"\nport = "22"', "port")
        self.assertBad('[[check]]\nname = "a"\nhost = "h"\nport = 70000', "port")

    def test_bad_url(self):
        self.assertBad('[[check]]\nname = "a"\nurl = "example.com"', "http://")
        self.assertBad('[[check]]\nname = "a"\nurl = 5', "http://")

    def test_bad_host(self):
        self.assertBad('[[check]]\nname = "a"\nhost = 10\nport = 22', "host")

    def test_nothing_to_check(self):
        self.assertBad('[[check]]\nname = "a"', "need url")

    def test_bad_timeout(self):
        self.assertBad('[[check]]\nname = "a"\nhost = "h"\nport = 1\ntimeout = 0', "timeout")

    def test_missing_file(self):
        with self.assertRaises(uptime.ConfigError):
            uptime.load_config("no-such-file.toml")


if __name__ == "__main__":
    unittest.main()
