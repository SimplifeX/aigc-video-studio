# Changelog

All notable changes to `aigc-video-studio` (formerly `short-drama-autopipeline`) are documented in this file.

## [2.0.0] - 2026-12-22

### Changed
- Renamed repository from `short-drama-autopipeline` to `aigc-video-studio` and upgraded into a standard **Antigravity Plugin + Multi-Skill Monorepo** (`plugin.json` + `skills/`).
- Migrated `short-drama-autopipeline` into `skills/short-drama-autopipeline/` preserving full Git history.
- Completed triangular cross-routing descriptions across all 3 skills so hosts trigger the exact pipeline without rule conflicts.
- Synced `qwen-image-2.1` batch concurrency (`<=4`) and single-reference isomorphic editing priority (`1-ref` fallback when dual-ref hangs) into `skills/short-drama-autopipeline/references/canvas-ops.md`.

### Added
- `skills/ai-mv-film-studio/`: End-to-end cinematic AI MV workflow combining Infinite Canvas (`moss-image` 3K visual bible + `qwen-image-2.1` single-ref isomorphic edits + `minimax-h3` 100% silent motion) with Remotion frame-accurate editing, bilingual lyrics, feathered flashback masking, 420px mobile readability audit, and zero-overrun duration checks.
- `skills/code-mv-studio/`: Zero-canvas programmatic MV studio covering Remotion 60fps VibeMotion kinetic typography (multi-scene traversal + OCR compliance) and Node.js + Puppeteer + p5.js WEBGL 2.5D pop-up book MVs (4-process FFmpeg pipe, double-buffered curved page turns, BPM-smoothed anti-jitter envelope).
- `scripts/install.sh` (supports standalone skill sync and Antigravity plugin install) and `scripts/release_check.py` (pre-release guardrail for path hygiene, YAML metadata, and regression tests).

## [1.2.1] - 2026-12-17

### Changed
- Generalized all skill documentation by removing specific project/video titles into reusable workflow rules.

## [1.2.0] - 2026-12-17

### Added
- `references/camera-lexicon.md`: 20/50/85mm focal-length control-variable paradigms and 11 verified H3 camera movement recipes, plus official amplitude/speed omission rules and `BasicGuider (cfg=1)` negative-prompt guidance.
- Real-landmark visual grounding rule (fetch real reference photos before `qwen` repainting), fixed-scene anchor-frame spatial locking, 0.5s causal physical chain breakdown, and Stage 0 upfront dialogue compliance checks.
- Upgraded Stage 5.5 director self-review with mandatory 0.5s original-vs-final side-by-side audit and ±0.3s cut-point micro-trimming.
- Voice cloning `>=24kHz` full-band hygiene, forbidding conflicting voice adjectives with `<Audio 1>`, Ref2VA 10s timeout guardrails, large-file drag-in fallback, and `qwen` edit outage fallback to direct H3 Ref2VA.

## [1.1.1] - 2026-12-03

### Changed
- Clarified via controlled single-variable A/B benchmark that canvas `vquality: "1080"` outputs `736x1344` (`1344x736` landscape, ~768p ceiling, +12.6% pixels over `720`), recommending uniform `"720"` for daily production.

## [1.1.0] - 2026-12-03

### Added
- Three-zone canvas swimlane layout, full-metadata fanout copy rule, image+video dual-track parallelism, dual voice-cloning engine routing (Qwen3-TTS `base` vs H3 Ref2VA), pure-BGM passthrough for silent remakes, Stage 5.5 per-shot audit gate, and clean-frame policy.

## [1.0.0] - 2026-11-24

### Added
- Initial release of `short-drama-autopipeline` with 7-stage pipeline, helper scripts, and 9 regression tests.
