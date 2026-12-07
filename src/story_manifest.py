"""Immutable RSS evidence and application-owned extractive story narration.

Source text remains untrusted data. Exact tracing establishes provenance to
received RSS fields, not the truth of a publisher's claims.
"""
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import re
from urllib.parse import urlsplit

from src.content_availability import DOMAIN_ORDER, build_content_availability
from src.evidence_contracts import Passage, SourceUnit, original_publication_event


@dataclass(frozen=True)
class EvidenceUnit:
    unit_id: str
    field: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class DomainCoverage:
    domain: str
    status: str
    reason: str


@dataclass(frozen=True)
class Story:
    story_id: str
    domain: str
    article_id: str
    source_title: str
    source_name: str
    source_url: str
    source_summary: str
    published_at: str
    evidence_digest: str
    units: tuple[EvidenceUnit, ...]
    selected_unit_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class StoryManifest:
    coverage: tuple[DomainCoverage, ...]
    stories: tuple[Story, ...]
    schema_version: int = 1
    selection_cap: int = 3


@dataclass(frozen=True)
class CompleteStorySource:
    """One new-story source and its exact selected saved passages."""
    version_id: str
    unit: SourceUnit
    passages: tuple[Passage, ...]


@dataclass(frozen=True)
class CompleteStoryEvidence:
    story_id: str
    sources: tuple[CompleteStorySource, ...]


_STATUSES = ('available', 'no_received_candidates', 'source_unavailable')
_STORY_FIELDS = set(Story.__dataclass_fields__)
_UNIT_FIELDS = set(EvidenceUnit.__dataclass_fields__)
_TIMING_FIELDS = {'seconds', 'time', 'start_seconds', 'end_seconds', 'duration_seconds'}


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False,
                           separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _evidence_digest(title, summary):
    return _digest({'title': title, 'summary': summary})


def _safe_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or '\\' in value:
        return False
    try:
        parsed = urlsplit(value)
        # No browser-executable schemes or ambiguous credential-bearing URLs.
        return (parsed.scheme in ('http', 'https') and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and (parsed.port is None or 0 < parsed.port <= 65535))
    except ValueError:
        return False


def _units(title, summary):
    result = []
    for field, source in (('title', title), ('summary', summary)):
        number = 0
        # Prefer source sentence boundaries; split oversized sentences at exact
        # word spans. Both sentence whitespace and original offsets are retained.
        for sentence in re.finditer(r'\S.*?(?:[.!?](?=\s|$)|$)', source, re.DOTALL):
            words = list(re.finditer(r'\S+', sentence.group()))
            for offset in range(0, len(words), 24):
                group = words[offset:offset + 24]
                start = sentence.start() + group[0].start()
                end = sentence.start() + group[-1].end()
                result.append(EvidenceUnit(f'{field}-{number}', field, start, end, source[start:end]))
                number += 1
    return tuple(result)


def _exact_keys(value, keys, label):
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f'Invalid {label} fields')


def _check_story_evidence(story):
    """Frozen constructors alone do not establish validity of caller-made objects."""
    if not isinstance(story, Story):
        raise ValueError('Expected story')
    if any(type(getattr(story, k)) is not str for k in _STORY_FIELDS - {'units', 'selected_unit_ids'}):
        raise ValueError('Story metadata must be text')
    if story.domain not in DOMAIN_ORDER or not _safe_url(story.source_url):
        raise ValueError('Invalid story domain or URL')
    article_id = hashlib.sha256(story.source_url.encode('utf-8')).hexdigest()
    if story.article_id != article_id or story.story_id != f'{story.domain}-{article_id}':
        raise ValueError('Story identity mismatch')
    if story.evidence_digest != _evidence_digest(story.source_title, story.source_summary):
        raise ValueError('Evidence digest mismatch')
    expected = _units(story.source_title, story.source_summary)
    if not expected or type(story.units) is not tuple or len(story.units) != len(expected):
        raise ValueError('Invalid evidence units')
    for actual, unit in zip(story.units, expected):
        if (not isinstance(actual, EvidenceUnit) or type(actual.start) is not int
                or type(actual.end) is not int or actual != unit):
            raise ValueError('Evidence units do not match source spans')
    if type(story.selected_unit_ids) is not tuple:
        raise ValueError('Selected IDs must be immutable')


