import asyncio
import html
import json
import logging
import os
import re
import shutil
import hashlib
import hmac
import math
import copy
import sqlite3
import unicodedata
import uuid
from urllib.parse import urlparse, quote
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request, Header, Depends
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from src.ingestion import ingest_all_domains, DOMAIN_FEEDS
from src.content_availability import (DOMAIN_ORDER, SOURCE_FAILURES, STAGE_REASONS, build_content_availability,
    empty_source_health, build_source_health, load_source_health, save_source_health, sanitize_source_health,
    record_stage_outcome, finish_stage_attempt)
from src.synthesizer import synthesize_briefing, local_now
from src.tts_engine import (generate_episode_podcast_audio, generate_all_domain_audios,
                            generate_story_audio_bundle, VOICE_MAP, format_seconds_to_time)
from src.story_manifest import (freeze_story_manifest, manifest_from_dict, manifest_to_dict,
    episode_fingerprint, audio_recipe_fingerprint, validate_story_episode)
from src.grounded_chat import process_grounded_chat
from src.provenance import (RunRecord, append_record, attach_episode_record,
                            selection_record, error_category, action_record)
import time
from functools import wraps
from mutagen.mp3 import MP3
from mutagen import MutagenError
from src.legacy_reader import project_retained_episode
from src.settings import (
    DeploymentConfigError,
    SettingsConflict,
    SettingsIntegrityError,
    SettingsService,
    SettingsValidationError,
    resolve_configured_app_base,
    resolve_runtime_storage_dir,
    run_listener_serve,
)
from src.provider_keys import ProviderKeyCryptoError, ProviderKeyError
from src.run_coordinator import RunCoordinator, execute_coordinated_run
from src.generation.runtime import build_runtime_publication_stages
from src.article_export import ArticleExportError, prepare_episode_export
from src.audio_contracts import validate_main_audio_store_metadata
from src.tts_engine import verify_decoded_audio_bytes
from src.state_store import StateStore, StoreIntegrityError
from src.episode_projection import (
    EpisodeProjectionError,
    list_managed_episode_summaries,
    project_managed_episode,
    read_episode_chat_history,
    safe_url as _safe_url,
)
from src.lifecycle import LifecycleService, measure_storage
from src.auth import (
    ABSOLUTE_TIMEOUT_SECONDS,
    SESSION_COOKIE_NAME,
    AdminAuthService,
    AuthConflictError,
    AuthIntegrityError,
    AuthValidationError,
    TransportPolicy,
    TransportPolicyError,
    constant_time_equals,
    is_security_acceptance_active,
    resolve_transport_policy,
    validate_origin,
    validate_proxy_and_client_ip,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("techpulse.main")

APP_VERSION = "3.5.0"

_DEFAULT_LOCAL_STORAGE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "data")
)
STORAGE_DIR = resolve_runtime_storage_dir(os.environ, default=_DEFAULT_LOCAL_STORAGE_DIR)
EPISODES_DIR = os.path.join(STORAGE_DIR, "episodes")
AUDIO_DIR = os.path.join(STORAGE_DIR, "audio")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "static")
CONFIG_FILE = os.path.join(STORAGE_DIR, "config.json")

os.makedirs(EPISODES_DIR, exist_ok=True)
os.makedirs(AUDIO_DIR, exist_ok=True)

DEFAULT_CONFIG = {
    "max_episodes_retained": 14,
    "chapters_per_episode": 8,
    "gemini_model": "gemini-3.6-flash",
    "cron_schedule": "0 7 * * *"
}

def load_config() -> Dict[str, Any]:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
                for k, v in DEFAULT_CONFIG.items():
                    if k not in cfg:
                        cfg[k] = v
                return cfg
        except Exception as e:
            logger.error(f"Error loading config: {e}")
    return DEFAULT_CONFIG.copy()

def save_config(cfg: Dict[str, Any]) -> None:
    try:
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
        logger.info(f"Saved configuration to {CONFIG_FILE}")
    except Exception as e:
        logger.error(f"Error saving config: {e}")

scheduler = AsyncIOScheduler()
run_coordinator = RunCoordinator(STORAGE_DIR)
# Phase 2-4 adapters wired fail-closed to TP12/TP16/TP17/TP21 runtime stages.
# Unadmitted stores still return source_not_admitted; missing T57/TTS pin receipts fail closed.
publication_stages = build_runtime_publication_stages()
scheduler_status = {"status": "not_started", "bound_revision": None}
_last_scheduler_warning: Optional[tuple[str, str]] = None


def _scheduled_tick():
    """APScheduler wakes the owned ledger; it never invokes generation."""
    global _last_scheduler_warning
    result = run_coordinator.tick(live_tick=True)
    scheduler_status["status"] = result["status"]
    if result["status"] in ("ready", "busy", "started"):
        _last_scheduler_warning = None
        try:
            scheduler_status["bound_revision"] = SettingsService(STORAGE_DIR).read()["revision"]
        except SettingsIntegrityError:
            scheduler_status["bound_revision"] = None
    else:
        scheduler_status["bound_revision"] = None
    if result["status"] == "blocked":
        reason = result.get("reason", "unknown")
        warning_key = (result["status"], reason)
        if _last_scheduler_warning != warning_key:
            _last_scheduler_warning = warning_key
            logger.warning("Scheduler blocked (%s)", reason)
    else:
        _last_scheduler_warning = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    if os.getenv("API_SECRET_KEY", "").strip():
        logger.info("API authentication is enabled: /api/* requires a valid X-API-Key header")
    elif is_security_acceptance_active():
        logger.info("Sole-admin session authentication is active: /api/* uses session cookie + CSRF (API_SECRET_KEY unset)")
    else:
        logger.warning("API is in READ-ONLY mode: API_SECRET_KEY is unset, so all non-GET /api/* requests are rejected")
    global source_health, run_coordinator
    source_health = load_source_health(STORAGE_DIR)
    run_coordinator = RunCoordinator(STORAGE_DIR)
    # Close only a claim whose worker is provably stopped; a live or uncertain
    # worker, committed publication and retained state are never altered here.
    try:
        reconciled = run_coordinator.reconcile_unfinished_runs()
        if reconciled["status"] == "blocked":
            logger.warning("Run reconciliation blocked (%s)", reconciled.get("reason", "unknown"))
    except Exception as exc:
        logger.error("Run reconciliation unavailable (%s)", type(exc).__name__)
    # Historical records are never migrated, deduplicated or retired at startup.
    # On a genuinely empty volume, initialize StateStore and Settings before the
    # first scheduler tick so fresh boots never trigger migration 409 or spam.
    try:
        init_seed_data()
    except Exception as e:
        logger.error(f"Error in fresh-install seed initialization: {e}")
    # The first scan classifies provable downtime misses. Subsequent wakeups
    # admit an on-time slot only after the bound durable ledger records it.
    initial = run_coordinator.tick(live_tick=False)
    scheduler_status["status"] = initial["status"]
    if initial["status"] in ("ready", "busy", "started"):
        try:
            scheduler_status["bound_revision"] = SettingsService(STORAGE_DIR).read()["revision"]
        except SettingsIntegrityError:
            scheduler_status["bound_revision"] = None
    else:
        scheduler_status["bound_revision"] = None
    scheduler.add_job(_scheduled_tick, "interval", seconds=1, max_instances=1,
                      coalesce=False, misfire_grace_time=1)
    scheduler.start()

    yield

    if scheduler.running:
        scheduler.shutdown()

app = FastAPI(
    title="TechPulse OS",
    description="Multi-Domain Technical Intelligence & Socratic Sparring Platform",
    version=APP_VERSION,
    lifespan=lifespan
)

def _resolve_cors_origins() -> List[str]:
    """Return the single strictly validated HOST_URL origin for CORS, or [] (never wildcard '*')."""
    try:
        base_url = resolve_configured_app_base(os.environ)
    except (DeploymentConfigError, ValueError):
        return []
    parsed = urlparse(base_url)
    if (
        parsed.scheme in ("http", "https")
        and parsed.netloc
        and parsed.username is None
        and parsed.password is None
    ):
        return [f"{parsed.scheme}://{parsed.netloc}"]
    return []


_SPA_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "X-CSRF-Token", "Range"],
)


@app.middleware("http")
async def _auth_security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    content_type = (response.headers.get("content-type") or "").lower()
    if request.url.path in ("/", "/index.html", "/static/index.html") or content_type.startswith("text/html"):
        for key, value in _SPA_SECURITY_HEADERS.items():
            response.headers[key] = value
    elif content_type.startswith("image/svg+xml") or request.url.path in ("/favicon.svg", "/favicon.ico", "/static/favicon.svg"):
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    elif request.url.path.startswith("/static/") and request.url.path.endswith((".css", ".js")):
        response.headers.setdefault("Cache-Control", "no-cache")
    if request.url.path.startswith("/api/"):
        for key, value in _auth_no_store_headers().items():
            response.headers[key] = value
    if request.url.path.startswith("/auth/"):
        for header_name in (
            "access-control-allow-origin",
            "access-control-allow-credentials",
            "access-control-allow-methods",
            "access-control-allow-headers",
            "access-control-expose-headers",
        ):
            if header_name in response.headers:
                del response.headers[header_name]
        for key, value in _auth_no_store_headers().items():
            response.headers[key] = value
    return response


@app.exception_handler(RequestValidationError)
async def _auth_safe_validation_exception_handler(request: Request, exc: RequestValidationError):
    if (
        request.url.path.startswith("/auth/")
        or request.url.path == "/api/chat"
        or re.fullmatch(r"/api/episodes/[^/]+/chat", request.url.path)
    ):
        errors = []
        for item in jsonable_encoder(exc.errors()):
            if isinstance(item, dict):
                errors.append({k: v for k, v in item.items() if k != "input"})
            else:
                errors.append(item)
        return JSONResponse(
            status_code=422,
            content={"detail": errors},
            headers=_auth_no_store_headers(),
        )
    return await request_validation_exception_handler(request, exc)


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
AUDIO_SESSION_COOKIE_NAME = "techpulse_audio_session"
AUDIO_SESSION_TTL_SECONDS = 3600
_AUDIO_SESSION_TOKEN_RE = re.compile(r"([0-9]{1,12})\.([0-9a-f]{64})\Z")

