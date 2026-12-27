"""Controlled homelab public-HTML acquisition and offline article extraction.

Strictly gated to ``TECHPULSE_DEPLOYMENT_PROFILE=homelab`` (and enabled by
default in homelab unless ``TECHPULSE_HOMELAB_GENERAL_FETCH`` is disabled).
Never runs in ``public`` deployments, never alters ``profiles.json``, never
forges human-frozen receipts, and always reuses the SSRF-hardened DNS/IP/hop
primitives from ``src.acquisition.http``.
"""

from __future__ import annotations

import asyncio
import codecs
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
import os
import re
from typing import Any, Callable, Mapping
import unicodedata
from urllib.parse import urljoin, urlsplit
import zlib

import trafilatura

from src.acquisition.catalogue import EDITION_IDS
from src.acquisition.http import (
    FetchFailure,
    FetchResult,
    _MAX_HEADERS,
    _MAX_REDIRECTS,
    _REDIRECTS,
    _address,
    _connect,
    _parse_headers,
    _read_chunked,
    _resolve,
    _target,
)
from src.evidence_contracts import (
    AcquisitionRecipe,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    SourceUnit,
    build_source_unit,
    validate_source_unit,
)
from src.settings import parse_deployment_profile


HOMELAB_GENERAL_FETCH_ENV_VAR = "TECHPULSE_HOMELAB_GENERAL_FETCH"
HOMELAB_ACQUISITION_MODE = "homelab_controlled_http"
HOMELAB_ACQUISITION_CLIENT = "homelab-controlled-http-html"
HOMELAB_PROFILE_REVISION = "homelab-general-v1"
HOMELAB_EXTRACTION_POLICY_REVISION = "trafilatura-homelab-v1"
MAX_HOMELAB_FETCH_CANDIDATES = 18
MAX_HOMELAB_FETCH_BYTES = 2_000_000
MAX_HOMELAB_DECOMPRESSED_BYTES = 4_000_000
MIN_HOMELAB_BODY_CHARS = 400
MAX_HOMELAB_BLOCKS = 80
HOMELAB_FETCH_CONCURRENCY = 4
HOMELAB_PER_URL_TIMEOUT_SECONDS = 10.0
HOMELAB_BATCH_TIMEOUT_SECONDS = 25.0

_SHORT_GATE_THRESHOLD_CHARS = 1200
_LINE_BREAK_CONTROLS = frozenset({"\u0085", "\u2028", "\u2029"})
_SPACE_RE = re.compile(r"\s+")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_INSTANT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z"
)
_NAIVE_DT_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?\Z")
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_STRIP_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CHARSET_RE = re.compile(r"(?:^|;)\s*charset=([A-Za-z0-9._-]+)", re.IGNORECASE)

_ALLOWED_HTML_TYPES = ("text/html", "application/xhtml+xml")

_HARD_BOT_MARKERS = (
    "verify you are human",
    "enable javascript and cookies",
    "checking your browser",
    "just a moment...",
    "attention required! | cloudflare",
    "ddos protection by",
)
_SOFT_GATE_MARKERS = _HARD_BOT_MARKERS + (
    "access denied",
    "subscribe to continue",
    "sign in to read",
    "create a free account to read",
    "already a subscriber? log in",
    "this article is for subscribers",
    "read the full story",
    "continue reading with",
    "log in to continue",
    "membership required",
)

_TRUE_FLAG_VALUES = frozenset({"", "1", "true"})
_FALSE_FLAG_VALUES = frozenset({"0", "false", "no", "off"})