def validate_evidence_selection(story: Story, payload: dict) -> tuple[str, ...]:
    """Accept IDs only; mandatory title and one summary, canonical title-first order."""
    _check_story_evidence(story)
    _exact_keys(payload, {'story_id', 'unit_ids'}, 'selection')
    if type(payload['story_id']) is not str or payload['story_id'] != story.story_id:
        raise ValueError('Selection story identity mismatch')
    ids = payload['unit_ids']
    if not isinstance(ids, list) or not 1 <= len(ids) <= 2 or any(type(i) is not str for i in ids):
        raise ValueError('Selection must contain one or two evidence IDs')
    if len(set(ids)) != len(ids):
        raise ValueError('Duplicate evidence selection')
    known = {u.unit_id: u for u in story.units}
    if any(i not in known for i in ids):
        raise ValueError('Unknown evidence selection')
    title = next((u.unit_id for u in story.units if u.field == 'title'), None)
    summaries = [u.unit_id for u in story.units if u.field == 'summary']
    expected_count = int(title is not None) + int(bool(summaries))
    if len(ids) != expected_count or (title is not None and title not in ids):
        raise ValueError('Selection requires first title and one available summary')
    selected_summary = [i for i in ids if i in summaries]
    if len(selected_summary) != int(bool(summaries)):
        raise ValueError('Selection requires exactly one available summary')
    return tuple(([title] if title else []) + selected_summary)


def deterministic_evidence_selection(story: Story) -> tuple[str, ...]:
    ids = [next((u.unit_id for u in story.units if u.field == field), None)
           for field in ('title', 'summary')]
    return validate_evidence_selection(story, {'story_id': story.story_id,
                                              'unit_ids': [i for i in ids if i]})


def freeze_story_manifest(corpus: dict, availability: dict) -> StoryManifest:
    """Capture the received prefix before exact-URL deduplication; never backfill."""
    if not isinstance(corpus, dict) or any(d not in DOMAIN_ORDER for d in corpus):
        raise ValueError('Invalid corpus domains')
    if availability is None:
        availability = build_content_availability(corpus)
    if (not isinstance(availability, dict) or type(availability.get('schema_version')) is not int
            or availability['schema_version'] != 1
            or not isinstance(availability.get('domains'), dict)
            or set(availability['domains']) != set(DOMAIN_ORDER)):
        raise ValueError('Invalid content availability')
    coverage, stories = [], []
    for domain in DOMAIN_ORDER:
        state = availability['domains'][domain]
        if not isinstance(state, dict):
            raise ValueError('Invalid coverage state')
        coverage.append(DomainCoverage(domain, state.get('status'), state.get('reason')))
        received = corpus.get(domain, [])
        if not isinstance(received, list):
            raise ValueError('Candidates must be a list')
        seen = set()
        for candidate in received[:3]:
            if not isinstance(candidate, dict) or not _safe_url(candidate.get('url')):
                raise ValueError('Unsafe or missing source URL')
            url = candidate['url']
            if url in seen:
                continue
            seen.add(url)
            title = candidate.get('title', '')
            summary = candidate.get('summary', '')
            # Missing or unusable summaries provide no summary evidence.
            summary = summary if isinstance(summary, str) else ''
            name, published = candidate.get('source_name', ''), candidate.get('published_at', '')
            if any(not isinstance(v, str) for v in (title, name, published)):
                raise ValueError('Source metadata must be text')
            units = _units(title, summary)
            if not units:
                raise ValueError('Story has no usable evidence')
            article_id = hashlib.sha256(url.encode('utf-8')).hexdigest()
            stories.append(Story(f'{domain}-{article_id}', domain, article_id, title, name,
                                 url, summary, published, _evidence_digest(title, summary), units))
    return manifest_from_dict(manifest_to_dict(StoryManifest(tuple(coverage), tuple(stories))))


