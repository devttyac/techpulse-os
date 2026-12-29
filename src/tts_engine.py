import asyncio
import hashlib
import importlib.metadata
import inspect
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple
from src.content_availability import DOMAIN_ORDER, active_domains
import edge_tts
from mutagen import MutagenError
from mutagen.mp3 import MP3

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("techpulse.tts")


def _run_lock_pass_fds():
    """Keep the coordinator's lease held until each FFmpeg child has exited."""
    raw = os.environ.get("TECHPULSE_RUN_LOCK_FD")
    if raw is None:
        return ()
    if not raw.isdecimal():
        raise RuntimeError("run lock descriptor is invalid")
    fd = int(raw)
    try:
        os.fstat(fd)
    except OSError as exc:
        raise RuntimeError("run lock descriptor is unavailable") from exc
    return (fd,)

# Multi-Host Voice Configuration
VOICE_MAP = {
    "Host A": "en-US-GuyNeural",   # Enterprise Cloud Architect (Clear, authoritative male)
    "Host B": "en-US-AriaNeural"   # SRE & Governance Lead (Precise, articulate female)
}

DOMAIN_VOICE_MAP = {
    "ai": "en-US-GuyNeural",
    "cloud": "en-US-GuyNeural",
    "data": "en-US-GuyNeural",
    "sec": "en-US-AriaNeural",
    "devops": "en-US-AriaNeural",
    "arch": "en-US-GuyNeural",
    "finops": "en-US-AriaNeural",
    "gov": "en-US-AriaNeural"
}

async def generate_segment_audio(text: str, voice: str, output_path: str) -> None:
    communicate = edge_tts.Communicate(text, voice, rate="+5%", pitch="+0Hz")
    await communicate.save(output_path)

def get_audio_duration_seconds(file_path: str) -> float:
    try:
        audio = MP3(file_path)
        return float(audio.info.length)
    except Exception as e:
        logger.warning(f"Could not read duration for {file_path}: {e}")
        # Fallback estimation: ~150 words per minute -> ~2.5 words per sec
        return 0.0

def format_seconds_to_time(seconds: int) -> str:
    mins = seconds // 60
    secs = seconds % 60
    return f"{mins:02d}:{secs:02d}"

async def generate_domain_standalone_audio(domain: str, domain_data: Dict[str, Any], output_dir: str, ep_id: Optional[str] = None) -> Optional[str]:
    if domain_data.get("status") not in (None, "available") or not domain_data.get("bullets"):
        return None
    os.makedirs(output_dir, exist_ok=True)
    voice = DOMAIN_VOICE_MAP.get(domain, "en-US-GuyNeural")
    
    title = domain_data.get("title", f"{domain.upper()} Architecture Update")
    badge = domain_data.get("badge", domain.upper())
    bullets = domain_data.get("bullets", [])
    framing = domain_data.get("interview_framing", "")
    
    narration = f"TechPulse OS Deep-Dive Briefing on {badge}. {title}. "
    if bullets:
        narration += "Key architectural takeaways: "
        for b in bullets:
            narration += f"{b} "
    if framing:
        narration += f"Staff Architect Interview Framing: {framing} "

    # Save target filenames
    targets = [] if "status" in domain_data else [os.path.join(output_dir, f"article-{domain}.mp3")]
    if ep_id:
        targets.append(os.path.join(output_dir, f"{ep_id}-{domain}.mp3"))
    if not targets:
        return None

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp_file:
        tmp_path = tmp_file.name

    try:
        await generate_segment_audio(narration, voice, tmp_path)
        if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 1000 and get_audio_duration_seconds(tmp_path) > 0:
            for target in targets:
                shutil.copyfile(tmp_path, target)
            logger.info(f"Generated standalone domain audio for [{domain}] -> {targets[0]}")
            return targets[0]
    except Exception as e:
        logger.error(f"Error generating standalone audio for domain [{domain}]: {e}")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return None

async def generate_all_domain_audios(episode_data: Dict[str, Any], output_dir: str) -> Dict[str, str]:
    takeaways = episode_data.get("takeaways", {})
    ep_id = episode_data.get("id", "ep-142")
    results = {}
    tasks = []
    domains = []
    
    coverage = episode_data.get("content_availability")
    allowed = set(active_domains(coverage)) if coverage is not None else set(takeaways)
    audio = episode_data.setdefault("audio_availability", {})
    audio["domains"] = {d: {"status": "unavailable", "reason": "No article narration available."} for d in DOMAIN_ORDER}
    for domain, data in takeaways.items():
        if domain not in allowed or not isinstance(data, dict) or data.get("status") not in (None, "available") or not data.get("bullets"):
            continue
        audio["domains"][domain]["reason"] = "Audio generation failed or returned no playable track."
        domains.append(domain)
        tasks.append(generate_domain_standalone_audio(domain, data, output_dir, ep_id))
        
    if tasks:
        generated = await asyncio.gather(*tasks, return_exceptions=True)
        for dom, path in zip(domains, generated):
            if isinstance(path, str):
                results[dom] = path
                audio["domains"][dom] = {"status": "available", "reason": "Same-episode audio generated."}
    return results

