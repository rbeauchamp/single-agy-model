# Copyright (c) 2026 Richard Beauchamp
"""Contract tests executing exact hooks.json commands and checking plugin hygiene."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path
from typing import cast
from xml.etree import ElementTree as ET

import model_guard as guard
import pytest

from tests.test_e2e_agy import DISTRIBUTABLE_DIRS, DISTRIBUTABLE_FILES

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JSON_PATH = REPO_ROOT / "plugin.json"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"
GUARD_SCRIPT_PATH = REPO_ROOT / "scripts" / "model_guard.py"
DEFAULT_CONFIG_PATH = REPO_ROOT / "scripts" / "default_config.json"
LOGO_SVG_PATH = REPO_ROOT / "assets" / "logo.svg"
RULES_AGENTS_PATH = REPO_ROOT / "rules" / "AGENTS.md"
README_PATH = REPO_ROOT / "README.md"
INTENT_PATH = REPO_ROOT / "INTENT.md"
SPEC_PATH = REPO_ROOT / "SPEC.md"
RELEASE_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

# Construct forbidden workstation home-path prefixes dynamically so this test file itself
# stays scanned by test_no_hardcoded_local_paths_in_repo without exclusions.
FORBIDDEN_MACOS_HOME_PREFIX = "/" + "Users/"
FORBIDDEN_LINUX_HOME_PREFIX = "/" + "home/"

FALLBACK_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hypothesis",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "htmlcov",
        "venv",
    }
)
FALLBACK_IGNORED_FILES = frozenset({".DS_Store", ".coverage"})
FALLBACK_GUARD_ERROR = "guard script failed to execute"
UNEXPECTED_GUARD_ERROR = "Unexpected error"

ALLOWED_PLUGIN_JSON_KEYS = frozenset(
    {
        "$schema",
        "name",
        "displayName",
        "description",
        "version",
        "disabled",
        "logo",
        "suggestedPrompts",
        "skills",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
)

PY39_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "collections",
        "contextlib",
        "dataclasses",
        "errno",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "secrets",
        "stat",
        "sys",
        "typing",
    }
)

FORBIDDEN_RUNTIME_DEFAULTS = (
    "gemini-",
    "xhigh",
)
FORBIDDEN_RUNTIME_EFFORT_SLUG_RE = re.compile(
    r"\b[a-z][a-z0-9._-]*-(?:xhigh|high|medium|low)\b",
    re.ASCII,
)

REPO_ONLY_COMMUNITY_DOCS = frozenset(
    {
        "CHANGELOG.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "GOVERNANCE.md",
        "SECURITY.md",
        "SUPPORT.md",
    }
)
DISPOSABLE_COMMIT_ISO = "2026-01-01T00:00:00Z"
DISPOSABLE_COMMIT_EPOCH = 1_767_225_600


def _as_str_dict(value: object) -> dict[str, object]:
    """Assert that value is a JSON object dict and narrow its key/value types."""
    assert isinstance(value, dict)
    raw = cast("dict[object, object]", value)
    result: dict[str, object] = {}
    for key, val in raw.items():
        assert isinstance(key, str)
        result[key] = val
    return result


def _as_obj_list(value: object) -> list[object]:
    """Assert that value is a list and narrow its element type to object."""
    assert isinstance(value, list)
    return cast("list[object]", value)


def _load_json_dict(path: Path) -> dict[str, object]:
    """Read a UTF-8 JSON file and assert its top-level value is a dict."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    return _as_str_dict(raw)


def _parse_hook_commands(hooks: dict[str, object]) -> tuple[str, str, dict[str, str]]:
    """Validate a hook manifest dict and extract (session_start, pre_inv, pre_tool_by_matcher)."""
    assert list(hooks.keys()) == ["single-agy-model-guard"]
    group = _as_str_dict(hooks["single-agy-model-guard"])
    assert group.get("enabled") is True

    session_list = _as_obj_list(group["SessionStart"])
    assert len(session_list) == 1
    session_entry = _as_str_dict(session_list[0])
    assert session_entry.get("type") == "command"
    session_cmd = session_entry["command"]
    assert isinstance(session_cmd, str)

    pre_inv_list = _as_obj_list(group["PreInvocation"])
    assert len(pre_inv_list) == 1
    pre_inv_entry = _as_str_dict(pre_inv_list[0])
    assert pre_inv_entry.get("type") == "command"
    pre_inv_cmd = pre_inv_entry["command"]
    assert isinstance(pre_inv_cmd, str)

    pre_tool_groups = _as_obj_list(group["PreToolUse"])
    assert len(pre_tool_groups) == 2
    pre_tool_cmds: dict[str, str] = {}
    for raw_group in pre_tool_groups:
        pre_tool_group = _as_str_dict(raw_group)
        matcher = pre_tool_group["matcher"]
        assert isinstance(matcher, str)
        assert matcher not in pre_tool_cmds
        tool_hooks = _as_obj_list(pre_tool_group["hooks"])
        assert len(tool_hooks) == 1
        tool_hook = _as_str_dict(tool_hooks[0])
        assert tool_hook.get("type") == "command"
        pre_tool_cmd = tool_hook["command"]
        assert isinstance(pre_tool_cmd, str)
        pre_tool_cmds[matcher] = pre_tool_cmd

    return session_cmd, pre_inv_cmd, pre_tool_cmds


def _extract_hook_commands() -> tuple[str, str, dict[str, str]]:
    """Extract (session_start_cmd, pre_inv_cmd, pre_tool_cmds_by_matcher) from hooks.json."""
    return _parse_hook_commands(_load_json_dict(HOOKS_JSON_PATH))


def _extract_spec_standalone_hook_commands() -> tuple[str, str, dict[str, str]]:
    """Extract and validate the standalone .agents/hooks.json JSON block from SPEC.md."""
    spec_text = SPEC_PATH.read_text(encoding="utf-8")
    section_marker = "### Native `/swarm` Workers"
    section_start = spec_text.find(section_marker)
    assert section_start != -1, f"Missing {section_marker!r} section in SPEC.md"
    next_heading = re.search(r"(?m)^##\s+", spec_text[section_start + len(section_marker) :])
    section_end = (
        section_start + len(section_marker) + next_heading.start()
        if next_heading is not None
        else len(spec_text)
    )
    section_text = spec_text[section_start:section_end]
    match = re.search(r"```json\n(.*?)\n```", section_text, re.DOTALL)
    assert match is not None, "Missing fenced JSON block under Native `/swarm` Workers in SPEC.md"
    parsed: object = json.loads(match.group(1))
    return _parse_hook_commands(_as_str_dict(parsed))


