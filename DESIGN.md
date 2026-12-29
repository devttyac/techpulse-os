---
name: "TechPulse OS — Editorial Broadcast Workbench"
version: "4.0.0"
archetype: "editorial-broadcast-workbench"
fonts:
  - Newsreader
  - Manrope
  - Sora
  - Google Sans Code
  - system-ui
  - ui-sans-serif
  - ui-serif
  - ui-monospace
  - Georgia
  - SFMono-Regular
  - Menlo
  - Monaco
  - Consolas
  - Liberation Mono
  - Courier New
  - -apple-system
  - BlinkMacSystemFont
  - Segoe UI
  - Helvetica Neue
  - Arial
  - monospace
  - sans-serif
  - serif
colors:
  # 1. Cyberpunk Studio (default dark)
  - "oklch(0.145 0.008 260)"
  - "oklch(0.175 0.010 260)"
  - "oklch(0.205 0.012 260)"
  - "oklch(0.240 0.014 260)"
  - "oklch(0.080 0.008 260 / 0.76)"
  - "oklch(0.945 0.010 85)"
  - "oklch(0.845 0.012 85)"
  - "oklch(0.755 0.014 255)"
  - "oklch(0.685 0.014 255)"
  - "oklch(0.720 0.165 30)"
  - "oklch(0.235 0.038 30)"
  - "oklch(0.450 0.095 30)"
  - "oklch(0.140 0.012 30)"
  - "oklch(0.300 0.014 260)"
  - "oklch(0.555 0.016 260)"
  - "oklch(0.060 0.008 260 / 0.55)"
  # 2. Console Graphite (dark, plus oled/midnight/cobalt aliases)
  - "oklch(0.150 0.006 250)"
  - "oklch(0.180 0.008 250)"
  - "oklch(0.212 0.010 250)"
  - "oklch(0.245 0.012 250)"
  - "oklch(0.080 0.006 250 / 0.76)"
  - "oklch(0.950 0.006 250)"
  - "oklch(0.845 0.010 250)"
  - "oklch(0.755 0.014 250)"
  - "oklch(0.685 0.014 250)"
  - "oklch(0.750 0.125 245)"
  - "oklch(0.235 0.035 245)"
  - "oklch(0.450 0.080 245)"
  - "oklch(0.140 0.015 250)"
  - "oklch(0.305 0.012 250)"
  - "oklch(0.560 0.014 250)"
  - "oklch(0.060 0.006 250 / 0.55)"
  # 3. Tokyo Night (dark)
  - "oklch(0.165 0.024 268)"
  - "oklch(0.195 0.026 268)"
  - "oklch(0.228 0.028 268)"
  - "oklch(0.260 0.030 268)"
  - "oklch(0.100 0.020 268 / 0.76)"
  - "oklch(0.940 0.016 268)"
  - "oklch(0.845 0.022 268)"
  - "oklch(0.760 0.026 268)"
  - "oklch(0.695 0.026 268)"
  - "oklch(0.770 0.115 255)"
  - "oklch(0.250 0.042 262)"
  - "oklch(0.465 0.080 258)"
  - "oklch(0.150 0.026 268)"
  - "oklch(0.325 0.028 268)"
  - "oklch(0.575 0.028 268)"
  - "oklch(0.075 0.020 268 / 0.55)"
  # 4. Warm Stone Paper (daylight, plus amber alias)
  - "oklch(0.958 0.014 82)"
  - "oklch(0.940 0.016 80)"
  - "oklch(0.986 0.008 84)"
  - "oklch(0.928 0.018 80)"
  - "oklch(0.180 0.018 55 / 0.62)"
  - "oklch(0.195 0.022 52)"
  - "oklch(0.300 0.022 55)"
  - "oklch(0.400 0.020 58)"
  - "oklch(0.455 0.018 60)"
  - "oklch(0.440 0.135 38)"
  - "oklch(0.922 0.028 55)"
  - "oklch(0.740 0.065 45)"
  - "oklch(0.988 0.006 84)"
  - "oklch(0.845 0.020 80)"
  - "oklch(0.555 0.020 65)"
  - "oklch(0.195 0.022 52 / 0.14)"
  # 5. Nordic Daylight (daylight)
  - "oklch(0.972 0.007 165)"
  - "oklch(0.952 0.010 165)"
  - "oklch(0.994 0.003 165)"
  - "oklch(0.938 0.012 162)"
  - "oklch(0.180 0.020 175 / 0.60)"
  - "oklch(0.195 0.026 175)"
  - "oklch(0.300 0.024 175)"
  - "oklch(0.405 0.022 172)"
  - "oklch(0.460 0.020 170)"
  - "oklch(0.420 0.095 160)"
  - "oklch(0.928 0.024 160)"
  - "oklch(0.750 0.050 160)"
  - "oklch(0.855 0.016 165)"
  - "oklch(0.560 0.018 168)"
  - "oklch(0.195 0.026 175 / 0.12)"
  # Swatch indicator tokens
  - "oklch(0.620 0.140 42)"
  - "oklch(0.560 0.105 160)"
  # Dark semantic status tokens
  - "oklch(0.855 0.105 152)"
  - "oklch(0.215 0.036 152)"
  - "oklch(0.440 0.080 152)"
  - "oklch(0.855 0.105 75)"
  - "oklch(0.215 0.036 75)"
  - "oklch(0.440 0.080 75)"
  - "oklch(0.855 0.105 22)"
  - "oklch(0.215 0.036 22)"
  - "oklch(0.440 0.080 22)"
  # Daylight semantic status tokens
  - "oklch(0.320 0.105 152)"
  - "oklch(0.935 0.028 152)"
  - "oklch(0.730 0.065 152)"
  - "oklch(0.320 0.105 75)"
  - "oklch(0.935 0.028 75)"
  - "oklch(0.730 0.065 75)"
  - "oklch(0.320 0.105 22)"
  - "oklch(0.935 0.028 22)"
  - "oklch(0.730 0.065 22)"
  # Dark 8-domain badge tokens
  - "oklch(0.855 0.095 28)"
  - "oklch(0.220 0.032 28)"
  - "oklch(0.435 0.075 28)"
  - "oklch(0.855 0.095 240)"
  - "oklch(0.220 0.032 240)"
  - "oklch(0.435 0.075 240)"
  - "oklch(0.855 0.095 192)"
  - "oklch(0.220 0.032 192)"
  - "oklch(0.435 0.075 192)"
  - "oklch(0.855 0.095 14)"
  - "oklch(0.220 0.032 14)"
  - "oklch(0.435 0.075 14)"
  - "oklch(0.855 0.095 75)"
  - "oklch(0.220 0.032 75)"
  - "oklch(0.435 0.075 75)"
  - "oklch(0.855 0.095 272)"
  - "oklch(0.220 0.032 272)"
  - "oklch(0.435 0.075 272)"
  - "oklch(0.855 0.095 152)"
  - "oklch(0.220 0.032 152)"
  - "oklch(0.435 0.075 152)"
  - "oklch(0.855 0.095 318)"
  - "oklch(0.220 0.032 318)"
  - "oklch(0.435 0.075 318)"
  # Daylight 8-domain badge tokens
  - "oklch(0.320 0.095 28)"
  - "oklch(0.935 0.026 28)"
  - "oklch(0.735 0.060 28)"
  - "oklch(0.320 0.095 240)"
  - "oklch(0.935 0.026 240)"
  - "oklch(0.735 0.060 240)"
  - "oklch(0.320 0.095 192)"
  - "oklch(0.935 0.026 192)"
  - "oklch(0.735 0.060 192)"
  - "oklch(0.320 0.095 14)"
  - "oklch(0.935 0.026 14)"
  - "oklch(0.735 0.060 14)"
  - "oklch(0.320 0.095 75)"
  - "oklch(0.935 0.026 75)"
  - "oklch(0.735 0.060 75)"
  - "oklch(0.320 0.095 272)"
  - "oklch(0.935 0.026 272)"
  - "oklch(0.735 0.060 272)"
  - "oklch(0.320 0.095 152)"
  - "oklch(0.935 0.026 152)"
  - "oklch(0.735 0.060 152)"
  - "oklch(0.320 0.095 318)"
  - "oklch(0.935 0.026 318)"
  - "oklch(0.735 0.060 318)"