def manifest_to_dict(manifest: StoryManifest) -> dict:
    """Return detached JSON-compatible data, including selected IDs when present."""
    if not isinstance(manifest, StoryManifest):
        raise ValueError('Expected story manifest')
    return {'schema_version': manifest.schema_version, 'selection_cap': manifest.selection_cap,
            'coverage': [asdict(c) for c in manifest.coverage],
            'stories': [{**asdict(s), 'units': [asdict(u) for u in s.units],
                         'selected_unit_ids': list(s.selected_unit_ids)} for s in manifest.stories]}


def manifest_from_dict(payload: dict) -> StoryManifest:
    """Strict new-contract reader; reconstruct exact units instead of trusting spans."""
    _exact_keys(payload, {'schema_version', 'selection_cap', 'coverage', 'stories'}, 'manifest')
    if type(payload['schema_version']) is not int or payload['schema_version'] != 1:
        raise ValueError('Unsupported story schema version')
    if type(payload['selection_cap']) is not int or payload['selection_cap'] != 3:
        raise ValueError('Unsupported story selection cap')
    coverage_values, story_values = payload['coverage'], payload['stories']
    if not isinstance(coverage_values, list) or len(coverage_values) != len(DOMAIN_ORDER):
        raise ValueError('Coverage must contain eight ordered domains')
    coverage = []
    for domain, value in zip(DOMAIN_ORDER, coverage_values):
        _exact_keys(value, {'domain', 'status', 'reason'}, 'coverage')
        if (value['domain'] != domain or type(value['status']) is not str
                or value['status'] not in _STATUSES or type(value['reason']) is not str):
            raise ValueError('Invalid coverage identity/status/reason')
        coverage.append(DomainCoverage(**value))
    if not isinstance(story_values, list) or len(story_values) > 24:
        raise ValueError('Invalid story collection')
    stories, seen, counts = [], set(), {d: 0 for d in DOMAIN_ORDER}
    previous_domain = -1
    for value in story_values:
        _exact_keys(value, _STORY_FIELDS, 'story')
        if any(type(value[k]) is not str for k in _STORY_FIELDS - {'units', 'selected_unit_ids'}):
            raise ValueError('Story metadata must be text')
        domain = value['domain']
        if domain not in DOMAIN_ORDER or DOMAIN_ORDER.index(domain) < previous_domain:
            raise ValueError('Invalid story domain order')
        previous_domain = DOMAIN_ORDER.index(domain)
        counts[domain] += 1
        if counts[domain] > 3 or not _safe_url(value['source_url']):
            raise ValueError('Invalid story cap or citation URL')
        article_id = hashlib.sha256(value['source_url'].encode('utf-8')).hexdigest()
        story_id = f'{domain}-{article_id}'
        if value['article_id'] != article_id or value['story_id'] != story_id or story_id in seen:
            raise ValueError('Invalid or duplicate story identity')
        seen.add(story_id)
        title, summary = value['source_title'], value['source_summary']
        if value['evidence_digest'] != _evidence_digest(title, summary):
            raise ValueError('Evidence digest mismatch')
        expected_units = _units(title, summary)
        raw_units = value['units']
        if not expected_units or not isinstance(raw_units, list) or len(raw_units) != len(expected_units):
            raise ValueError('Invalid evidence units')
        for raw, expected in zip(raw_units, expected_units):
            _exact_keys(raw, _UNIT_FIELDS, 'evidence unit')
            if (any(type(raw[k]) is not str for k in ('unit_id', 'field', 'text'))
                    or type(raw['start']) is not int or type(raw['end']) is not int
                    or raw != asdict(expected)):
                raise ValueError('Evidence units do not match source spans')
        ids = value['selected_unit_ids']
        if not isinstance(ids, list):
            raise ValueError('Selected evidence IDs must be a list')
        story = Story(**{**value, 'units': expected_units, 'selected_unit_ids': ()})
        if ids:
            accepted = validate_evidence_selection(story, {'story_id': story_id, 'unit_ids': ids})
            if tuple(ids) != accepted:
                raise ValueError('Selected evidence order mismatch')
            story = replace(story, selected_unit_ids=accepted)
        stories.append(story)
    if any((c.status == 'available') != (counts[c.domain] > 0) for c in coverage):
        raise ValueError('Coverage/story availability mismatch')
    return StoryManifest(tuple(coverage), tuple(stories))