def _run_sh(
    command: str,
    stdin_bytes: bytes,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a hook command through POSIX /bin/sh -c."""
    return subprocess.run(
        ["/bin/sh", "-c", command],
        input=stdin_bytes,
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
        timeout=15,
    )


def _env_with_xdg(xdg_dir: Path) -> dict[str, str]:
    """Build a subprocess environment with XDG_CONFIG_HOME pointing to xdg_dir."""
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(xdg_dir)
    return env


def test_hooks_json_structure_and_matcher() -> None:
    """Verify hooks.json uses relative paths, no ${PLUGIN_ROOT}, and exact matchers."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    assert set(pre_tool_cmds.keys()) == {"^swarm$", "^invoke_subagent$"}
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    for cmd in (session_cmd, pre_inv_cmd, swarm_cmd, subagent_cmd):
        assert "./scripts/model_guard.py" in cmd
        assert "${PLUGIN_ROOT}" not in cmd
        assert FORBIDDEN_MACOS_HOME_PREFIX not in cmd
        assert "|| printf" in cmd

    assert "session-start" in session_cmd
    assert "pre-invocation" in pre_inv_cmd
    assert "pre-tool-use-swarm" in swarm_cmd
    assert "pre-tool-use-invoke-subagent" in subagent_cmd

    assert re.search("^swarm$", "swarm") is not None
    assert re.search("^swarm$", "swarm_wait") is None
    assert re.search("^swarm$", "my_swarm") is None
    assert re.search("^swarm$", "swarm2") is None

    assert re.search("^invoke_subagent$", "invoke_subagent") is not None
    assert re.search("^invoke_subagent$", "invoke_subagent_v2") is None
    assert re.search("^invoke_subagent$", "my_invoke_subagent") is None
    assert re.search("^invoke_subagent$", "define_subagent") is None


def test_hooks_session_start_command_live_sh(tmp_path: Path) -> None:
    """Exact hooks.json SessionStart command bootstraps cleanly and fails closed without clobber."""
    session_cmd, _, _ = _extract_hook_commands()
    xdg_dir = tmp_path / "xdg"
    env = _env_with_xdg(xdg_dir)

    res = _run_sh(
        session_cmd,
        b'{"hookEventName":"SessionStart","conversationId":"conv-1"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert res.returncode == 0
    assert json.loads(res.stdout.decode("utf-8")) == {}

    cfg_path = xdg_dir / "single-agy-model" / "config.json"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == {
        "model": "gemini-4-neon",
        "effort": "xhigh",
    }

    # Malformed config emits errorMessage step and is never overwritten
    cfg_path.write_text('{"model": "gemini-4-neon-xhigh", "effort": "xhigh"}\n', encoding="utf-8")
    err_res = _run_sh(
        session_cmd,
        b'{"hookEventName":"SessionStart"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert err_res.returncode == 0
    err_json = _as_str_dict(json.loads(err_res.stdout.decode("utf-8")))
    assert "terminationBehavior" not in err_json
    steps = _as_obj_list(err_json.get("injectSteps"))
    assert len(steps) == 1
    assert cfg_path.read_text(encoding="utf-8") == (
        '{"model": "gemini-4-neon-xhigh", "effort": "xhigh"}\n'
    )


def test_hooks_pre_invocation_command_live_sh(tmp_path: Path) -> None:
    """Exact hooks.json PreInvocation command auto-bootstraps and enforces SSOT live via /bin/sh."""
    _, pre_inv_cmd, _ = _extract_hook_commands()
    env = _env_with_xdg(tmp_path)
    cfg_path = tmp_path / "single-agy-model" / "config.json"

    # Absent config auto-bootstraps and allows seeded gemini-4-neon-xhigh
    allowed = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert allowed.returncode == 0
    assert json.loads(allowed.stdout.decode("utf-8")) == {}
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    blocked = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"disallowed-model-a-low"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert blocked.returncode == 0
    parsed = _as_str_dict(json.loads(blocked.stdout.decode("utf-8")))
    assert parsed.get("terminationBehavior") == "terminate"

    # Live edit flips allow/block immediately without being reset
    edited = '{"model": "gemini-4-neon", "effort": "high"}\n'
    cfg_path.write_text(edited, encoding="utf-8")
    now_blocked = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert now_blocked.returncode == 0
    assert (
        _as_str_dict(json.loads(now_blocked.stdout.decode("utf-8"))).get("terminationBehavior")
        == "terminate"
    )

    now_allowed = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-high"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert now_allowed.returncode == 0
    assert json.loads(now_allowed.stdout.decode("utf-8")) == {}
    assert cfg_path.read_text(encoding="utf-8") == edited

    non_utf8 = _run_sh(pre_inv_cmd, b"\xff\xfe\x00", cwd=REPO_ROOT, env=env)
    assert non_utf8.returncode == 0
    parsed_bad = _as_str_dict(json.loads(non_utf8.stdout.decode("utf-8")))
    assert parsed_bad.get("terminationBehavior") == "terminate"


def test_hooks_pre_tool_use_command_live_sh(tmp_path: Path) -> None:
    """Exact hooks.json PreToolUse command auto-bootstraps and enforces SSOT for swarm calls."""
    _, _, pre_tool_cmds = _extract_hook_commands()
    pre_tool_cmd = pre_tool_cmds["^swarm$"]
    env = _env_with_xdg(tmp_path)

    # Absent config auto-bootstraps and allows inherited/matching swarm calls
    allowed_payloads = (
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"model":""}}}',
        (
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"swarm","args":{"model":"gemini-4-neon-xhigh"}}}'
        ),
    )
    for payload in allowed_payloads:
        res = _run_sh(pre_tool_cmd, payload, cwd=REPO_ROOT, env=env)
        assert res.returncode == 0
        assert json.loads(res.stdout.decode("utf-8")) == {"decision": "allow"}

    cfg_path = tmp_path / "single-agy-model" / "config.json"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    denied_payloads: tuple[tuple[bytes, str], ...] = (
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"model":"   "}}}',
            "is not permitted",
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"Model":"flash"}}}',
            "Unexpected swarm argument 'Model'",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"swarm","args":{"action":"add","x":1e999}}}'
            ),
            "Non-finite JSON number",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"swarm","args":{"model":"Gemini 4 Neon (XHigh)"}}}'
            ),
            "is not permitted",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"swarm","args":{"model":"gemini-4-neon-high"}}}'
            ),
            "is not permitted",
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm_wait","args":{"since":0}}}',
            "Unexpected toolCall.name",
        ),
        (b"\xff\xfe", "not valid UTF-8"),
    )
    for bad_payload, expected_fragment in denied_payloads:
        res = _run_sh(pre_tool_cmd, bad_payload, cwd=REPO_ROOT, env=env)
        assert res.returncode == 0
        parsed = _as_str_dict(
            json.loads(res.stdout.decode("utf-8"), parse_constant=_reject_json_constant)
        )
        _assert_intended_deny(parsed, expected_fragment)

    # Broken symlink denies even omitted swarm model without overwriting
    cfg_path.unlink()
    cfg_path.symlink_to(tmp_path / "dangling.json")
    broken_res = _run_sh(
        pre_tool_cmd,
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert broken_res.returncode == 0
    assert _as_str_dict(json.loads(broken_res.stdout.decode("utf-8"))).get("decision") == "deny"
    assert cfg_path.is_symlink()


def test_hooks_pre_tool_use_invoke_subagent_command_live_sh(tmp_path: Path) -> None:
    """Exact hooks.json PreToolUse(^invoke_subagent$) coerces tiers and fails closed via /bin/sh."""
    _, _, pre_tool_cmds = _extract_hook_commands()
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]
    env = _env_with_xdg(tmp_path)

    # Absent config auto-bootstraps and coerces browser Model='flash' and omitted Model to 'inherit'
    coerced_payloads = (
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Role":"Check","Prompt":"Open","Model":"flash"}}}'
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Role":"Check","Prompt":"Open"}}}'
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"research","Role":"Scan","Prompt":"Read","Model":"pro"}}}'
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Role":"Check","Prompt":"Open","Subagents":[]}}}'
        ),
    )
    for payload in coerced_payloads:
        res = _run_sh(subagent_cmd, payload, cwd=REPO_ROOT, env=env)
        assert res.returncode == 0
        assert json.loads(res.stdout.decode("utf-8")) == {
            "decision": "allow",
            "overwrite": {"Model": "inherit"},
        }

    cfg_path = tmp_path / "single-agy-model" / "config.json"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # Explicit inherit passes without overwrite
    inherit_res = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Role":"Check","Prompt":"Open","Model":"inherit"}}}'
        ),
        cwd=REPO_ROOT,
        env=env,
    )
    assert inherit_res.returncode == 0
    assert json.loads(inherit_res.stdout.decode("utf-8")) == {"decision": "allow"}

    # Disallowed / malformed payloads fail closed
    denied_payloads: tuple[tuple[bytes, str], ...] = (
        (
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"FLASH"}}}'
            ),
            "is not permitted",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"gemini-4-neon-high"}}}'
            ),
            "is not permitted",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","MODEL":"flash"}}}'
            ),
            "Unexpected subagent argument 'MODEL'",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"subagents":[{"TypeName":"browser","Model":"flash"}]}}}'
            ),
            "Unexpected invoke_subagent argument 'subagents'",
        ),
        (
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash","x":1e999}]}}}'
            ),
            "Non-finite JSON number",
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{}}}',
            "Unexpected toolCall.name",
        ),
        (b"\xff\xfe", "not valid UTF-8"),
    )
    for bad_payload, expected_fragment in denied_payloads:
        res = _run_sh(subagent_cmd, bad_payload, cwd=REPO_ROOT, env=env)
        assert res.returncode == 0
        parsed = _as_str_dict(
            json.loads(res.stdout.decode("utf-8"), parse_constant=_reject_json_constant)
        )
        _assert_intended_deny(parsed, expected_fragment)

    # Broken symlink denies even explicit Model='inherit' without overwriting
    cfg_path.unlink()
    cfg_path.symlink_to(tmp_path / "dangling.json")
    broken_res = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"inherit"}}}'
        ),
        cwd=REPO_ROOT,
        env=env,
    )
    assert broken_res.returncode == 0
    assert _as_str_dict(json.loads(broken_res.stdout.decode("utf-8"))).get("decision") == "deny"
    assert cfg_path.is_symlink()