contrast_pairs:
  - name: "Cyberpunk Studio primary text on base"
    fg: "oklch(0.945 0.010 85)"
    bg: "oklch(0.145 0.008 260)"
  - name: "Cyberpunk Studio dim text on card hover"
    fg: "oklch(0.685 0.014 255)"
    bg: "oklch(0.240 0.014 260)"
  - name: "Cyberpunk Studio accent ink on accent button"
    fg: "oklch(0.140 0.012 30)"
    bg: "oklch(0.720 0.165 30)"
  - name: "Console Graphite primary text on base"
    fg: "oklch(0.950 0.006 250)"
    bg: "oklch(0.150 0.006 250)"
  - name: "Console Graphite accent ink on accent button"
    fg: "oklch(0.140 0.015 250)"
    bg: "oklch(0.750 0.125 245)"
  - name: "Tokyo Night primary text on base"
    fg: "oklch(0.940 0.016 268)"
    bg: "oklch(0.165 0.024 268)"
  - name: "Tokyo Night accent ink on accent button"
    fg: "oklch(0.150 0.026 268)"
    bg: "oklch(0.770 0.115 255)"
  - name: "Warm Stone Paper primary text on card"
    fg: "oklch(0.195 0.022 52)"
    bg: "oklch(0.986 0.008 84)"
  - name: "Warm Stone Paper dim text on card hover"
    fg: "oklch(0.455 0.018 60)"
    bg: "oklch(0.928 0.018 80)"
  - name: "Warm Stone Paper accent ink on accent button"
    fg: "oklch(0.988 0.006 84)"
    bg: "oklch(0.440 0.135 38)"
  - name: "Nordic Daylight primary text on card"
    fg: "oklch(0.195 0.026 175)"
    bg: "oklch(0.994 0.003 165)"
  - name: "Nordic Daylight dim text on card hover"
    fg: "oklch(0.460 0.020 170)"
    bg: "oklch(0.938 0.012 162)"
  - name: "Nordic Daylight accent ink on accent button"
    fg: "oklch(0.994 0.003 165)"
    bg: "oklch(0.420 0.095 160)"
  - name: "Dark AI domain badge (>= 6.5:1)"
    fg: "oklch(0.855 0.095 28)"
    bg: "oklch(0.220 0.032 28)"
  - name: "Daylight AI domain badge (>= 6.5:1)"
    fg: "oklch(0.320 0.095 28)"
    bg: "oklch(0.935 0.026 28)"
  - name: "Dark status-ok badge (>= 6.5:1)"
    fg: "oklch(0.855 0.105 152)"
    bg: "oklch(0.215 0.036 152)"
  - name: "Daylight status-ok badge (>= 6.5:1)"
    fg: "oklch(0.320 0.105 152)"
    bg: "oklch(0.935 0.028 152)"