def _sign_audio_session_token(secret: str, exp: int) -> str:
    sig = hmac.new(
        secret.encode("utf-8"),
        f"audio-session:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{exp}.{sig}"

def _has_valid_audio_session(request: Request) -> bool:
    secret = os.getenv("API_SECRET_KEY", "").strip()
    if not secret:
        return False
    raw = request.cookies.get(AUDIO_SESSION_COOKIE_NAME) or ""
    if not isinstance(raw, str):
        return False
    match = _AUDIO_SESSION_TOKEN_RE.fullmatch(raw)
    if match is None:
        return False
    exp = int(match.group(1))
    if exp <= int(time.time()):
        return False
    expected = _sign_audio_session_token(secret, exp)
    return hmac.compare_digest(raw.encode("ascii"), expected.encode("ascii"))

def _audio_cookie_secure() -> bool:
    """Default Secure=True (fail-closed) unless private HTTP opt-in is explicitly configured."""
    try:
        base_url = resolve_configured_app_base(os.environ)
        parsed = urlparse(base_url)
        if parsed.scheme == "http":
            opt_in = (os.getenv("TECHPULSE_PRIVATE_HTTP_OPT_IN") or "").strip().lower()
            return opt_in not in ("1", "true")
        return True
    except (DeploymentConfigError, ValueError):
        return True

def _has_valid_admin_session(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token or not is_security_acceptance_active():
        return False
    try:
        return AdminAuthService(STORAGE_DIR).validate_session(token) is not None
    except Exception:
        return False


async def require_auth(request: Request, x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")):
    """Gate for every /api/* route.

    When API_SECRET_KEY is set, a matching X-API-Key header (constant-time compare)
    always authorizes programmatic clients. When TECHPULSE_AUTH_SECURITY_ACCEPTED
    is active, a valid sole-admin session cookie authorizes safe reads (after
    proxy-header validation) and mutating requests (after transport, Origin, and
    constant-time X-CSRF-Token validation); once a sole-admin account exists (or
    auth state is corrupt), unauthenticated reads also fail closed with 401 even
    when API_SECRET_KEY is unset.
    """
    secret = os.getenv("API_SECRET_KEY", "").strip()
    if secret:
        supplied = (x_api_key or "").encode("utf-8")
        if supplied and hmac.compare_digest(supplied, secret.encode("utf-8")):
            return True

    if is_security_acceptance_active():
        service = AdminAuthService(STORAGE_DIR)
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token:
            policy = resolve_transport_policy()
            peer_ip = request.client.host if request.client else None
            try:
                validate_proxy_and_client_ip(policy, peer_ip=peer_ip, headers=request.headers)
            except TransportPolicyError as exc:
                raise HTTPException(status_code=403, detail=exc.code) from exc
            try:
                validated = service.validate_session(token)
            except Exception as exc:
                logger.warning("Admin session validation failed closed (%s)", type(exc).__name__)
                raise HTTPException(status_code=401, detail="Unauthorized: auth state unreadable") from exc
            if validated is not None:
                if request.method.upper() in SAFE_METHODS:
                    return True
                if not policy.allowed:
                    raise HTTPException(status_code=403, detail=policy.block_reason or "transport_blocked")
                try:
                    validate_origin(policy, request.headers)
                except TransportPolicyError as exc:
                    raise HTTPException(status_code=403, detail=exc.code) from exc
                _record, expected_csrf = validated
                csrf_token = request.headers.get("X-CSRF-Token")
                if not isinstance(csrf_token, str) or not csrf_token or not constant_time_equals(csrf_token.strip(), expected_csrf):
                    raise HTTPException(status_code=403, detail="csrf_invalid")
                return True

        if not secret:
            try:
                bstate = service.bootstrap_state()
            except Exception as exc:
                logger.warning("Admin bootstrap state check failed closed (%s)", type(exc).__name__)
                raise HTTPException(status_code=401, detail="Unauthorized: auth state unreadable") from exc
            if bstate.account_present or bstate.marker_state == "corrupt":
                raise HTTPException(status_code=401, detail="Unauthorized: sole-admin session required")

    if secret:
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing X-API-Key header")
    if request.method.upper() in SAFE_METHODS:
        return True
    raise HTTPException(
        status_code=401,
        detail="Unauthorized: server is in read-only mode because API_SECRET_KEY is unset; mutating requests are disabled",
    )

async def require_media_auth(request: Request, x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")):
    """Gate for /audio/*: the /api/* credential, or a sole-admin or audio-only session cookie.

    Browser media elements cannot send X-API-Key, so a valid admin session cookie
    or HMAC-signed Path=/audio/ cookie is accepted here, for safe reads only.
    The audio-only cookie never authorizes /api/*.
    """
    try:
        return await require_auth(request, x_api_key)
    except HTTPException as exc:
        if (exc.status_code == 401 and request.method.upper() in SAFE_METHODS
                and (_has_valid_admin_session(request) or _has_valid_audio_session(request))):
            return True
        raise


@app.post("/api/audio-session")
async def create_audio_session(request: Request, response: Response, auth: bool = Depends(require_auth)):
    """Mint a short-lived HttpOnly Path=/audio/ cookie for X-API-Key callers.

    Callers already holding a valid revocable sole-admin session cookie do not
    receive the global HMAC audio cookie because require_media_auth already
    accepts their admin session cookie directly and logout revokes it.
    """
    response.headers["Cache-Control"] = "no-store"
    if _has_valid_admin_session(request):
        return {"status": "ok", "expires_in": 0, "auth_mode": "admin_session"}
    secret = os.getenv("API_SECRET_KEY", "").strip()
    if secret:
        exp = int(time.time()) + AUDIO_SESSION_TTL_SECONDS
        token = _sign_audio_session_token(secret, exp)
        response.set_cookie(
            key=AUDIO_SESSION_COOKIE_NAME,
            value=token,
            max_age=AUDIO_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=_audio_cookie_secure(),
            path="/audio/",
        )
    return {"status": "ok", "expires_in": AUDIO_SESSION_TTL_SECONDS}


# Seed episodes for instant out-of-the-box readiness
SEED_EPISODES = {
    "ep-142": {
        "id": "ep-142",
        "episode_number": 142,
        "date": "Aug 26, 2026",
        "title": "Executive Synthesis: Multi-Agent Swarm Governance, Microsoft Fabric OneLake & Zero-Trust Workload Identity",
        "summary": "Today we analyze Anthropic's deterministic agent routing patterns, compare Microsoft Fabric Direct Lake against Snowflake Iceberg catalogs, review SPIFFE workload identity in distributed microservices, and examine NIST AI Risk Management Framework standards for production LLMs.",
        "hosts": "Host A (Enterprise Cloud Architect) & Host B (Principal Systems Architect & Governance Lead)",
        "duration": "05:20",
        "total_seconds": 320,
        "audio_url": "/audio/ep-142.mp3",
        "chapters": [
            {"time": "00:00", "seconds": 0, "title": "1. Intro & Multi-Agent Deterministic Routing", "source_name": "Anthropic", "source_url": "https://www.anthropic.com/research/building-effective-agents"},
            {"time": "01:15", "seconds": 75, "title": "2. Microsoft Fabric Direct Lake vs Snowflake Iceberg", "source_name": "MS Fabric", "source_url": "https://blog.fabric.microsoft.com/"},
            {"time": "02:35", "seconds": 155, "title": "3. Zero-Trust SPIFFE Workload Tokens & Cryptographic Attestation", "source_name": "SPIFFE.io", "source_url": "https://spiffe.io/docs/latest/spiffe-about/overview/"},
            {"time": "04:00", "seconds": 240, "title": "4. NIST AI Risk Management & Enterprise Model Safety", "source_name": "NIST AI & Cybersecurity", "source_url": "https://www.nist.gov/itl/ai-risk-management-framework"}
        ],
        "takeaways": {
            "ai": {
                "badge": "AGENTIC DESIGN PATTERN",
                "release_date": "Aug 2026",
                "title": "Deterministic Main-as-Router Pattern vs Monolithic Multi-Agent Swarms",
                "bullets": [
                    "Decouples stateful planning from tool execution to prevent cascading prompt hallucinations.",
                    "Implements structural dry-run approval gates before executing file system or API mutations.",
                    "Evaluates agent trajectories using automated LLM-as-a-Judge benchmark suites."
                ],
                "interview_framing": "Explain how the 'Main-as-Router' pattern guarantees deterministic audit logs and cost bounds in enterprise production.",
                "sources": [
                    {"title": "Anthropic: Building Effective Agents", "url": "https://www.anthropic.com/research/building-effective-agents"},
                    {"title": "OpenAI: Governing Agentic AI", "url": "https://openai.com/research/practices-for-governing-agentic-ai"}
                ]
            }
        }
    },
    "ep-141": {
        "id": "ep-141",
        "episode_number": 141,
        "date": "Aug 25, 2026",
        "title": "Deep Dive: Agentic RAG Architecture, Hybrid Search & Local Vector Stores",
        "summary": "Explores agentic chunking, dynamic re-ranking with Cohere, hybrid dense-sparse vector search, and sub-10ms query execution.",
        "hosts": "Host A (AI Engineer) & Host B (Systems Architect)",
        "duration": "06:15",
        "total_seconds": 375,
        "audio_url": "/audio/ep-141.mp3",
        "chapters": [
            {"time": "00:00", "seconds": 0, "title": "1. Multi-Vector Representation & Document Chunking Strategies", "source_name": "LangChain", "source_url": "https://blog.langchain.dev/"},
            {"time": "02:10", "seconds": 130, "title": "2. BM25 + Dense Embeddings Hybrid Search Routing", "source_name": "Qdrant", "source_url": "https://qdrant.tech/articles/"},
            {"time": "04:30", "seconds": 270, "title": "3. Sub-10ms Vector Quantization & Hardware Acceleration", "source_name": "Pinecone", "source_url": "https://www.pinecone.io/learn/"}
        ]
    },
    "ep-140": {
        "id": "ep-140",
        "episode_number": 140,
        "date": "Aug 24, 2026",
        "title": "Modern Data Stack: Microsoft Fabric Real-Time Analytics vs Snowflake Iceberg Catalogs",
        "summary": "Deep dive into Delta Parquet on OneLake, open Iceberg metadata management, and enterprise capacity cost modeling.",
        "hosts": "Host A (Data Architect) & Host B (Analytics Lead)",
        "duration": "05:10",
        "total_seconds": 310,
        "audio_url": "/audio/ep-140.mp3",
        "chapters": [
            {"time": "00:00", "seconds": 0, "title": "1. Microsoft Fabric OneLake Delta Parquet Architecture", "source_name": "MS Learn", "source_url": "https://learn.microsoft.com/en-us/fabric/"},
            {"time": "01:45", "seconds": 105, "title": "2. Apache Iceberg Metadata Scaling on S3/Blob Storage", "source_name": "Snowflake", "source_url": "https://www.snowflake.com/en/blog/"},
            {"time": "03:30", "seconds": 210, "title": "3. Cost Comparison: Fabric F-SKU vs Snowflake Warehouses", "source_name": "FinOps", "source_url": "https://www.finops.org/framework/"}
        ]
    },
    "ep-139": {
        "id": "ep-139",
        "episode_number": 139,
        "date": "Aug 23, 2026",
        "title": "Platform Engineering: Kernel eBPF Telemetry & Workload Identity Federation",
        "summary": "Covers kernel-level network tracing with <1% overhead, OpenTelemetry W3C trace context, and zero-trust SPIFFE credential removal.",
        "hosts": "Host A (Principal SRE) & Host B (CISO)",
        "duration": "04:30",
        "total_seconds": 270,
        "audio_url": "/audio/ep-139.mp3",
        "chapters": [
            {"time": "00:00", "seconds": 0, "title": "1. Kernel-Level TCP Telemetry with Zero Overhead", "source_name": "eBPF.io", "source_url": "https://ebpf.io/what-is-ebpf/"},
            {"time": "01:20", "seconds": 80, "title": "2. OpenTelemetry W3C Distributed Context Propagation", "source_name": "OTel Docs", "source_url": "https://opentelemetry.io/docs/"},
            {"time": "02:50", "seconds": 170, "title": "3. Zero-Trust Identity & Static Secret Removal", "source_name": "NIST SP 800-207", "source_url": "https://csrc.nist.gov/publications/detail/sp/800-207/final"}
        ]
    }
}

def init_seed_data():
    """Install bundled examples only in a storage root without retained records.

    Never invoked by a run, a read, or a repair path: lifespan startup only.
    On a genuinely empty install (no state/, no config.json, no retained files),
    initializes StateStore and Settings first so bundled seed episodes are not
    misclassified as retained legacy user data requiring explicit migration.
    """
    if any(re.fullmatch(r"ep-[0-9]+\.json", name) for name in os.listdir(EPISODES_DIR)):
        return
    state_root = os.path.join(STORAGE_DIR, "state")
    if os.path.exists(state_root):
        try:
            with StateStore.open(state_root) as store:
                if (store.has_retained_records()
                        or store.read_control("settings_public", "settings_snapshot") is not None):
                    return
        except (StoreIntegrityError, OSError):
            return  # unknown retained state is never seeded over
    else:
        settings_service = SettingsService(STORAGE_DIR)
        if (os.path.exists(os.path.join(STORAGE_DIR, "config.json"))
                or settings_service.initialization_kind() != "fresh"):
            return  # genuine retained data without state/ requires explicit migration
        defaults = SettingsService.fresh_defaults()
        cron_schedule = (os.getenv("CRON_SCHEDULE") or "").strip() or "0 6 * * *"
        timezone_id = (os.getenv("TZ") or "").strip() or defaults["timezone_id"]
        fresh_config = {
            "max_episodes_retained": defaults["max_episodes_retained"],
            "cron_schedule": cron_schedule,
            "timezone_id": timezone_id,
            "chat_provider": "gemini",
            "chat_model": "gemini-3.6-flash",
        }
        try:
            settings_service.save(fresh_config, expected_revision=0, initialization="fresh")
            logger.info("Initialized fresh StateStore and Settings in %s", state_root)
        except (SettingsValidationError, SettingsIntegrityError, StoreIntegrityError, OSError) as exc:
            logger.error("Failed to initialize fresh Settings store (%s)", type(exc).__name__)
            return
        try:
            AdminAuthService(STORAGE_DIR).initialize_fresh_marker()
            logger.info("Initialized fresh sole-admin bootstrap marker in %s", state_root)
        except (AuthConflictError, AuthIntegrityError, OSError) as exc:
            logger.warning("Skipped fresh sole-admin bootstrap marker initialization (%s)", type(exc).__name__)
    seed_dir = os.path.join(os.path.dirname(__file__), "..", "seed_data")
    if os.path.exists(seed_dir):
        for root, dirs, files in os.walk(seed_dir):
            rel = os.path.relpath(root, seed_dir)
            target_dir = os.path.join(STORAGE_DIR, rel)
            os.makedirs(target_dir, exist_ok=True)
            for file in files:
                src_f = os.path.join(root, file)
                dst_f = os.path.join(target_dir, file)
                if not os.path.exists(dst_f):
                    try:
                        shutil.copyfile(src_f, dst_f)
                        logger.info("Installed fresh seed asset: %s", dst_f)
                    except Exception as e:
                        logger.error(f"Failed to copy seed file {src_f}: {e}")

def enforce_retention_policy(custom_limit: Optional[int] = None) -> Dict[str, Any]:
    """Retire only committed managed media; leave unknown legacy files intact."""
    cfg = load_config()
    limit = custom_limit if custom_limit is not None else cfg.get("max_episodes_retained", 14)
    if type(limit) is not int or limit < 1:
        raise ValueError("retention limit must be a positive integer")
    legacy = [name for name in os.listdir(EPISODES_DIR)
              if re.fullmatch(r"ep-[0-9]+\.json", name)]
    legacy_ids = {name[:-5] for name in legacy}
    result = {"purged_episodes": 0, "freed_bytes": 0, "blocked_legacy": max(0, len(legacy_ids) - limit),
              "blocked": 0, "pending": 0, "managed_active": 0}
    state_root = os.path.join(STORAGE_DIR, "state")
    if not os.path.isdir(state_root):
        result["status"] = "blocked_unknown_store" if result["blocked_legacy"] else "no_managed_store"
        return result
    try:
        if legacy_ids:
            # The direct publisher has no committed lifecycle identity. Until
            # it is migrated, a mixed cohort has no safe oldest-first order.
            with StateStore.open(state_root) as store:
                managed_ids = set(store.active_episode_ids())
                result["managed_active"] = len(managed_ids)
                result["pending"] = len(store.pending_lifecycle())
            result["blocked_legacy"] = max(0, len(legacy_ids | managed_ids) - limit)
            result["status"] = ("pending" if result["pending"] else
                                "blocked_unknown_ownership" if result["blocked_legacy"] or legacy_ids & managed_ids else
                                "completed")
            return result
        managed = LifecycleService(state_root).retire_to_limit(limit)
    except (StoreIntegrityError, OSError) as exc:
        logger.warning("Managed retention unavailable (%s)", type(exc).__name__)
        result["status"] = "blocked_unknown_store"
        result["blocked"] += 1
        return result
    result.update(managed)
    result["purged_episodes"] = managed["removed"]
    result["status"] = ("pending" if managed["pending"] else
                        "blocked" if result["blocked_legacy"] or managed["blocked"] else
                        "completed")
    return result

def get_storage_stats(retention_limit: Optional[int] = None) -> Dict[str, Any]:
    measured = measure_storage(STORAGE_DIR)
    cfg = load_config() if retention_limit is None else {"max_episodes_retained": retention_limit}
    return {**measured, "max_episodes_retained": cfg.get("max_episodes_retained", 14)}

def _episode_sort_number(episode: Dict[str, Any]) -> int:
    num = episode.get("episode_number")
    if type(num) is int:
        return num
    match = re.fullmatch(r"ep-([0-9]+)", str(episode.get("id", "")))
    return int(match.group(1)) if match else 0

def get_sorted_episode_files() -> List[str]:
    def sort_key(filename: str) -> int:
        try:
            base = filename.replace("ep-", "").replace(".json", "")
            return int(base)
        except ValueError:
            return 0
    files = [f for f in os.listdir(EPISODES_DIR) if re.fullmatch(r"ep-[0-9]+\.json", f)]
    return sorted(files, key=sort_key, reverse=True)

pipeline_state = {
    "running": False,
    "stage": "idle",
    "progress": 0,
    "message": "Ready",
    "last_run": None,
    "last_episode_id": None,
    "error": None
}

# Recovery reads one bounded file. Polling never scans episodes or source feeds.
source_health = load_source_health(STORAGE_DIR)
current_pipeline_task: Optional[asyncio.Task] = None


def _cache_source_health(snapshot):
    global source_health
    source_health = sanitize_source_health(snapshot)
    try:
        save_source_health(STORAGE_DIR, source_health)
    except Exception:
        # The valid in-memory check survives persistence failure.
        logger.error("Source-health snapshot write failed")


def _publish_source_check(run):
    snapshot = build_source_health(run.data["ingestion"], run.data["run_id"], datetime.now(timezone.utc).isoformat(),
                                   previous=source_health)
    snapshot["latest_run"] = source_health.get("latest_run")
    _cache_source_health(snapshot)


def _stage_health_updates(states):
    """Map join outcomes onto the closed health vocabulary; ownership never crosses stages."""
    updates = []
    for stage, (state, reason) in states.items():
        if stage == "publication":
            stage, state, reason = "generation", "unavailable", "publication_failed"
        elif reason == "source_not_admitted":
            stage, state, reason = "admission", "unready", "unready_profile"
        if reason not in STAGE_REASONS:
            reason = None
        updates.append((stage, state, reason))
    return updates


def _finish_source_run(run):
    snapshot = dict(source_health)
    at, rid = run.data["finished_at"], run.data["run_id"]
    for stage, state, reason in getattr(run, "stage_updates", ()):
        snapshot = record_stage_outcome(snapshot, rid, at, stage, state, reason,
                                        completed=state not in ("unknown", "unfinished", "cancelled"))
    snapshot = finish_stage_attempt(snapshot, rid, at, run.data["status"])
    if run.data["stages"]["ingestion"]["status"] != "completed":
        discovery = run.data["ingestion"].get("discovery")
        if isinstance(discovery, dict) and isinstance(discovery.get("editions"), list):
            attempt = build_source_health(run.data["ingestion"], run.data["run_id"], run.data["finished_at"])
        else:
            # Old feed diagnostics cannot be relabeled as a TLDR edition check.
            attempt = empty_source_health("unknown")
            attempt["run_id"] = run.data["run_id"]
        snapshot["status"] = "cancelled" if run.data["status"] == "cancelled" else "unknown"
        snapshot["last_attempt_at"] = run.data["finished_at"]
        snapshot["last_attempt"] = {key: attempt[key] for key in ("run_id", "checked_at", "status", "available_sources", "sources")}
        snapshot["last_attempt"]["status"] = snapshot["status"]
    snapshot["latest_run"] = {"status": run.data["status"], "finished_at": run.data["finished_at"],
                              "episode_id": run.data.get("episode_id")}
    _cache_source_health(snapshot)


def _usable_audio(path):
    return isinstance(path, (str, os.PathLike)) and os.path.isfile(path) and os.path.getsize(path) > 1000


def _retained_audio_path(episode: dict, filename: str) -> str | None:
    """Resolve only an explicitly bound, decodable saved audio file.

    Retained pre-TP22 files only: managed episodes resolve through the committed
    StateStore artifact lease in _read_managed_main_audio and never reach here.
    No seed path, cache promotion, or synthesis is permitted on this read.
    """
    match = re.fullmatch(r"(ep-[0-9]+)(?:-([a-z]+))?\.mp3", filename)
    if not match or not isinstance(episode, dict):
        return None
    episode_id, domain = match.groups()
    if episode.get("id") != episode_id:
        return None
    try:
        if "story_manifest" in episode:
            valid, _ = validate_story_episode(episode)
            if not valid:
                return None
            manifest = manifest_from_dict(episode["story_manifest"])
            if episode.get("episode_fingerprint") != episode_fingerprint(manifest):
                return None
            if not domain and episode.get("audio_recipe_fingerprint") != audio_recipe_fingerprint(manifest, VOICE_MAP):
                return None
        if domain:
            if "story_manifest" in episode:
                return None  # domain_audio is retired for manifested episodes
            declared = episode.get("domain_audio", {}).get(domain)
            state = episode.get("audio_availability", {}).get("domains", {}).get(domain, {})
            coverage = episode.get("content_availability", {}).get("domains", {}).get(domain, {})
            if coverage.get("status") != "available":
                return None
        else:
            declared = episode.get("audio_url")
            state = episode.get("audio_availability", {}).get("podcast", {})
        if declared != f"/audio/{filename}" or state.get("status") != "available":
            return None
        path = os.path.join(AUDIO_DIR, filename)
        if os.path.islink(path) or not _usable_audio(path):
            return None
        measured = MP3(path)
        if not measured.info or not math.isfinite(measured.info.length) or measured.info.length <= 0:
            return None
        if not domain:
            expected = episode.get("total_seconds")
            if expected is not None:
                if type(expected) not in (int, float) or not math.isfinite(expected) or expected <= 0:
                    return None
                if abs(measured.info.length - expected) > 2:
                    return None
            clock = episode.get("duration")
            if clock is not None:
                if not isinstance(clock, str) or not re.fullmatch(r"[0-9]+:[0-5][0-9]", clock):
                    return None
                minutes, seconds = map(int, clock.split(":"))
                if abs(measured.info.length - (minutes * 60 + seconds)) > 2:
                    return None
        return path
    except (ValueError, TypeError, KeyError, AttributeError, OSError, MutagenError):
        return None


def _retained_episode_view(saved: dict) -> dict:
    """Use the same audio oracle for list/detail metadata and media reads."""
    episode_id = saved["id"]
    links = saved.get("domain_audio", {})
    if not isinstance(links, dict):
        links = {}
    available_domains = frozenset(
        domain for domain in links if domain in DOMAIN_ORDER
        and _retained_audio_path(saved, f"{episode_id}-{domain}.mp3") is not None)
    return project_retained_episode(
        saved, audio_available=_retained_audio_path(saved, f"{episode_id}.mp3") is not None,
        available_domains=available_domains)


def _audit_action(action, outcome, *, run_id=None, changed_fields=()):
    try:
        append_record(STORAGE_DIR, "audit.jsonl", action_record(action, outcome, run_id=run_id, changed_fields=changed_fields))
        pipeline_state["action_audit_status"] = "recorded"
        pipeline_state["action_audit_error"] = None
    except Exception:
        pipeline_state["action_audit_status"] = "write_failed"
        pipeline_state["action_audit_error"] = "audit_write_failed"
        logger.error("Privileged-action audit write failed")


def _audit_handler_failures(action):
    def decorate(handler):
        @wraps(handler)
        async def wrapped(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except Exception:
                _audit_action(action, "handler_failed")
                raise
        return wrapped
    return decorate


def _finalize_pipeline_run(run, status, category=None, episode_path=None, episode=None):
    # The coroutine and its pre-entry cancellation callback share this guard.
    if run.append_attempted:
        return
    run.finish(status, category)
    metadata_failed = False
    if episode_path is not None and episode is not None:
        try:
            attach_episode_record(episode_path, episode, run.data)
        except Exception:
            metadata_failed = True
            run.data["status"] = "failed"
            run.data["error_category"] = "episode_metadata_write_failed"
            logger.error("Episode provenance write failed")
    _finish_source_run(run)
    run.append_attempted = True
    try:
        append_record(STORAGE_DIR, "runs.jsonl", run.data)
        pipeline_state["provenance_status"] = "write_failed" if metadata_failed else "recorded"
        pipeline_state["provenance_error"] = "episode_metadata_write_failed" if metadata_failed else None
    except Exception:
        pipeline_state["provenance_status"] = "write_failed"
        pipeline_state["provenance_error"] = "audit_write_failed"
        logger.error("Pipeline-run audit write failed")


async def _observed_stage(run, name, operation, returned_status="completed"):
    with run.stage(name, returned_status):
        return await operation


async def run_daily_pipeline(*, run_record=None):
    global current_pipeline_task
    run = run_record if run_record is not None else RunRecord()
    terminal_status, terminal_error = "failed", None
    episode_path, saved_episode = None, None
    run.stage_updates = [("discovery", "unfinished", None)]
    pipeline_state["run_id"] = run.data["run_id"]
    pipeline_state["provenance_status"] = "pending"
    pipeline_state["provenance_error"] = None
    logger.info("Executing scheduled TechPulse daily ingestion and synthesis pipeline...")
    pipeline_state["running"] = True
    pipeline_state["stage"] = "checking"
    pipeline_state["progress"] = 15
    pipeline_state["message"] = "Checking source discovery readiness..."
    pipeline_state["error"] = None

    try:
        # Step 1: Ingestion with 30s hard timeout
        corpus = await _observed_stage(run, "ingestion", asyncio.wait_for(
            ingest_all_domains(diagnostics=run.data["ingestion"]), timeout=30.0))
        # Keep counts truthful even when an existing caller supplies a custom
        # ingestion function which does not populate optional feed diagnostics.
        run.data["ingestion"]["per_domain"] = {d: len(items) for d, items in corpus.items()}
        discovery = run.data["ingestion"].get("discovery")
        discovery_status = discovery.get("status") if isinstance(discovery, dict) and isinstance(discovery.get("status"), str) else None
        # Publication needs a durable run claim (frozen context). Disabled or
        # failed discovery, or a direct call without a claim, admits nothing.
        if discovery_status in ("disabled", "partial", "fixture_only", "failed"):
            _publish_source_check(run)
        frozen_context = run.data.get("frozen_run_context")
        if discovery_status in ("disabled", "failed") or not isinstance(frozen_context, dict):
            terminal_status = "failed"
            terminal_error = ("source_not_ready" if discovery_status == "disabled" else
                              "source_discovery_failed" if discovery_status == "failed" else
                              "source_not_admitted")
            run.stage_updates = [("discovery", "unready", "source_not_ready")] if discovery_status == "disabled" else \
                [("discovery", "unavailable", None)] if discovery_status == "failed" else \
                [("discovery", "partial" if discovery_status == "partial" else "healthy", None),
                 ("admission", "unready", "unready_profile")] if discovery_status in ("partial", "fixture_only") else \
                [("admission", "unready", "unready_profile")]
            message = ("TLDR discovery is disabled pending interface and use-rights verification." if discovery_status == "disabled" else
                       "TLDR discovery failed; no publisher articles were admitted." if discovery_status == "failed" else
                       "Discovery candidates require complete publisher article admission before episode creation.")
            pipeline_state.update(stage="error", progress=100,
                message=message + " Previous episodes remain available in history.",
                error=terminal_error, last_run=datetime.now(timezone.utc).isoformat())
            return

        pipeline_state.update(stage="synthesizing", progress=50,
                              message="Joining admitted sources, curation, generation and publication...")

        def _post_publication_cleanup():
            # Cleanup is a separate boundary: it can never undo a committed episode.
            with run.stage("retention", "call_returned"):
                cfg = load_config()
                cleanup = enforce_retention_policy(cfg.get("max_episodes_retained", 14))
                run.data["stages"]["retention"]["reported_deleted"] = cleanup.get("purged_episodes", 0)

        with run.stage("synthesis"):
            outcome = await execute_coordinated_run(
                STORAGE_DIR, run.data["run_id"], stages=publication_stages,
                diagnostics=run.data["ingestion"], post_publication=_post_publication_cleanup)
        updates = _stage_health_updates(outcome.stage_states)
        if discovery_status in ("partial", "fixture_only") and not any(
                stage == "discovery" for stage, _, _ in updates):
            updates.insert(0, ("discovery", "partial" if discovery_status == "partial" else "healthy", None))
        elif any(stage == "admission" and state != "unready" for stage, state, _ in updates) and not any(
                stage == "discovery" for stage, _, _ in updates):
            updates.insert(0, ("discovery", "healthy", None))
        run.stage_updates = updates
        if outcome.status == "completed":
            run.data["episode_id"] = outcome.episode_id
            run.data["stages"]["episode_write"]["status"] = "completed"
            terminal_status = "completed"
            pipeline_state.update(stage="complete", progress=100,
                message=f"New episode {outcome.episode_id} published.",
                last_episode_id=outcome.episode_id,
                last_run=datetime.now(timezone.utc).isoformat())
            logger.info("Published managed episode %s (audio=%s)", outcome.episode_id, outcome.audio_status)
        elif outcome.status == "no_content":
            terminal_status = "no_content"
            pipeline_state.update(stage="no_content", progress=100,
                message="No qualified articles available. Previous episodes remain available in history.",
                last_run=datetime.now(timezone.utc).isoformat())
        else:
            terminal_status = "failed"
            terminal_error = outcome.reason or "publication_failed"
            pipeline_state.update(stage="error", progress=100,
                message="Publication did not complete; nothing was published and previous episodes remain available.",
                error=terminal_error, last_run=datetime.now(timezone.utc).isoformat())
    except asyncio.CancelledError:
        terminal_status, terminal_error = "cancelled", "cancelled"
        logger.info("Pipeline task cancelled by user.")
        pipeline_state["running"] = False
        pipeline_state["stage"] = "idle"
        pipeline_state["progress"] = 0
        pipeline_state["message"] = "Pipeline stopped by user."
        pipeline_state["error"] = None
        raise
    except asyncio.TimeoutError:
        terminal_error = "timeout"
        pipeline_state["running"] = False
        pipeline_state["stage"] = "error"
        pipeline_state["error"] = "Operation timed out."
        pipeline_state["message"] = "Pipeline execution timed out. Aborted."
        logger.error("Pipeline timed out.")
    except Exception as e:
        terminal_error = error_category(e)
        pipeline_state["running"] = False
        pipeline_state["stage"] = "error"
        pipeline_state["error"] = terminal_error
        pipeline_state["message"] = "Pipeline failed. Check the run status for details."
        logger.error("Daily pipeline failed (category=%s)", terminal_error)
    finally:
        pipeline_state["running"] = False
        for stage in run.data["stages"].values():
            if stage["status"] == "running":
                stage.update(status=terminal_status, error_category=terminal_error)
                if "dedup_started" in locals():
                    stage["duration_ms"] = round((time.monotonic()-dedup_started)*1000, 3)
        _finalize_pipeline_run(run, terminal_status, terminal_error, episode_path, saved_episode)

class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000)
    episode_id: str = Field(min_length=4, max_length=32)
    request_id: Optional[str] = Field(default=None, max_length=128)
    attempt_id: Optional[str] = Field(default=None, max_length=128)
    client_idempotency_key: Optional[str] = Field(default=None, max_length=128)

    @field_validator("episode_id")
    @classmethod
    def _validate_episode_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not re.fullmatch(r"ep-[0-9]+", cleaned):
            raise ValueError("episode_id must match ep-<digits>")
        return cleaned

    @field_validator("query", "request_id", "attempt_id", "client_idempotency_key")
    @classmethod
    def _reject_control_chars(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        is_query = info.field_name == "query"
        for ch in value:
            code = ord(ch)
            if code == 0x7F or 0x80 <= code <= 0x9F or ch in ("\u0085", "\u2028", "\u2029"):
                raise ValueError("control characters are not permitted")
            if code < 0x20 and not (is_query and ch in ("\t", "\n", "\r")):
                raise ValueError("control characters are not permitted")
            if unicodedata.category(ch) in ("Cf", "Co", "Cs"):
                raise ValueError("format characters are not permitted")
        if is_query:
            if not value.strip():
                raise ValueError("query must not be blank")
        else:
            if not value:
                return None
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
                raise ValueError(f"{info.field_name} must be a safe ASCII identifier")
        return value

@app.get("/healthz")
async def health_check():
    raw_key = os.getenv("GEMINI_API_KEY", "")
    clean_key = raw_key.strip().strip('"').strip("'")
    key_configured = bool(clean_key and len(clean_key) > 10 and not clean_key.startswith("${"))
    episode_ids: set[str] = set()
    try:
        episode_ids = {
            f[:-5] for f in os.listdir(EPISODES_DIR)
            if re.fullmatch(r"ep-[0-9]+\.json", f)
        }
    except OSError:
        pass
    state_root = os.path.join(STORAGE_DIR, "state")
    if os.path.isdir(state_root):
        try:
            _managed_summaries, managed_ids = await run_in_threadpool(
                list_managed_episode_summaries, state_root
            )
            episode_ids.update(managed_ids)
        except Exception:
            pass
    ep_count = len(episode_ids)
    return {
        "status": "healthy",
        "service": "techpulse-os",
        "version": APP_VERSION,
        "gemini_api_key_configured": key_configured,
        "episodes_count": ep_count,
        "scheduler_running": scheduler.running,
        "scheduler_status": dict(scheduler_status),
        "pipeline_status": pipeline_state,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

@app.get("/api/episodes")
async def get_episodes(auth: bool = Depends(require_auth)):
    by_id: Dict[str, Dict[str, Any]] = {}
    managed_ids: set[str] = set()
    state_root = os.path.join(STORAGE_DIR, "state")
    if os.path.isdir(state_root):
        try:
            managed_summaries, managed_ids = await run_in_threadpool(
                list_managed_episode_summaries, state_root
            )
            by_id.update(managed_summaries)
        except EpisodeProjectionError as exc:
            if exc.status_code == 503:
                raise HTTPException(
                    status_code=503, detail=exc.detail, headers={"Retry-After": "5"}
                ) from exc
            logger.warning("Managed episode listing unavailable (%s)", exc.code)
    for f in get_sorted_episode_files():
        episode_id = f[:-5]
        if episode_id in managed_ids:
            continue
        try:
            with open(os.path.join(EPISODES_DIR, f), "r") as fp:
                saved = json.load(fp)
            if not isinstance(saved, dict) or saved.get("id") != episode_id:
                raise ValueError("retained episode identity mismatch")
            by_id[episode_id] = _retained_episode_view(saved)
        except (OSError, ValueError, TypeError) as exc:
            # Keep the retained identifier visible without inventing metadata
            # or downgrading a malformed captured record to never-captured.
            logger.warning("Retained episode %s unavailable (%s)", episode_id, type(exc).__name__)
            by_id[episode_id] = {
                "id": episode_id,
                "audio_url": "",
                "legacy_compatibility": {
                    "schema_version": 1,
                    "provenance": "unknown",
                    "evidence": "unavailable",
                    "full_article_features": "unavailable",
                    "reason": "Retained episode record unreadable or invalid",
                },
            }
    episodes = sorted(by_id.values(), key=_episode_sort_number, reverse=True)
    return {"episodes": episodes}

async def get_episode_detail(episode_id: str, auth: bool = Depends(require_auth)):
    """Raw internal legacy reader retained for existing non-API callers."""
    if not re.fullmatch(r"ep-[0-9]+", episode_id):
        raise HTTPException(status_code=404, detail="Episode not found")
    ep_file = os.path.join(EPISODES_DIR, f"{episode_id}.json")
    try:
        with open(ep_file, "r") as fp:
            saved = json.load(fp)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Episode not found")
    except (OSError, ValueError):
        raise HTTPException(status_code=409, detail="Retained episode record unavailable")
    if not isinstance(saved, dict) or saved.get("id") != episode_id:
        raise HTTPException(status_code=409, detail="Retained episode identity invalid")
    return saved


@app.get("/api/episodes/{episode_id}")
async def read_episode_detail(episode_id: str, auth: bool = Depends(require_auth)):
    if not re.fullmatch(r"ep-[0-9]+", episode_id):
        raise HTTPException(status_code=404, detail="Episode not found")
    state_root = os.path.join(STORAGE_DIR, "state")
    if os.path.isdir(state_root):
        try:
            projected = await run_in_threadpool(project_managed_episode, state_root, episode_id)
        except EpisodeProjectionError as exc:
            headers = {"Retry-After": "5"} if exc.status_code == 503 else None
            raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from exc
        if projected is not None:
            return projected
    saved = await get_episode_detail(episode_id, auth)
    try:
        return _retained_episode_view(saved)
    except (ValueError, TypeError):
        raise HTTPException(status_code=409, detail="Retained episode manifest or provenance invalid")


_READER_ARTICLE_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


@app.get("/api/episodes/{episode_id}/articles/{article_id}")
async def read_episode_article(
    episode_id: str,
    article_id: str,
    response: Response,
    auth: bool = Depends(require_auth),
):
    from src.acquisition.homelab_fetch import is_homelab_general_fetch_enabled
    from src.evidence_store import EvidenceStore, EvidenceUnavailable
    from src.state_store import StateStore, StoreIntegrityError

    no_store_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    response.headers.update(no_store_headers)
    if not re.fullmatch(r"ep-[0-9]{1,29}", episode_id):
        raise HTTPException(status_code=404, detail="Episode not found", headers=no_store_headers)
    if not _READER_ARTICLE_ID_RE.fullmatch(article_id):
        raise HTTPException(status_code=400, detail="Invalid article identifier", headers=no_store_headers)

    state_root = os.path.join(STORAGE_DIR, "state")
    if not os.path.isdir(state_root):
        raise HTTPException(status_code=404, detail="Saved article evidence unavailable", headers=no_store_headers)

    allow_homelab = is_homelab_general_fetch_enabled(os.environ)
    try:
        with StateStore.open(state_root) as store:
            ep = store.episode(episode_id)
            if not isinstance(ep, dict):
                raise HTTPException(status_code=404, detail="Episode not found", headers=no_store_headers)
            ev = EvidenceStore(store)
            for art_id in ep.get("artifacts") or ():
                if not isinstance(art_id, str) or not art_id.startswith("source-unit:"):
                    continue
                version_id = art_id[len("source-unit:"):]
                try:
                    unit = ev.read(version_id, environ=os.environ, allow_homelab=allow_homelab)
                except (EvidenceUnavailable, ValueError, TypeError):
                    continue
                if unit.article_id == article_id:
                    title = ""
                    paragraphs = []
                    for block in unit.blocks:
                        if block.kind == "heading" and not title and block.text.strip():
                            title = block.text.strip()
                        elif block.text.strip():
                            paragraphs.append(block.text.strip())
                    published_at = ""
                    for event in unit.publication.events:
                        if event.event_type == "publisher_publication" and event.status == "known":
                            published_at = event.raw_value
                            break
                    return {
                        "episode_id": episode_id,
                        "article_id": unit.article_id,
                        "title": title or unit.article_id,
                        "publisher": unit.publication.publisher,
                        "source_url": unit.publication.source_url,
                        "published_at": published_at,
                        "paragraphs": paragraphs,
                    }
    except StoreIntegrityError as exc:
        raise HTTPException(status_code=503, detail="Evidence store unavailable", headers=no_store_headers) from exc

    raise HTTPException(status_code=404, detail="Article not found in episode", headers=no_store_headers)


@app.get("/api/episodes/{episode_id}/chat")
async def read_episode_chat(episode_id: str, request: Request, response: Response, auth: bool = Depends(require_auth)):
    from src.settings import parse_deployment_profile
    no_store_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    response.headers.update(no_store_headers)
    try:
        profile = parse_deployment_profile()
    except ValueError:
        profile = "public"
    if (
        profile == "public"
        and not os.getenv("API_SECRET_KEY", "").strip()
        and not _has_valid_admin_session(request)
    ):
        raise HTTPException(status_code=401, detail="Authentication required on public deployments", headers=no_store_headers)
    if not re.fullmatch(r"ep-[0-9]{1,29}", episode_id):
        raise HTTPException(status_code=404, detail="Episode not found", headers=no_store_headers)
    state_root = os.path.join(STORAGE_DIR, "state")
    chat_view = None
    managed_present = False
    if os.path.isdir(state_root):
        try:
            chat_view, managed_present = await run_in_threadpool(
                read_episode_chat_history, state_root, episode_id
            )
        except EpisodeProjectionError as exc:
            headers = dict(no_store_headers)
            if exc.status_code == 503:
                headers["Retry-After"] = "5"
            raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from exc
        if managed_present:
            return chat_view
    try:
        await get_episode_detail(episode_id, auth)
    except HTTPException as exc:
        merged_headers = dict(no_store_headers)
        if exc.headers:
            merged_headers.update(exc.headers)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc
    if chat_view is not None:
        return chat_view
    return {
        "episode_id": episode_id,
        "history_complete": True,
        "completed_turns": [],
        "open_attempts": [],
        "attempts": [],
        "events_by_attempt": {},
    }

@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest, response: Response, auth: bool = Depends(require_auth)):
    from src.chat.runtime import execute_episode_chat

    no_store_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    response.headers.update(no_store_headers)
    status_code, payload = await execute_episode_chat(
        STORAGE_DIR,
        episode_id=req.episode_id,
        query=req.query,
        request_id=req.request_id,
        attempt_id=req.attempt_id,
        client_idempotency_key=req.client_idempotency_key,
    )
    if status_code != 200:
        raise HTTPException(
            status_code=status_code,
            detail=payload.get("detail", "Chat model and adapter are not approved"),
            headers=no_store_headers,
        )
    return payload

@app.post("/api/refresh")
@_audit_handler_failures("refresh")
async def manual_refresh(auth: bool = Depends(require_auth)):
    result = run_coordinator.start_manual()
    if result["status"] == "busy":
        _audit_action("refresh", "busy")
        return {"status": "busy", "message": "Ingestion pipeline is already actively running.", "state": pipeline_state}
    if result["status"] != "started":
        raise HTTPException(status_code=503, detail={"status": "blocked", "reason": result.get("reason")})
    pipeline_state.update(running=True, stage="processing", progress=0,
                          message="Coordinated worker accepted; read durable run status for completion.",
                          error=None, run_id=result["run_id"], provenance_status="pending",
                          provenance_error=None)
    _audit_action("refresh", "request_accepted", run_id=result["run_id"])
    return {"status": "ok", "message": "Ingestion and synthesis pipeline triggered in background.", "state": pipeline_state}

@app.post("/api/refresh/cancel")
@_audit_handler_failures("refresh_cancel")
async def cancel_refresh(auth: bool = Depends(require_auth)):
    result = run_coordinator.cancel_owned()
    if result["status"] == "no_active_task":
        _audit_action("refresh_cancel", "no_active_task")
        return {"status": "no_active_task", "message": "No coordinated worker is active.",
                "state": pipeline_state}
    _audit_action("refresh_cancel", "request_accepted", run_id=result.get("run_id"))
    if result["status"] != "stopped_pending_reconciliation":
        raise HTTPException(status_code=409, detail=result)
    # The owned worker group is confirmed stopped and the run lock is free, so
    # recovery may now close the claim from retained evidence (never a retry).
    reconciled = run_coordinator.reconcile_unfinished_runs()
    if reconciled.get("status") == "reconciled":
        pipeline_state.update(running=False, stage="idle", progress=0,
                              message=f"Worker stopped; run recorded as {reconciled['outcome']}.",
                              error=None)
        return {"status": "stopped_reconciled", "outcome": reconciled["outcome"],
                "episode_id": reconciled.get("episode_id"), "state": pipeline_state}
    pipeline_state.update(running=False, stage="blocked", progress=0,
                          message="Worker stopped; retained publication requires reconciliation.",
                          error="pending_reconciliation")
    return {"status": "stopped_pending_reconciliation", "state": pipeline_state}

@app.post("/api/refresh/reset")
@_audit_handler_failures("refresh_reset")
async def reset_refresh(auth: bool = Depends(require_auth)):
    result = run_coordinator.cancel_owned()
    if result["status"] != "no_active_task":
        _audit_action("refresh_reset", "handler_failed", run_id=result.get("run_id"))
        raise HTTPException(status_code=409, detail={"status": "blocked",
            "reason": "run_or_publication_reconciliation_required"})
    pipeline_state.update(running=False, stage="idle", progress=0,
                          message="Ready", error=None)
    _audit_action("refresh_reset", "no_active_task")
    return {"status": "reset", "message": "No active run was reset.", "state": pipeline_state}

@app.get("/api/refresh/status")
async def get_refresh_status(auth: bool = Depends(require_auth)):
    coordinated = run_coordinator.status()
    current_source_health = (load_source_health(STORAGE_DIR)
                             if coordinated.get("run_id") else source_health)
    state = {**pipeline_state, "source_health": current_source_health,
             "coordinated_run": coordinated}
    if coordinated.get("run_id") is not None:
        state["run_id"] = coordinated["run_id"]
        state["running"] = coordinated["status"] == "running"
        state["stage"] = coordinated["status"]
        if coordinated["status"] == "completed":
            state["progress"] = 100
        elif coordinated["status"] == "blocked":
            state["error"] = coordinated.get("reason")
    elif coordinated["status"] == "blocked":
        state.update(running=False, stage="blocked", error=coordinated.get("reason"))
    return state

@app.get("/api/settings")
async def get_settings(auth: bool = Depends(require_auth)):
    service = SettingsService(STORAGE_DIR)
    try:
        current = service.read()
    except SettingsIntegrityError as exc:
        kind = service.initialization_kind()
        detail = {"message": str(exc), "initialization": kind}
        if kind == "fresh":
            detail["fresh_defaults"] = SettingsService.fresh_defaults()
        raise HTTPException(status_code=409, detail=detail) from exc
    try:
        current["storage"] = get_storage_stats(current["config"]["max_episodes_retained"])
        current["storage_status"] = "available"
    except (OSError, StoreIntegrityError) as exc:
        logger.warning("Settings readable; storage statistics unavailable: %s", type(exc).__name__)
        current["storage"] = None
        current["storage_status"] = "unavailable"
    if scheduler.running:
        if (scheduler_status["bound_revision"] == current["revision"]
                and scheduler_status["status"] in ("ready", "busy", "started")):
            current["application_status"]["schedule"] = "applied"
        elif scheduler_status["status"] == "blocked":
            current["application_status"]["schedule"] = "unavailable"
    return current

class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: Dict[str, Any]
    expected_revision: int = Field(strict=True, ge=0)
    initialization: Optional[str] = None

@app.post("/api/settings")
async def update_settings(payload: SettingsUpdate, auth: bool = Depends(require_auth)):
    try:
        result = SettingsService(STORAGE_DIR).save(
            payload.config, expected_revision=payload.expected_revision,
            initialization=payload.initialization)
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail={"fields": exc.fields}) from exc
    except SettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SettingsIntegrityError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Required Settings commit or audit failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Settings could not be committed and audited") from exc
    try:
        result["storage"] = get_storage_stats(result["config"]["max_episodes_retained"])
        result["storage_status"] = "available"
    except (OSError, StoreIntegrityError) as exc:
        logger.warning("Settings committed; storage statistics unavailable: %s", type(exc).__name__)
        result["storage"] = None
        result["storage_status"] = "unavailable"
    return result

@app.post("/api/settings/cleanup")
@_audit_handler_failures("settings_cleanup")
async def trigger_storage_cleanup(auth: bool = Depends(require_auth)):
    cleanup_res = enforce_retention_policy()
    try:
        stats = get_storage_stats()
        storage_status = "available"
    except (OSError, StoreIntegrityError) as exc:
        logger.warning("Cleanup observed; storage statistics unavailable: %s", type(exc).__name__)
        stats = None
        storage_status = "unavailable"
    _audit_action("settings_cleanup", "handler_returned")
    return {
        "status": cleanup_res["status"],
        "cleanup": cleanup_res,
        "storage": stats,
        "storage_status": storage_status,
    }

# --- TP27: prevalidated saved full-article Markdown ZIP export ---------------

class _ClosingStreamingResponse(StreamingResponse):
    """Release export leases and staging on every outcome of the ASGI call.

    A client that disconnects before the first body chunk never starts the body
    generator and Starlette then skips background tasks, so cleanup cannot rely
    on either; ``cleanup`` is idempotent.
    """

    def __init__(self, *args, cleanup, **kwargs):
        super().__init__(*args, **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._cleanup()


@app.get("/api/episodes/{episode_id}/export-zip")
async def export_episode_zip(episode_id: str, auth: bool = Depends(require_auth)):
    """Whole-archive export of saved full articles; never summaries or partial output."""
    state_root = os.path.join(STORAGE_DIR, "state")
    try:
        prepared = await run_in_threadpool(
            prepare_episode_export, state_root, episode_id, os.path.join(state_root, "staging"))
    except ArticleExportError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"code": exc.code, "detail": exc.detail}) from exc
    try:
        return _ClosingStreamingResponse(
            prepared.iter_chunks(), media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{prepared.filename}"',
                     "Content-Length": str(prepared.size), "X-Content-Type-Options": "nosniff",
                     "Cache-Control": "no-store"},
            cleanup=prepared.close)
    except BaseException:
        prepared.close()
        raise


def _retired_export_detail():
    return {"code": "summary_export_retired",
            "detail": "Summary Markdown export is retired; use /api/episodes/{episode_id}/export-zip."}


@app.get("/api/export-markdown/{episode_id}")
async def export_markdown_file(episode_id: str, auth: bool = Depends(require_auth)):
    raise HTTPException(status_code=410, detail=_retired_export_detail())


@app.post("/api/export-vault")
async def export_vault(req: Optional[Dict[str, Any]] = None, auth: bool = Depends(require_auth)):
    raise HTTPException(status_code=410, detail=_retired_export_detail())


# --- TP29: recorded source health (no acquisition, model call or repair) -----

@app.get("/api/source-health")
async def get_source_health(auth: bool = Depends(require_auth)):
    return {"source_health": load_source_health(STORAGE_DIR)}


# --- TP22: in-app audio -------------------------------------------------------

MAX_AUDIO_RANGE_BYTES = 8 * 1024 * 1024
_RANGE_RE = re.compile(r"bytes=([0-9]{0,19})-([0-9]{0,19})\Z")


class _RangeNotSatisfiable(Exception):
    pass


class _AudioStoreBusy(Exception):
    """The retained store is locked or failing; the read is temporarily unavailable."""


def _parse_audio_range(header: Optional[str], size: int):
    """Return None (no Range) or one bounded inclusive (start, end) byte span."""
    if header is None:
        return None
    match = _RANGE_RE.fullmatch(header.strip())
    if match is None or size <= 0:
        raise _RangeNotSatisfiable()  # malformed, non-byte or multi-range
    first, last = match.groups()
    if first == "" and last == "":
        raise _RangeNotSatisfiable()
    try:
        if first == "":
            suffix = int(last)
            if suffix <= 0:
                raise _RangeNotSatisfiable()
            start, end = max(0, size - suffix), size - 1
        else:
            start = int(first)
            end = size - 1 if last == "" else min(int(last), size - 1)
            if start >= size or end < start:
                raise _RangeNotSatisfiable()
    except ValueError as exc:  # defensive: never let a hostile header become a 500
        raise _RangeNotSatisfiable() from exc
    return start, min(end, start + MAX_AUDIO_RANGE_BYTES - 1)


def _read_managed_main_audio(episode_id: str):
    """Read committed main_audio under a lifecycle lease; zero synthesis or repair.

    Returns (is_managed, bytes_or_None). A managed episode without a verified,
    decodable committed artifact is unavailable; it never falls back to a file.
    """
    state_root = os.path.join(STORAGE_DIR, "state")
    if not os.path.isdir(state_root):
        return False, None
    try:
        store = StateStore.open(state_root)
    except sqlite3.Error as exc:
        raise _AudioStoreBusy() from exc
    except (StoreIntegrityError, OSError):
        return False, None
    lease_id = "audio-" + uuid.uuid4().hex
    leased = False
    try:
        try:
            record = store.episode(episode_id)
        except sqlite3.Error as exc:
            raise _AudioStoreBusy() from exc
        except (StoreIntegrityError, ValueError):
            return True, None
        if record is None:
            return False, None
        audio = record["metadata"].get("audio")
        artifact_id = audio.get("artifact_id") if isinstance(audio, dict) else None
        if (not isinstance(audio, dict) or audio.get("status") != "available"
                or not isinstance(artifact_id, str)
                or not artifact_id.startswith(f"main-audio:{episode_id}:")
                or artifact_id not in record["artifacts"]):
            return True, None
        try:
            store.acquire_lifecycle_lease(lease_id, artifact_id)
            leased = True
            stored = store.read_artifact(artifact_id)
            if stored is None:
                return True, None
            body, metadata = stored
            valid, _reason, artifact = validate_main_audio_store_metadata(
                metadata, expected_episode_id=episode_id, expected_artifact_id=artifact_id,
                audio_bytes=body)
            if not valid or artifact is None:
                return True, None
            if not verify_decoded_audio_bytes(
                    body, expected_sha256=artifact.content_sha256,
                    expected_byte_length=artifact.byte_length).valid:
                return True, None
            row = store._db.execute("SELECT kind FROM artifacts WHERE artifact_id = ?",
                                    (artifact_id,)).fetchone()
            if row is None or row[0] != "main_audio":
                return True, None
            return True, body
        except sqlite3.Error as exc:
            raise _AudioStoreBusy() from exc
        except (StoreIntegrityError, ValueError, OSError):
            return True, None
    finally:
        try:
            if leased:
                store.release_lifecycle_lease(lease_id)
        except sqlite3.Error:
            logger.error("Audio read lease release failed")
        finally:
            store.close()


def _read_legacy_audio(filename: str) -> Optional[bytes]:
    episode_id = re.fullmatch(r"(ep-[0-9]+)(?:-([a-z]+))?\.mp3", filename).group(1)
    try:
        with open(os.path.join(EPISODES_DIR, f"{episode_id}.json"), "r") as fp:
            episode = json.load(fp)
        path = _retained_audio_path(episode, filename)
        if path is None:
            return None
        with open(path, "rb") as audio:
            return audio.read()
    except (OSError, ValueError):
        return None


def _load_audio_for_serving(filename: str) -> Optional[bytes]:
    match = re.fullmatch(r"(ep-[0-9]+)(?:-([a-z]+))?\.mp3", filename)
    if not match:
        return None
    episode_id, domain = match.groups()
    managed, body = _read_managed_main_audio(episode_id)
    if managed:
        # domain_audio is retired for managed episodes; only the one main file exists.
        return body if domain is None else None
    return _read_legacy_audio(filename)


@app.api_route("/audio/{filename}", methods=["GET", "HEAD"])
async def serve_audio(filename: str, request: Request, auth: bool = Depends(require_media_auth)):
    try:
        body = await run_in_threadpool(_load_audio_for_serving, filename)
    except _AudioStoreBusy:
        raise HTTPException(status_code=503, detail="Audio temporarily unavailable",
                            headers={"Retry-After": "5"})
    if body is None:
        raise HTTPException(status_code=404, detail="Audio unavailable")
    size = len(body)
    is_head = request.method.upper() == "HEAD"
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-cache",
               "X-Content-Type-Options": "nosniff"}
    try:
        span = _parse_audio_range(request.headers.get("range"), size)
    except _RangeNotSatisfiable:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    if span is None:
        return Response(content=b"" if is_head else body, media_type="audio/mpeg",
                        headers={**headers, "Content-Length": str(size)})
    start, end = span
    part = body[start:end + 1]
    return Response(content=b"" if is_head else part, status_code=206, media_type="audio/mpeg",
                    headers={**headers, "Content-Range": f"bytes {start}-{end}/{size}",
                             "Content-Length": str(len(part))})


# --- TP22: Podcast RSS retired ----------------------------------------------

@app.get("/feed.xml")
async def podcast_rss(request: Request):
    """Retired route: no RSS, enclosure or chapter output remains."""
    if "HOST_URL" in os.environ:
        try:
            resolve_configured_app_base(os.environ)
        except DeploymentConfigError as exc:
            if exc.reason != "private_http_opt_in_required":
                raise HTTPException(status_code=503, detail=exc.reason) from exc
    raise HTTPException(status_code=410, detail="Podcast RSS retired; use in-app playback")


class AuthSetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: str
    bootstrap_token: str


class AuthLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: str
    totp_code: Optional[str] = None
    recovery_code: Optional[str] = None


class MfaEnrollStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: Optional[str] = None
    totp_code: Optional[str] = None
    recovery_code: Optional[str] = None


class MfaEnrollVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    totp_code: str


class MfaDisableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str
    totp_code: Optional[str] = None
    recovery_code: Optional[str] = None


class ProviderManagedKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: str
    expected_revision: Optional[int] = Field(default=None, strict=True, ge=0)


class ProviderSourceSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Optional[int] = Field(default=None, strict=True, ge=0)


class ProviderKeyRotateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_key_version: Optional[str] = None


def _auth_no_store_headers() -> Dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }


def _auth_preflight(request: Request, *, mutating: bool) -> tuple[TransportPolicy, str]:
    policy = resolve_transport_policy()
    peer_ip = request.client.host if request.client else None
    try:
        client_ip = validate_proxy_and_client_ip(policy, peer_ip=peer_ip, headers=request.headers)
    except TransportPolicyError as exc:
        raise HTTPException(status_code=403, detail=exc.code) from exc
    if mutating:
        if not is_security_acceptance_active():
            raise HTTPException(
                status_code=503,
                detail="Admin authentication is pending independent security acceptance",
            )
        if not policy.allowed:
            raise HTTPException(status_code=403, detail=policy.block_reason or "transport_blocked")
        try:
            validate_origin(policy, request.headers)
        except TransportPolicyError as exc:
            raise HTTPException(status_code=403, detail=exc.code) from exc
    return policy, client_ip


def _require_auth_session_and_csrf(request: Request, service: AdminAuthService) -> str:
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    validated = service.validate_session(session_token) if session_token else None
    if validated is None:
        raise HTTPException(status_code=401, detail="Unauthorized: valid admin session required")
    _record, expected_csrf = validated
    csrf_token = request.headers.get("X-CSRF-Token")
    if not isinstance(csrf_token, str) or not csrf_token or not constant_time_equals(csrf_token.strip(), expected_csrf):
        raise HTTPException(status_code=403, detail="csrf_invalid")
    return session_token


