# Security Policy

Report vulnerabilities privately through GitHub's [private vulnerability reporting](https://github.com/rbeauchamp/single-agy-model/security/advisories/new), never in a public issue, pull request, commit message, or documentation update. Include the commit SHA or release tag, operating system, Python and Antigravity versions, the failing hook event or input, and the smallest reproduction.

## Supported Versions

| Version | Supported |
| --- | --- |
| `>= 1.2.x` / `main` | Yes |
| `< 1.2.0` | No |

Security fixes land on `main` and ship as signed Semantic Versioning tags on [GitHub Releases](https://github.com/rbeauchamp/single-agy-model/releases). Older minor releases do not receive backports; upgrade to the latest release by reinstalling the plugin.

## Scope

A reportable vulnerability in `single-agy-model` is:

- Any bypass of the configured single-model lock in `~/.config/single-agy-model/config.json` (or `${XDG_CONFIG_HOME}/single-agy-model/config.json`) across `SessionStart`, `PreInvocation`, or `PreToolUse` (`^swarm$` and `^invoke_subagent$`) that allows a non-matching model, effort, orchestrator model, or uncoerced subagent tier instead of failing closed.
- Any input, symlink, race, path-resolution, or parser defect in `scripts/model_guard.py` or `hooks.json` that overwrites or corrupts an existing config file or symlink, writes outside the resolved config directory, executes unintended shell or Python code, triggers fail-open behavior (such as a non-zero hook exit without fail-closed JSON), or causes unbounded resource exhaustion.
- Any integrity failure in the repository's CI, supply-chain, or release publication workflows.

## Out of Scope (Trusted Computing Base)

The boundaries documented in [README.md](README.md#trusted-computing-base--boundaries) are outside this security policy unless the plugin's own contract changes:

- **Remote Agents:** Sessions executed via `--remote-agent` where the plugin and its config file are not installed in the remote environment.
- **External CLIs and network tools:** Commands invoked via terminal tools (such as external model CLIs or direct API requests) outside Antigravity lifecycle hooks; restrict those via Antigravity's Deny permission rules.
- **Local workstation compromise:** Any local user or process with write access to `~/.config/single-agy-model/config.json`, `~/.gemini/config/plugins/`, or `~/.gemini/config/config.json`.
- **Host hook dispatch:** Antigravity host runtime surfaces that do not invoke lifecycle hooks or omit plugin bundles—including native `/swarm` worker conversations on Antigravity `1.5.20`, where Antigravity omits plugin-bundled hooks while still firing standalone workspace `.agents/hooks.json` hooks (see [README.md](README.md#native-swarm-workers) for the standalone workaround)—unless triggered by a defect in this plugin's manifest, hook matchers, or guard script.

## Response, Coordinated Disclosure & Safe Harbor

- **Non-binding response and disclosure targets:** `single-agy-model` is maintained on a best-effort basis with no contractual SLA. As non-binding targets, maintainers aim to acknowledge private vulnerability reports within 7 days and coordinate public disclosure once a fix is released (or after 90 days from report receipt).
- **Confidentiality until release:** Keep private report details, unpatched reproductions, and advisory drafts strictly separate from public issues, pull requests, and docs until a fix is published.
- **Good-faith research (Safe Harbor):** Good-faith security research conducted against your own isolated local Antigravity installation—without targeting third-party accounts, infrastructure, or data—and reported privately under this policy is welcome.

## AI-Generated Reports & Quality Bar

Every vulnerability report must include a minimal, reproducible proof of concept demonstrating a concrete violation of an in-scope boundary above. Unverified automated scanner dumps, speculative AI-generated advisories, and reports targeting documented out-of-scope Trusted Computing Base boundaries will be closed without engagement.

## Release Verification & Updates

Releases are published from signed annotated Git tags alongside a deterministic distributable plugin archive (`single-agy-model-vX.Y.Z.tar.gz`), `SHA256SUMS.txt`, and a GitHub SLSA build provenance attestation. To verify a release locally:

```sh
# Verify the signed annotated Git tag in a clone
git tag -v vX.Y.Z

# Verify the downloaded release archive checksum (Linux: sha256sum; macOS: shasum -a 256)
sha256sum -c SHA256SUMS.txt

# Verify the GitHub SLSA build provenance attestation via GitHub CLI
gh attestation verify single-agy-model-vX.Y.Z.tar.gz --repo rbeauchamp/single-agy-model
```

Because `agy plugin` does not auto-update plugins installed from a GitHub URL or local path, upgrade manually after a security release:

```sh
agy plugin uninstall single-agy-model && agy plugin install https://github.com/rbeauchamp/single-agy-model
```