def retained_manifest_kind(episode: dict) -> str | None:
    """Recognize saved RSS-v1 manifests without accepting malformed presence.

    The TP03 complete-source v2 story reference has a separate reader and
    cannot be silently interpreted as historical RSS excerpt evidence.
    """
    if not isinstance(episode, dict):
        raise ValueError('Retained episode must be an object')
    if 'story_manifest' not in episode:
        return None
    manifest_from_dict(episode['story_manifest'])
    return 'rss_v1'


def apply_evidence_selections(manifest: StoryManifest,
                             selections: dict[str, tuple[str, ...]]) -> StoryManifest:
    manifest = manifest_from_dict(manifest_to_dict(manifest))
    if not isinstance(selections, dict) or set(selections) != {s.story_id for s in manifest.stories}:
        raise ValueError('Selections must cover exactly the manifest stories')
    stories = []
    for story in manifest.stories:
        ids = selections[story.story_id]
        if not isinstance(ids, tuple):
            raise ValueError('Accepted selections must be tuples')
        accepted = validate_evidence_selection(story, {'story_id': story.story_id, 'unit_ids': list(ids)})
        stories.append(replace(story, selected_unit_ids=accepted))
    return replace(manifest, stories=tuple(stories))


def render_story_segments(story: Story) -> tuple[dict, ...]:
    accepted = validate_evidence_selection(story, {'story_id': story.story_id,
                                                  'unit_ids': list(story.selected_unit_ids)})
    if accepted != story.selected_unit_ids:
        raise ValueError('Selected evidence order mismatch')
    known = {u.unit_id: u for u in story.units}
    segments = tuple({'story_id': story.story_id, 'domain': story.domain,
                      'speaker': 'Host A' if i == 0 else 'Host B',
                      'chapter_title': story.source_title, 'evidence_unit_ids': [unit_id],
                      'text': f'{"Source excerpt:" if i == 0 else "Further excerpt:"} "{known[unit_id].text}"'}
                     for i, unit_id in enumerate(accepted))
    if sum(len(s['text'].split()) for s in segments) > 60:
        raise ValueError('Story exceeds spoken word budget')
    return segments


def _matches_with_timing(actual, expected):
    if not isinstance(actual, dict) or not set(expected) <= set(actual):
        return False
    if set(actual) - set(expected) - _TIMING_FIELDS:
        return False
    if any(actual[k] != v for k, v in expected.items()):
        return False
    for key in set(actual) - set(expected):
        value = actual[key]
        if key == 'time':
            if not isinstance(value, str) or not re.fullmatch(r'\d+:\d{2}', value):
                return False
        elif type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return False
    return True


def validate_story_episode(episode: dict) -> tuple[bool, str]:
    """Check exact narration, ordered chapter identities and citations; never repair."""
    try:
        if not isinstance(episode, dict) or 'story_manifest' not in episode:
            raise ValueError('Missing story manifest')
        manifest = manifest_from_dict(episode['story_manifest'])
        if not manifest.stories:
            raise ValueError('No stories to publish')
        segments = [seg for story in manifest.stories for seg in render_story_segments(story)]
        chapters = [{'story_id': s.story_id, 'domain': s.domain, 'title': s.source_title,
                     'source_name': s.source_name, 'source_url': s.source_url} for s in manifest.stories]
        for field, expected in (('script_segments', segments), ('chapters', chapters)):
            actual = episode.get(field)
            if (not isinstance(actual, list) or len(actual) != len(expected)
                    or any((a != e if field == 'script_segments' else not _matches_with_timing(a, e))
                           for a, e in zip(actual, expected))):
                raise ValueError(f'Exact story {field} mismatch')
        return True, ''
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False, 'Invalid source-bound story contract'


