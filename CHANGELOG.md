# Changelog

All notable changes to `aigc-video-studio` (formerly `short-drama-autopipeline`) are documented in this file.

## [2.1.0] - 2026-12-28

> **Performance Optimization & Reliability Release** — Based on a quantitative compute/CPU/memory audit across 29 real Agent video production sessions and multi-round adversarial review (#1–#7).

### Added
- **Canvas GPU Queue Guard (`#1`)**: Added `skills/short-drama-autopipeline/scripts/canvas_queue_guard.py` (used alongside real-time `generation_get_status`) with cross-source task/node ID alignment, metadata merging & conflict detection, unknown-active-task blocking, 4-tier configurable duration/Ref2VA slot estimates, `<1KB` compact summaries, and `--strict` video + image overflow enforcement.
- **Remotion Parallel Duration Check & HW Render Profiles (`#2`)**: Added `skills/ai-mv-film-studio/scripts/check_durations.py` with deduplicated parallel `ffprobe` on actual `v:0` video stream duration, brace-aware TS/TSX scanning + authoritative `--manifest` JSON path, dynamic expression rejection, and RAM/parallel-agent-bounded hardware acceleration flags (`--hardware-acceleration=if-possible` + `--video-bitrate`, avoiding `--crf` fallback).
- **FFmpeg HW-Accelerated Parallel Incremental Assembly (`#3`)**: Added `skills/short-drama-autopipeline/scripts/parallel_assemble.py` with 1-frame live hardware encoder probing + uniform `libx264` fallback, content-addressed atomic cache (`<id>_norm_<fp>.mp4`), invalid/overrun cut & A/V mismatch protection (`--av-mismatch`), `--audio-mode pad|drop`, pre-publish frame/duration validation, and zero-reencode `-c copy` stream concat.
- **Puppeteer + p5.js HW Chunked Renderer (`#4`)**: Added `skills/code-mv-studio/scripts/render_p5_parallel.mjs` with decoupled `--chunks` vs `--workers`, per-chunk `chunk_XX.meta.json` sidecar verification, explicit `--audio-sync pad|error|shortest` (`a:0` stream duration probing + pre-publish frame count check), browser sandbox kept enabled by default, and guaranteed headless Chrome cleanup.
- **Single-Load Batch Whisper Word Aligner (`#7`)**: Added `skills/ai-mv-film-studio/scripts/whisper_word_align.py` with single-model-load multi-segment alignment, zero-temp-file `ffmpeg` PCM pipe (bypassing macOS PyAV `metadata_errors`), truthful thread/env reporting without unsafe `KMP_DUPLICATE_LIB_OK` bypass, and opt-in `--vad-filter`.
- **GitHub Actions CI**: Added `.github/workflows/ci.yml` to automatically run `scripts/release_check.py` (YAML hygiene, zero personal path check, and all 41 unit tests across all 3 skills) on every push and pull request to `main`.

### Changed
- **Atomic & Collision-Safe `collect_blobs.py` (`#5`)**: Switched to `os.scandir`, full chunked verification before incremental skip, atomic temp-file + `os.replace` publish, Copy-on-Write (`--link-mode clone|auto`) replacing mutable hardlinks, case-insensitive destination path reservation, and bounded parallel sync (`MAX_WORKERS=8`).
- **Vectorized FFT `f0_check.py` & Streaming `contact_sheet.py` (`#6`)**: Upgraded `f0_check.py` to chunked vectorized `rfft/irfft` (~8.4× faster core F0 on synthetic benchmarks) with multi-file batch mode; upgraded `contact_sheet.py` to header-only pre-sizing + 2-thread default bounded streaming paste + JPEG `draft()` DCT downscaling (~137–139 MiB peak RSS vs 335 MiB unbounded).
- **Preflight & Skill-Isolated Test Discovery**: Upgraded `preflight.py` to probe hardware H.264 encoders and scan blobs with `os.scandir`; expanded `scripts/release_check.py` to auto-discover isolated test suites under every `skills/*/tests/` directory (41 tests total).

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
