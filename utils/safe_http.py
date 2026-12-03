import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy


MAX_REDIRECTS = 5
NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
SENSITIVE_HEADER_PATTERN = re.compile(
    r"(?i)(authorization|cookie|api[_-]?key|token|secret)"
)
WEB_PORTS = {
    "http": 80,
    "https": 443,
}


class UnsafeURLError(requests.RequestException):
    """Raised when a URL cannot be fetched without risking private access."""


def _is_public_address(address):
    if not address.is_global:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None and not mapped.is_global:
            return False
        if address in NAT64_PREFIX:
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
            if not embedded.is_global:
                return False
    return True


def _resolve_public_address(url):
    try:
        parsed = urlsplit(str(url or "").strip())
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise UnsafeURLError("Invalid destination URL") from error

    if (
        scheme not in WEB_PORTS
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or "\\" in str(url)
        or any(ord(char) < 32 for char in str(url))
    ):
        raise UnsafeURLError("Only public HTTP(S) destinations are allowed")

    expected_port = WEB_PORTS[scheme]
    if port is not None and port != expected_port:
        raise UnsafeURLError("Only standard HTTP(S) ports are allowed")
    port = expected_port

    hostname = hostname.rstrip(".")
    try:
        hostname = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise UnsafeURLError("Invalid destination host") from error
    if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
        raise UnsafeURLError("Private and local destinations are not allowed")

    try:
        literal_address = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            results = socket.getaddrinfo(
                hostname,
                port,
                type=socket.SOCK_STREAM,
            )
        except OSError as error:
            raise UnsafeURLError("Could not resolve destination host") from error

        addresses = list(dict.fromkeys(
            ipaddress.ip_address(result[4][0])
            for result in results
        ))
    else:
        addresses = {literal_address}

    if not addresses or any(not _is_public_address(address) for address in addresses):
        raise UnsafeURLError("Private and reserved destinations are not allowed")

    address = addresses[0]
    normalized_netloc = hostname
    if ":" in hostname:
        normalized_netloc = f"[{hostname}]"

    normalized_url = urlunsplit((
        scheme,
        normalized_netloc,
        parsed.path or "/",
        parsed.query,
        "",
    ))
    return normalized_url, hostname, port, address.compressed


def validate_public_url(url):
    """Validate an HTTP(S) URL and its DNS answers before any request."""
    normalized_url, _, _, _ = _resolve_public_address(url)
    return normalized_url


class PublicAddressAdapter(HTTPAdapter):
    """Connect to a validated public IP while retaining the original host."""

    def get_connection_with_tls_context(
        self,
        request,
        verify,
        proxies=None,
        cert=None,
    ):
        if select_proxy(request.url, proxies):
            raise UnsafeURLError("Proxies are not supported for validated requests")

        normalized_url, hostname, port, address = _resolve_public_address(
            request.url
        )
        parsed = urlsplit(normalized_url)
        host_params, pool_kwargs = self.build_connection_pool_key_attributes(
            request,
            verify,
            cert,
        )
        host_params["host"] = address
        host_params["port"] = port

        if parsed.scheme == "https":
            pool_kwargs["server_hostname"] = hostname
            pool_kwargs["assert_hostname"] = hostname

        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if port != WEB_PORTS[parsed.scheme]:
            host_header = f"{host_header}:{port}"
        request.headers["Host"] = host_header

        return self.poolmanager.connection_from_host(
            **host_params,
            pool_kwargs=pool_kwargs,
        )


def create_safe_session():
    session = requests.Session()
    session.trust_env = False
    adapter = PublicAddressAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def safe_get(session, url, **kwargs):
    """GET a public URL, validating every manually followed redirect."""
    allow_redirects = kwargs.pop("allow_redirects", True)
    current_url = validate_public_url(url)
    request_kwargs = dict(kwargs)
    history = []
    redirect_count = 0

    while True:
        response = session.get(
            current_url,
            allow_redirects=False,
            **request_kwargs,
        )

        location = response.headers.get("Location")
        if not allow_redirects or response.status_code not in {
            300,
            301,
            302,
            303,
            307,
            308,
        } or not location:
            response.history = history
            return response

        if redirect_count >= MAX_REDIRECTS:
            response.close()
            raise requests.TooManyRedirects("Too many redirects")

        next_url = urljoin(
            getattr(response, "url", None) or current_url,
            location,
        )
        try:
            next_url = validate_public_url(next_url)
        except UnsafeURLError:
            response.close()
            raise

        old_parts = urlsplit(current_url)
        next_parts = urlsplit(next_url)
        if (
            old_parts.scheme,
            old_parts.hostname,
            old_parts.port or WEB_PORTS[old_parts.scheme],
        ) != (
            next_parts.scheme,
            next_parts.hostname,
            next_parts.port or WEB_PORTS[next_parts.scheme],
        ):
            request_kwargs.pop("auth", None)
            request_kwargs.pop("cookies", None)
            request_kwargs.pop("cert", None)
            headers = request_kwargs.get("headers")
            if headers:
                request_kwargs["headers"] = {
                    key: value
                    for key, value in headers.items()
                    if not SENSITIVE_HEADER_PATTERN.search(key)
                }
        request_kwargs.pop("params", None)
        current_url = next_url
        history.append(response)
        redirect_count += 1
        response.close()
