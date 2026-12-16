"""TP27 saved full-article Markdown ZIP export.

Local only: reads complete source units already retained in the StateStore,
renders each as inert Markdown and stages one ZIP for streaming. No network,
no LLM, no seed or fallback data, and no episode-summary text.

Every selected article is leased, read and fully validated before any ZIP byte
is written; any failure rejects the whole archive and leaves no output.
"""

from dataclasses import asdict
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import unicodedata
from urllib.parse import urlparse
import uuid
import zipfile

from src.evidence_contracts import validate_source_unit
from src.evidence_store import EvidenceStore, EvidenceUnavailable
from src.state_store import StateStore, StoreIntegrityError

logger = logging.getLogger("techpulse.article_export")


_EPISODE_ID = re.compile(r"ep-[0-9]+")
_VERSION_ID = re.compile(r"[0-9a-f]{64}")
_UNIT_PREFIX = "source-unit:"
_MEMBER_NAME = re.compile(r"[0-9]{2,}-[a-z0-9-]{1,48}-[0-9a-f]{12}\.md")
_MAX_TABLE_CELLS = 20_000
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


class ArticleExportError(Exception):
    """Safe export failure; ``detail`` never carries paths, secrets or content."""

    def __init__(self, status_code, code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def _fail(code, detail, status=409):
    return ArticleExportError(status, code, detail)


# --------------------------------------------------------------------------
# Text neutralization
# --------------------------------------------------------------------------

_INVISIBLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e"
                        "\u2060-\u2064\u2066-\u206f\ufeff]")
_MD_SPECIAL = re.compile(r"([\\`*_\[\]~|#$%])")
_LINE_LEAD_SPACE = re.compile(r"(?m)^[ ]+")
_LINE_LEAD_MARK = re.compile(r"(?m)^([-+=])")
_LINE_LEAD_ORDERED = re.compile(r"(?m)^([0-9]+)([.)])")


def _clean(value):
    """Plain text with no control, bidi or line-separator surprises."""
    text = value if isinstance(value, str) else ""
    text = text.encode("utf-8", "replace").decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u2028", "\n").replace("\u2029", "\n").replace("\x85", "\n")
    text = text.replace("\t", " ")
    return _INVISIBLE.sub("", text)


def _one_line(value):
    return " ".join(_clean(value).split())


def _inline(value, *, line_start=True, one_line=False):
    """Escape plain text so it cannot become HTML, link, embed or structure."""
    text = _one_line(value) if one_line else _clean(value)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MD_SPECIAL.sub(r"\\\1", text)
    if line_start:
        text = _LINE_LEAD_SPACE.sub("", text)
        text = _LINE_LEAD_MARK.sub(r"\\\1", text)
        text = _LINE_LEAD_ORDERED.sub(r"\1\\\2", text)
    return text