---

# TechPulse OS — Editorial Broadcast Workbench Design System

## 1. Creative Direction & Product Posture

TechPulse OS is an **Editorial Broadcast Workbench** combining the keyboard-first spatial clarity of **Linear**, the chapter-synced audio ergonomics of **Snipd**, and the `65ch` long-form typographic calm of **Readwise Reader**.

- **Zero AI Slop:** No glassmorphism (`backdrop-filter: blur(...)` is banned across all panels and dialogs), no purple-on-white SaaS gradients, no raw Tailwind palette classes (`slate-*`, `cyan-*`, `rose-*`, `indigo-*`, `white/*`, `black/*`), and no ungrounded `Inter` or `Roboto` defaults.
- **Strict Token Discipline:** Raw `oklch(...)` literals appear exclusively inside `:root` and `:root[data-theme="..."]` blocks. Every downstream component and utility consumes semantic `var(--token)` custom properties with zero literal hex/RGB/OKLCH fallbacks.
- **Calm Primary Canvas:** Engineering diagnostics (`#ep-generation-status`, `#source-health`, `#chapters-list` cue alignment inspector, and lifecycle audit details) live inside an on-demand **System & Provenance** slide-over drawer (`#system-provenance-drawer`), closed by default so the user lands directly on editorial briefings and chapter playback.

---

## 2. Self-Hosted Typography Pairing (`/static/fonts/*.woff2`)

All four typefaces are self-hosted OFL `.woff2` files served locally under `Content-Security-Policy: default-src 'self'`:

| Role | Family | Weight | Measure / Tracking | Application |
|---|---|---|---|---|
| **Editorial Display & Headings** | `Newsreader` | `600` | `-0.015em`, `1.22` line-height | Episode headline (`#ep-title`), active story title, practice prompt, article reader headline |
| **Workbench UI & Reader Prose** | `Manrope` | `400`–`700` | `65ch` max reading width, `1.62` line-height | Synced summaries, chapter rundown rows, article reader body, grounded chat turns |
| **Brand & Section Chrome** | `Sora` | `600` | `0.06em`–`0.12em` uppercase / tight UI labels | Top masthead wordmark (`TechPulse OS`), drawer headers, active view indicators |
| **Timecodes & Evidence Metadata** | `Google Sans Code` | `400`–`600` | `font-variant-numeric: tabular-nums` | Audio transport clock (`00:00 / 08:46`), chapter timestamps, SHA-256 version prefixes, cron & JSON locators |

---

## 3. Five-Theme Semantic OKLCH Matrix

Theme state is toggled strictly on `<html data-theme="...">` (`document.documentElement.setAttribute('data-theme', theme)`), never on `<body>`.

### 3.1 Studio Dark Themes

| Semantic Token | Cyberpunk Studio (`cyberpunk`, default) | Console Graphite (`graphite`, `oled`, `midnight`, `cobalt`) | Tokyo Night (`tokyo-night`) |
|---|---|---|---|
| `--bg-base` | `oklch(0.145 0.008 260)` | `oklch(0.150 0.006 250)` | `oklch(0.165 0.024 268)` |
| `--bg-panel` | `oklch(0.175 0.010 260)` | `oklch(0.180 0.008 250)` | `oklch(0.195 0.026 268)` |
| `--bg-card` | `oklch(0.205 0.012 260)` | `oklch(0.212 0.010 250)` | `oklch(0.228 0.028 268)` |
| `--bg-card-hover` | `oklch(0.240 0.014 260)` | `oklch(0.245 0.012 250)` | `oklch(0.260 0.030 268)` |
| `--bg-scrim` | `oklch(0.080 0.008 260 / 0.76)` | `oklch(0.080 0.006 250 / 0.76)` | `oklch(0.100 0.020 268 / 0.76)` |
| `--fg-primary` | `oklch(0.945 0.010 85)` | `oklch(0.950 0.006 250)` | `oklch(0.940 0.016 268)` |
| `--fg-secondary` | `oklch(0.845 0.012 85)` | `oklch(0.845 0.010 250)` | `oklch(0.845 0.022 268)` |
| `--fg-muted` | `oklch(0.755 0.014 255)` | `oklch(0.755 0.014 250)` | `oklch(0.760 0.026 268)` |
| `--fg-dim` | `oklch(0.685 0.014 255)` | `oklch(0.685 0.014 250)` | `oklch(0.695 0.026 268)` |
| `--accent-1` | `oklch(0.720 0.165 30)` (`7.50:1` w/ ink) | `oklch(0.750 0.125 245)` (`9.04:1` w/ ink) | `oklch(0.770 0.115 255)` (`9.51:1` w/ ink) |
| `--accent-soft` | `oklch(0.235 0.038 30)` | `oklch(0.235 0.035 245)` | `oklch(0.250 0.042 262)` |
| `--accent-border` | `oklch(0.450 0.095 30)` | `oklch(0.450 0.080 245)` | `oklch(0.465 0.080 258)` |
| `--accent-ink` | `oklch(0.140 0.012 30)` | `oklch(0.140 0.015 250)` | `oklch(0.150 0.026 268)` |
| `--border-subtle` | `oklch(0.300 0.014 260)` | `oklch(0.305 0.012 250)` | `oklch(0.325 0.028 268)` |
| `--border-control` | `oklch(0.555 0.016 260)` (`3.77:1` on card) | `oklch(0.560 0.014 250)` (`3.79:1` on card) | `oklch(0.575 0.028 268)` (`3.88:1` on card) |
| `--focus-ring` | `oklch(0.720 0.165 30)` | `oklch(0.750 0.125 245)` | `oklch(0.770 0.115 255)` |

### 3.2 Editorial Daylight Themes