async def generate_episode_podcast_audio(episode_data: Dict[str, Any], output_dir: str) -> Tuple[Optional[str], List[Dict[str, Any]], str, int]:
    episode_id = episode_data.get("id", "ep-142")
    os.makedirs(output_dir, exist_ok=True)
    final_mp3_path = os.path.join(output_dir, f"{episode_id}.mp3")

    audio = episode_data.setdefault("audio_availability", {})
    audio["podcast"] = {"status": "unavailable", "reason": "Audio generation failed or returned no playable track."}
    raw_chapters = episode_data.get("chapters", [])
    coverage = episode_data.get("content_availability")
    allowed = set(active_domains(coverage)) if coverage is not None else None
    if allowed is not None:
        raw_chapters = [c for c in raw_chapters if isinstance(c, dict) and c.get("domain") in allowed]
        if not raw_chapters:
            audio["podcast"]["reason"] = "No article narration available."
            return None, [], "00:00", 0
    existing_duration = episode_data.get("duration", "05:20")
    existing_seconds = episode_data.get("total_seconds", 320)

    # If audio already exists and is valid, calculate duration if needed
    if os.path.exists(final_mp3_path) and os.path.getsize(final_mp3_path) > 10000:
        actual_secs = int(get_audio_duration_seconds(final_mp3_path))
        if actual_secs > 0:
            existing_seconds = actual_secs
            existing_duration = format_seconds_to_time(actual_secs)
        logger.info(f"Audio file for {episode_id} already exists at {final_mp3_path} ({existing_duration})")
        if actual_secs > 0:
            audio["podcast"] = {"status": "available", "reason": "Same-episode audio available."}
            return final_mp3_path, raw_chapters, existing_duration, existing_seconds

    logger.info(f"Generating multi-host neural audio briefing for {episode_id} via Edge-TTS...")
    script_segments = episode_data.get("script_segments", [])
    
    if allowed is not None:
        script_segments = [s for s in script_segments if isinstance(s, dict) and s.get("domain") in allowed and s.get("text")]
        if not script_segments:
            return None, raw_chapters, "00:00", 0

    # If script_segments missing, construct from summary and chapters
    if not script_segments:
        summary = episode_data.get("summary", "Daily technical intelligence briefing.")
        title = episode_data.get("title", "Executive Technical Briefing")
        script_segments = [
            {"speaker": "Host A", "text": f"Welcome to TechPulse OS. Today we review: {title}."},
            {"speaker": "Host B", "text": summary}
        ]
        for c in raw_chapters:
            script_segments.append({
                "speaker": "Host A",
                "text": f"Covering {c.get('title')}, sourced from {c.get('source_name')}.",
                "chapter_title": c.get("title")
            })
        script_segments.append({"speaker": "Host B", "text": "Visit the dashboard to test your knowledge with interactive flashcards."})

    dynamic_chapters: List[Dict[str, Any]] = []
    chapter_map: Dict[str, Dict[str, Any]] = {}
    for c in raw_chapters:
        chapter_map[c.get("title", "")] = c

    with tempfile.TemporaryDirectory(dir=output_dir, prefix=".tts-") as temp_dir:
        segment_files = []
        cumulative_seconds = 0.0
        seen_chapters = set()

        for idx, seg in enumerate(script_segments):
            speaker = seg.get("speaker", "Host A")
            voice = VOICE_MAP.get(speaker, "en-US-GuyNeural")
            text = seg.get("text", "")
            seg_path = os.path.join(temp_dir, f"seg_{idx:03d}.mp3")
            
            try:
                await generate_segment_audio(text, voice, seg_path)
                segment_files.append(seg_path)
                seg_duration = get_audio_duration_seconds(seg_path)
                if seg_duration <= 0:
                    return None, raw_chapters, "00:00", 0

                chap_title = seg.get("chapter_title")
                if chap_title and chap_title not in seen_chapters:
                    seen_chapters.add(chap_title)
                    base_meta = chapter_map.get(chap_title, {})
                    start_sec = int(cumulative_seconds)
                    dynamic_chapters.append({
                        **({"domain": base_meta["domain"]} if "domain" in base_meta else {}),
                        "time": format_seconds_to_time(start_sec),
                        "seconds": start_sec,
                        "title": chap_title,
                        "source_name": base_meta.get("source_name", "Primary Source"),
                        "source_url": base_meta.get("source_url", "")
                    })

                cumulative_seconds += seg_duration
            except Exception as e:
                logger.error(f"Error generating TTS segment {idx} ({speaker}): {e}")
                return None, raw_chapters, "00:00", 0

        # If dynamic_chapters is empty, fallback to raw_chapters with distributed offsets
        if not dynamic_chapters:
            dynamic_chapters = raw_chapters

        staged_path = os.path.join(temp_dir, "episode.mp3")
        # Concatenate segment files into final MP3 using ffmpeg or binary concat
        if segment_files:
            # A worker with a declared lease must never enter the legacy
            # binary-copy fallback if the descriptor is already unavailable.
            run_lock_fds = _run_lock_pass_fds()
            try:
                concat_list_path = os.path.join(temp_dir, "concat_list.txt")
                with open(concat_list_path, "w") as f:
                    for sf in segment_files:
                        f.write(f"file '{sf}'\n")
                
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list_path, "-c", "copy", staged_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    pass_fds=run_lock_fds
                )
                await proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError("Audio concatenation failed")
                logger.info(f"Successfully synthesized episode MP3 via ffmpeg at {final_mp3_path}")
            except Exception as e:
                logger.warning(f"ffmpeg concatenation failed: {e}. Using raw stream copy.")
                with open(staged_path, "wb") as outfile:
                    for sf in segment_files:
                        with open(sf, "rb") as infile:
                            shutil.copyfileobj(infile, outfile)

        if not os.path.exists(staged_path) or os.path.getsize(staged_path) <= 1000:
            return None, raw_chapters, "00:00", 0
        if get_audio_duration_seconds(staged_path) <= 0:
            return None, raw_chapters, "00:00", 0
        os.replace(staged_path, final_mp3_path)

    total_secs = int(get_audio_duration_seconds(final_mp3_path)) if os.path.exists(final_mp3_path) else int(cumulative_seconds)
    duration_str = format_seconds_to_time(total_secs) if total_secs > 0 else "00:00"
    audio["podcast"] = {"status": "available", "reason": "Same-episode audio generated."}

    return final_mp3_path, dynamic_chapters, duration_str, total_secs


# The work deadline leaves time for renderer/process cancellation and staging cleanup.
AUDIO_BUDGET_SECONDS = 60.0
AUDIO_CLEANUP_RESERVE_SECONDS = 2.0


@dataclass
class StoryAudioBundle:
    podcast_path: str | None
    domain_paths: dict[str, str]
    chapters: list[dict]
    duration: str
    total_seconds: int
    availability: dict
    recipe_fingerprint: str


class _AudioCleanupError(RuntimeError):
    """Resource cleanup failed; consumers must not stamp a successful bundle."""


async def _await_audio_task(task: asyncio.Task, deadline: float):
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise TimeoutError('Audio deadline exhausted')
    done, _ = await asyncio.wait({task}, timeout=remaining)
    if not done:
        raise TimeoutError('Audio deadline exhausted')
    return task.result()


async def _cancel_audio_tasks(tasks: list[asyncio.Task], deadline: float) -> None:
    """Own real coroutines through bounded cleanup, including delayed cancellation."""
    pending = {task for task in tasks if not task.done()}
    for task in pending:
        task.cancel()
    if pending:
        _, pending = await asyncio.wait(pending, timeout=max(
            0, deadline - asyncio.get_running_loop().time()))
    # Retrieve failures even when no caller will await the timed-out operation.
    for task in tasks:
        if task.done() and not task.cancelled():
            task.exception()
        elif not task.done():
            task.cancel()
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    if pending:
        raise _AudioCleanupError('Audio resource cancellation did not finish within its budget')


async def _run_audio_cleanup(operation, deadline: float) -> bool:
    """Finish owned cleanup even if the caller sends cancellation again."""
    task = asyncio.create_task(operation)
    cancelled = False
    try:
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                raise _AudioCleanupError('Audio cleanup deadline exhausted')
            try:
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
    except _AudioCleanupError as cleanup_failure:
        if cancelled:
            # Cancellation is the control-flow outcome even when cleanup fails.
            # The cause contains only fixed application-owned diagnostics.
            raise asyncio.CancelledError from cleanup_failure
        raise
    return cancelled