def episode_fingerprint(manifest: StoryManifest) -> str:
    manifest = manifest_from_dict(manifest_to_dict(manifest))
    return _digest({'schema_version': manifest.schema_version, 'selection_cap': manifest.selection_cap,
                    'coverage': [asdict(c) for c in manifest.coverage],
                    'stories': [{'story_id': s.story_id, 'domain': s.domain,
                                 'article_id': s.article_id, 'evidence_digest': s.evidence_digest}
                                for s in manifest.stories]})


def audio_recipe_fingerprint(manifest: StoryManifest, voice_map: dict[str, str]) -> str:
    manifest = manifest_from_dict(manifest_to_dict(manifest))
    if not isinstance(voice_map, dict):
        raise ValueError('Invalid voice map')
    recipe = []
    for story in manifest.stories:
        for segment in render_story_segments(story):
            voice = voice_map.get(segment['speaker'])
            if not isinstance(voice, str) or not voice:
                raise ValueError('Missing story voice')
            recipe.append({'story_id': story.story_id,
                           'evidence_unit_ids': segment['evidence_unit_ids'],
                           'text': segment['text'], 'voice': voice})
    return _digest({'schema_version': manifest.schema_version, 'segments': recipe})


def selected_evidence_context(manifest: StoryManifest) -> dict[str, list[dict]]:
    """Selected excerpts only, in manifest order, with their source identity."""
    manifest = manifest_from_dict(manifest_to_dict(manifest))
    context = {domain: [] for domain in DOMAIN_ORDER}
    for story in manifest.stories:
        render_story_segments(story)  # An unselected snapshot is not usable chat evidence.
        chosen = [u for u in story.units if u.unit_id in story.selected_unit_ids]
        context[story.domain].append({
            'story_id': story.story_id, 'domain': story.domain,
            'title': story.source_title, 'source_name': story.source_name,
            'url': story.source_url,
            'evidence': [{'unit_id': u.unit_id, 'text': u.text} for u in chosen]})
    return context


def require_complete_story_sources(story: dict, evidence_store) -> CompleteStoryEvidence:
    """Resolve new-story inputs only from exact admitted saved body versions.

    This is the TP03 input boundary for later new-story producers. Legacy v1
    manifests and their RSS excerpt reader remain unchanged for retained data.
    A URL, summary, or caller-supplied body is never promoted by this path.
    """
    if (type(story) is not dict or set(story) != {'schema_version', 'story_id', 'sources'}
            or type(story['schema_version']) is not int or story['schema_version'] != 2
            or type(story['story_id']) is not str or not story['story_id'].strip()
            or type(story['sources']) is not list or not story['sources']):
        raise ValueError('New story requires exact saved source versions')
    sources, seen = [], set()
    for reference in story['sources']:
        if (type(reference) is not dict or set(reference) != {'version_id', 'passage_ids'}
                or type(reference['version_id']) is not str
                or type(reference['passage_ids']) is not list
                or not reference['passage_ids']
                or any(type(item) is not str for item in reference['passage_ids'])
                or len(set(reference['passage_ids'])) != len(reference['passage_ids'])
                or reference['version_id'] in seen):
            raise ValueError('Invalid new-story source reference')
        seen.add(reference['version_id'])
        unit = evidence_store.read(reference['version_id'])
        if original_publication_event(unit) is None:
            raise ValueError('New story source lacks supported original publication')
        passages = []
        for passage_id in reference['passage_ids']:
            passage = evidence_store.passage(passage_id)
            if passage.version_id != unit.version_id:
                raise ValueError('Story passage belongs to another source version')
            passages.append(passage)
        sources.append(CompleteStorySource(unit.version_id, unit, tuple(passages)))
    return CompleteStoryEvidence(story['story_id'], tuple(sources))


