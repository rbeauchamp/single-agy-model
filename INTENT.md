# Single AGY Model Intent

`single-agy-model` strictly enforces one locally configured Antigravity model and reasoning effort across sessions, subagents, and swarms, failing closed before inference on any other model. This document defines the project's strict enforcement tradeoffs, Trusted Computing Base boundaries, and standing Radical Simplicity invariant. For a plain-English overview and one-step installation, see [README.md](README.md#overview). For the normative technical specification—hook protocols, runtime, packaging, security, and parser invariants, configuration schema, installation and management commands, and native `/swarm` worker setup—see [SPEC.md](SPEC.md).

## Strict Consequences & Auto-Bootstrap Tradeoff

Enabling this plugin intentionally blocks every model invocation that does not match your configured slug:

- **Deleting `config.json` re-seeds the initial default:** If you delete `~/.config/single-agy-model/config.json`, the next hook invocation automatically recreates it from `scripts/default_config.json` (`{"model": "gemini-4-neon", "effort": "xhigh"}`). To temporarily pause enforcement without uninstalling, run `agy plugin disable single-agy-model` instead of deleting the config file.
- **Invalid, broken, or unwritable configs still fail closed without overwriting:** An existing malformed JSON file, broken symlink, symlinked `single-agy-model` directory (when `config.json` is absent), non-regular file (directory or FIFO), oversized file (`>64 KiB`), invalid `HOME`, non-UTF-8 `XDG_CONFIG_HOME`, or read-only config directory is **never overwritten** and terminates every turn before inference.
- **Orchestrator models are blocked:** Orchestrator selections (such as `gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`, and `gemini-pro-orchestrator-argon`) resolve at runtime to separate underlying planner and executor models (for example `gemini-4-neon-high` and `gemini-4-hydrogen-*`), so they cannot satisfy a single-model lock and are terminated before inference.
- **Subagents & `/browser`:** Calls to `invoke_subagent`—including the `browser` subagent, which defaults to `Model: "flash"`—are automatically coerced to `Model: "inherit"` by the `PreToolUse` (`^invoke_subagent$`) hook so subagents run on your locked model instead of hitting a `PreInvocation` block. Any built-in or custom subagent or surface that still ignores `Model: "inherit"` and invokes another model tier is terminated before inference by `PreInvocation`. Configure custom subagents to inherit the parent model (`inherit`) and omit `model` (or pass the exact derived slug, not a display name) in `/swarm`.
- **Native `/swarm` workers:** Coordinator-initiated `swarm` calls remain gated, while hard enforcement inside worker sessions requires standalone workspace hooks because native `/swarm` workers do not load plugin bundles; see [Native `/swarm` Workers](SPEC.md#native-swarm-workers) for worker behavior and setup.
- **CLI & App default model:** Set your saved CLI model via `/model` (or pass `--model <slug>`, e.g., `agy --model gemini-4-neon-xhigh`) and select the matching model in the Antigravity App model picker so default turns match your lock.

## Trusted Computing Base & Boundaries

This plugin enforces model selection inside local Antigravity CLI, Antigravity App, and IDE sessions where it is installed and enabled:

- **Host hook dispatch & plugin loading:** Enforcement depends on the Antigravity host invoking registered lifecycle hooks and loading plugin bundles. Host runtime surfaces that do not dispatch lifecycle hooks or that omit plugin bundles—such as native `/swarm` worker conversations (see [Native `/swarm` Workers](SPEC.md#native-swarm-workers) for details and the standalone workspace hooks workaround)—lie outside what a plugin bundle alone can enforce.
- **Remote Agents:** Sessions executed via `--remote-agent` run in a remote environment and are not governed unless both the plugin and its config file exist in that remote environment.
- **External CLIs and network tools:** Antigravity lifecycle hooks govern Antigravity's own model invocations and `swarm` calls, not external binaries launched via terminal commands (such as external model CLIs or direct API `curl` requests). To also prevent the agent from invoking external model CLIs through terminal tools, add a deny permission rule such as `command(<external-cli>)` to your Antigravity **Deny** permission list in settings.
- **Local workstation control:** Anyone (or any local process) with write access to `~/.config/single-agy-model/config.json`, `~/.gemini/config/plugins/`, or `~/.gemini/config/config.json` can change the lock or disable the plugin.

## Radical Simplicity

Something is complete only when nothing left can be removed without losing required capability, clarity, or guarantees.

- **Delete before fixing, tuning, or wrapping:** Whenever a flag, knob, mode, fallback, or process causes bugs, friction, or waste (even when capacity is plentiful), check actual callers from primary sources first—if nothing needs it, delete it outright instead of patching defaults, running tuning experiments, or preserving it for hypothetical callers. Delete superseded paths in the same change; give any unavoidable SemVer compatibility bridge an explicit retirement date and measurable exit trigger.
- **Single authoritative mechanism:** Keep one authoritative owner and code path per decision, policy boundary, contract, or persisted state—no parallel control planes, overlapping mode flags, duplicate concepts, or redundant layers.
- **Deterministic boundaries over prose guesswork:** When the system already observes the state needed to pause, refuse, or advance, enforce that boundary in types, proofs, or code rather than knobs plus prose warnings.
- **Minimal justified surface area:** Every public interface, command, flag, configuration key, abstraction, and document must earn its ongoing cognitive, verification, and failure-mode cost against the simplest sound alternative (defer wrappers and extra docs until friction proves need).
- **Non-weakening boundaries:** Never code-golf or weaken guarantees: trust-boundary checks (independent review, clean-room CI, blind reading), fail-closed security/custody guards, formal proofs, and structures required by measured operational constraints are essential, not duplication. Prefer unentangled clarity over clever compression, and avoid gratuitous churn on clean working code.