| Semantic Token | Warm Stone Paper (`warm-stone`, `amber`) | Nordic Daylight (`nordic`) |
|---|---|---|
| `--bg-base` | `oklch(0.958 0.014 82)` | `oklch(0.972 0.007 165)` |
| `--bg-panel` | `oklch(0.940 0.016 80)` | `oklch(0.952 0.010 165)` |
| `--bg-card` | `oklch(0.986 0.008 84)` | `oklch(0.994 0.003 165)` |
| `--bg-card-hover` | `oklch(0.928 0.018 80)` | `oklch(0.938 0.012 162)` |
| `--bg-scrim` | `oklch(0.180 0.018 55 / 0.62)` | `oklch(0.180 0.020 175 / 0.60)` |
| `--fg-primary` | `oklch(0.195 0.022 52)` | `oklch(0.195 0.026 175)` |
| `--fg-secondary` | `oklch(0.300 0.022 55)` | `oklch(0.300 0.024 175)` |
| `--fg-muted` | `oklch(0.400 0.020 58)` | `oklch(0.405 0.022 172)` |
| `--fg-dim` | `oklch(0.455 0.018 60)` | `oklch(0.460 0.020 170)` |
| `--accent-1` | `oklch(0.440 0.135 38)` (`7.99:1` w/ ink) | `oklch(0.420 0.095 160)` (`7.93:1` w/ ink) |
| `--accent-soft` | `oklch(0.922 0.028 55)` | `oklch(0.928 0.024 160)` |
| `--accent-border` | `oklch(0.740 0.065 45)` | `oklch(0.750 0.050 160)` |
| `--accent-ink` | `oklch(0.988 0.006 84)` | `oklch(0.994 0.003 165)` |
| `--border-subtle` | `oklch(0.845 0.020 80)` | `oklch(0.855 0.016 165)` |
| `--border-control` | `oklch(0.555 0.020 65)` (`4.58:1` on card) | `oklch(0.560 0.018 168)` (`4.54:1` on card) |
| `--focus-ring` | `oklch(0.440 0.135 38)` | `oklch(0.420 0.095 160)` |

### 3.3 Status & 8-Domain Badge Tokens (`>= 9.2:1` Verified Contrast)

| Domain / Status | Hue | Dark (`fg` / `bg` / `border`) | Daylight (`fg` / `bg` / `border`) | Verified Contrast |
|---|---:|---|---|---|
| `ai` (AI & Agents) | `28` | `oklch(0.855 0.095 28)` / `oklch(0.220 0.032 28)` / `oklch(0.435 0.075 28)` | `oklch(0.320 0.095 28)` / `oklch(0.935 0.026 28)` / `oklch(0.735 0.060 28)` | `10.56:1` dark / `10.82:1` light |
| `cloud` (Cloud & Platforms) | `240` | `oklch(0.855 0.095 240)` / `oklch(0.220 0.032 240)` / `oklch(0.435 0.075 240)` | `oklch(0.320 0.095 240)` / `oklch(0.935 0.026 240)` / `oklch(0.735 0.060 240)` | `11.15:1` dark / `10.23:1` light |
| `data` (Data & Lakehouse) | `192` | `oklch(0.855 0.095 192)` / `oklch(0.220 0.032 192)` / `oklch(0.435 0.075 192)` | `oklch(0.320 0.095 192)` / `oklch(0.935 0.026 192)` / `oklch(0.735 0.060 192)` | `11.44:1` dark / `9.64:1` light |
| `sec` (Zero Trust) | `14` | `oklch(0.855 0.095 14)` / `oklch(0.220 0.032 14)` / `oklch(0.435 0.075 14)` | `oklch(0.320 0.095 14)` / `oklch(0.935 0.026 14)` / `oklch(0.735 0.060 14)` | `10.55:1` dark / `10.85:1` light |
| `devops` / `sre` (SRE & eBPF) | `75` | `oklch(0.855 0.095 75)` / `oklch(0.220 0.032 75)` / `oklch(0.435 0.075 75)` | `oklch(0.320 0.095 75)` / `oklch(0.935 0.026 75)` / `oklch(0.735 0.060 75)` | `11.05:1` dark / `10.57:1` light |
| `arch` / `dist` (Distributed) | `272` | `oklch(0.855 0.095 272)` / `oklch(0.220 0.032 272)` / `oklch(0.435 0.075 272)` | `oklch(0.320 0.095 272)` / `oklch(0.935 0.026 272)` / `oklch(0.735 0.060 272)` | `10.88:1` dark / `10.67:1` light |
| `finops` (FinOps) | `152` | `oklch(0.855 0.095 152)` / `oklch(0.220 0.032 152)` / `oklch(0.435 0.075 152)` | `oklch(0.320 0.095 152)` / `oklch(0.935 0.026 152)` / `oklch(0.735 0.060 152)` | `11.43:1` dark / `10.07:1` light |
| `gov` (AI Governance) | `318` | `oklch(0.855 0.095 318)` / `oklch(0.220 0.032 318)` / `oklch(0.435 0.075 318)` | `oklch(0.320 0.095 318)` / `oklch(0.935 0.026 318)` / `oklch(0.735 0.060 318)` | `10.85:1` dark / `10.84:1` light |
| `--status-ok` | `152` | `oklch(0.855 0.105 152)` / `oklch(0.215 0.036 152)` / `oklch(0.440 0.080 152)` | `oklch(0.320 0.105 152)` / `oklch(0.935 0.028 152)` / `oklch(0.730 0.065 152)` | `11.60:1` dark / `9.95:1` light |
| `--status-warn` | `75` | `oklch(0.855 0.105 75)` / `oklch(0.215 0.036 75)` / `oklch(0.440 0.080 75)` | `oklch(0.320 0.105 75)` / `oklch(0.935 0.028 75)` / `oklch(0.730 0.065 75)` | `11.17:1` dark / `10.58:1` light |
| `--status-err` | `22` | `oklch(0.855 0.105 22)` / `oklch(0.215 0.036 22)` / `oklch(0.440 0.080 22)` | `oklch(0.320 0.105 22)` / `oklch(0.935 0.028 22)` / `oklch(0.730 0.065 22)` | `10.45:1` dark / `10.88:1` light |

