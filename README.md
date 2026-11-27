# Single AGY Model

An Antigravity plugin that strictly enforces **one locally configured model and reasoning effort** across Antigravity CLI (`agy`), Antigravity App, and IDE sessions. Model and effort selection lives in a single local SSOT config file (`~/.config/single-agy-model/config.json`), so switching your locked model takes effect immediately on the next turn without releasing, reinstalling, or restarting anything.

## How It Works

The plugin ships fail-closed lifecycle hooks in [`hooks.json`](hooks.json) backed by a zero-dependency Python 3.9+ standard-library guard at [`scripts/model_guard.py`](scripts/model_guard.py), plus an always-on agent rule at [`rules/AGENTS.md`](rules/AGENTS.md):

- **Single local SSOT config:** Resolved per the XDG Base Directory Specification (`${XDG_CONFIG_HOME}/single-agy-model/config.json` when `XDG_CONFIG_HOME` is a non-empty absolute path, otherwise `~/.config/single-agy-model/config.json`). Shared identically by Antigravity App and `agy` CLI and preserved across plugin reinstalls and upgrades.
- **Zero hardcoded defaults:** No default model or effort is compiled into runtime code. If the config file is missing, unreadable, non-regular (such as a directory or FIFO), oversized (`>64 KiB`), or violates the closed JSON schema, both hooks fail closed before inference with an actionable setup message showing the resolved path and required JSON format.
- **`PreInvocation` hook:** Reads the config fresh on every turn, derives the allowed model slug (`<model>-<effort>` when `effort` is a string, or `<model>` when `effort` is `null`), and requires an exact byte-for-byte match `modelName == allowed_slug`. Every other model, effort level, orchestrator model, subagent tier, or malformed input terminates execution **before inference** (`total_tokens == 0`, non-zero CLI exit code) by returning exit code `0` with `{"injectSteps":[{"errorMessage":{"userMessage":"..."}}],"terminationBehavior":"terminate"}`.
- **`PreToolUse` hook (matcher `^swarm$`):** Loads and validates the local config first, verifies `toolCall.name == "swarm"`, and allows (`{"decision":"allow"}`) only when `toolCall.args.model` is omitted/`null`, `""` (inherits the coordinator's model), or strictly equal to the derived `allowed_slug`. Display names, whitespace-only strings, non-strings, wrong casing, unexpected tools, and all other models are denied with `{"decision":"deny","reason":"..."}`.
- **Fail-closed shell wrapper:** Each hook prefers `/usr/bin/python3 -I` (compatible with minimal macOS Dock `PATH`) with fallback to `python3 -I` and `/opt/homebrew/bin/python3 -I`, wrapped with `|| printf '%s\n' '<fail-closed JSON>'` so interpreter crashes or missing binaries still fail closed with exit code `0`.

## Quick Setup (1 Step)

Create `~/.config/single-agy-model/config.json` with your desired base model slug and reasoning effort (example locking to `gemini-4-neon-xhigh`):

```sh
mkdir -p ~/.config/single-agy-model
cat <<'EOF' > ~/.config/single-agy-model/config.json
{
  "model": "gemini-4-neon",
  "effort": "xhigh"
}
EOF
```

Schema rules:

- `model` (required): lowercase slug matching `^[a-z0-9][a-z0-9._-]*$` (for example `"gemini-4-neon"`).
- `effort` (required): lowercase slug matching `^[a-z0-9][a-z0-9_-]*$` (for example `"xhigh"` or `"high"`), **or** `null` for fixed-effort models without an effort suffix.
- Double-effort typos (such as `"model": "gemini-4-neon-xhigh"` paired with `"effort": "xhigh"`), unknown extra keys, and duplicate JSON keys are rejected fail-closed.
- **Live updates:** Edit `~/.config/single-agy-model/config.json` at any time (for example changing `"effort"` from `"xhigh"` to `"high"`, or updating `"model"` when a new model launches). The updated lock takes effect immediately on the very next turn across both Antigravity App and `agy` CLI—no plugin release, reinstall, or restart required.

## Installation & Management

### Validate before installing

```sh
agy plugin validate --strict https://github.com/rbeauchamp/single-agy-model
```

### Install globally

```sh
agy plugin install https://github.com/rbeauchamp/single-agy-model
agy plugin list --json
```

Installing globally stages the plugin into `~/.gemini/config/plugins/single-agy-model/` and syncs it across Antigravity CLI, Antigravity App, and IDE extensions. For private GitHub repositories, ensure HTTPS Git authentication is configured (for example via `gh auth setup-git`), or clone locally and install from the checkout (or run `/plugin install <local-path>` inside an interactive `agy` session):

```sh
gh repo clone rbeauchamp/single-agy-model
agy plugin validate --strict ./single-agy-model
agy plugin install ./single-agy-model
```

### Install for a single workspace

Place the plugin directory at `<workspace>/.agents/plugins/single-agy-model/` (or reference it via `<workspace>/.agents/plugins.json`) to enforce the policy only within that project.

### Enable, disable, update, and uninstall

```sh
# Inspect installed plugins
agy plugin list
agy plugin list --json

# Temporarily disable or re-enable without uninstalling
agy plugin disable single-agy-model
agy plugin enable single-agy-model

# Update to the latest version (agy plugin does not have an update subcommand)
agy plugin uninstall single-agy-model && agy plugin install https://github.com/rbeauchamp/single-agy-model

# Uninstall completely
agy plugin uninstall single-agy-model
```

Your `~/.config/single-agy-model/config.json` lives outside the plugin directory and is preserved across uninstalls and updates. If you installed manually by copying into `~/.gemini/config/plugins/single-agy-model/`, remove the old directory before copying a newer version so obsolete files do not linger. You can also toggle or uninstall the plugin in the Antigravity App under **Customizations > Installed**.

## Strict Consequences

Enabling this plugin intentionally blocks every model invocation that does not match your configured slug:

- **Missing or invalid config blocks everything:** Until `~/.config/single-agy-model/config.json` exists and passes strict validation, every turn fails closed before inference.
- **Orchestrator models are blocked:** Orchestrator slugs (such as `gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`, and `gemini-pro-orchestrator-argon`) are terminated before inference unless explicitly configured as your sole model.
- **Non-matching subagents are blocked:** Built-in or custom subagents pinned to `flash`, `flash_lite`, `pro`, or other models—including `/browser` when it delegates to a separate model tier—are terminated before inference. Configure custom subagents to inherit the parent model (`inherit`) and omit `model` (or pass the exact derived slug, not a display name) in `/swarm`.
- **CLI default model:** Ensure your default model (or `--model` flag) matches your configured slug (for example `agy --model gemini-4-neon-xhigh`) so interactive and print-mode (`agy -p`) turns are not immediately blocked.

## Trusted Computing Base & Boundaries

This plugin enforces model selection inside local Antigravity CLI, Antigravity App, and IDE sessions where it is installed and enabled:

- **Remote Agents:** Sessions executed via `--remote-agent` run in a remote environment and are not governed unless both the plugin and its config file exist in that remote environment.
- **External CLIs and network tools:** Antigravity lifecycle hooks govern Antigravity's own model invocations and `swarm` calls, not external binaries launched via terminal commands (such as `claude`, `codex`, or direct API `curl` requests). To also prevent the agent from invoking external model CLIs through terminal tools, add a deny permission rule such as `command(claude)` to your Antigravity **Deny** permission list in settings.
- **Local workstation control:** Anyone (or any local process) with write access to `~/.config/single-agy-model/config.json`, `~/.gemini/config/plugins/`, or `~/.gemini/config/config.json` can change the lock or disable the plugin.

## Development & Verification

Runtime execution requires only Python 3.9+ standard library modules. Development verification uses `ruff`, `mypy`, `basedpyright`, `pytest`, `shellcheck`, and `agy`:

```sh
# Static checks, strict typing, unit tests, POSIX sh contract tests, and plugin validation
make check

# Isolated live Antigravity CLI E2E verification (uses temporary workspace + XDG_CONFIG_HOME; never modifies ~/.config or ~/.gemini)
make test-e2e
```

## License

MIT — see [LICENSE](LICENSE).
