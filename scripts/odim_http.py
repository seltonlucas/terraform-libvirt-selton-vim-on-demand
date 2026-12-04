"""The one HTTP opener of the scripts.

odim_reaper, odim_experiment and odim_dispatch all talk to the GitHub API through
build_opener() or request(), so they share one posture:

- a redirect is never followed, so a credential sent to one origin cannot be
  forwarded to another;
- the URL must be https; plain http is accepted only for a literal loopback
  address, which is how the tests reach a local server;
- a request without an explicit timeout gets DEFAULT_TIMEOUT_S;
- an error raised by request() or get_json() holds the status and the request
  path, never a header, a query or a body, so it is safe to print.
"""
import ipaddress
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_S = 30
REDIRECT_CODES = (301, 302, 303, 307, 308)


class UnsafeUrl(ValueError):
    """The URL is not one the scripts may open."""


class HttpError(Exception):
    """The server answered with an error status; only the status and the path are kept."""

    def __init__(self, status, method, url):
        super().__init__("HTTP %d for %s %s" % (status, method, urlsplit(url).path))
        self.status = status


def _loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise UnsafeUrl("refusing to open a malformed URL") from None
    if host and (parts.scheme == "https" or (parts.scheme == "http" and _loopback(host))):
        return url
    raise UnsafeUrl("refusing to open a %r URL: only https is allowed, plain http only to a loopback address" % parts.scheme[:16])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _Opener(urllib.request.OpenerDirector):
    def open(self, fullurl, data=None, timeout=DEFAULT_TIMEOUT_S):
        check_url(fullurl.full_url if isinstance(fullurl, urllib.request.Request) else fullurl)
        return super().open(fullurl, data, timeout)


def build_opener():
    """An opener for http(s) only. A redirect answer surfaces as urllib.error.HTTPError, as any other error status does."""
    opener = _Opener()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), _NoRedirect(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def request(method, url, headers=None, body=None, timeout=DEFAULT_TIMEOUT_S, opener=None):
    """Send one request and return (status, body, response headers).

    A redirect is returned as it is (status 3xx, empty body, its Location header), never followed.
    Any other error status raises HttpError; a network failure raises the urllib or OSError it was.
    """
    check_url(url)
    asked = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with (opener or build_opener()).open(asked, timeout=timeout) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in REDIRECT_CODES:
            return error.code, b"", dict(error.headers)
        raise HttpError(error.code, method, url) from None


def get_json(url, headers=None, timeout=DEFAULT_TIMEOUT_S, opener=None):
    status, body, _ = request("GET", url, headers=headers, timeout=timeout, opener=opener)
    if not 200 <= status < 300:
        raise HttpError(status, "GET", url)
    return json.loads(body)
