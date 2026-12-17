# Contributing to `single-agy-model`

This file is the repository-local contributor and coding-agent guide for `rbeauchamp/single-agy-model`. Read [README.md](README.md) for the plain-English overview and one-step installation, [INTENT.md](INTENT.md) for project intent, strict enforcement tradeoffs, Trusted Computing Base boundaries, and Radical Simplicity, [SPEC.md](SPEC.md) for hook architecture, security and parser invariants, schema rules, and native `/swarm` worker setup, [GOVERNANCE.md](GOVERNANCE.md) for peer review, escalation boundaries, and release protection, [SUPPORT.md](SUPPORT.md) for usage help, and follow [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) in all interactions. Contributions are submitted under the [MIT License](LICENSE).

Report security vulnerabilities or guard bypasses privately through [SECURITY.md](SECURITY.md) (`https://github.com/rbeauchamp/single-agy-model/security/advisories/new`). Never disclose unpatched security issues in public issues, pull requests, or docs.

## Getting Started

- **Go straight to a pull request:** Bug fixes, docs, hook updates, and features do not require opening a GitHub Issue first. Use [GitHub Issues](https://github.com/rbeauchamp/single-agy-model/issues/new/choose) optionally when you want to report a bug, ask a question, or discuss an unsettled design tradeoff before coding.
- **Triage expectations:** `single-agy-model` is maintained on a best-effort basis with non-binding review and triage expectations and no contractual response SLA.

## AI-Assisted Contributions Policy

AI coding tools and agents are welcome when used responsibly, subject to strict human accountability:

- **Full contributor accountability:** You are responsible for every line in your pull request. You must understand the change, verify it locally with `make check`, and be able to explain every design decision, edge case, and security boundary during review.
- **Mandatory disclosure (without co-author trailers):** If AI tools materially assisted with drafting code, tests, workflows, or documentation, briefly disclose the scope of AI assistance and the human verification you performed in your pull request summary or `# Mission accounting` section. Do not add AI `Co-Authored-By` trailers to commits or pull request bodies.
- **Anti-slop quality bar:** Unverified, drive-by, hallucinated, or bulk automated LLM pull requests—as well as fabricated verification claims or unrequested broad refactors—will be closed without review.

## Root-Plugin Layout & Agent Rules

- **No repository-root `AGENTS.md`:** Because `plugin.json` lives at the repository root, do not create a root `AGENTS.md` (Antigravity's `agy plugin validate --strict .` rejects a root `AGENTS.md` alongside root `plugin.json` and `tests/test_hooks_contract.py` asserts its absence). Keep repository-local contributor and coding-agent instructions in this file (`CONTRIBUTING.md`).
- **Keep `rules/AGENTS.md` strictly portable:** [rules/AGENTS.md](rules/AGENTS.md) is the always-on plugin rule loaded into user workspaces. Keep it plain Markdown with zero YAML frontmatter (`---`), zero hardcoded default model or effort strings, and zero repository-local or private workspace instructions.

## Repository Layout

| Path | Role |
| --- | --- |
| `plugin.json` | Antigravity plugin manifest (`https://antigravity.google/schemas/v1/plugin.json`). |
| `hooks.json` | Root-level lifecycle hooks (`SessionStart`, `PreInvocation`, and `PreToolUse` on `^swarm$` and `^invoke_subagent$`). |
| `scripts/model_guard.py` | Zero-dependency Python 3.9+ stdlib guard (`0755`). |
| `scripts/default_config.json` | Single bundled initial seed (`{"model": "gemini-4-neon", "effort": "xhigh"}`) strictly validated on first-run bootstrap. |
| `rules/AGENTS.md` | Always-on plugin rule (plain Markdown, no YAML frontmatter). |
| `assets/logo.svg` | Square high-contrast plugin icon (`viewBox >= 128x128`). |
| `INTENT.md` | Project intent SSOT covering strict enforcement tradeoffs, Trusted Computing Base boundaries, and the standing Radical Simplicity invariant. |
| `SPEC.md` | Technical SSOT covering hook protocols, security and parser invariants, configuration schema, secondary installation and management commands, and native `/swarm` worker setup. |
| `pyproject.toml` & `Makefile` | Strict `ruff` (`ALL`), `mypy --strict`, `basedpyright` (`strict`), AST test-assertion guard, `pytest`, `shellcheck`, and `agy plugin validate --strict`. |
| `requirements/` | Hash-pinned development dependencies (`dev-test.txt` and `dev-lint.txt` for Python 3.10+ `pytest`/linters/type checkers, plus frozen `py39/dev-test.lock` for Python 3.9 CI `pytest`) installed via `pip --require-hashes`. |
| `tools/check_test_assertions.py` | Zero-dependency Python 3.9+ stdlib static AST vacuous-assertion guard scanning `tests/*.py` during `make check` and CI (`0755`, excluded from release plugin archives). |
| `tests/` | Unit/security tests (`test_model_guard.py`), `hooks.json` shell & hygiene contract tests (`test_hooks_contract.py`), AST assertion-guard tests (`test_check_test_assertions.py`), and isolated live `agy -p` E2E tests (`test_e2e_agy.py`). |
| `.github/workflows/` | Matrix CI and `lint-workflows` (`ci.yml`), signed-tag GitHub Releases with SLSA provenance (`release.yml`), and issue triage (`auto-assign-issue.yml`). |

## Core Plugin & Security Invariants

Preserve the project intent, boundaries, and Radical Simplicity invariant in [INTENT.md](INTENT.md) and every runtime, filesystem, and parser invariant documented in [SPEC.md](SPEC.md#security--parser-invariants), along with these packaging and contributor invariants:

- **Python 3.9+ stdlib-only guard:** `scripts/model_guard.py` stays mode `0755`, imports only Python 3.9 standard-library modules, and runs cleanly under `/usr/bin/python3 -I`.
- **Single repo seed, zero hardcoded runtime defaults:** Keep the initial seed exclusively in `scripts/default_config.json` (validated through the strict config parser) and never embed default model or effort strings in `scripts/model_guard.py`, `hooks.json`, `plugin.json`, or `rules/AGENTS.md` (enforced by `tests/test_hooks_contract.py`).
- **Native root-plugin hook layout:** Keep `hooks.json` at the plugin root using relative `./scripts/model_guard.py` (never `${PLUGIN_ROOT}`) and preserve the POSIX `sh` `|| printf` fail-closed fallback (non-zero hook exits fail open in Antigravity).
- **Manifest and portable-path hygiene:** Keep `"version"` identical in `plugin.json`, `pyproject.toml`, and `README.md`'s static release badge (bumping all three together only in the release-prep PR right before tagging, never pre-bumping in ordinary feature or fix PRs), restrict `plugin.json` to supported Antigravity schema keys, and keep all tracked files free of hardcoded user home directory paths, private identifiers, and secrets.
- **Host isolation during development:** Never edit `~/.gemini/config/plugins/single-agy-model/` directly as a substitute for repository work, and never read or mutate `~/.config/single-agy-model/config.json` in tests or repo scripts; use disposable temporary directories and `XDG_CONFIG_HOME`.

## Local Verification

Install development tools into a disposable Python 3.10+ virtual environment (or repo-local ignored `.venv/`; use the frozen `requirements/py39/dev-test.lock` lockfile for Python 3.9 `pytest` runs) and run `make check` cleanly before committing or opening a pull request:

```sh
tmpdir=$(mktemp -d)
python3 -m venv "$tmpdir/venv"
"$tmpdir/venv/bin/pip" install --quiet --disable-pip-version-check --require-hashes -r requirements/dev-test.txt -r requirements/dev-lint.txt
PATH="$tmpdir/venv/bin:$PATH" make check
rm -rf "$tmpdir"
make clean
```

`make check` runs `ruff check .`, `ruff format --check .`, `mypy` (`--strict`), `basedpyright` (`strict`), `python3 -I ./tools/check_test_assertions.py tests`, `pytest -m "not e2e" -v`, `/usr/bin/python3 -I` guard and AST-checker smoke checks, `shellcheck -s sh` across every `hooks.json` command, and `agy plugin validate --strict .`. For changes affecting runtime hook behavior or Antigravity integration, also run `PATH="$tmpdir/venv/bin:$PATH" make test-e2e` (isolated `AGY_E2E=1` live `agy -p` suite) before removing `"$tmpdir"`.

## Pull Requests, Reviews & Releases

- **External contributors (fork pull requests):** Fork `rbeauchamp/single-agy-model`, work on a descriptive feature branch off `main`, sign every commit with a GitHub-verified GPG or SSH key, run `make check` locally, and open a pull request targeting `main`. GitHub Actions workflows on pull requests from first-time or outside contributors may await maintainer approval before running.
- **Maintainers & collaborators (validation pipeline):** Repository collaborators additionally validate feature branches through the repo-local `no-mistakes` pipeline configured in [`.no-mistakes.yaml`](.no-mistakes.yaml) (`verify.tests_as_evidence.policy: allow` permits the repository's deterministic test suite). Never push directly to `main` or bypass branch protections.
- **Required peer review and CI:** Pull requests targeting `main` must satisfy the shared peer-review and `main` branch-protection rules in [GOVERNANCE.md](GOVERNANCE.md#maintainers--shared-peer-review) and [GOVERNANCE.md](GOVERNANCE.md#security-branch-protection--signed-releases) (with automatic review routing via [`.github/CODEOWNERS`](.github/CODEOWNERS)). [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on pull requests targeting `main`, via `workflow_call` from [`.github/workflows/release.yml`](.github/workflows/release.yml), and via manual `workflow_dispatch`, executing the four check matrix legs (`ubuntu-24.04` and `macos-latest` across Python `3.9` and `3.12`) and the `lint-workflows` job (`actionlint` + `zizmor`).
- **Commit, PR, and issue hygiene:** Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) (`type(scope): summary`) for commits and PR titles, sign every commit with GPG or SSH, include zero AI co-author trailers, keep all four top-level headings of [`.github/pull_request_template.md`](.github/pull_request_template.md) (`# Mission accounting`, `# Decisions`, `# Accepted risk`, `# Root cause`), place each resolved issue on its own closing line (`Closes #N.`), and write each paragraph and list item in public GitHub text on a single line without hard wrapping.
- **Releases:** Follow [Semantic Versioning](https://semver.org/) (`fix` → patch, `feat` → minor, breaking change → major) and update [CHANGELOG.md](CHANGELOG.md). Never pre-bump `"version"` in ordinary feature or fix PRs; instead, bump `"version"` in `plugin.json` and `pyproject.toml`, update the static `Latest Release` badge in `README.md` (`https://img.shields.io/badge/release-vX.Y.Z-blue`), and promote `CHANGELOG.md` atomically inside one dedicated release-prep PR (`tests/test_hooks_contract.py` enforces lockstep parity across `plugin.json`, `pyproject.toml`, and `README.md` on every PR). After that PR merges to `main` with all required CI checks passing (you can also run `.github/workflows/ci.yml` manually on `main` via `workflow_dispatch`), push a signed annotated tag (`git tag -s vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z`). Pushing a `v*` tag triggers [`.github/workflows/release.yml`](.github/workflows/release.yml), which invokes `.github/workflows/ci.yml` via `workflow_call`, verifies canonical SemVer, `plugin.json`/`pyproject.toml`/`README.md` release-badge version parity, `origin/main` ancestry, exact remote tag binding, and GitHub-verified annotated tag signature, builds a deterministic distributable archive (`single-agy-model-vX.Y.Z.tar.gz`) with `SHA256SUMS.txt`, signs SLSA build provenance via `actions/attest-build-provenance`, and publishes the GitHub Release via `gh release create --verify-tag` (categorized via [`.github/release.yml`](.github/release.yml)). The active `release-tags` ruleset protects `refs/tags/v*` against unsigned pushes, updates, and deletion. After publication, verify remote strict validation (`agy plugin validate --strict https://github.com/rbeauchamp/single-agy-model`).

## Documentation SSOT Ownership Map

To prevent prose duplication and drift across releases, each documentation file owns one distinct responsibility and links rather than copies material owned elsewhere:

| File | Authoritative Scope (SSOT) |
| :--- | :--- |
| [README.md](README.md) | Plain-English landing overview, 1-step Antigravity plugin install/update, default live config usage, and outbound links |
| [INTENT.md](INTENT.md) | Project intent, strict enforcement tradeoffs, Trusted Computing Base boundaries, and standing Radical Simplicity invariant |
| [SPEC.md](SPEC.md) | Normative hook protocol, security and parser invariants, configuration schema, secondary install/management commands, and native `/swarm` worker setup |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contributor and coding-agent guide, repository layout, packaging invariants, local verification, PR/release procedure, and this ownership map |
| [GOVERNANCE.md](GOVERNANCE.md) | Shared peer-review model, human-owner escalation boundaries, branch protection, and signed release rules |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Community standards, acceptable behavior, conduct reporting, and enforcement guidelines |
| [SECURITY.md](SECURITY.md) | Vulnerability reporting, supported versions, security scope vs. out-of-scope boundaries, disclosure targets, and local release verification |
| [SUPPORT.md](SUPPORT.md) | Troubleshooting entrypoints, issue-filing guidance, upstream Antigravity boundaries, and best-effort support expectations |
| [rules/AGENTS.md](rules/AGENTS.md) | Compact always-loaded portable workspace agent policy (plain Markdown, zero YAML frontmatter, zero hardcoded defaults) |
| [CHANGELOG.md](CHANGELOG.md) | Chronological release history and unreleased change log |
