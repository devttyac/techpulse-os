"""TP07/TP08 boundaries: bounded TLDR pilot discovery; controlled fetch is explicit.

Bounded live TLDR pilot discovery (``ai`` and ``infosec``) is enabled by
default via ``TECHPULSE_TLDR_DISCOVERY=pilot`` (set ``disabled`` to fail
closed). Discovery returns ``discovery_only`` candidates and never supplies
an article corpus to the legacy synthesis pipeline. Publisher-body
acquisition and admission remain governed by TP08–TP11/TP35.
"""

from dataclasses import dataclass
import hashlib
from urllib.parse import urlsplit

from src.acquisition.tldr import discover_live
from src.acquisition.http import fetch_publisher
from src.acquisition.discussion import inspect_discussion_unit
from src.acquisition.html import HtmlExtractionResult, extract_html
from src.acquisition.pdf import extract_pdf
from src.acquisition.pdf_validation import inspect_paper_structure
from src.acquisition.repository import inspect_repository_unit
from src.acquisition.transcript import inspect_transcript_unit
from src.acquisition.readiness import _load_registry
from src.acquisition.publication import (PublicationAssessment, assess_discussion_publication,
                                         assess_pdf_publication, assess_publication,
                                         assess_repository_publication,
                                         assess_transcript_publication, unavailable)
from src.acquisition.types import prepare_complete_unit
from src.content_availability import DOMAIN_ORDER, LEGACY_SOURCE_NAMES
from src.provenance import discovery_record

# Retained legacy tests and records may still refer to this name. It has no
# active feed entries and cannot launch an old source or fallback request.
DOMAIN_FEEDS = {domain: [{"name": name} for name in names]
                for domain, names in LEGACY_SOURCE_NAMES.items()}


async def fetch_candidate(url, profile_id, **transport_options):
    """Expose guarded acquisition without attaching it to publication.

    TP09–TP11 must validate, type and admit fetched bytes before any source
    can appear in a product corpus. The shipped profile registry is empty.
    """
    return await fetch_publisher(url, profile_id, **transport_options)


@dataclass(frozen=True)
class FetchExtractionCandidate:
    reason: str
    fetch: object | None = None
    extraction: object | None = None

    @property
    def blocks(self):
        return self.extraction.blocks if self.extraction is not None else ()


