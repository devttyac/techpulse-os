"""TP12 curation eligibility, eight-domain definitions, and F03 candidate binding."""

from src.curation.candidate import (
    CANDIDATE_SCHEMA_VERSION,
    DEFAULT_EVALUATION_CANDIDATE_SPEC,
    CandidateResourceEnvelope,
    LocalCandidateBinding,
    validate_candidate_binding,
)
from src.curation.domains import (
    DOMAIN_POLICY_REVISION,
    EIGHT_DOMAINS,
    DomainDefinition,
    domain_ids,
    domain_policy_digest,
    get_domain_definition,
    validate_discovery_provenance,
)
from src.curation.eligibility import (
    ELIGIBILITY_SCHEMA_VERSION,
    CaveatReference,
    CoverageChunk,
    CoverageManifest,
    CurationBatchResult,
    CurationEligibilityDecision,
    DiscoveryProvenance,
    EligibleCurationInput,
    WindowEligibility,
    evaluate_curation_batch,
    prepare_curation_input,
)

__all__ = [
    "CANDIDATE_SCHEMA_VERSION",
    "DEFAULT_EVALUATION_CANDIDATE_SPEC",
    "DOMAIN_POLICY_REVISION",
    "EIGHT_DOMAINS",
    "ELIGIBILITY_SCHEMA_VERSION",
    "CandidateResourceEnvelope",
    "CaveatReference",
    "CoverageChunk",
    "CoverageManifest",
    "CurationBatchResult",
    "CurationEligibilityDecision",
    "DiscoveryProvenance",
    "DomainDefinition",
    "EligibleCurationInput",
    "LocalCandidateBinding",
    "WindowEligibility",
    "domain_ids",
    "domain_policy_digest",
    "evaluate_curation_batch",
    "get_domain_definition",
    "prepare_curation_input",
    "validate_candidate_binding",
    "validate_discovery_provenance",
]
