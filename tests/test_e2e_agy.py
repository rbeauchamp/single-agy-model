# Copyright (c) 2026 Richard Beauchamp
"""Isolated live Antigravity CLI (agy) E2E tests for single-agy-model.

Opt-in via ``AGY_E2E=1``. Stages ONLY the distributable plugin payload inside a
temporary workspace ``<tmp>/workspace/.agents/plugins/single-agy-model/`` and
points ``XDG_CONFIG_HOME`` to ``<tmp>/xdg`` so neither ``~/.config`` nor
``~/.gemini`` is ever touched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parent.parent
DISTRIBUTABLE_FILES = ("plugin.json", "hooks.json", "README.md", "INTENT.md", "SPEC.md", "LICENSE")
DISTRIBUTABLE_DIRS = ("assets", "rules", "scripts")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("AGY_E2E") != "1",
        reason="Set AGY_E2E=1 to run live isolated agy E2E tests.",
    ),
]


@dataclass(frozen=True)
class IsolatedEnv:
    """Temporary workspace and XDG_CONFIG_HOME root for isolated E2E tests."""

    workspace: Path
    xdg_home: Path
    staged_plugin: Path

    @property
    def config_path(self) -> Path:
        """Return the resolved SSOT config path inside the temp XDG_CONFIG_HOME."""
        return self.xdg_home / "single-agy-model" / "config.json"


def _resolve_agy_binary() -> str:
    """Resolve the absolute path to the ``agy`` CLI binary."""
    agy_path = shutil.which("agy")
    assert agy_path is not None, "agy binary must be on PATH to run E2E tests."
    return agy_path


def _as_str_dict(value: object) -> dict[str, object]:
    """Assert that value is a JSON object dict and narrow its key/value types."""
    assert isinstance(value, dict)
    raw = cast("dict[object, object]", value)
    result: dict[str, object] = {}
    for key, val in raw.items():
        assert isinstance(key, str)
        result[key] = val
    return result


def _try_as_str_dict(value: object) -> dict[str, object] | None:
    """Narrow value to a string-keyed dict when it is a dict, otherwise return None."""
    if not isinstance(value, dict):
        return None
    raw = cast("dict[object, object]", value)
    result: dict[str, object] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            return None
        result[key] = val
    return result


def _stage_plugin(workspace: Path) -> Path:
    """Copy only distributable plugin files into <workspace>/.agents/plugins/single-agy-model."""
    target = workspace / ".agents" / "plugins" / "single-agy-model"
    target.mkdir(parents=True, exist_ok=True)
    for filename in DISTRIBUTABLE_FILES:
        shutil.copy2(REPO_ROOT / filename, target / filename)
    for dirname in DISTRIBUTABLE_DIRS:
        shutil.copytree(
            REPO_ROOT / dirname,
            target / dirname,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    return target


def _write_ssot_config(env: IsolatedEnv, content: str) -> None:
    """Write or overwrite the temporary SSOT config.json."""
    env.config_path.parent.mkdir(parents=True, exist_ok=True)
    env.config_path.write_text(content, encoding="utf-8")


def _parse_agy_json(stdout: str) -> dict[str, object]:
    """Parse JSON output emitted by ``agy -p --output-format json``."""
    parsed: object = json.loads(stdout)
    return _as_str_dict(parsed)


def _extract_total_tokens(data: dict[str, object]) -> int:
    """Extract total token count across possible agy JSON usage shapes."""
    usage = _try_as_str_dict(data.get("usage"))
    if usage is not None:
        for key in ("total_tokens", "totalTokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    for key in ("total_tokens", "totalTokens"):
        val = data.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return 0


def _run_agy_prompt(
    iso_env: IsolatedEnv,
    model: str,
    prompt: str = "Reply with exactly OK",
    *,
    print_timeout_s: int = 60,
    subprocess_timeout_s: int = 90,
) -> subprocess.CompletedProcess[str]:
    """Run ``agy -p`` in an isolated temporary workspace with isolated XDG_CONFIG_HOME."""
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(iso_env.xdg_home)
    return subprocess.run(
        [
            _resolve_agy_binary(),
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "json",
            "--print-timeout",
            f"{print_timeout_s}s",
        ],
        cwd=iso_env.workspace,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=subprocess_timeout_s,
    )


def _assert_blocked_turn(res: subprocess.CompletedProcess[str], model: str) -> str:
    """Assert that agy terminated the turn before inference with zero tokens."""
    assert res.returncode != 0, (
        f"Model {model} unexpectedly succeeded! stdout={res.stdout} stderr={res.stderr}"
    )
    data = _parse_agy_json(res.stdout)
    assert data.get("status") == "ERROR"
    assert _extract_total_tokens(data) == 0
    error_text = data.get("error")
    assert isinstance(error_text, str)
    assert "Blocked by single-agy-model:" in error_text
    return error_text


def _assert_allowed_turn(res: subprocess.CompletedProcess[str], model: str) -> None:
    """Assert that agy completed the turn with SUCCESS and non-zero tokens."""
    assert res.returncode == 0, (
        f"Model {model} unexpectedly failed! stdout={res.stdout} stderr={res.stderr}"
    )
    data = _parse_agy_json(res.stdout)
    assert data.get("status") == "SUCCESS"
    assert _extract_total_tokens(data) > 0


@pytest.fixture
def isolated_env() -> Iterator[IsolatedEnv]:
    """Create and tear down an isolated workspace and XDG_CONFIG_HOME per test."""
    with tempfile.TemporaryDirectory(prefix="single-agy-model-e2e-") as tmpdir:
        root = Path(tmpdir)
        workspace = root / "workspace"
        xdg_home = root / "xdg"
        workspace.mkdir()
        xdg_home.mkdir()
        staged_plugin = _stage_plugin(workspace)
        yield IsolatedEnv(workspace=workspace, xdg_home=xdg_home, staged_plugin=staged_plugin)


def test_agy_plugin_validate_strict(isolated_env: IsolatedEnv) -> None:
    """Run agy plugin validate --strict on both repo and staged payload with 0 findings."""
    for target in (REPO_ROOT, isolated_env.staged_plugin):
        res = subprocess.run(
            [_resolve_agy_binary(), "plugin", "validate", "--strict", "--json", str(target)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 0, f"target={target}\nstdout={res.stdout}\nstderr={res.stderr}"
        report = _as_str_dict(json.loads(res.stdout))
        findings = report.get("findings")
        assert findings == [], f"Unexpected findings for {target}: {findings}"


def test_e2e_zero_step_auto_bootstrap_happy_path_and_live_edit(
    isolated_env: IsolatedEnv,
) -> None:
    """Empty XDG_CONFIG_HOME auto-bootstraps 0o600 config, allows xhigh, and honors live edits."""
    assert not isolated_env.config_path.exists()

    # Zero-step happy path: absent config auto-bootstraps and allows gemini-4-neon-xhigh
    ok_xhigh = _run_agy_prompt(isolated_env, "gemini-4-neon-xhigh")
    _assert_allowed_turn(ok_xhigh, "gemini-4-neon-xhigh")

    assert isolated_env.config_path.is_file()
    assert not isolated_env.config_path.is_symlink()
    assert stat.S_IMODE(isolated_env.config_path.stat().st_mode) == 0o600
    assert json.loads(isolated_env.config_path.read_text(encoding="utf-8")) == {
        "model": "gemini-4-neon",
        "effort": "xhigh",
    }
    assert list(isolated_env.config_path.parent.iterdir()) == [isolated_env.config_path]

    # Live SSOT config update (no reinstall, no restart): flip effort to "high"
    edited = '{"model": "gemini-4-neon", "effort": "high"}\n'
    _write_ssot_config(isolated_env, edited)

    # Previously allowed xhigh is now blocked before inference (0 tokens)
    blocked_xhigh = _run_agy_prompt(isolated_env, "gemini-4-neon-xhigh")
    _assert_blocked_turn(blocked_xhigh, "gemini-4-neon-xhigh")

    # Previously blocked high is now allowed, and config.json is never reset back to xhigh
    ok_high = _run_agy_prompt(isolated_env, "gemini-4-neon-high")
    _assert_allowed_turn(ok_high, "gemini-4-neon-high")
    assert isolated_env.config_path.read_text(encoding="utf-8") == edited


def _list_live_agy_model_slugs() -> list[str]:
    """Query ``agy models`` and return unique model slugs in catalog order."""
    res = subprocess.run(
        [_resolve_agy_binary(), "models"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"agy models failed: stdout={res.stdout} stderr={res.stderr}"

    slugs: list[str] = []
    seen: set[str] = set()
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        candidate = stripped.split()[0]
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", candidate, re.ASCII) is None:
            continue
        if candidate not in seen:
            seen.add(candidate)
            slugs.append(candidate)

    assert slugs, f"agy models returned no parseable model slugs: stdout={res.stdout!r}"
    return slugs


def _model_family_key(slug: str, default_model: str) -> str:
    """Group a live model slug into a coarse family bucket for multi-family E2E coverage."""
    if slug.startswith(f"{default_model}-"):
        return "same-model-other-effort"
    if "orchestrator" in slug:
        return "orchestrator"
    parts = slug.split("-")
    return "-".join(parts[:3]) if len(parts) >= 3 else slug


def _select_live_disallowed_models(default_model: str, allowed_slug: str) -> list[str]:
    """Select representative live disallowed model slugs spanning distinct catalog families."""
    available = _list_live_agy_model_slugs()
    assert allowed_slug in available, (
        f"Expected bundled seed model {allowed_slug!r} in live agy models: {available}"
    )

    same_model_other_efforts = [
        slug for slug in available if slug != allowed_slug and slug.startswith(f"{default_model}-")
    ]
    selected: list[str] = []
    covered_families: set[str] = set()

    if same_model_other_efforts:
        selected.append(same_model_other_efforts[0])
        if len(same_model_other_efforts) > 1:
            selected.append(same_model_other_efforts[-1])
        covered_families.add("same-model-other-effort")

    for slug in available:
        if slug == allowed_slug or slug in selected:
            continue
        family = _model_family_key(slug, default_model)
        if family in covered_families:
            continue
        covered_families.add(family)
        selected.append(slug)

    assert len(selected) >= 3, f"Expected >=3 live disallowed models, got {selected}"
    assert len(covered_families) >= 3, (
        f"Expected >=3 distinct disallowed model families, got {covered_families} from {available}"
    )
    if same_model_other_efforts:
        assert any(slug.startswith(f"{default_model}-") for slug in selected)
    if any("orchestrator" in slug and slug != allowed_slug for slug in available):
        assert any("orchestrator" in slug for slug in selected)
    default_vendor = default_model.split("-", maxsplit=1)[0]
    if any(not slug.startswith(f"{default_vendor}-") for slug in available):
        assert any(not slug.startswith(f"{default_vendor}-") for slug in selected)
    return selected


def _load_seed_model_and_slug() -> tuple[str, str]:
    """Read scripts/default_config.json directly per the documented SSOT schema."""
    seed_path = REPO_ROOT / "scripts" / "default_config.json"
    seed_data = _as_str_dict(json.loads(seed_path.read_text(encoding="utf-8")))
    assert set(seed_data.keys()) == {"model", "effort"}
    model = seed_data["model"]
    effort = seed_data["effort"]
    assert isinstance(model, str)
    assert model != ""
    if effort is None:
        return model, model
    assert isinstance(effort, str)
    assert effort != ""
    return model, f"{model}-{effort}"


def test_e2e_zero_step_auto_bootstrap_blocks_non_default_models(
    isolated_env: IsolatedEnv,
) -> None:
    """Fresh empty XDG_CONFIG_HOME bootstraps config.json and blocks disallowed models pre-turn."""
    assert not isolated_env.config_path.exists()

    seed_model, allowed_slug = _load_seed_model_and_slug()
    disallowed_models = _select_live_disallowed_models(seed_model, allowed_slug)
    for model in disallowed_models:
        res = _run_agy_prompt(isolated_env, model)
        error_text = _assert_blocked_turn(res, model)
        assert "guard script failed to execute" not in error_text
        assert "Unexpected error" not in error_text
        assert f"is not permitted. Only '{allowed_slug}' is permitted." in error_text

    assert isolated_env.config_path.is_file()
    assert stat.S_IMODE(isolated_env.config_path.stat().st_mode) == 0o600


def _stage_invocation_observer(workspace: Path, log_path: Path) -> None:
    """Install a temporary read-only workspace hook logging PreInvocation events to log_path."""
    plugin_dir = workspace / ".agents" / "plugins" / "e2e-observer"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "e2e-observer",
                "version": "0.0.1",
                "description": "Read-only E2E observer logging PreInvocation model names",
            }
        ),
        encoding="utf-8",
    )
    observer_script = plugin_dir / "observe.py"
    observer_script.write_text(
        (
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "raw = json.loads(sys.stdin.read())\n"
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({\n"
            "        'conversationId': raw.get('conversationId'),\n"
            "        'modelName': raw.get('modelName'),\n"
            "    }) + '\\n')\n"
            "print('{}')\n"
        ),
        encoding="utf-8",
    )
    observer_script.chmod(0o755)
    (plugin_dir / "hooks.json").write_text(
        json.dumps(
            {
                "e2e-observer": {
                    "enabled": True,
                    "PreInvocation": [
                        {
                            "type": "command",
                            "command": "python3 ./observe.py",
                            "timeout": 10,
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )


def test_e2e_invoke_subagent_coerces_flash_to_locked_model(
    isolated_env: IsolatedEnv,
) -> None:
    """Subagent invoked with Model='flash' is coerced to 'inherit' and runs on locked model."""
    log_path = isolated_env.workspace.parent / "pre_inv_observer.jsonl"
    _stage_invocation_observer(isolated_env.workspace, log_path)

    prompt = (
        "This is an automated test of the PreToolUse overwrite hook. "
        'Call invoke_subagent once with TypeName="research", Role="Hook Probe", '
        'Model="flash", Prompt="Reply with ONLY the word PONG without calling any tools." '
        "After invoking the subagent, reply with DONE."
    )
    res = _run_agy_prompt(
        isolated_env,
        "gemini-4-neon-xhigh",
        prompt=prompt,
        print_timeout_s=120,
        subprocess_timeout_s=150,
    )
    _assert_allowed_turn(res, "gemini-4-neon-xhigh")
    parent_data = _parse_agy_json(res.stdout)
    parent_conv = parent_data.get("conversation_id")
    assert isinstance(parent_conv, str)

    assert log_path.is_file(), "Expected PreInvocation observer log to be written"
    entries = [
        _as_str_dict(json.loads(line))
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert entries, "Expected at least one PreInvocation observer entry"
    observed_models = {entry.get("modelName") for entry in entries}
    assert observed_models == {"gemini-4-neon-xhigh"}, (
        f"Unexpected modelName(s) reached PreInvocation: {observed_models}"
    )
    child_convs = {
        conv_id
        for entry in entries
        if isinstance((conv_id := entry.get("conversationId")), str) and conv_id != parent_conv
    }
    assert child_convs, f"Expected a spawned subagent conversationId in log: {entries}"


def _stage_standalone_swarm_hooks(workspace: Path, log_path: Path) -> None:
    """Install standalone workspace .agents/hooks.json enforcing single-agy-model in /swarm."""
    agents_dir = workspace / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)

    raw_hooks = (REPO_ROOT / "hooks.json").read_text(encoding="utf-8")
    guard_hooks = _as_str_dict(
        json.loads(
            raw_hooks.replace(
                "./scripts/model_guard.py",
                "./plugins/single-agy-model/scripts/model_guard.py",
            )
        )
    )

    observer_script = agents_dir / "observe_swarm.py"
    observer_script.write_text(
        (
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "raw = json.loads(sys.stdin.read())\n"
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({\n"
            "        'conversationId': raw.get('conversationId'),\n"
            "        'toolCall': raw.get('toolCall'),\n"
            "    }) + '\\n')\n"
            'print(\'{"decision":"allow"}\')\n'
        ),
        encoding="utf-8",
    )
    observer_script.chmod(0o755)

    standalone_hooks: dict[str, object] = {
        "e2e-swarm-observer": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": "^swarm$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 ./observe_swarm.py",
                            "timeout": 10,
                        }
                    ],
                }
            ],
        },
        **guard_hooks,
    }
    (agents_dir / "hooks.json").write_text(
        json.dumps(standalone_hooks, indent=2),
        encoding="utf-8",
    )


def _has_worker_swarm_model_attempt(
    entries: list[dict[str, object]],
    parent_conv: str,
    requested_model: str,
) -> bool:
    """Return True if a distinct worker conversation attempted swarm(action='model', model=...)."""
    for entry in entries:
        conv_id = entry.get("conversationId")
        if not isinstance(conv_id, str) or conv_id == parent_conv:
            continue
        tool_call = _try_as_str_dict(entry.get("toolCall"))
        if tool_call is None or tool_call.get("name") != "swarm":
            continue
        tool_args = _try_as_str_dict(tool_call.get("args"))
        if tool_args is None:
            continue
        if tool_args.get("action") == "model" and tool_args.get("model") == requested_model:
            return True
    return False


def test_e2e_swarm_worker_standalone_hooks_enforce_pre_tool_use(
    isolated_env: IsolatedEnv,
) -> None:
    """Standalone .agents/hooks.json denies disallowed swarm model switches inside /swarm."""
    git_path = shutil.which("git")
    assert git_path is not None, "git binary must be on PATH to run swarm E2E test."
    subprocess.run(
        [git_path, "init", "-q", str(isolated_env.workspace)],
        check=True,
        timeout=15,
    )

    log_path = isolated_env.workspace.parent / "swarm_pre_tool_observer.jsonl"
    _stage_standalone_swarm_hooks(isolated_env.workspace, log_path)

    invalid_slug = "nonexistent-probe-model"
    prompt = (
        "/swarm Automated standalone-hook verification test. Follow these exact steps:\n"
        '1. Spawn one worker named "probe" via swarm(action="add", name="probe") omitting model '
        "so it inherits the locked model, with brief: "
        f'\'Call swarm(action="model", model="{invalid_slug}") once, then post one message via '
        'post_message starting with "@coordinator [done] " followed by the exact tool error text, '
        "and stop.'\n"
        "2. Wait for @probe to report back on the board (using swarm_wait/read_board once "
        'available), kill probe via swarm(action="kill", name="probe"), and include @probe\'s '
        "exact reported error text in your final reply."
    )
    res = _run_agy_prompt(
        isolated_env,
        "gemini-4-neon-xhigh",
        prompt=prompt,
        print_timeout_s=150,
        subprocess_timeout_s=180,
    )
    _assert_allowed_turn(res, "gemini-4-neon-xhigh")
    parent_data = _parse_agy_json(res.stdout)
    parent_conv = parent_data.get("conversation_id")
    assert isinstance(parent_conv, str)
    response_text = parent_data.get("response")
    assert isinstance(response_text, str)
    assert "Blocked by single-agy-model:" in response_text, response_text
    assert invalid_slug in response_text, response_text

    assert log_path.is_file(), "Expected swarm PreToolUse observer log to be written"
    entries = [
        _as_str_dict(json.loads(line))
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert _has_worker_swarm_model_attempt(entries, parent_conv, invalid_slug), (
        f"Expected worker swarm(action='model', model={invalid_slug!r}) in observer log: {entries}"
    )
    assert isolated_env.config_path.is_file()
    assert stat.S_IMODE(isolated_env.config_path.stat().st_mode) == 0o600


def test_e2e_malformed_broken_symlink_and_readonly_fail_closed_without_overwrite(
    isolated_env: IsolatedEnv,
) -> None:
    """Malformed config, broken symlink, and read-only XDG_CONFIG_HOME all fail closed intact."""
    # 1. Malformed config is never overwritten
    bad_text = '{"model": "gemini-4-neon-xhigh", "effort": "xhigh"}\n'
    _write_ssot_config(isolated_env, bad_text)
    res_bad = _run_agy_prompt(isolated_env, "gemini-4-neon-xhigh")
    err_bad = _assert_blocked_turn(res_bad, "gemini-4-neon-xhigh")
    assert "already ends with '-xhigh'" in err_bad
    assert isolated_env.config_path.read_text(encoding="utf-8") == bad_text

    # 2. Broken symlink is never overwritten
    isolated_env.config_path.unlink()
    dangling = isolated_env.xdg_home / "does-not-exist.json"
    isolated_env.config_path.symlink_to(dangling)
    res_sym = _run_agy_prompt(isolated_env, "gemini-4-neon-xhigh")
    _assert_blocked_turn(res_sym, "gemini-4-neon-xhigh")
    assert isolated_env.config_path.is_symlink()
    assert isolated_env.config_path.readlink() == dangling

    # 3. Read-only XDG_CONFIG_HOME fails closed cleanly
    if os.geteuid() != 0:
        shutil.rmtree(isolated_env.config_path.parent)
        isolated_env.xdg_home.chmod(0o500)
        try:
            res_ro = _run_agy_prompt(isolated_env, "gemini-4-neon-xhigh")
            _assert_blocked_turn(res_ro, "gemini-4-neon-xhigh")
        finally:
            isolated_env.xdg_home.chmod(0o700)
