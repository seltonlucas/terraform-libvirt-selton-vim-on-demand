"""Helpers shared by the test modules."""
import http.server
import threading


def serve_http(testcase, handler):
    """Serve ``handler`` on a free loopback port until the test ends.

    serve_forever() polls its shutdown flag every 0.5 s by default, so each
    shutdown() would wait up to half a second; polling every 10 ms keeps a test
    that starts a server about as fast as one that does not. The listening
    socket is closed after the server has stopped. Cleanups run last in, first
    out, so server_close is registered before shutdown.
    """
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    testcase.addCleanup(server.server_close)
    testcase.addCleanup(server.shutdown)
    return server


def base_url(server):
    return "http://127.0.0.1:%d" % server.server_address[1]


def serve_script(testcase, script):
    """Serve fixed answers and record every request.

    ``script`` maps a path (without query) to (status, headers, body); other paths answer 404.
    It is looked up per request, so it may be completed after the server has started.
    ``server.seen`` lists (method, path, headers) of everything that arrived, ``server.bodies`` the request bodies.
    """
    seen, bodies = [], []

    class Handler(http.server.BaseHTTPRequestHandler):
        def respond(self):
            bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            seen.append((self.command, self.path, dict(self.headers)))
            status, headers, body = script.get(self.path.split("?")[0], (404, {}, b""))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = respond

        def log_message(self, *args):
            pass

    server = serve_http(testcase, Handler)
    server.seen, server.bodies = seen, bodies
    return server