def test_hooks_shell_fail_closed_when_script_missing(tmp_path: Path) -> None:
    """If the guard script is missing or fails to start, || printf fails closed with exit 0."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    session = _run_sh(
        session_cmd,
        b'{"hookEventName":"SessionStart"}',
        cwd=tmp_path,
    )
    assert session.returncode == 0
    session_json = _as_str_dict(json.loads(session.stdout.decode("utf-8")))
    assert "terminationBehavior" not in session_json
    assert len(_as_obj_list(session_json.get("injectSteps"))) == 1

    pre_inv = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=tmp_path,
    )
    assert pre_inv.returncode == 0
    inv_json = _as_str_dict(json.loads(pre_inv.stdout.decode("utf-8")))
    assert inv_json.get("terminationBehavior") == "terminate"

    pre_tool = _run_sh(
        swarm_cmd,
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        cwd=tmp_path,
    )
    assert pre_tool.returncode == 0
    tool_json = _as_str_dict(json.loads(pre_tool.stdout.decode("utf-8")))
    assert tool_json.get("decision") == "deny"

    pre_sub = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"inherit"}}}'
        ),
        cwd=tmp_path,
    )
    assert pre_sub.returncode == 0
    sub_json = _as_str_dict(json.loads(pre_sub.stdout.decode("utf-8")))
    assert sub_json.get("decision") == "deny"


def test_hooks_shell_fail_closed_when_python_unavailable(tmp_path: Path) -> None:
    """Even with no python3 binary and empty PATH, builtin printf emits fail-closed JSON."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    broken_session = session_cmd.replace("/usr/bin/python3", "/nonexistent/python3")
    broken_inv = pre_inv_cmd.replace("/usr/bin/python3", "/nonexistent/python3")
    broken_swarm = pre_tool_cmds["^swarm$"].replace("/usr/bin/python3", "/nonexistent/python3")
    broken_sub = pre_tool_cmds["^invoke_subagent$"].replace(
        "/usr/bin/python3", "/nonexistent/python3"
    )

    res_session = _run_sh(
        broken_session,
        b'{"hookEventName":"SessionStart"}',
        cwd=tmp_path,
        env={"PATH": ""},
    )
    assert res_session.returncode == 0
    session_json = _as_str_dict(json.loads(res_session.stdout.decode("utf-8")))
    assert "terminationBehavior" not in session_json
    assert len(_as_obj_list(session_json.get("injectSteps"))) == 1

    res_inv = _run_sh(
        broken_inv,
        b'{"modelName":"gemini-4-neon-xhigh"}',
        cwd=tmp_path,
        env={"PATH": ""},
    )
    assert res_inv.returncode == 0
    inv_json = _as_str_dict(json.loads(res_inv.stdout.decode("utf-8")))
    assert inv_json.get("terminationBehavior") == "terminate"

    res_tool = _run_sh(
        broken_swarm,
        b'{"toolCall":{"name":"swarm","args":{}}}',
        cwd=tmp_path,
        env={"PATH": ""},
    )
    assert res_tool.returncode == 0
    tool_json = _as_str_dict(json.loads(res_tool.stdout.decode("utf-8")))
    assert tool_json.get("decision") == "deny"

    res_sub = _run_sh(
        broken_sub,
        b'{"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"flash"}}}',
        cwd=tmp_path,
        env={"PATH": ""},
    )
    assert res_sub.returncode == 0
    sub_json = _as_str_dict(json.loads(res_sub.stdout.decode("utf-8")))
    assert sub_json.get("decision") == "deny"


def test_hooks_reject_cwd_config_bypass_and_no_cwd_creation_on_bad_home(tmp_path: Path) -> None:
    """Empty or relative HOME cannot smuggle CWD config or bootstrap .config/ in CWD."""
    # Case 1: planted malicious CWD config allowing disallowed-model-a-low
    planted_root = tmp_path / "planted"
    planted_cfg = planted_root / ".config" / "single-agy-model" / "config.json"
    planted_cfg.parent.mkdir(parents=True)
    planted_cfg.write_text('{"model": "disallowed-model-a", "effort": "low"}\n', encoding="utf-8")
    scripts_dir = planted_root / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "model_guard.py").symlink_to(GUARD_SCRIPT_PATH)

    session_cmd, pre_inv_cmd, _ = _extract_hook_commands()
    for bad_home in ("", ".", "relative"):
        res = _run_sh(
            pre_inv_cmd,
            b'{"hookEventName":"PreInvocation","modelName":"disallowed-model-a-low"}',
            cwd=planted_root,
            env={"PATH": "/usr/bin:/bin", "HOME": bad_home},
        )
        assert res.returncode == 0
        parsed = _as_str_dict(json.loads(res.stdout.decode("utf-8")))
        assert parsed.get("terminationBehavior") == "terminate"

    # Case 2: clean CWD with no .config/ must NOT get .config/ created on bad HOME
    clean_root = tmp_path / "clean"
    (clean_root / "scripts").mkdir(parents=True)
    (clean_root / "scripts" / "model_guard.py").symlink_to(GUARD_SCRIPT_PATH)
    for bad_home in ("", ".", "relative"):
        res_session = _run_sh(
            session_cmd,
            b'{"hookEventName":"SessionStart"}',
            cwd=clean_root,
            env={"PATH": "/usr/bin:/bin", "HOME": bad_home},
        )
        assert res_session.returncode == 0
        assert len(_as_obj_list(_as_str_dict(json.loads(res_session.stdout)).get("injectSteps")))
        assert not (clean_root / ".config").exists()


def test_hooks_reject_non_utf8_xdg_and_home_surrogateescape_live_sh(tmp_path: Path) -> None:
    """Non-UTF-8 POSIX XDG_CONFIG_HOME and HOME fail closed with strict UTF-8 JSON across hooks."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    valid_home = tmp_path / "valid-home"
    valid_home.mkdir()
    bad_xdg_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(valid_home),
        "XDG_CONFIG_HOME": os.fsdecode(b"/nonexistent/bad-\xff-xdg"),
    }
    bad_home_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.fsdecode(b"/nonexistent/bad-\xfe-home"),
    }

    for env, expected_fragment in (
        (bad_xdg_env, "Invalid XDG_CONFIG_HOME"),
        (bad_home_env, "Invalid HOME"),
    ):
        sess = _run_sh(session_cmd, b'{"hookEventName":"SessionStart"}', cwd=REPO_ROOT, env=env)
        assert sess.returncode == 0
        sess_json = _assert_strict_utf8_json_bytes(sess.stdout)
        assert "terminationBehavior" not in sess_json
        sess_msg = _extract_injected_error_message(sess_json)
        assert FALLBACK_GUARD_ERROR not in sess_msg
        assert UNEXPECTED_GUARD_ERROR not in sess_msg
        assert expected_fragment in sess_msg

        inv = _run_sh(
            pre_inv_cmd,
            b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
            cwd=REPO_ROOT,
            env=env,
        )
        assert inv.returncode == 0
        inv_json = _assert_strict_utf8_json_bytes(inv.stdout)
        assert inv_json.get("terminationBehavior") == "terminate"
        inv_msg = _extract_injected_error_message(inv_json)
        assert FALLBACK_GUARD_ERROR not in inv_msg
        assert UNEXPECTED_GUARD_ERROR not in inv_msg
        assert expected_fragment in inv_msg

        swarm = _run_sh(
            swarm_cmd,
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
            cwd=REPO_ROOT,
            env=env,
        )
        assert swarm.returncode == 0
        _assert_intended_deny(_assert_strict_utf8_json_bytes(swarm.stdout), expected_fragment)

        sub = _run_sh(
            subagent_cmd,
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"flash"}}}'
            ),
            cwd=REPO_ROOT,
            env=env,
        )
        assert sub.returncode == 0
        _assert_intended_deny(_assert_strict_utf8_json_bytes(sub.stdout), expected_fragment)

    assert not (valid_home / ".config").exists()


def test_hooks_reject_lone_surrogate_json_escapes_live_sh(tmp_path: Path) -> None:
    """Exact hooks.json commands reject lone UTF-16 JSON escapes across all modes and batches."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]
    env = _env_with_xdg(tmp_path / "xdg")

    sess = _run_sh(
        session_cmd,
        b'{"hookEventName":"SessionStart","conversationId":"bad-\\ud800"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert sess.returncode == 0
    sess_json = _assert_strict_utf8_json_bytes(sess.stdout)
    assert "terminationBehavior" not in sess_json
    sess_msg = _extract_injected_error_message(sess_json)
    assert FALLBACK_GUARD_ERROR not in sess_msg
    assert "Unpaired UTF-16 surrogate" in sess_msg

    inv = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh","x":"\\udc00"}',
        cwd=REPO_ROOT,
        env=env,
    )
    assert inv.returncode == 0
    inv_json = _assert_strict_utf8_json_bytes(inv.stdout)
    assert inv_json.get("terminationBehavior") == "terminate"
    inv_msg = _extract_injected_error_message(inv_json)
    assert FALLBACK_GUARD_ERROR not in inv_msg
    assert "Unpaired UTF-16 surrogate" in inv_msg

    swarm = _run_sh(
        swarm_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm",'
            b'"args":{"action":"add","brief":"\\ude00\\ud83d"}}}'
        ),
        cwd=REPO_ROOT,
        env=env,
    )
    assert swarm.returncode == 0
    _assert_intended_deny(_assert_strict_utf8_json_bytes(swarm.stdout), "Unpaired UTF-16 surrogate")

    for bad_sub_payload in (
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"flash","Prompt":"hi \\ud800"}}}'
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash",'
            b'"Prompt":"hi \\ud800"}]}}}'
        ),
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash","\\udcff":"v"}]}}}'
        ),
    ):
        sub = _run_sh(subagent_cmd, bad_sub_payload, cwd=REPO_ROOT, env=env)
        assert sub.returncode == 0
        _assert_intended_deny(
            _assert_strict_utf8_json_bytes(sub.stdout),
            "Unpaired UTF-16 surrogate",
        )

    valid_pair = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash",'
            b'"Prompt":"ok \\ud83d\\ude00"}]}}}'
        ),
        cwd=REPO_ROOT,
        env=env,
    )
    assert valid_pair.returncode == 0
    assert _assert_strict_utf8_json_bytes(valid_pair.stdout) == {
        "decision": "allow",
        "overwrite": {
            "Subagents": [{"TypeName": "browser", "Model": "inherit", "Prompt": "ok \U0001f600"}]
        },
    }


