"""TP35 profile-bound native-text paper structure and admission recheck.

Only a fixed, independently reviewed page manifest may define completeness.
Neither PDF metadata nor a parser's own page count is an oracle.
"""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import re
import unicodedata

from src.acquisition.pdf import PdfExtractionResult, extract_pdf
from src.evidence_contracts import (BlockRelation, SourceBlock, SourceLocator,
                                    SourceMember, TableCell, TableGrid)


_SIMPLE_FORMULA = re.compile(
    r"Formula: [A-Za-z][A-Za-z0-9_]* = [A-Za-z][A-Za-z0-9_]* [*+/-] "
    r"[A-Za-z][A-Za-z0-9_]*; [\x20-\x7E]+\Z")
_UNREVIEWED_CAPTION = re.compile(
    r"^(?:Table|Figure|Fig\.?|Listing|Algorithm|Code)"
    r"(?:(?:\s+[A-Za-z]?\d+(?:\.\d+)*)(?:\s*[:.\-–—]|\s+)|\s*[:.\-–—])",
    re.IGNORECASE,
)
_UNREVIEWED_CODE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_.]*\("
    r"|^(?:def|class|async\s+def|import|return|SELECT|INSERT|UPDATE|DELETE|CREATE|DROP)\s+\S"
    r"|^from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import\s+\S"
    r"|^(?:if|elif|for|while|with|try|except|finally)\b.*:\s*$"
    r"|^\$\s+\S"
    r"|[`{}]|->|=>|::|:=|//|/\*|\*/|;\s*$"
)


@dataclass(frozen=True)
class PaperStructureResult:
    reason: str
    blocks: tuple[SourceBlock, ...] = ()
    page_members: tuple[SourceMember, ...] = ()
    member_bytes: tuple[bytes, ...] = ()
    source_structure_ref: str = ""


def _valid_rules(rules):
    required = {
            "revision", "expected_pages", "publisher_line", "title_line",
            "publication_prefix", "required_sections", "page_labels", "expected_tables",
            "expected_table_rows", "heading_lines", "qualification_links", "formula_policy"}
    optional = {"code_prefixes", "table_caption_links"}
    if type(rules) is not dict or not required <= set(rules) or set(rules) - required - optional:
        return False
    if any(type(rules[k]) is not str or not rules[k].strip()
           for k in ("revision", "publisher_line", "title_line", "publication_prefix")):
        return False
    n = rules["expected_pages"]
    if type(n) is not int or not 1 <= n <= 32:
        return False
    if (type(rules["page_labels"]) is not list or len(rules["page_labels"]) != n
            or any(x is not None and (type(x) is not str or not x.strip())
                   for x in rules["page_labels"])):
        return False
    if (type(rules["required_sections"]) is not list
            or not rules["required_sections"]
            or any(type(x) is not str or not x.strip() for x in rules["required_sections"])
            or len(set(rules["required_sections"])) != len(rules["required_sections"])):
        return False
    if (type(rules["expected_tables"]) is not list or len(rules["expected_tables"]) > 20
            or any(type(headers) is not list or not 2 <= len(headers) <= 20
                   or any(type(x) is not str or not x.strip() for x in headers)
                   for headers in rules["expected_tables"])):
        return False
    if (type(rules["expected_table_rows"]) is not list
            or len(rules["expected_table_rows"]) != len(rules["expected_tables"])
            or any(type(count) is not int or not 2 <= count <= 100
                   for count in rules["expected_table_rows"])):
        return False
    if (type(rules["heading_lines"]) is not list
            or any(type(x) is not str or not x.strip() for x in rules["heading_lines"])
            or len(set(rules["heading_lines"])) != len(rules["heading_lines"])):
        return False
    if (type(rules["qualification_links"]) is not list
            or len(rules["qualification_links"]) > len(rules["required_sections"])):
        return False
    seen = set()
    for link in rules["qualification_links"]:
        if (type(link) is not dict or set(link) != {"prefix", "target"}
                or type(link["prefix"]) is not str
                or link["prefix"] not in rules["required_sections"]
                or link["prefix"] in seen or type(link["target"]) is not str):
            return False
        seen.add(link["prefix"])
        target = link["target"]
        if target.startswith("table:"):
            index = target[6:]
            if (not index.isascii() or not index.isdecimal() or len(index) > 2
                    or not 1 <= int(index) <= len(rules["expected_tables"])):
                return False
        elif target.startswith("section:"):
            if (target[8:] not in rules["required_sections"]
                    or target[8:] == link["prefix"]):
                return False
        else:
            return False
    if rules["formula_policy"] not in ("none", "simple_ascii"):
        return False
    code_prefixes = rules.get("code_prefixes", [])
    caption_links = rules.get("table_caption_links", [])
    if (type(code_prefixes) is not list or len(code_prefixes) > 20
            or any(type(prefix) is not str or not prefix.strip() for prefix in code_prefixes)
            or len(set(code_prefixes)) != len(code_prefixes)):
        return False
    if type(caption_links) is not list or len(caption_links) > len(rules["expected_tables"]):
        return False
    seen_captions, seen_targets = set(), set()
    for link in caption_links:
        if (type(link) is not dict or set(link) != {"prefix", "target"}
                or type(link["prefix"]) is not str or not link["prefix"].strip()
                or type(link["target"]) is not str or not link["target"].startswith("table:")
                or link["prefix"] in seen_captions or link["target"] in seen_targets):
            return False
        index = link["target"][6:]
        if (not index.isascii() or not index.isdecimal() or len(index) > 2
                or not 1 <= int(index) <= len(rules["expected_tables"])):
            return False
        seen_captions.add(link["prefix"])
        seen_targets.add(link["target"])
    return True


