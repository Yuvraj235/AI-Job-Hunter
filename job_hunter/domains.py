"""Employer keys and public-domain normalization (P1 remediation of the third Codex review).

``employer_key``
    The company identifier used by identity, research, contacts, forms and ATS boards. The old
    key stripped every non-word character, so ``"A B"``, ``"AB"`` and ``"A.B"`` were the same
    employer and one employer's verified identity applied to another. The key now keeps
    punctuation and word boundaries: it is the name under Unicode compatibility normalization
    (NFKC), case folding and whitespace collapsing, so only case, Unicode width/compatibility
    forms and runs of whitespace are treated as equal. Legal suffixes and punctuation are *not*
    removed; two spellings of one employer must be confirmed separately (fail closed).

``registrable_domain`` / ``employer_domain``
    Host names are normalized (IDNA/UTS-46 to A-labels, trailing dot, case) and reduced to the
    registrable domain with the maintained Public Suffix List **including its private section**
    (``publicsuffixlist``), so ``tenant.appspot.com`` is the tenant, never ``appspot.com``.
    IP literals (every IPv4 spelling ``inet_aton`` accepts, IPv6), ``localhost``, single-label
    names, special-use/reserved names (RFC 6761/6762/7686/8375/9476 and common internal TLDs)
    and names whose suffix the list does not know are rejected (empty string).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from functools import lru_cache
from urllib.parse import urlsplit

import idna
from publicsuffixlist import PublicSuffixList

KEY_VERSION = "nfkc-casefold-ws-v2"

#: Special-use and private-use names: never a public employer domain.
RESERVED_SUFFIXES = frozenset({
    "localhost", "local", "localdomain", "internal", "intranet", "private", "corp", "home", "lan",
    "test", "example", "invalid", "onion", "arpa", "alt", "home.arpa",
})
#: Second-level names reserved for documentation (RFC 2606 section 3; RFC 6761 section 6.5;
#: IANA "example domains"). They and all their subdomains are refused everywhere a public
#: employer domain is required: confirmation, the trusted registry, ATS ownership and
#: employer-origin vacancy evidence. The Public Suffix List treats them as ordinary registrable
#: domains, so this explicit list is the control. Add a name here (lower-case A-label) to
#: reserve it; ``tests/test_domains_and_keys.py`` covers every entry.
RESERVED_DOMAINS = frozenset({"example.com", "example.net", "example.org"})
_WS = re.compile(r"\s+")
_NUMERIC_HOST = re.compile(r"^[0-9a-fx.]+$", re.IGNORECASE)


def employer_key(name: str) -> str:
    """Stable, collision-resistant company key (see the module docstring)."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = _WS.sub(" ", text)  # tabs, newlines and other whitespace separate words; never deleted
    text = "".join(ch for ch in text if unicodedata.category(ch) not in {"Cc", "Cf"})
    return _WS.sub(" ", text.casefold()).strip()[:300]


def board_slug_key(slug: str) -> str:
    """Exact ATS board identifier: case-folded only. ``acme-ai`` and ``acmeai`` are different
    boards (different tenants can own them), so punctuation is never stripped."""
    return str(slug or "").strip().casefold()[:200]


@lru_cache(maxsize=1)
def _psl() -> PublicSuffixList:
    # accept_unknown=False: a name under a TLD the list does not know is not a public domain.
    return PublicSuffixList(accept_unknown=False, only_icann=False)


@lru_cache(maxsize=1)
def _icann_psl() -> PublicSuffixList:
    return PublicSuffixList(accept_unknown=False, only_icann=True)


def host_of(value: str) -> str:
    """The host of a URL or ``host[:port][/path]`` ("" with credentials, odd schemes or bad ports)."""
    return _strip_host(value)


def _strip_host(value: str) -> str:
    """The host part of a URL or ``host[:port][/path]`` (no scheme, credentials or port)."""
    value = str(value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "//" + value
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"", "http", "https"} or parts.username or parts.password:
            return ""
        host = parts.hostname or ""
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return ""
    return host


def is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]").rstrip(".")
    if not candidate:
        return False
    try:
        ipaddress.ip_address(candidate.split("%", 1)[0])
        return True
    except ValueError:
        pass
    if _NUMERIC_HOST.match(candidate):
        try:
            socket.inet_aton(candidate)  # "127.1", "0x7f.1", "2130706433", "017700000001"
            return True
        except OSError:
            return False
    return False


def normalize_host(host: str) -> str:
    """A public DNS host name as lower-case A-labels, or "" when it is not one."""
    host = str(host or "").strip().rstrip(".")
    if not host or is_ip_literal(host) or len(host) > 253:
        return ""
    try:
        ascii_host = idna.encode(host, uts46=True, transitional=False).decode("ascii").casefold()
    except (idna.IDNAError, UnicodeError, ValueError):
        return ""
    labels = ascii_host.split(".")
    if len(labels) < 2 or any(not label or len(label) > 63 for label in labels):
        return ""
    if labels[-1].isdigit() or is_ip_literal(ascii_host):
        return ""
    for size in range(1, min(3, len(labels)) + 1):
        if ".".join(labels[-size:]) in RESERVED_SUFFIXES:
            return ""
    if is_reserved_domain(ascii_host):
        return ""
    return ascii_host


def is_reserved_domain(host: str) -> bool:
    """True for a documentation domain in :data:`RESERVED_DOMAINS` or any of its subdomains."""
    labels = str(host or "").strip().rstrip(".").casefold().split(".")
    return any(".".join(labels[-size:]) in RESERVED_DOMAINS for size in range(2, len(labels) + 1))


def registrable_domain(url_or_host: str) -> str:
    """The registrable domain (eTLD+1 under the full Public Suffix List, private section
    included) of a URL, e-mail domain or host; "" for anything that is not a public domain."""
    host = normalize_host(_strip_host(url_or_host))
    if not host:
        return ""
    private = _psl().privatesuffix(host)
    return private or ""


def public_suffix(url_or_host: str) -> str:
    host = normalize_host(_strip_host(url_or_host))
    return (_psl().publicsuffix(host) or "") if host else ""


def is_private_hosting_tenant(url_or_host: str) -> bool:
    """True when the registrable domain sits under a *private* (hosting) suffix such as
    ``appspot.com`` or ``github.io``: a tenant of a shared platform."""
    host = normalize_host(_strip_host(url_or_host))
    if not host:
        return False
    psl = _psl()
    suffix = psl.publicsuffix(host) or ""
    icann = _icann_psl().publicsuffix(host) if suffix else ""
    return bool(suffix) and suffix != icann