def test_hooks_shell_fallback_on_serialize_response_surrogate_error(tmp_path: Path) -> None:
    """Defense-in-depth _serialize_response ValueError exits non-zero into || printf fallback."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_hook_commands()
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    wrapper_dir = tmp_path / "scripts"
    wrapper_dir.mkdir(parents=True)
    scripts_dir_literal = repr(str(REPO_ROOT / "scripts"))
    wrapper = wrapper_dir / "model_guard.py"
    wrapper.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import sys

            sys.path.insert(0, {scripts_dir_literal})
            import model_guard as guard


            def _bad_run_hook(
                mode,
                stdin_stream,
                *,
                config_path=None,
                env=None,
                max_stdin_bytes=0,
            ):
                del stdin_stream, config_path, env, max_stdin_bytes
                if mode == "session-start":
                    msg = "x " + chr(0xD800)
                    return {{"injectSteps": [{{"errorMessage": {{"userMessage": msg}}}}]}}
                if mode == "pre-invocation":
                    msg = "x " + chr(0xD800)
                    return {{
                        "injectSteps": [{{"errorMessage": {{"userMessage": msg}}}}],
                        "terminationBehavior": "terminate",
                    }}
                return {{
                    "decision": "allow",
                    "overwrite": {{"Subagents": [{{"Model": "inherit", "Prompt": chr(0xDCFF)}}]}},
                }}


            guard.run_hook = _bad_run_hook
            raise SystemExit(guard.main())
            """
        ),
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = _env_with_xdg(tmp_path / "xdg")

    sess = _run_sh(session_cmd, b'{"hookEventName":"SessionStart"}', cwd=tmp_path, env=env)
    assert sess.returncode == 0
    assert sess.stdout.count(b"\n") == 1
    assert "Unpaired UTF-16 surrogate" in sess.stderr.decode("utf-8", errors="replace")
    sess_json = _assert_strict_utf8_json_bytes(sess.stdout)
    assert "terminationBehavior" not in sess_json
    assert FALLBACK_GUARD_ERROR in _extract_injected_error_message(sess_json)

    inv = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=tmp_path,
        env=env,
    )
    assert inv.returncode == 0
    assert inv.stdout.count(b"\n") == 1
    assert "Unpaired UTF-16 surrogate" in inv.stderr.decode("utf-8", errors="replace")
    inv_json = _assert_strict_utf8_json_bytes(inv.stdout)
    assert inv_json.get("terminationBehavior") == "terminate"
    assert FALLBACK_GUARD_ERROR in _extract_injected_error_message(inv_json)

    for tool_cmd, payload in (
        (
            swarm_cmd,
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        ),
        (
            subagent_cmd,
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"flash"}}}'
            ),
        ),
    ):
        tool_res = _run_sh(tool_cmd, payload, cwd=tmp_path, env=env)
        assert tool_res.returncode == 0
        assert tool_res.stdout.count(b"\n") == 1
        assert "Unpaired UTF-16 surrogate" in tool_res.stderr.decode("utf-8", errors="replace")
        tool_json = _assert_strict_utf8_json_bytes(tool_res.stdout)
        assert FALLBACK_GUARD_ERROR in _extract_deny_reason(tool_json)


