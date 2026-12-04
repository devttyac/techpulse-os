"""TP11/TP35 typed complete-source handoff for reviewed HTML/PDF profiles.

The returned unit is a candidate until EvidenceStore.save repeats admission.
No source profile ships enabled; research papers use a separate PDF path.
"""

from dataclasses import dataclass
import hashlib
import json
from urllib.parse import urlsplit

from src.acquisition import readiness
from src.acquisition.discussion import (_valid_rules as _valid_discussion_rules,
                                        inspect_discussion_unit)
from src.acquisition.html import extract_html
from src.acquisition.pdf import extract_pdf
from src.acquisition.pdf_validation import inspect_paper_structure
from src.acquisition.publication import (assess_discussion_publication,
                                         assess_pdf_publication,
                                         assess_publication,
                                         assess_repository_publication,
                                         assess_transcript_publication)
from src.acquisition.repository import (_valid_rules as _valid_repository_rules,
                                        inspect_repository_unit)
from src.acquisition.transcript import (_valid_rules as _valid_transcript_rules,
                                        inspect_transcript_unit)
from src.evidence_contracts import (AcquisitionRecipe, CompletionCheck,
                                    CompletionEvidence, SourceUnit, build_source_unit)


_HTML_KINDS = frozenset({"publisher_article"})


@dataclass(frozen=True)
class CompleteUnitResult:
    ready: bool
    reason: str
    unit: SourceUnit | None = None
    raw_representation: bytes | None = None
    members: tuple[bytes, ...] = ()


def _unready(reason):
    return CompleteUnitResult(False, reason)


