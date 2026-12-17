# Support

Thank you for using `single-agy-model`. This guide explains where to look for answers, how to ask for help, and what is in scope for this repository.

## 1. Check Existing Documentation First

Most installation, configuration, and enforcement questions are answered directly in [README.md](README.md), [INTENT.md](INTENT.md), and [SPEC.md](SPEC.md):

- **Installation, validation, and manual updates:** See [Quick Install](README.md#quick-install-1-step) and [Installation & Management](SPEC.md#installation--management). Remember that Antigravity does not auto-update GitHub URL or local plugin installs; reinstall manually to pull a newer release.
- **Changing your locked model or effort:** See [Usage](README.md#usage) and [Configuration Schema](SPEC.md#configuration-schema). Edits to `~/.config/single-agy-model/config.json` (or `${XDG_CONFIG_HOME}/single-agy-model/config.json`) take effect immediately on the next turn.
- **Unexpected blocks, subagents, or Orchestrator models:** See [Strict Consequences & Auto-Bootstrap Tradeoff](INTENT.md#strict-consequences--auto-bootstrap-tradeoff).
- **Native `/swarm` worker enforcement:** See [Native `/swarm` Workers](SPEC.md#native-swarm-workers) for the verified standalone workspace `.agents/hooks.json` workaround.
- **Trusted Computing Base boundaries:** See [Trusted Computing Base & Boundaries](INTENT.md#trusted-computing-base--boundaries) for what this plugin can and cannot enforce.

## 2. Search and Open a GitHub Issue

GitHub Discussions is intentionally disabled for this repository. If the documentation does not resolve your question:

- Search existing [GitHub Issues](https://github.com/rbeauchamp/single-agy-model/issues) (open and closed) to see whether your question or bug has already been answered.
- Open a new issue using the structured templates on the [New Issue](https://github.com/rbeauchamp/single-agy-model/issues/new/choose) page: choose **Question / Support** for usage help, **Bug Report** for reproducible plugin defects, or **Feature Request** for enhancements.
- Always redact private paths, secrets, tokens, and proprietary prompts before posting logs or configuration snippets in public issues.

## 3. Security Vulnerabilities

Never report unpatched security vulnerabilities or model-lock bypasses in a public issue, pull request, or comment. Follow [SECURITY.md](SECURITY.md) and submit a private report via [GitHub's private vulnerability reporting](https://github.com/rbeauchamp/single-agy-model/security/advisories/new).

## 4. Upstream Antigravity Boundaries

Bugs in Antigravity CLI (`agy`), Antigravity App, IDE extensions, or host hook dispatch (such as upstream runtime surfaces that omit plugin bundles) belong with Antigravity's upstream support and feedback channels rather than `single-agy-model`.

## 5. Response Expectations

`single-agy-model` is maintained on a best-effort basis with non-binding triage expectations and no contractual response SLA. Maintainers review issues and pull requests as time permits; clear, minimal reproductions and exact version details (`single-agy-model`, `agy --version`, OS, and Python version) help issues get triaged faster.
