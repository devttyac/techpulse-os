"""TP36 complete paginated discussion/thread unit inspection and admission recheck.

Preserves root, authors, corrections, parent/reply relations, and complete
cursor chains with post-pagination membership stability verification. Partial
threads, unstable membership, budget-truncated comments, or preview/accepted-
answer-only substitutions are rejected fail-closed.
"""

from dataclasses import dataclass
import hashlib
import json

from src.evidence_contracts import BlockRelation, SourceBlock, SourceLocator, SourceMember


MAX_RAW_BYTES = 2_000_000
MAX_PAGES = 20
MAX_ENTRIES = 200


@dataclass(frozen=True)
class DiscussionUnitResult:
    reason: str
    thread_id: str = ""
    blocks: tuple[SourceBlock, ...] = ()
    cursor_members: tuple[SourceMember, ...] = ()
    member_bytes: tuple[bytes, ...] = ()
    source_structure_ref: str = ""


def _nonempty(value) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _valid_rules(rules) -> bool:
    required = {
        "revision", "community", "thread_id", "max_pages", "max_entries",
        "require_stability_recheck",
    }
    if type(rules) is not dict or set(rules) != required:
        return False
    if any(not _nonempty(rules[k]) for k in ("revision", "community", "thread_id")):
        return False
    if (type(rules["max_pages"]) is not int or not 1 <= rules["max_pages"] <= MAX_PAGES
            or type(rules["max_entries"]) is not int
            or not 1 <= rules["max_entries"] <= MAX_ENTRIES
            or rules["require_stability_recheck"] is not True):
        return False
    return True