async def _dep_auth_read_preflight(request: Request) -> tuple[TransportPolicy, str]:
    return _auth_preflight(request, mutating=False)


async def _dep_auth_write_preflight(request: Request) -> tuple[TransportPolicy, str]:
    return _auth_preflight(request, mutating=True)


async def _dep_auth_session_csrf(request: Request) -> str:
    return _require_auth_session_and_csrf(request, AdminAuthService(STORAGE_DIR))


def _set_auth_cookie(response: Response, policy: TransportPolicy, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ABSOLUTE_TIMEOUT_SECONDS,
        httponly=True,
        secure=policy.cookie_secure,
        samesite=policy.cookie_samesite,
        path="/",
    )


def _clear_auth_cookie(response: Response, policy: TransportPolicy) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=policy.cookie_secure,
        samesite=policy.cookie_samesite,
    )


@app.get("/auth/status")
async def auth_status(request: Request, _preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_read_preflight)):
    service = AdminAuthService(STORAGE_DIR)
    snapshot, csrf_token = service.get_status(request.cookies.get(SESSION_COOKIE_NAME))
    payload = snapshot.to_public_dict()
    if csrf_token is not None:
        payload["csrf_token"] = csrf_token
    return JSONResponse(content=payload, headers=_auth_no_store_headers())


