"""Real sockets, loopback only: the urllib transport and the polite client end to end.

No external traffic.  Proxy environment variables are removed so 127.0.0.1 is reached directly
(that is the test server on this machine, not a bypass of any network control).
"""

from __future__ import annotations

import gzip
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from menu_scraper.polite import PoliteClient, RobotsDisallowed
from menu_scraper.transport import ProxyRefused, UrllibTransport

PROXY_VARS = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"]


@pytest.fixture(autouse=True)
def no_proxy_env(monkeypatch):
    for v in PROXY_VARS:
        monkeypatch.delenv(v, raising=False)


class H(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *a):  # keep test output quiet
        pass

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        H.hits.append((self.path, self.headers.get("User-Agent", "")))
        if self.path == "/robots.txt":
            self._send(200, b"User-agent: *\nDisallow: /private/\n", {"Content-Type": "text/plain"})
        elif self.path == "/ua":
            self._send(200, self.headers.get("User-Agent", "").encode(), {"Content-Type": "text/plain"})
        elif self.path == "/gz":
            self._send(200, gzip.compress(b'{"hello": "world"}'), {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        elif self.path == "/redir":
            self._send(302, b"", {"Location": "/ua"})
        elif self.path == "/big":
            self._send(200, b"x" * 5000, {"Content-Type": "text/plain"})
        elif self.path == "/limited":
            self._send(429, b"slow", {"Retry-After": "7"})
        elif self.path == "/private/data":
            self._send(200, b"secret")
        else:
            self._send(404, b"nope")


@pytest.fixture
def server():
    H.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_transport_basics(server):
    t = UrllibTransport()
    r = t.request("GET", server + "/gz", {"Accept-Encoding": "gzip"}, 5, 10_000)
    assert r.status == 200 and r.body == b'{"hello": "world"}' and "content-encoding" not in r.headers
    r = t.request("GET", server + "/redir", {}, 5, 10_000)
    assert r.status == 302 and r.headers["location"] == "/ua"  # NOT followed: the polite layer decides
    assert t.request("GET", server + "/missing", {}, 5, 10_000).status == 404
    big = t.request("GET", server + "/big", {}, 5, 1000)
    assert len(big.body) == 1000 and big.truncated
    r = t.request("GET", server + "/limited", {}, 5, 1000)
    assert r.status == 429 and r.headers["retry-after"] == "7"


def test_connection_refused_is_a_transport_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here now
    from menu_scraper.transport import TransportError
    with pytest.raises(TransportError):
        UrllibTransport().request("GET", f"http://127.0.0.1:{port}/", {}, 2, 100)


def test_polite_client_end_to_end_over_real_sockets(server, settings):
    settings.min_delay_s = 0.0
    c = PoliteClient(settings)
    assert c.fetch(server + "/ua").text().startswith("TestBot/1.0")  # honest UA on the wire
    with pytest.raises(RobotsDisallowed):
        c.fetch(server + "/private/data")
    assert all(p != "/private/data" for p, _ in H.hits)  # the disallowed path was never requested
    r = c.fetch(server + "/redir")
    assert r.text().startswith("TestBot") and r.redirects == [server + "/ua"]
    n = len(H.hits)
    c.fetch(server + "/ua")
    assert len(H.hits) == n  # cached
    assert c.fetch(server + "/gz").json() == {"hello": "world"}
    settings.max_body_bytes = 1000
    assert c.fetch(server + "/big").truncated


def test_proxy_that_refuses_connect_is_surfaced_once_not_retried_not_bypassed(settings, monkeypatch):
    """A proxy answering 'HTTP/1.1 403 Forbidden' to CONNECT: this is exactly what the dev sandbox's
    egress proxy did for www.mcdonalds.com.  The client must give up after ONE attempt."""
    connections = []
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(5)
    lsock.settimeout(5)

    def serve():
        try:
            while True:
                conn, _ = lsock.accept()
                connections.append(conn.recv(4096).split(b"\r\n")[0])
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                conn.close()
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{lsock.getsockname()[1]}")
    with pytest.raises(ProxyRefused) as ei:
        UrllibTransport().request("GET", "https://blocked.example/robots.txt", {}, 5, 100)
    assert ei.value.status == 403
    assert connections == [b"CONNECT blocked.example:443 HTTP/1.1"]

    connections.clear()
    settings.min_delay_s = 0.0
    c = PoliteClient(settings)
    with pytest.raises(RobotsDisallowed) as ei2:
        c.fetch("https://blocked.example/menu")
    assert "proxy" in str(ei2.value).lower()
    assert len(connections) == 1  # one attempt only: no retry loop, and no route around the proxy
    lsock.close()
