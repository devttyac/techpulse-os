# Sample Episode 148 (Synthetic Bundle)

This folder contains a sanitized, 100% synthetic Episode 148 bundle matching the Studio v2 screenshots in the root [README.md](../../README.md).

All URLs use RFC-reserved `*.example.org` domains. The bundle contains zero real third-party article text, authentication state, API keys, emails, or private hostnames.

## Included Files

| File | Description |
| --- | --- |
| [episode-148.json](episode-148.json) | Episode manifest with 8 chapters (`34s` each, `04:32` total), two-host voiceover metadata, synthetic `source_units`, and verbatim `passages_by_id`. |
| [reading-notes.md](reading-notes.md) | Clean 8-domain Markdown reading notes export mirroring the structure produced by `GET /api/episodes/{id}/export-zip`. |
| [producer-ai-qa-sample.json](producer-ai-qa-sample.json) | Three-turn Producer AI Q&A trace matching the `homelab_chat/<episode_id>.json` schema: grounded multi-source answer (`[1]`, `[2]`), multi-turn follow-up (`[1]`), and honest refusal (`[]`). |

## How It Maps to Studio v2

- **Now Playing & Bottom Transport:** `episode-148.json` defines `ep-148` (`04:32`, `Marcus (Puck) & Elena (Kore)`, `mp3 24kHz mono 128kbps libmp3lame`, `0.85s` trailing silence) with 8 evenly timed chapters across all curated domains.
- **Reading & Sources Export:** `reading-notes.md` mirrors one briefing entry per domain with synthetic publisher attribution, concise takeaways, and an interview angle.
- **Producer AI & Passage Viewer:** Inline `[1]` and `[2]` citations in `producer-ai-qa-sample.json` resolve directly to matching `passage_id` entries inside `episode-148.json`'s `passages_by_id` map. Turn 3 demonstrates refusal handling with empty `citations`, `evidence_support`, and `follow_up_questions`.