def _table(grid):
    cells = tuple(TableCell(row, column, 1, 1, text,
                            "header" if row == 0 else "data")
                  for row, line in enumerate(grid) for column, text in enumerate(line))
    text = "\n".join(" | ".join(line) for line in grid)
    return text, TableGrid(len(grid), len(grid[0]), cells)


def inspect_paper_structure(parsed: PdfExtractionResult, rules) -> PaperStructureResult:
    """Check full structural evidence against a fixed, independent profile."""
    if not _valid_rules(rules):
        return PaperStructureResult("unreviewed_rules")
    if not isinstance(parsed, PdfExtractionResult) or parsed.reason != "complete":
        return PaperStructureResult(getattr(parsed, "reason", "invalid_pdf"))
    if len(parsed.pages) != rules["expected_pages"]:
        return PaperStructureResult("missing_page")
    code_prefixes = tuple(rules.get("code_prefixes", ()))
    all_lines = []
    for expected_number, page in enumerate(parsed.pages, 1):
        if page.number != expected_number:
            return PaperStructureResult("missing_page")
        lines = [line.strip() for line in page.text.splitlines() if line.strip()]
        if lines != [region[0].strip() for region in page.regions]:
            return PaperStructureResult("parser_disagreement")
        label = rules["page_labels"][page.number - 1]
        if label is not None and lines.count(label) != 1:
            return PaperStructureResult("missing_page")
        for line in lines:
            if line.startswith("Formula:"):
                if (rules["formula_policy"] != "simple_ascii"
                        or not _SIMPLE_FORMULA.fullmatch(line)):
                    return PaperStructureResult("visual_context_unverified")
            elif code_prefixes and line.startswith(code_prefixes):
                if any(unicodedata.category(char) in {"Sm", "No"} and ord(char) > 127
                       for char in line):
                    return PaperStructureResult("visual_context_unverified")
            elif ("=" in line or any(unicodedata.category(char) in {"Sm", "No"}
                                     for char in line)):
                return PaperStructureResult("visual_context_unverified")
        all_lines.extend(lines)
    if (all_lines.count(rules["publisher_line"]) != 1
            or all_lines.count(rules["title_line"]) != 1
            or sum(line.startswith(rules["publication_prefix"]) for line in all_lines) != 1):
        return PaperStructureResult("wrong_identity")
    section_positions = []
    for prefix in rules["required_sections"]:
        positions = [index for index, line in enumerate(all_lines) if line.startswith(prefix)]
        if len(positions) != 1:
            return PaperStructureResult("incomplete_paper")
        section_positions.append(positions[0])
    if section_positions != sorted(section_positions):
        return PaperStructureResult("wrong_body")
    if any(all_lines.count(line) != 1 for line in rules["heading_lines"]):
        return PaperStructureResult("incomplete_paper")
    all_tables = [grid for page in parsed.pages for grid in page.tables]
    if (len(all_tables) != len(rules["expected_tables"])
            or any(not grid or list(grid[0]) != expected
                   or len(grid) != expected_rows
                   for grid, expected, expected_rows in zip(
                       all_tables, rules["expected_tables"], rules["expected_table_rows"]))):
        return PaperStructureResult("wrong_body")
    blocks, members, member_bytes = [], [], []
    table_ids = {}
    table_seen = {}
    section_ids = {}
    qualification_ids = {}
    caption_ids = {}
    code_seen = Counter()
    table_offset = 0
    qualification_rules = {link["prefix"]: link["target"]
                           for link in rules["qualification_links"]}
    caption_rules = {link["prefix"]: link["target"]
                     for link in rules.get("table_caption_links", [])}
    for page in parsed.pages:
        page_bytes = page.text.encode("utf-8")
        member_bytes.append(page_bytes)
        members.append(SourceMember(f"page-{page.number}", "page", str(page.number),
                                    hashlib.sha256(page_bytes).hexdigest()))
        if len(page.tables) != len(page.table_boxes):
            return PaperStructureResult("parser_disagreement")
        for text, x0, y0, x1, y1 in page.regions:
            text = text.strip()
            if rules["page_labels"][page.number - 1] == text:
                continue
            containing = [index for index, box in enumerate(page.table_boxes)
                          if x0 >= box[0] - 1 and y0 >= box[1] - 1
                          and x1 <= box[2] + 1 and y1 <= box[3] + 1]
            if len(containing) > 1:
                return PaperStructureResult("unresolved_table")
            if containing:
                index = containing[0]
                grid = page.tables[index]
                table_lines = {" ".join(" ".join(row).split()) for row in grid}
                if " ".join(text.split()) not in table_lines:
                    return PaperStructureResult("unresolved_table")
                global_index = table_offset + index + 1
                table_seen.setdefault(global_index, []).append(" ".join(text.split()))
                if global_index not in table_ids:
                    table_text, table_structure = _table(grid)
                    table_id = f"pdf-b{len(blocks) + 1}"
                    table_ids[global_index] = table_id
                    blocks.append(SourceBlock(table_id, "table", table_text,
                        SourceLocator("pdf", {"page": page.number,
                            "region": f"{x0},{y0},{x1},{y1}"}), table_structure))
                continue
            block_id = f"pdf-b{len(blocks) + 1}"
            matching_sections = [prefix for prefix in rules["required_sections"]
                                 if text.startswith(prefix)]
            if len(matching_sections) > 1:
                return PaperStructureResult("unreviewed_rules")
            if matching_sections:
                section_ids[matching_sections[0]] = block_id
            qualifiers = [prefix for prefix in qualification_rules if text.startswith(prefix)]
            captions = [prefix for prefix in caption_rules if text.startswith(prefix)]
            codes = [prefix for prefix in rules.get("code_prefixes", [])
                     if text.startswith(prefix)]
            if len(captions) + len(codes) > 1:
                return PaperStructureResult("unreviewed_rules")
            if (not captions and not codes and not text.startswith("Formula:")
                    and (_UNREVIEWED_CAPTION.match(text)
                         or _UNREVIEWED_CODE.search(text))):
                return PaperStructureResult("unresolved_structure")
            if len(qualifiers) > 1 or (qualifiers and (captions or codes)):
                return PaperStructureResult("unreviewed_rules")
            if (text.startswith(("Qualification:", "Limitation:", "Limitations:"))
                    and not qualifiers):
                return PaperStructureResult("unresolved_qualification")
            kind = ("caption" if captions else "code" if codes else
                    "heading" if text in (rules["publisher_line"], rules["title_line"])
                    or text in rules["heading_lines"] else "formula"
                    if text.startswith("Formula:") else "qualification" if qualifiers
                    else "paragraph")
            if captions:
                if captions[0] in caption_ids:
                    return PaperStructureResult("unresolved_structure")
                caption_ids[captions[0]] = block_id
            if codes:
                code_seen[codes[0]] += 1
            if qualifiers:
                qualification_ids[qualifiers[0]] = block_id
                kind = "paragraph"  # add the checked relation after all target IDs exist
            blocks.append(SourceBlock(block_id, kind, text,
                SourceLocator("pdf", {"page": page.number,
                    "region": f"{x0},{y0},{x1},{y1}"})))
        for index, grid in enumerate(page.tables, table_offset + 1):
            expected_rows = [" ".join(" ".join(row).split()) for row in grid]
            if Counter(table_seen.get(index, [])) != Counter(expected_rows):
                return PaperStructureResult("unresolved_table")
        table_offset += len(page.tables)
    if len(table_ids) != len(all_tables):
        return PaperStructureResult("unresolved_table")
    if set(section_ids) != set(rules["required_sections"]):
        return PaperStructureResult("incomplete_paper")
    if len(qualification_ids) != len(qualification_rules):
        return PaperStructureResult("incomplete_paper")
    if (len(caption_ids) != len(caption_rules)
            or set(code_seen) != set(rules.get("code_prefixes", []))):
        return PaperStructureResult("incomplete_paper")
    relation_targets = {}
    for prefix, target in qualification_rules.items():
        target_id = (table_ids.get(int(target[6:])) if target.startswith("table:")
                     else section_ids.get(target[8:]))
        if target_id is None:
            return PaperStructureResult("incomplete_paper")
        relation_targets[qualification_ids[prefix]] = target_id
    caption_targets = {}
    for prefix, target in caption_rules.items():
        target_id = table_ids.get(int(target[6:]))
        if target_id is None:
            return PaperStructureResult("incomplete_paper")
        caption_targets[caption_ids[prefix]] = target_id
    blocks = [SourceBlock(block.block_id, "qualification", block.text,
              block.source_locator, None,
              (BlockRelation("qualifies", relation_targets[block.block_id]),))
              if block.block_id in relation_targets else
              SourceBlock(block.block_id, "caption", block.text,
                  block.source_locator, None,
                  (BlockRelation("caption_of", caption_targets[block.block_id]),))
              if block.block_id in caption_targets else block for block in blocks]
    return PaperStructureResult("complete", tuple(blocks), tuple(members),
        tuple(member_bytes), f"pdf:pages:{rules['expected_pages']}:rules:{rules['revision']}")


