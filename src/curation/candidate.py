"""F03 local semantic candidate binding for TP12 curation eligibility.

This module binds candidate identity, license, runtime, effective context, and
shared-host resource limits before local semantic assessment can accept inputs.
It never downloads a model, enables paid fallback, or certifies production
adoption (which remains gated by TP14's 80/40 frozen-gold pilot and F03/F04).
"""

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from types import MappingProxyType


CANDIDATE_SCHEMA_VERSION = 1
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_ALLOWED_EVALUATION_STATES = frozenset({"evaluation_only", "pilot_verified"})
_ALLOWED_INFERENCE_MODES = frozenset({"non_thinking_text_only"})

# Documented F03 evaluation reference only; not downloaded or production-adopted.
DEFAULT_EVALUATION_CANDIDATE_SPEC = MappingProxyType({
    "model_id": "Qwen/Qwen3-1.7B",
    "license_spdx": "Apache-2.0",
    "inference_mode": "non_thinking_text_only",
    "max_context_tokens": 32768,
    "production_adopted": False,
})


@dataclass(frozen=True)
class CandidateResourceEnvelope:
    max_ram_mb: int
    max_cpu_threads: int
    max_seconds_per_unit: int
    max_paid_usd: int = 0


@dataclass(frozen=True)
class LocalCandidateBinding:
    schema_version: int
    candidate_id: str
    model_id: str
    pinned_revision: str
    artifact_sha256: str
    license_spdx: str
    license_reviewed: bool
    runtime_package: str
    runtime_version: str
    inference_mode: str
    max_context_tokens: int
    reserved_overhead_tokens: int
    resources: CandidateResourceEnvelope
    evaluation_status: str = "evaluation_only"
    production_adopted: bool = False
    paid_fallback_allowed: bool = False

    @property
    def effective_body_tokens(self) -> int:
        return self.max_context_tokens - self.reserved_overhead_tokens

    def binding_digest(self) -> str:
        """Return deterministic SHA-256 digest of the validated binding."""
        validated = validate_candidate_binding(self)
        payload = asdict(validated)
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _nonempty(value: object, label: str) -> None:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise ValueError(f"missing or invalid {label}")


def validate_candidate_binding(binding: LocalCandidateBinding) -> LocalCandidateBinding:
    """Validate F03 candidate license, pin, runtime, context, and resources.

    Fails closed on any missing license review, unpinned artifact, missing
    runtime version, non-zero paid fallback, or invalid resource/context budget.
    """
    if not isinstance(binding, LocalCandidateBinding):
        raise ValueError("missing F03 local candidate binding")
    if type(binding.schema_version) is not int or binding.schema_version != CANDIDATE_SCHEMA_VERSION:
        raise ValueError("unsupported candidate binding schema version")
    for field_name in (
        "candidate_id",
        "model_id",
        "pinned_revision",
        "license_spdx",
        "runtime_package",
        "runtime_version",
    ):
        _nonempty(getattr(binding, field_name), field_name)
    if type(binding.artifact_sha256) is not str or not _SHA256.fullmatch(binding.artifact_sha256):
        raise ValueError("missing or invalid candidate artifact sha256 pin")
    if binding.license_reviewed is not True:
        raise ValueError("candidate license is not reviewed")
    if type(binding.inference_mode) is not str or binding.inference_mode not in _ALLOWED_INFERENCE_MODES:
        raise ValueError("unsupported candidate inference mode")
    if (
        type(binding.max_context_tokens) is not int
        or type(binding.reserved_overhead_tokens) is not int
        or binding.max_context_tokens <= 0
        or binding.reserved_overhead_tokens <= 0
        or binding.reserved_overhead_tokens >= binding.max_context_tokens
    ):
        raise ValueError("invalid candidate context or reserved overhead budget")
    if not isinstance(binding.resources, CandidateResourceEnvelope):
        raise ValueError("missing candidate resource envelope")
    resources = binding.resources
    if (
        type(resources.max_ram_mb) is not int
        or resources.max_ram_mb <= 0
        or type(resources.max_cpu_threads) is not int
        or resources.max_cpu_threads <= 0
        or type(resources.max_seconds_per_unit) is not int
        or resources.max_seconds_per_unit <= 0
    ):
        raise ValueError("missing or invalid candidate resource limits")
    if type(resources.max_paid_usd) is not int or resources.max_paid_usd != 0:
        raise ValueError("automated curation requires zero paid fallback")
    if binding.paid_fallback_allowed is not False:
        raise ValueError("paid fallback is forbidden for local curation")
    if type(binding.evaluation_status) is not str or binding.evaluation_status not in _ALLOWED_EVALUATION_STATES:
        raise ValueError("invalid candidate evaluation status")
    if type(binding.production_adopted) is not bool:
        raise ValueError("invalid production_adopted flag")
    if binding.production_adopted and binding.evaluation_status != "pilot_verified":
        raise ValueError("unverified candidate cannot be marked production_adopted")
    return binding
