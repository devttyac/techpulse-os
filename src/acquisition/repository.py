"""TP36 revision-bound repository unit inspection and admission recheck.

Only an explicit, independently reviewed file or document page set at a
resolved immutable commit SHA may pass. A README or sidecar metadata alone
never establishes whole-repository coverage. No git clone, code execution,
or automatic dependency crawling occurs here.
"""

from dataclasses import dataclass
import hashlib
import json
import posixpath
import re
from urllib.parse import urlsplit

from src.evidence_contracts import (BlockRelation, ListPosition, SourceBlock,
                                    SourceLocator, SourceMember)


MAX_RAW_BYTES = 2_000_000
MAX_FILES = 32
MAX_FILE_BYTES = 512_000
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_OBJECT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_RELATIVE_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_DISALLOWED_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+\.)\s+(.+)$")


@dataclass(frozen=True)
class RepositoryUnitResult:
    reason: str
    resolved_commit: str = ""
    blocks: tuple[SourceBlock, ...] = ()
    file_members: tuple[SourceMember, ...] = ()
    member_bytes: tuple[bytes, ...] = ()
    source_structure_ref: str = ""


def _safe_rel_path(path: str) -> bool:
    if (type(path) is not str or not path.strip() or "\x00" in path
            or "\\" in path or path.startswith("/") or path.endswith("/")):
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return posixpath.normpath(path) == path


def _valid_rules(rules) -> bool:
    required = {
        "revision", "repository", "required_paths", "unit_scope_kind",
        "publication_prefix", "max_files", "allow_relative_links",
    }
    optional = {"qualification_prefixes"}
    if type(rules) is not dict or not required <= set(rules) or set(rules) - required - optional:
        return False
    if any(type(rules[k]) is not str or not rules[k].strip()
           for k in ("revision", "repository", "publication_prefix")):
        return False
    if rules["unit_scope_kind"] not in ("file_unit", "file_set"):
        return False
    max_files = rules["max_files"]
    if type(max_files) is not int or not 1 <= max_files <= MAX_FILES:
        return False
    paths = rules["required_paths"]
    if (type(paths) is not list or not paths or len(paths) > max_files
            or any(not _safe_rel_path(p) for p in paths)
            or len(set(paths)) != len(paths)):
        return False
    if rules["unit_scope_kind"] == "file_unit" and len(paths) != 1:
        return False
    if type(rules["allow_relative_links"]) is not bool:
        return False
    qual_prefixes = rules.get("qualification_prefixes", [])
    if (type(qual_prefixes) is not list or len(qual_prefixes) > 10
            or any(type(p) is not str or not p.strip() for p in qual_prefixes)
            or len(set(qual_prefixes)) != len(qual_prefixes)):
        return False
    return True


def _validate_relative_links(text: str, current_path: str, declared_paths: set[str],
                             allow_relative: bool) -> bool:
    current_dir = posixpath.dirname(current_path)
    for _, target in _RELATIVE_LINK.findall(text):
        cleaned = target.split("#", 1)[0].split("?", 1)[0]
        if not cleaned:
            continue
        if _DISALLOWED_URL_SCHEME.match(cleaned):
            try:
                scheme = urlsplit(cleaned).scheme.lower()
            except ValueError:
                return False
            if scheme not in ("http", "https"):
                return False
            continue
        if cleaned.startswith("//") or cleaned.startswith("/"):
            return False
        if not allow_relative:
            return False
        resolved = posixpath.normpath(posixpath.join(current_dir, cleaned))
        if resolved.startswith("..") or resolved not in declared_paths:
            return False
    return True


