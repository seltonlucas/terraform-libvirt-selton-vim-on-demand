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
