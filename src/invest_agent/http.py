"""Small injectable HTTP transport shared by read-only data clients."""

from __future__ import annotations

import binascii
import hashlib
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Protocol

_MOEX_ISS_HOST = "iss.moex.com"
_MOEX_ROOT_RESOURCE = ("certs", "russian_trusted_root_ca.pem")
_MOEX_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
_PEM_CERTIFICATE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class HttpTransport(Protocol):
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 15.0,
    ) -> HttpResponse: ...


def _verified_moex_root_pem(pem: str) -> str:
    matches = list(_PEM_CERTIFICATE.finditer(pem))
    if len(matches) != 1 or pem[: matches[0].start()].strip() or pem[matches[0].end() :].strip():
        raise RuntimeError("MOEX CA bundle must contain exactly one certificate")
    certificate = matches[0].group(0)
    try:
        der = ssl.PEM_cert_to_DER_cert(certificate)
    except (binascii.Error, ValueError) as error:
        raise RuntimeError("MOEX CA certificate is not valid PEM") from error
    if hashlib.sha256(der).hexdigest() != _MOEX_ROOT_SHA256:
        raise RuntimeError("MOEX CA certificate fingerprint mismatch")
    return certificate


@lru_cache(maxsize=1)
def _moex_ssl_context() -> ssl.SSLContext:
    try:
        pem = (
            resources.files("invest_agent")
            .joinpath(*_MOEX_ROOT_RESOURCE)
            .read_text(encoding="ascii")
        )
    except (OSError, UnicodeError) as error:
        raise RuntimeError("MOEX CA certificate is unavailable") from error
    context = ssl.create_default_context()
    context.load_verify_locations(cadata=_verified_moex_root_pem(pem))
    return context


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


@lru_cache(maxsize=1)
def _moex_opener():
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_moex_ssl_context()),
        _RejectRedirects(),
    )


def _is_moex_iss_https(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower() == "https" and parsed.hostname == _MOEX_ISS_HOST


class UrllibTransport:
    """Stdlib transport injected in tests to keep them offline."""

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 15.0,
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            if _is_moex_iss_https(url):
                opened = _moex_opener().open(request, timeout=timeout_seconds)
            else:
                opened = urllib.request.urlopen(request, timeout=timeout_seconds)
            with opened as response:
                return HttpResponse(
                    status=response.status,
                    body=response.read(),
                    headers=dict(response.headers.items()),
                )
        except urllib.error.HTTPError as error:
            return HttpResponse(
                status=error.code,
                body=error.read(),
                headers=dict(error.headers.items()),
            )