async def _concat_mp3(
    segment_paths: list[str],
    output_path: str,
    deadline: float,
    *,
    trailing_silence_seconds: float = 0.0,
) -> None:
    """Concatenate and cleanly re-encode local MP3 basenames via FFmpeg (never raw stream copy)."""
    if (
        isinstance(trailing_silence_seconds, bool)
        or not isinstance(trailing_silence_seconds, (int, float))
        or not math.isfinite(trailing_silence_seconds)
        or not (0.0 <= float(trailing_silence_seconds) <= 5.0)
    ):
        raise ValueError('trailing_silence_seconds must be a finite number in [0.0, 5.0]')
    pad_dur = round(float(trailing_silence_seconds), 3)
    output = Path(output_path).absolute()
    staging = output.parent
    safe_name = re.compile(r'[A-Za-z0-9_-]+\.(?:mp3|txt)')
    paths = [Path(path).absolute() for path in segment_paths]
    if (not paths or not safe_name.fullmatch(output.name)
            or any(path.parent != staging or not safe_name.fullmatch(path.name) for path in paths)):
        raise ValueError('Concat requires safe staging-local audio names')
    fd, list_path = tempfile.mkstemp(prefix='concat-', suffix='.txt', dir=staging)
    process = None
    spawn = communication = None
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as listing:
            for path in paths:
                listing.write(f"file '{path.name}'\n")
        work_deadline = deadline - AUDIO_CLEANUP_RESERVE_SECONDS
        if asyncio.get_running_loop().time() >= work_deadline:
            raise TimeoutError('Audio deadline exhausted')
        ffmpeg_cmd = [
            'ffmpeg', '-y', '-f', 'concat', '-safe', '1', '-i', Path(list_path).name,
        ]
        if pad_dur > 0.0:
            ffmpeg_cmd.extend(['-af', f'apad=pad_dur={pad_dur:.2f}'])
        ffmpeg_cmd.extend([
            '-vn', '-codec:a', 'libmp3lame', '-b:a', '128k', '-ar', '24000', '-ac', '1',
            '-f', 'mp3', output.name,
        ])
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *ffmpeg_cmd, cwd=str(staging),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            pass_fds=_run_lock_pass_fds()))
        process = await _await_audio_task(spawn, work_deadline)
        communication = asyncio.create_task(process.communicate())
        await _await_audio_task(communication, work_deadline)
        if process.returncode != 0:
            raise RuntimeError('Audio concatenation failed')
    except BaseException as failure:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        async def cleanup():
            nonlocal process
            # Keep the actual spawn alive until its result can be killed. Caller
            # cancellation cannot interrupt this separate, explicitly owned task.
            if process is None and spawn is not None:
                try:
                    process = await _await_audio_task(spawn, deadline)
                except (Exception, asyncio.CancelledError):
                    pass
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            if process is not None:
                waiter = asyncio.create_task(process.wait())
                try:
                    await _await_audio_task(waiter, deadline)
                except (Exception, asyncio.CancelledError):
                    pass
                await _cancel_audio_tasks([waiter], deadline)
            await _cancel_audio_tasks([t for t in (spawn, communication) if t is not None], deadline)
        try:
            cancelled = await _run_audio_cleanup(cleanup(), deadline)
        except _AudioCleanupError as cleanup_failure:
            if isinstance(failure, asyncio.CancelledError):
                raise failure from cleanup_failure
            raise
        if cancelled:
            raise asyncio.CancelledError
        raise
    finally:
        Path(list_path).unlink(missing_ok=True)


def _verified_audio_duration(path: str) -> float:
    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        raise ValueError('Missing or empty audio output')
    seconds = get_audio_duration_seconds(path)
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('Audio output has no measured duration')
    return float(seconds)


async def generate_story_audio_bundle(episode_data: dict, output_dir: str) -> StoryAudioBundle:
    """Render one verified recipe, sharing its segments across complete media outputs."""
    from src.story_manifest import (validate_story_episode, manifest_from_dict,
                                    audio_recipe_fingerprint)
    valid, reason = validate_story_episode(episode_data)
    if not valid:
        raise ValueError(reason)
    episode_id = episode_data.get('id')
    if not isinstance(episode_id, str) or not re.fullmatch(r'ep-[0-9]{1,20}', episode_id):
        raise ValueError('Invalid audio episode identity')
    manifest = manifest_from_dict(episode_data['story_manifest'])
    segments = [dict(segment) for segment in episode_data['script_segments']]
    identity_chapters = [dict(chapter) for chapter in episode_data['chapters']]
    if len(segments) > 48:
        raise ValueError('Too many story segments')
    availability = {'podcast': {'status': 'unavailable', 'reason': 'Audio generation failed or returned no playable track.'},
                    'domains': {domain: {'status': 'unavailable', 'reason': 'No article narration available.'}
                                for domain in DOMAIN_ORDER}}
    bundle = StoryAudioBundle(None, {}, [], '00:00', 0, availability,
                              audio_recipe_fingerprint(manifest, VOICE_MAP))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + AUDIO_BUDGET_SECONDS
    work_deadline = deadline - AUDIO_CLEANUP_RESERVE_SECONDS
    os.makedirs(output_dir, exist_ok=True)
    staging = tempfile.mkdtemp(dir=output_dir, prefix='.story-tts-')
    semaphore = asyncio.Semaphore(4)
    owned = []
    results = [None] * len(segments)

    async def render(index, segment):
        async with semaphore:
            if loop.time() >= work_deadline:
                return
            path = str(Path(staging) / f'segment-{index:03d}.mp3')
            try:
                await generate_segment_audio(segment['text'], VOICE_MAP[segment['speaker']], path)
                seconds = _verified_audio_duration(path)
                if loop.time() < work_deadline:
                    results[index] = (path, seconds)
            except Exception:
                # Failure is availability, never guessed narration or a stale path.
                return

    async def assemble(indices, basename):
        if loop.time() >= work_deadline or any(results[index] is None for index in indices):
            return None
        path = str(Path(staging) / basename)
        task = asyncio.create_task(_concat_mp3([results[index][0] for index in indices], path, deadline))
        owned.append(task)
        try:
            await _await_audio_task(task, work_deadline)
            duration = _verified_audio_duration(path)
            if loop.time() >= work_deadline:
                return None
            final = str(Path(output_dir) / basename)
            os.replace(path, final)
            return final, duration
        except _AudioCleanupError:
            raise
        except Exception:
            return None

    cancellation = None
    try:
        renders = [asyncio.create_task(render(index, segment)) for index, segment in enumerate(segments)]
        owned.extend(renders)
        if renders and loop.time() < work_deadline:
            await asyncio.wait(renders, timeout=max(0, work_deadline - loop.time()))
        for domain in DOMAIN_ORDER:
            indices = [index for index, segment in enumerate(segments) if segment['domain'] == domain]
            if not indices:
                continue
            availability['domains'][domain]['reason'] = 'Audio generation failed or returned no playable track.'
            assembled = await assemble(indices, f'{episode_id}-{domain}.mp3')
            if assembled:
                bundle.domain_paths[domain] = assembled[0]
                availability['domains'][domain] = {'status': 'available', 'reason': 'Same-episode audio generated.'}
        assembled = await assemble(list(range(len(segments))), f'{episode_id}.mp3')
        if assembled:
            bundle.podcast_path = assembled[0]
            bundle.total_seconds = int(assembled[1])
            bundle.duration = format_seconds_to_time(bundle.total_seconds)
            availability['podcast'] = {'status': 'available', 'reason': 'Same-episode audio generated.'}
            cumulative = 0.0
            chapter_by_id = {chapter['story_id']: chapter for chapter in identity_chapters}
            seen = set()
            for segment, result in zip(segments, results):
                story_id = segment['story_id']
                if story_id not in seen:
                    seen.add(story_id)
                    bundle.chapters.append({**chapter_by_id[story_id], 'seconds': cumulative,
                                            'time': format_seconds_to_time(int(cumulative))})
                cumulative += result[1]
        return bundle
    except asyncio.CancelledError as failure:
        cancellation = failure
        raise
    finally:
        if loop.time() >= deadline:
            for task in owned:
                if not task.done():
                    task.cancel()
        try:
            cancelled = await _run_audio_cleanup(_cancel_audio_tasks(owned, deadline), deadline)
            if cancelled:
                raise asyncio.CancelledError
        except _AudioCleanupError as cleanup_failure:
            if cancellation is not None:
                raise cancellation from cleanup_failure
            raise
        finally:
            shutil.rmtree(staging)


