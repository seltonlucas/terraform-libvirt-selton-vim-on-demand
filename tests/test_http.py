import http.client
from pathlib import Path
import unittest
import urllib.error
import urllib.request
from unittest import mock

from scripts import odim_http
from tests import support

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "SYNTHETIC_TOKEN"


class UrlPolicyTests(unittest.TestCase):
    def test_https_is_allowed_and_plain_http_only_for_literal_loopback_addresses(self):
        for url in ("https://api.github.com/repos", "http://127.0.0.1:8080/x", "http://127.9.9.9/x", "http://[::1]:9/x"):
            with self.subTest(url=url):
                self.assertEqual(odim_http.check_url(url), url)

    def test_everything_else_is_refused(self):
        for url in ("http://api.github.com/x", "http://localhost:8080/x", "http://127.0.0.1.example.test/x", "http://127.0.0.1@example.test/x",
                    "http://203.0.113.9/x", "ftp://127.0.0.1/x", "file:///etc/hostname", "data:text/plain,x", "//example.test/x", "example.test/x",
                    "", "https://", "http://[::1/x"):
            with self.subTest(url=url), self.assertRaises(odim_http.UnsafeUrl):
                odim_http.check_url(url)

    def test_the_refusal_does_not_repeat_the_url(self):
        with self.assertRaises(odim_http.UnsafeUrl) as caught:
            odim_http.check_url("ftp://user:SYNTHETIC_PASSWORD@203.0.113.9/secret/path?token=SYNTHETIC")
        for text in ("SYNTHETIC", "203.0.113.9", "secret"):
            self.assertNotIn(text, str(caught.exception))


class OpenerTests(unittest.TestCase):
    def setUp(self):
        self.target = support.serve_script(self, {"/secret": (200, {}, b"secret")})
        script = {"/go/%d" % code: (code, {"Location": support.base_url(self.target) + "/secret"}, b"") for code in odim_http.REDIRECT_CODES}
        self.front = support.serve_script(self, script)

    def test_no_redirect_is_followed_and_the_other_origin_never_sees_the_request(self):
        for code in odim_http.REDIRECT_CODES:
            with self.subTest(code=code):
                asked = urllib.request.Request(support.base_url(self.front) + "/go/%d" % code, headers={"Authorization": "Bearer " + TOKEN})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    odim_http.build_opener().open(asked)
                caught.exception.close()
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.target.seen, [])

    def test_an_unsafe_url_is_refused_before_any_connection_or_file_access(self):
        attempts = []

        def connect(connection):
            attempts.append(connection.host)
            raise OSError("blocked in the test")

        with mock.patch.object(http.client.HTTPConnection, "connect", connect):
            for url in ("http://203.0.113.9/x", "file:///etc/hostname", "ftp://127.0.0.1/x"):
                with self.subTest(url=url), self.assertRaises(odim_http.UnsafeUrl):
                    odim_http.build_opener().open(url)
        self.assertEqual(attempts, [])

    def test_a_request_without_a_timeout_gets_the_default_and_an_explicit_one_is_kept(self):
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value="answer") as inner:
            odim_http.build_opener().open("https://api.github.com/x")
            odim_http.build_opener().open(urllib.request.Request("https://api.github.com/x"), timeout=7)
        self.assertEqual([call.args[2] for call in inner.call_args_list], [odim_http.DEFAULT_TIMEOUT_S, 7])


class RequestTests(unittest.TestCase):
    def test_the_status_body_and_headers_are_returned_and_a_post_sends_its_body(self):
        server = support.serve_script(self, {"/x": (200, {"X-Thing": "1"}, b"hello")})
        status, body, headers = odim_http.request("POST", support.base_url(server) + "/x", headers={"Content-Type": "application/json"}, body=b'{"a": 1}')
        self.assertEqual((status, body, headers["X-Thing"]), (200, b"hello", "1"))
        self.assertEqual(server.seen[0][0], "POST")
        self.assertEqual(server.bodies, [b'{"a": 1}'])

    def test_a_redirect_is_returned_with_its_location_and_not_followed(self):
        target = support.serve_script(self, {"/t": (200, {}, b"")})
        front = support.serve_script(self, {"/x": (307, {"Location": support.base_url(target) + "/t"}, b"")})
        status, body, headers = odim_http.request("POST", support.base_url(front) + "/x", body=b"{}")
        self.assertEqual((status, body, headers["Location"]), (307, b"", support.base_url(target) + "/t"))
        self.assertEqual(target.seen, [])

    def test_an_error_status_carries_only_the_status_and_the_path(self):
        server = support.serve_script(self, {"/runs": (403, {"X-Echo": "SYNTHETIC_ECHO"}, b"SYNTHETIC_BODY")})
        with self.assertRaises(odim_http.HttpError) as caught:
            odim_http.request("GET", support.base_url(server) + "/runs?token=SYNTHETIC_QUERY", headers={"Authorization": "Bearer " + TOKEN})
        error = caught.exception
        self.assertEqual((error.status, str(error)), (403, "HTTP 403 for GET /runs"))
        for text in (TOKEN, "SYNTHETIC_ECHO", "SYNTHETIC_BODY", "SYNTHETIC_QUERY", "Authorization"):
            self.assertNotIn(text, str(error) + repr(error))

    def test_get_json_accepts_2xx_only(self):
        server = support.serve_script(self, {"/ok": (200, {}, b'{"a": [1]}'), "/moved": (301, {"Location": "https://example.test/"}, b""), "/gone": (410, {}, b"")})
        base = support.base_url(server)
        self.assertEqual(odim_http.get_json(base + "/ok"), {"a": [1]})
        for path, status in (("/moved", 301), ("/gone", 410)):
            with self.subTest(path=path), self.assertRaises(odim_http.HttpError) as caught:
                odim_http.get_json(base + path)
            self.assertEqual(caught.exception.status, status)

    def test_an_unsafe_url_is_refused(self):
        with self.assertRaises(odim_http.UnsafeUrl):
            odim_http.request("GET", "http://203.0.113.9/x")

    def test_a_url_without_a_scheme_is_refused_like_any_other_unsafe_url(self):
        for url in ("", "example.test/x"):
            with self.subTest(url=url), self.assertRaises(odim_http.UnsafeUrl):
                odim_http.request("GET", url)


class OneOpenerTests(unittest.TestCase):
    def test_the_github_clients_build_no_opener_and_no_redirect_handler_of_their_own(self):
        for name in ("odim_dispatch", "odim_experiment", "odim_reaper"):
            text = (ROOT / "scripts" / (name + ".py")).read_text()
            for forbidden in ("HTTPRedirectHandler", "urllib.request.build_opener", "urlopen("):
                self.assertNotIn(forbidden, text, name + " uses " + forbidden)


if __name__ == "__main__":
    unittest.main()
