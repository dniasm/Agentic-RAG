"""Fetch a page whose address came from outside (a web search result) without letting it reach this machine or
its network (server-side request forgery).

  * Every hop, the first request and each redirect, is checked: only http(s), and the host name must resolve only to
    public addresses. Loopback, private, link-local (169.254.169.254, the cloud metadata service), carrier-grade NAT
    (Tailscale's 100.64/10) and the rest are refused.
  * The connection goes to the address that was checked, not to a second DNS lookup, so a name can't answer "public"
    to the check and "127.0.0.1" to the connection. TLS still verifies the certificate against the real host name.
  * Redirects are followed by hand, up to MAX_REDIRECTS.
  * The body is streamed and cut at max_bytes, and the whole fetch has a deadline, so a huge or endless page can't
    fill memory or hold a worker.
"""
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 5
MAX_BYTES = 2_000_000


class UnsafeURL(ValueError):
    """The address isn't one this app may fetch."""


def public_ip(host: str) -> str:
    """The address to connect to for `host`, if every address it resolves to is public; else UnsafeURL."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeURL(f"can't resolve {host}") from exc
    addresses = sorted({info[4][0] for info in infos})
    if not addresses:
        raise UnsafeURL(f"can't resolve {host}")
    for raw in addresses:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])   # drop an IPv6 zone ("fe80::1%eth0")
        if ip.version == 6 and ip.ipv4_mapped:            # ::ffff:127.0.0.1 is 127.0.0.1
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise UnsafeURL(f"{host} resolves to a non-public address ({ip})")
    return addresses[0]


def fetch(url: str, *, headers: dict | None = None, timeout: float = 8, max_bytes: int = MAX_BYTES,
          content_types: tuple[str, ...] = (), transport: httpx.BaseTransport | None = None) -> tuple[str, bytes]:
    """GET `url` safely: (content type, body of at most max_bytes). With content_types, a response whose type
    contains none of them comes back with an empty body, unread. Raises UnsafeURL or httpx errors."""
    deadline = time.monotonic() + 2 * timeout
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False, transport=transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise UnsafeURL(f"not a web address: {url[:200]}")
            ip = public_ip(parts.hostname)
            netloc = f"[{ip}]" if ":" in ip else ip
            if parts.port:
                netloc += f":{parts.port}"
            pinned = parts._replace(netloc=netloc).geturl()
            host = parts.hostname if not parts.port else f"{parts.hostname}:{parts.port}"
            extensions = {"sni_hostname": parts.hostname} if parts.scheme == "https" else {}
            with client.stream("GET", pinned, headers={**(headers or {}), "Host": host},
                               extensions=extensions) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if content_types and not any(t in content_type for t in content_types):
                    return content_type, b""
                body = bytearray()
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) >= max_bytes or time.monotonic() > deadline:
                        break
                return content_type, bytes(body[:max_bytes])
    raise UnsafeURL(f"more than {MAX_REDIRECTS} redirects")