def prepare_complete_unit(candidate, profile_id, article_id, window, zone_rules):
    """Recheck actual bytes, rules, rights, structure and date before persistence."""
    if candidate is None or candidate.reason != "validated":
        return _unready(getattr(candidate, "reason", "invalid_candidate"))
    fetched = candidate.fetch
    extracted = candidate.extraction
    if (fetched is None or extracted is None or fetched.reason != "fetched"
            or fetched.status != 200
            or type(fetched.raw_bytes) is not bytes or not fetched.raw_bytes
            or hashlib.sha256(fetched.raw_bytes).hexdigest() != fetched.raw_sha256
            or type(fetched.final_url) is not str or type(fetched.safe_headers) is not dict
            or type(fetched.decoding) is not str or not fetched.decoding
            or not set(fetched.safe_headers) <= {"content-type", "content-length"}
            or any(type(value) is not str or len(value) > 16384
                   for value in fetched.safe_headers.values())
            or candidate.publication is None or not candidate.publication.eligible):
        return _unready("incomplete_candidate")
    try:
        host = urlsplit(fetched.final_url).hostname
    except ValueError:
        return _unready("invalid_source_url")
    registry = readiness._load_registry()
    if registry is None:
        return _unready("registry_unavailable")
    matching = [record for record in registry["profiles"]
                if type(record) is dict and type(record.get("profile")) is dict
                and record["profile"].get("profile_id") == profile_id
                and record["profile"].get("publisher_host") == host
                and record["profile"].get("revision") == fetched.profile_revision]
    if len(matching) != 1:
        return _unready("unregistered_profile")
    record = matching[0]
    profile = record["profile"]
    if profile.get("source_kind") == "technical_documentation":
        # One HTML article cannot establish a documentation page set. A
        # separately reviewed HTML page-set/context validator is required.
        return _unready("page_set_validator_unavailable")
    if profile.get("source_kind") == "research_paper":
        return _prepare_pdf(candidate, profile, record, article_id, window, zone_rules)
    if profile.get("source_kind") == "repository":
        return _prepare_repository(candidate, profile, record, article_id, window, zone_rules)
    if profile.get("source_kind") == "discussion":
        return _prepare_discussion(candidate, profile, record, article_id, window, zone_rules)
    if profile.get("source_kind") == "publisher_transcript":
        return _prepare_transcript(candidate, profile, record, article_id, window, zone_rules)
    if profile.get("source_kind") not in _HTML_KINDS:
        return _unready("unsupported_source_kind")
    if not fetched.safe_headers.get("content-type", "").lower().startswith("text/html"):
        return _unready("incomplete_candidate")
    fixture = readiness.assess_profile_fixture(profile, record.get("current_binding"),
                                               record.get("fixture_observation"))
    if not fixture.fixture_policy_passed:
        return _unready(fixture.reason)
    if (not readiness._text_matches(record.get("rights_document"),
                                    profile["rights"]["evidence_sha256"])
            or not readiness._raw_fixture_matches(record, profile)
            or not readiness._text_matches(record.get("fixture_body_text"),
                                           profile["completeness"]["body_sha256"])):
        return _unready("bound_evidence_mismatch")
    connector = profile["connector"]
    if (connector["id"] != "controlled-http-html" or fetched.client != connector["id"]
            or fetched.client_revision != connector["revision"]
            or type(profile.get("html_rules")) is not dict
            or profile["html_rules"].get("revision") != profile["structural_rule_revision"]
            or type(profile.get("date_rules")) is not dict
            or profile.get("date_rule_revision") != profile["date_rules"].get("revision")
            or profile["date_rules"].get("article_xpath")
               != profile["html_rules"].get("article_xpath")):
        return _unready("unreviewed_rules")
    checked = extract_html(fetched.raw_bytes, fetched.final_url, profile["html_rules"])
    if checked.reason != "validated" or checked.blocks != extracted.blocks:
        return _unready("wrong_body")
    publication = assess_publication(fetched.raw_bytes, fetched.final_url,
                                     profile["date_rules"], window, zone_rules,
                                     source_kind=profile["source_kind"])
    if not publication.eligible or publication != candidate.publication:
        return _unready(publication.reason if not publication.eligible else "date_mismatch")
    raw_sha = hashlib.sha256(fetched.raw_bytes).hexdigest()
    body_sha = hashlib.sha256("\n".join(block.text for block in checked.blocks).encode()).hexdigest()
    header_evidence = json.dumps(fetched.safe_headers, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False)
    acquisition = AcquisitionRecipe("controlled_http", fetched.client,
        fetched.client_revision, raw_sha, fetched.decoding,
        header_evidence, connector["extraction_policy_revision"], ())
    checks = tuple(CompletionCheck(check, "passed", checked.source_structure_ref)
                   for check in ("identity", "body_boundary", "continuation", "structure"))
    completion = CompletionEvidence("tp11-html-structural-v1", profile["revision"], True,
        body_sha, profile["completeness"]["unit_scope"], (), (), checks)
    try:
        unit = build_source_unit(article_id, profile["source_kind"],
            profile["completeness"]["unit_scope"], publication.provenance,
            acquisition, completion, checked.blocks)
    except (ValueError, TypeError, AttributeError):
        return _unready("invalid_complete_unit")
    admission = readiness.admit_source_unit(unit, fetched.raw_bytes, ())
    if not admission.admitted or admission.version_id != unit.version_id:
        return _unready(admission.reason)
    return CompleteUnitResult(True, admission.reason, unit, fetched.raw_bytes)