def _scalar(value):
    """JSON-quoted YAML scalar; wikilink brackets are split so they cannot link."""
    text = _one_line(value).replace("[[", "[ [").replace("]]", "] ]")
    return json.dumps(text, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _flow_list(values):
    return "[" + ", ".join(_scalar(item) for item in values) + "]"


def _fence(text):
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _code_block(text, info=""):
    body = _clean(text)
    fence = _fence(body)
    return f"{fence}{info}\n{body}\n{fence}"


def _safe_url(value):
    """Absolute http(s) URL or an empty string (mirrors src.main._safe_url)."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate:
        return ""
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    try:
        if (parsed.scheme.lower() in ("http", "https") and parsed.hostname
                and parsed.username is None and parsed.password is None
                and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in candidate)
                and "\\" not in candidate and (parsed.port is None or 0 < parsed.port <= 65535)):
            return candidate
    except ValueError:
        return ""
    return ""


def _slug(value):
    folded = unicodedata.normalize("NFKD", value if isinstance(value, str) else "")
    ascii_text = folded.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:48].strip("-")


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def _title(unit):
    for block in unit.blocks:
        if block.kind == "heading":
            title = _one_line(block.text)
            if title:
                return title
    return unit.article_id


def _frontmatter(unit):
    publication = unit.publication
    lines = [
        "---",
        f"title: {_scalar(_title(unit))}",
        f"publisher: {_scalar(publication.publisher)}",
        f"source_url: {_scalar(_safe_url(publication.source_url))}",
        f"article_id: {_scalar(unit.article_id)}",
        f"version_id: {_scalar(unit.version_id)}",
        f"source_kind: {_scalar(unit.source_kind)}",
        "publication_events:",
    ]
    for event in publication.events:
        lines += [
            f"  - event_type: {_scalar(event.event_type)}",
            f"    status: {_scalar(event.status)}",
            f"    raw_value: {_scalar(event.raw_value)}",
            f"    precision: {_scalar(event.precision)}",
            f"    offset: {_scalar(event.offset)}",
            f"    owner: {_scalar(event.owner)}",
            f"    source_location: {_scalar(event.source_location)}",
            f"    conflicting_values: {_flow_list(event.conflicting_values)}",
            f"    explanation: {_scalar(event.explanation)}",
        ]
    lines.append("---")
    return "\n".join(lines)


def _table(block):
    grid = block.structure
    if grid.rows * grid.columns > _MAX_TABLE_CELLS:
        raise _fail("export_too_large", "A table in a saved article is too large to export.")
    cells = {}
    for cell in grid.cells:
        text = _inline(cell.text, line_start=False, one_line=True)
        if cell.row_span > 1 or cell.column_span > 1:
            text += f" (rowspan {cell.row_span}, colspan {cell.column_span})"
        cells[(cell.row, cell.column)] = text
    rows = [[cells.get((r, c), "") for c in range(grid.columns)] for r in range(grid.rows)]
    render = lambda row: "| " + " | ".join(row) + " |"  # noqa: E731
    out = [render(rows[0]), "| " + " | ".join("---" for _ in range(grid.columns)) + " |"]
    out += [render(row) for row in rows[1:]]
    return "\n".join(out)


def _transcript(block):
    details = block.source_locator.details
    text = _inline(block.text)
    speaker = _inline(details.get("speaker", ""), line_start=False, one_line=True)
    start = _inline(details.get("cue_start", ""), line_start=False, one_line=True)
    end = _inline(details.get("cue_end", ""), line_start=False, one_line=True)
    label = ""
    if speaker:
        label += f"**{speaker}**"
    if start or end:
        label += f" ({start} to {end})"
    label = label.strip()
    return f"{label}: {text}" if label else text


def _render_body(unit):
    chunks = []  # (text, list_id or None)
    seen_heading = False
    for block in unit.blocks:
        kind = block.kind
        list_id = None
        if kind == "heading":
            marker = "##" if seen_heading else "#"
            seen_heading = True
            text = f"{marker} {_inline(block.text, line_start=False, one_line=True)}"
        elif kind == "paragraph":
            text = _inline(block.text)
        elif kind == "list":
            position = block.structure
            list_id = position.list_id
            indent = " " * (4 * min(position.depth, 8))
            text = (f"{indent}{position.ordinal}. "
                    + _inline(block.text, line_start=False, one_line=True))
        elif kind == "code":
            text = _code_block(block.text)
        elif kind == "table":
            text = _table(block)
        elif kind == "formula":
            text = _code_block(block.text, "math")
        elif kind == "caption":
            text = "_Caption:_ " + _inline(block.text)
        elif kind == "qualification":
            quoted = _inline(block.text).split("\n")
            text = "\n".join(["> **Qualification:**", ">"] + ["> " + line for line in quoted])
        elif kind == "transcript_cue":
            text = _transcript(block)
        else:  # pragma: no cover - validate_source_unit rejects other kinds
            raise _fail("article_invalid", "A saved article has an unsupported block.")
        chunks.append((text, list_id))
    out = []
    for index, (text, list_id) in enumerate(chunks):
        if index:
            joined = list_id is not None and chunks[index - 1][1] == list_id
            out.append("\n" if joined else "\n\n")
        out.append(text)
    return "".join(out)


def render_article_markdown(unit):
    return _frontmatter(unit) + "\n\n" + _render_body(unit) + "\n"


# --------------------------------------------------------------------------
# Prepared export
# --------------------------------------------------------------------------

class PreparedExport:
    """A staged ZIP plus the leases and state root that protect its sources."""

    def __init__(self, *, path, filename, members, size, leases, staging_dir,
                 state_root=None, store=None):
        self.path = Path(path)
        self.filename = filename
        self.members = tuple(members)
        self.size = size
        self._state_root = Path(state_root) if state_root is not None else None
        self._store = store
        self._leases = list(leases)
        self._staging_dir = Path(staging_dir)
        self._closed = False
        self._lock = threading.Lock()

    def iter_chunks(self, chunk_size=65536):
        try:
            if self._closed:
                raise _fail("export_closed", "The export is no longer available.")
            try:
                handle = open(self.path, "rb")
            except OSError:
                raise _fail("export_unavailable", "The export is no longer available.") from None
            with handle:
                while True:
                    chunk = handle.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
        finally:
            self.close()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            state_root, store, leases = self._state_root, self._store, self._leases
            self._leases = []
            self._store = None
        _release(state_root=state_root, store=store, leases=leases, staging_dir=self._staging_dir)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _release(*, state_root=None, store=None, leases=(), staging_dir=None):
    """Release export leases on the calling thread, close any store, and drop staging."""
    opened = None
    try:
        target = store
        if target is None and leases and state_root is not None:
            try:
                opened = StateStore.open(state_root)
                target = opened
            except (StoreIntegrityError, OSError, sqlite3.OperationalError) as exc:
                logger.warning("Export lease cleanup could not open store (%s)", type(exc).__name__)
        if target is not None:
            try:
                for lease in leases:
                    try:
                        target.release_lifecycle_lease(lease)
                    except (StoreIntegrityError, OSError, sqlite3.OperationalError) as exc:
                        logger.warning("Export lease release failed (%s)", type(exc).__name__)
            finally:
                try:
                    target.close()
                except (OSError, sqlite3.OperationalError):
                    pass
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def _make_staging(staging_root):
    root = Path(staging_root)
    if root.is_symlink():
        raise _fail("staging_unavailable", "Export staging is unavailable.")
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved_root = root.resolve(strict=True)
        directory = Path(tempfile.mkdtemp(prefix="export-", dir=resolved_root))
    except OSError:
        raise _fail("staging_unavailable", "Export staging is unavailable.") from None
    if (directory.is_symlink() or directory.parent != resolved_root
            or not directory.is_dir()):
        shutil.rmtree(directory, ignore_errors=True)
        raise _fail("staging_unavailable", "Export staging is unavailable.")
    os.chmod(directory, 0o700)
    return directory


def _recomputed_normalized_sha256(unit):
    body = json.dumps([asdict(block) for block in unit.blocks], ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _load_unit(evidence, artifact_id):
    version_id = artifact_id[len(_UNIT_PREFIX):]
    if not _VERSION_ID.fullmatch(version_id):
        raise _fail("article_invalid", "A saved article has an invalid version identity.")
    try:
        unit = evidence.read(version_id)
        validate_source_unit(unit)
    except EvidenceUnavailable:
        raise _fail("article_unavailable", "A saved article or its source bytes are unavailable.") from None
    except StoreIntegrityError:
        raise _fail("article_corrupt", "A saved article failed its integrity check.") from None
    except (ValueError, TypeError, AttributeError):
        raise _fail("article_invalid", "A saved article is not valid complete evidence.") from None
    if unit.completion.confirmed_complete is not True:
        raise _fail("article_incomplete", "A saved article is not confirmed complete.")
    if unit.version_id != version_id or _recomputed_normalized_sha256(unit) != unit.normalized_sha256:
        raise _fail("article_mismatch", "A saved article does not match its recorded identity.")
    return unit


def _member_names(units):
    width = max(2, len(str(len(units))))
    names = []
    for index, unit in enumerate(units, 1):
        slug = _slug(_title(unit)) or _slug(unit.article_id) or "article"
        name = f"{index:0{width}d}-{slug}-{unit.version_id[:12]}.md"
        if not _MEMBER_NAME.fullmatch(name) or name in names:
            raise _fail("article_invalid", "A saved article cannot be named safely.")
        names.append(name)
    return names


def _write_zip(directory, names, documents):
    target = directory / "articles.zip"
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in zip(names, documents):
                info = zipfile.ZipInfo(name, _ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                archive.writestr(info, data)
        handle.flush()
        os.fsync(handle.fileno())
    return target


def _verify_zip(target, names):
    with zipfile.ZipFile(target, "r") as archive:
        if archive.testzip() is not None or archive.namelist() != names:
            raise _fail("export_invalid", "The staged export failed verification.")


def prepare_episode_export(state_root, episode_id, staging_root, *, max_articles=50,
                           max_member_bytes=2_000_000, max_total_bytes=25_000_000):
    """Stage a ZIP of every saved full article of one episode, or fail whole."""
    if type(episode_id) is not str or not _EPISODE_ID.fullmatch(episode_id):
        raise _fail("unknown_episode", "Episode not found.", 404)
    store = None
    leases = []
    directory = None
    try:
        try:
            store = StateStore.open(state_root)
            episode = store.episode(episode_id)
        except (StoreIntegrityError, ValueError, OSError):
            raise _fail("store_unavailable", "Saved episode data is unavailable.") from None
        if episode is None:
            raise _fail("unknown_episode", "Episode not found.", 404)
        artifact_ids = [item for item in episode["artifacts"] if item.startswith(_UNIT_PREFIX)]
        if not artifact_ids:
            raise _fail("no_saved_articles", "This episode has no saved full articles.")
        if len(artifact_ids) > max_articles:
            raise _fail("export_too_large", "This episode has too many articles to export.")

        for artifact_id in artifact_ids:
            lease = "export-" + uuid.uuid4().hex
            try:
                store.acquire_lifecycle_lease(lease, artifact_id)
            except (StoreIntegrityError, ValueError, OSError):
                raise _fail("article_unavailable", "A saved article is unavailable.") from None
            except Exception:  # noqa: BLE001 - sqlite errors, e.g. a busy database
                raise _fail("article_unavailable", "A saved article is unavailable.") from None
            leases.append(lease)

        evidence = EvidenceStore(store)
        units = [_load_unit(evidence, artifact_id) for artifact_id in artifact_ids]
        names = _member_names(units)
        documents = []
        total = 0
        for unit in units:
            data = render_article_markdown(unit).encode("utf-8")
            total += len(data)
            if len(data) > max_member_bytes or total > max_total_bytes:
                raise _fail("export_too_large", "The saved articles are too large to export.")
            documents.append(data)

        directory = _make_staging(staging_root)
        try:
            target = _write_zip(directory, names, documents)
            _verify_zip(target, names)
            size = target.stat().st_size
        except ArticleExportError:
            raise
        except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile):
            raise _fail("export_invalid", "The export could not be staged.") from None
        # Do not keep a sqlite3.Connection open across threads; PreparedExport.close()
        # opens its own short-lived StateStore on whichever thread ends the response.
        prep_store = store
        store = None
        prep_store.close()
        return PreparedExport(path=target, filename=f"techpulse-{episode_id}-articles.zip",
                              members=names, size=size, state_root=state_root, leases=leases,
                              staging_dir=directory)
    except BaseException as exc:
        _release(state_root=state_root, store=store, leases=leases, staging_dir=directory)
        if isinstance(exc, (ArticleExportError, KeyboardInterrupt, SystemExit)):
            raise
        raise _fail("export_failed", "The export could not be prepared.") from None