@app.post("/auth/setup")
async def auth_setup(
    payload: AuthSetupRequest,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
):
    policy, client_ip = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.complete_bootstrap(
            payload.username, payload.password, payload.bootstrap_token, client_ip=client_ip
        )
    except AuthValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (AuthConflictError, AuthIntegrityError) as exc:
        logger.warning("Admin bootstrap failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=409, detail="Bootstrap unavailable or state integrity error") from exc
    if not outcome.ok:
        status_code = (
            429
            if outcome.status == "rate_limited"
            else (503 if outcome.reason == "bootstrap_token_unconfigured" else 403)
        )
        raise HTTPException(status_code=status_code, detail=outcome.reason or "bootstrap_rejected")
    response = JSONResponse(
        content={
            "status": outcome.status,
            "username": outcome.username,
            "mfa_enabled": outcome.mfa_enabled,
            "csrf_token": outcome.csrf_token,
            "transport_warning": policy.transport_warning,
        },
        headers=_auth_no_store_headers(),
    )
    _set_auth_cookie(response, policy, outcome.session_token)
    return response


@app.post("/auth/login")
async def auth_login(
    payload: AuthLoginRequest,
    request: Request,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
):
    policy, client_ip = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.login(
            payload.username,
            payload.password,
            totp_code=payload.totp_code,
            recovery_code=payload.recovery_code,
            client_ip=client_ip,
            current_session_token=request.cookies.get(SESSION_COOKIE_NAME),
        )
    except AuthIntegrityError as exc:
        logger.warning("Admin login failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Authentication state unavailable") from exc
    if not outcome.ok:
        if outcome.status == "rate_limited":
            raise HTTPException(status_code=429, detail=outcome.reason or "rate_limited")
        if outcome.status == "blocked":
            raise HTTPException(status_code=503, detail=outcome.reason or "auth_blocked")
        if outcome.status == "mfa_required":
            return JSONResponse(
                content={
                    "status": "mfa_required",
                    "mfa_enabled": True,
                    "detail": "Authenticator or recovery code required",
                },
                status_code=401,
                headers=_auth_no_store_headers(),
            )
        raise HTTPException(status_code=401, detail=outcome.reason or "invalid_credentials")
    response = JSONResponse(
        content={
            "status": outcome.status,
            "username": outcome.username,
            "mfa_enabled": outcome.mfa_enabled,
            "csrf_token": outcome.csrf_token,
            "transport_warning": policy.transport_warning,
        },
        headers=_auth_no_store_headers(),
    )
    _set_auth_cookie(response, policy, outcome.session_token)
    return response


@app.post("/auth/logout")
async def auth_logout(
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, _ = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.logout(session_token)
    except AuthIntegrityError as exc:
        logger.warning("Admin logout failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Authentication state unavailable") from exc
    if not outcome.ok:
        raise HTTPException(status_code=401, detail=outcome.reason or "session_invalid")
    response = JSONResponse(content={"status": outcome.status}, headers=_auth_no_store_headers())
    _clear_auth_cookie(response, policy)
    return response


@app.post("/auth/mfa/enroll")
async def auth_mfa_enroll(
    payload: MfaEnrollStartRequest,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, client_ip = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.start_mfa_enrollment(
            session_token,
            password=payload.password,
            current_totp_code=payload.totp_code,
            current_recovery_code=payload.recovery_code,
            client_ip=client_ip,
        )
    except AuthIntegrityError as exc:
        logger.warning("MFA enroll failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Authentication state unavailable") from exc
    if not outcome.ok:
        code = 429 if outcome.status == "rate_limited" else (503 if outcome.status == "blocked" else 401)
        raise HTTPException(status_code=code, detail=outcome.reason or "mfa_enrollment_rejected")
    return JSONResponse(
        content={
            "status": outcome.status,
            "mfa_enabled": outcome.mfa_enabled,
            "enrollment_secret": outcome.enrollment_secret,
            "enrollment_uri": outcome.enrollment_uri,
            "transport_warning": policy.transport_warning,
        },
        headers=_auth_no_store_headers(),
    )


@app.post("/auth/mfa/verify")
async def auth_mfa_verify(
    payload: MfaEnrollVerifyRequest,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, client_ip = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.verify_mfa_enrollment(session_token, payload.totp_code, client_ip=client_ip)
    except AuthIntegrityError as exc:
        logger.warning("MFA verify failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Authentication state unavailable") from exc
    if not outcome.ok:
        code = 429 if outcome.status == "rate_limited" else (503 if outcome.status == "blocked" else 401)
        raise HTTPException(status_code=code, detail=outcome.reason or "mfa_verification_rejected")
    response = JSONResponse(
        content={
            "status": outcome.status,
            "mfa_enabled": outcome.mfa_enabled,
            "csrf_token": outcome.csrf_token,
            "recovery_codes": list(outcome.recovery_codes),
            "transport_warning": policy.transport_warning,
        },
        headers=_auth_no_store_headers(),
    )
    _set_auth_cookie(response, policy, outcome.session_token)
    return response


@app.post("/auth/mfa/disable")
async def auth_mfa_disable(
    payload: MfaDisableRequest,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, client_ip = preflight
    service = AdminAuthService(STORAGE_DIR)
    try:
        outcome = service.disable_mfa(
            session_token,
            password=payload.password,
            totp_code=payload.totp_code,
            recovery_code=payload.recovery_code,
            client_ip=client_ip,
        )
    except AuthIntegrityError as exc:
        logger.warning("MFA disable failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Authentication state unavailable") from exc
    if not outcome.ok:
        code = 429 if outcome.status == "rate_limited" else (503 if outcome.status == "blocked" else 401)
        raise HTTPException(status_code=code, detail=outcome.reason or "mfa_disable_rejected")
    response = JSONResponse(
        content={
            "status": outcome.status,
            "mfa_enabled": outcome.mfa_enabled,
            "csrf_token": outcome.csrf_token,
            "transport_warning": policy.transport_warning,
        },
        headers=_auth_no_store_headers(),
    )
    _set_auth_cookie(response, policy, outcome.session_token)
    return response


@app.post("/auth/providers/rotate-key")
async def auth_providers_rotate_key(
    payload: Optional[ProviderKeyRotateRequest] = None,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    _session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, _ = preflight
    req = payload if payload is not None else ProviderKeyRotateRequest()
    try:
        result = SettingsService(STORAGE_DIR).rotate_provider_key_encryption_key(
            new_key_version=req.new_key_version
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail={"fields": exc.fields}) from exc
    except ProviderKeyError as exc:
        logger.warning("Provider key rotation unavailable (%s)", exc.reason)
        raise HTTPException(status_code=503, detail="Provider key rotation prerequisite unavailable") from exc
    except ProviderKeyCryptoError as exc:
        logger.warning("Provider key rotation failed closed (%s)", exc.reason)
        raise HTTPException(
            status_code=409,
            detail="Provider key rotation failed closed; existing state preserved",
        ) from exc
    except (SettingsIntegrityError, StoreIntegrityError) as exc:
        logger.warning("Provider key rotation state unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Settings state unavailable") from exc
    except Exception as exc:
        logger.error("Provider key rotation audit or commit failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Provider key rotation could not be committed") from exc
    return JSONResponse(
        content={**result, "transport_warning": policy.transport_warning},
        headers=_auth_no_store_headers(),
    )


@app.post("/auth/providers/{provider}/managed")
async def auth_provider_set_managed(
    provider: str,
    payload: ProviderManagedKeyRequest,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    _session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, _ = preflight
    try:
        result = SettingsService(STORAGE_DIR).set_managed_provider_key(
            provider,
            payload.api_key,
            expected_revision=payload.expected_revision,
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail={"fields": exc.fields}) from exc
    except SettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProviderKeyError as exc:
        logger.warning("Managed provider key protection unavailable (%s)", exc.reason)
        raise HTTPException(status_code=503, detail="Provider key protection is unavailable") from exc
    except (SettingsIntegrityError, StoreIntegrityError) as exc:
        logger.warning("Managed provider key save failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Settings state unavailable") from exc
    except Exception as exc:
        logger.error("Managed provider key commit or audit failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Provider credential could not be committed and audited",
        ) from exc
    return JSONResponse(
        content={**result, "transport_warning": policy.transport_warning},
        headers=_auth_no_store_headers(),
    )


async def _probe_provider_connection(provider: str, api_key: str, transport: Any = None) -> tuple[bool, str, str]:
    import httpx

    try:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=8.0,
            transport=transport,
        ) as client:
            if provider == "gemini":
                resp = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": api_key},
                )
            else:
                resp = await client.get(
                    "https://openrouter.ai/api/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
    except (httpx.HTTPError, OSError, TimeoutError):
        return False, "unreachable", "Could not reach provider API (timeout or network error)."
    if resp.status_code == 200:
        return True, "verified", f"{provider.capitalize()} API key verified."
    if resp.status_code in (401, 403):
        return False, "rejected", f"{provider.capitalize()} rejected the API key (HTTP {resp.status_code})."
    return False, "error", f"{provider.capitalize()} returned HTTP {resp.status_code}."


_PROVIDER_TEST_COOLDOWN_SECONDS = 2.0
_PROVIDER_TEST_LAST_CALL: Dict[str, float] = {}


@app.post("/auth/providers/{provider}/test")
async def auth_provider_test_connection(
    provider: str,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    session_token: str = Depends(_dep_auth_session_csrf),
):
    if provider not in ("gemini", "openrouter"):
        raise HTTPException(status_code=404, detail="Unknown provider")
    now_mono = time.monotonic()
    rate_key = hashlib.sha256(f"{session_token}:{provider}".encode("utf-8")).hexdigest()[:16]
    last_call = _PROVIDER_TEST_LAST_CALL.get(rate_key, 0.0)
    if now_mono - last_call < _PROVIDER_TEST_COOLDOWN_SECONDS:
        raise HTTPException(
            status_code=429,
            detail="Please wait a moment before testing again.",
            headers=_auth_no_store_headers(),
        )
    if len(_PROVIDER_TEST_LAST_CALL) >= 256:
        cutoff = now_mono - (_PROVIDER_TEST_COOLDOWN_SECONDS * 2)
        for k, ts in list(_PROVIDER_TEST_LAST_CALL.items()):
            if ts < cutoff:
                _PROVIDER_TEST_LAST_CALL.pop(k, None)
    _PROVIDER_TEST_LAST_CALL[rate_key] = now_mono
    try:
        credential = SettingsService(STORAGE_DIR).resolve_provider_credential(provider)
    except (
        SettingsIntegrityError,
        StoreIntegrityError,
        ProviderKeyError,
        ProviderKeyCryptoError,
        ValueError,
    ) as exc:
        logger.warning("Provider connection test credential lookup failed closed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Provider credential state unavailable",
            headers=_auth_no_store_headers(),
        ) from exc
    if not credential.available or not credential.api_key:
        return JSONResponse(
            content={
                "ok": False,
                "provider": provider,
                "status": "missing",
                "message": f"No {provider.capitalize()} API key is currently configured.",
            },
            headers=_auth_no_store_headers(),
        )
    ok, status, message = await _probe_provider_connection(provider, credential.api_key)
    return JSONResponse(
        content={"ok": ok, "provider": provider, "status": status, "message": message},
        headers=_auth_no_store_headers(),
    )


@app.post("/auth/providers/{provider}/environment")
async def auth_provider_select_environment(
    provider: str,
    payload: Optional[ProviderSourceSwitchRequest] = None,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    _session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, _ = preflight
    req = payload if payload is not None else ProviderSourceSwitchRequest()
    try:
        result = SettingsService(STORAGE_DIR).select_environment_provider_source(
            provider,
            expected_revision=req.expected_revision,
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail={"fields": exc.fields}) from exc
    except SettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (SettingsIntegrityError, StoreIntegrityError) as exc:
        logger.warning("Environment provider source switch failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Settings state unavailable") from exc
    except Exception as exc:
        logger.error("Environment provider source commit or audit failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Provider source switch could not be committed and audited",
        ) from exc
    return JSONResponse(
        content={**result, "transport_warning": policy.transport_warning},
        headers=_auth_no_store_headers(),
    )


@app.post("/auth/providers/{provider}/disable")
async def auth_provider_disable(
    provider: str,
    payload: Optional[ProviderSourceSwitchRequest] = None,
    preflight: tuple[TransportPolicy, str] = Depends(_dep_auth_write_preflight),
    _session_token: str = Depends(_dep_auth_session_csrf),
):
    policy, _ = preflight
    req = payload if payload is not None else ProviderSourceSwitchRequest()
    try:
        result = SettingsService(STORAGE_DIR).remove_provider_key(
            provider,
            expected_revision=req.expected_revision,
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail={"fields": exc.fields}) from exc
    except SettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (SettingsIntegrityError, StoreIntegrityError) as exc:
        logger.warning("Provider credential disable failed closed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Settings state unavailable") from exc
    except Exception as exc:
        logger.error("Provider credential disable commit or audit failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Provider credential removal could not be committed and audited",
        ) from exc
    return JSONResponse(
        content={**result, "transport_warning": policy.transport_warning},
        headers=_auth_no_store_headers(),
    )


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/favicon.svg", include_in_schema=False)
async def serve_favicon():
    fav_file = os.path.join(STATIC_DIR, "favicon.svg")
    if os.path.exists(fav_file):
        return FileResponse(fav_file, media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Favicon not found")

# Root Route with No-Cache headers to prevent stale UI caching
@app.get("/", response_class=FileResponse)
async def serve_root():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(
            index_file,
            media_type="text/html",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
                **_SPA_SECURITY_HEADERS,
            }
        )
    raise HTTPException(status_code=404, detail="Frontend index.html not found")

# Mount SPA Static Assets & Frontend
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static_root")

if __name__ == "__main__":
    run_listener_serve()