def _prepare_pdf(candidate, profile, record, article_id, window, zone_rules):
    fetched = candidate.fetch
    connector = profile.get("connector")
    rules = profile.get("pdf_rules")
    date_rules = profile.get("date_rules")
    if (type(connector) is not dict or connector.get("id") != "controlled-http-pdf"
            or fetched.client != connector["id"]
            or fetched.client_revision != connector.get("revision")
            or fetched.safe_headers.get("content-type", "").lower().split(";", 1)[0].strip()
               != "application/pdf"
            or type(rules) is not dict
            or rules.get("revision") != profile.get("structural_rule_revision")
            or type(date_rules) is not dict
            or date_rules.get("revision") != profile.get("date_rule_revision")
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("expected_pages") != rules.get("expected_pages")
            or date_rules.get("publisher_line") != rules.get("publisher_line")
            or date_rules.get("publication_prefix") != rules.get("publication_prefix")):
        return _unready("unreviewed_rules")
    fixture = readiness.assess_profile_fixture(profile, record.get("current_binding"),
                                               record.get("fixture_observation"))
    if not fixture.fixture_policy_passed:
        return _unready(fixture.reason)
    if (not readiness._text_matches(record.get("rights_document"),
                                    profile["rights"]["evidence_sha256"])
            or not readiness._raw_fixture_matches(record, profile)
            or not readiness._text_matches(record.get("fixture_body_text"),
                                           profile["completeness"]["body_sha256"])):
        return _unready("bound_evidence_mismatch")
    parsed = extract_pdf(fetched.raw_bytes, expected_pages=rules.get("expected_pages"))
    checked = inspect_paper_structure(parsed, rules)
    if checked.reason != "complete" or checked != candidate.extraction:
        return _unready(checked.reason if checked.reason != "complete" else "wrong_body")
    publication = assess_pdf_publication(parsed, fetched.final_url, date_rules,
                                         window, zone_rules)
    if not publication.eligible or publication != candidate.publication:
        return _unready(publication.reason if not publication.eligible else "date_mismatch")
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    header_evidence = json.dumps(fetched.safe_headers, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False)
    acquisition = AcquisitionRecipe("controlled_http", fetched.client,
        fetched.client_revision, hashlib.sha256(fetched.raw_bytes).hexdigest(),
        "binary", header_evidence, connector["extraction_policy_revision"],
        checked.page_members)
    checks = tuple(CompletionCheck(check, "passed", checked.source_structure_ref)
                   for check in ("identity", "all_pages", "structure", "visual_meaning"))
    completion = CompletionEvidence("tp35-pdf-structural-v1", profile["revision"], True,
        hashlib.sha256(body).hexdigest(), profile["completeness"]["unit_scope"],
        tuple(member.member_id for member in checked.page_members),
        tuple(member.member_id for member in checked.page_members), checks)
    try:
        unit = build_source_unit(article_id, "research_paper",
            profile["completeness"]["unit_scope"], publication.provenance,
            acquisition, completion, checked.blocks)
    except (ValueError, TypeError, AttributeError):
        return _unready("invalid_complete_unit")
    admission = readiness.admit_source_unit(unit, fetched.raw_bytes,
                                           checked.member_bytes)
    if not admission.admitted or admission.version_id != unit.version_id:
        return _unready(admission.reason)
    return CompleteUnitResult(True, admission.reason, unit, fetched.raw_bytes,
                              checked.member_bytes)


def _prepare_repository(candidate, profile, record, article_id, window, zone_rules):
    fetched = candidate.fetch
    connector = profile.get("connector")
    rules = profile.get("repository_rules")
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(connector) is not dict or connector.get("id") != "controlled-http-repository"
            or fetched.client != connector["id"]
            or fetched.client_revision != connector.get("revision")
            or fetched.safe_headers.get("content-type", "").lower().split(";", 1)[0].strip()
               != "application/json"
            or not _valid_repository_rules(rules)
            or rules["revision"] != profile.get("structural_rule_revision")
            or type(date_rules) is not dict
            or type(date_rule_rev) is not str or not date_rule_rev.strip()
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("repository") != rules["repository"]
            or date_rules.get("primary_path") != rules["required_paths"][0]
            or date_rules.get("publication_prefix") != rules["publication_prefix"]):
        return _unready("unreviewed_rules")
    fixture = readiness.assess_profile_fixture(profile, record.get("current_binding"),
                                               record.get("fixture_observation"))
    if not fixture.fixture_policy_passed:
        return _unready(fixture.reason)
    if (not readiness._text_matches(record.get("rights_document"),
                                    profile["rights"]["evidence_sha256"])
            or not readiness._raw_fixture_matches(record, profile)
            or not readiness._text_matches(record.get("fixture_body_text"),
                                           profile["completeness"]["body_sha256"])):
        return _unready("bound_evidence_mismatch")
    checked = inspect_repository_unit(fetched.raw_bytes, rules)
    if checked.reason != "complete" or checked != candidate.extraction:
        return _unready(checked.reason if checked.reason != "complete" else "wrong_body")
    publication = assess_repository_publication(
        fetched.raw_bytes, fetched.final_url, date_rules, window, zone_rules)
    if not publication.eligible or publication != candidate.publication:
        return _unready(publication.reason if not publication.eligible else "date_mismatch")
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    header_evidence = json.dumps(fetched.safe_headers, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False)
    acquisition = AcquisitionRecipe("controlled_http", fetched.client,
        fetched.client_revision, hashlib.sha256(fetched.raw_bytes).hexdigest(),
        "utf-8", header_evidence, connector["extraction_policy_revision"],
        checked.file_members)
    checks = tuple(CompletionCheck(check, "passed", checked.source_structure_ref)
                   for check in ("identity", "resolved_revision", "file_scope", "structure"))
    completion = CompletionEvidence("tp36-repository-structural-v1", profile["revision"], True,
        hashlib.sha256(body).hexdigest(), profile["completeness"]["unit_scope"],
        tuple(member.member_id for member in checked.file_members),
        tuple(member.member_id for member in checked.file_members), checks)
    try:
        unit = build_source_unit(article_id, "repository",
            profile["completeness"]["unit_scope"], publication.provenance,
            acquisition, completion, checked.blocks)
    except (ValueError, TypeError, AttributeError):
        return _unready("invalid_complete_unit")
    admission = readiness.admit_source_unit(unit, fetched.raw_bytes,
                                           checked.member_bytes)
    if not admission.admitted or admission.version_id != unit.version_id:
        return _unready(admission.reason)
    return CompleteUnitResult(True, admission.reason, unit, fetched.raw_bytes,
                              checked.member_bytes)


