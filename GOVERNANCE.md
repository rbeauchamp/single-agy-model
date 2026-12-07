# Governance

This document defines how `single-agy-model` is maintained, how decisions are made, and how releases are governed.

## Project Mission & Core Invariants

`single-agy-model` enforces a single locally configured Antigravity model and reasoning effort across sessions, subagents, and swarms, failing closed before inference on any mismatch or error. All changes must preserve the repository's core invariants documented in [README.md](README.md#invariants-to-preserve-when-enhancing) and [CONTRIBUTING.md](CONTRIBUTING.md): a zero-dependency Python 3.9+ standard-library runtime guard, a single bundled default seed in `scripts/default_config.json`, fail-closed POSIX `sh` wrappers in `hooks.json`, a portable `rules/AGENTS.md` without YAML frontmatter, no repository-root `AGENTS.md`, and strict filesystem, JSON, and path-hygiene boundaries.

## Roles & Responsibilities

- **Project Owner & Lead Maintainer:** Richard Beauchamp ([@rbeauchamp](https://github.com/rbeauchamp)) holds repository administration permissions and final authority over project scope, security boundaries, breaking changes, maintainer membership, and governance updates.
- **Maintainers & Code Owners:** [@rbeauchamp](https://github.com/rbeauchamp) and [@richardzip](https://github.com/richardzip) (recorded in [`.github/CODEOWNERS`](.github/CODEOWNERS)) perform peer code review, issue triage, pull request approval, and release verification.
- **Contributors:** Anyone participating in issues, reviews, documentation, tests, or pull requests under [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Contributions are licensed under the [MIT License](LICENSE).

## Decision-Making

- **Routine fixes, documentation, and tests:** Decided through pull request peer review by a maintainer other than the author (`main` requires at least one approving review, resolved review threads, and all required CI and CodeQL checks).
- **New features, hook-contract changes, and breaking changes:** Open a GitHub Issue first to align on design and invariant impact before submitting a pull request. Decisions aim for maintainer consensus; when consensus cannot be reached, the Project Owner ([@rbeauchamp](https://github.com/rbeauchamp)) makes the final call and documents the rationale in the issue or pull request.
- **Security vulnerabilities:** Handled privately under [SECURITY.md](SECURITY.md) through GitHub's private vulnerability reporting workflow until a fix is published.

## Branch Protection & Release Authority

- **`main` branch protection:** Enforces verified signed commits (GPG or SSH), linear squash-only history, no force-pushes or deletions, at least one approving peer review with stale-review dismissal and last-push approval, resolved review threads, cross-platform CI (`ubuntu-24.04` and `macos-latest` across Python `3.9` and `3.12`), and CodeQL scanning (`actions` and `python`).
- **Release publication:** Releases follow [Semantic Versioning](https://semver.org/) and must be cut from `main` with full release version parity (see [CONTRIBUTING.md](CONTRIBUTING.md#pull-requests-reviews--releases) for the exact parity checks and release procedure). The `release-tags` ruleset protects `refs/tags/v*` against unsigned pushes, updates, and deletions, and [`.github/workflows/release.yml`](.github/workflows/release.yml) runs the automated release gates, deterministic archive packaging, and SLSA build provenance attestation before publishing a GitHub Release (see [SECURITY.md](SECURITY.md#release-verification--updates) for local verification). Only maintainers with push access may cut signed release tags.

## Maintainer Lifecycle & Governance Changes

- **Adding or removing maintainers:** New maintainers are invited by the Project Owner based on sustained, high-quality contributions and alignment with the project's security invariants. Any maintainer may step down at any time via a pull request updating this file and [`.github/CODEOWNERS`](.github/CODEOWNERS); inactive maintainers may be moved to emeritus status by the Project Owner.
- **Amending this document:** Changes to `GOVERNANCE.md` require a pull request reviewed by maintainers and approved by the Project Owner ([@rbeauchamp](https://github.com/rbeauchamp)).