def inspect_discussion_unit(raw_representation: bytes, rules) -> DiscussionUnitResult:
    """Validate a complete paginated thread payload against fixed profile rules."""
    if not _valid_rules(rules):
        return DiscussionUnitResult("unreviewed_rules")
    if type(raw_representation) is not bytes or not raw_representation:
        return DiscussionUnitResult("invalid_discussion_payload")
    if len(raw_representation) > MAX_RAW_BYTES:
        return DiscussionUnitResult("oversize_discussion_unit")
    try:
        payload = json.loads(raw_representation.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return DiscussionUnitResult("invalid_discussion_payload")
    if type(payload) is not dict:
        return DiscussionUnitResult("invalid_discussion_payload")
    if (payload.get("preview_only") is True
            or payload.get("accepted_answer_only") is True
            or payload.get("sidecar_only") is True):
        return DiscussionUnitResult("partial_thread_rejected")
    if (payload.get("budget_truncated") is True
            or payload.get("api_limited") is True
            or payload.get("truncated") is True):
        return DiscussionUnitResult("budget_or_api_truncated")
    if (payload.get("community") != rules["community"]
            or payload.get("thread_id") != rules["thread_id"]):
        return DiscussionUnitResult("wrong_identity")

    declared_total = payload.get("declared_total_entries")
    initial_rev = payload.get("thread_revision")
    recheck = payload.get("stability_recheck")
    if (type(declared_total) is not int or declared_total < 1
            or declared_total > rules["max_entries"]
            or not _nonempty(initial_rev)
            or type(recheck) is not dict):
        return DiscussionUnitResult("unstable_or_incomplete_thread")

    pages = payload.get("pages")
    if type(pages) is not list or not pages or len(pages) > rules["max_pages"]:
        return DiscussionUnitResult("incomplete_cursor_chain")

    expected_cursor = None
    seen_cursors = set()
    seen_member_ids = set()
    member_block_ids = {}
    blocks = []
    members = []
    member_bytes = []
    all_entries = []

    for page_index, page in enumerate(pages, 1):
        if type(page) is not dict:
            return DiscussionUnitResult("invalid_discussion_payload")
        cursor = page.get("cursor")
        next_cursor = page.get("next_cursor")
        has_more = page.get("has_more")
        entries = page.get("entries")
        if (not _nonempty(cursor) or cursor in seen_cursors
                or (page_index > 1 and (expected_cursor is None or cursor != expected_cursor))
                or type(has_more) is not bool
                or type(entries) is not list or not entries):
            return DiscussionUnitResult("incomplete_cursor_chain")
        if has_more and not _nonempty(next_cursor):
            return DiscussionUnitResult("incomplete_cursor_chain")
        if not has_more and next_cursor is not None:
            return DiscussionUnitResult("incomplete_cursor_chain")
        seen_cursors.add(cursor)
        expected_cursor = next_cursor

        canonical_page = json.dumps(page, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")
        member_bytes.append(canonical_page)
        members.append(SourceMember(
            f"cursor-{page_index}", "cursor",
            f"cursor:{cursor}:next={next_cursor or 'end'}",
            hashlib.sha256(canonical_page).hexdigest(),
        ))

        for entry in entries:
            if type(entry) is not dict:
                return DiscussionUnitResult("invalid_discussion_payload")
            member_id = entry.get("member_id")
            parent_id = entry.get("parent_id")
            author = entry.get("author")
            body = entry.get("body")
            role = entry.get("role", "reply")
            corrects_id = entry.get("corrects_member_id")
            if (not _nonempty(member_id) or member_id in seen_member_ids
                    or not _nonempty(author) or not _nonempty(body)
                    or role not in ("root", "reply", "correction")):
                return DiscussionUnitResult("invalid_discussion_entry")
            if role == "root" and parent_id is not None:
                return DiscussionUnitResult("invalid_discussion_entry")
            if role != "root" and not _nonempty(parent_id):
                return DiscussionUnitResult("orphan_discussion_reply")
            if role == "correction" and not _nonempty(corrects_id):
                return DiscussionUnitResult("unresolved_correction")
            if role != "correction" and corrects_id is not None:
                return DiscussionUnitResult("invalid_discussion_entry")
            seen_member_ids.add(member_id)
            all_entries.append(entry)

    # Final page must terminate the cursor chain cleanly
    if expected_cursor is not None:
        return DiscussionUnitResult("incomplete_cursor_chain")

    root_entries = [e for e in all_entries if e.get("role") == "root"]
    if len(root_entries) != 1 or all_entries[0].get("role") != "root":
        return DiscussionUnitResult("missing_or_duplicate_root")

    if len(all_entries) != declared_total or len(all_entries) > rules["max_entries"]:
        return DiscussionUnitResult("incomplete_thread_membership")

    # Post-pagination stability and membership recheck
    recheck_rev = recheck.get("thread_revision")
    recheck_total = recheck.get("observed_total_entries")
    recheck_ids = recheck.get("observed_member_ids")
    if (recheck.get("stable") is not True
            or recheck_rev != initial_rev
            or recheck_total != declared_total
            or type(recheck_ids) is not list
            or recheck_ids != [e["member_id"] for e in all_entries]):
        return DiscussionUnitResult("membership_unstable")

    # Verify parent/correction references exist before building blocks
    for entry in all_entries:
        parent_id = entry.get("parent_id")
        if parent_id is not None and (parent_id not in seen_member_ids or parent_id == entry["member_id"]):
            return DiscussionUnitResult("orphan_discussion_reply")
        corrects_id = entry.get("corrects_member_id")
        if corrects_id is not None and (corrects_id not in seen_member_ids or corrects_id == entry["member_id"]):
            return DiscussionUnitResult("unresolved_correction")

    # Assign block IDs in reading order first so relations can resolve deterministically
    for idx, entry in enumerate(all_entries, 1):
        member_block_ids[entry["member_id"]] = f"disc-b{idx}"

    for entry in all_entries:
        member_id = entry["member_id"]
        block_id = member_block_ids[member_id]
        role = entry.get("role", "reply")
        author = entry["author"].strip()
        body = entry["body"].strip()
        locator_details = {"member_id": member_id}
        if entry.get("parent_id") is not None:
            locator_details["parent_id"] = entry["parent_id"]
        if role == "root":
            title = entry.get("title")
            text = f"{title.strip()} — {author}: {body}" if _nonempty(title) else f"{author}: {body}"
            blocks.append(SourceBlock(
                block_id, "paragraph", text,
                SourceLocator("discussion", locator_details),
            ))
        elif role == "correction":
            target_block = member_block_ids[entry["corrects_member_id"]]
            text = f"Correction by {author}: {body}"
            blocks.append(SourceBlock(
                block_id, "qualification", text,
                SourceLocator("discussion", locator_details),
                None,
                (BlockRelation("qualifies", target_block),),
            ))
        else:
            target_block = member_block_ids[entry["parent_id"]]
            text = f"{author}: {body}"
            blocks.append(SourceBlock(
                block_id, "paragraph", text,
                SourceLocator("discussion", locator_details),
                None,
                (BlockRelation("explains", target_block),),
            ))

    return DiscussionUnitResult(
        "complete",
        rules["thread_id"],
        tuple(blocks),
        tuple(members),
        tuple(member_bytes),
        f"discussion:{rules['community']}:{rules['thread_id']}@{initial_rev}:rules:{rules['revision']}",
    )


def validate_source_structure(profile, unit, raw_representation, members):
    """Reparse retained discussion payload and compare every block and cursor page."""
    rules = profile.get("discussion_rules") if type(profile) is dict else None
    if not _valid_rules(rules) or rules["revision"] != profile.get("structural_rule_revision"):
        return {"decision": "unreviewed_rules"}
    try:
        headers = json.loads(unit.acquisition.safe_header_evidence)
    except (TypeError, ValueError):
        return {"decision": "invalid_headers"}
    if (type(headers) is not dict or type(headers.get("content-type")) is not str
            or headers["content-type"].lower().split(";", 1)[0].strip() != "application/json"):
        return {"decision": "invalid_headers"}
    checked = inspect_discussion_unit(raw_representation, rules)
    if (checked.reason != "complete" or unit.blocks != checked.blocks
            or tuple(members) != checked.member_bytes
            or tuple(unit.acquisition.members) != checked.cursor_members):
        return {"decision": "incomplete"}
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(date_rules) is not dict
            or not _nonempty(date_rule_rev)
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("community") != rules["community"]
            or date_rules.get("thread_id") != rules["thread_id"]):
        return {"decision": "unreviewed_rules"}
    payload = json.loads(raw_representation.decode("utf-8"))
    root = payload["pages"][0]["entries"][0]
    published_at = root.get("published_at")
    expected_loc = f"discussion:{rules['community']}:{rules['thread_id']}:root:{root['member_id']}:published_at"
    event = next((e for e in unit.publication.events
                  if e.event_type == "publisher_publication"), None)
    if (not _nonempty(published_at) or event is None or event.status != "known"
            or event.owner != profile["publisher_host"]
            or event.raw_value != published_at.strip()
            or event.source_location != expected_loc):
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
        "member_ids": [m.member_id for m in checked.cursor_members],
        "member_sha256s": [hashlib.sha256(b).hexdigest() for b in checked.member_bytes],
        "checks": ["identity", "cursor_coverage", "membership_stability", "structure"],
    }
