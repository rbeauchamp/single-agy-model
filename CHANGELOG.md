# Changelog

All notable changes to `single-agy-model` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2.2] - 2026-12-11

### Fixed

- Fixed a fail-open `protojson` bypass on unpaired UTF-16 surrogates (`U+D800`..`U+DFFF`) in `scripts/model_guard.py` by iteratively rejecting unpaired surrogates during strict JSON input parsing (`_parse_strict_json_object`), validating `XDG_CONFIG_HOME`/`HOME`/`home_dir` and config paths as strict UTF-8, escaping surrogates and control characters in interpolated error paths via `_format_path_for_message`, and enforcing a final strict UTF-8 scalar check in `_serialize_response` before writing stdout, with `SPEC.md` alignment and unit, CLI, and `/bin/sh` regression tests (`#27`, `#28`).

## [1.2.1] - 2026-12-09

### Added

- Added repository governance and community stewardship documentation: `GOVERNANCE.md`, `SUPPORT.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, `.github/CODEOWNERS`, `.github/pull_request_template.md`, `.github/release.yml`, and structured YAML issue templates under `.github/ISSUE_TEMPLATE/` (`#5`, `#7`).
- Added `.no-mistakes.yaml`, `.github/dependabot.yml` (`github-actions`), `.github/workflows/auto-assign-issue.yml`, `.github/workflows/release.yml` (verified signed-tag GitHub Release automation), and `workflow_call` support in `.github/workflows/ci.yml` (`#5`).
- Added standalone workspace `.agents/hooks.json` workaround documentation (now in `SPEC.md`) and an isolated live `agy -p` E2E test (`test_e2e_swarm_worker_standalone_hooks_enforce_pre_tool_use`) verifying worker-side `PreToolUse` (`^swarm$`) enforcement (`#6`, `#24`).
- Added hash-pinned development requirements (`requirements/dev-test.txt` and `requirements/dev-lint.txt` for Python 3.10+ `pytest`, linters, and type checkers, plus frozen `requirements/py39/dev-test.lock` for Python 3.9 CI `pytest`) installed via `pip --require-hashes` across `.github/workflows/ci.yml`, `.no-mistakes.yaml`, and `CONTRIBUTING.md` (`#8`, `#12`, `#16`).
- Added the `lint-workflows` CI job in `.github/workflows/ci.yml` running SHA-256-verified `actionlint` (`1.7.12` with `shellcheck`) and SHA-256-verified `zizmor` (`1.33.1`) (`#8`).
- Added a zero-dependency Python 3.9+ stdlib static AST vacuous-assertion guard (`tools/check_test_assertions.py` and `tests/test_check_test_assertions.py`) run in `make check` and CI to reject tautological or empty test assertions (`#22`).
- Expanded contract tests in `tests/test_hooks_contract.py` to scan all tracked repository files dynamically for hardcoded local workstation paths, enforce lockstep version parity across `plugin.json`, `pyproject.toml`, and `README.md`'s static release badge, and validate and `shellcheck` `SPEC.md`'s standalone `.agents/hooks.json` `/swarm` snippet.

### Fixed

