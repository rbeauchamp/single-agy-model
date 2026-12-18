# Single AGY Model Policy

The `single-agy-model` plugin is active in this environment and enforces a fail-closed single-model policy via `SessionStart`, `PreInvocation`, and `PreToolUse` (`^swarm$` and `^invoke_subagent$`) hooks. Only the exact model and effort configured in `~/.config/single-agy-model/config.json` (or `${XDG_CONFIG_HOME}/single-agy-model/config.json` when `XDG_CONFIG_HOME` is an absolute path) is permitted.

On first run, if the local config file does not exist yet, the plugin automatically and atomically bootstraps it from its bundled default seed without overwriting any existing file or symlink. Future edits to `~/.config/single-agy-model/config.json` take effect immediately on the next turn.

Follow these rules to avoid hook-blocked turns and failed delegations:

- **Swarm workers (`swarm`):** When calling `swarm` with `action: "add"` or `action: "model"`, omit `model` (to inherit the coordinator's model) or pass the exact configured model slug. Do not pass display names or other models/efforts. Because native `/swarm` workers do not load plugin bundles, coordinators must explicitly instruct every worker in its brief never to call `swarm` with `action: "model"` to switch models (even on host `[quota]` warnings); for hard worker-side enforcement, see `SPEC.md#native-swarm-workers`.
- **Subagents (`invoke_subagent` / `define_subagent`):** Always pass `Model: "inherit"` when invoking any subagent—including the `browser` subagent, overriding its built-in default instruction to pass `Model: "flash"`. Do not request alternate model tiers (`flash`, `flash_lite`, `pro`) or effort levels; `PreToolUse` (`^invoke_subagent$`) coerces omitted or alternate-tier `Model` values to `"inherit"` and fails closed on invalid inputs.
- **Blocked workflows:** Built-in features or surfaces that force a different model tier internally (such as Orchestrator models, or any subagent/feature that ignores `Model: "inherit"`) are terminated before inference by the `PreInvocation` guard. Do not retry them expecting a different outcome.
- **Invalid or unbootstrappable configuration:** Existing malformed configs, broken symlinks, non-regular files, or unwritable config directories are never overwritten and fail closed until the user fixes them.
