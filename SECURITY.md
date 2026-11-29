# Security Policy

Report vulnerabilities privately through GitHub's [private vulnerability reporting](https://github.com/rbeauchamp/single-agy-model/security/advisories/new), never in a public issue, pull request, commit message, or documentation update. Include the commit SHA or release tag, operating system, Python and Antigravity versions, the failing hook event or input, and the smallest reproduction.

## Scope

A reportable vulnerability in `single-agy-model` is:

- Any bypass of the configured single-model lock in `~/.config/single-agy-model/config.json` (or `${XDG_CONFIG_HOME}/single-agy-model/config.json`) across `SessionStart`, `PreInvocation`, or `PreToolUse` (`^swarm$` and `^invoke_subagent$`) that allows a non-matching model, effort, orchestrator model, or uncoerced subagent tier instead of failing closed.
- Any input, symlink, race, path-resolution, or parser defect in `scripts/model_guard.py` or `hooks.json` that overwrites or corrupts an existing config file or symlink, writes outside the resolved config directory, executes unintended shell or Python code, triggers fail-open behavior (such as a non-zero hook exit without fail-closed JSON), or causes unbounded resource exhaustion.
- Any integrity failure in the repository's CI or release publication workflows.

## Out of Scope (Trusted Computing Base)

The boundaries documented in [README.md](README.md#trusted-computing-base--boundaries) are outside this security policy unless the plugin's own contract changes:

- **Remote Agents:** Sessions executed via `--remote-agent` where the plugin and its config file are not installed in the remote environment.
- **External CLIs and network tools:** Commands invoked via terminal tools (such as external model CLIs or direct API requests) outside Antigravity lifecycle hooks; restrict those via Antigravity's Deny permission rules.
- **Local workstation compromise:** Any local user or process with write access to `~/.config/single-agy-model/config.json`, `~/.gemini/config/plugins/`, or `~/.gemini/config/config.json`.
- **Host hook dispatch:** Antigravity host runtime surfaces that do not invoke lifecycle hooks or omit plugin bundles—including native `/swarm` worker conversations on Antigravity `1.5.20`, where Antigravity omits plugin-bundled hooks while still firing standalone workspace `.agents/hooks.json` hooks (see [README.md](README.md#native-swarm-workers) for the standalone workaround)—unless triggered by a defect in this plugin's manifest, hook matchers, or guard script.

## Disclosure and Updates

Keep private report details, unpatched reproductions, and advisory drafts strictly separate from public issues, pull requests, and docs until a fix is published.

`single-agy-model` is maintained on a best-effort basis and promises no response SLA. Fixes land on `main` and ship as signed SemVer tags published to [GitHub Releases](https://github.com/rbeauchamp/single-agy-model/releases). Because `agy plugin` does not auto-update plugins installed from a GitHub URL or local path, upgrade manually after a release:

```sh
agy plugin uninstall single-agy-model && agy plugin install https://github.com/rbeauchamp/single-agy-model
```