- Fixed `evaluate_pre_tool_use_invoke_subagent` in `scripts/model_guard.py` so payloads combining `Subagents` with a coercible top-level `Model` (such as `"flash"`, `"pro"`, `null`, or `""`) coerce top-level `Model` alongside any coercible `Subagents` entries instead of silently allowing top-level `Model` uncoerced (`#11`).
- Hardened `scripts/model_guard.py` subagent coercion, finite JSON float validation, and case-variant JSON key detection so malformed or case-colliding hook payloads fail closed (`#19`).
- Replaced the dynamic `img.shields.io/github/v/release/` badge in `README.md` (which intermittently failed in GitHub's Camo image proxy with `HTTP 504` timeouts, rendering raw alt text) with a zero-API static Shields.io release badge (`release-v1.2.1-blue` linking to `/releases/latest`), guarded against dynamic badge regressions and manifest drift in `tests/test_hooks_contract.py` and verified for tag parity in `.github/workflows/release.yml` (`#20`).
- Included `SPEC.md` in `.github/workflows/release.yml`'s `distributable_files` (and E2E payload staging in `tests/test_e2e_agy.py`) so published release tarballs preserve `README.md` links to `SPEC.md`, guarded by executable release-packaging contract tests in `tests/test_hooks_contract.py` (`#25`).

### Changed

- Streamlined `README.md` to an install-and-go landing page, moved deep hook protocol, security/parser invariants, configuration schema, management commands, strict consequences, Trusted Computing Base boundaries, and native `/swarm` worker setup into `SPEC.md` (and repository layout into `CONTRIBUTING.md`), deduplicated cross-doc references, and added a Documentation SSOT Ownership Map to `CONTRIBUTING.md` (`#24`).
- Removed the redundant `push` triggers (`main` branch and duplicate `v*` tags already run via `workflow_call` from `.github/workflows/release.yml`) from `.github/workflows/ci.yml`, keeping `pull_request`, `workflow_call`, and `workflow_dispatch` now that `main` enforces strict up-to-date required PR checks.
- Updated `rules/AGENTS.md` and `SECURITY.md` to document Antigravity `1.5.20`'s omission of plugin bundles inside native `/swarm` worker conversations, require coordinators to instruct workers never to switch models, and point to the standalone `.agents/hooks.json` guard (`#6`).
- Documented manual plugin updating (`agy plugin uninstall single-agy-model && agy plugin install https://github.com/rbeauchamp/single-agy-model`) as a copyable shell snippet in `README.md` and `SPEC.md`, noting that GitHub URL and local plugin installs do not auto-update (`#2`, `#3`).
- Expanded `.gitignore` to ignore `.env*`, build/packaging artifacts (`dist/`, `build/`, `*.egg-info/`), and test coverage/hypothesis caches.

### Security

- Expanded `SECURITY.md` with a Supported Versions table (`>= 1.2.x` / `main`), non-binding best-effort response and coordinated-disclosure targets, good-faith Safe Harbor, an AI-generated report proof-of-concept quality bar, and local release verification commands (`git tag -v`, `sha256sum -c SHA256SUMS.txt`, `gh attestation verify`).
- Hardened `.github/workflows/release.yml` with release concurrency, minimal permissions, deterministic distributable archive packaging (`single-agy-model-vX.Y.Z.tar.gz`) with `SHA256SUMS.txt`, and SLSA build provenance attestation (`actions/attest-build-provenance`).
- Hardened `.github/workflows/ci.yml` (step `env:` isolation and `HOMEBREW_NO_AUTO_UPDATE=1` on the macOS `shellcheck` fallback), `.github/workflows/auto-assign-issue.yml` (per-issue concurrency and runner-provided `GITHUB_REPOSITORY`), and `.github/dependabot.yml` (7-day cooldown, minor/patch grouping, labels, reviewers, PR limits, and `/requirements` `pip` updates excluding `py39/**`, with the frozen Python 3.9 CI test lockfile stored at non-manifest `requirements/py39/dev-test.lock` so Dependency Graph auto-discovery cannot index it and Dependabot security updates cannot bump it to Python `>= 3.10` releases, `#14`).

## [1.2.0] - 2026-11-28

### Added

- Added fail-closed `PreToolUse` (`^invoke_subagent$`) coercion and guard (`pre-tool-use-invoke-subagent` in `scripts/model_guard.py` and `hooks.json`) so subagent invocations—including Antigravity's built-in `browser` subagent, whose default prompt passes `Model: "flash"`—are transparently coerced to `Model: "inherit"` (supporting both single-call top-level `Model` and batched `Subagents` arrays), while invalid, wrong-cased, or unrecognized values fail closed with `{"decision":"deny"}` (`#1`).
- Expanded unit, POSIX `/bin/sh` contract, and isolated live `agy -p` E2E tests covering `^invoke_subagent$` coercion and fail-closed boundaries (`#1`).

### Changed

- Updated `rules/AGENTS.md`, `README.md`, `Makefile`, and `.github/workflows/ci.yml` to document and exercise the `^invoke_subagent$` hook (`#1`).

### Security

- Tightened temporary file mode defaults in test helpers to `0o600` and enabled GitHub CodeQL Default Setup (`python` and `actions`) with 0 open alerts (`#1`).

## [1.1.0] - 2026-11-27

### Added

- Added transparent, atomic, race-safe, non-overwriting first-run config bootstrap from the single bundled seed `scripts/default_config.json` (`{"model": "gemini-4-neon", "effort": "xhigh"}`), creating `~/.config/single-agy-model/config.json` with mode `0600` via `os.lstat`, `O_DIRECTORY | O_NOFOLLOW`, `O_CREAT | O_EXCL | O_NOFOLLOW`, and `os.link`.
- Added fail-closed `SessionStart` lifecycle hook in `hooks.json` and `scripts/model_guard.py` emitting `{}` on success or an `errorMessage` step on bootstrap/validation failure.
- Added concurrency, symlink, read-only directory, and broken-seed security tests plus expanded isolated live `agy -p` E2E coverage.

### Changed

- Updated `README.md`, `rules/AGENTS.md`, `Makefile`, and `.github/workflows/ci.yml` to document the 1-step zero-config install flow and the delete-to-reseed tradeoff.

## [1.0.1] - 2026-11-27

### Changed

- Expanded `README.md` with `agy models` slug discovery, `/model` CLI alignment, repository layout, invariants, disposable-venv local verification, and SemVer release steps.
- Clarified in `README.md` that Orchestrator models resolve at runtime to separate planner and executor model slugs and therefore cannot satisfy a single-model lock.
- Replaced hardcoded `1.0.0` version check in `tests/test_hooks_contract.py` with SemVer validation and `plugin.json`/`pyproject.toml` version-sync verification.

## [1.0.0] - 2026-11-27

### Added

- Initial release of `single-agy-model`, an Antigravity plugin enforcing one locally configured model and effort from `${XDG_CONFIG_HOME}/single-agy-model/config.json` (or `~/.config/single-agy-model/config.json`) via zero-dependency Python 3.9+ stdlib hooks (`scripts/model_guard.py`) and POSIX `sh` `|| printf` fail-closed wrappers (`hooks.json`).
- Implemented fail-closed `PreInvocation` enforcement (terminating mismatched models, efforts, Orchestrator models, or invalid configs/inputs before inference with 0 tokens) and `PreToolUse` (`^swarm$`) model enforcement.
- Added `plugin.json`, `rules/AGENTS.md`, `assets/logo.svg`, `Makefile`, `pyproject.toml`, matrix CI (`.github/workflows/ci.yml`), and unit, contract, and opt-in isolated E2E test suites.

### Security

- Hardened `HOME` and `XDG_CONFIG_HOME` validation against empty/relative/NUL paths, added `MAX_JSON_NUMBER_CHARS` bounds against Python 3.9 quadratic integer parsing (CVE-2020-10735), bounded chunked stdin reads across short reads, duplicate JSON key rejection, and `O_NONBLOCK` + `fstat` regular-file config checks.

[Unreleased]: https://github.com/rbeauchamp/single-agy-model/compare/v1.2.2...HEAD
[1.2.2]: https://github.com/rbeauchamp/single-agy-model/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/rbeauchamp/single-agy-model/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/rbeauchamp/single-agy-model/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/rbeauchamp/single-agy-model/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/rbeauchamp/single-agy-model/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/rbeauchamp/single-agy-model/releases/tag/v1.0.0