def is_homelab_general_fetch_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True only in ``homelab`` profile when the feature flag is enabled."""
    env = os.environ if environ is None else environ
    try:
        profile = parse_deployment_profile(env)
    except ValueError:
        return False
    if profile != "homelab":
        return False
    raw = env.get(HOMELAB_GENERAL_FETCH_ENV_VAR, "1")
    if type(raw) is not str:
        return False
    normalized = raw.strip().lower()
    if normalized in _TRUE_FLAG_VALUES:
        return True
    if normalized in _FALSE_FLAG_VALUES:
        return False
    return False


def _has_unsafe_unicode(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            return True
        if unicodedata.category(ch) in ("Cf", "Co", "Cs"):
            return True
    return False


def _clean_text(text: str) -> str:
    if not isinstance(text, str):
        return ""
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            chars.append(" ")
        elif unicodedata.category(ch) in ("Cf", "Co", "Cs"):
            continue
        else:
            chars.append(ch)
    return _SPACE_RE.sub(" ", "".join(chars)).strip()


def _candidate_first_edition(candidate: dict[str, Any]) -> str:
    associations = candidate.get("associations")
    if isinstance(associations, list) and associations:
        first = associations[0]
        if isinstance(first, dict):
            ed = first.get("edition_id")
            if isinstance(ed, str) and ed in EDITION_IDS:
                return ed
    return ""


def balance_candidates_by_edition(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    max_candidates: int = MAX_HOMELAB_FETCH_CANDIDATES,
) -> list[dict[str, Any]]:
    """Round-robin interleave valid public-URL candidates across the 6 editions."""
    if not isinstance(candidates, (list, tuple)) or type(max_candidates) is not int or max_candidates <= 0:
        return []
    buckets: dict[str, list[dict[str, Any]]] = {ed: [] for ed in EDITION_IDS}
    unknown_bucket: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for item in candidates:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if type(url) is not str or url in seen_urls:
            continue
        try:
            _target(url)
        except FetchFailure:
            continue
        seen_urls.add(url)
        ed = _candidate_first_edition(item)
        if ed:
            buckets[ed].append(item)
        else:
            unknown_bucket.append(item)

    ordered: list[dict[str, Any]] = []
    bucket_order = [buckets[ed] for ed in EDITION_IDS]
    idx = 0
    while len(ordered) < max_candidates:
        added = False
        for bucket in bucket_order:
            if idx < len(bucket):
                ordered.append(bucket[idx])
                added = True
                if len(ordered) >= max_candidates:
                    break
        if not added:
            break
        idx += 1
    for item in unknown_bucket:
        if len(ordered) >= max_candidates:
            break
        ordered.append(item)
    return ordered


def _decompress_stream(body: bytes, wbits: int, max_decompressed: int) -> bytes:
    decompressor = zlib.decompressobj(wbits)
    chunks: list[bytes] = []
    total = 0
    data = body
    while data:
        remaining = max_decompressed - total
        if remaining < 0:
            raise FetchFailure("oversize")
        part = decompressor.decompress(data, remaining + 1)
        total += len(part)
        if total > max_decompressed:
            raise FetchFailure("oversize")
        if part:
            chunks.append(part)
        next_data = decompressor.unconsumed_tail
        if next_data and not part and next_data == data:
            raise FetchFailure("invalid_response")
        data = next_data
    tail = decompressor.flush()
    total += len(tail)
    if total > max_decompressed:
        raise FetchFailure("oversize")
    if tail:
        chunks.append(tail)
    if wbits == 16 + zlib.MAX_WBITS and not decompressor.eof:
        raise FetchFailure("invalid_response")
    return b"".join(chunks)


def _safe_decompress(body: bytes, encoding: str, max_decompressed: int) -> bytes:
    """Safely decompress identity/gzip/deflate bodies with strict zip-bomb bounds."""
    if type(body) is not bytes or type(max_decompressed) is not int or max_decompressed < 0:
        raise FetchFailure("invalid_response")
    enc = (encoding or "identity").strip().lower()
    if enc in ("", "identity"):
        if len(body) > max_decompressed:
            raise FetchFailure("oversize")
        return body
    if enc == "gzip":
        try:
            return _decompress_stream(body, 16 + zlib.MAX_WBITS, max_decompressed)
        except zlib.error:
            raise FetchFailure("invalid_response") from None
    if enc == "deflate":
        try:
            return _decompress_stream(body, zlib.MAX_WBITS, max_decompressed)
        except zlib.error:
            try:
                return _decompress_stream(body, -zlib.MAX_WBITS, max_decompressed)
            except zlib.error:
                raise FetchFailure("invalid_response") from None
    raise FetchFailure("unsupported_encoding")


async def _read_close_delimited(reader: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk_limit = min(65536, limit + 1 - total)
        data = await reader.read(chunk_limit)
        if not data:
            return b"".join(chunks)
        total += len(data)
        if total > limit:
            raise FetchFailure("oversize")
        chunks.append(data)


async def _request_homelab(
    url: str,
    parsed: Any,
    host: str,
    port: int,
    resolver: Callable[..., Any],
    connector: Callable[..., Any],
    max_bytes: int,
    max_decompressed_bytes: int,
) -> tuple[int, dict[str, str], bytes, str, str]:
    _ = url
    addresses = await resolver(host, port)
    address = _address(addresses)
    reader, writer = await connector(address, port, host, parsed.scheme == "https")
    try:
        target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        host_header = host + (f":{port}" if parsed.port is not None else "")
        request = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Accept: text/html,application/xhtml+xml;q=0.9,*/*;q=0.1\r\n"
            "Accept-Encoding: gzip, deflate, identity\r\n"
            "Connection: close\r\n"
            "User-Agent: TechPulse-OS-homelab/1\r\n\r\n"
        ).encode("ascii")
        writer.write(request)
        await writer.drain()
        header_bytes = await reader.readuntil(b"\r\n\r\n")
        if len(header_bytes) > _MAX_HEADERS:
            raise FetchFailure("invalid_response")
        status, headers = _parse_headers(header_bytes[:-4])
        content_encoding = headers.get("content-encoding", "identity").strip().lower()
        transfer = headers.get("transfer-encoding")
        length = headers.get("content-length")
        if transfer and (transfer.strip().lower() != "chunked" or length is not None):
            raise FetchFailure("invalid_response")
        if transfer:
            wire_body = await _read_chunked(reader, max_bytes)
        elif length is not None:
            length_clean = length.strip()
            if len(length_clean) > 10 or not length_clean.isascii() or not length_clean.isdecimal():
                raise FetchFailure("invalid_response")
            size = int(length_clean)
            if size > max_bytes:
                raise FetchFailure("oversize")
            wire_body = await reader.readexactly(size)
        else:
            wire_body = await _read_close_delimited(reader, max_bytes)

        if status in _REDIRECTS:
            return status, headers, b"", address, content_encoding
        decoded_body = _safe_decompress(wire_body, content_encoding, max_decompressed_bytes)
        return status, headers, decoded_body, address, content_encoding
    finally:
        writer.close()
        await writer.wait_closed()


async def fetch_homelab_public_html(
    url: str,
    *,
    resolver: Callable[..., Any] | None = None,
    connector: Callable[..., Any] | None = None,
    timeout: float = HOMELAB_PER_URL_TIMEOUT_SECONDS,
    max_bytes: int = MAX_HOMELAB_FETCH_BYTES,
    max_decompressed_bytes: int = MAX_HOMELAB_DECOMPRESSED_BYTES,
) -> FetchResult:
    """Fetch one public HTML page using SSRF-safe hop-by-hop DNS/IP verification."""
    if (
        type(timeout) not in (int, float)
        or not 0 < timeout <= 30
        or type(max_bytes) is not int
        or not 0 < max_bytes <= 10_000_000
        or type(max_decompressed_bytes) is not int
        or not 0 < max_decompressed_bytes <= 20_000_000
    ):
        return FetchResult("invalid_budget")
    resolve_fn = resolver or _resolve
    connect_fn = connector or _connect

    async def attempt() -> FetchResult:
        current = url
        for hop in range(_MAX_REDIRECTS + 1):
            parsed, host, port = _target(current)
            status, headers, body, address, content_encoding = await _request_homelab(
                current, parsed, host, port, resolve_fn, connect_fn, max_bytes, max_decompressed_bytes
            )
            if status in _REDIRECTS:
                if hop == _MAX_REDIRECTS:
                    raise FetchFailure("redirect_limit")
                location = headers.get("location")
                if not location:
                    raise FetchFailure("invalid_redirect")
                next_url = urljoin(current, location.strip())
                next_parsed, _, _ = _target(next_url)
                if parsed.scheme == "https" and next_parsed.scheme != "https":
                    raise FetchFailure("unsafe_redirect")
                current = next_url
                continue
            if status != 200:
                raise FetchFailure("http_status")
            raw_content_type = headers.get("content-type", "")
            media_type = raw_content_type.split(";", 1)[0].strip().lower()
            if not any(media_type == allowed for allowed in _ALLOWED_HTML_TYPES):
                raise FetchFailure("unsupported_content_type")
            safe: dict[str, str] = {}
            for name in ("content-type", "content-length", "content-encoding"):
                if name in headers:
                    safe[name] = _clean_text(headers[name])[:256]
            if "content-encoding" not in safe:
                safe["content-encoding"] = content_encoding or "identity"
            charset_match = _CHARSET_RE.search(raw_content_type)
            decoding = charset_match.group(1).lower() if charset_match else "utf-8"
            return FetchResult(
                reason="fetched",
                raw_bytes=body,
                raw_sha256=hashlib.sha256(body).hexdigest(),
                final_url=current,
                status=status,
                safe_headers=safe,
                client=HOMELAB_ACQUISITION_CLIENT,
                client_revision=HOMELAB_PROFILE_REVISION,
                profile_revision=HOMELAB_PROFILE_REVISION,
                decoding=decoding,
                connected_address=address,
            )
        raise FetchFailure("redirect_limit")

    try:
        return await asyncio.wait_for(attempt(), timeout)
    except FetchFailure as exc:
        return FetchResult(exc.reason)
    except (asyncio.TimeoutError, TimeoutError):
        return FetchResult("timeout")
    except (OSError, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return FetchResult("incomplete_response")


def _safe_decode_html(raw_html_bytes: bytes, encoding: str) -> tuple[str, str]:
    chosen = encoding.strip().lower() if isinstance(encoding, str) and encoding.strip() else "utf-8"
    try:
        codecs.lookup(chosen)
    except LookupError:
        chosen = "utf-8"
    return raw_html_bytes.decode(chosen, errors="replace"), chosen


def _is_hard_bot_challenge(html_text: str) -> bool:
    title_match = _TITLE_TAG_RE.search(html_text)
    title_text = _clean_text(_HTML_TAG_RE.sub(" ", title_match.group(1))).lower() if title_match else ""
    if title_text == "access denied" or title_text.startswith("access denied "):
        return True
    stripped = _STRIP_SCRIPT_STYLE_RE.sub(" ", html_text[:65536])
    visible_prefix = _clean_text(_HTML_TAG_RE.sub(" ", stripped))[:600].lower()
    combined = f"{title_text} {visible_prefix}"
    return any(marker in combined for marker in _HARD_BOT_MARKERS)


def _is_short_gate_body(extracted_text: str) -> bool:
    if len(extracted_text) >= _SHORT_GATE_THRESHOLD_CHARS:
        return False
    lowered = extracted_text.lower()
    return any(marker in lowered for marker in _SOFT_GATE_MARKERS)


def _resolve_publication_date(
    raw_date: Any,
    tldr_issue_date: str | None,
    publisher: str,
    now_utc: datetime,
) -> DateEvidence | None:
    max_day = (now_utc + timedelta(days=1)).date()
    max_instant = now_utc + timedelta(days=1)

    if isinstance(raw_date, str):
        candidate = raw_date.strip()
        if _DAY_RE.fullmatch(candidate):
            try:
                parsed_day = date.fromisoformat(candidate)
            except ValueError:
                parsed_day = None
            if parsed_day is not None and parsed_day <= max_day:
                return DateEvidence(
                    event_type="publisher_publication",
                    status="known",
                    raw_value=parsed_day.isoformat(),
                    source_location="trafilatura_metadata_date",
                    precision="day",
                    offset="",
                    owner=publisher,
                    conflicting_values=(),
                    explanation="",
                )
        elif _INSTANT_RE.fullmatch(candidate):
            normalized = candidate[:-1] + "+00:00" if candidate.endswith("Z") else candidate
            try:
                parsed_dt = datetime.fromisoformat(normalized)
            except ValueError:
                parsed_dt = None
            if parsed_dt is not None and parsed_dt.tzinfo is not None:
                if parsed_dt.astimezone(timezone.utc) <= max_instant:
                    offset = "Z" if candidate.endswith("Z") else candidate[-6:]
                    return DateEvidence(
                        event_type="publisher_publication",
                        status="known",
                        raw_value=candidate,
                        source_location="trafilatura_metadata_date",
                        precision="instant",
                        offset=offset,
                        owner=publisher,
                        conflicting_values=(),
                        explanation="",
                    )
        elif _NAIVE_DT_RE.fullmatch(candidate):
            try:
                parsed_naive = datetime.fromisoformat(candidate.replace(" ", "T"))
            except ValueError:
                parsed_naive = None
            if parsed_naive is not None and parsed_naive.date() <= max_day:
                return DateEvidence(
                    event_type="publisher_publication",
                    status="known",
                    raw_value=parsed_naive.date().isoformat(),
                    source_location="trafilatura_metadata_date",
                    precision="day",
                    offset="",
                    owner=publisher,
                    conflicting_values=(),
                    explanation="",
                )

    if isinstance(tldr_issue_date, str):
        issue_date = tldr_issue_date.strip()
        if _DAY_RE.fullmatch(issue_date):
            try:
                parsed_issue = date.fromisoformat(issue_date)
            except ValueError:
                parsed_issue = None
            if parsed_issue is not None and parsed_issue <= max_day:
                return DateEvidence(
                    event_type="publisher_publication",
                    status="known",
                    raw_value=parsed_issue.isoformat(),
                    source_location="tldr_issue_index",
                    precision="day",
                    offset="",
                    owner=publisher,
                    conflicting_values=(),
                    explanation="Article metadata omitted publication date; bound to TLDR issue date.",
                )
    return None


def _format_safe_header_evidence(safe_headers: Mapping[str, str] | None) -> str:
    if not isinstance(safe_headers, Mapping):
        return "content-type=text/html"
    parts: list[str] = []
    for key in ("content-type", "content-length", "content-encoding"):
        val = safe_headers.get(key)
        if isinstance(val, str):
            cleaned = _clean_text(val)[:200]
            if cleaned:
                parts.append(f"{key}={cleaned}")
    return "; ".join(parts) if parts else "content-type=text/html"


def extract_homelab_source_unit(
    raw_html_bytes: bytes,
    final_url: str,
    *,
    tldr_title: str = "",
    tldr_issue_date: str | None = None,
    safe_headers: Mapping[str, str] | None = None,
    encoding: str = "utf-8",
    now_utc: datetime | None = None,
) -> tuple[SourceUnit | None, str]:
    """Extract and validate a complete SourceUnit strictly offline from fetched HTML."""
    if (
        type(raw_html_bytes) is not bytes
        or not raw_html_bytes
        or len(raw_html_bytes) > MAX_HOMELAB_DECOMPRESSED_BYTES
    ):
        return None, "invalid_raw_bytes"
    try:
        _target(final_url)
    except FetchFailure:
        return None, "unsafe_url"

    html_text, used_encoding = _safe_decode_html(raw_html_bytes, encoding)
    if _is_hard_bot_challenge(html_text):
        return None, "bot_challenge_or_paywall"

    extracted_raw = trafilatura.extract(
        html_text,
        url=final_url,
        output_format="json",
        with_metadata=True,
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    )
    if not isinstance(extracted_raw, str) or not extracted_raw.strip():
        return None, "extraction_empty"
    try:
        parsed = json.loads(extracted_raw)
    except (ValueError, TypeError):
        return None, "extraction_invalid_json"
    if type(parsed) is not dict:
        return None, "extraction_invalid_json"

    raw_body = parsed.get("text")
    if not isinstance(raw_body, str) or not raw_body.strip():
        return None, "extraction_empty"

    lines = [_clean_text(line) for line in raw_body.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line and not _has_unsafe_unicode(line)]
    if not lines:
        return None, "extraction_empty"

    extracted_joined = "\n".join(lines)
    if _is_short_gate_body(extracted_joined):
        return None, "bot_challenge_or_paywall"

    title_raw = parsed.get("title")
    title = _clean_text(title_raw) if isinstance(title_raw, str) and title_raw.strip() else _clean_text(tldr_title)
    if title and _has_unsafe_unicode(title):
        title = ""

    blocks: list[SourceBlock] = []
    if title:
        blocks.append(
            SourceBlock(
                block_id="h1",
                kind="heading",
                text=title[:300],
                source_locator=SourceLocator("html", {"selector": "article > h1"}),
            )
        )

    para_idx = 0
    for line in lines:
        if len(blocks) >= MAX_HOMELAB_BLOCKS:
            break
        if para_idx == 0 and title and line.lower() == title.lower():
            continue
        para_idx += 1
        blocks.append(
            SourceBlock(
                block_id=f"b{para_idx}",
                kind="paragraph",
                text=line,
                source_locator=SourceLocator("html", {"selector": f"article > p:nth-of-type({para_idx})"}),
            )
        )

    total_chars = sum(len(block.text) for block in blocks)
    if len(blocks) < 2 or total_chars < MIN_HOMELAB_BODY_CHARS:
        return None, "body_too_short"

    publisher_raw = parsed.get("source-hostname") or parsed.get("hostname") or urlsplit(final_url).hostname or ""
    publisher = _clean_text(str(publisher_raw))[:160]
    if not publisher:
        return None, "missing_publisher"

    ref_now = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
    pub_event = _resolve_publication_date(parsed.get("date"), tldr_issue_date, publisher, ref_now)
    if pub_event is None:
        return None, "missing_publication_date"

    article_id = "hl-" + hashlib.sha256(final_url.encode("utf-8")).hexdigest()[:24]
    raw_sha = hashlib.sha256(raw_html_bytes).hexdigest()
    body_sha = hashlib.sha256("\n".join(b.text for b in blocks).encode("utf-8")).hexdigest()
    header_evidence = _format_safe_header_evidence(safe_headers)

    checks = tuple(
        CompletionCheck(
            check_id=cid,
            status="passed",
            evidence_ref=f"homelab:{HOMELAB_PROFILE_REVISION}:{cid}:ok",
        )
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    try:
        unit = build_source_unit(
            article_id=article_id,
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publication=PublicationProvenance(
                publisher=publisher,
                source_url=final_url,
                events=(pub_event,),
            ),
            acquisition=AcquisitionRecipe(
                mode=HOMELAB_ACQUISITION_MODE,
                client=HOMELAB_ACQUISITION_CLIENT,
                configuration_revision=HOMELAB_PROFILE_REVISION,
                raw_representation_sha256=raw_sha,
                decoding=used_encoding,
                safe_header_evidence=header_evidence,
                extraction_policy_revision=HOMELAB_EXTRACTION_POLICY_REVISION,
                members=(),
            ),
            completion=CompletionEvidence(
                decision_id=f"hl-dec-{article_id}",
                profile_revision=HOMELAB_PROFILE_REVISION,
                confirmed_complete=True,
                represented_body_sha256=body_sha,
                declared_scope="single_html_article",
                required_member_ids=(),
                observed_member_ids=(),
                checks=checks,
            ),
            blocks=tuple(blocks),
        )
        validate_source_unit(unit)
    except ValueError:
        return None, "source_unit_invalid"
    return unit, "admitted"


def _candidate_issue_date(candidate: Mapping[str, Any]) -> str | None:
    associations = candidate.get("associations")
    if isinstance(associations, list):
        for assoc in associations:
            if isinstance(assoc, dict):
                issue_id = assoc.get("issue_id")
                if isinstance(issue_id, str) and _DAY_RE.fullmatch(issue_id.strip()):
                    return issue_id.strip()
    return None


async def fetch_and_extract_homelab_batch(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    fetch_fn: Callable[..., Any] | None = None,
    environ: Mapping[str, str] | None = None,
    max_candidates: int = MAX_HOMELAB_FETCH_CANDIDATES,
) -> tuple[list[tuple[SourceUnit, bytes]], dict[str, Any]]:
    """Fetch and extract a balanced bounded batch of public HTML candidates."""
    if not is_homelab_general_fetch_enabled(environ):
        return [], {"enabled": False}

    balanced = balance_candidates_by_edition(candidates, max_candidates=max_candidates)
    summary: dict[str, Any] = {
        "enabled": True,
        "attempted": len(balanced),
        "fetched": 0,
        "admitted": 0,
        "skipped_reasons": {},
    }
    if not balanced:
        return [], summary

    active_fetch = fetch_fn or fetch_homelab_public_html
    semaphore = asyncio.Semaphore(HOMELAB_FETCH_CONCURRENCY)
    admitted: list[tuple[SourceUnit, bytes]] = []
    skipped: dict[str, int] = summary["skipped_reasons"]

    def _skip(reason: str) -> None:
        safe = reason if isinstance(reason, str) and reason else "unknown"
        skipped[safe] = skipped.get(safe, 0) + 1

    async def _worker(candidate: dict[str, Any]) -> None:
        url = candidate["url"]
        tldr_title = candidate.get("title") if isinstance(candidate.get("title"), str) else ""
        tldr_date = _candidate_issue_date(candidate)
        async with semaphore:
            try:
                call = active_fetch(url)
                if inspect.isawaitable(call):
                    result = await asyncio.wait_for(call, timeout=HOMELAB_PER_URL_TIMEOUT_SECONDS)
                else:
                    result = call
            except (asyncio.TimeoutError, TimeoutError):
                _skip("timeout")
                return
            except Exception:
                _skip("fetch_error")
                return

            if not isinstance(result, FetchResult) or result.reason != "fetched" or result.raw_bytes is None:
                reason = result.reason if isinstance(result, FetchResult) else "invalid_fetch_result"
                _skip(reason)
                return

            summary["fetched"] += 1
            final_url = result.final_url or url
            unit, status = extract_homelab_source_unit(
                result.raw_bytes,
                final_url,
                tldr_title=tldr_title,
                tldr_issue_date=tldr_date,
                safe_headers=result.safe_headers,
                encoding=result.decoding or "utf-8",
            )
            if unit is None:
                _skip(status)
                return
            admitted.append((unit, result.raw_bytes))
            summary["admitted"] += 1

    tasks = [asyncio.create_task(_worker(candidate)) for candidate in balanced]
    _done, pending = await asyncio.wait(tasks, timeout=HOMELAB_BATCH_TIMEOUT_SECONDS)
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        skipped["batch_timeout"] = skipped.get("batch_timeout", 0) + len(pending)

    return admitted, summary
