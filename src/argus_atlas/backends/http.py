"""Injectable HTTP transport for the ComfyUI adapter (stdlib ``urllib``).

Tests pass a fake :class:`Transport`; production uses :class:`UrllibTransport`,
so the backend has no HTTP runtime dependency. Transport-level failures become
:class:`BackendError` so callers see one error type.
"""

from __future__ import annotations

import http.client
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Protocol

from argus_atlas.backends.base import BackendError


class Transport(Protocol):
    """The small HTTP surface the adapter needs."""

    def post_json(self, path: str, payload: dict) -> dict: ...
    def get_json(self, path: str) -> dict: ...
    def get_bytes(self, path: str) -> bytes: ...
    def post_file(self, path: str, *, field: str, filename: str, data: bytes, fields: dict[str, str]) -> dict: ...


def _quoted(value: str) -> str:
    """*value* made safe inside a quoted ``Content-Disposition`` parameter (the WHATWG form-data
    escapes), so a name or filename cannot close its quote or start a header line."""
    return value.replace("\n", "%0A").replace("\r", "%0D").replace('"', "%22")


def encode_multipart(
    *, field: str, filename: str, data: bytes, fields: dict[str, str], content_type: str = "image/png"
) -> tuple[bytes, str]:
    """``(body, boundary)`` of a multipart/form-data upload with one file."""
    boundary = "----argus-atlas-" + secrets.token_hex(12)
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{_quoted(name)}"\r\n\r\n{value}\r\n'.encode(),
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{_quoted(field)}"; filename="{_quoted(filename)}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode()
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), boundary


def _origin(url: str) -> tuple[str, str | None, int | None]:
    """(scheme, host, port) of *url*, the port defaulted from the scheme. ValueError for a port that is no port."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port if parts.port is not None else {"https": 443, "http": 80}.get(scheme)
    return scheme, parts.hostname, port


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the origin that was asked; any other is raised as the 30x it is.

    ComfyUI is one configured address. Whatever answers there must not turn a request into one to loopback, the
    LAN or a cloud metadata address that only this machine can reach.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201, PLR0913
        try:
            same = _origin(newurl) == _origin(req.full_url)
        except ValueError:
            same = False
        if not same:
            raise urllib.error.HTTPError(req.full_url, code, "redirect to another origin refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_only_opener(redirects: urllib.request.HTTPRedirectHandler) -> urllib.request.OpenerDirector:
    """build_opener's handlers minus file:, ftp: and data:, so neither a URL nor a redirect opens those.

    urllib's default opener follows a 30x to ``ftp://`` and opens ``file:``/``data:`` URLs; a ComfyUI host
    (or anything answering at its address) could otherwise point a request there.
    """
    proxies = {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https")}
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(proxies),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        redirects,
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_OPENER = _http_only_opener(_SameOriginRedirect())
# For a public download, whose bucket or mirror may well answer from another host (the DEM source).
_ANY_HOST_OPENER = _http_only_opener(urllib.request.HTTPRedirectHandler())


class UrllibTransport:
    """Default :class:`Transport` over the stdlib."""

    def __init__(self, base_url: str, *, timeout: float = 180.0, label: str = "ComfyUI") -> None:
        # urllib also opens file:// and ftp:// URLs: only an absolute http(s) URL may reach urlopen, whichever
        # caller (a --comfyui-url flag, a broker grant) supplied it. The value is not echoed: it may carry credentials.
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise BackendError(f"{label} URL is not an absolute http(s) URL")
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.label = label

    def _request(
        self, path: str, *, data: bytes | None = None, method: str = "GET", headers: dict | None = None
    ) -> bytes:
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {}, method=method)
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()[:400].decode("utf-8", "replace") if exc.fp else ""
            except (OSError, http.client.HTTPException):
                body = ""  # the status is what matters; the body could not be read
            raise BackendError(f"{self.label} {method} {path} returned HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            # The path only, as in the HTTPError branch: the base URL may carry credentials (userinfo, a grant token).
            raise BackendError(f"{self.label} {method} {path} failed: {exc}") from exc

    def _loads(self, raw: bytes) -> dict:
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise BackendError(f"{self.label} returned a non-JSON response") from exc

    def post_json(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        return self._loads(self._request(path, data=body, method="POST", headers={"Content-Type": "application/json"}))

    def get_json(self, path: str) -> dict:
        return self._loads(self._request(path))

    def get_bytes(self, path: str) -> bytes:
        return self._request(path)

    def post_file(self, path: str, *, field: str, filename: str, data: bytes, fields: dict[str, str]) -> dict:
        body, boundary = encode_multipart(field=field, filename=filename, data=data, fields=fields)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        return self._loads(self._request(path, data=body, method="POST", headers=headers))
