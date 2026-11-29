# Contributing to `single-agy-model`

This file is the repository-local contributor and coding-agent guide for `rbeauchamp/single-agy-model`. Read [README.md](README.md) for architecture and Trusted Computing Base boundaries, and follow [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) in all interactions. Contributions are submitted under the [MIT License](LICENSE).

Report security vulnerabilities or guard bypasses privately through [SECURITY.md](SECURITY.md) (`https://github.com/rbeauchamp/single-agy-model/security/advisories/new`). Never disclose unpatched security issues in public issues, pull requests, or docs.

## Root-Plugin Layout & Agent Rules

- **No repository-root `AGENTS.md`:** Because `plugin.json` lives at the repository root, do not create a root `AGENTS.md` (Antigravity's `agy plugin validate --strict .` rejects a root `AGENTS.md` alongside root `plugin.json` and `tests/test_hooks_contract.py` asserts its absence). Keep repository-local contributor and coding-agent instructions in this file (`CONTRIBUTING.md`).
- **Keep `rules/AGENTS.md` strictly portable:** [rules/AGENTS.md](rules/AGENTS.md) is the always-on plugin rule loaded into user workspaces. Keep it plain Markdown with zero YAML frontmatter (`---`), zero hardcoded default model or effort strings, and zero repository-local or private workspace instructions.

## Core Plugin & Security Invariants

Preserve every invariant documented in [README.md](README.md#invariants-to-preserve-when-enhancing):

- **Python 3.9+ stdlib-only guard:** `scripts/model_guard.py` stays mode `0755`, imports only Python 3.9 standard-library modules, and runs cleanly under `/usr/bin/python3 -I`.
- **Single bundled seed, zero hardcoded defaults:** Keep the initial seed exclusively in `scripts/default_config.json` (parsed by the same strict config validator as user configs). Never embed default model or effort strings in `scripts/model_guard.py`, `hooks.json`, `plugin.json`, or `rules/AGENTS.md`.
- **Fail-closed root `hooks.json`:** Keep `hooks.json` at the repository root using relative `./scripts/model_guard.py` (never `${PLUGIN_ROOT}`), exact `^swarm$` and `^invoke_subagent$` matchers, and POSIX `sh` `|| printf` fail-closed fallbacks emitting exit `0` JSON (non-zero hook exits fail open in Antigravity).
- **Config, filesystem, and parser boundaries:** Preserve absolute, NUL-free `HOME`/`XDG_CONFIG_HOME` checks, `os.lstat` non-clobber checks, `O_DIRECTORY | O_NOFOLLOW` + `O_CREAT | O_EXCL` (`0o600`) + `os.link` atomic bootstrap, `O_NONBLOCK` + `fstat` regular-file config reads, bounded chunked stdin reads, `MAX_JSON_NUMBER_CHARS` protection, closed duplicate-free JSON schema validation, and `"decision": "allow"` (never `"auto_approve"`).
- **Manifest and portable-path hygiene:** Keep `"version"` identical in `plugin.json` and `pyproject.toml`, restrict `plugin.json` to supported Antigravity schema keys, and keep all tracked files free of hardcoded user home directory paths, private identifiers, and secrets.
- **Host isolation during development:** Never edit `~/.gemini/config/plugins/single-agy-model/` directly as a substitute for repository work, and never read or mutate `~/.config/single-agy-model/config.json` in tests or repo scripts; use disposable temporary directories and `XDG_CONFIG_HOME`.

## Local Verification

Install development tools into a disposable virtual environment (or repo-local ignored `.venv/`) and run `make check` cleanly before committing or opening a pull request:

```sh
tmpdir=$(mktemp -d)
python3 -m venv "$tmpdir/venv"
"$tmpdir/venv/bin/pip" install --quiet ruff mypy basedpyright pytest
PATH="$tmpdir/venv/bin:$PATH" make check
rm -rf "$tmpdir"
make clean
```

`make check` runs `ruff check .`, `ruff format --check .`, `mypy` (`--strict`), `basedpyright` (`strict`), `pytest -m "not e2e" -v`, `/usr/bin/python3 -I` guard smoke checks, `shellcheck -s sh` across every `hooks.json` command, and `agy plugin validate --strict .`. For changes affecting runtime hook behavior or Antigravity integration, also run `PATH="$tmpdir/venv/bin:$PATH" make test-e2e` (isolated `AGY_E2E=1` live `agy -p` suite).

## Pull Requests, Reviews & Releases

- **Branch protection and validation pipeline:** Work from a feature branch and validate changes through the `no-mistakes` pipeline configured in [`.no-mistakes.yaml`](.no-mistakes.yaml) (`verify.tests_as_evidence.policy: allow` permits the repository's deterministic test suite). Never push directly to `main` or bypass branch protections.
- **Required peer review and CI:** `main` enforces GPG-signed commits, linear squash-only history, peer review approval ([`.github/CODEOWNERS`](.github/CODEOWNERS): `@rbeauchamp` and `@richardzip`), resolved review threads, all four matrix legs of [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (`ubuntu-24.04` and `macos-latest` across Python `3.9` and `3.12`), and CodeQL (`actions`, `python`).
- **Commit, PR, and issue hygiene:** Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) (`type(scope): summary`) for commits and PR titles, sign every commit with GPG, include zero AI co-author trailers, keep all four top-level headings of [`.github/pull_request_template.md`](.github/pull_request_template.md) (`# Mission accounting`, `# Decisions`, `# Accepted risk`, `# Root cause`), place each resolved issue on its own closing line (`Closes #N.`), and write each paragraph and list item in public GitHub text on a single line without hard wrapping.
- **Releases:** Follow [Semantic Versioning](https://semver.org/). Bump `"version"` in both `plugin.json` and `pyproject.toml` in a pull request merged to `main`, verify CI is green on `main`, and push a GPG-signed annotated tag (`git tag -s vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z`). Pushing a `v*` tag triggers [`.github/workflows/release.yml`](.github/workflows/release.yml), which invokes `.github/workflows/ci.yml` via `workflow_call`, verifies canonical SemVer, `plugin.json`/`pyproject.toml` version parity, `origin/main` ancestry, exact remote tag binding, and GitHub-verified annotated tag signature, and publishes the GitHub Release via `gh release create --verify-tag`. The active `release-tags` ruleset protects `refs/tags/v*` against unsigned pushes, updates, and deletion.