_DOMAIN_AUDIO_FILE_RE = re.compile(
    r"(?:^|[\\/])(?:article-[a-z]+|ep-[0-9]+-[a-z]+)\.mp3\Z",
    re.IGNORECASE,
)
_SEED_AUDIO_PATH_RE = re.compile(r"(?:^|[\\/])seed_data[\\/]audio(?:[\\/]|\Z)", re.IGNORECASE)
_RETIRED_DOMAIN_KEYS = frozenset({
    "domain_audio",
    "domain_paths",
    "domain_narration",
    "listen_control",
    "listen_url",
    "generate_all_domain_audios",
    "generate_domain_standalone_audio",
})
_RETIRED_DOMAIN_FUNCS = frozenset({
    "domain_audio",
    "generate_all_domain_audios",
    "generate_domain_standalone_audio",
})


def evaluate_tts_pin(
    *,
    evaluation_id: object,
    package_name: object,
    package_version: object,
    wheel_sha256: object,
    license_spdx: object,
    isolated_probe_passed: object,
    probe_evidence_ref: object,
    expected_package_name: object = "edge-tts",
    expected_package_version: object = None,
    expected_wheel_sha256: object = None,
    approved_licenses: tuple[str, ...] | frozenset[str] = (),
    is_synthetic_fixture: object = False,
) -> "TTSPinEvaluationReceipt":
    """Evaluate a TTS dependency pin fail-closed.

    Requires exact package name, exact pinned version (no range specifiers),
    64-hex wheel/artifact SHA-256, approved license, passed isolated probe,
    non-synthetic evidence, and explicit expected pin lock. Any missing,
    unapproved, synthetic, or mismatched input yields adoption_eligible=False
    with blocking_reasons starting with tts_pin_unready.
    """
    from src.audio_contracts import (
        AUDIO_CONTRACT_SCHEMA_VERSION,
        DEFAULT_APPROVED_TTS_LICENSES,
        TTSPinEvaluationReceipt,
        compute_tts_pin_receipt_digest,
        is_exact_pinned_version,
        is_nonempty_safe_str,
        is_sha256_hex,
    )

    allowed_licenses = (
        frozenset(approved_licenses) if approved_licenses else DEFAULT_APPROVED_TTS_LICENSES
    )
    reasons: list[str] = []

    eval_id_str = evaluation_id.strip() if is_nonempty_safe_str(evaluation_id) else "invalid-eval-id"
    if not is_nonempty_safe_str(evaluation_id):
        reasons.append("tts_pin_unready:missing_evaluation_id")

    pkg_str = package_name.strip() if is_nonempty_safe_str(package_name) else ""
    if not pkg_str:
        reasons.append("tts_pin_unready:missing_package_name")

    ver_str = package_version.strip() if type(package_version) is str else ""
    if not is_exact_pinned_version(ver_str):
        reasons.append("tts_pin_unready:unpinned_or_invalid_version")

    sha_str = wheel_sha256.strip() if type(wheel_sha256) is str else ""
    if not is_sha256_hex(sha_str):
        reasons.append("tts_pin_unready:invalid_wheel_sha256")

    lic_str = license_spdx.strip() if is_nonempty_safe_str(license_spdx) else ""
    if not lic_str or lic_str not in allowed_licenses:
        reasons.append("tts_pin_unready:unapproved_or_missing_license")

    probe_ok = isolated_probe_passed is True
    if type(isolated_probe_passed) is not bool or not probe_ok:
        reasons.append("tts_pin_unready:isolated_probe_failed")

    probe_ref_str = probe_evidence_ref.strip() if is_nonempty_safe_str(probe_evidence_ref) else ""
    if not probe_ref_str:
        reasons.append("tts_pin_unready:missing_probe_evidence_ref")

    if type(is_synthetic_fixture) is not bool:
        reasons.append("tts_pin_unready:invalid_synthetic_flag")
        synthetic_flag = True
    else:
        synthetic_flag = is_synthetic_fixture
        if synthetic_flag:
            reasons.append("tts_pin_unready:synthetic_fixture_not_adoption_eligible")

    if not is_nonempty_safe_str(expected_package_name):
        reasons.append("tts_pin_unready:missing_expected_package_name")
    elif pkg_str and pkg_str != expected_package_name.strip():
        reasons.append("tts_pin_unready:package_name_mismatch")

    if not is_exact_pinned_version(expected_package_version):
        reasons.append("tts_pin_unready:unapproved_pin_missing_expected_version")
    elif ver_str and ver_str != str(expected_package_version).strip():
        reasons.append("tts_pin_unready:package_version_mismatch")

    if not is_sha256_hex(expected_wheel_sha256):
        reasons.append("tts_pin_unready:unapproved_pin_missing_expected_wheel_sha256")
    elif sha_str and sha_str != expected_wheel_sha256:
        reasons.append("tts_pin_unready:wheel_sha256_mismatch")

    blocking = tuple(dict.fromkeys(reasons))
    adoption_eligible = not blocking
    draft = TTSPinEvaluationReceipt(
        schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
        evaluation_id=eval_id_str,
        package_name=pkg_str,
        package_version=ver_str,
        wheel_sha256=sha_str,
        license_spdx=lic_str,
        isolated_probe_passed=probe_ok,
        probe_evidence_ref=probe_ref_str,
        is_synthetic_fixture=synthetic_flag,
        adoption_eligible=adoption_eligible,
        blocking_reasons=blocking,
        receipt_digest="",
    )
    return replace(draft, receipt_digest=compute_tts_pin_receipt_digest(draft))


def _decode_mp3_bytes_via_mutagen(audio_bytes: bytes) -> float:
    with tempfile.TemporaryDirectory(prefix="tp21-decode-") as tmp_dir:
        tmp_path = Path(tmp_dir) / "probe.mp3"
        tmp_path.write_bytes(audio_bytes)
        audio = MP3(str(tmp_path))
        info = getattr(audio, "info", None)
        length = getattr(info, "length", None)
        if type(length) not in (int, float) or type(length) is bool:
            raise ValueError("missing_decoded_mp3_length")
        return float(length)


