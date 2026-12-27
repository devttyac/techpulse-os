"""TP07 discovery: offline fixture parser and bounded live TLDR adapter.

Live discovery fetches approved TLDR issue indexes (``ai``/``infosec`` pilot
by default via ``TECHPULSE_TLDR_DISCOVERY=pilot``; set ``all`` to explicitly
opt in to all 6 editions or ``disabled`` to fail closed) and returns
``discovery_only`` candidates. It never fetches publisher articles or bypasses
TP08–TP11 SourceUnit admission.
"""

import ipaddress
import os
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from lxml import etree as lxml_etree, html as lxml_html

from src.acquisition.catalogue import CATALOGUE_REVISION, EDITION_IDS, edition

PILOT_EDITION_IDS = ("ai", "infosec")
MAX_URL_LENGTH = 2048
MAX_LINKS_PER_ISSUE = 500
MAX_ISSUE_BYTES = 512 * 1024
MAX_TITLE_LENGTH = 300
MAX_FULL_TEXT_SCAN = 8192
TLDR_TIMEOUT_SECONDS = 15.0
TLDR_USER_AGENT = "TechPulse-OS/2.0 (+https://github.com/devttyac/techpulse-os)"

SPONSOR_PLACEMENTS = frozenset({"sponsor", "sponsored", "advertisement", "advertorial", "paid"})
_DATE_ISSUE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_NUMERIC_LABEL_RE = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)\Z")
_SPACE_RE = re.compile(r"\s+")
_UTM_PARAMS = frozenset({"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"})
_SPONSOR_HOSTS = frozenset({"advertise.tldr.tech"})
_SPONSOR_MARKERS = ("(sponsor)", "(sponsored)", "(tldr survey)")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_LINE_BREAK_CONTROLS = frozenset({"\u0085", "\u2028", "\u2029"})
_DISABLED_REASON = "tldr_interface_and_discovery_use_unverified"


def _public_url(value):
    if not isinstance(value, str) or not value or len(value) > MAX_URL_LENGTH:
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "https") or not host or
                parsed.username is not None or parsed.password is not None or
                "@" in parsed.netloc):
            return False
        norm_host = host.rstrip(".").lower()
        if not norm_host:
            return False
        if (norm_host in ("localhost", "localhost.localdomain") or
                norm_host.endswith((".localhost", ".local", ".internal"))):
            return False
        if parsed.port is not None and not (1 <= parsed.port <= 65535):
            return False
        try:
            address = ipaddress.ip_address(norm_host)
        except ValueError:
            labels = norm_host.split(".")
            if all(_NUMERIC_LABEL_RE.fullmatch(label) for label in labels):
                return False
            return "." in norm_host and not any(ch.isspace() for ch in norm_host)
        return address.is_global
    except ValueError:
        return False