def _prepare_discussion(candidate, profile, record, article_id, window, zone_rules):
    fetched = candidate.fetch
    connector = profile.get("connector")
    rules = profile.get("discussion_rules")
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(connector) is not dict or connector.get("id") != "controlled-http-discussion"
            or fetched.client != connector["id"]
            or fetched.client_revision != connector.get("revision")
            or fetched.safe_headers.get("content-type", "").lower().split(";", 1)[0].strip()
               != "application/json"
            or not _valid_discussion_rules(rules)
            or rules["revision"] != profile.get("structural_rule_revision")
            or type(date_rules) is not dict
            or type(date_rule_rev) is not str or not date_rule_rev.strip()
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("community") != rules["community"]
            or date_rules.get("thread_id") != rules["thread_id"]):
        return _unready("unreviewed_rules")
    fixture = readiness.assess_profile_fixture(profile, record.get("current_binding"),
                                               record.get("fixture_observation"))
    if not fixture.fixture_policy_passed:
        return _unready(fixture.reason)
    if (not readiness._text_matches(record.get("rights_document"),
                                    profile["rights"]["evidence_sha256"])
            or not readiness._raw_fixture_matches(record, profile)
            or not readiness._text_matches(record.get("fixture_body_text"),
                                           profile["completeness"]["body_sha256"])):
        return _unready("bound_evidence_mismatch")
    checked = inspect_discussion_unit(fetched.raw_bytes, rules)
    if checked.reason != "complete" or checked != candidate.extraction:
        return _unready(checked.reason if checked.reason != "complete" else "wrong_body")
    publication = assess_discussion_publication(
        fetched.raw_bytes, fetched.final_url, date_rules, window, zone_rules)
    if not publication.eligible or publication != candidate.publication:
        return _unready(publication.reason if not publication.eligible else "date_mismatch")
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    header_evidence = json.dumps(fetched.safe_headers, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False)
    acquisition = AcquisitionRecipe("controlled_http", fetched.client,
        fetched.client_revision, hashlib.sha256(fetched.raw_bytes).hexdigest(),
        "utf-8", header_evidence, connector["extraction_policy_revision"],
        checked.cursor_members)
    checks = tuple(CompletionCheck(check, "passed", checked.source_structure_ref)
                   for check in ("identity", "cursor_coverage", "membership_stability", "structure"))
    completion = CompletionEvidence("tp36-discussion-structural-v1", profile["revision"], True,
        hashlib.sha256(body).hexdigest(), profile["completeness"]["unit_scope"],
        tuple(member.member_id for member in checked.cursor_members),
        tuple(member.member_id for member in checked.cursor_members), checks)
    try:
        unit = build_source_unit(article_id, "discussion",
            profile["completeness"]["unit_scope"], publication.provenance,
            acquisition, completion, checked.blocks)
    except (ValueError, TypeError, AttributeError):
        return _unready("invalid_complete_unit")
    admission = readiness.admit_source_unit(unit, fetched.raw_bytes,
                                           checked.member_bytes)
    if not admission.admitted or admission.version_id != unit.version_id:
        return _unready(admission.reason)
    return CompleteUnitResult(True, admission.reason, unit, fetched.raw_bytes,
                              checked.member_bytes)