def _parse_markdown_blocks(path: str, commit: str, content: str, start_block_index: int,
                           declared_paths: set[str], allow_relative: bool,
                           qual_prefixes: tuple[str, ...]):
    lines = content.splitlines()
    blocks = []
    idx = 0
    list_counter = 0
    in_code = False
    code_start = 0
    code_lines = []
    last_claim_id = None

    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_code:
                in_code = True
                code_start = idx + 1
                code_lines = [line]
            else:
                code_lines.append(line)
                block_id = f"repo-b{start_block_index + len(blocks) + 1}"
                blocks.append(SourceBlock(
                    block_id, "code", "\n".join(code_lines),
                    SourceLocator("repository", {
                        "commit": commit, "path": path,
                        "start_line": code_start, "end_line": idx + 1,
                    }),
                ))
                last_claim_id = block_id
                in_code = False
                code_lines = []
            idx += 1
            continue
        if in_code:
            code_lines.append(line)
            idx += 1
            continue
        if not stripped:
            idx += 1
            continue
        if not _validate_relative_links(stripped, path, declared_paths, allow_relative):
            return None, "unresolved_relative_link"
        list_match = _LIST_ITEM.match(stripped)
        if list_match:
            list_counter += 1
            list_id = f"repo-list-{path.replace('/', '-')}-{list_counter}"
            ordinal = 0
            while idx < len(lines):
                item_stripped = lines[idx].strip()
                item_match = _LIST_ITEM.match(item_stripped)
                if not item_match:
                    break
                if not _validate_relative_links(item_stripped, path, declared_paths, allow_relative):
                    return None, "unresolved_relative_link"
                ordinal += 1
                block_id = f"repo-b{start_block_index + len(blocks) + 1}"
                blocks.append(SourceBlock(
                    block_id, "list", item_match.group(1).strip(),
                    SourceLocator("repository", {
                        "commit": commit, "path": path,
                        "start_line": idx + 1, "end_line": idx + 1,
                    }),
                    ListPosition(0, ordinal, None, list_id),
                ))
                last_claim_id = block_id
                idx += 1
            continue
        block_id = f"repo-b{start_block_index + len(blocks) + 1}"
        if stripped.startswith("#"):
            text = stripped.lstrip("#").strip()
            if not text:
                return None, "malformed_repository_content"
            blocks.append(SourceBlock(
                block_id, "heading", text,
                SourceLocator("repository", {
                    "commit": commit, "path": path,
                    "start_line": idx + 1, "end_line": idx + 1,
                }),
            ))
            last_claim_id = block_id
        elif qual_prefixes and stripped.startswith(qual_prefixes):
            if last_claim_id is None:
                return None, "unresolved_qualification"
            blocks.append(SourceBlock(
                block_id, "qualification", stripped,
                SourceLocator("repository", {
                    "commit": commit, "path": path,
                    "start_line": idx + 1, "end_line": idx + 1,
                }),
                None,
                (BlockRelation("qualifies", last_claim_id),),
            ))
        else:
            blocks.append(SourceBlock(
                block_id, "paragraph", stripped,
                SourceLocator("repository", {
                    "commit": commit, "path": path,
                    "start_line": idx + 1, "end_line": idx + 1,
                }),
            ))
            last_claim_id = block_id
        idx += 1

    if in_code:
        return None, "truncated_repository_content"
    if not blocks:
        return None, "empty_repository_file"
    return blocks, "complete"


