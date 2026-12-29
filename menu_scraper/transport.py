"""Low-level HTTP transport (stdlib urllib; no third-party dependency).

Redirects are *not* followed here: the polite layer follows them hop by hop so
that robots.txt and the rate limiter apply to every host we are sent to.
Proxy settings (HTTP(S)_PROXY / NO_PROXY) are honoured via urllib's defaults.
"""

from __future__ import annotations

import gzip
import io
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Dict, Protocol


class TransportError(Exception):
    """Network-level failure (DNS, TLS, timeout, connection reset)."""


class ProxyRefused(TransportError):
    """The egress proxy refused to open a tunnel (e.g. HTTP 403 on CONNECT).

    This is a network-policy decision, not a transient error: it is never
    retried and never worked around (no bypassing the proxy).
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class RawResponse:
    status: int
    headers: Dict[str, str]
    body: bytes
    url: str
    truncated: bool = False


class Transport(Protocol):
    def request(
        self, method: str, url: str, headers: Dict[str, str], timeout: float, max_bytes: int
    ) -> RawResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def _headers_to_dict(msg) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in msg.items():
        out[k.lower()] = v
    return out


class UrllibTransport:
    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect)

    def request(
        self, method: str, url: str, headers: Dict[str, str], timeout: float, max_bytes: int
    ) -> RawResponse:
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            resp = self._opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:  # 3xx/4xx/5xx arrive here (no redirect handler)
            resp = e
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            m = re.search(r"Tunnel connection failed: (\d{3})", str(e))
            if m:
                raise ProxyRefused(int(m.group(1)), f"egress proxy refused CONNECT: HTTP {m.group(1)}") from e
            raise TransportError(f"{type(e).__name__}: {e}") from e
        try:
            raw = resp.read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            raw = raw[:max_bytes]
            hdrs = _headers_to_dict(resp.headers)
            status = getattr(resp, "status", None) or resp.getcode()
        except (socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise TransportError(f"read failed: {type(e).__name__}: {e}") from e
        finally:
            try:
                resp.close()
            except Exception:  # pragma: no cover
                pass
        if hdrs.get("content-encoding", "").lower() == "gzip" and raw:
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                    raw = gz.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    truncated, raw = True, raw[:max_bytes]
                hdrs.pop("content-encoding", None)  # body is now decoded
            except (OSError, EOFError):
                pass  # leave undecoded; parser will report failure
        return RawResponse(status=int(status), headers=hdrs, body=raw, url=url, truncated=truncated)
