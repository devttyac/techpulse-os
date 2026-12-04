"""Unadmitted, profile-bound publisher-date assessment for a frozen run.

This module does not grant source rights, completeness or admission. It only
interprets source-owned date evidence from the bytes already fetched by TP08.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import re
from urllib.parse import urlsplit

from lxml import etree, html

from src.evidence_contracts import DateEvidence, PublicationProvenance
from src.run_coordinator import FrozenWindow, ZoneRules, capture_zone_rules


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z")
_OFFSETLESS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\Z")
_EVENTS = frozenset({"publisher_publication", "original_media_release",
                     "transcript_publication", "retrieval", "revision", "modification"})
_SEMANTICS = {("data-event", event): event for event in _EVENTS}
_SEMANTICS.update({
    ("property", "article:published_time"): "publisher_publication",
    ("property", "article:modified_time"): "modification",
    ("itemprop", "datePublished"): "publisher_publication",
    ("itemprop", "dateModified"): "modification",
})


@dataclass(frozen=True)
class DateObservation:
    event_type: str
    raw_value: str
    source_location: str
    owner: str
    precision: str
    offset: str
    local_date: date | None
    utc_instant: datetime | None
    explanation: str
    source_date: date | None = None
    publisher_timezone: str = ""
    timezone_owner: str = ""
    timezone_source_location: str = ""
    timezone_rule_sha256: str = ""


@dataclass(frozen=True)
class PublicationAssessment:
    eligible: bool
    reason: str
    provenance: PublicationProvenance
    observations: tuple[DateObservation, ...] = ()
    local_date: date | None = None
    utc_instant: datetime | None = None


def unavailable(reason, publisher="", source_url=""):
    """Return a bounded non-admission result when upstream evidence is absent."""
    return PublicationAssessment(False, reason, PublicationProvenance(
        publisher, source_url, ()))


def _parse(raw, zone):
    if _DAY.fullmatch(raw):
        try:
            return "day", "", date.fromisoformat(raw), None, ""
        except ValueError:
            pass
    if _INSTANT.fullmatch(raw):
        try:
            instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if instant.utcoffset() is not None:
                utc = instant.astimezone(timezone.utc)
                return "instant", raw[-1] if raw.endswith("Z") else raw[-6:], \
                    utc.astimezone(zone).date(), utc, ""
        except ValueError:
            pass
    return "unknown", "", None, None, ("offsetless_clock" if _OFFSETLESS.fullmatch(raw)
                                         else "unsupported_date")


def _declared_instant(raw, zone_id, run_zone):
    """Resolve a publisher-declared IANA zone only when the wall time is unique."""
    if not _OFFSETLESS.fullmatch(raw):
        return None
    try:
        nominal = datetime.fromisoformat(raw)
        publisher_rules = capture_zone_rules(zone_id)
        publisher_zone = publisher_rules.zone()
    except (ValueError, TypeError):
        return None
    candidates = []
    for fold in (0, 1):
        local = nominal.replace(tzinfo=publisher_zone, fold=fold)
        instant = local.astimezone(timezone.utc)
        if (instant.astimezone(publisher_zone).replace(tzinfo=None) == nominal
                and instant not in candidates):
            candidates.append(instant)
    if len(candidates) != 1:
        return None
    instant = candidates[0]
    offset = nominal.replace(tzinfo=publisher_zone).utcoffset()
    seconds = int(offset.total_seconds())
    sign = "+" if seconds >= 0 else "-"
    seconds = abs(seconds)
    offset_text = f"{sign}{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"
    return offset_text, instant.astimezone(run_zone).date(), instant, publisher_rules.sha256


def _event(e_type, observations, publisher):
    owned = [item for item in observations if item.event_type == e_type
             and item.owner == publisher]
    known = [item for item in owned if item.precision != "unknown"]
    unknown_clocks = [item for item in owned if item.explanation == "offsetless_clock"]
    if not known:
        return DateEvidence(e_type, "unknown", "", "", "unknown", "", publisher,
                            (), "no_supported_source_owned_date")
    instants = {item.utc_instant for item in known if item.utc_instant is not None}
    day_items = [item for item in known if item.precision == "day"]
    instant_items = [item for item in known if item.utc_instant is not None]
    stated_days = {item.source_date for item in day_items}
    day_instant_disagreement = False
    for day_item in day_items:
        for instant_item in instant_items:
            comparison_day = instant_item.source_date
            if day_item.timezone_rule_sha256:
                try:
                    day_rules = capture_zone_rules(day_item.publisher_timezone)
                    if day_rules.sha256 != day_item.timezone_rule_sha256:
                        raise ValueError("publisher timezone rules changed")
                    comparison_day = instant_item.utc_instant.astimezone(day_rules.zone()).date()
                except ValueError:
                    day_instant_disagreement = True
                    continue
            if day_item.source_date != comparison_day:
                day_instant_disagreement = True
    clock_days = set()
    for item in unknown_clocks:
        try:
            clock_days.add(date.fromisoformat(item.raw_value[:10]))
        except ValueError:
            pass
    if (len(instants) > 1 or len(stated_days) > 1 or day_instant_disagreement
            or (clock_days and stated_days and not clock_days <= stated_days)):
        values = tuple(dict.fromkeys(item.raw_value for item in known + unknown_clocks))
        return DateEvidence(e_type, "conflict", "", "", "unknown", "", publisher,
                            values, "source_owned_publication_disagreement")
    # A supported exact instant dominates a matching day. An offsetless clock
    # never becomes an instant and cannot outrank a separately stated day.
    selected = next((item for item in known if item.utc_instant is not None), known[0])
    if unknown_clocks and selected.utc_instant is None:
        selected = next(item for item in known if item.precision == "day")
    return DateEvidence(e_type, "known", selected.raw_value, selected.source_location,
                        selected.precision, selected.offset, publisher, (), "")


def assess_publication(raw_bytes, source_url, date_rules, window, zone_rules,
                       *, source_kind="publisher_article"):
    """Compare only source-owned events under fixed, versioned profile rules.

    A profile's article XPath identifies the same document whose body TP09
    selected. Relative date XPath cannot select an unrelated page card.
    """
    publisher = date_rules.get("publisher", "") if type(date_rules) is dict else ""
    empty = lambda reason: unavailable(reason, publisher, source_url)
    if (type(raw_bytes) is not bytes or not raw_bytes or type(source_url) is not str
            or type(date_rules) is not dict or type(date_rules.get("revision")) is not str
            or not date_rules["revision"] or type(publisher) is not str or not publisher
            or source_kind not in ("publisher_article", "publisher_transcript",
                                   "technical_documentation", "research_paper", "repository", "discussion")):
        return empty("unreviewed_rules")
    try:
        host = urlsplit(source_url).hostname
    except ValueError:
        host = None
    if host != publisher:
        return empty("unowned_source")
    if (not isinstance(window, FrozenWindow) or not isinstance(zone_rules, ZoneRules)
            or window.timezone_id != zone_rules.zone_id
            or window.rule_sha256 != zone_rules.sha256
            or window.upper_utc.tzinfo is None):
        return empty("invalid_window")
    try:
        zone = zone_rules.zone()
    except ValueError:
        return empty("invalid_window")
    article_xpath = date_rules.get("article_xpath")
    header_xpath = date_rules.get("header_xpath")
    fields = date_rules.get("fields")
    if (not isinstance(article_xpath, str) or not article_xpath.startswith("//article")
            or not isinstance(header_xpath, str) or not header_xpath.startswith(".//")
            or type(fields) is not list or not fields):
        return empty("unreviewed_rules")
    for field in fields:
        if (type(field) is not dict or type(field.get("event_type")) is not str
                or field["event_type"] not in _EVENTS
                or type(field.get("semantic_attribute")) is not str
                or type(field.get("semantic_value")) is not str
                or _SEMANTICS.get((field["semantic_attribute"],
                                   field["semantic_value"])) != field["event_type"]
                or field.get("scope") not in ("article_header", "head")
                or field.get("value_attribute") not in ("datetime", "content")
                or not isinstance(field.get("xpath"), str)
                or not field["xpath"].startswith(".//")
                or (field["scope"] == "article_header" and
                    (not isinstance(field.get("owner_attribute"), str)
                     or not field["owner_attribute"].startswith("data-")
                     or field.get("timezone_attribute", "data-timezone")
                        != "data-timezone"
                     or field.get("timezone_owner_attribute", "data-timezone-owner")
                        != "data-timezone-owner"))):
            return empty("unreviewed_rules")
    try:
        document = html.fromstring(raw_bytes, parser=html.HTMLParser(
            no_network=True, recover=True, huge_tree=False))
        articles = document.xpath(article_xpath)
        if (len(articles) != 1 or not isinstance(articles[0], etree._Element)
                or articles[0].tag != "article"):
            return empty("unowned_source")
        headers = articles[0].xpath(header_xpath)
        if (any(field["scope"] == "article_header" for field in fields)
                and (len(headers) != 1 or not isinstance(headers[0], etree._Element)
                     or headers[0].tag != "header"
                     or articles[0] not in headers[0].iterancestors())):
            return empty("unreviewed_rules")
        heads = document.xpath("/html/head")
    except (etree.LxmlError, ValueError, TypeError, OverflowError):
        return empty("invalid_source")
    observations = []
    seen_locations = set()
    for field in fields:
        scope = field["scope"]
        if scope == "head":
            if len(heads) != 1:
                return empty("unowned_source")
            canonical = heads[0].xpath(".//link[@rel='canonical']/@href")
            if canonical != [source_url]:
                return empty("unowned_source")
            container = heads[0]
            expected_tag = "meta"
        else:
            container = headers[0]
            expected_tag = "time"
        try:
            nodes = container.xpath(field["xpath"])
        except (etree.LxmlError, ValueError, TypeError, OverflowError):
            return empty("unreviewed_rules")
        for node in nodes:
            if (not isinstance(node, etree._Element) or node.tag != expected_tag
                    or container not in node.iterancestors()):
                return empty("unreviewed_rules")
            if node.get(field["semantic_attribute"]) != field["semantic_value"]:
                return empty("unreviewed_rules")
            location = document.getroottree().getpath(node)
            if location in seen_locations:
                return empty("unreviewed_rules")
            seen_locations.add(location)
            value_attr = field["value_attribute"]
            raw = node.get(value_attr, "").strip()
            owner = (node.get(field["owner_attribute"], "") if scope == "article_header"
                     else publisher)
            precision, offset, local_day, utc, explanation = _parse(raw, zone)
            source_day = (date.fromisoformat(raw[:10]) if precision != "unknown"
                          else None)
            declared_zone = ""
            timezone_owner = ""
            declared_location = ""
            declared_rule_sha = ""
            if scope == "article_header":
                declared_zone = node.get("data-timezone", "")
                timezone_owner = (node.get("data-timezone-owner", "")
                                  if declared_zone else "")
                declared_location = (f"{location}/@data-timezone" if declared_zone else "")
                if (declared_zone and owner == publisher
                        and timezone_owner == publisher):
                    if precision == "unknown" and explanation == "offsetless_clock":
                        resolved = _declared_instant(raw, declared_zone, zone)
                        if resolved is not None:
                            offset, local_day, utc, declared_rule_sha = resolved
                            precision, explanation = "instant", ""
                            source_day = date.fromisoformat(raw[:10])
                    elif precision in ("day", "instant"):
                        try:
                            publisher_rules = capture_zone_rules(declared_zone)
                            publisher_zone = publisher_rules.zone()
                        except ValueError:
                            pass
                        else:
                            declared_rule_sha = publisher_rules.sha256
                            if utc is not None:
                                source_day = utc.astimezone(publisher_zone).date()
                    if declared_rule_sha:
                        location = f"{location}/@{value_attr};{declared_location}"
            source_location = (location if declared_rule_sha else f"{location}/@{value_attr}")
            observations.append(DateObservation(field["event_type"], raw,
                source_location, owner, precision, offset, local_day, utc,
                explanation, source_day, declared_zone, timezone_owner,
                declared_location,
                declared_rule_sha))
    required = ("original_media_release" if source_kind == "publisher_transcript"
                else "publisher_publication")
    event_types = list(dict.fromkeys([required] + [item.event_type for item in observations]))
    events = tuple(_event(name, observations, publisher) for name in event_types)
    provenance = PublicationProvenance(publisher, source_url, events)
    selected = events[0]
    if selected.status == "unknown":
        return PublicationAssessment(False, "unknown_publication", provenance,
                                     tuple(observations))
    if selected.status == "conflict":
        return PublicationAssessment(False, "conflicting_publication", provenance,
                                     tuple(observations))
    selected_observation = next((item for item in observations
        if item.event_type == selected.event_type and item.owner == publisher
        and item.raw_value == selected.raw_value
        and item.source_location == selected.source_location), None)
    local_day = selected_observation.local_date if selected_observation else None
    utc = selected_observation.utc_instant if selected_observation else None
    if local_day is None:
        return PublicationAssessment(False, "unknown_publication", provenance,
                                     tuple(observations))
    if local_day < window.lower_date or local_day > window.local_date:
        reason = "future_publication" if local_day > window.local_date else "outside_window"
    elif utc is not None and utc > window.upper_utc:
        reason = "future_publication"
    elif utc is not None and utc < window.lower_utc:
        reason = "outside_window"
    else:
        reason = "eligible"
    return PublicationAssessment(reason == "eligible", reason, provenance,
                                 tuple(observations), local_day, utc)


def assess_pdf_publication(parsed, source_url, date_rules, window, zone_rules):
    """Use printed, publisher-owned first-page date; never PDF file metadata."""
    publisher = date_rules.get("publisher", "") if type(date_rules) is dict else ""
    empty = lambda reason: unavailable(reason, publisher, source_url)
    if (type(date_rules) is not dict
            or set(date_rules) != {"revision", "publisher", "expected_pages",
                                   "publisher_line", "publication_prefix"}
            or any(type(date_rules[k]) is not str or not date_rules[k].strip()
                   for k in ("revision", "publisher", "publisher_line", "publication_prefix"))
            or type(date_rules["expected_pages"]) is not int):
        return empty("unreviewed_rules")
    try:
        host = urlsplit(source_url).hostname
    except (TypeError, ValueError):
        host = None
    if host != publisher:
        return empty("unowned_source")
    if (not isinstance(window, FrozenWindow) or not isinstance(zone_rules, ZoneRules)
            or window.timezone_id != zone_rules.zone_id
            or window.rule_sha256 != zone_rules.sha256
            or window.upper_utc.tzinfo is None):
        return empty("invalid_window")
    try:
        zone = zone_rules.zone()
    except ValueError:
        return empty("invalid_window")
    if (getattr(parsed, "reason", None) != "complete"
            or len(parsed.pages) != date_rules["expected_pages"]):
        return empty("incomplete_paper")
    lines = [line.strip() for line in parsed.pages[0].text.splitlines() if line.strip()]
    if (len(lines) < 3 or lines[0] != date_rules["publisher_line"]
            or not lines[2].startswith(date_rules["publication_prefix"])):
        return empty("unowned_source")
    raw = lines[2][len(date_rules["publication_prefix"]):].strip()
    precision, offset, local_day, utc, explanation = _parse(raw, zone)
    observation = DateObservation("publisher_publication", raw, "pdf:page:1:line:3",
        publisher, precision, offset, local_day, utc, explanation,
        date.fromisoformat(raw[:10]) if precision != "unknown" else None)
    event = _event("publisher_publication", (observation,), publisher)
    provenance = PublicationProvenance(publisher, source_url, (event,))
    if event.status != "known" or local_day is None:
        return PublicationAssessment(False, "unknown_publication", provenance, (observation,))
    if local_day < window.lower_date or local_day > window.local_date:
        reason = "future_publication" if local_day > window.local_date else "outside_window"
    elif utc is not None and utc > window.upper_utc:
        reason = "future_publication"
    elif utc is not None and utc < window.lower_utc:
        reason = "outside_window"
    else:
        reason = "eligible"
    return PublicationAssessment(reason == "eligible", reason, provenance,
                                 (observation,), local_day, utc)


def assess_repository_publication(raw_representation, source_url, date_rules,
                                  window, zone_rules):
    """Use declared file-owned publication date; never Git commit/update timestamps."""
    publisher = date_rules.get("publisher", "") if type(date_rules) is dict else ""
    empty = lambda reason: unavailable(reason, publisher, source_url)
    if (type(date_rules) is not dict
            or set(date_rules) != {"revision", "publisher", "repository",
                                   "primary_path", "publication_prefix"}
            or any(type(date_rules[k]) is not str or not date_rules[k].strip()
                   for k in ("revision", "publisher", "repository",
                             "primary_path", "publication_prefix"))):
        return empty("unreviewed_rules")
    try:
        host = urlsplit(source_url).hostname
    except (TypeError, ValueError):
        host = None
    if host != publisher:
        return empty("unowned_source")
    if (not isinstance(window, FrozenWindow) or not isinstance(zone_rules, ZoneRules)
            or window.timezone_id != zone_rules.zone_id
            or window.rule_sha256 != zone_rules.sha256
            or window.upper_utc.tzinfo is None):
        return empty("invalid_window")
    try:
        zone = zone_rules.zone()
        payload = json.loads(raw_representation.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return empty("invalid_repository_payload")
    if (type(payload) is not dict
            or payload.get("repository") != date_rules["repository"]
            or type(payload.get("resolved_commit")) is not str
            or len(payload["resolved_commit"]) != 40
            or type(payload.get("files")) is not list):
        return empty("unowned_source")
    commit = payload["resolved_commit"]
    primary_path = date_rules["primary_path"]
    prefix = date_rules["publication_prefix"]
    entry = next((f for f in payload["files"]
                  if type(f) is dict and f.get("path") == primary_path
                  and type(f.get("content")) is str), None)
    if entry is None:
        return empty("incomplete_repository_unit")
    observations = []
    for line_no, line in enumerate(entry["content"].splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(prefix):
            raw = stripped[len(prefix):].strip()
            precision, offset, local_day, utc, explanation = _parse(raw, zone)
            observations.append(DateObservation(
                "publisher_publication", raw,
                f"repository:{commit}:{primary_path}:line:{line_no}",
                publisher, precision, offset, local_day, utc, explanation,
                date.fromisoformat(raw[:10]) if precision != "unknown" else None))
    if not observations:
        provenance = PublicationProvenance(publisher, source_url, (DateEvidence(
            "publisher_publication", "unknown", "", "", "unknown", "", publisher, (),
            "no publisher-owned publication date in repository unit; commit timestamps are not substitutes"),))
        return PublicationAssessment(False, "unknown_publication", provenance, ())
    event = _event("publisher_publication", tuple(observations), publisher)
    provenance = PublicationProvenance(publisher, source_url, (event,))
    if event.status == "conflict":
        return PublicationAssessment(False, "conflicting_publication", provenance, tuple(observations))
    if event.status != "known":
        return PublicationAssessment(False, "unknown_publication", provenance, tuple(observations))
    selected = next(item for item in observations
                    if item.raw_value == event.raw_value and item.source_location == event.source_location)
    local_day, utc = selected.local_date, selected.utc_instant
    if local_day is None:
        return PublicationAssessment(False, "unknown_publication", provenance, tuple(observations))
    if local_day < window.lower_date or local_day > window.local_date:
        reason = "future_publication" if local_day > window.local_date else "outside_window"
    elif utc is not None and utc > window.upper_utc:
        reason = "future_publication"
    elif utc is not None and utc < window.lower_utc:
        reason = "outside_window"
    else:
        reason = "eligible"
    return PublicationAssessment(reason == "eligible", reason, provenance,
                                 tuple(observations), local_day, utc)


def assess_discussion_publication(raw_representation, source_url, date_rules,
                                  window, zone_rules):
    """Use root post publication date; never thread updatedAt as a blind substitute."""
    publisher = date_rules.get("publisher", "") if type(date_rules) is dict else ""
    empty = lambda reason: unavailable(reason, publisher, source_url)
    if (type(date_rules) is not dict
            or set(date_rules) != {"revision", "publisher", "community", "thread_id"}
            or any(type(date_rules[k]) is not str or not date_rules[k].strip()
                   for k in ("revision", "publisher", "community", "thread_id"))):
        return empty("unreviewed_rules")
    try:
        host = urlsplit(source_url).hostname
    except (TypeError, ValueError):
        host = None
    if host != publisher:
        return empty("unowned_source")
    if (not isinstance(window, FrozenWindow) or not isinstance(zone_rules, ZoneRules)
            or window.timezone_id != zone_rules.zone_id
            or window.rule_sha256 != zone_rules.sha256
            or window.upper_utc.tzinfo is None):
        return empty("invalid_window")
    try:
        zone = zone_rules.zone()
        payload = json.loads(raw_representation.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return empty("invalid_discussion_payload")
    if (type(payload) is not dict
            or payload.get("community") != date_rules["community"]
            or payload.get("thread_id") != date_rules["thread_id"]
            or type(payload.get("pages")) is not list or not payload["pages"]
            or type(payload["pages"][0]) is not dict
            or type(payload["pages"][0].get("entries")) is not list
            or not payload["pages"][0]["entries"]):
        return empty("incomplete_thread_membership")
    root = payload["pages"][0]["entries"][0]
    if type(root) is not dict or root.get("role") != "root" or type(root.get("member_id")) is not str:
        return empty("missing_or_duplicate_root")
    raw = root.get("published_at")
    if type(raw) is not str or not raw.strip():
        provenance = PublicationProvenance(publisher, source_url, (DateEvidence(
            "publisher_publication", "unknown", "", "", "unknown", "", publisher, (),
            "root post published_at is absent; thread updatedAt is not a publication substitute"),))
        return PublicationAssessment(False, "unknown_publication", provenance, ())
    raw = raw.strip()
    precision, offset, local_day, utc, explanation = _parse(raw, zone)
    loc = f"discussion:{date_rules['community']}:{date_rules['thread_id']}:root:{root['member_id']}:published_at"
    observation = DateObservation("publisher_publication", raw, loc, publisher,
        precision, offset, local_day, utc, explanation,
        date.fromisoformat(raw[:10]) if precision != "unknown" else None)
    event = _event("publisher_publication", (observation,), publisher)
    provenance = PublicationProvenance(publisher, source_url, (event,))
    if event.status != "known" or local_day is None:
        return PublicationAssessment(False, "unknown_publication", provenance, (observation,))
    if local_day < window.lower_date or local_day > window.local_date:
        reason = "future_publication" if local_day > window.local_date else "outside_window"
    elif utc is not None and utc > window.upper_utc:
        reason = "future_publication"
    elif utc is not None and utc < window.lower_utc:
        reason = "outside_window"
    else:
        reason = "eligible"
    return PublicationAssessment(reason == "eligible", reason, provenance,
                                 (observation,), local_day, utc)


def assess_transcript_publication(raw_representation, source_url, date_rules,
                                  window, zone_rules):
    """Use underlying media original_media_release; retain transcript/revision dates separately."""
    publisher = date_rules.get("publisher", "") if type(date_rules) is dict else ""
    empty = lambda reason: unavailable(reason, publisher, source_url)
    if (type(date_rules) is not dict
            or set(date_rules) != {"revision", "publisher", "media_id", "media_version"}
            or any(type(date_rules[k]) is not str or not date_rules[k].strip() or "\x00" in date_rules[k]
                   for k in ("revision", "publisher", "media_id", "media_version"))):
        return empty("unreviewed_rules")
    try:
        host = urlsplit(source_url).hostname
    except (TypeError, ValueError):
        host = None
    if host != publisher:
        return empty("unowned_source")
    if (not isinstance(window, FrozenWindow) or not isinstance(zone_rules, ZoneRules)
            or window.timezone_id != zone_rules.zone_id
            or window.rule_sha256 != zone_rules.sha256
            or window.upper_utc.tzinfo is None):
        return empty("invalid_window")
    try:
        zone = zone_rules.zone()
        payload = json.loads(raw_representation.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return empty("invalid_transcript_payload")
    if (type(payload) is not dict
            or payload.get("publisher") != date_rules["publisher"]
            or payload.get("media_id") != date_rules["media_id"]
            or payload.get("media_version") != date_rules["media_version"]):
        return empty("wrong_media_identity")

    media_ref = f"transcript:{date_rules['media_id']}@{date_rules['media_version']}"
    secondary_obs = []
    secondary_events = []
    for field_name, event_type in (
        ("transcript_publication", "transcript_publication"),
        ("transcript_revision", "revision"),
        ("transcript_retrieval", "retrieval"),
    ):
        val = payload.get(field_name)
        if type(val) is str and val.strip() and "\x00" not in val:
            raw_v = val.strip()
            prec, off, lday, uinst, expl = _parse(raw_v, zone)
            obs = DateObservation(
                event_type, raw_v, f"{media_ref}:{field_name}", publisher,
                prec, off, lday, uinst, expl,
                date.fromisoformat(raw_v[:10]) if prec != "unknown" else None)
            secondary_obs.append(obs)
            secondary_events.append(_event(event_type, (obs,), publisher))

    release_candidates = payload.get("conflicting_media_releases")
    if type(release_candidates) is list and len(release_candidates) >= 2:
        cleaned = tuple(v.strip() for v in release_candidates
                        if type(v) is str and v.strip() and "\x00" not in v)
        if len(cleaned) >= 2:
            conflict_event = DateEvidence(
                "original_media_release", "conflict", "", "", "unknown", "",
                publisher, cleaned,
                "conflicting publisher claims for original_media_release; excluded without substitution")
            provenance = PublicationProvenance(publisher, source_url,
                                               (conflict_event, *secondary_events))
            return PublicationAssessment(False, "conflicting_publication", provenance,
                                         tuple(secondary_obs))

    raw_release = payload.get("original_media_release")
    if type(raw_release) is not str or not raw_release.strip() or "\x00" in raw_release:
        unknown_event = DateEvidence(
            "original_media_release", "unknown", "", "", "unknown", "", publisher, (),
            "original_media_release absent; recording, event, and transcript dates are not substitutes")
        provenance = PublicationProvenance(publisher, source_url,
                                           (unknown_event, *secondary_events))
        return PublicationAssessment(False, "unknown_publication", provenance,
                                     tuple(secondary_obs))

    raw_release = raw_release.strip()
    precision, offset, local_day, utc, explanation = _parse(raw_release, zone)
    rel_obs = DateObservation(
        "original_media_release", raw_release, f"{media_ref}:original_media_release",
        publisher, precision, offset, local_day, utc, explanation,
        date.fromisoformat(raw_release[:10]) if precision != "unknown" else None)
    rel_event = _event("original_media_release", (rel_obs,), publisher)
    provenance = PublicationProvenance(publisher, source_url,
                                       (rel_event, *secondary_events))
    all_obs = (rel_obs, *secondary_obs)
    if rel_event.status != "known" or local_day is None:
        return PublicationAssessment(False, "unknown_publication", provenance, all_obs)
    if local_day < window.lower_date or local_day > window.local_date:
        reason = "future_publication" if local_day > window.local_date else "outside_window"
    elif utc is not None and utc > window.upper_utc:
        reason = "future_publication"
    elif utc is not None and utc < window.lower_utc:
        reason = "outside_window"
    else:
        reason = "eligible"
    return PublicationAssessment(reason == "eligible", reason, provenance,
                                 all_obs, local_day, utc)
