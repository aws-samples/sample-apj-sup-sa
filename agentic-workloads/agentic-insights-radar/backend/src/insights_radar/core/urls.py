# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""SSRF guard for every URL the platform or an agent will fetch (ported from the internal radar).

Rejects: non-https schemes, embedded credentials, control characters (log injection),
``localhost``/metadata hostnames, and IP literals in loopback, link-local, private,
reserved, unspecified or multicast ranges, including the decimal/hex/octal/short IPv4
encodings the OS resolver expands (``2852039166``, ``0x7f000001``, ``0177.0.0.1``,
``127.1``). DNS names are allowed: the fetch layer additionally checks the resolved address
before connecting (``SafeResolver``), which closes DNS-rebinding to internal ranges.
"""

from __future__ import annotations

import contextlib
import encodings.idna
import hashlib
import ipaddress
import re
import socket
import unicodedata
from collections.abc import Callable
from typing import Any, ClassVar
from urllib.parse import ParseResult, quote, quote_plus, unquote_plus, urlparse, urlsplit, urlunparse

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


# WHATWG "ends in a number": such hosts must parse as IPv4 or the URL is invalid.
_ENDS_IN_NUMBER = re.compile(r"(?:^|\.)(?:\d+|0x[0-9a-f]*)$")
# What a host name's ASCII (IDNA) form may hold. An IP literal is checked apart.
_ASCII_HOST = re.compile(r"[a-z0-9_.-]+\Z")
# The Unicode categories a non-ASCII host character may have: letters, combining marks and decimal digits.
_HOST_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Mn", "Mc", "Nd"})
# Letters and marks that draw a slash over the text or draw nothing at all, refused although their category passes
# (security review portleo5 LOW-1): the solidus overlays, the combining marks for symbols, Hangul and Khmer fillers,
# the Mongolian variation selector, variation selectors, and the Khitan filler. Ordinary letters that resemble a
# slash, such as katakana "no", stay allowed: refusing them would refuse their scripts.
_HOST_DENIED = (
    (0x0334, 0x0338),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x20D0, 0x20F0),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0x16FE4, 0x16FE4),
    (0xE0100, 0xE01EF),
)


def _host_char_ok(c: str) -> bool:
    """Whether ``c`` may appear in a host: ASCII (checked apart), or a letter, mark or digit that is not denied."""
    if c.isascii():
        return True
    code = ord(c)
    return unicodedata.category(c) in _HOST_CATEGORIES and not any(lo <= code <= hi for lo, hi in _HOST_DENIED)


_HOST_INVALID = "URL host contains invalid characters"
_HOST_LABEL = "URL host has an empty or over-long label"
_HOST_RESPELLED = "URL host is spelled in a form the fetch would change; write it in punycode (xn--...)"
_HOST_PUNYCODE = "URL host has an invalid punycode (xn--) label"
# DNS allows a label of up to 63 characters. No Unicode label longer than that fits once encoded, and the IDNA
# encoder's cost grows with the square of a label's length (20,000 characters took 49 s), so a longer one is
# refused before it is encoded (code review portleo5 L2).
_LABEL_MAX = 63


def _encoded_too_long(label: str) -> bool:
    """Whether ``label``'s IDNA2003 form, the one DNS sees, is over 63 characters. The limit is on that form,
    not on the code points typed: 57 e-acute fit, 58 do not, and between about 20 and 57 CJK characters fill a label,
    depending on how far apart their code points are (code review portleo5 L1, portleo6 N1). A label nameprep refuses
    is not too long, just respelled."""
    if label.isascii():
        return len(label) > _LABEL_MAX
    try:
        prepared = encodings.idna.nameprep(label)
    except UnicodeError:
        return False
    if prepared.isascii():
        return len(prepared) > _LABEL_MAX
    return len("xn--") + len(prepared.encode("punycode")) > _LABEL_MAX


# Characters IDNA2008 allows in a label only in context (CONTEXTJ: the zero-width joiner and non-joiner; CONTEXTO:
# the Catalan middle dot, the Greek keraia, the Hebrew geresh and gershayim, the katakana middle dot) and the Tibetan
# tsheg, which it allows outright. A registered name such as col.legi.cat, Sinhala "Sri" or a Persian word with a
# ZWNJ can be written only in punycode, so its decoded label may hold them (code review portleo6 M1). The Unicode
# spelling stays refused: IDNA2003, the fetch's codec, drops the joiners and so reaches another name.
_XN_CONTEXT = frozenset("\u00b7\u0375\u05f3\u05f4\u0f0b\u200c\u200d\u30fb")


def _punycode_ok(label: str) -> bool:
    """Whether an ``xn--`` label decodes to the non-ASCII letters, marks and digits a Unicode host may hold, or to
    IDNA2008's contextual characters. Python's codec decodes ``xn--`` to nothing and ``xn--a`` to a C1 control (code
    review portleo5 N1). The label is used as written, never decoded for display, so this keeps out junk, not a
    spoof. An emoji label, not valid IDNA2008, is refused."""
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except UnicodeError:
        return False
    return bool(decoded) and not decoded.isascii() and all(c in _XN_CONTEXT or _host_char_ok(c) for c in decoded)


def _host_problem(host: str) -> str | None:
    """``None`` when a lower-case host name, without a trailing dot, may be stored and shown, else the reason.

    The form a fetch uses must hold only ASCII letters, digits, "_", "-" and ".", so a backslash, "%" or other
    punctuation that carries a path into the host is refused (security review portleo2 MEDIUM-1). An ASCII host,
    punycode labels included, is used as written, so an IDNA2008 label such as xn--strae-oqa passes (code review
    portleo4 M1). A non-ASCII host may hold only letters, combining marks and digits of any script (code review
    portleo3 M1): IDNA2003 forbids no symbol, so a look-alike slash (U+2215) or a bidi control went through it
    unchanged (security review portleo4 MEDIUM-1). It must also be the Unicode form its IDNA2003 encoding, the
    fetch's, decodes back to, so a spelling the fetch rewrites (a fullwidth letter, a "digit full stop" sign,
    "ss" for a sharp s, a decomposed accent) cannot name a second host or site (security review portleo3 LOW-3).
    DNS allows no empty label and none over 63 characters in its encoded form (code review portleo4 L2, portleo5
    L1). An ``xn--`` label must decode to what a Unicode host may hold (code review portleo5 N1)."""
    labels = host.split(".")
    if not all(labels):
        return _HOST_LABEL
    if host.isascii():
        if not _ASCII_HOST.fullmatch(host):
            return _HOST_INVALID
        if any(len(label) > _LABEL_MAX for label in labels):
            return _HOST_LABEL
        if not all(_punycode_ok(label) for label in labels if label.startswith("xn--")):
            return _HOST_PUNYCODE
        return None
    if not all(_host_char_ok(c) for c in host):
        return _HOST_INVALID
    if any(len(label) > _LABEL_MAX for label in labels):
        return _HOST_LABEL
    try:
        ascii_host = host.encode("idna").decode("ascii")
        canonical = ascii_host.encode("ascii").decode("idna")
    except UnicodeError:
        return _HOST_LABEL if any(_encoded_too_long(label) for label in labels) else _HOST_RESPELLED
    if not _ASCII_HOST.fullmatch(ascii_host):
        return _HOST_INVALID
    return None if host == canonical else _HOST_RESPELLED


def _host_name_ok(host: str) -> bool:
    return _host_problem(host) is None


_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")  # well-known prefix: the last 32 bits are an IPv4 address
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")  # deprecated (RFC 4291): ::a.b.c.d
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")  # RFC 2765 (SIIT): ::ffff:0:a.b.c.d


# Query parameters whose value is a credential: redacted before a URL is shown to a model. Matched on the
# whole name (case-insensitive, "-" read as "_"), never a substring, so author=, keywords= or signal= keep
# their values and a feed is crawled with the query it was configured with.
SECRET_PARAMS = frozenset(
    {
        "key",
        "apikey",
        "api_key",
        "x_api_key",
        "app_key",
        "appkey",
        "access_key",
        "private_key",
        "subscription_key",
        "hapikey",
        "token",
        "access_token",
        "accesstoken",
        "auth_token",
        "authtoken",
        "id_token",
        "refresh_token",
        "session_token",
        "oauth_token",
        "bearer",
        "secret",
        "client_secret",
        "app_secret",
        "password",
        "passwd",
        "pwd",
        "pass",
        "sig",
        "signature",
        "oauth_signature",
        "auth",
        "authorization",
        "credential",
        "credentials",
        "x_amz_signature",
        "x_amz_credential",
        "x_amz_security_token",
        # Widely used names the first (exact-match) list missed, each a real product's API key:
        "appid",  # OpenWeatherMap and friends
        "code",  # Azure Functions host key
        "api_token",  # generic
        "apitoken",  # the camelCase spelling "apiToken"
        "x_functions_key",  # Azure Functions
        "private_token",  # GitLab
        "personal_token",
        "job_token",  # GitLab CI
        "x_goog_signature",  # Google Cloud Storage signed URLs
        "x_goog_credential",
        "ocp_apim_subscription_key",  # Azure API Management
        "consumer_secret",  # OAuth 1
        "consumer_key",
        "oauth_consumer_secret",
        "token_secret",
        "oauth_token_secret",
        "awsaccesskeyid",  # S3 pre-signed URLs (v2)
        "aws_access_key_id",
        "aws_secret_access_key",
        "secret_key",
        "secret_access_key",
        "api_secret",
        "auth_key",
        "authkey",
        "sas",  # Azure shared access signature
        "sig_token",
    }
)
REDACTED = "REDACTED"
# The shortest value scrubbed out of fetched pages. A credential is long; a value such as ``code=US``
# or ``appid=en`` is not, and scrubbing it replaced every "US" in a fetched page, inside "USD" and
# "STATUS" too, so a scout recorded garbled evidence (CR2-07). The address itself is still redacted
# whatever the value's length: only the page scrub needs the floor.
MIN_SCRUB_LENGTH = 8
# A path this deep is scrubbed whole even with no token-shaped segment: webhook addresses
# (/services/T000/B000/<secret>) put the credential in a plain-looking last segment (B3-016).
PATH_SECRET_SEGMENTS = 3
# A raw query is split on both separators: several servers accept ";", and splitting only on "&" hid
# "api_key=" inside the previous field's value, so it was never redacted.
_QUERY_SEPARATOR = re.compile(r"([&;])")


# After an address with no query of its own, what makes it another page: more of a path, a query or an anchor
# (/news.php?id=5, /news#item-2). A sentence's full stop does not.
_ALONE_NO_QUERY = r"/?(?![\w/~%?#-]|\.[\w/])"
_SECRET_PARAMS_FOLDED = frozenset(p.replace("_", "").replace("-", "") for p in SECRET_PARAMS)


# How much of an address's origin an audit row keeps before the hash that identifies it.
AUDIT_ORIGIN_MAX = 38


class UrlGuard:
    # https on its standard port, or 8443; any other port would let a source, document or MCP address
    # reach SSH, SMTP or admin services on public hosts.
    ALLOWED_PORTS: ClassVar[frozenset[int]] = frozenset({443, 8443})
    BLOCKED_HOSTS: ClassVar[frozenset[str]] = frozenset(
        {"localhost", "metadata", "metadata.google.internal", "instance-data", "instance-data.ec2.internal"}
    )
    MAX_LENGTH = 2048

    @staticmethod
    def _ipv4_from_encoded(host: str) -> ipaddress.IPv4Address | None:
        parts = host.split(".")
        if not 1 <= len(parts) <= 4:
            return None
        nums: list[int] = []
        for p in parts:
            if not p:
                return None
            low = p.lower()
            if low.startswith("0x"):
                digits = low[2:]
                if not digits or any(c not in "0123456789abcdef" for c in digits):
                    return None
                n = int(digits, 16)
            elif p.startswith("0") and len(p) > 1:
                if any(c not in "01234567" for c in p):
                    return None
                n = int(p, 8)
            elif p.isascii() and p.isdigit():  # a circled or dotted digit passes isdigit() but not int() (NIT-1)
                n = int(p, 10)
            else:
                return None
            nums.append(n)
        lead, last = nums[:-1], nums[-1]
        if any(x > 255 for x in lead):
            return None
        width = 4 - len(nums) + 1
        if last > 256**width - 1:
            return None
        value = 0
        for x in lead:
            value = value * 256 + x
        value = value * (256**width) + last
        return ipaddress.IPv4Address(value) if 0 <= value <= 0xFFFFFFFF else None

    @classmethod
    def is_blocked_ip(cls, ip: IpAddress) -> bool:
        """Anything not globally routable, including IPv4 carried inside IPv6 (mapped, NAT64, 6to4, Teredo,
        IPv4-compatible ``::a.b.c.d`` and IPv4-translated ``::ffff:0:a.b.c.d``).

        ``is_global`` also excludes shared address space (100.64.0.0/10) and benchmarking ranges that the
        older private/reserved checks let through.
        """
        if isinstance(ip, ipaddress.IPv6Address):
            # Deprecated forms no public server is reached by, refused outright rather than trusted to the
            # unwrapping (security review portleo6 NIT-2).
            if ip in _IPV4_COMPATIBLE or ip in _IPV4_TRANSLATED:
                return True
            embedded = cls._embedded_ipv4(ip)
            if embedded is not None:
                return cls.is_blocked_ip(embedded)
        return bool(not ip.is_global or ip.is_multicast or ip.is_unspecified)

    @staticmethod
    def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
        """The IPv4 address an IPv6 address carries (mapped, 6to4, Teredo's client, NAT64, and the deprecated
        IPv4-compatible ``::a.b.c.d`` and IPv4-translated ``::ffff:0:a.b.c.d`` forms), if any. Python counts the
        last two as global, so ``[::127.0.0.1]`` passed the guard (security review portleo5 LOW-2)."""
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and any(ip in net for net in (_NAT64, _IPV4_COMPATIBLE, _IPV4_TRANSLATED)):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        return embedded

    @classmethod
    def reason(cls, raw: object) -> str | None:
        """``None`` when the URL is safe, else a short human-readable reason."""
        if not isinstance(raw, str) or not raw:
            return "URL is empty"
        if len(raw) > cls.MAX_LENGTH:
            return "URL is too long"
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
            return "URL contains control characters"
        # A lone surrogate, which JSON's \ud800 gives, cannot be stored as UTF-8 and failed every audit row that
        # hashed the address (code review de478c75 N3).
        if any(0xD800 <= ord(c) <= 0xDFFF for c in raw):
            return "URL contains invalid characters"
        try:
            parsed = urlparse(raw.strip())
        except ValueError:
            return "URL cannot be parsed"
        if parsed.scheme.lower() != "https":
            return "only https URLs are allowed"
        if parsed.username is not None or parsed.password is not None:
            return "URL must not contain credentials"
        try:
            port = parsed.port
        except ValueError:
            return "URL has an invalid port"
        if port is not None and port not in cls.ALLOWED_PORTS:
            return "only ports 443 and 8443 are allowed"
        # Resolvers and browsers treat "host." as "host", so the checks below must too.
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return "URL has no host"
        if host in cls.BLOCKED_HOSTS or host.endswith(".localhost") or host.endswith(".internal"):
            return "host is not allowed"
        try:
            ip: IpAddress | None = ipaddress.ip_address(host)
        except ValueError:
            ip = cls._ipv4_from_encoded(host)
            if ip is None and _ENDS_IN_NUMBER.search(host):
                return "host looks like an IP address but is not a valid one"
        if ip is not None and cls.is_blocked_ip(ip):
            return "host is a private, loopback, link-local or reserved address"
        # A zone ID ("%eth0") takes any text, a backslash path included, past the host check (security review
        # portleo3 LOW-1), and a global address with one cannot be fetched anyway.
        if isinstance(ip, ipaddress.IPv6Address) and ip.scope_id is not None:
            return "URL host must not have a zone ID"
        # urlparse ends the host only at / ? #, so a backslash or %2F let a path, and the secret in it, pass as
        # the host into every audit row (security review portleo2 MEDIUM-1).
        if ip is None:
            return _host_problem(host)
        return None

    @classmethod
    def is_safe(cls, raw: object) -> bool:
        return cls.reason(raw) is None

    @staticmethod
    def is_secret_param(name: str) -> bool:
        """Whether a query parameter name holds a credential. The name is percent-decoded first, as
        the server decodes it: ``api%5Fkey`` and ``%61pi_key`` are ``api_key`` to the API and must
        be to the redactor too (SR2-07)."""
        # Separators aside, so camelCase spellings (accessKey, clientSecret) match access_key, client_secret.
        folded = unquote_plus(name).strip().lower().replace("-", "").replace("_", "")
        return folded in _SECRET_PARAMS_FOLDED

    @staticmethod
    def _parsed(raw: str) -> ParseResult | None:
        """``raw`` parsed, or None when it cannot be (an unterminated IPv6 bracket, a bad port)."""
        try:
            return urlparse(raw)
        except ValueError:
            return None

    @staticmethod
    def _query_fields(query: str) -> list[str]:
        """``query`` split on ``&`` and ``;``: fields at even indexes, separators at odd ones, so a
        rebuilt query keeps every non-secret value byte for byte."""
        return _QUERY_SEPARATOR.split(query) if query else []

    @classmethod
    def _raw_secret_values(cls, raw: str) -> list[str]:
        parsed = cls._parsed(raw)
        out: list[str] = []
        for index, field in enumerate(cls._query_fields(parsed.query if parsed else "")):
            if index % 2:
                continue
            name, eq, value = field.partition("=")
            if eq and value and cls.is_secret_param(name):
                out.append(value)
        return out

    @staticmethod
    def _secret_shaped(segment: str) -> bool:
        """Whether a path segment looks like a token rather than a word: long, or letters mixed with
        digits (``9f3cPRIVATEFEEDTOKEN``, ``botSECRET8``). A word such as ``services`` or ``rss`` is not
        scrubbed on its own, or every page mentioning it would be corrupted (CR2-07)."""
        if len(segment) >= 20:
            return True
        return (
            len(segment) >= MIN_SCRUB_LENGTH and any(c.isdigit() for c in segment) and any(c.isalpha() for c in segment)
        )

    @classmethod
    def secret_values(cls, raw: str, deep_paths: bool = True, every_query: bool = False) -> list[str]:
        """Every string a fetched page must not echo back to the model, longest first (so a value that
        contains another is scrubbed whole).

        For a credential in the query: the stored (percent-encoded) text and its decoded value, plus the
        two re-encodings a client may echo it as -- a key containing ``+ / =`` (base64, Azure and AWS
        style secrets) is stored encoded, so scrubbing only the decoded value left the key in the fetched
        URL and in echoed pagination links. A value too short to scrub alone (``appid=K7x9Q2a``) is still
        scrubbed as ``name=value`` and as part of the whole stored query.

        A credential can also sit in the path, where no name marks it (``/services/T000/B000/<secret>``,
        ``/feeds/<token>/rss``, ``/bot<token>/getUpdates``): a path with a token-shaped segment, or three
        segments or more, is scrubbed whole, and each token-shaped segment on its own (B3-016).
        """
        parsed = cls._parsed(raw)
        if parsed is None:
            return []
        forms: set[str] = set()

        def add(value: str) -> None:
            decoded = unquote_plus(value)
            forms.update(f for f in (value, decoded, quote(decoded, safe=""), quote_plus(decoded)) if f)

        values = cls._raw_secret_values(raw)
        for value in values:
            if len(unquote_plus(value)) >= MIN_SCRUB_LENGTH:
                add(value)  # too short alone is not scrubbed bare: it would corrupt the page (CR2-07)
        unnamed = False
        if every_query:
            # A source's own address: a value that reads as a credential is one whatever its name (sig=Ab3x9Q2,
            # a bare ?9f3cTOKEN), with its whole field; a word (category=technology) is not, or every page
            # mentioning it, and every article link holding it, would be garbled (CR2-07, code review r15).
            # The query, and ``;`` parameters of the last path segment (;jsessionid=...), which urlparse keeps apart.
            fields = cls._query_fields(parsed.query)[::2] + cls._query_fields(parsed.params)[::2]
            for field in fields:
                name, eq, value = field.partition("=")
                if not cls._credential_like(value if eq else name):  # a bare field is its own value
                    continue
                unnamed = True
                if len(unquote_plus(value if eq else name)) >= MIN_SCRUB_LENGTH:
                    add(value if eq else name)
                elif eq:
                    forms.update({field, unquote_plus(field)})
                else:  # too short to scrub bare (CR2-07): only as a query field
                    forms.update(f"{sep}{form}" for sep in "?&;" for form in (field, unquote_plus(field)))
        for index, field in enumerate(cls._query_fields(parsed.query)):
            name, eq, value = field.partition("=")
            if not index % 2 and eq and value and cls.is_secret_param(name):
                forms.update({field, unquote_plus(field)})
        if (values or unnamed) and len(parsed.query) >= MIN_SCRUB_LENGTH:
            forms.add(parsed.query)
        segments = [seg for seg in parsed.path.split("/") if seg]
        tokens = [seg for seg in segments if cls._secret_shaped(unquote_plus(seg))]
        # ``deep_paths=False``: a deep path alone is not taken for a credential (a listing such as
        # /en/news/press-releases leads to its articles, which must stay fetchable); a token-shaped segment is.
        if tokens or (deep_paths and len(segments) >= PATH_SECRET_SEGMENTS):
            # A short API path such as /v1/rates is no credential, and scrubbing it would garble the
            # fetched API's own documentation; a token-shaped segment or a deep path may be one.
            forms.update(f for f in (parsed.path, parsed.path.rstrip("/")) if len(f) >= MIN_SCRUB_LENGTH)
            for segment in tokens:
                add(segment)
        return sorted(forms, key=len, reverse=True)

    @staticmethod
    def _credential_like(value: str) -> bool:
        """A query value that reads as a key rather than a word, under any name: a PIN or account number (eight
        digits or more), a mixed-case or very long run of letters (AbCdEfGhIjKlMn), a mix of letters and digits that
        is not a plain term (Ab3x9Q2, k7x9q2z1; not windows11, python3 or us-east-1), or twenty characters
        without separators. Scrubbing a word would garble every page that mentions it (CR2-07, reviews r15-r16)."""
        v = unquote_plus(value).rstrip("=")  # base64 padding
        if not v or " " in v:  # a phrase
            return False
        if any(c in v for c in "-_.,:"):  # a term, slug, region or date, unless a long key with dashes (a UUID)
            return len(v) >= 32 and sum(c.isdigit() for c in v) >= 4
        v = v.replace("/", "").replace("+", "")  # base64 (Azure-, AWS-style secrets)
        if not v:
            return False
        digits = sum(c.isdigit() for c in v)
        letters = sum(c.isalpha() for c in v)
        # Mixed case beyond a capitalised word (Radiocommunications is a word, AbCdEfGh is not).
        mixed_case = any(c.isupper() for c in v[1:]) and any(c.islower() for c in v)
        if digits == len(v):
            return len(v) >= 8
        if letters == len(v):
            return len(v) >= 24 or (len(v) >= 12 and mixed_case)
        if digits and letters:
            return len(v) >= 20 or (len(v) >= 6 and (mixed_case or digits >= 3))
        return len(v) >= 20

    @classmethod
    def standalone_address(cls, raw: str) -> re.Pattern[str] | None:
        """The stored address wherever it stands for the source page itself, for a source fetch or the watcher's
        inbox to name the source instead: the guard does not know every credential name, nor every secret path
        (/ical/482139575512, /services/T000/B000/<letters>), and a feed's self link is the stored address.

        Never as the start of another page: a longer path, or a query that adds fields (?section=news&article=5),
        is an article, which must stay fetchable. With no query of its own, an address followed by ``?`` or ``#``
        is another page too (/news.php?id=5, /news#item-2); with one, ``#`` is only an anchor on the source page.
        None for a bare origin (code review r15)."""
        parsed = cls._parsed(raw)
        if parsed is None:
            return None
        long_number = any(seg.isdigit() and len(seg) >= 10 for seg in parsed.path.split("/"))
        if not (parsed.query or parsed.params or long_number or cls.secret_values(raw)):
            # Nothing to hide: a plain listing stays an address the Scout can cite (code review r16).
            return None
        # Any case, http or https, and a sentence's full stop after it still counts as standing alone.
        address = re.escape(raw.rstrip("/")).replace(r"https://", r"https?://", 1)
        if parsed.query or long_number:
            # The source page itself, or an anchor on it (a numeric secret path's ?page=2 and #e1 are its own).
            end = r"/?(?![\w/~%&;=-]|\.[\w/])" if parsed.query else r"/?(?![\w/~%-]|\.[\w/])"
            return re.compile(address + end, re.IGNORECASE)
        return re.compile(address + _ALONE_NO_QUERY, re.IGNORECASE)

    @classmethod
    def source_path_pairs(cls, raw: str, source_id: str) -> list[tuple[str | re.Pattern[str], str]]:
        """A deep path with no token in it, which may still hold a secret no shape gives away
        (/services/T000/B000/<letters>), with its stand-in: hidden where it stands alone, so the articles under
        it, and those addressed by query or anchor (list.php?id=5), stay fetchable. A path with a token needs no
        pair: its token and the whole path are among the secrets (secret_values)."""
        parsed = cls._parsed(raw)
        if parsed is None:
            return []
        origin = f"{parsed.scheme}://{parsed.netloc}"
        bare = origin + parsed.path  # the path, query aside
        if cls.secret_values(bare, deep_paths=False) or not cls.secret_values(bare):
            return []
        pattern = re.compile(re.escape(origin + parsed.path.rstrip("/")) + _ALONE_NO_QUERY)
        return [(pattern, f"{origin}/[source {source_id} path]")]

    @classmethod
    def source_scrubber(cls, raw: str, source_id: str) -> Callable[[str], str]:
        """One rule for everything a source's fetched pages hand the model, in the agents' http_fetch and the
        watcher's inbox (source_list): the stored address where it stands for the source page becomes
        ``source:<id>`` (first, so a credential the guard knows by name does not turn it into an address that
        cannot be fetched), then every form of its credentials becomes REDACTED, then a deep path the source's
        path stand-in."""
        whole = cls.standalone_address(raw)
        secrets = cls.secret_values(raw, deep_paths=False, every_query=True)
        paths = cls.source_path_pairs(raw, source_id)
        name = f"source:{source_id}"

        def clean(text: str) -> str:
            if whole is not None:
                text = whole.sub(name, text)
            for secret in secrets:
                text = text.replace(secret, REDACTED)
            for pattern, stand_in in paths:
                text = (
                    pattern.sub(stand_in, text) if isinstance(pattern, re.Pattern) else text.replace(pattern, stand_in)
                )
            return text

        return clean

    @classmethod
    def redact_secrets(cls, raw: str) -> tuple[str, bool]:
        """``raw`` with the values of credential-like query parameters (``api_key``, ``token``, ...)
        replaced, and whether anything was replaced. What a model reads can be exfiltrated by any
        prompt injection on a page it fetches, so a key in a source address must never reach it."""
        parsed = cls._parsed(raw)
        if parsed is None:
            return REDACTED, True
        fields = cls._query_fields(parsed.query)
        changed = False
        for index, field in enumerate(fields):
            if index % 2:
                continue
            name, eq, value = field.partition("=")
            if eq and value and cls.is_secret_param(name):
                fields[index] = f"{name}={REDACTED}"
                changed = True
        if not changed:
            return raw, False
        return urlunparse(parsed._replace(query="".join(fields))), True

    # Public suffixes under which one registrant owns the next label, for ``site``. Not the whole
    # public suffix list: the hosting platforms and the common second-level registries spelled out,
    # plus the generic rule below for country codes, which is what a forged "second site" under one
    # registrant (a.attacker.co.uk, b.attacker.co.uk) would need.
    MULTI_LABEL_SUFFIXES: ClassVar[frozenset[str]] = frozenset(
        {
            "co.uk", "org.uk", "ac.uk", "gov.uk", "ltd.uk", "plc.uk", "me.uk",
            "com.au", "net.au", "org.au", "edu.au", "gov.au",
            "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp",
            "co.nz", "org.nz", "co.za", "org.za", "co.in", "org.in", "co.kr", "or.kr",
            "com.br", "com.cn", "com.hk", "com.sg", "com.tw", "com.mx", "com.tr", "com.ar",
            "github.io", "gitlab.io", "pages.dev", "netlify.app", "vercel.app", "herokuapp.com",
            "azurewebsites.net", "cloudfront.net", "s3.amazonaws.com", "blogspot.com", "appspot.com",
        }
    )  # fmt: skip
    # Second-level labels that country registries hand out as a public suffix (com.my, co.id, com.vn,
    # co.th, com.ph, net.my, gov.sg, ...). Under a two-letter country code these are a suffix, not a
    # registrant: thestar.com.my and malaymail.com.my used to collapse to one "site", com.my, so real
    # two-site corroboration never counted for those markets (B3-007).
    GENERIC_SECOND_LEVEL: ClassVar[frozenset[str]] = frozenset(
        {
            "ac", "biz", "co", "com", "edu", "go", "gob", "gov", "gv", "info", "ltd", "me", "mil", "ne", "net",
            "nic", "nom", "or", "org", "plc", "sch", "web",
        }
    )  # fmt: skip

    @classmethod
    def site(cls, raw: str) -> str:
        """The registrable domain of ``raw``'s host (``www.reuters.com`` -> ``reuters.com``,
        ``a.attacker.co.uk`` -> ``attacker.co.uk``). Corroboration counts sites, and the full host
        let one registrant pose as two (SR2-02). An IP literal is its network (``ip:203.0.113.0/24``,
        a /48 for IPv6): two addresses one owner holds are one site, not two (B3-008). Every spelling of one
        IPv4 address (dotted hex, a bare integer, IPv4-mapped, 6to4, NAT64, Teredo, IPv4-compatible,
        IPv4-translated) is the same site, so one
        server cannot corroborate itself (security review portleo4 LOW-1)."""
        parsed = cls._parsed(raw)
        host = (parsed.hostname or "").rstrip(".") if parsed else ""
        if not host:
            return REDACTED
        try:
            address: IpAddress | None = ipaddress.ip_address(host)
        except ValueError:
            address = cls._ipv4_from_encoded(host)
        if address is not None:
            if isinstance(address, ipaddress.IPv6Address):
                address = cls._embedded_ipv4(address) or ipaddress.IPv6Address(int(address))  # no zone ID
            prefix = 24 if address.version == 4 else 48
            return f"ip:{ipaddress.ip_network(f'{address}/{prefix}', strict=False)}"
        # In the ASCII form the fetch uses, so a Unicode host and its xn-- spelling are one site, not two
        # (code review portleo4 L1). A host the codec refuses, or one with a label too long to encode cheaply, is
        # never fetched and stays as typed (code review portleo5 L2).
        if not host.isascii() and all(len(label) <= _LABEL_MAX for label in host.split(".")):
            with contextlib.suppress(UnicodeError):
                host = host.encode("idna").decode("ascii")
        labels = host.split(".")
        country_sld = len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in cls.GENERIC_SECOND_LEVEL
        keep = 3 if country_sld or ".".join(labels[-2:]) in cls.MULTI_LABEL_SUFFIXES else 2
        if ".".join(labels[-3:]) in cls.MULTI_LABEL_SUFFIXES:
            keep = 4
        return ".".join(labels[-keep:])

    @classmethod
    def audit_form(cls, raw: str) -> str:
        """What an audit row records of a stored address: its origin and a short hash of the whole
        address. ``redact_secrets`` covers the query only, so a Slack-style webhook
        (``/services/T000/B000/<secret>``) went to the audit table whole, for 400 days (SR2-08). The
        hash still tells two addresses apart, and confirms which one was meant."""
        digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        # The origin is clipped, the hash never: a row clipped to fit still ties to the stored address (code review
        # 43e7fee6 L1). Cut to AUDIT_ORIGIN_MAX code points by whole labels where it can be; the site, the label
        # left of it and an IP literal are never cut, so it can be longer (Leo reviews 94b2b058 N1, 963f75e2 N1).
        return f"{cls._audit_origin(raw)} (sha256:{digest})"

    @classmethod
    def _audit_origin(cls, raw: str) -> str:
        """The origin, cut to AUDIT_ORIGIN_MAX code points at a dot by dropping labels from the left.

        The right end is where the registrable domain is: a long subdomain such as
        docs.aws.amazon.com.<...>.attacker.example must not read as the host it imitates (security review portleo
        LOW-1). The cut is never inside a label, and never inside the site, which is kept whole even when longer:
        a cut inside it showed two owners, such as two github.io accounts, the same (security review portleo2
        LOW-1). The label left of the site is kept too, since site() knows only a short list of shared hosts and,
        for workers.dev or wordpress.com, names the provider rather than the owner (security review portleo3 LOW-2);
        two tenants of a shared host still differ by the hash. An IP literal is never cut."""
        origin = cls.origin(raw)
        if len(origin) <= AUDIT_ORIGIN_MAX:
            return origin
        host = origin.removeprefix("https://")
        site = cls.site(raw)
        labels = host.split(".")
        # site() is in ASCII form and origin() in the readable one, so they are matched by label count.
        site_labels = site.count(".") + 1
        if site.startswith("ip:") or len(labels) <= site_labels:
            return origin
        first = len(labels) - site_labels - 1
        head = "https://\u2026."
        while first > 0 and len(head) + len(".".join(labels[first - 1 :])) <= AUDIT_ORIGIN_MAX:
            first -= 1
        return origin if first == 0 else head + ".".join(labels[first:])

    # The schemes an audit row names; any other is "other", since text before a colon may be a credential's
    # user part (code review ce635929 #4).
    AUDIT_SCHEMES: ClassVar[frozenset[str]] = frozenset(
        {"http", "https", "ftp", "file", "gopher", "ws", "wss", "data", "javascript"}
    )

    @classmethod
    def audit_fields(cls, raw: str) -> dict[str, Any]:
        """The address in its audit form, plus its scheme and port, which carry no secret and show a refused
        probe for what it was (code review 31a99ad4 #5). The API and the seed both write proposal rows with
        this, so the rows read the same whoever wrote them (code review 980617f9 N1)."""
        try:
            parts = urlsplit(raw)
        except ValueError:
            parts = None
        scheme = parts.scheme.lower() if parts else ""
        port: int | str | None = None
        if parts and parts.netloc:
            try:
                port = parts.port
            except ValueError:
                port = "invalid"
        return {
            "address": cls.audit_form(raw),
            "scheme": scheme if scheme in cls.AUDIT_SCHEMES or not scheme else "other",
            "port": port,
        }

    @classmethod
    def origin(cls, raw: str) -> str:
        """``https://<host>`` for ``raw``: all a model is ever told about a stored address.

        A credential can sit in the path as easily as in the query (``/feeds/<token>/rss``,
        ``/services/T000/B000/<secret>``, ``/bot<token>/getUpdates``), and no name-based rule can
        spot it, so neither the path nor the query is shown. A run fetches a source by its id.
        """
        parsed = cls._parsed(raw)
        # Without a trailing dot, as site() and reason() read it, so a long host is cut the same either way
        # (code review portleo3 L1).
        host = (parsed.hostname or "").rstrip(".") if parsed else ""
        if not host:
            return REDACTED
        # A "host" with a backslash or %2F in it is a path, perhaps with a secret, so it is not shown; reason()
        # refuses such an address, and this covers rows written before it did (security review portleo2 MEDIUM-1).
        # An IP literal is shown only without a zone ID, which can hold the same (portleo3 LOW-1).
        if not _host_name_ok(host):
            try:
                ip = ipaddress.ip_address(host)
            except ValueError:
                return REDACTED
            if "%" in host:
                return REDACTED
            # Only an IPv6 literal gets here (a dotted IPv4 is a valid host name), and in brackets, so the origin is
            # a URL that parses (code review portleo4 N2).
            return f"https://[{host}]" if ip.version == 6 else f"https://{host}"
        return f"https://{host}"


class SafeResolver:
    """Resolve a host and refuse if ANY resolved address is internal (DNS-rebinding guard)."""

    def __init__(self, resolver: object | None = None) -> None:
        self._getaddrinfo = getattr(resolver, "getaddrinfo", socket.getaddrinfo)

    def check(self, host: str, port: int = 443) -> list[str]:
        try:
            infos = self._getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except OSError as err:
            raise ValueError(f"cannot resolve {host}") from err
        addresses = sorted({str(info[4][0]) for info in infos})
        if not addresses:
            raise ValueError(f"cannot resolve {host}")
        for addr in addresses:
            if UrlGuard.is_blocked_ip(ipaddress.ip_address(addr.split("%")[0])):
                raise ValueError(f"{host} resolves to a non-public address")
        return addresses