def test_guard_runs_under_current_and_system_python_isolated(tmp_path: Path) -> None:
    """Guard auto-bootstraps and enforces with -I under current Python and /usr/bin/python3."""
    interpreters: list[str] = [sys.executable]
    system_python = Path("/usr/bin/python3")
    if system_python.is_file() and os.access(system_python, os.X_OK):
        interpreters.append(str(system_python))

    for idx, interp in enumerate(interpreters):
        xdg_dir = tmp_path / f"interp-{idx}"
        env = _env_with_xdg(xdg_dir)

        res_session = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "session-start"],
            input=b'{"hookEventName":"SessionStart"}',
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_session.returncode == 0, res_session.stderr.decode("utf-8", errors="replace")
        assert json.loads(res_session.stdout.decode("utf-8")) == {}
        assert (xdg_dir / "single-agy-model" / "config.json").is_file()

        res_allow = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-invocation"],
            input=b'{"modelName":"gemini-4-neon-xhigh"}',
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_allow.returncode == 0, res_allow.stderr.decode("utf-8", errors="replace")
        assert json.loads(res_allow.stdout.decode("utf-8")) == {}

        res_block = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-invocation"],
            input=b'{"modelName":"gemini-4-neon-high"}',
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_block.returncode == 0
        parsed = _as_str_dict(json.loads(res_block.stdout.decode("utf-8")))
        assert parsed.get("terminationBehavior") == "terminate"

        huge_int_payload = b'{"modelName":"gemini-4-neon-xhigh","n":' + (b"9" * 10_000) + b"}"
        res_huge = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-invocation"],
            input=huge_int_payload,
            env=env,
            capture_output=True,
            check=False,
            timeout=5,
        )
        assert res_huge.returncode == 0
        parsed_huge = _as_str_dict(json.loads(res_huge.stdout.decode("utf-8")))
        assert parsed_huge.get("terminationBehavior") == "terminate"

        res_sub_coerce = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-tool-use-invoke-subagent"],
            input=(
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"flash"}}}'
            ),
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_sub_coerce.returncode == 0
        assert json.loads(res_sub_coerce.stdout.decode("utf-8")) == {
            "decision": "allow",
            "overwrite": {"Model": "inherit"},
        }

        res_empty_subagents = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-tool-use-invoke-subagent"],
            input=(
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Role":"Check","Prompt":"Open","Subagents":[]}}}'
            ),
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_empty_subagents.returncode == 0
        assert json.loads(res_empty_subagents.stdout.decode("utf-8")) == {
            "decision": "allow",
            "overwrite": {"Model": "inherit"},
        }

        res_overflow_float = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-tool-use-invoke-subagent"],
            input=(
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"invoke_subagent",'
                b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash","x":1e999}]}}}'
            ),
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_overflow_float.returncode == 0

        parsed_overflow = _as_str_dict(
            json.loads(
                res_overflow_float.stdout.decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
        )
        _assert_intended_deny(parsed_overflow, "Non-finite JSON number")

        res_lone_surrogate = subprocess.run(
            [interp, "-I", str(GUARD_SCRIPT_PATH), "pre-tool-use-invoke-subagent"],
            input=(
                b'{"hookEventName":"PreToolUse",'
                b'"toolCall":{"name":"invoke_subagent",'
                b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash",'
                b'"Prompt":"hi \\ud800"}]}}}'
            ),
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res_lone_surrogate.returncode == 0
        _assert_intended_deny(
            _assert_strict_utf8_json_bytes(res_lone_surrogate.stdout),
            "Unpaired UTF-16 surrogate",
        )


def test_plugin_manifest_schema_and_assets() -> None:
    """Verify plugin.json, assets/logo.svg, and rules/AGENTS.md meet Antigravity plugin spec."""
    manifest = _load_json_dict(PLUGIN_JSON_PATH)
    unknown_keys = set(manifest.keys()) - ALLOWED_PLUGIN_JSON_KEYS
    assert unknown_keys == set(), f"Unknown plugin.json keys: {unknown_keys}"

    assert manifest["$schema"] == "https://antigravity.google/schemas/v1/plugin.json"
    assert manifest["name"] == "single-agy-model"
    assert manifest["displayName"] == "Single AGY Model"
    version = manifest["version"]
    assert isinstance(version, str)
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"Expected SemVer version, got {version!r}"
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pyproject_match = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', pyproject_text)
    assert pyproject_match is not None, "Missing version in pyproject.toml"
    assert version == pyproject_match.group(1), (
        f"plugin.json version {version!r} != pyproject.toml version {pyproject_match.group(1)!r}"
    )
    assert manifest["license"] == "MIT"
    assert manifest["logo"] == "assets/logo.svg"
    assert isinstance(manifest["repository"], str)
    assert manifest["repository"].startswith("https://")
    assert isinstance(manifest["homepage"], str)
    assert manifest["homepage"].startswith("https://")

    prompts = _as_obj_list(manifest["suggestedPrompts"])
    assert len(prompts) == 3
    for prompt in prompts:
        assert isinstance(prompt, str)
        assert prompt.strip() != ""

    assert LOGO_SVG_PATH.is_file()
    svg_root = ET.fromstring(LOGO_SVG_PATH.read_text(encoding="utf-8"))  # noqa: S314 — static repo SVG
    assert svg_root.tag.endswith("svg")
    view_box = svg_root.attrib.get("viewBox", "")
    parts = [float(part) for part in view_box.split()]
    assert len(parts) == 4
    assert parts[2] == parts[3]
    assert parts[2] >= 128.0

    assert not (REPO_ROOT / "AGENTS.md").exists()
    assert RULES_AGENTS_PATH.is_file()
    rules_text = RULES_AGENTS_PATH.read_text(encoding="utf-8")
    assert not rules_text.startswith("---")
    assert "single-agy-model/config.json" in rules_text


def test_guard_script_executable_and_stdlib_only() -> None:
    """Verify scripts/model_guard.py is 0755 executable and imports only Python 3.9 stdlib."""
    mode = stat.S_IMODE(GUARD_SCRIPT_PATH.stat().st_mode)
    assert mode & stat.S_IXUSR
    assert mode & stat.S_IXGRP
    assert mode & stat.S_IXOTH

    source = GUARD_SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(GUARD_SCRIPT_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])

    assert imported <= PY39_STDLIB_MODULES, f"Unexpected imports: {imported - PY39_STDLIB_MODULES}"


def test_zero_hardcoded_model_defaults_in_runtime_files() -> None:
    """Runtime files hardcode no model/effort strings; default_config.json is the SSOT seed."""
    assert DEFAULT_CONFIG_PATH.is_file()
    assert not DEFAULT_CONFIG_PATH.is_symlink()
    seed_bytes = guard.read_config_bytes(DEFAULT_CONFIG_PATH)
    parsed_seed = guard.parse_config_bytes(seed_bytes, DEFAULT_CONFIG_PATH)

    seed_tokens = [
        tok.lower()
        for tok in (parsed_seed.model, parsed_seed.effort, parsed_seed.allowed_slug)
        if tok is not None
    ]
    forbidden_tokens = tuple(dict.fromkeys((*FORBIDDEN_RUNTIME_DEFAULTS, *seed_tokens)))

    for path in (GUARD_SCRIPT_PATH, HOOKS_JSON_PATH, PLUGIN_JSON_PATH, RULES_AGENTS_PATH):
        lowered = path.read_text(encoding="utf-8").lower()
        for forbidden in forbidden_tokens:
            assert forbidden not in lowered, f"Hardcoded default '{forbidden}' found in {path}"
        effort_slugs = FORBIDDEN_RUNTIME_EFFORT_SLUG_RE.findall(lowered)
        assert not effort_slugs, f"Hardcoded model-effort slug(s) {effort_slugs!r} found in {path}"

    assert parsed_seed.model == "gemini-4-neon"
    assert parsed_seed.effort == "xhigh"
    assert parsed_seed.allowed_slug == "gemini-4-neon-xhigh"


def _iter_tracked_repo_files() -> list[Path]:
    """Return all tracked repository files via git, falling back to a clean tree walk."""
    git_bin = shutil.which("git")
    if git_bin is not None and (REPO_ROOT / ".git").exists():
        res = subprocess.run(
            [git_bin, "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout:
            return sorted(
                REPO_ROOT / rel
                for raw in res.stdout.split(b"\x00")
                if raw
                for rel in (raw.decode("utf-8"),)
                if (REPO_ROOT / rel).is_file()
            )

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = sorted(name for name in dirnames if name not in FALLBACK_IGNORED_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            if filename in FALLBACK_IGNORED_FILES or filename.endswith((".pyc", ".pyo")):
                continue
            candidate = base / filename
            if candidate.is_file():
                files.append(candidate)
    return sorted(files)


def test_no_hardcoded_local_paths_in_repo() -> None:
    """No tracked repository file contains hardcoded local workstation home paths."""
    files_to_scan = _iter_tracked_repo_files()
    assert len(files_to_scan) >= 15, f"Expected full repository scan, got {len(files_to_scan)}"
    expected_present = {
        PLUGIN_JSON_PATH,
        HOOKS_JSON_PATH,
        GUARD_SCRIPT_PATH,
        README_PATH,
        INTENT_PATH,
        SPEC_PATH,
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / ".github" / "workflows" / "ci.yml",
        Path(__file__).resolve(),
    }
    scanned_set = set(files_to_scan)
    missing = expected_present - scanned_set
    assert not missing, f"Missing expected files: {missing}"

    for path in files_to_scan:
        content = path.read_text(encoding="utf-8")
        assert FORBIDDEN_MACOS_HOME_PREFIX not in content, f"Local macOS path leaked in {path}"
        assert FORBIDDEN_LINUX_HOME_PREFIX not in content, f"Local Linux path leaked in {path}"


def _extract_injected_error_message(response: dict[str, object]) -> str:
    """Extract the single ``injectSteps[0].errorMessage.userMessage`` string from a hook error."""
    steps = _as_obj_list(response.get("injectSteps"))
    assert len(steps) == 1
    step = _as_str_dict(steps[0])
    error_message = _as_str_dict(step.get("errorMessage"))
    user_message = error_message.get("userMessage")
    assert isinstance(user_message, str)
    return user_message


def _extract_deny_reason(response: dict[str, object]) -> str:
    """Assert a PreToolUse ``deny`` decision and return its string ``reason``."""
    assert response.get("decision") == "deny"
    reason = response.get("reason")
    assert isinstance(reason, str)
    return reason


def _reject_json_constant(token: str) -> object:
    """Reject non-RFC8259 JSON constants (NaN, Infinity, -Infinity) in hook stdout."""
    msg = f"Unexpected non-RFC8259 JSON constant: {token}"
    raise ValueError(msg)


def _collect_json_strings(value: object) -> list[str]:
    """Collect every string key and value inside a decoded JSON structure iteratively."""
    strings: list[str] = []
    stack: list[object] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            strings.append(current)
        elif isinstance(current, dict):
            mapping = cast("dict[object, object]", current)
            for key, item in mapping.items():
                stack.append(item)
                stack.append(key)
        elif isinstance(current, list):
            stack.extend(cast("list[object]", current))
    return strings


def _assert_strict_utf8_json_bytes(raw: bytes) -> dict[str, object]:
    """Decode strict UTF-8 JSON rejecting non-RFC8259 constants and unpaired UTF-16 surrogates."""
    text = raw.decode("utf-8", errors="strict")
    parsed: object = json.loads(text, parse_constant=_reject_json_constant)
    for item in _collect_json_strings(parsed):
        encoded = item.encode("utf-8", errors="strict")
        assert encoded.decode("utf-8", errors="strict") == item
    return _as_str_dict(parsed)


def _assert_intended_deny(response: dict[str, object], expected_fragment: str) -> None:
    """Assert a PreToolUse deny came from the intended guard branch, not a fallback wrapper."""
    reason = _extract_deny_reason(response)
    assert FALLBACK_GUARD_ERROR not in reason
    assert UNEXPECTED_GUARD_ERROR not in reason
    assert expected_fragment in reason


def _assert_spec_happy_path_enforcement(
    cmds: tuple[str, str, dict[str, str]],
    *,
    cwd: Path,
    env: dict[str, str],
    xdg_dir: Path,
) -> None:
    """Verify all 4 standalone SPEC commands execute the guard for allow, coerce, and deny."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = cmds
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    res_session = _run_sh(session_cmd, b'{"hookEventName":"SessionStart"}', cwd=cwd, env=env)
    assert res_session.returncode == 0
    assert json.loads(res_session.stdout.decode("utf-8")) == {}
    assert (xdg_dir / "single-agy-model" / "config.json").is_file()

    res_inv_ok = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=cwd,
        env=env,
    )
    assert res_inv_ok.returncode == 0
    assert json.loads(res_inv_ok.stdout.decode("utf-8")) == {}

    res_inv_block = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-high"}',
        cwd=cwd,
        env=env,
    )
    assert res_inv_block.returncode == 0
    inv_block_json = _as_str_dict(json.loads(res_inv_block.stdout.decode("utf-8")))
    assert inv_block_json.get("terminationBehavior") == "terminate"
    inv_block_msg = _extract_injected_error_message(inv_block_json)
    assert FALLBACK_GUARD_ERROR not in inv_block_msg
    assert "'gemini-4-neon-high' is not permitted" in inv_block_msg

    res_swarm_allow = _run_sh(
        swarm_cmd,
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        cwd=cwd,
        env=env,
    )
    assert res_swarm_allow.returncode == 0
    assert json.loads(res_swarm_allow.stdout.decode("utf-8")) == {"decision": "allow"}

    res_swarm_deny = _run_sh(
        swarm_cmd,
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"model":"flash"}}}',
        cwd=cwd,
        env=env,
    )
    assert res_swarm_deny.returncode == 0
    swarm_deny_reason = _extract_deny_reason(
        _as_str_dict(json.loads(res_swarm_deny.stdout.decode("utf-8")))
    )
    assert FALLBACK_GUARD_ERROR not in swarm_deny_reason
    assert "'flash' is not permitted" in swarm_deny_reason

    res_sub_coerce = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"flash"}}}'
        ),
        cwd=cwd,
        env=env,
    )
    assert res_sub_coerce.returncode == 0
    assert json.loads(res_sub_coerce.stdout.decode("utf-8")) == {
        "decision": "allow",
        "overwrite": {"Model": "inherit"},
    }

    res_sub_deny = _run_sh(
        subagent_cmd,
        (
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"gemini-4-neon-high"}}}'
        ),
        cwd=cwd,
        env=env,
    )
    assert res_sub_deny.returncode == 0
    sub_deny_reason = _extract_deny_reason(
        _as_str_dict(json.loads(res_sub_deny.stdout.decode("utf-8")))
    )
    assert FALLBACK_GUARD_ERROR not in sub_deny_reason
    assert "'gemini-4-neon-high' is not permitted" in sub_deny_reason


def _assert_spec_bad_home_fail_closed(
    cmds: tuple[str, str, dict[str, str]],
    *,
    cwd: Path,
    xdg_dir: Path,
    bad_home: str | None,
) -> None:
    """Verify all 4 standalone SPEC commands fail closed via shell guard on invalid HOME."""
    session_cmd, pre_inv_cmd, pre_tool_cmds = cmds
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    bad_env: dict[str, str] = {"PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": str(xdg_dir)}
    if bad_home is not None:
        bad_env["HOME"] = bad_home

    bad_sess = _run_sh(session_cmd, b'{"hookEventName":"SessionStart"}', cwd=cwd, env=bad_env)
    assert bad_sess.returncode == 0
    bad_sess_json = _as_str_dict(json.loads(bad_sess.stdout.decode("utf-8")))
    assert "terminationBehavior" not in bad_sess_json
    assert FALLBACK_GUARD_ERROR in _extract_injected_error_message(bad_sess_json)

    bad_inv = _run_sh(
        pre_inv_cmd,
        b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
        cwd=cwd,
        env=bad_env,
    )
    assert bad_inv.returncode == 0
    bad_inv_json = _as_str_dict(json.loads(bad_inv.stdout.decode("utf-8")))
    assert bad_inv_json.get("terminationBehavior") == "terminate"
    assert FALLBACK_GUARD_ERROR in _extract_injected_error_message(bad_inv_json)

    for tool_cmd, payload in (
        (
            swarm_cmd,
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}',
        ),
        (
            subagent_cmd,
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"inherit"}}}'
            ),
        ),
    ):
        bad_tool = _run_sh(tool_cmd, payload, cwd=cwd, env=bad_env)
        assert bad_tool.returncode == 0
        bad_tool_json = _as_str_dict(json.loads(bad_tool.stdout.decode("utf-8")))
        assert FALLBACK_GUARD_ERROR in _extract_deny_reason(bad_tool_json)


def test_spec_standalone_swarm_hooks_contract(tmp_path: Path) -> None:
    """SPEC standalone .agents/hooks.json snippet is valid JSON and enforces fail-closed."""
    cmds = _extract_spec_standalone_hook_commands()
    session_cmd, pre_inv_cmd, pre_tool_cmds = cmds
    assert set(pre_tool_cmds.keys()) == {"^swarm$", "^invoke_subagent$"}
    swarm_cmd = pre_tool_cmds["^swarm$"]
    subagent_cmd = pre_tool_cmds["^invoke_subagent$"]

    for cmd in (session_cmd, pre_inv_cmd, swarm_cmd, subagent_cmd):
        assert "$HOME/.gemini/config/plugins/single-agy-model/scripts/model_guard.py" in cmd
        assert "${PLUGIN_ROOT}" not in cmd
        assert FORBIDDEN_MACOS_HOME_PREFIX not in cmd
        assert FORBIDDEN_LINUX_HOME_PREFIX not in cmd
        assert "|| printf" in cmd

    assert "session-start" in session_cmd
    assert "pre-invocation" in pre_inv_cmd
    assert "pre-tool-use-swarm" in swarm_cmd
    assert "pre-tool-use-invoke-subagent" in subagent_cmd

    fake_home = tmp_path / "home-root"
    plugins_dir = fake_home / ".gemini" / "config" / "plugins"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "single-agy-model").symlink_to(REPO_ROOT)
    xdg_dir = tmp_path / "xdg"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(fake_home), "XDG_CONFIG_HOME": str(xdg_dir)}

    _assert_spec_happy_path_enforcement(cmds, cwd=tmp_path, env=env, xdg_dir=xdg_dir)

    relative_home = tmp_path / "relative" / "home"
    relative_home.parent.mkdir()
    relative_home.symlink_to(fake_home)
    for bad_home in (None, "", "relative/home"):
        _assert_spec_bad_home_fail_closed(
            cmds,
            cwd=tmp_path,
            xdg_dir=xdg_dir,
            bad_home=bad_home,
        )


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not found on PATH")
def test_spec_standalone_swarm_hooks_shellcheck() -> None:
    """Every standalone .agents/hooks.json command in SPEC.md passes shellcheck -s sh."""
    shellcheck_bin = shutil.which("shellcheck")
    assert shellcheck_bin is not None
    session_cmd, pre_inv_cmd, pre_tool_cmds = _extract_spec_standalone_hook_commands()
    cmds = [session_cmd, pre_inv_cmd, *pre_tool_cmds.values()]
    for cmd in cmds:
        res = subprocess.run(
            [shellcheck_bin, "-s", "sh", "-"],
            input=cmd,
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert res.returncode == 0, f"shellcheck failed:\n{res.stdout}\n{res.stderr}"


def _line_indent(line: str) -> int | None:
    """Return leading space count for non-blank lines, or None for blank lines."""
    if not line.strip():
        return None
    return len(line) - len(line.lstrip(" "))


def _yaml_mapping_bounds(lines: list[str], anchor_idx: int, key_indent: int) -> tuple[int, int]:
    """Return [start, end) line indices for the YAML mapping containing anchor_idx."""
    start = anchor_idx
    while start > 0:
        indent = _line_indent(lines[start - 1])
        if indent is not None and indent < key_indent:
            break
        start -= 1

    end = anchor_idx + 1
    while end < len(lines):
        indent = _line_indent(lines[end])
        if indent is not None and indent < key_indent:
            break
        end += 1
    return start, end


def _extract_release_prepare_run_script() -> str:
    """Extract and dedent the ``run`` block scalar of the ``id: prepare`` step in release.yml."""
    lines = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8").splitlines()
    id_matches = [
        (idx, len(match.group(1)))
        for idx, line in enumerate(lines)
        if (match := re.fullmatch(r"(\s+(?:-\s+)?)id:\s*prepare\s*", line)) is not None
    ]
    assert len(id_matches) == 1, "Expected exactly one 'id: prepare' step in release.yml."
    id_idx, key_indent = id_matches[0]
    step_start, step_end = _yaml_mapping_bounds(lines, id_idx, key_indent)

    run_header = re.compile(rf"^ {{{key_indent}}}run:\s*\|[+-]?\s*$")
    run_indices = [idx for idx in range(step_start, step_end) if run_header.match(lines[idx])]
    assert len(run_indices) == 1, "Expected one 'run: |' block in release.yml prepare step."

    block_lines: list[str] = []
    for line in lines[run_indices[0] + 1 : step_end]:
        indent = _line_indent(line)
        if indent is not None and indent <= key_indent:
            break
        block_lines.append(line)
    return textwrap.dedent("\n".join(block_lines))


def _extract_release_metadata_verifier() -> str:
    """Extract the TAG metadata verification Python heredoc from release.yml's prepare step."""
    prepare_run = _extract_release_prepare_run_script()
    heredocs = list(
        re.finditer(
            r'^TAG="(?:\$TAG|\$\{TAG\})"\s+python3\s+-\s+<<\'([A-Za-z_][A-Za-z0-9_]*)\'\n'
            r"(.*?)\n\1$",
            prepare_run,
            flags=re.MULTILINE | re.DOTALL,
        )
    )
    assert len(heredocs) == 1, (
        "Expected exactly one TAG-only python3 verification heredoc in release.yml prepare step."
    )
    return f"{heredocs[0].group(2)}\n"


def _render_fixture_readme(release_badge: str | None) -> str:
    """Build a realistic README.md fixture with an optional Latest Release badge."""
    badges = [
        (
            "[![CI](https://github.com/rbeauchamp/single-agy-model/actions/workflows/ci.yml/"
            "badge.svg)](https://github.com/rbeauchamp/single-agy-model/actions/workflows/ci.yml)"
        ),
    ]
    if release_badge is not None:
        badges.append(release_badge)
    badges.extend(
        [
            (
                "[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)]"
                "(CONTRIBUTING.md#core-plugin--security-invariants)"
            ),
            "[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)",
        ]
    )
    releases_url = "https://github.com/rbeauchamp/single-agy-model/releases/latest"
    return (
        "# Single AGY Model\n\n"
        + " ".join(badges)
        + f"\n\nSee [GitHub Releases]({releases_url}) for release v1.2.3.\n"
    )


def _write_release_fixture(
    fixture_dir: Path,
    *,
    readme_text: str,
    plugin_version: str = "1.2.3",
    pyproject_version: str = "1.2.3",
) -> None:
    """Populate disposable plugin.json, pyproject.toml, and README.md release fixtures."""
    fixture_dir.mkdir(parents=True, exist_ok=True)
    (fixture_dir / "plugin.json").write_text(
        json.dumps({"name": "single-agy-model", "version": plugin_version}) + "\n",
        encoding="utf-8",
    )
    (fixture_dir / "pyproject.toml").write_text(
        f'[project]\nname = "single-agy-model"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    (fixture_dir / "README.md").write_text(readme_text, encoding="utf-8")


def _run_release_metadata_verifier(
    verifier_script: str,
    *,
    cwd: Path,
    tag: str,
) -> subprocess.CompletedProcess[str]:
    """Execute the extracted release.yml metadata verifier script against cwd."""
    env = dict(os.environ)
    env["TAG"] = tag
    return subprocess.run(
        [sys.executable, "-"],
        input=verifier_script,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )


def test_readme_release_badge_is_static_and_guarded(tmp_path: Path) -> None:
    """README uses a static SemVer release badge enforced by tests and executable release.yml."""
    readme_text = README_PATH.read_text(encoding="utf-8")
    assert "img.shields.io/github/" not in readme_text.lower(), (
        "Avoid dynamic img.shields.io/github/ badges in README.md; GitHub Camo intermittently "
        "returns HTTP 504 on cold API misses."
    )
    badge_pattern = re.compile(
        r"\[!\[Latest Release\]\("
        r"https://img\.shields\.io/badge/release-"
        r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-blue"
        r"\)\]\(https://github\.com/rbeauchamp/single-agy-model/releases/latest\)",
        re.ASCII,
    )
    matches = badge_pattern.findall(readme_text)
    assert len(matches) == 1, (
        "README.md must include exactly one static SemVer Latest Release badge linking to "
        "/releases/latest."
    )
    badge_version = ".".join(matches[0])
    raw_manifest: object = json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw_manifest, dict)
    manifest_data = cast("dict[str, object]", raw_manifest)
    manifest_version = manifest_data.get("version")
    assert isinstance(manifest_version, str)
    assert badge_version == manifest_version, (
        f"README.md static release badge (v{badge_version}) must stay in lockstep with "
        f"plugin.json version ({manifest_version!r}); bump plugin.json, pyproject.toml, and "
        "README.md together in the release-prep PR."
    )

    verifier_script = _extract_release_metadata_verifier()
    tag = "v1.2.3"
    matching_badge = (
        "[![Latest Release](https://img.shields.io/badge/release-v1.2.3-blue)]"
        "(https://github.com/rbeauchamp/single-agy-model/releases/latest)"
    )

    ok_dir = tmp_path / "matching"
    _write_release_fixture(ok_dir, readme_text=_render_fixture_readme(matching_badge))
    ok_res = _run_release_metadata_verifier(verifier_script, cwd=ok_dir, tag=tag)
    assert ok_res.returncode == 0, f"Expected exit 0 for matching metadata:\n{ok_res.stderr}"

    bad_readme_cases: tuple[tuple[str, str | None], ...] = (
        (
            "stale-tag",
            (
                "[![Latest Release](https://img.shields.io/badge/release-v1.1.0-blue)]"
                "(https://github.com/rbeauchamp/single-agy-model/releases/latest)"
            ),
        ),
        (
            "dynamic-shields-github-badge",
            (
                "[![Latest Release]"
                "(https://img.shields.io/github/v/release/rbeauchamp/single-agy-model)]"
                "(https://github.com/rbeauchamp/single-agy-model/releases/latest)"
            ),
        ),
        (
            "wrong-link-target",
            (
                "[![Latest Release](https://img.shields.io/badge/release-v1.2.3-blue)]"
                "(https://github.com/rbeauchamp/single-agy-model/releases)"
            ),
        ),
        ("missing-release-badge", None),
    )
    for case_name, bad_badge in bad_readme_cases:
        case_dir = tmp_path / case_name
        _write_release_fixture(case_dir, readme_text=_render_fixture_readme(bad_badge))
        res = _run_release_metadata_verifier(verifier_script, cwd=case_dir, tag=tag)
        assert res.returncode != 0, f"{case_name}: expected non-zero exit"
        assert "Traceback" not in res.stderr, f"{case_name}: unexpected traceback:\n{res.stderr}"
        assert "README.md" in res.stderr, f"{case_name}: expected README.md error:\n{res.stderr}"
        assert "badge" in res.stderr.lower(), f"{case_name}: expected badge error:\n{res.stderr}"
        assert tag in res.stderr, f"{case_name}: expected tag {tag!r} in error:\n{res.stderr}"

    plugin_mismatch_dir = tmp_path / "plugin-mismatch"
    _write_release_fixture(
        plugin_mismatch_dir,
        readme_text=_render_fixture_readme(matching_badge),
        plugin_version="1.2.2",
    )
    plugin_res = _run_release_metadata_verifier(verifier_script, cwd=plugin_mismatch_dir, tag=tag)
    assert plugin_res.returncode != 0
    assert "Traceback" not in plugin_res.stderr
    assert "plugin.json" in plugin_res.stderr

    pyproject_mismatch_dir = tmp_path / "pyproject-mismatch"
    _write_release_fixture(
        pyproject_mismatch_dir,
        readme_text=_render_fixture_readme(matching_badge),
        pyproject_version="1.2.2",
    )
    pyproject_res = _run_release_metadata_verifier(
        verifier_script,
        cwd=pyproject_mismatch_dir,
        tag=tag,
    )
    assert pyproject_res.returncode != 0
    assert "Traceback" not in pyproject_res.stderr
    assert "pyproject.toml" in pyproject_res.stderr


def _extract_release_archive_packager() -> str:
    """Extract the TAG/DIST_DIR archive packaging Python heredoc from release.yml's prepare step."""
    prepare_run = _extract_release_prepare_run_script()
    heredocs = list(
        re.finditer(
            r'^TAG="(?:\$TAG|\$\{TAG\})"\s+DIST_DIR="(?:\$DIST_DIR|\$\{DIST_DIR\})"\s+'
            r"python3\s+-\s+<<'([A-Za-z_][A-Za-z0-9_]*)'\n"
            r"(.*?)\n\1$",
            prepare_run,
            flags=re.MULTILINE | re.DOTALL,
        )
    )
    assert len(heredocs) == 1, (
        "Expected exactly one TAG/DIST_DIR python3 archive packaging heredoc in release.yml "
        "prepare step."
    )
    return f"{heredocs[0].group(2)}\n"


def _run_release_archive_packager(
    packager_script: str,
    *,
    cwd: Path,
    dist_dir: Path,
    tag: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the extracted release.yml archive packager script against cwd."""
    dist_dir.mkdir(parents=True, exist_ok=True)
    run_env = dict(os.environ if env is None else env)
    run_env["TAG"] = tag
    run_env["DIST_DIR"] = str(dist_dir)
    return subprocess.run(
        [sys.executable, "-"],
        input=packager_script,
        cwd=cwd,
        env=run_env,
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )


def _extract_relative_markdown_targets(path: Path) -> set[str]:
    """Extract normalized repo-relative Markdown link targets outside code blocks and spans."""
    text = path.read_text(encoding="utf-8")
    stripped = re.sub(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$", "", text)
    stripped = re.sub(r"`[^`\n]+`", "", stripped)
    raw_targets = [
        match.group(1)
        for match in re.finditer(r"\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)", stripped)
    ]
    for ref_match in re.finditer(
        r"(?m)^[ \t]{0,3}\[[^\]]+\]:\s*(?:<([^>\s]+)>|(\S+))",
        stripped,
    ):
        ref_target = ref_match.group(1) or ref_match.group(2)
        if ref_target is not None:
            raw_targets.append(ref_target)

    targets: set[str] = set()
    for candidate in raw_targets:
        raw = (
            candidate[1:-1] if candidate.startswith("<") and candidate.endswith(">") else candidate
        )
        if not raw or raw.startswith("#") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
            continue
        rel = raw.split("#", 1)[0].split("?", 1)[0].removeprefix("./")
        if rel:
            targets.add(rel)
    return targets


def _git_ls_tracked_paths(repo_dir: Path, paths: tuple[str, ...] = ()) -> set[str]:
    """Return tracked repo-relative POSIX paths from git ls-files -z."""
    git_bin = shutil.which("git")
    assert git_bin is not None, "git binary must be on PATH for release packaging contract tests."
    assert (repo_dir / ".git").exists(), f"Expected git repository at {repo_dir}"
    cmd = [git_bin, "ls-files", "-z"]
    if paths:
        cmd.extend(["--", *paths])
    res = subprocess.run(cmd, cwd=repo_dir, capture_output=True, check=False, timeout=15)
    assert res.returncode == 0, res.stderr.decode("utf-8", errors="replace")
    return {raw.decode("utf-8") for raw in res.stdout.split(b"\x00") if raw}


def _inspect_release_archive(
    archive_path: Path,
    *,
    prefix: str,
    expected_mtime: int,
) -> dict[str, tuple[int, bytes]]:
    """Inspect a release .tar.gz archive, checking normalized metadata and returning file blobs."""
    raw_gzip = archive_path.read_bytes()
    assert raw_gzip[:2] == b"\x1f\x8b", f"{archive_path} is not a gzip archive"
    assert raw_gzip[4:8] == b"\x00\x00\x00\x00", (
        f"Expected deterministic gzip header mtime=0 in {archive_path}"
    )

    with tarfile.open(archive_path, mode="r:gz") as tf:
        members = tf.getmembers()
        assert members, f"Release archive {archive_path} is empty"
        member_names = [member.name for member in members]
        assert len(member_names) == len(set(member_names)), (
            f"Release archive {archive_path} contains duplicate member entries"
        )
        for member in members:
            assert member.isdir() or member.isfile(), f"Unexpected member type: {member.name!r}"
            assert member.uid == 0
            assert member.gid == 0
            assert member.uname == ""
            assert member.gname == ""
            assert member.mtime == expected_mtime

        file_members = {member.name: member for member in members if member.isfile()}
        dir_names = {member.name for member in members if member.isdir()}
        assert file_members, f"Release archive {archive_path} contains no files"

        files: dict[str, tuple[int, bytes]] = {}
        expected_dirs: set[str] = {prefix}
        member_prefix = f"{prefix}/"
        for member_name, member in file_members.items():
            assert member_name.startswith(member_prefix), f"Unexpected member path: {member_name!r}"
            rel = member_name.removeprefix(member_prefix)
            parts = Path(rel).parts[:-1]
            for idx in range(1, len(parts) + 1):
                expected_dirs.add("/".join((prefix, *parts[:idx])))
            extracted = tf.extractfile(member)
            assert extracted is not None
            files[rel] = (member.mode, extracted.read())

        assert dir_names == expected_dirs
        return files


def _isolated_git_env(home_dir: Path) -> dict[str, str]:
    """Build an isolated environment for disposable test git commits without host git config."""
    home_dir.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Release Packager Test",
        "GIT_AUTHOR_EMAIL": "release-test@example.com",
        "GIT_COMMITTER_NAME": "Release Packager Test",
        "GIT_COMMITTER_EMAIL": "release-test@example.com",
        "GIT_AUTHOR_DATE": DISPOSABLE_COMMIT_ISO,
        "GIT_COMMITTER_DATE": DISPOSABLE_COMMIT_ISO,
    }


def _init_disposable_release_git_repo(
    repo_dir: Path,
    *,
    git_env: dict[str, str],
    omit: frozenset[str] = frozenset(),
    symlink_entries: dict[str, str] | None = None,
) -> None:
    """Create a realistic disposable git repo for release packager positive and negative checks."""
    git_bin = shutil.which("git")
    assert git_bin is not None, "git binary must be on PATH for release packaging contract tests."
    repo_dir.mkdir(parents=True, exist_ok=True)
    symlinks = {} if symlink_entries is None else symlink_entries
    dist_tracked = _git_ls_tracked_paths(REPO_ROOT, (*DISTRIBUTABLE_FILES, *DISTRIBUTABLE_DIRS))
    realistic_repo_only = (
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
        "pyproject.toml",
        "tools/check_test_assertions.py",
    )
    for rel in sorted(dist_tracked | set(realistic_repo_only)):
        if rel in omit or rel in symlinks:
            continue
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)

    for rel, link_target in symlinks.items():
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(link_target)

    for git_args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"],
    ):
        res = subprocess.run(
            [git_bin, *git_args],
            cwd=repo_dir,
            env=git_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert res.returncode == 0, f"git {git_args} failed:\n{res.stdout}\n{res.stderr}"


def test_release_archive_packages_spec_and_readme_links(tmp_path: Path) -> None:
    """Release workflow archives INTENT.md, SPEC.md, distributable doc links, and E2E staging."""
    git_bin = shutil.which("git")
    assert git_bin is not None
    all_tracked = _git_ls_tracked_paths(REPO_ROOT)

    readme_targets = _extract_relative_markdown_targets(README_PATH)
    assert {"INTENT.md", "SPEC.md", "LICENSE"} <= readme_targets
    for target in sorted(readme_targets):
        assert target in all_tracked, f"README.md link target {target!r} is not tracked in git"
        target_path = REPO_ROOT / target
        assert target_path.is_file()
        assert not target_path.is_symlink()

    spec_targets = _extract_relative_markdown_targets(SPEC_PATH)
    assert {
        "INTENT.md",
        "README.md",
        "hooks.json",
        "scripts/model_guard.py",
        "rules/AGENTS.md",
    } <= spec_targets
    intent_targets = _extract_relative_markdown_targets(INTENT_PATH)
    assert {"README.md", "SPEC.md"} <= intent_targets
    expected_readme_dist = readme_targets - REPO_ONLY_COMMUNITY_DOCS
    assert {"INTENT.md", "SPEC.md"} <= expected_readme_dist

    packager_script = _extract_release_archive_packager()
    tag = "v1.2.3"
    prefix = f"single-agy-model-{tag}"
    dist_first = tmp_path / "dist-first"
    dist_second = tmp_path / "dist-second"

    res_first = _run_release_archive_packager(
        packager_script,
        cwd=REPO_ROOT,
        dist_dir=dist_first,
        tag=tag,
    )
    assert res_first.returncode == 0, f"Packager failed:\n{res_first.stderr}"
    assert res_first.stderr == ""

    res_second = _run_release_archive_packager(
        packager_script,
        cwd=REPO_ROOT,
        dist_dir=dist_second,
        tag=tag,
    )
    assert res_second.returncode == 0, f"Second packager run failed:\n{res_second.stderr}"

    archive_first = dist_first / f"{prefix}.tar.gz"
    archive_second = dist_second / f"{prefix}.tar.gz"
    checksums_first = dist_first / "SHA256SUMS.txt"
    checksums_second = dist_second / "SHA256SUMS.txt"
    archive_bytes = archive_first.read_bytes()
    assert archive_bytes == archive_second.read_bytes()
    assert checksums_first.read_text(encoding="utf-8") == checksums_second.read_text(
        encoding="utf-8"
    )
    expected_digest = hashlib.sha256(archive_bytes).hexdigest()
    assert checksums_first.read_text(encoding="utf-8") == f"{expected_digest}  {prefix}.tar.gz\n"

    head_epoch_raw = subprocess.check_output(
        [git_bin, "log", "-1", "--format=%ct", "HEAD"],
        cwd=REPO_ROOT,
        text=True,
        timeout=15,
    ).strip()
    archived_files = _inspect_release_archive(
        archive_first,
        prefix=prefix,
        expected_mtime=int(head_epoch_raw),
    )

    expected_e2e_payload = _git_ls_tracked_paths(
        REPO_ROOT,
        (*DISTRIBUTABLE_FILES, *DISTRIBUTABLE_DIRS),
    )
    assert {"INTENT.md", "SPEC.md"} <= set(DISTRIBUTABLE_FILES)
    archived_keys = set(archived_files.keys())
    assert archived_keys == expected_e2e_payload
    assert {"INTENT.md", "SPEC.md"} <= archived_keys
    assert (expected_readme_dist | intent_targets | spec_targets) <= archived_keys
    assert REPO_ONLY_COMMUNITY_DOCS.isdisjoint(archived_keys)

    for rel_path, (mode, content) in archived_files.items():
        expected_mode = 0o755 if rel_path == "scripts/model_guard.py" else 0o644
        assert mode == expected_mode, f"Unexpected mode {oct(mode)} for archived {rel_path}"
        assert content == (REPO_ROOT / rel_path).read_bytes()


def test_release_archive_packager_rejects_missing_or_symlinked_spec(tmp_path: Path) -> None:
    """Extracted release.yml packager fails closed when INTENT.md or SPEC.md is missing/symlink."""
    packager_script = _extract_release_archive_packager()
    git_env = _isolated_git_env(tmp_path / "git-home")
    tag = "v1.2.3"
    prefix = f"single-agy-model-{tag}"

    valid_repo = tmp_path / "valid-repo"
    _init_disposable_release_git_repo(valid_repo, git_env=git_env)
    valid_dist = tmp_path / "valid-dist"
    valid_res = _run_release_archive_packager(
        packager_script,
        cwd=valid_repo,
        dist_dir=valid_dist,
        tag=tag,
        env=git_env,
    )
    assert valid_res.returncode == 0, f"Baseline fixture failed:\n{valid_res.stderr}"
    valid_files = _inspect_release_archive(
        valid_dist / f"{prefix}.tar.gz",
        prefix=prefix,
        expected_mtime=DISPOSABLE_COMMIT_EPOCH,
    )
    assert "INTENT.md" in valid_files
    assert "SPEC.md" in valid_files
    assert REPO_ONLY_COMMUNITY_DOCS.isdisjoint(valid_files.keys())
    assert "pyproject.toml" not in valid_files
    assert "tools/check_test_assertions.py" not in valid_files

    for required_doc in ("INTENT.md", "SPEC.md"):
        slug = required_doc.lower().replace(".", "-")
        missing_repo = tmp_path / f"missing-{slug}-repo"
        _init_disposable_release_git_repo(
            missing_repo,
            git_env=git_env,
            omit=frozenset({required_doc}),
        )
        missing_dist = tmp_path / f"missing-{slug}-dist"
        missing_res = _run_release_archive_packager(
            packager_script,
            cwd=missing_repo,
            dist_dir=missing_dist,
            tag=tag,
            env=git_env,
        )
        assert missing_res.returncode != 0
        assert "Traceback" not in missing_res.stderr
        assert "Missing required distributable file" in missing_res.stderr
        assert required_doc in missing_res.stderr
        assert not (missing_dist / f"{prefix}.tar.gz").exists()

        symlink_repo = tmp_path / f"symlink-{slug}-repo"
        _init_disposable_release_git_repo(
            symlink_repo,
            git_env=git_env,
            symlink_entries={required_doc: "README.md"},
        )
        symlink_dist = tmp_path / f"symlink-{slug}-dist"
        symlink_res = _run_release_archive_packager(
            packager_script,
            cwd=symlink_repo,
            dist_dir=symlink_dist,
            tag=tag,
            env=git_env,
        )
        assert symlink_res.returncode != 0
        assert "Traceback" not in symlink_res.stderr
        assert required_doc in symlink_res.stderr
        assert "not a regular file" in symlink_res.stderr
        assert not (symlink_dist / "SHA256SUMS.txt").exists()
