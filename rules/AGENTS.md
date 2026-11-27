# Single AGY Model Policy

The `single-agy-model` plugin is active in this environment and enforces a fail-closed single-model policy via `SessionStart`, `PreInvocation`, and `PreToolUse` (`^swarm$`) hooks. Only the exact model and effort configured in `~/.config/single-agy-model/config.json` (or `${XDG_CONFIG_HOME}/single-agy-model/config.json` when `XDG_CONFIG_HOME` is an absolute path) is permitted.

On first run, if the local config file does not exist yet, the plugin automatically and atomically bootstraps it from its bundled default seed without overwriting any existing file or symlink. Future edits to `~/.config/single-agy-model/config.json` take effect immediately on the next turn.

Follow these rules to avoid hook-blocked turns and failed delegations:

- **Swarm workers (`swarm`):** When calling `swarm` with `action: "add"` or `action: "model"`, omit `model` (to inherit the coordinator's model) or pass the exact configured model slug. Do not pass display names or other models/efforts.
- **Subagents (`invoke_subagent` / `define_subagent`):** Inherit the parent model (`inherit`) whenever configurable. Do not request alternate model tiers or effort levels.
- **Blocked workflows:** Built-in features or subagents that force a different model tier (such as `/browser` or Orchestrator models) are terminated before inference by the `PreInvocation` guard. Do not retry them expecting a different outcome.
- **Invalid or unbootstrappable configuration:** Existing malformed configs, broken symlinks, non-regular files, or unwritable config directories are never overwritten and fail closed until the user fixes them.
