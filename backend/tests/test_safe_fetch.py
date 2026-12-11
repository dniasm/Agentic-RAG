"""safe_fetch: search-result pages can't reach this machine or its network (SSRF), and can't fill memory. DNS and the
network are faked: no test goes online."""
import ipaddress
import socket

import httpx
import pytest

from backend.tools import safe_fetch, web_search

DNS = {
    "example.com": ["93.184.215.14"],
    "evil.test": ["93.184.215.15"],
    "intranet.test": ["10.0.0.5"],
    "mixed.test": ["93.184.215.16", "127.0.0.1"],        # one bad address is enough to refuse
    "mapped.test": ["::ffff:127.0.0.1"],
    "tailnet.test": ["100.101.102.103"],                  # carrier-grade NAT: Tailscale
    "v6.test": ["2606:2800:21f:cb07:6820:80da:af6b:8b2c"],
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    def getaddrinfo(host, port, *args, **kwargs):
        try:
            addresses = DNS.get(host) or [str(ipaddress.ip_address(host))]
        except ValueError:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0))
                for a in addresses]
    monkeypatch.setattr(safe_fetch.socket, "getaddrinfo", getaddrinfo)


def mock(handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)
    return httpx.MockTransport(record), seen


def page(request):
    return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<p>hello</p>")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/",
    "http://10.1.2.3/", "http://192.168.1.87:8000/", "http://intranet.test/", "http://mixed.test/",
    "http://mapped.test/", "http://tailnet.test/", "http://0.0.0.0/", "file:///etc/passwd", "ftp://example.com/",
    "http://nowhere.invalid/",
])
def test_local_and_private_addresses_are_refused_before_any_request(url):
    transport, seen = mock(page)
    with pytest.raises(safe_fetch.UnsafeURL):
        safe_fetch.fetch(url, transport=transport)
    assert seen == []


def test_the_connection_goes_to_the_checked_address_with_the_real_host_name():
    transport, seen = mock(page)
    assert safe_fetch.fetch("https://example.com/a?b=1", transport=transport) == ("text/html", b"<p>hello</p>")
    request = seen[0]
    assert request.url.host == "93.184.215.14" and request.url.path == "/a" and request.url.query == b"b=1"
    assert request.headers["host"] == "example.com"
    assert request.extensions["sni_hostname"] == "example.com"   # TLS checks the certificate for the real name


def test_ipv6_and_ports_are_kept():
    transport, seen = mock(page)
    safe_fetch.fetch("http://v6.test:8080/", transport=transport)
    assert seen[0].url.host == "2606:2800:21f:cb07:6820:80da:af6b:8b2c" and seen[0].url.port == 8080
    assert seen[0].headers["host"] == "v6.test:8080"


@pytest.mark.parametrize("target", ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8000/api/admin",
                                    "http://intranet.test/", "/relative-is-fine-but-host-is-not"])
def test_a_redirect_to_a_private_address_is_refused(target):
    def handler(request):
        if request.headers["host"] == "evil.test":
            location = target if target.startswith("http") else "http://localhost" + target
            return httpx.Response(302, headers={"location": location})
        return page(request)
    transport, seen = mock(handler)
    with pytest.raises(safe_fetch.UnsafeURL):
        safe_fetch.fetch("http://evil.test/", transport=transport)
    assert len(seen) == 1   # only the first hop was ever requested


def test_a_public_redirect_is_followed():
    def handler(request):
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return page(request)
    transport, seen = mock(handler)
    assert safe_fetch.fetch("http://example.com/old", transport=transport)[1] == b"<p>hello</p>"
    assert [r.url.path for r in seen] == ["/old", "/new"]


def test_redirects_are_capped():
    transport, seen = mock(lambda request: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(safe_fetch.UnsafeURL, match="redirects"):
        safe_fetch.fetch("http://example.com/", transport=transport)
    assert len(seen) == safe_fetch.MAX_REDIRECTS + 1


def test_a_huge_body_is_cut_at_the_cap():
    transport, _ = mock(lambda request: httpx.Response(
        200, headers={"content-type": "text/html"}, content=b"x" * 5_000_000))
    _, body = safe_fetch.fetch("http://example.com/", transport=transport, max_bytes=1000)
    assert len(body) == 1000


def test_an_unwanted_content_type_is_not_read():
    transport, _ = mock(lambda request: httpx.Response(
        200, headers={"content-type": "application/pdf"}, content=b"%PDF" * 1000))
    assert safe_fetch.fetch("http://example.com/", transport=transport, content_types=("html",)) == \
        ("application/pdf", b"")


def test_the_search_page_reader_returns_nothing_for_an_unsafe_address():
    assert web_search._fetch_text("http://169.254.169.254/latest/meta-data/") == ""