def _prepare_transcript(candidate, profile, record, article_id, window, zone_rules):
    fetched = candidate.fetch
    connector = profile.get("connector")
    rules = profile.get("transcript_rules")
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(connector) is not dict or connector.get("id") != "controlled-http-transcript"
            or fetched.client != connector["id"]
            or fetched.client_revision != connector.get("revision")
            or fetched.safe_headers.get("content-type", "").lower().split(";", 1)[0].strip()
               != "application/json"
            or not _valid_transcript_rules(rules)
            or rules["revision"] != profile.get("structural_rule_revision")
            or rules["publisher"] != profile.get("publisher_host")
            or type(date_rules) is not dict
            or type(date_rule_rev) is not str or not date_rule_rev.strip() or "\x00" in date_rule_rev
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("media_id") != rules["media_id"]
            or date_rules.get("media_version") != rules["media_version"]):
        return _unready("unreviewed_rules")
    fixture = readiness.assess_profile_fixture(profile, record.get("current_binding"),
                                               record.get("fixture_observation"))
    if not fixture.fixture_policy_passed:
        return _unready(fixture.reason)
    if (not readiness._text_matches(record.get("rights_document"),
                                    profile["rights"]["evidence_sha256"])
            or not readiness._raw_fixture_matches(record, profile)
            or not readiness._text_matches(record.get("fixture_body_text"),
                                           profile["completeness"]["body_sha256"])):
        return _unready("bound_evidence_mismatch")
    checked = inspect_transcript_unit(fetched.raw_bytes, rules)
    if checked.reason != "complete" or checked != candidate.extraction:
        return _unready(checked.reason if checked.reason != "complete" else "wrong_body")
    publication = assess_transcript_publication(
        fetched.raw_bytes, fetched.final_url, date_rules, window, zone_rules)
    if not publication.eligible or publication != candidate.publication:
        return _unready(publication.reason if not publication.eligible else "date_mismatch")
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    header_evidence = json.dumps(fetched.safe_headers, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False)
    acquisition = AcquisitionRecipe("controlled_http", fetched.client,
        fetched.client_revision, hashlib.sha256(fetched.raw_bytes).hexdigest(),
        "utf-8", header_evidence, connector["extraction_policy_revision"],
        checked.transcript_members)
    checks = tuple(CompletionCheck(check, "passed", checked.source_structure_ref)
                   for check in ("identity", "media_identity", "speech_coverage",
                                 "visual_context", "structure"))
    completion = CompletionEvidence("tp37-transcript-structural-v1", profile["revision"], True,
        hashlib.sha256(body).hexdigest(), profile["completeness"]["unit_scope"],
        tuple(member.member_id for member in checked.transcript_members),
        tuple(member.member_id for member in checked.transcript_members), checks)
    try:
        unit = build_source_unit(article_id, "publisher_transcript",
            profile["completeness"]["unit_scope"], publication.provenance,
            acquisition, completion, checked.blocks)
    except (ValueError, TypeError, AttributeError):
        return _unready("invalid_complete_unit")
    admission = readiness.admit_source_unit(unit, fetched.raw_bytes,
                                           checked.member_bytes)
    if not admission.admitted or admission.version_id != unit.version_id:
        return _unready(admission.reason)
    return CompleteUnitResult(True, admission.reason, unit, fetched.raw_bytes,
                              checked.member_bytes)