def require_new_episode_narration_inputs(
    stories: list[dict] | tuple[dict, ...],
    evidence_store,
) -> tuple[CompleteStoryEvidence, ...]:
    """Resolve TP17 v2 multi-article story joins from exact saved SourceUnit versions.

    Allows 1..N admitted SourceUnit versions per story and multiple distinct
    stories in the same domain, while rejecting legacy v1 StoryManifest or
    RSS-excerpt payloads.
    """
    if not isinstance(stories, (list, tuple)) or not stories:
        raise ValueError('New episode narration requires one or more v2 stories')
    if any(type(s) is not dict or 'story_manifest' in s for s in stories):
        raise ValueError('Legacy v1 manifest cannot satisfy new episode narration inputs')
    resolved: list[CompleteStoryEvidence] = []
    seen_story_ids: set[str] = set()
    for story in stories:
        evidence = require_complete_story_sources(story, evidence_store)
        if evidence.story_id in seen_story_ids:
            raise ValueError(f'Duplicate story_id in narration inputs: {evidence.story_id}')
        seen_story_ids.add(evidence.story_id)
        resolved.append(evidence)
    return tuple(resolved)


def validate_new_narration_episode(payload: object) -> tuple[bool, str]:
    """Validate a TP17 one-presenter episode script while rejecting v1 RSS/dual-host payloads."""
    from src.generation.narration import reject_legacy_narration_payload

    return reject_legacy_narration_payload(payload)


def new_narration_recipe_fingerprint(script_or_recipe: object) -> str:
    """Return the verified TP17 NarrationRecipe digest; reject legacy v1 or tampered objects."""
    from src.generation.narration import (
        _compute_narration_recipe_digest,
        _nonempty_safe_str,
        validate_narration_recipe_compatibility,
    )
    from src.generation.narration_contracts import (
        NARRATION_SCHEMA_VERSION,
        NarrationRecipe,
        ValidatedEpisodeScript,
    )

    if isinstance(script_or_recipe, ValidatedEpisodeScript):
        ok, err = validate_narration_recipe_compatibility(script_or_recipe)
        if not ok:
            raise ValueError(f'Invalid v2 narration script: {err}')
        return script_or_recipe.recipe.recipe_digest

    if isinstance(script_or_recipe, NarrationRecipe):
        if (
            type(script_or_recipe.schema_version) is not int
            or script_or_recipe.schema_version != NARRATION_SCHEMA_VERSION
            or not _nonempty_safe_str(script_or_recipe.episode_id)
            or not _nonempty_safe_str(script_or_recipe.presenter_name)
            or not _nonempty_safe_str(script_or_recipe.voice_id)
            or not _nonempty_safe_str(script_or_recipe.generator_id)
            or not _nonempty_safe_str(script_or_recipe.validator_id)
            or not _nonempty_safe_str(script_or_recipe.t57_receipt_digest)
            or not _nonempty_safe_str(script_or_recipe.script_digest)
            or not _nonempty_safe_str(script_or_recipe.recipe_digest)
            or script_or_recipe.recipe_digest != _compute_narration_recipe_digest(script_or_recipe)
        ):
            raise ValueError('Invalid or tampered v2 NarrationRecipe')
        return script_or_recipe.recipe_digest

    raise ValueError('Expected v2 ValidatedEpisodeScript or NarrationRecipe')