---

## 4. Workbench Spatial Shell & Interaction Contracts

1. **Viewport Frame (`100dvh` on `>= 1024px`):**
   - `grid-template-rows: 52px minmax(0, 1fr) 68px;`
   - **Row 1 (`52px` `.tp-masthead`):** Left Archive toggle (`#toggle-left-drawer-btn`), waveform emblem + `TechPulse OS`, `#live-status-badge`, 5-theme selector, `System & Provenance` inspector toggle (`#toggle-provenance-drawer-btn`), `#auth-status-btn`, `Settings`, and Right Producer AI toggle (`#toggle-right-drawer-btn`).
   - **Row 2 (`minmax(0, 1fr)` `.tp-workbench`):** Instantaneous desktop CSS grid column toggle for `272px` Left Archive (`#left-archive-drawer`) and `340px` Right Producer AI (`#right-producer-drawer`), degrading to `transform` + `opacity` slide-over sheets over `--bg-scrim` below `1024px`.
   - **Row 3 (`68px` `.tp-player-bar`):** Tactile `40px` `--accent-1` play/pause button, compositor `scaleY(...)` equalizer, active chapter micro-title + voiceover badge, accessible `<input type="range" id="audio-scrubber">`, `tabular-nums` clocks, speed pills (`1.0x`/`1.25x`/`1.5x`), and `Regenerate Studio Audio` (`#regenerate-audio-btn`).
2. **Unified `1..N` Chapter Rundown:**
   - Single ordered `01..N` chapter rundown (`#chapter-rundown-list`). Chapters never disappear or reorder during playback; the active chapter highlights in place (`3px` left `--accent-1` bar + `--accent-soft` fill + `PLAYING` badge) paired with a reliable `Next Chapter →` (`Back to Ch 1 ↺` wrap) action.
3. **3D Tactile Practice Flip Cards:**
   - Real `perspective: 1200px` + `transform-style: preserve-3d` + `rotateY(180deg)` card where `#fc-front-face` and `#fc-back-face` share a single CSS grid cell (`backface-visibility: hidden`), using `aria-hidden`, `inert`, and `tabindex` management instead of `display: none`.
4. **WCAG 2.2 AA & Motion Hygiene:**
   - Roving `tabindex` (`ArrowLeft`/`ArrowRight`/`Home`/`End`) on Console View tabs and Domain Filter tabs.
   - `:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }`.
   - Compositor-only transitions (`color, background-color, border-color, opacity, transform`), `overflow-x: clip`, `minmax(0, 1fr)` grids, and `@media (prefers-reduced-motion: reduce)`.