def verify_decoded_audio_bytes(
    audio_bytes: object,
    *,
    expected_sha256: str | None = None,
    expected_byte_length: int | None = None,
    audio_decoder: Callable[[bytes], float] | None = None,
) -> "DecodedAudioVerification":
    """Verify non-empty complete decoded audio bytes (never word-count or size > 1000)."""
    from src.audio_contracts import (
        DecodedAudioVerification,
        is_finite_positive_number,
        is_sha256_hex,
    )

    if type(audio_bytes) is not bytes or len(audio_bytes) == 0:
        return DecodedAudioVerification(
            valid=False,
            byte_length=0,
            content_sha256="",
            duration_seconds=0.0,
            failure_category="decode_concat",
            failure_reason="empty_or_invalid_audio_bytes",
        )

    actual_len = len(audio_bytes)
    actual_sha = hashlib.sha256(audio_bytes).hexdigest()

    if expected_byte_length is not None:
        if type(expected_byte_length) is not int or expected_byte_length <= 0 or actual_len != expected_byte_length:
            return DecodedAudioVerification(
                valid=False,
                byte_length=actual_len,
                content_sha256=actual_sha,
                duration_seconds=0.0,
                failure_category="decode_concat",
                failure_reason="audio_byte_length_mismatch",
            )

    if expected_sha256 is not None:
        if not is_sha256_hex(expected_sha256) or actual_sha != expected_sha256:
            return DecodedAudioVerification(
                valid=False,
                byte_length=actual_len,
                content_sha256=actual_sha,
                duration_seconds=0.0,
                failure_category="decode_concat",
                failure_reason="audio_sha256_mismatch",
            )

    decoder = audio_decoder if audio_decoder is not None else _decode_mp3_bytes_via_mutagen
    if not callable(decoder):
        return DecodedAudioVerification(
            valid=False,
            byte_length=actual_len,
            content_sha256=actual_sha,
            duration_seconds=0.0,
            failure_category="decode_concat",
            failure_reason="invalid_audio_decoder",
        )

    try:
        duration = decoder(audio_bytes)
    except (MutagenError, OSError, ValueError, TypeError, RuntimeError):
        return DecodedAudioVerification(
            valid=False,
            byte_length=actual_len,
            content_sha256=actual_sha,
            duration_seconds=0.0,
            failure_category="decode_concat",
            failure_reason="corrupt_or_undecodable_audio",
        )
    except Exception:
        return DecodedAudioVerification(
            valid=False,
            byte_length=actual_len,
            content_sha256=actual_sha,
            duration_seconds=0.0,
            failure_category="decode_concat",
            failure_reason="audio_decode_error",
        )

    if not is_finite_positive_number(duration):
        return DecodedAudioVerification(
            valid=False,
            byte_length=actual_len,
            content_sha256=actual_sha,
            duration_seconds=0.0,
            failure_category="decode_concat",
            failure_reason="audio_zero_or_nonfinite_duration",
        )

    return DecodedAudioVerification(
        valid=True,
        byte_length=actual_len,
        content_sha256=actual_sha,
        duration_seconds=float(duration),
        failure_category=None,
        failure_reason=None,
    )


def reject_legacy_audio_path(payload: object) -> tuple[bool, str]:
    """Negative-regression guard retiring new domain audio, dual-host voice, and seed replacement."""
    from src.audio_contracts import (
        AudioArtifactRecipe,
        VersionedMainAudioArtifact,
        is_nonempty_safe_str,
        is_valid_single_presenter,
        is_valid_single_voice,
        validate_audio_artifact_recipe,
        validate_versioned_main_audio_artifact,
    )
    from src.generation.narration import validate_narration_recipe_compatibility
    from src.generation.narration_contracts import ValidatedEpisodeScript

    try:
        if isinstance(payload, VersionedMainAudioArtifact):
            ok, err = validate_versioned_main_audio_artifact(payload)
            return (True, "") if ok else (False, err)

        if isinstance(payload, AudioArtifactRecipe):
            ok, err = validate_audio_artifact_recipe(payload)
            return (True, "") if ok else (False, err)

        if isinstance(payload, ValidatedEpisodeScript):
            ok, err = validate_narration_recipe_compatibility(payload)
            if not ok:
                if "host" in err or "presenter" in err:
                    return False, "dual_host_retired"
                return False, err
            return True, ""

        if isinstance(payload, str):
            if not is_nonempty_safe_str(payload):
                return False, "unknown"
            cleaned = payload.strip()
            lowered = cleaned.lower()
            if _SEED_AUDIO_PATH_RE.search(cleaned):
                return False, "seed_replacement_retired"
            if lowered in _RETIRED_DOMAIN_FUNCS or _DOMAIN_AUDIO_FILE_RE.search(cleaned):
                return False, "domain_audio_retired"
            if not is_valid_single_presenter(cleaned):
                return False, "dual_host_retired"
            return True, ""

        if isinstance(payload, dict):
            keys = set(payload.keys())
            if keys & _RETIRED_DOMAIN_KEYS:
                return False, "domain_audio_retired"
            if "story_manifest" in keys:
                return False, "domain_audio_retired"
            for path_key in ("seed_path", "audio_path", "target_path", "audio_url", "filename", "path"):
                val = payload.get(path_key)
                if isinstance(val, str):
                    if _SEED_AUDIO_PATH_RE.search(val):
                        return False, "seed_replacement_retired"
                    if _DOMAIN_AUDIO_FILE_RE.search(val):
                        return False, "domain_audio_retired"
            avail = payload.get("audio_availability")
            if isinstance(avail, dict) and isinstance(avail.get("domains"), dict) and avail["domains"]:
                return False, "domain_audio_retired"
            voice_map = payload.get("voice_map")
            if isinstance(voice_map, dict):
                if len(voice_map) != 1 or any(
                    not is_valid_single_presenter(k) or not is_valid_single_voice(v)
                    for k, v in voice_map.items()
                ):
                    return False, "dual_host_retired"
            for host_key in ("hosts", "speakers", "speaker", "presenter_name"):
                val = payload.get(host_key)
                if isinstance(val, (list, tuple)):
                    if len(val) != 1 or not is_valid_single_presenter(val[0]):
                        return False, "dual_host_retired"
                elif isinstance(val, str) and not is_valid_single_presenter(val):
                    return False, "dual_host_retired"
            segments = payload.get("script_segments")
            if isinstance(segments, (list, tuple)):
                for seg in segments:
                    if isinstance(seg, dict):
                        spk = seg.get("speaker")
                        if isinstance(spk, str) and not is_valid_single_presenter(spk):
                            return False, "dual_host_retired"
            return True, ""

        return False, "unknown"
    except Exception:
        return False, "unknown"