def _verify_v2_audio_store_match(
    script: object,
    artifact: object,
    state_store: object,
    *,
    audio_decoder=None,
) -> tuple[bool, str]:
    """Verify script, VersionedMainAudioArtifact, and StateStore bytes/metadata align."""
    from src.audio_contracts import (
        VersionedMainAudioArtifact,
        validate_main_audio_store_metadata,
        validate_versioned_main_audio_artifact,
        verify_script_matches_artifact,
    )
    from src.generation.narration import validate_narration_recipe_compatibility
    from src.generation.narration_contracts import ValidatedEpisodeScript
    from src.tts_engine import reject_legacy_audio_path, verify_decoded_audio_bytes

    try:
        legacy_ok, legacy_err = reject_legacy_audio_path(script)
        if not legacy_ok:
            return False, legacy_err
        if not isinstance(script, ValidatedEpisodeScript):
            return False, 'expected_validated_episode_script'
        script_ok, script_err = validate_narration_recipe_compatibility(script)
        if not script_ok:
            return False, script_err
        if not isinstance(artifact, VersionedMainAudioArtifact):
            return False, 'expected_versioned_main_audio_artifact'
        art_ok, art_err = validate_versioned_main_audio_artifact(artifact)
        if not art_ok:
            return False, art_err
        match_ok, match_err = verify_script_matches_artifact(script, artifact)
        if not match_ok:
            return False, match_err

        if not (hasattr(state_store, 'read_artifact') and callable(getattr(state_store, 'read_artifact'))):
            return False, 'invalid_state_store'

        stored = state_store.read_artifact(artifact.artifact_id)
        if stored is None:
            return False, 'main_audio_artifact_missing_in_state_store'
        stored_bytes, stored_meta = stored
        ver = verify_decoded_audio_bytes(
            stored_bytes,
            expected_sha256=artifact.content_sha256,
            expected_byte_length=artifact.byte_length,
            audio_decoder=audio_decoder,
        )
        if not ver.valid:
            return False, ver.failure_reason or 'stored_audio_decode_failed'
        if abs(ver.duration_seconds - float(artifact.measured_duration_seconds)) > 1e-3:
            return False, 'stored_audio_duration_mismatch'

        meta_ok, meta_err, stored_artifact = validate_main_audio_store_metadata(
            stored_meta,
            expected_episode_id=artifact.episode_id,
            expected_artifact_id=artifact.artifact_id,
            audio_bytes=stored_bytes,
        )
        if not meta_ok or stored_artifact is None:
            return False, meta_err or 'stored_audio_metadata_invalid'
        if stored_artifact != artifact:
            return False, 'stored_audio_artifact_mismatch'

        if hasattr(state_store, 'artifact_file') and callable(getattr(state_store, 'artifact_file')):
            blob_path = state_store.artifact_file(artifact.artifact_id)
            if blob_path.is_symlink() or not blob_path.is_file():
                return False, 'stored_audio_blob_file_unavailable'
        if hasattr(state_store, '_db') and state_store._db is not None:
            row = state_store._db.execute(
                'SELECT kind FROM artifacts WHERE artifact_id = ?',
                (artifact.artifact_id,),
            ).fetchone()
            if row is None or row[0] != 'main_audio':
                return False, 'stored_artifact_kind_not_main_audio'

        return True, ''
    except Exception as exc:
        return False, f'v2_audio_store_check_failed:{type(exc).__name__}'


def bind_episode_main_audio_publication(
    script: object,
    artifact: object,
    state_store: object,
    *,
    audio_decoder=None,
):
    """Create a verified E03 V2AudioPublicationBinding before episode publication."""
    from src.audio_contracts import (
        V2_PUBLICATION_BINDING_SCHEMA_VERSION,
        V2AudioPublicationBinding,
        VersionedMainAudioArtifact,
        compute_v2_publication_binding_digest,
    )

    ok, err = _verify_v2_audio_store_match(
        script,
        artifact,
        state_store,
        audio_decoder=audio_decoder,
    )
    if not ok:
        raise ValueError(err)
    assert isinstance(artifact, VersionedMainAudioArtifact)

    draft = V2AudioPublicationBinding(
        schema_version=V2_PUBLICATION_BINDING_SCHEMA_VERSION,
        episode_id=artifact.episode_id,
        artifact_id=artifact.artifact_id,
        version_tag=artifact.version_tag,
        presenter_name=artifact.recipe.presenter_name,
        voice_id=artifact.recipe.voice_id,
        script_digest=artifact.recipe.script_digest,
        narration_recipe_digest=artifact.recipe.narration_recipe_digest,
        audio_recipe_digest=artifact.recipe.recipe_digest,
        tts_pin_digest=artifact.recipe.tts_pin_digest,
        content_sha256=artifact.content_sha256,
        byte_length=artifact.byte_length,
        measured_duration_seconds=artifact.measured_duration_seconds,
        duration_display=artifact.duration_display,
        cue_status=artifact.cue_contract.status,
        seeks_enabled=artifact.cue_contract.seeks_enabled,
        cue_contract_digest=artifact.cue_contract_digest,
        artifact_digest=artifact.artifact_digest,
        bound_unit_versions=artifact.recipe.bound_unit_versions,
        chapters=artifact.cue_contract.chapters,
        binding_digest='',
    )
    return replace(draft, binding_digest=compute_v2_publication_binding_digest(draft))


