"""TP03 exact complete-source retrieval through TP02 immutable StateStore."""

import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from src.evidence_contracts import source_unit_from_dict, source_unit_to_dict
from src.acquisition.readiness import admit_source_unit


_VERSION = re.compile(r"[0-9a-f]{64}\Z")
_KIND = "complete-source-unit-v1"
_HOMELAB_KIND = "homelab-source-unit-v1"
_HOMELAB_MODE = "homelab_controlled_http"
_PROVENANCE_TIER_REGISTRY = "registry_admitted"
_PROVENANCE_TIER_UNTRUSTED = "untrusted_web"
_COMPLETENESS_HEURISTIC = "unverified_homelab_heuristic"


class EvidenceUnavailable(ValueError):
    """The requested complete source version or supported passage is absent."""


class EvidenceStore:
    def __init__(self, state_store):
        self._state = state_store

    def _representation(self, artifact_id, version_id, digest, ordinal, identity):
        result = self._state.read_artifact(artifact_id)
        if result is None:
            raise EvidenceUnavailable("required source representation unavailable")
        body, metadata = result
        if (metadata != {"kind": "source-representation-v1", "version_id": version_id,
                         "ordinal": ordinal, "identity": identity, "digest": digest}
                or hashlib.sha256(body).hexdigest() != digest):
            raise EvidenceUnavailable("source representation binding mismatch")
        return body

    def _save_representation(self, artifact_id, version_id, digest, ordinal, identity, body):
        existing = self._state.read_artifact(artifact_id)
        if existing is not None:
            if self._representation(artifact_id, version_id, digest, ordinal, identity) != body:
                raise EvidenceUnavailable("existing source representation differs")
            return
        self._state.put_artifact(artifact_id, "source-representation-v1", body,
                                 {"kind": "source-representation-v1", "version_id": version_id,
                                  "ordinal": ordinal, "identity": identity, "digest": digest})

    def _load_representations(self, unit):
        version_id = unit.version_id
        raw = self._representation("source-raw:" + version_id, version_id,
                                   unit.acquisition.raw_representation_sha256, "raw", "raw")
        members = tuple(self._representation(f"source-member:{version_id}:{index}",
                                             version_id, member.sha256, index, member.member_id)
                        for index, member in enumerate(unit.acquisition.members))
        return raw, members

    def save(self, unit, raw_representation, members=()):
        """Flush verified raw/member bytes before exposing the normalized unit.

        The fixed profile registry and independent structural validator must
        admit this exact unit and received bytes before any artifact write.
        A later failed write can leave unreferenced representation artifacts.
        It can never leave an admitted unit with unavailable source bytes.
        """
        value = source_unit_to_dict(unit)
        if (type(raw_representation) is not bytes
                or hashlib.sha256(raw_representation).hexdigest()
                != unit.acquisition.raw_representation_sha256):
            raise ValueError("raw representation digest mismatch")
        if (type(members) is not tuple or len(members) != len(unit.acquisition.members)
                or any(type(body) is not bytes or hashlib.sha256(body).hexdigest() != member.sha256
                       for body, member in zip(members, unit.acquisition.members))):
            raise ValueError("member representation digest mismatch")
        admission = admit_source_unit(unit, raw_representation, members)
        if not admission.admitted or admission.version_id != unit.version_id:
            raise ValueError("source admission denied: " + admission.reason)
        artifact_id = "source-unit:" + unit.version_id
        if self._state.read_artifact(artifact_id) is not None:
            raise ValueError("source version already exists")
        self._save_representation("source-raw:" + unit.version_id, unit.version_id,
                                  unit.acquisition.raw_representation_sha256, "raw", "raw",
                                  raw_representation)
        for index, (member, body) in enumerate(zip(unit.acquisition.members, members)):
            self._save_representation(f"source-member:{unit.version_id}:{index}",
                                      unit.version_id, member.sha256, index, member.member_id, body)
        body = json.dumps(value, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
        return self._state.put_artifact(artifact_id, _KIND, body,
                                        {"schema_version": 1, "kind": _KIND,
                                         "version_id": unit.version_id,
                                         "article_id": unit.article_id})

    def _validate_unit_unicode(self, unit, has_unsafe_unicode):
        strings = [
            unit.article_id,
            unit.source_kind,
            unit.unit_scope,
            unit.publication.publisher,
            unit.publication.source_url,
            unit.acquisition.mode,
            unit.acquisition.client,
            unit.acquisition.configuration_revision,
            unit.acquisition.decoding,
            unit.acquisition.safe_header_evidence,
            unit.acquisition.extraction_policy_revision,
            unit.completion.decision_id,
            unit.completion.profile_revision,
            unit.completion.declared_scope,
        ]
        for ev in unit.publication.events:
            strings.extend((ev.event_type, ev.status, ev.raw_value, ev.source_location,
                            ev.precision, ev.offset, ev.owner, ev.explanation))
            strings.extend(ev.conflicting_values)
        for chk in unit.completion.checks:
            strings.extend((chk.check_id, chk.status, chk.evidence_ref))
        for block in unit.blocks:
            strings.extend((block.block_id, block.kind, block.text))
            for val in block.source_locator.details.values():
                if isinstance(val, str):
                    strings.append(val)
        return any(has_unsafe_unicode(s) for s in strings if isinstance(s, str))

    def _homelab_metadata(self, unit):
        return {
            "schema_version": 1,
            "kind": _HOMELAB_KIND,
            "version_id": unit.version_id,
            "article_id": unit.article_id,
            "provenance_tier": _PROVENANCE_TIER_UNTRUSTED,
            "acquisition_mode": _HOMELAB_MODE,
            "completeness_attestation": _COMPLETENESS_HEURISTIC,
        }

    def save_homelab_unit(self, unit, raw_representation, *, environ=None, now_utc=None):
        """Persist a homelab-fetched publisher article without relaxing ``save()``.

        Strictly denied in ``public`` deployments or when the homelab fetch
        feature flag is disabled. Stores units in the distinct
        ``homelab-source-unit-v1`` / ``untrusted_web`` provenance namespace and
        re-verifies extracted blocks against ``raw_representation`` HTML before
        committing. Idempotent on repeated saves of the exact same
        ``version_id``.
        """
        from src.acquisition.homelab_fetch import (
            HOMELAB_ACQUISITION_CLIENT,
            HOMELAB_ACQUISITION_MODE,
            HOMELAB_EXTRACTION_POLICY_REVISION,
            HOMELAB_PROFILE_REVISION,
            MAX_HOMELAB_DECOMPRESSED_BYTES,
            MIN_HOMELAB_BODY_CHARS,
            _has_unsafe_unicode,
            _homelab_https_target,
            extract_homelab_source_unit,
            is_homelab_general_fetch_enabled,
        )
        from src.acquisition.http import FetchFailure

        if not is_homelab_general_fetch_enabled(environ):
            raise ValueError("source admission denied: homelab_fetch_forbidden_in_public")
        value = source_unit_to_dict(unit)
        if (
            unit.source_kind != "publisher_article"
            or unit.unit_scope != "single_html_article"
            or unit.acquisition.mode != HOMELAB_ACQUISITION_MODE
            or unit.acquisition.client != HOMELAB_ACQUISITION_CLIENT
            or unit.acquisition.configuration_revision != HOMELAB_PROFILE_REVISION
            or unit.acquisition.extraction_policy_revision != HOMELAB_EXTRACTION_POLICY_REVISION
            or unit.completion.profile_revision != HOMELAB_PROFILE_REVISION
            or unit.completion.declared_scope != "single_html_article"
            or len(unit.acquisition.members) != 0
        ):
            raise ValueError("source admission denied: invalid_homelab_recipe")
        try:
            _homelab_https_target(unit.publication.source_url)
        except FetchFailure as exc:
            raise ValueError(f"source admission denied: {exc.reason}") from None
        expected_publisher = (urlsplit(unit.publication.source_url).hostname or "").rstrip(".").lower()
        if not expected_publisher or unit.publication.publisher != expected_publisher:
            raise ValueError("source admission denied: publisher_host_mismatch")
        if (
            type(raw_representation) is not bytes
            or not raw_representation
            or len(raw_representation) > MAX_HOMELAB_DECOMPRESSED_BYTES
            or hashlib.sha256(raw_representation).hexdigest()
            != unit.acquisition.raw_representation_sha256
        ):
            raise ValueError("raw representation digest mismatch")
        if self._validate_unit_unicode(unit, _has_unsafe_unicode):
            raise ValueError("source admission denied: unsafe_unit_unicode")
        body_chars = sum(len(block.text) for block in unit.blocks if block.kind != "heading")
        if len(unit.blocks) < 2 or body_chars < MIN_HOMELAB_BODY_CHARS:
            raise ValueError("source admission denied: body_too_short")

        re_unit, re_status = extract_homelab_source_unit(
            raw_representation,
            unit.publication.source_url,
            encoding=unit.acquisition.decoding,
            now_utc=now_utc,
        )
        if re_unit is None:
            raise ValueError(f"source admission denied: raw_reverification_failed:{re_status}")
        if (
            re_unit.blocks != unit.blocks
            or re_unit.normalized_sha256 != unit.normalized_sha256
            or re_unit.publication.publisher != unit.publication.publisher
            or re_unit.publication.events != unit.publication.events
            or re_unit.article_id != unit.article_id
            or re_unit.completion.represented_body_sha256 != unit.completion.represented_body_sha256
            or re_unit.completion.checks != unit.completion.checks
            or re_unit.completion.decision_id != unit.completion.decision_id
            or re_unit.acquisition.decoding != unit.acquisition.decoding
        ):
            raise ValueError("source admission denied: raw_reverification_mismatch")

        version_id = unit.version_id
        artifact_id = "source-unit:" + version_id
        existing = self._state.read_artifact(artifact_id)
        if existing is not None:
            _existing_body, existing_meta = existing
            if existing_meta.get("kind") != _HOMELAB_KIND:
                raise ValueError("source admission denied: artifact_namespace_conflict")
            self.read(version_id, environ=environ, allow_homelab=True)
            return version_id, False
        self._save_representation(
            "source-raw:" + version_id,
            version_id,
            unit.acquisition.raw_representation_sha256,
            "raw",
            "raw",
            raw_representation,
        )
        body = json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        self._state.put_artifact(
            artifact_id,
            _HOMELAB_KIND,
            body,
            self._homelab_metadata(unit),
        )
        return version_id, True

    def _homelab_read_allowed(self, *, environ=None, allow_homelab=None):
        if allow_homelab is True:
            return True
        if allow_homelab is False:
            return False
        from src.acquisition.homelab_fetch import is_homelab_general_fetch_enabled

        return is_homelab_general_fetch_enabled(os.environ if environ is None else environ)

    def read_provenance_tier(self, version_id):
        """Return provenance tier ('registry_admitted' or 'untrusted_web') for a stored unit."""
        if type(version_id) is not str or not _VERSION.fullmatch(version_id):
            raise EvidenceUnavailable("invalid source version")
        result = self._state.read_artifact("source-unit:" + version_id)
        if result is None:
            raise EvidenceUnavailable("complete source version unavailable")
        body, metadata = result
        if type(metadata) is not dict:
            raise EvidenceUnavailable("saved source identity mismatch")
        try:
            value = json.loads(body)
            unit = source_unit_from_dict(value)
        except (ValueError, UnicodeDecodeError, TypeError) as exc:
            raise EvidenceUnavailable("saved source unit invalid") from exc
        if unit.version_id != version_id:
            raise EvidenceUnavailable("saved source identity mismatch")
        expected_registry = {
            "schema_version": 1,
            "kind": _KIND,
            "version_id": version_id,
            "article_id": unit.article_id,
        }
        expected_homelab = self._homelab_metadata(unit)
        if metadata == expected_registry and unit.acquisition.mode != _HOMELAB_MODE:
            return _PROVENANCE_TIER_REGISTRY
        if metadata == expected_homelab and unit.acquisition.mode == _HOMELAB_MODE:
            return _PROVENANCE_TIER_UNTRUSTED
        raise EvidenceUnavailable("saved source identity mismatch")

    def read(self, version_id, *, environ=None, allow_homelab=None):
        if type(version_id) is not str or not _VERSION.fullmatch(version_id):
            raise EvidenceUnavailable("invalid source version")
        result = self._state.read_artifact("source-unit:" + version_id)
        if result is None:
            raise EvidenceUnavailable("complete source version unavailable")
        body, metadata = result
        try:
            value = json.loads(body)
            unit = source_unit_from_dict(value)
        except (ValueError, UnicodeDecodeError, TypeError) as exc:
            raise EvidenceUnavailable("saved source unit invalid") from exc
        if unit.version_id != version_id:
            raise EvidenceUnavailable("saved source identity mismatch")
        expected_registry = {"schema_version": 1, "kind": _KIND,
                             "version_id": version_id, "article_id": unit.article_id}
        expected_homelab = self._homelab_metadata(unit)
        if metadata == expected_registry:
            if unit.acquisition.mode == _HOMELAB_MODE:
                raise EvidenceUnavailable("homelab unit in registry namespace")
        elif metadata == expected_homelab:
            if unit.acquisition.mode != _HOMELAB_MODE:
                raise EvidenceUnavailable("saved source identity mismatch")
            if not self._homelab_read_allowed(environ=environ, allow_homelab=allow_homelab):
                raise EvidenceUnavailable("homelab source unit forbidden")
        else:
            raise EvidenceUnavailable("saved source identity mismatch")
        self._load_representations(unit)
        return unit

    def representations(self, version_id, *, environ=None, allow_homelab=None):
        """Return the actual bound received bytes, including all members."""
        return self._load_representations(
            self.read(version_id, environ=environ, allow_homelab=allow_homelab)
        )

    def passage(self, passage_id, *, environ=None, allow_homelab=None):
        if type(passage_id) is not str or ":" not in passage_id:
            raise EvidenceUnavailable("invalid passage identity")
        version_id = passage_id.split(":", 1)[0]
        unit = self.read(version_id, environ=environ, allow_homelab=allow_homelab)
        for passage in unit.passages:
            if passage.passage_id == passage_id:
                return passage
        raise EvidenceUnavailable("passage not in saved source version")
