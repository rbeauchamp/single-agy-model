# Governance

This repository is co-maintained by two people who review each other's work so everyday improvements move quickly without losing safety. Any change—whether a bug fix, a new feature, documentation, or an update to this page—goes through the same straightforward process: open a pull request, pass the automated checks, get one approving review from the other maintainer, and squash-merge it into the main branch. We skip extra ceremony like requiring an issue beforehand or locking down specific file paths, and reserve human-owner escalations for real irreversible risks, weakening safety guarantees, or an unresolved disagreement between reviewers.

## Maintainers & Shared Peer Review

- **Co-maintainers:** [@rbeauchamp](https://github.com/rbeauchamp) and [@richardzip](https://github.com/richardzip) co-maintain `rbeauchamp/single-agy-model` and receive automatic review requests via [`.github/CODEOWNERS`](.github/CODEOWNERS).
- **Default peer-review path (`@rbeauchamp` <-> `@richardzip`):** Every change lands through a pull request with at least one approving review from the other maintainer, resolved review threads, and all required CI and CodeQL checks passing. Squash auto-merge (`--auto --squash`) is enabled so approved, green pull requests land cleanly without extra handoffs.
- **No unnecessary gates:** No pre-PR GitHub Issue is required before implementing features, hook changes, or fixes, and no file path carries a separate approval lock—including updates to this document.
- **Contributors:** Anyone may participate through issues, reviews, documentation, tests, or pull requests under [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Contributions are licensed under the [MIT License](LICENSE).

## Human-Owner Escalation Boundaries

Escalate to the human owners **only** when a change involves one of these three boundaries:

1. **Irreversible real-world or leak risks:** Exposing secrets or private data, or destructive repository or history loss (such as deleting branches, tags, commit history, or the repository).
2. **Weakening core enforcement, security, or CI guarantees:** Loosening fail-closed single-model enforcement, parser or filesystem safety invariants, branch or tag protections, or required CI and security checks.
3. **Unresolved peer deadlock (`>= 2` rounds):** A technical or design disagreement that remains unresolved after two or more review rounds. When peer discussion cannot settle it, [@rbeauchamp](https://github.com/rbeauchamp) makes the final call and records the rationale in the pull request or issue.

## Security, Branch Protection & Signed Releases

- **Core plugin invariants:** Every change must preserve the project intent, boundaries, and Radical Simplicity invariant in [INTENT.md](INTENT.md), the architectural, runtime, packaging, filesystem, and parser invariants in [SPEC.md](SPEC.md#runtime--packaging-invariants) and [SPEC.md](SPEC.md#security--parser-invariants), and the contributor and release-process rules in [CONTRIBUTING.md](CONTRIBUTING.md#core-plugin--security-invariants); see [README.md](README.md) for the plain-English overview.
- **`main` branch protection:** Enforces verified signed commits (GPG or SSH), linear squash-only history, no force-pushes or deletions, at least one approving peer review with stale-review dismissal and last-push approval, resolved review threads, strict up-to-date status checks for all four CI matrix legs (`ubuntu-24.04` and `macos-latest` across Python `3.9` and `3.12`), and CodeQL scanning (`actions` and `python`), alongside required web commit sign-off.
- **Automated security workflows:** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs `lint-workflows` (`actionlint` + `zizmor`) and, on pull requests, `dependency-review` (`actions/dependency-review-action`, failing on `moderate` or higher severity); [`.github/workflows/scorecard.yml`](.github/workflows/scorecard.yml) runs OpenSSF Scorecard analysis on `main`, branch-protection rule changes, a daily schedule, and manual dispatch, publishing JSON results to the OpenSSF Scorecard API without SARIF uploads.
- **Signed releases:** Releases follow [Semantic Versioning](https://semver.org/) and are cut from reviewed `main` with full version parity across `plugin.json`, `pyproject.toml`, and `README.md` (see [CONTRIBUTING.md](CONTRIBUTING.md#pull-requests-reviews--releases)). The `release-tags` ruleset protects `refs/tags/v*` against unsigned pushes, updates, and deletions, and [`.github/workflows/release.yml`](.github/workflows/release.yml) verifies CI, `origin/main` ancestry, tag signature, deterministic archive packaging, and SLSA build provenance before publishing a GitHub Release (see [SECURITY.md](SECURITY.md#release-verification--updates) for local verification).
- **Private vulnerability reporting:** Report security vulnerabilities or model-lock bypasses privately through [SECURITY.md](SECURITY.md), never in public issues or pull requests.

## Maintainer Changes

- **Adding or stepping down:** [@rbeauchamp](https://github.com/rbeauchamp) invites new maintainers based on sustained, high-quality contributions aligned with the project's security invariants. Any maintainer may step down at any time via a pull request updating this file and [`.github/CODEOWNERS`](.github/CODEOWNERS).