def validate_v2_audio_publication_binding(
    binding: object,
    *,
    script: object,
    state_store: object,
    audio_decoder=None,
) -> tuple[bool, str]:
    """Verify V2AudioPublicationBinding matches script, recipes, cues, and StateStore."""
    from src.audio_contracts import (
        V2_PUBLICATION_BINDING_SCHEMA_VERSION,
        V2AudioPublicationBinding,
        compute_v2_publication_binding_digest,
        is_sha256_hex,
        validate_main_audio_store_metadata,
    )

    try:
        if not isinstance(binding, V2AudioPublicationBinding):
            return False, 'invalid_v2_audio_publication_binding_type'
        if type(binding.schema_version) is not int or binding.schema_version != V2_PUBLICATION_BINDING_SCHEMA_VERSION:
            return False, 'invalid_v2_audio_publication_binding_schema'
        if not is_sha256_hex(binding.binding_digest):
            return False, 'invalid_v2_audio_publication_binding_digest'
        if binding.binding_digest != compute_v2_publication_binding_digest(binding):
            return False, 'v2_audio_publication_binding_digest_mismatch'
        if not (hasattr(state_store, 'read_artifact') and callable(getattr(state_store, 'read_artifact'))):
            return False, 'invalid_state_store'

        stored = state_store.read_artifact(binding.artifact_id)
        if stored is None:
            return False, 'main_audio_artifact_missing_in_state_store'
        stored_bytes, stored_meta = stored
        meta_ok, meta_err, stored_artifact = validate_main_audio_store_metadata(
            stored_meta,
            expected_episode_id=binding.episode_id,
            expected_artifact_id=binding.artifact_id,
            audio_bytes=stored_bytes,
        )
        if not meta_ok or stored_artifact is None:
            return False, meta_err or 'stored_audio_metadata_invalid'

        match_ok, match_err = _verify_v2_audio_store_match(
            script,
            stored_artifact,
            state_store,
            audio_decoder=audio_decoder,
        )
        if not match_ok:
            return False, match_err

        if (
            binding.episode_id != stored_artifact.episode_id
            or binding.artifact_id != stored_artifact.artifact_id
            or binding.version_tag != stored_artifact.version_tag
            or binding.presenter_name != stored_artifact.recipe.presenter_name
            or binding.voice_id != stored_artifact.recipe.voice_id
            or binding.script_digest != stored_artifact.recipe.script_digest
            or binding.narration_recipe_digest != stored_artifact.recipe.narration_recipe_digest
            or binding.audio_recipe_digest != stored_artifact.recipe.recipe_digest
            or binding.tts_pin_digest != stored_artifact.recipe.tts_pin_digest
            or binding.content_sha256 != stored_artifact.content_sha256
            or binding.byte_length != stored_artifact.byte_length
            or abs(float(binding.measured_duration_seconds) - float(stored_artifact.measured_duration_seconds)) > 1e-6
            or binding.duration_display != stored_artifact.duration_display
            or binding.cue_status != stored_artifact.cue_contract.status
            or binding.seeks_enabled is not stored_artifact.cue_contract.seeks_enabled
            or binding.cue_contract_digest != stored_artifact.cue_contract_digest
            or binding.artifact_digest != stored_artifact.artifact_digest
            or binding.bound_unit_versions != stored_artifact.recipe.bound_unit_versions
            or binding.chapters != stored_artifact.cue_contract.chapters
        ):
            return False, 'v2_audio_publication_binding_store_mismatch'

        return True, ''
    except Exception as exc:
        return False, f'v2_audio_publication_binding_error:{type(exc).__name__}'
