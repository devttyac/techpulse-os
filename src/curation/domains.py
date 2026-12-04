"""Canonical eight-domain main-purpose definitions for TP12 curation input.

Newsletter editions and feed categories are discovery metadata only. Primary
domain assignment belongs to full-body semantic judgment (TP13) against these
eight definitions, never a feed-category or keyword shortcut.
"""

from dataclasses import asdict, dataclass
import hashlib
import json

from src.acquisition.catalogue import EDITION_IDS


DOMAIN_POLICY_REVISION = "tp12-eight-domain-main-purpose-v1"


@dataclass(frozen=True)
class DomainDefinition:
    domain_id: str
    display_name: str
    main_purpose: str
    non_shortcut_guidance: str


EIGHT_DOMAINS: tuple[DomainDefinition, ...] = (
    DomainDefinition(
        domain_id="ai",
        display_name="AI & Machine Learning",
        main_purpose=(
            "Models, training, inference, agent architectures, evaluation, "
            "retrieval/grounding mechanics, and practical ML engineering."
        ),
        non_shortcut_guidance=(
            "Incidental mention of AI or an LLM inside a security, legal, or "
            "cost-governance article does not make AI the primary domain."
        ),
    ),
    DomainDefinition(
        domain_id="cloud",
        display_name="Cloud & Infrastructure",
        main_purpose=(
            "Cloud platforms, compute/storage/networking services, distributed "
            "infrastructure primitives, virtualization, and platform reliability."
        ),
        non_shortcut_guidance=(
            "Hosting a workload on a cloud provider does not force Cloud when "
            "the article's main purpose is application design, security, or data."
        ),
    ),
    DomainDefinition(
        domain_id="data",
        display_name="Data Engineering & Analytics",
        main_purpose=(
            "Data pipelines, storage engines, lakehouses, streaming/batch "
            "processing, query engines, schemas, and analytics engineering."
        ),
        non_shortcut_guidance=(
            "Discovery via a Data newsletter edition is provenance only and "
            "does not assign Data without whole-article main-purpose support."
        ),
    ),
    DomainDefinition(
        domain_id="sec",
        display_name="Security & Privacy",
        main_purpose=(
            "Vulnerabilities, threat mechanics, exploit mitigations, identity, "
            "cryptography, application/infrastructure hardening, and privacy."
        ),
        non_shortcut_guidance=(
            "A vulnerability and mitigation in Kubernetes or a data tool "
            "belongs to Security when hardening or threat defense is the main purpose."
        ),
    ),
    DomainDefinition(
        domain_id="devops",
        display_name="DevOps & Platform Engineering",
        main_purpose=(
            "CI/CD, deployment workflows, container orchestration operations, "
            "observability, SRE reliability practices, and developer platforms."
        ),
        non_shortcut_guidance=(
            "Mentioning Kubernetes, Docker, or CI inside a security advisory or "
            "software-architecture essay does not force DevOps."
        ),
    ),
    DomainDefinition(
        domain_id="arch",
        display_name="Software Architecture & Engineering",
        main_purpose=(
            "System design, software engineering tradeoffs, language/runtime "
            "internals, APIs, performance engineering, and maintainability."
        ),
        non_shortcut_guidance=(
            "General engineering tradeoffs stay in Architecture unless the "
            "primary purpose is specifically security, data, ML, or operations."
        ),
    ),
    DomainDefinition(
        domain_id="finops",
        display_name="FinOps & Cloud Economics",
        main_purpose=(
            "Infrastructure cost mechanics, capacity economics, utilization "
            "tradeoffs, pricing changes, and measurable engineering cost control."
        ),
        non_shortcut_guidance=(
            "Passing mention of cost or pricing inside a product announcement "
            "does not make FinOps the primary domain."
        ),
    ),
    DomainDefinition(
        domain_id="gov",
        display_name="Governance, Policy & Compliance",
        main_purpose=(
            "Technical governance, regulatory compliance, standards, auditability, "
            "risk management, licensing, and organizational engineering controls."
        ),
        non_shortcut_guidance=(
            "Policy commentary without substantive technical or governance "
            "mechanisms is not auto-labeled; abstain when no domain fits."
        ),
    ),
)

_BY_ID = {item.domain_id: item for item in EIGHT_DOMAINS}
_APPROVED_DISCOVERY_EDITIONS = frozenset(EDITION_IDS)


def domain_ids() -> tuple[str, ...]:
    """Return the canonical eight domain identifiers in stable order."""
    return tuple(item.domain_id for item in EIGHT_DOMAINS)


def get_domain_definition(domain_id: str) -> DomainDefinition:
    """Return the canonical definition for one of the eight domains."""
    if type(domain_id) is not str or domain_id not in _BY_ID:
        raise ValueError("unknown curation domain identifier")
    return _BY_ID[domain_id]


def domain_policy_digest() -> str:
    """Return the canonical SHA-256 digest of the eight-domain definitions."""
    payload = {
        "policy_revision": DOMAIN_POLICY_REVISION,
        "no_feed_category_shortcut": True,
        "max_primary_domains": 1,
        "domains": [asdict(item) for item in EIGHT_DOMAINS],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_discovery_provenance(edition: str | None) -> str:
    """Validate optional discovery edition as provenance metadata only.

    Accepts canonical catalogue IDs from src.acquisition.catalogue.EDITION_IDS
    (or their tldr_-prefixed equivalents) and returns the canonical bare ID
    (or empty string when absent). Never maps an edition to a primary domain.
    """
    if edition is None:
        return ""
    if type(edition) is not str or not edition.strip():
        raise ValueError("invalid discovery edition provenance")
    normalized = edition.strip().lower()
    if normalized.startswith("tldr_"):
        normalized = normalized[5:]
    if normalized not in _APPROVED_DISCOVERY_EDITIONS:
        raise ValueError("unapproved discovery edition provenance")
    return normalized
