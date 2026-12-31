# Single AGY Model

[![CI](https://github.com/rbeauchamp/single-agy-model/actions/workflows/ci.yml/badge.svg)](https://github.com/rbeauchamp/single-agy-model/actions/workflows/ci.yml) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/rbeauchamp/single-agy-model/badge)](https://scorecard.dev/viewer/?uri=github.com/rbeauchamp/single-agy-model) [![Latest Release](https://img.shields.io/badge/release-v1.2.2-blue)](https://github.com/rbeauchamp/single-agy-model/releases/latest) [![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](CONTRIBUTING.md#core-plugin--security-invariants) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

An Antigravity plugin that stops your sessions, helper agents, and swarm delegations from silently falling back to a weaker model, lower reasoning effort, or mixed planner model across the desktop app, editor, and terminal. Install it in one command and go—it locks every turn to one locally chosen model before a single token is spent, creates its own settings file on the first run, and picks up edits on the next turn.

## Overview

Once installed, the plugin checks every local Antigravity session against one small local configuration file. Turns that match your chosen model and reasoning effort run normally with zero extra noise; anything else stops immediately before inference begins (see [INTENT.md](INTENT.md) for enforcement tradeoffs and trust boundaries, and [SPEC.md](SPEC.md) for hook protocols and configuration rules):

- **Blocks mismatches before inference:** Stops wrong models, lower reasoning efforts, and mixed orchestrator models before any tokens are used, and refuses to guess if your configuration file is damaged.
- **Keeps helper agents aligned:** Automatically steers built-in helpers—including the browser helper—to inherit your chosen model instead of falling back to a smaller tier, and stops delegations from picking another model.
- **Live model switching:** Edit one local configuration file whenever you want to change models or reasoning effort; the change takes effect on the very next turn with no reinstall or restart.

## Quick Install (1 Step)

```sh
agy plugin install https://github.com/rbeauchamp/single-agy-model
```

That's it. On the first session start or turn, the plugin atomically creates `~/.config/single-agy-model/config.json` (mode `0600`) seeded with `{"model": "gemini-4-neon", "effort": "xhigh"}` without ever overwriting an existing file; your config survives plugin updates and uninstalls.

### Updating

Antigravity does not auto-update plugins installed from a GitHub URL. To upgrade to a newer release, reinstall manually:

```sh
agy plugin uninstall single-agy-model && agy plugin install https://github.com/rbeauchamp/single-agy-model
```

## Usage

- **Automatic first-run setup:** After installation, the plugin bootstraps `~/.config/single-agy-model/config.json` automatically on the first session or turn. Align your saved CLI model via `/model` (or select the matching model in the Antigravity App picker) so turns match your lock.
- **Switch models live:** List available slugs with `agy models` and edit `~/.config/single-agy-model/config.json`—changes apply immediately on the next turn across App and CLI:

```sh
agy models
cat <<'EOF' > ~/.config/single-agy-model/config.json
{
  "model": "gemini-4-neon",
  "effort": "high"
}
EOF
```

- **Pause without uninstalling:** Run `agy plugin disable single-agy-model` to pause enforcement temporarily (deleting `config.json` re-seeds the default on the next turn; see [INTENT.md](INTENT.md#strict-consequences--auto-bootstrap-tradeoff)).

## Learn More & License

- Project intent, strict enforcement tradeoffs, Trusted Computing Base boundaries, and Radical Simplicity: [INTENT.md](INTENT.md)
- Full technical specification, hook protocol, runtime, packaging, security, and parser invariants, schema rules, management commands, and native `/swarm` worker setup: [SPEC.md](SPEC.md)
- Contributing, repository layout, local verification, releases, and documentation ownership: [CONTRIBUTING.md](CONTRIBUTING.md)
- Support & troubleshooting: [SUPPORT.md](SUPPORT.md) · Release history: [CHANGELOG.md](CHANGELOG.md)
- Security, governance & conduct: [SECURITY.md](SECURITY.md) · [GOVERNANCE.md](GOVERNANCE.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- Licensed under the [MIT License](LICENSE).
