import socket
from unittest.mock import Mock

import pytest
import requests

from utils.safe_http import (
    PublicAddressAdapter,
    UnsafeURLError,
    safe_get,
    validate_public_url,
)


def _dns_answers(*addresses):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (address, 443),
        )
        for address in addresses
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://service.localhost/",
        "http://127.0.0.1/",
        "http://169.254.169.254/",
        "http://192.0.2.1/",
        "http://[::1]/",
        "http://[fd00::1]/",
        "http://[fe80::1]/",
        "http://[64:ff9b::7f00:1]/",
        "file:///etc/passwd",
        "http://public.example:8080/",
        "http://user:pass@public.example/",
    ],
)
def test_rejects_local_reserved_and_non_web_urls(url):
    with pytest.raises(UnsafeURLError):
        validate_public_url(url)


def test_rejects_dns_answers_that_include_private_addresses(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=_dns_answers("8.8.8.8", "10.1.2.3")),
    )

    with pytest.raises(UnsafeURLError):
        validate_public_url("https://mixed.example/")


def test_allows_public_dns_and_pins_the_validated_ip(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=_dns_answers("8.8.8.8")),
    )
    url = "https://public.example/contact"
    assert validate_public_url(url) == url

    adapter = PublicAddressAdapter()
    pool = object()
    connection_from_host = Mock(return_value=pool)
    adapter.poolmanager.connection_from_host = connection_from_host
    request = requests.Request("GET", url).prepare()

    assert adapter.get_connection_with_tls_context(
        request,
        verify=True,
    ) is pool
    connection = connection_from_host.call_args.kwargs
    assert connection["host"] == "8.8.8.8"
    assert connection["pool_kwargs"]["server_hostname"] == "public.example"
    assert connection["pool_kwargs"]["assert_hostname"] == "public.example"
    assert request.headers["Host"] == "public.example"


class FakeResponse:
    def __init__(self, status_code, location=None, url=None):
        self.status_code = status_code
        self.headers = {"Location": location} if location else {}
        self.url = url
        self.history = []
        self.closed = False

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


def test_rejects_private_redirect_before_fetching_it(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=_dns_answers("8.8.8.8")),
    )
    redirect = FakeResponse(302, "http://127.0.0.1/admin")
    session = FakeSession([redirect])

    with pytest.raises(UnsafeURLError):
        safe_get(session, "https://public.example/")

    assert len(session.calls) == 1
    assert session.calls[0][1]["allow_redirects"] is False
    assert redirect.closed


def test_follows_validated_public_redirects(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=_dns_answers("8.8.8.8")),
    )
    first = FakeResponse(301, "https://www.public.example/contact")
    final = FakeResponse(200)
    session = FakeSession([first, final])

    response = safe_get(session, "https://public.example/")

    assert response is final
    assert [call[0] for call in session.calls] == [
        "https://public.example/",
        "https://www.public.example/contact",
    ]
    assert response.history == [first]
    assert first.closed


def test_strips_credentials_and_query_params_on_cross_origin_redirect(
    monkeypatch,
):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=_dns_answers("8.8.8.8")),
    )
    first = FakeResponse(
        302,
        "https://cdn.public.example/resource",
        url="https://public.example/?access_token=secret",
    )
    final = FakeResponse(200)
    session = FakeSession([first, final])

    safe_get(
        session,
        "https://public.example/",
        params={"access_token": "secret"},
        headers={
            "Authorization": "Bearer secret",
            "X-Goog-Api-Key": "secret",
            "User-Agent": "test",
        },
        auth=("user", "secret"),
        cookies={"session": "secret"},
        cert="client.pem",
    )

    redirected_kwargs = session.calls[1][1]
    assert "params" not in redirected_kwargs
    assert "auth" not in redirected_kwargs
    assert "cookies" not in redirected_kwargs
    assert "cert" not in redirected_kwargs
    assert redirected_kwargs["headers"] == {"User-Agent": "test"}