def _issue_ok(value, selected):
    if not isinstance(value, dict) or value.get("edition_id") != selected:
        return False
    issue_id = value.get("issue_id")
    issue_url = value.get("issue_url")
    if not isinstance(issue_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", issue_id):
        return False
    if not _public_url(issue_url):
        return False
    parts = urlsplit(issue_url)
    if (parts.scheme != "https" or parts.hostname != "tldr.tech" or
            parts.port is not None or parts.query or parts.fragment):
        return False
    if parts.path == f"/{selected}/issues/{issue_id}":
        return True
    return bool(_DATE_ISSUE_RE.fullmatch(issue_id) and parts.path == f"/{selected}/{issue_id}")


def _empty_result(status):
    return {"schema_version": 1, "catalogue_revision": CATALOGUE_REVISION,
            "status": status, "candidates": [], "editions": []}


def _empty_edition_row(selected, outcome):
    return {"edition_id": selected, "name": edition(selected)["name"],
            "outcome": outcome, "issue_id": None, "issue_url": None,
            "received": 0, "rejected": 0, "sponsor_excluded": 0,
            "placement_unresolved": 0, "candidates": 0}


def _disabled_result():
    result = _empty_result("disabled")
    result["reason"] = _DISABLED_REASON
    result["editions"] = [_empty_edition_row(selected, "disabled") for selected in EDITION_IDS]
    return result


def _strip_utm_params(url: str) -> str:
    """Decode literal ``&amp;`` in the query only and strip UTM tracking parameters."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    query = parts.query.replace("&amp;", "&")
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
            if k.lower() not in _UTM_PARAMS]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def _clean_text(value: str) -> str:
    chars = []
    for ch in (value or ""):
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            chars.append(" ")
        elif unicodedata.category(ch) == "Cf":
            continue
        else:
            chars.append(ch)
    return _SPACE_RE.sub(" ", "".join(chars)).strip()


def _is_sponsor_article(href: str, title: str, full_text: str) -> bool:
    title_l = title.lower()
    full_l = full_text.lower()
    if any(marker in title_l or marker in full_l for marker in _SPONSOR_MARKERS):
        return True
    try:
        host = (urlsplit(href).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return host in _SPONSOR_HOSTS or any(host.endswith("." + sponsor_host) for sponsor_host in _SPONSOR_HOSTS)


def parse_tldr_issue_html(html_bytes: bytes, edition_id: str, issue_id: str, issue_url: str) -> dict:
    """Parse a bounded TLDR issue HTML page into a normalized link dict."""
    edition(edition_id)
    if not isinstance(html_bytes, bytes) or not html_bytes.strip() or len(html_bytes) > MAX_ISSUE_BYTES:
        raise ValueError("Issue HTML bytes are invalid or exceed size limit")
    issue = {"edition_id": edition_id, "issue_id": issue_id, "issue_url": issue_url}
    if not _issue_ok(issue, edition_id):
        raise ValueError("Issue identity is invalid")
    root = lxml_html.fromstring(
        html_bytes,
        parser=lxml_html.HTMLParser(encoding="utf-8", no_network=True, recover=True, huge_tree=False),
    )
    links = []
    for article in root.xpath(".//article[not(ancestor::article)]")[:MAX_LINKS_PER_ISSUE]:
        anchors = article.xpath(".//a[@href]")
        if not anchors:
            continue
        anchor = anchors[0]
        raw_href = (anchor.get("href") or "").strip()
        h3_nodes = article.xpath(".//h3")
        raw_title = "".join(h3_nodes[0].itertext()) if h3_nodes else "".join(anchor.itertext())
        title = _clean_text(raw_title)[:MAX_TITLE_LENGTH]
        full_text = _clean_text("".join(article.itertext())[:MAX_FULL_TEXT_SCAN])
        if _is_sponsor_article(raw_href, title, full_text):
            links.append({"url": raw_href, "title": title, "placement": "sponsor"})
        else:
            normalized_url = _strip_utm_params(raw_href)
            links.append({"url": normalized_url, "title": title, "placement": "editorial"})
    return {"edition_id": edition_id, "issue_id": issue_id, "issue_url": issue_url, "links": links}


def _process_issue_links(item, issue, selected, seen, candidates):
    """Apply shared link validation, sponsor exclusion, and deduplication."""
    item["issue_id"] = issue["issue_id"]
    item["issue_url"] = issue["issue_url"]
    for raw in issue["links"]:
        item["received"] += 1
        placement = raw.get("placement") if isinstance(raw, dict) else None
        placement = placement.strip().lower() if isinstance(placement, str) else None
        if placement in SPONSOR_PLACEMENTS:
            item["sponsor_excluded"] += 1
            item["rejected"] += 1
            continue
        if placement != "editorial":
            item["placement_unresolved"] += 1
            item["rejected"] += 1
            continue
        url, title = raw.get("url"), raw.get("title")
        if not _public_url(url) or not isinstance(title, str) or not title.strip():
            item["rejected"] += 1
            continue
        association = {"edition_id": selected, "issue_id": issue["issue_id"],
                       "issue_url": issue["issue_url"]}
        if url in seen:
            if association in seen[url]["associations"]:
                continue
            seen[url]["associations"].append(association)
        else:
            candidate = {"url": url, "title": title.strip(), "evidence_status": "discovery_only",
                         "sponsor": False, "catalogue_revision": CATALOGUE_REVISION,
                         "associations": [association]}
            seen[url] = candidate
            candidates.append(candidate)
        item["candidates"] += 1
    if item["placement_unresolved"]:
        item["outcome"] = "candidate_partial" if item["candidates"] else "placement_unresolved"
    else:
        item["outcome"] = "candidate" if item["candidates"] else "valid_empty"


def discover_from_fixtures(fixtures):
    """Parse normalized synthetic issues; this is not an adopted live TLDR adapter."""
    if not isinstance(fixtures, dict):
        raise ValueError("Fixture map is invalid")
    for selected in fixtures:
        edition(selected)
    result = _empty_result("fixture_only")
    seen = {}
    for selected in EDITION_IDS:
        item = _empty_edition_row(selected, "not_checked")
        result["editions"].append(item)
        if selected not in fixtures:
            continue
        issue = fixtures[selected]
        if not _issue_ok(issue, selected) or not isinstance(issue.get("links"), list) or len(issue["links"]) > MAX_LINKS_PER_ISSUE:
            item["outcome"] = "parse_error"
            continue
        _process_issue_links(item, issue, selected, seen, result["candidates"])
    if all(item["outcome"] == "parse_error" for item in result["editions"]):
        result["status"] = "failed"
    elif any(item["outcome"] in ("parse_error", "not_checked", "candidate_partial", "placement_unresolved") for item in result["editions"]):
        result["status"] = "partial"
    return result


def _resolve_active_editions(enabled_editions):
    if enabled_editions is not None:
        selected = tuple(enabled_editions)
        for item in selected:
            edition(item)
        return selected
    mode = os.environ.get("TECHPULSE_TLDR_DISCOVERY", "pilot").strip().lower()
    if mode == "all":
        return EDITION_IDS
    if mode == "pilot":
        return PILOT_EDITION_IDS
    # "disabled" or any unrecognized value fails closed.
    return ()


def _validated_redirect_issue(selected: str, latest_url: str, response) -> tuple[str, str] | None:
    if response.status_code not in _REDIRECT_STATUSES:
        return None
    location = response.headers.get("location")
    if not isinstance(location, str) or not location.strip():
        return None
    issue_url = urljoin(latest_url, location.strip())
    if not _public_url(issue_url):
        return None
    parts = urlsplit(issue_url)
    if (parts.scheme != "https" or parts.hostname != "tldr.tech" or
            parts.port is not None or parts.query or parts.fragment):
        return None
    match = re.fullmatch(rf"/{re.escape(selected)}/(\d{{4}}-\d{{2}}-\d{{2}})\Z", parts.path)
    if not match:
        return None
    return match.group(1), issue_url


def _valid_html_headers(page) -> bool:
    if page.status_code != 200:
        return False
    content_type = (page.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "text/html":
        return False
    content_length = (page.headers.get("content-length") or "").strip()
    if content_length.isascii() and content_length.isdecimal() and int(content_length) > MAX_ISSUE_BYTES:
        return False
    return True


def _valid_html_response(page) -> bool:
    if not _valid_html_headers(page):
        return False
    body = page.content
    return isinstance(body, bytes) and 0 < len(body) <= MAX_ISSUE_BYTES


async def _resolve_latest_redirect(http_client, selected: str, latest_url: str) -> tuple[str, str] | None:
    if hasattr(http_client, "stream"):
        async with http_client.stream("GET", latest_url) as resp:
            return _validated_redirect_issue(selected, latest_url, resp)
    resp = await http_client.get(latest_url)
    return _validated_redirect_issue(selected, latest_url, resp)


async def _fetch_bounded_html(http_client, issue_url: str) -> bytes | None:
    if hasattr(http_client, "stream"):
        async with http_client.stream("GET", issue_url) as page:
            if not _valid_html_headers(page):
                return None
            chunks = []
            total = 0
            async for chunk in page.aiter_bytes():
                total += len(chunk)
                if total > MAX_ISSUE_BYTES:
                    return None
                chunks.append(chunk)
            body = b"".join(chunks)
            return body if body.strip() else None
    page = await http_client.get(issue_url)
    if not _valid_html_response(page):
        return None
    return page.content


async def discover_live(*, client=None, enabled_editions=None):
    """Fetch latest TLDR issue HTML for active editions with strict host/size bounds."""
    from src.provenance import expected_discovery_status

    active = _resolve_active_editions(enabled_editions)
    if not active:
        return _disabled_result()

    active_set = set(active)
    result = _empty_result("partial")
    seen = {}

    async def _run(http_client):
        for selected in EDITION_IDS:
            if selected not in active_set:
                result["editions"].append(_empty_edition_row(selected, "disabled"))
                continue
            item = _empty_edition_row(selected, "parse_error")
            result["editions"].append(item)
            try:
                latest_url = f"https://tldr.tech/api/latest/{selected}"
                resolved = await _resolve_latest_redirect(http_client, selected, latest_url)
                if resolved is None:
                    continue
                issue_id, issue_url = resolved
                body = await _fetch_bounded_html(http_client, issue_url)
                if body is None:
                    continue
                issue = parse_tldr_issue_html(body, selected, issue_id, issue_url)
                _process_issue_links(item, issue, selected, seen, result["candidates"])
            except (httpx.HTTPError, OSError, TimeoutError, ValueError, lxml_etree.LxmlError):
                # Keep parse_error with zero counts and no issue identity for this edition only.
                item.update(_empty_edition_row(selected, "parse_error"))

    if client is None:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=TLDR_TIMEOUT_SECONDS,
            headers={"User-Agent": TLDR_USER_AGENT, "Accept": "text/html"},
        ) as http_client:
            await _run(http_client)
    else:
        await _run(client)

    result["status"] = expected_discovery_status(result["editions"])
    return result