def validate_source_structure(profile, unit, raw_representation, members):
    """Reparse the retained PDF and compare every admitted block and page."""
    rules = profile.get("pdf_rules") if type(profile) is dict else None
    if not _valid_rules(rules) or rules["revision"] != profile.get("structural_rule_revision"):
        return {"decision": "unreviewed_rules"}
    try:
        headers = json.loads(unit.acquisition.safe_header_evidence)
    except (TypeError, ValueError):
        return {"decision": "invalid_headers"}
    if (unit.acquisition.decoding != "binary" or type(headers) is not dict
            or type(headers.get("content-type")) is not str
            or headers["content-type"].lower().split(";", 1)[0].strip()
               != "application/pdf"):
        return {"decision": "invalid_headers"}
    parsed = extract_pdf(raw_representation, expected_pages=rules["expected_pages"])
    checked = inspect_paper_structure(parsed, rules)
    if (checked.reason != "complete" or unit.blocks != checked.blocks
            or tuple(members) != checked.member_bytes
            or tuple(unit.acquisition.members) != checked.page_members):
        return {"decision": "incomplete"}
    date_rules = profile.get("date_rules")
    if (type(date_rules) is not dict
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("expected_pages") != rules["expected_pages"]
            or date_rules.get("publisher_line") != rules["publisher_line"]
            or date_rules.get("publication_prefix") != rules["publication_prefix"]):
        return {"decision": "unreviewed_rules"}
    first_lines = [line.strip() for line in parsed.pages[0].text.splitlines() if line.strip()]
    if (len(first_lines) < 3 or first_lines[0] != rules["publisher_line"]
            or first_lines[1] != rules["title_line"]
            or not first_lines[2].startswith(rules["publication_prefix"])):
        return {"decision": "date_mismatch"}
    date_line = first_lines[2]
    event = next((event for event in unit.publication.events
        if event.event_type == "publisher_publication"), None)
    if (date_line is None or event is None or event.status != "known"
            or event.raw_value != date_line[len(rules["publication_prefix"]):].strip()
            or event.source_location != "pdf:page:1:line:3"
            or event.owner != profile["publisher_host"]):
        return {"decision": "date_mismatch"}
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    return {"decision": "complete", "rule_revision": rules["revision"],
        "source_structure_ref": checked.source_structure_ref,
        "source_url": unit.publication.source_url, "unit_scope": unit.unit_scope,
        "raw_sha256": hashlib.sha256(raw_representation).hexdigest(),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "member_ids": [member.member_id for member in checked.page_members],
        "member_sha256s": [hashlib.sha256(value).hexdigest() for value in checked.member_bytes],
        "checks": ["identity", "all_pages", "structure", "visual_meaning"]}