async def fetch_and_extract_candidate(url, profile_id, **transport_options):
    """Return an unadmitted candidate from fixed profile rules only.

    The shipped registry is empty. This path never attaches its output to
    ingest_all_domains, SourceUnit storage or a published episode.
    """
    fetched = await fetch_candidate(url, profile_id, **transport_options)
    if fetched.reason != "fetched":
        return FetchExtractionCandidate(fetched.reason, fetched)
    if (type(fetched.raw_bytes) is not bytes or not fetched.raw_bytes
            or hashlib.sha256(fetched.raw_bytes).hexdigest() != fetched.raw_sha256
            or type(fetched.final_url) is not str
            or type(fetched.safe_headers) is not dict):
        return FetchExtractionCandidate("invalid_fetch", fetched)
    registry = _load_registry()
    try:
        host = urlsplit(fetched.final_url).hostname
    except ValueError:
        host = None
    matches = [] if registry is None else [record["profile"] for record in registry["profiles"]
            if type(record) is dict and type(record.get("profile")) is dict
            and record["profile"].get("profile_id") == profile_id
            and record["profile"].get("publisher_host") == host
            and record["profile"].get("revision") == fetched.profile_revision
            and type(record["profile"].get("connector")) is dict
            and record["profile"]["connector"].get("id") == fetched.client
            and record["profile"]["connector"].get("revision") == fetched.client_revision]
    if len(matches) != 1:
        return FetchExtractionCandidate("unreviewed_rules", fetched)
    profile = matches[0]
    content_type = fetched.safe_headers.get("content-type", "").lower()
    if profile.get("source_kind") == "research_paper":
        rules = profile.get("pdf_rules")
        if (content_type.split(";", 1)[0].strip() != "application/pdf"
                or type(rules) is not dict
                or rules.get("revision") != profile.get("structural_rule_revision")):
            return FetchExtractionCandidate("unreviewed_rules", fetched)
        parsed = extract_pdf(fetched.raw_bytes, expected_pages=rules.get("expected_pages"))
        checked = inspect_paper_structure(parsed, rules)
        return FetchExtractionCandidate("validated" if checked.reason == "complete"
                                        else checked.reason, fetched, checked)
    if profile.get("source_kind") == "repository":
        rules = profile.get("repository_rules")
        if (content_type.split(";", 1)[0].strip() != "application/json"
                or type(rules) is not dict
                or rules.get("revision") != profile.get("structural_rule_revision")):
            return FetchExtractionCandidate("unreviewed_rules", fetched)
        checked = inspect_repository_unit(fetched.raw_bytes, rules)
        return FetchExtractionCandidate("validated" if checked.reason == "complete"
                                        else checked.reason, fetched, checked)
    if profile.get("source_kind") == "discussion":
        rules = profile.get("discussion_rules")
        if (content_type.split(";", 1)[0].strip() != "application/json"
                or type(rules) is not dict
                or rules.get("revision") != profile.get("structural_rule_revision")):
            return FetchExtractionCandidate("unreviewed_rules", fetched)
        checked = inspect_discussion_unit(fetched.raw_bytes, rules)
        return FetchExtractionCandidate("validated" if checked.reason == "complete"
                                        else checked.reason, fetched, checked)
    if profile.get("source_kind") == "publisher_transcript":
        rules = profile.get("transcript_rules")
        if (content_type.split(";", 1)[0].strip() != "application/json"
                or type(rules) is not dict
                or rules.get("revision") != profile.get("structural_rule_revision")):
            return FetchExtractionCandidate("unreviewed_rules", fetched)
        checked = inspect_transcript_unit(fetched.raw_bytes, rules)
        return FetchExtractionCandidate("validated" if checked.reason == "complete"
                                        else checked.reason, fetched, checked)
    if (not content_type.startswith("text/html")
            or type(profile.get("html_rules")) is not dict
            or profile["html_rules"].get("revision")
               != profile.get("structural_rule_revision")):
        return FetchExtractionCandidate("unreviewed_rules", fetched)
    extracted = extract_html(fetched.raw_bytes, fetched.final_url, profile["html_rules"])
    return FetchExtractionCandidate(extracted.reason, fetched, extracted)


@dataclass(frozen=True)
class FetchPublicationCandidate:
    """Same-byte extraction and date evidence, still outside source admission."""

    reason: str
    fetch: object | None
    extraction: object | None
    publication: PublicationAssessment


@dataclass(frozen=True)
class StoredCandidateResult:
    admitted: bool
    reason: str
    version_id: str | None = None


def admit_assessed_candidate(candidate, profile_id, article_id, window, zone_rules,
                             evidence_store):
    """Store only a TP11 complete unit; report denial without a partial save."""
    prepared = prepare_complete_unit(candidate, profile_id, article_id,
                                     window, zone_rules)
    if not prepared.ready:
        return StoredCandidateResult(False, prepared.reason)
    try:
        evidence_store.save(prepared.unit, prepared.raw_representation,
                            prepared.members)
    except (ValueError, TypeError, AttributeError):
        return StoredCandidateResult(False, "store_admission_denied")
    return StoredCandidateResult(True, prepared.reason, prepared.unit.version_id)


