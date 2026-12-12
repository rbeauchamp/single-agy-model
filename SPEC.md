# Single AGY Model Specification

This specification is the technical single source of truth for `single-agy-model`: hook protocols, security and parser invariants, configuration schema, secondary installation and management commands, strict enforcement tradeoffs, Trusted Computing Base boundaries, and native `/swarm` worker setup. For a plain-English overview and one-step installation, see [README.md](README.md#overview).

## How It Works

The plugin ships fail-closed lifecycle hooks in [`hooks.json`](hooks.json) backed by a zero-dependency Python 3.9+ standard-library guard at [`scripts/model_guard.py`](scripts/model_guard.py), a single bundled seed file at [`scripts/default_config.json`](scripts/default_config.json), and an always-on agent rule at [`rules/AGENTS.md`](rules/AGENTS.md):

- **Single local SSOT config with transparent first-run bootstrap:** Resolved per the XDG Base Directory Specification (`${XDG_CONFIG_HOME}/single-agy-model/config.json` when `XDG_CONFIG_HOME` is a non-empty, NUL-free, valid UTF-8 absolute path; non-UTF-8 values fail closed; otherwise `~/.config/single-agy-model/config.json`). Shared identically by Antigravity App and `agy` CLI. When absent (checked via `os.lstat` without following symlinks), the guard validates `scripts/default_config.json` through the exact same strict config parser, creates the parent directory (`0700`, refusing to bootstrap into a symlinked `single-agy-model` directory), writes a unique sibling temporary file (`O_CREAT | O_EXCL | O_NOFOLLOW`, mode `0600`), and publishes it atomically without overwriting via `os.link`.
- **`SessionStart` hook:** Bootstraps and validates `~/.config/single-agy-model/config.json` immediately when a new session opens, emitting `{}` (exit `0`, zero injected clutter) on success or an `errorMessage` step if bootstrap or validation fails.
- **`PreInvocation` hook:** Runs the same auto-bootstrap-then-load path (covering resumed conversations or sessions where `SessionStart` did not fire), derives the allowed model slug (`<model>-<effort>` when `effort` is a string, or `<model>` when `effort` is `null`), and requires an exact byte-for-byte match `modelName == allowed_slug`. Every other model, effort level, orchestrator model, subagent tier, or malformed input terminates execution **before inference** (`total_tokens == 0`, non-zero CLI exit code) by returning exit code `0` with `{"injectSteps":[{"errorMessage":{"userMessage":"..."}}],"terminationBehavior":"terminate"}`.
- **`PreToolUse` hook (matcher `^swarm$`):** Runs the same auto-bootstrap-then-load path first, verifies `toolCall.name == "swarm"`, and allows (`{"decision":"allow"}`) only when `toolCall.args.model` is omitted/`null`, `""` (inherits the coordinator's model), or strictly equal to the derived `allowed_slug`. Display names, whitespace-only strings, non-strings, wrong casing, non-canonical `model` argument keys (such as `Model`), unexpected tools, and all other models are denied with `{"decision":"deny","reason":"..."}`.
- **`PreToolUse` hook (matcher `^invoke_subagent$`):** Runs the same auto-bootstrap-then-load path first, verifies `toolCall.name == "invoke_subagent"`, and ensures subagents—including the built-in `browser` subagent, whose default prompt passes `Model: "flash"`—inherit the locked parent model. Calls already passing `Model: "inherit"` return `{"decision":"allow"}`; calls omitting `Model` or passing an alternate tier (`"flash"`, `"flash_lite"`, `"pro"`) are transparently coerced via `{"decision":"allow","overwrite":{"Model":"inherit"}}` (handling single-call top-level `Model` args, batched `Subagents` arrays, and empty-`Subagents` or mixed payloads). Non-string, wrong-cased, or unrecognized `Model` values, non-canonical `Model` or `Subagents` argument keys, malformed payloads, and invalid configs fail closed with `{"decision":"deny","reason":"..."}`.
- **Fail-closed shell wrapper:** Each hook prefers `/usr/bin/python3 -I` (compatible with minimal macOS Dock `PATH`) with fallback to `python3 -I`, wrapped with `|| printf '%s\n' '<fail-closed JSON>'` so interpreter crashes or missing binaries still fail closed with exit code `0`.

### Security & Parser Invariants

`scripts/model_guard.py` enforces the following filesystem, parser, and protocol boundaries fail-closed:

- **Path and filesystem safety:** Validates absolute, NUL-free, strict UTF-8 (unpaired UTF-16 surrogate-free) `HOME` and `XDG_CONFIG_HOME` values (failing closed on non-UTF-8 `surrogateescape` paths and sanitizing surrogates and control characters in interpolated error paths); checks absence with `os.lstat` without overwriting existing files or symlinks; creates directories and seeds atomically via `O_DIRECTORY | O_NOFOLLOW`, `O_CREAT | O_EXCL` (`0o600`), and `os.link`; and reads configs via `O_NONBLOCK` + `fstat` regular-file verification (`<= 64 KiB`).
- **Bounded, strict RFC 8259 JSON parsing & serialization:** Uses bounded chunked `stdin` reads, enforces `MAX_JSON_NUMBER_CHARS` against Python 3.9 quadratic integer parsing (CVE-2020-10735), rejects non-finite JSON numbers (`math.isfinite`), iteratively rejects unpaired UTF-16 surrogates (`U+D800`..`U+DFFF`) across nested parsed JSON keys/values and serialized hook responses (with response-serialization violations exiting non-zero before writing `stdout` so the POSIX shell fallback fails closed), serializes hook responses strictly (`allow_nan=False`), rejects duplicate JSON keys, and enforces closed schema validation.
- **Canonical tool-argument matching & decisions:** Rejects non-canonical case variants of `model` in `swarm` and `Model` or `Subagents` in `invoke_subagent` (top-level and batched items), and emits `"decision": "allow"` (never `"auto_approve"`).

## Configuration Schema

The active lock lives at the resolved config path above (`${XDG_CONFIG_HOME}/single-agy-model/config.json` or `~/.config/single-agy-model/config.json`), seeded on first run from [`scripts/default_config.json`](scripts/default_config.json):

- `model` (required): lowercase slug matching `^[a-z0-9][a-z0-9._-]*$` (for example `"gemini-4-neon"`).
- `effort` (required): lowercase slug matching `^[a-z0-9][a-z0-9_-]*$` (for example `"xhigh"` or `"high"`), **or** `null` for fixed-effort models without an effort suffix.
- Double-effort typos (such as `"model": "gemini-4-neon-xhigh"` paired with `"effort": "xhigh"`), unknown extra keys, and duplicate JSON keys are rejected fail-closed without overwriting your file.

## Installation & Management

### Validate before installing

```sh
agy plugin validate --strict https://github.com/rbeauchamp/single-agy-model
```

### Install globally or from a local checkout

Global installation (`agy plugin install https://github.com/rbeauchamp/single-agy-model`; see [README.md](README.md#quick-install-1-step)) performs a one-time shallow clone into `~/.gemini/config/plugins/single-agy-model/` and syncs the installed copy across Antigravity CLI, Antigravity App, and IDE extensions. Because GitHub URL and local installs do not auto-update on new releases, re-run the manual update command below whenever you want to pull a newer version.

To install from a local checkout (or a private fork with HTTPS Git auth such as `gh auth setup-git`), clone the repository and install from the directory (or run `/plugin install <local-path>` inside an interactive `agy` session):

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

## Strict Consequences & Auto-Bootstrap Tradeoff

Enabling this plugin intentionally blocks every model invocation that does not match your configured slug:

- **Deleting `config.json` re-seeds the initial default:** If you delete `~/.config/single-agy-model/config.json`, the next hook invocation automatically recreates it from `scripts/default_config.json` (`{"model": "gemini-4-neon", "effort": "xhigh"}`). To temporarily pause enforcement without uninstalling, run `agy plugin disable single-agy-model` instead of deleting the config file.
- **Invalid, broken, or unwritable configs still fail closed without overwriting:** An existing malformed JSON file, broken symlink, symlinked `single-agy-model` directory (when `config.json` is absent), non-regular file (directory or FIFO), oversized file (`>64 KiB`), invalid `HOME`, non-UTF-8 `XDG_CONFIG_HOME`, or read-only config directory is **never overwritten** and terminates every turn before inference.
- **Orchestrator models are blocked:** Orchestrator selections (such as `gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`, and `gemini-pro-orchestrator-argon`) resolve at runtime to separate underlying planner and executor models (for example `gemini-4-neon-high` and `gemini-4-hydrogen-*`), so they cannot satisfy a single-model lock and are terminated before inference.
- **Subagents & `/browser`:** Calls to `invoke_subagent`—including the `browser` subagent, which defaults to `Model: "flash"`—are automatically coerced to `Model: "inherit"` by the `PreToolUse` (`^invoke_subagent$`) hook so subagents run on your locked model instead of hitting a `PreInvocation` block. Any built-in or custom subagent or surface that still ignores `Model: "inherit"` and invokes another model tier is terminated before inference by `PreInvocation`. Configure custom subagents to inherit the parent model (`inherit`) and omit `model` (or pass the exact derived slug, not a display name) in `/swarm`.
- **Native `/swarm` workers:** On Antigravity `1.5.20`, native `/swarm` worker conversations do not load plugin bundles (neither plugin hooks nor `rules/AGENTS.md`), even though coordinator `PreToolUse` (`^swarm$`) still gates coordinator-initiated `swarm{action:"add"}` and `swarm{action:"model"}` calls. Standalone workspace `.agents/hooks.json` hooks **do** fire and enforce inside `/swarm` workers; see [Native `/swarm` Workers](#native-swarm-workers) below if you use `/swarm`.
- **CLI & App default model:** Set your saved CLI model via `/model` (or pass `--model <slug>`, e.g., `agy --model gemini-4-neon-xhigh`) and select the matching model in the Antigravity App model picker so default turns match your lock.

## Trusted Computing Base & Boundaries

This plugin enforces model selection inside local Antigravity CLI, Antigravity App, and IDE sessions where it is installed and enabled:

- **Native `/swarm` worker plugin omission (Antigravity host boundary):** Verified on Antigravity `1.5.20`, native `/swarm` worker conversations omit plugin bundles (both global `~/.gemini/config/plugins/*` and workspace `.agents/plugins/*`—zero plugin hooks, rules, or skills load in workers), whereas `invoke_subagent` subagents and top-level/coordinator sessions do load plugin hooks. Standalone workspace `.agents/hooks.json` hooks **do** fire and enforce inside `/swarm` workers; configure the workaround in [Native `/swarm` Workers](#native-swarm-workers) when hard worker-side enforcement is required.
- **Remote Agents:** Sessions executed via `--remote-agent` run in a remote environment and are not governed unless both the plugin and its config file exist in that remote environment.
- **External CLIs and network tools:** Antigravity lifecycle hooks govern Antigravity's own model invocations and `swarm` calls, not external binaries launched via terminal commands (such as `claude`, `codex`, or direct API `curl` requests). To also prevent the agent from invoking external model CLIs through terminal tools, add a deny permission rule such as `command(claude)` to your Antigravity **Deny** permission list in settings.
- **Local workstation control:** Anyone (or any local process) with write access to `~/.config/single-agy-model/config.json`, `~/.gemini/config/plugins/`, or `~/.gemini/config/config.json` can change the lock or disable the plugin.

### Native `/swarm` Workers

Because Antigravity (`1.5.20`) omits plugin bundles inside native `/swarm` worker conversations, a worker that receives a host `[quota]` prompt and calls `swarm{action:"model"}` will bypass plugin-bundled hooks unless standalone workspace hooks are configured.

Standalone workspace `.agents/hooks.json` hooks **do** load, fire, and enforce `SessionStart`, `PreInvocation`, and `PreToolUse` (`^swarm$` and `^invoke_subagent$`) inside native `/swarm` workers with the exact same hook payload schema as top-level sessions. (Antigravity also documents global standalone `~/.gemini/config/hooks.json`, though only workspace `.agents/hooks.json` has been empirically verified inside native `/swarm` workers.)

> [!NOTE]
> **Worker `PreInvocation` retry behavior:** When `PreInvocation` returns `"terminationBehavior": "terminate"` inside a native `/swarm` worker, Antigravity blocks inference with zero tokens and zero model calls, but the swarm runner continues retrying `PreInvocation` while the worker remains active. Keeping `PreToolUse` (`^swarm$`) enabled alongside `PreInvocation` cleanly denies worker-initiated `swarm{action:"model"}` calls before a worker can switch models, while `PreInvocation` remains the zero-token backstop.

To enforce `single-agy-model` inside native `/swarm` workers for a workspace when the plugin is installed globally, merge the `"single-agy-model-guard"` entry below into `<workspace>/.agents/hooks.json`:

```json
{
  "single-agy-model-guard": {
    "enabled": true,
    "SessionStart": [
      {
        "type": "command",
        "command": "case \"${HOME:-}\" in /*) if [ -x /usr/bin/python3 ]; then p=/usr/bin/python3; else p=python3; fi; \"$p\" -I \"$HOME/.gemini/config/plugins/single-agy-model/scripts/model_guard.py\" session-start ;; *) false ;; esac || printf '%s\\n' '{\"injectSteps\":[{\"errorMessage\":{\"userMessage\":\"Blocked by single-agy-model: guard script failed to execute; failing closed.\"}}]}'",
        "timeout": 10
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": "case \"${HOME:-}\" in /*) if [ -x /usr/bin/python3 ]; then p=/usr/bin/python3; else p=python3; fi; \"$p\" -I \"$HOME/.gemini/config/plugins/single-agy-model/scripts/model_guard.py\" pre-invocation ;; *) false ;; esac || printf '%s\\n' '{\"injectSteps\":[{\"errorMessage\":{\"userMessage\":\"Blocked by single-agy-model: guard script failed to execute; failing closed.\"}}],\"terminationBehavior\":\"terminate\"}'",
        "timeout": 10
      }
    ],
    "PreToolUse": [
      {
        "matcher": "^swarm$",
        "hooks": [
          {
            "type": "command",
            "command": "case \"${HOME:-}\" in /*) if [ -x /usr/bin/python3 ]; then p=/usr/bin/python3; else p=python3; fi; \"$p\" -I \"$HOME/.gemini/config/plugins/single-agy-model/scripts/model_guard.py\" pre-tool-use-swarm ;; *) false ;; esac || printf '%s\\n' '{\"decision\":\"deny\",\"reason\":\"Blocked by single-agy-model: guard script failed to execute; failing closed.\"}'",
            "timeout": 10
          }
        ]
      },
      {
        "matcher": "^invoke_subagent$",
        "hooks": [
          {
            "type": "command",
            "command": "case \"${HOME:-}\" in /*) if [ -x /usr/bin/python3 ]; then p=/usr/bin/python3; else p=python3; fi; \"$p\" -I \"$HOME/.gemini/config/plugins/single-agy-model/scripts/model_guard.py\" pre-tool-use-invoke-subagent ;; *) false ;; esac || printf '%s\\n' '{\"decision\":\"deny\",\"reason\":\"Blocked by single-agy-model: guard script failed to execute; failing closed.\"}'",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

If the plugin is installed in the workspace at `<workspace>/.agents/plugins/single-agy-model/` instead of globally, invoke `./plugins/single-agy-model/scripts/model_guard.py` directly (hooks in `.agents/hooks.json` run with `.agents/` as their working directory). Because Antigravity also omits `rules/AGENTS.md` inside `/swarm` workers, coordinators should still state the single-model rule explicitly in worker briefs.