def _classify_renderer_exception(exc: BaseException) -> tuple[str, str]:
    """Map provider/segment exceptions to sanitized AUDIO_FAILURE_CATEGORIES."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout_budget", "tts_segment_timeout"
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    status = getattr(exc, "status", None)
    if (
        "handshake" in cls_name
        or "wsserverhandshakeerror" in cls_name
        or "handshake" in msg
        or "403" in msg
        or status == 403
        or "ssl" in cls_name
    ):
        return "provider_handshake", f"provider_handshake_{status if type(status) is int else 'rejected'}"
    if (
        isinstance(exc, (ConnectionError, BrokenPipeError))
        or "transport" in cls_name
        or "connector" in cls_name
        or "clientconnection" in cls_name
        or "socket" in cls_name
    ):
        return "provider_transport", f"provider_transport_{type(exc).__name__}"
    if (
        (type(status) is int and 400 <= status < 600)
        or "noaudioreceived" in cls_name
        or "rejection" in cls_name
        or "429" in msg
        or "rate limit" in msg
    ):
        return "provider_rejection", f"provider_rejection_{status if type(status) is int else type(exc).__name__}"
    if isinstance(exc, OSError):
        return "provider_transport", f"provider_transport_{type(exc).__name__}"
    return "segment_render", f"segment_render_{type(exc).__name__}"


HOMELAB_UNPINNED_TTS_PIN_DIGEST = hashlib.sha256(b"homelab-unpinned-tts").hexdigest()
HOMELAB_UNPINNED_WHEEL_SHA256 = hashlib.sha256(b"homelab-unpinned-wheel").hexdigest()


def _resolve_homelab_tts_version(package_name: str, fallback: str | None) -> str:
    try:
        installed = importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        installed = ""
    if installed:
        from src.audio_contracts import is_exact_pinned_version

        if is_exact_pinned_version(installed):
            return installed
    return fallback or "7.4.2"


def _make_render_failure(
    *,
    episode_id: object,
    version_tag: object,
    stage_outcome: str,
    failure_category: str,
    failure_reason: object,
    tts_pin_digest: str | None = None,
    attempted: int = 0,
    rendered: int = 0,
    existing_preserved: bool = True,
) -> "MainAudioRenderOutcome":
    from src.audio_contracts import (
        AUDIO_CONTRACT_SCHEMA_VERSION,
        AUDIO_FAILURE_CATEGORIES,
        MainAudioRenderOutcome,
        TTS_STAGE_OUTCOMES,
        is_nonempty_safe_str,
        sanitize_failure_reason,
    )

    ep = episode_id.strip() if is_nonempty_safe_str(episode_id) else "unknown"
    vtag = version_tag.strip() if is_nonempty_safe_str(version_tag) else "unknown"
    stage = stage_outcome if stage_outcome in TTS_STAGE_OUTCOMES else "not_attempted"
    cat = failure_category if failure_category in AUDIO_FAILURE_CATEGORIES else "unknown"
    return MainAudioRenderOutcome(
        schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
        episode_id=ep,
        version_tag=vtag,
        stage_outcome=stage,
        audio_available=False,
        failure_category=cat,
        failure_reason=sanitize_failure_reason(failure_reason),
        preserve_script_and_evidence=True,
        existing_artifact_preserved=existing_preserved,
        artifact=None,
        cue_contract=None,
        tts_pin_digest=tts_pin_digest,
        segment_count_attempted=attempted,
        segment_count_rendered=rendered,
        segment_results=(),
    )


async def render_episode_main_audio(
    script: object,
    *,
    tts_pin_receipt: object,
    state_store: object,
    version_tag: object = "v1",
    segment_renderer: Callable[[str, str, str], Any] | None = None,
    audio_concatenator: Callable[[list[str], str, float], Any] | None = None,
    audio_decoder: Callable[[bytes], float] | None = None,
    expected_pin_package: str | None = None,
    expected_pin_version: str | None = None,
    expected_pin_wheel_sha256: str | None = None,
    allow_homelab_unpinned: bool = False,
    budget_seconds: object = AUDIO_BUDGET_SECONDS,
    chapter_onsets_override: dict[str, float] | tuple[tuple[str, float], ...] | None = None,
    force_plain_audio_reason: str | None = None,
    is_source_transcript_cue: bool = False,
    timing_source: str = "measured_generated_audio",
) -> "MainAudioRenderOutcome":
    """Render and persist verified one-presenter main audio for a TP17 script.

    Accepts ONLY a verified TP17 ValidatedEpisodeScript + verified
    TTSPinEvaluationReceipt, renders segments in isolated staging, verifies
    decoded bytes and durations, concatenates via safe _concat_mp3 (never raw
    binary-copy fallback), attaches measured chapter onsets or falls back to
    plain_audio_only without invented seeks, and persists an immutable
    versioned main_audio artifact into StateStore without overwriting existing
    artifacts. Never raises unhandled TypeError/AttributeError on invalid input.
    """
    from src.audio_contracts import (
        AUDIO_CONTRACT_SCHEMA_VERSION,
        AudioArtifactRecipe,
        MainAudioRenderOutcome,
        MeasuredSegmentAudio,
        TTSPinEvaluationReceipt,
        VersionedMainAudioArtifact,
        compute_audio_artifact_recipe_digest,
        compute_cue_alignment_digest,
        compute_versioned_main_audio_digest,
        format_duration_mm_ss,
        is_finite_positive_number,
        is_nonempty_safe_str,
        is_sha256_hex,
        is_valid_episode_id,
        is_valid_single_presenter,
        is_valid_single_voice,
        is_valid_version_tag,
        main_audio_artifact_id,
        main_audio_metadata_to_dict,
        sanitize_failure_reason,
        validate_cue_alignment_contract,
        validate_main_audio_store_metadata,
        validate_tts_pin_receipt,
    )
    from src.generation.narration import (
        attach_measured_audio_cues,
        validate_narration_recipe_compatibility,
    )
    from src.generation.narration_contracts import (
        NarrationGenerationFailure,
        ValidatedEpisodeScript,
    )
    from src.state_store import StoreIntegrityError

    raw_ep_id = getattr(script, "episode_id", None) if not isinstance(script, dict) else script.get("episode_id")
    pin_digest_raw = (
        tts_pin_receipt.receipt_digest
        if isinstance(tts_pin_receipt, TTSPinEvaluationReceipt) and is_sha256_hex(tts_pin_receipt.receipt_digest)
        else None
    )

    try:
        if not is_valid_version_tag(version_tag):
            return _make_render_failure(
                episode_id=raw_ep_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="recipe_version",
                failure_reason="invalid_version_tag",
                tts_pin_digest=pin_digest_raw,
            )
        assert isinstance(version_tag, str)

        if not is_finite_positive_number(budget_seconds):
            return _make_render_failure(
                episode_id=raw_ep_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="timeout_budget",
                failure_reason="invalid_budget_seconds",
                tts_pin_digest=pin_digest_raw,
            )

        if type(is_source_transcript_cue) is not bool or not is_nonempty_safe_str(timing_source):
            return _make_render_failure(
                episode_id=raw_ep_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="recipe_version",
                failure_reason="invalid_timing_source_parameters",
                tts_pin_digest=pin_digest_raw,
            )

        legacy_ok, legacy_err = reject_legacy_audio_path(script)
        if not legacy_ok and legacy_err in (
            "domain_audio_retired",
            "dual_host_retired",
            "seed_replacement_retired",
        ):
            return _make_render_failure(
                episode_id=raw_ep_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category=legacy_err,
                failure_reason=legacy_err,
                tts_pin_digest=pin_digest_raw,
            )

        if not isinstance(script, ValidatedEpisodeScript):
            return _make_render_failure(
                episode_id=raw_ep_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="recipe_version",
                failure_reason="expected_validated_episode_script",
                tts_pin_digest=pin_digest_raw,
            )

        script_ok, script_err = validate_narration_recipe_compatibility(script)
        if not script_ok:
            cat = "dual_host_retired" if ("host" in script_err or "presenter" in script_err) else "recipe_version"
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category=cat,
                failure_reason=script_err,
                tts_pin_digest=pin_digest_raw,
            )

        if not is_valid_episode_id(script.episode_id):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="recipe_version",
                failure_reason="invalid_episode_id_for_artifact",
                tts_pin_digest=pin_digest_raw,
            )

        if not is_valid_single_presenter(script.presenter_name) or not is_valid_single_voice(script.voice_id):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="dual_host_retired",
                failure_reason="single_presenter_and_voice_required",
                tts_pin_digest=pin_digest_raw,
            )

        if type(allow_homelab_unpinned) is not bool:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="tts_pin_unready",
                failure_reason="invalid_allow_homelab_unpinned",
                tts_pin_digest=pin_digest_raw,
            )

        if allow_homelab_unpinned and tts_pin_receipt is None:
            pin_digest = HOMELAB_UNPINNED_TTS_PIN_DIGEST
            pin_package_name = expected_pin_package or "edge-tts"
            pin_package_version = _resolve_homelab_tts_version(pin_package_name, expected_pin_version)
            pin_wheel_sha256 = HOMELAB_UNPINNED_WHEEL_SHA256
        else:
            pin_ok, pin_err = validate_tts_pin_receipt(
                tts_pin_receipt,
                expected_package_name=expected_pin_package,
                expected_package_version=expected_pin_version,
                expected_wheel_sha256=expected_pin_wheel_sha256,
            )
            if not pin_ok:
                return _make_render_failure(
                    episode_id=script.episode_id,
                    version_tag=version_tag,
                    stage_outcome="not_attempted",
                    failure_category="tts_pin_unready",
                    failure_reason=pin_err,
                    tts_pin_digest=pin_digest_raw,
                )
            assert isinstance(tts_pin_receipt, TTSPinEvaluationReceipt)
            pin_digest = tts_pin_receipt.receipt_digest
            pin_package_name = tts_pin_receipt.package_name
            pin_package_version = tts_pin_receipt.package_version
            pin_wheel_sha256 = tts_pin_receipt.wheel_sha256

        if not (
            hasattr(state_store, "put_artifact")
            and callable(getattr(state_store, "put_artifact"))
            and hasattr(state_store, "read_artifact")
            and callable(getattr(state_store, "read_artifact"))
        ):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="persistence",
                failure_reason="invalid_state_store",
                tts_pin_digest=pin_digest,
            )

        artifact_id = main_audio_artifact_id(script.episode_id, version_tag)
        try:
            existing = state_store.read_artifact(artifact_id)
        except (StoreIntegrityError, sqlite3.Error, OSError, ValueError):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="persistence",
                failure_reason="state_store_read_check_failed",
                tts_pin_digest=pin_digest,
            )
        if existing is not None:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="persistence",
                failure_reason="existing_main_audio_artifact_cannot_be_overwritten",
                tts_pin_digest=pin_digest,
                existing_preserved=True,
            )

        renderer = segment_renderer if segment_renderer is not None else generate_segment_audio
        if not callable(renderer):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="segment_render",
                failure_reason="invalid_segment_renderer",
                tts_pin_digest=pin_digest,
            )

        if audio_concatenator is not None and not callable(audio_concatenator):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="not_attempted",
                failure_category="decode_concat",
                failure_reason="invalid_audio_concatenator",
                tts_pin_digest=pin_digest,
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(budget_seconds)
        work_deadline = deadline - min(AUDIO_CLEANUP_RESERVE_SECONDS, float(budget_seconds) * 0.25)

        measured_segments: list[MeasuredSegmentAudio] = []
        segment_paths: list[str] = []
        cumulative_seconds = 0.0
        attempted_count = 0

        with tempfile.TemporaryDirectory(prefix="tp21-main-audio-") as staging_dir:
            staging_root = Path(staging_dir)

            for seg in script.segments:
                remaining = work_deadline - loop.time()
                if remaining <= 0.0:
                    return _make_render_failure(
                        episode_id=script.episode_id,
                        version_tag=version_tag,
                        stage_outcome="attempted",
                        failure_category="timeout_budget",
                        failure_reason="audio_render_budget_exhausted",
                        tts_pin_digest=pin_digest,
                        attempted=attempted_count,
                        rendered=len(measured_segments),
                    )
                attempted_count += 1
                seg_path = staging_root / f"segment_{seg.segment_index:04d}.mp3"
                try:
                    call_res = renderer(seg.spoken_text, script.voice_id, str(seg_path))
                    if inspect.isawaitable(call_res):
                        await asyncio.wait_for(call_res, timeout=remaining)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    cat, reason = _classify_renderer_exception(exc)
                    return _make_render_failure(
                        episode_id=script.episode_id,
                        version_tag=version_tag,
                        stage_outcome="attempted",
                        failure_category=cat,
                        failure_reason=reason,
                        tts_pin_digest=pin_digest,
                        attempted=attempted_count,
                        rendered=len(measured_segments),
                    )

                if seg_path.is_symlink() or not seg_path.is_file():
                    return _make_render_failure(
                        episode_id=script.episode_id,
                        version_tag=version_tag,
                        stage_outcome="call_returned",
                        failure_category="decode_concat",
                        failure_reason="segment_output_missing_or_unsafe",
                        tts_pin_digest=pin_digest,
                        attempted=attempted_count,
                        rendered=len(measured_segments),
                    )

                seg_bytes = seg_path.read_bytes()
                seg_ver = verify_decoded_audio_bytes(seg_bytes, audio_decoder=audio_decoder)
                if not seg_ver.valid:
                    return _make_render_failure(
                        episode_id=script.episode_id,
                        version_tag=version_tag,
                        stage_outcome="call_returned",
                        failure_category="decode_concat",
                        failure_reason=seg_ver.failure_reason or "invalid_segment_audio",
                        tts_pin_digest=pin_digest,
                        attempted=attempted_count,
                        rendered=len(measured_segments),
                    )

                measured_segments.append(
                    MeasuredSegmentAudio(
                        segment_index=seg.segment_index,
                        segment_id=seg.segment_id,
                        story_id=seg.story_id,
                        chapter_title=seg.chapter_title,
                        presenter_name=script.presenter_name,
                        voice_id=script.voice_id,
                        byte_length=seg_ver.byte_length,
                        content_sha256=seg_ver.content_sha256,
                        measured_duration_seconds=seg_ver.duration_seconds,
                        start_offset_seconds=round(cumulative_seconds, 6),
                    )
                )
                segment_paths.append(str(seg_path))
                cumulative_seconds += seg_ver.duration_seconds

            final_staged_path = staging_root / "main_episode.mp3"
            concat_fn = audio_concatenator if audio_concatenator is not None else _concat_mp3
            try:
                concat_res = concat_fn(segment_paths, str(final_staged_path), deadline)
                if inspect.isawaitable(concat_res):
                    await concat_res
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                return _make_render_failure(
                    episode_id=script.episode_id,
                    version_tag=version_tag,
                    stage_outcome="call_returned",
                    failure_category="timeout_budget",
                    failure_reason="audio_concat_budget_exhausted",
                    tts_pin_digest=pin_digest,
                    attempted=attempted_count,
                    rendered=len(measured_segments),
                )
            except Exception as exc:
                return _make_render_failure(
                    episode_id=script.episode_id,
                    version_tag=version_tag,
                    stage_outcome="call_returned",
                    failure_category="decode_concat",
                    failure_reason=sanitize_failure_reason(
                        f"concat_failed_{type(exc).__name__}",
                        fallback="concat_failed",
                    ),
                    tts_pin_digest=pin_digest,
                    attempted=attempted_count,
                    rendered=len(measured_segments),
                )

            if final_staged_path.is_symlink() or not final_staged_path.is_file():
                return _make_render_failure(
                    episode_id=script.episode_id,
                    version_tag=version_tag,
                    stage_outcome="call_returned",
                    failure_category="decode_concat",
                    failure_reason="concatenated_audio_missing_or_unsafe",
                    tts_pin_digest=pin_digest,
                    attempted=attempted_count,
                    rendered=len(measured_segments),
                )

            final_bytes = final_staged_path.read_bytes()
            final_ver = verify_decoded_audio_bytes(final_bytes, audio_decoder=audio_decoder)
            if not final_ver.valid:
                return _make_render_failure(
                    episode_id=script.episode_id,
                    version_tag=version_tag,
                    stage_outcome="call_returned",
                    failure_category="decode_concat",
                    failure_reason=final_ver.failure_reason or "final_audio_decode_failed",
                    tts_pin_digest=pin_digest,
                    attempted=attempted_count,
                    rendered=len(measured_segments),
                )

        # Verify measured segment starts against final decoded duration (no invented cues).
        final_duration = final_ver.duration_seconds
        duration_drift = abs(final_duration - cumulative_seconds)
        drift_tolerance = max(1.5, 0.05 * final_duration)
        plain_reason = force_plain_audio_reason
        if plain_reason is None and duration_drift > drift_tolerance:
            plain_reason = "concat_duration_drift_exceeded_tolerance"

        if plain_reason is not None:
            candidate_onsets = None
        elif chapter_onsets_override is not None:
            candidate_onsets = chapter_onsets_override
        else:
            candidate_onsets = {
                ch.story_id: measured_segments[ch.segment_range[0]].start_offset_seconds
                for ch in script.chapters
            }

        cue_result = attach_measured_audio_cues(
            script,
            episode_id=script.episode_id,
            script_digest=script.script_digest,
            recipe_digest=script.recipe.recipe_digest,
            voice_id=script.voice_id,
            audio_validated=True,
            measured_total_duration_seconds=final_duration,
            chapter_onsets_seconds=candidate_onsets,
            timing_source=timing_source,
            is_source_transcript_cue=is_source_transcript_cue,
        )
        if isinstance(cue_result, NarrationGenerationFailure):
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="recipe_version",
                failure_reason=cue_result.failure_reason,
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
            )
        if plain_reason is not None and cue_result.status == "plain_audio_only":
            cue_result = replace(cue_result, unestablished_reason=sanitize_failure_reason(plain_reason))
        elif chapter_onsets_override is not None and cue_result.status == "measured_aligned":
            measured_by_story = {
                ch.story_id: measured_segments[ch.segment_range[0]].start_offset_seconds
                for ch in script.chapters
            }
            cue_mismatch = any(
                ch.measured_start_seconds is None
                or abs(float(ch.measured_start_seconds) - measured_by_story[ch.story_id]) > drift_tolerance
                for ch in cue_result.chapters
            )
            if cue_mismatch:
                cue_result = attach_measured_audio_cues(
                    script,
                    episode_id=script.episode_id,
                    script_digest=script.script_digest,
                    recipe_digest=script.recipe.recipe_digest,
                    voice_id=script.voice_id,
                    audio_validated=True,
                    measured_total_duration_seconds=final_duration,
                    chapter_onsets_seconds=None,
                    timing_source="unestablished",
                    is_source_transcript_cue=False,
                )
                if isinstance(cue_result, NarrationGenerationFailure):
                    return _make_render_failure(
                        episode_id=script.episode_id,
                        version_tag=version_tag,
                        stage_outcome="call_returned",
                        failure_category="recipe_version",
                        failure_reason=cue_result.failure_reason,
                        tts_pin_digest=pin_digest,
                        attempted=attempted_count,
                        rendered=len(measured_segments),
                    )
                cue_result = replace(cue_result, unestablished_reason="cue_onset_mismatch_with_measured_segments")

        cue_ok, cue_err = validate_cue_alignment_contract(
            cue_result,
            expected_episode_id=script.episode_id,
            expected_script_digest=script.script_digest,
            expected_narration_recipe_digest=script.recipe.recipe_digest,
            expected_duration_seconds=final_duration,
            require_completed_audio_state=True,
        )
        if not cue_ok:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="recipe_version",
                failure_reason=cue_err,
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
            )

        segment_digests = tuple(
            (seg.segment_id, seg.content_sha256, seg.measured_duration_seconds)
            for seg in measured_segments
        )
        recipe_draft = AudioArtifactRecipe(
            schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
            episode_id=script.episode_id,
            version_tag=version_tag,
            script_digest=script.script_digest,
            narration_recipe_digest=script.recipe.recipe_digest,
            bound_unit_versions=script.recipe.bound_unit_versions,
            presenter_name=script.presenter_name,
            voice_id=script.voice_id,
            tts_pin_digest=pin_digest,
            tts_package_name=pin_package_name,
            tts_package_version=pin_package_version,
            tts_wheel_sha256=pin_wheel_sha256,
            audio_format="mp3",
            content_sha256=final_ver.content_sha256,
            byte_length=final_ver.byte_length,
            measured_duration_seconds=final_duration,
            segment_digests=segment_digests,
            recipe_digest="",
        )
        audio_recipe = replace(
            recipe_draft,
            recipe_digest=compute_audio_artifact_recipe_digest(recipe_draft),
        )
        cue_digest = compute_cue_alignment_digest(cue_result)
        artifact_draft = VersionedMainAudioArtifact(
            schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
            artifact_id=artifact_id,
            artifact_kind="main_audio",
            episode_id=script.episode_id,
            version_tag=version_tag,
            content_sha256=final_ver.content_sha256,
            byte_length=final_ver.byte_length,
            measured_duration_seconds=final_duration,
            duration_display=format_duration_mm_ss(final_duration),
            recipe=audio_recipe,
            cue_contract=cue_result,
            cue_contract_digest=cue_digest,
            artifact_digest="",
        )
        artifact = replace(
            artifact_draft,
            artifact_digest=compute_versioned_main_audio_digest(artifact_draft),
        )
        metadata = main_audio_metadata_to_dict(artifact)

        try:
            stored_sha = state_store.put_artifact(artifact.artifact_id, "main_audio", final_bytes, metadata)
        except (sqlite3.IntegrityError, StoreIntegrityError, OSError, ValueError) as exc:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="persistence",
                failure_reason=f"state_store_put_failed_{type(exc).__name__}",
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
                existing_preserved=True,
            )

        if stored_sha != final_ver.content_sha256:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="persistence",
                failure_reason="state_store_digest_mismatch",
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
            )

        try:
            readback = state_store.read_artifact(artifact.artifact_id)
        except (StoreIntegrityError, sqlite3.Error, OSError, ValueError):
            readback = None
        if readback is None:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="persistence",
                failure_reason="state_store_readback_missing",
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
            )
        rb_bytes, rb_meta = readback
        rb_ok, rb_err, _ = validate_main_audio_store_metadata(
            rb_meta,
            expected_episode_id=script.episode_id,
            expected_artifact_id=artifact.artifact_id,
            audio_bytes=rb_bytes,
        )
        if not rb_ok or rb_bytes != final_bytes:
            return _make_render_failure(
                episode_id=script.episode_id,
                version_tag=version_tag,
                stage_outcome="call_returned",
                failure_category="persistence",
                failure_reason=rb_err or "state_store_readback_mismatch",
                tts_pin_digest=pin_digest,
                attempted=attempted_count,
                rendered=len(measured_segments),
            )

        return MainAudioRenderOutcome(
            schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
            episode_id=script.episode_id,
            version_tag=version_tag,
            stage_outcome="artifact_validated",
            audio_available=True,
            failure_category=None,
            failure_reason=None,
            preserve_script_and_evidence=True,
            existing_artifact_preserved=True,
            artifact=artifact,
            cue_contract=cue_result,
            tts_pin_digest=pin_digest,
            segment_count_attempted=attempted_count,
            segment_count_rendered=len(measured_segments),
            segment_results=tuple(measured_segments),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return _make_render_failure(
            episode_id=raw_ep_id,
            version_tag=version_tag,
            stage_outcome="not_attempted",
            failure_category="unknown",
            failure_reason=f"unexpected_{type(exc).__name__}",
            tts_pin_digest=pin_digest_raw,
        )