def inspect_repository_unit(raw_representation: bytes, rules) -> RepositoryUnitResult:
    """Validate a revision-bound repository payload against fixed profile rules."""
    if not _valid_rules(rules):
        return RepositoryUnitResult("unreviewed_rules")
    if type(raw_representation) is not bytes or not raw_representation:
        return RepositoryUnitResult("invalid_repository_payload")
    if len(raw_representation) > MAX_RAW_BYTES:
        return RepositoryUnitResult("oversize_repository_unit")
    try:
        payload = json.loads(raw_representation.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return RepositoryUnitResult("invalid_repository_payload")
    if type(payload) is not dict:
        return RepositoryUnitResult("invalid_repository_payload")
    if payload.get("api_limited") is True or payload.get("truncated") is True:
        return RepositoryUnitResult("api_limit_or_truncated")
    if payload.get("sidecar_only") is True:
        return RepositoryUnitResult("sidecar_only_rejected")
    if payload.get("repository") != rules["repository"]:
        return RepositoryUnitResult("wrong_identity")
    commit = payload.get("resolved_commit")
    requested_ref = payload.get("requested_ref")
    if (type(commit) is not str or not _COMMIT_SHA.fullmatch(commit)
            or payload.get("revision_mutable") is True
            or (requested_ref is not None and (type(requested_ref) is not str or not requested_ref.strip()))):
        return RepositoryUnitResult("mutable_or_unresolved_revision")
    recheck_commit = payload.get("rechecked_commit")
    if recheck_commit is not None and recheck_commit != commit:
        return RepositoryUnitResult("revision_changed")
    files = payload.get("files")
    if type(files) is not list or not files or len(files) > rules["max_files"]:
        return RepositoryUnitResult("incomplete_repository_unit")

    declared_paths = set(rules["required_paths"])
    by_path = {}
    for entry in files:
        if type(entry) is not dict:
            return RepositoryUnitResult("invalid_repository_payload")
        path = entry.get("path")
        if not _safe_rel_path(path) or path in by_path:
            return RepositoryUnitResult("invalid_repository_payload")
        if entry.get("truncated") is True or entry.get("partial") is True:
            return RepositoryUnitResult("api_limit_or_truncated")
        if entry.get("commit") != commit:
            return RepositoryUnitResult("revision_changed")
        upstream_sha = entry.get("upstream_object_sha")
        content = entry.get("content")
        if (type(upstream_sha) is not str or not _OBJECT_SHA.fullmatch(upstream_sha)
                or type(content) is not str or not content.strip()
                or "\x00" in content):
            return RepositoryUnitResult("incomplete_repository_unit")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            return RepositoryUnitResult("oversize_repository_unit")
        by_path[path] = (entry, encoded)

    if set(by_path) != declared_paths:
        return RepositoryUnitResult("incomplete_repository_unit")

    blocks = []
    members = []
    member_bytes = []
    qual_prefixes = tuple(rules.get("qualification_prefixes", ()))
    for index, path in enumerate(rules["required_paths"], 1):
        entry, encoded = by_path[path]
        upstream_sha = entry["upstream_object_sha"]
        local_sha = hashlib.sha256(encoded).hexdigest()
        member_id = f"file-{index}"
        members.append(SourceMember(
            member_id, "file", f"{commit}:{path}:object={upstream_sha}", local_sha,
        ))
        member_bytes.append(encoded)
        file_blocks, status = _parse_markdown_blocks(
            path, commit, entry["content"], len(blocks),
            declared_paths, rules["allow_relative_links"], qual_prefixes,
        )
        if status != "complete":
            return RepositoryUnitResult(status)
        blocks.extend(file_blocks)

    return RepositoryUnitResult(
        "complete",
        commit,
        tuple(blocks),
        tuple(members),
        tuple(member_bytes),
        f"repository:{rules['repository']}@{commit}:rules:{rules['revision']}",
    )


def validate_source_structure(profile, unit, raw_representation, members):
    """Reparse retained repository payload and compare every block and member."""
    rules = profile.get("repository_rules") if type(profile) is dict else None
    if not _valid_rules(rules) or rules["revision"] != profile.get("structural_rule_revision"):
        return {"decision": "unreviewed_rules"}
    try:
        headers = json.loads(unit.acquisition.safe_header_evidence)
    except (TypeError, ValueError):
        return {"decision": "invalid_headers"}
    if (type(headers) is not dict or type(headers.get("content-type")) is not str
            or headers["content-type"].lower().split(";", 1)[0].strip() != "application/json"):
        return {"decision": "invalid_headers"}
    checked = inspect_repository_unit(raw_representation, rules)
    if (checked.reason != "complete" or unit.blocks != checked.blocks
            or tuple(members) != checked.member_bytes
            or tuple(unit.acquisition.members) != checked.file_members):
        return {"decision": "incomplete"}
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(date_rules) is not dict
            or type(date_rule_rev) is not str or not date_rule_rev.strip()
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("repository") != rules["repository"]
            or date_rules.get("primary_path") != rules["required_paths"][0]
            or date_rules.get("publication_prefix") != rules["publication_prefix"]):
        return {"decision": "unreviewed_rules"}
    payload = json.loads(raw_representation.decode("utf-8"))
    primary_path = rules["required_paths"][0]
    primary_entry = next((e for e in payload["files"] if e.get("path") == primary_path), None)
    prefix = rules["publication_prefix"]
    matches = [
        (idx, line.strip()[len(prefix):].strip())
        for idx, line in enumerate(primary_entry["content"].splitlines(), 1)
        if line.strip().startswith(prefix)
    ] if primary_entry is not None else []
    event = next((e for e in unit.publication.events
                  if e.event_type == "publisher_publication"), None)
    if (len(matches) != 1 or event is None or event.status != "known"
            or event.owner != profile["publisher_host"]
            or event.raw_value != matches[0][1]
            or event.source_location != f"repository:{checked.resolved_commit}:{primary_path}:line:{matches[0][0]}"):
        return {"decision": "date_mismatch"}
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    return {
        "decision": "complete",
        "rule_revision": rules["revision"],
        "source_structure_ref": checked.source_structure_ref,
        "source_url": unit.publication.source_url,
        "unit_scope": unit.unit_scope,
        "raw_sha256": hashlib.sha256(raw_representation).hexdigest(),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "member_ids": [m.member_id for m in checked.file_members],
        "member_sha256s": [hashlib.sha256(b).hexdigest() for b in checked.member_bytes],
        "checks": ["identity", "resolved_revision", "file_scope", "structure"],
    }
