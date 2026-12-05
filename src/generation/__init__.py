"""TP15 shared locator-aware claim and answer-support validation package."""

from src.generation.support_contracts import (
    CLAIM_TYPES,
    NO_ADDITIONAL_INTERPRETATION,
    NO_SPECIFIC_UNCERTAINTY,
    SUPPORT_SCHEMA_VERSION,
    SUPPORT_VERDICTS,
    T57_CATEGORIES,
    AnswerExplanation,
    AtomicVerificationContext,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    ContextGroupAccounting,
    T57Case,
    T57CaseOutcome,
    T57EvaluationReceipt,
    ValidatedSupportMap,
)
from src.generation.support_validator import (
    ClaimVerifier,
    evaluate_t57_cases,
    validate_grounded_claims,
)

__all__ = [
    "CLAIM_TYPES",
    "NO_ADDITIONAL_INTERPRETATION",
    "NO_SPECIFIC_UNCERTAINTY",
    "SUPPORT_SCHEMA_VERSION",
    "SUPPORT_VERDICTS",
    "T57_CATEGORIES",
    "AnswerExplanation",
    "AtomicVerificationContext",
    "AtomicVerificationResult",
    "CitationRef",
    "ClaimUnit",
    "ClaimVerifier",
    "ContextGroupAccounting",
    "T57Case",
    "T57CaseOutcome",
    "T57EvaluationReceipt",
    "ValidatedSupportMap",
    "evaluate_t57_cases",
    "validate_grounded_claims",
]