async def fetch_and_assess_candidate(url, profile_id, window, zone_rules,
                                     **transport_options):
    """Resolve date only after TP09 validated the exact TP08 response bytes.

    The profile comes from the fixed shipped registry, not caller supplied
    rules. This result never enters ingest_all_domains or evidence storage.
    """
    extracted = await fetch_and_extract_candidate(url, profile_id,
                                                   **transport_options)
    if extracted.reason != "validated":
        return FetchPublicationCandidate(extracted.reason, extracted.fetch,
                                         extracted.extraction,
                                         unavailable(extracted.reason, source_url=url))
    fetched = extracted.fetch
    registry = _load_registry()
    try:
        host = urlsplit(fetched.final_url).hostname
    except (ValueError, TypeError):
        host = None
    matches = [] if registry is None else [record["profile"] for record in registry["profiles"]
        if type(record) is dict and type(record.get("profile")) is dict
        and record["profile"].get("profile_id") == profile_id
        and record["profile"].get("publisher_host") == host
        and record["profile"].get("revision") == fetched.profile_revision
        and type(record["profile"].get("connector")) is dict
        and type(record["profile"].get("date_rules")) is dict
        and record["profile"]["connector"].get("id") == fetched.client
        and record["profile"]["connector"].get("revision") == fetched.client_revision
        and type(record["profile"].get("date_rule_revision")) is str
        and bool(record["profile"]["date_rule_revision"])
        and record["profile"]["date_rule_revision"]
            == record["profile"]["date_rules"].get("revision")
        and (record["profile"].get("source_kind") == "research_paper"
             and type(record["profile"].get("pdf_rules")) is dict
             and record["profile"]["date_rules"].get("expected_pages")
                 == record["profile"]["pdf_rules"].get("expected_pages")
             or record["profile"].get("source_kind") == "repository"
             and type(record["profile"].get("repository_rules")) is dict
             and record["profile"]["date_rules"].get("repository")
                 == record["profile"]["repository_rules"].get("repository")
             or record["profile"].get("source_kind") == "discussion"
             and type(record["profile"].get("discussion_rules")) is dict
             and record["profile"]["date_rules"].get("thread_id")
                 == record["profile"]["discussion_rules"].get("thread_id")
             or record["profile"].get("source_kind") == "publisher_transcript"
             and type(record["profile"].get("transcript_rules")) is dict
             and record["profile"]["date_rules"].get("media_id")
                 == record["profile"]["transcript_rules"].get("media_id")
             or record["profile"].get("source_kind") not in {"research_paper", "repository", "discussion", "publisher_transcript"}
             and type(record["profile"].get("html_rules")) is dict
             and record["profile"]["date_rules"].get("article_xpath")
                 == record["profile"]["html_rules"].get("article_xpath"))]
    if len(matches) != 1:
        publication = unavailable("unreviewed_rules", source_url=fetched.final_url)
    else:
        profile = matches[0]
        if profile.get("source_kind") == "research_paper":
            parsed = extract_pdf(fetched.raw_bytes,
                                 expected_pages=profile["pdf_rules"]["expected_pages"])
            publication = assess_pdf_publication(parsed, fetched.final_url,
                profile["date_rules"], window, zone_rules)
        elif profile.get("source_kind") == "repository":
            publication = assess_repository_publication(fetched.raw_bytes,
                fetched.final_url, profile["date_rules"], window, zone_rules)
        elif profile.get("source_kind") == "discussion":
            publication = assess_discussion_publication(fetched.raw_bytes,
                fetched.final_url, profile["date_rules"], window, zone_rules)
        elif profile.get("source_kind") == "publisher_transcript":
            publication = assess_transcript_publication(fetched.raw_bytes,
                fetched.final_url, profile["date_rules"], window, zone_rules)
        else:
            publication = assess_publication(fetched.raw_bytes, fetched.final_url,
                profile["date_rules"], window, zone_rules,
                source_kind=profile.get("source_kind", "publisher_article"))
    return FetchPublicationCandidate(extracted.reason, fetched,
                                     extracted.extraction, publication)


async def ingest_all_domains(*, diagnostics=None, discovery_client=None):
    """Run bounded TLDR discovery; preserve transient candidates in memory while keeping discovery record URL-free."""
    result = await discover_live(client=discovery_client)
    if diagnostics is not None:
        diagnostics.clear()
        record = discovery_record(result)
        diagnostics["discovery"] = record
        raw_candidates = result.get("candidates") if isinstance(result, dict) else None
        if isinstance(raw_candidates, list):
            diagnostics["_transient_candidates"] = list(raw_candidates)
        diagnostics["per_domain"] = {domain: 0 for domain in DOMAIN_ORDER}
        diagnostics["feeds_failed"] = 0
        diagnostics["links_rejected"] = sum(
            row.get("rejected", 0) for row in record.get("editions", [])
        )
    return {domain: [] for domain in DOMAIN_ORDER}
