# Copyright (c) 2026 Richard Beauchamp
"""Unit, config-SSOT, adversarial edge-case, binary stdin, and CLI tests for model_guard."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path
from typing import cast

import model_guard as guard
import pytest


class _FailingBinaryStream(io.BytesIO):
    """Binary stream whose read() raises OSError to verify fail-closed handling."""

    def read(self, size: int | None = -1) -> bytes:
        """Raise OSError unconditionally."""
        del size
        msg = "simulated broken stdin"
        raise OSError(msg)


class _ShortReadStream(io.BytesIO):
    """Binary stream returning at most 16 bytes per read() call to simulate pipe short reads."""

    _MAX_CHUNK = 16

    def read(self, size: int | None = -1) -> bytes:
        """Return at most 16 bytes per invocation."""
        limit = self._MAX_CHUNK if size is None or size < 0 else min(size, self._MAX_CHUNK)
        return super().read(limit)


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


def _write_config(
    base_dir: Path,
    content: str | bytes,
    *,
    filename: str = "config.json",
) -> Path:
    """Write a temporary SSOT config file under base_dir/single-agy-model/."""
    cfg_dir = base_dir / "single-agy-model"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / filename
    if isinstance(content, bytes):
        cfg_path.write_bytes(content)
    else:
        cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def _assert_pre_invocation_blocked(
    response: guard.PreInvocationAllowResponse | guard.PreInvocationBlockResponse,
) -> str:
    """Assert that a PreInvocation response terminates execution with an error step."""
    raw = _as_str_dict(response)
    assert raw.get("terminationBehavior") == "terminate"
    inject_steps = _as_obj_list(raw.get("injectSteps"))
    assert len(inject_steps) == 1
    step = _as_str_dict(inject_steps[0])
    err = _as_str_dict(step.get("errorMessage"))
    user_msg = err.get("userMessage")
    assert isinstance(user_msg, str)
    assert "Blocked by single-agy-model:" in user_msg
    return user_msg


def _assert_swarm_denied(
    response: guard.PreToolUseAllowResponse | guard.PreToolUseDenyResponse,
) -> str:
    """Assert that a PreToolUse response denies execution with a reason."""
    raw = _as_str_dict(response)
    assert raw.get("decision") == "deny"
    reason = raw.get("reason")
    assert isinstance(reason, str)
    assert "Blocked by single-agy-model:" in reason
    return reason


# --- XDG Config Resolution Tests ---


def test_resolve_config_path_uses_absolute_xdg_config_home(tmp_path: Path) -> None:
    """Absolute XDG_CONFIG_HOME selects ${XDG_CONFIG_HOME}/single-agy-model/config.json."""
    xdg_dir = tmp_path / "xdg"
    resolved = guard.resolve_config_path(
        env={"XDG_CONFIG_HOME": str(xdg_dir)},
        home_dir=tmp_path / "home",
    )
    assert resolved == xdg_dir / "single-agy-model" / "config.json"


@pytest.mark.parametrize(
    "xdg_value",
    [
        "",
        "   ",
        "relative/config",
        "./config",
        "../config",
        "/abs/with/\x00/nul",
    ],
)
def test_resolve_config_path_ignores_empty_relative_or_invalid_xdg(
    tmp_path: Path,
    xdg_value: str,
) -> None:
    """Empty, relative, or NUL-containing XDG_CONFIG_HOME falls back to ~/.config."""
    fake_home = tmp_path / "home"
    resolved = guard.resolve_config_path(
        env={"XDG_CONFIG_HOME": xdg_value},
        home_dir=fake_home,
    )
    assert resolved == fake_home / ".config" / "single-agy-model" / "config.json"


def test_resolve_config_path_defaults_to_home_dot_config(tmp_path: Path) -> None:
    """Unset XDG_CONFIG_HOME resolves to ~/.config/single-agy-model/config.json."""
    fake_home = tmp_path / "home"
    resolved = guard.resolve_config_path(env={}, home_dir=fake_home)
    assert resolved == fake_home / ".config" / "single-agy-model" / "config.json"


def test_resolve_config_path_uses_absolute_env_home(tmp_path: Path) -> None:
    """Absolute HOME in custom env is respected without falling through to os.environ."""
    abs_home = tmp_path / "custom-home"
    resolved = guard.resolve_config_path(env={"HOME": str(abs_home)})
    assert resolved == abs_home / ".config" / "single-agy-model" / "config.json"


@pytest.mark.parametrize(
    "bad_home",
    [
        "",
        ".",
        "relative/home",
        "./home",
        "../home",
        "/abs/with/\x00/nul",
    ],
)
def test_resolve_config_path_rejects_empty_relative_or_nul_home(bad_home: str) -> None:
    """Empty, relative, or NUL-containing HOME fails closed instead of reading CWD."""
    with pytest.raises(guard.ConfigError, match="Invalid HOME"):
        guard.resolve_config_path(env={"HOME": bad_home})


def test_resolve_config_path_rejects_relative_home_dir() -> None:
    """Relative explicit home_dir fails closed."""
    with pytest.raises(guard.ConfigError, match="Invalid home_dir"):
        guard.resolve_config_path(env={}, home_dir=Path("relative/home"))


# --- SSOT Config Parsing & File-Handling Tests ---


@pytest.mark.parametrize(
    ("model", "effort", "expected_slug"),
    [
        ("gemini-4-neon", "xhigh", "gemini-4-neon-xhigh"),
        ("gemini-4-neon", "high", "gemini-4-neon-high"),
        ("gemini-3.8-flash", "low", "gemini-3.8-flash-low"),
        ("gemini-5-nova", "ultra_2", "gemini-5-nova-ultra_2"),
        ("gemini-pro-orchestrator", None, "gemini-pro-orchestrator"),
        ("custom.model_v2", None, "custom.model_v2"),
    ],
)
def test_load_config_valid_models_and_efforts(
    tmp_path: Path,
    model: str,
    effort: str | None,
    expected_slug: str,
) -> None:
    """Valid SSOT configs derive '<model>-<effort>' or '<model>' when effort is null."""
    cfg_path = _write_config(tmp_path, json.dumps({"model": model, "effort": effort}))
    cfg = guard.load_config(config_path=cfg_path)
    assert cfg.model == model
    assert cfg.effort == effort
    assert cfg.allowed_slug == expected_slug
    assert cfg.config_path == cfg_path


def test_load_config_follows_symlink_to_regular_file(tmp_path: Path) -> None:
    """Symlinks pointing to a regular config file (dotfiles managers) are supported."""
    real_file = tmp_path / "dotfiles" / "single-agy-model.json"
    real_file.parent.mkdir(parents=True)
    real_file.write_text('{"model": "gemini-4-neon", "effort": "xhigh"}\n', encoding="utf-8")

    link_dir = tmp_path / "xdg" / "single-agy-model"
    link_dir.mkdir(parents=True)
    link_path = link_dir / "config.json"
    link_path.symlink_to(real_file)

    cfg = guard.load_config(env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert cfg.allowed_slug == "gemini-4-neon-xhigh"


def test_load_config_missing_file_fails_closed_with_actionable_snippet(tmp_path: Path) -> None:
    """Missing config raises ConfigError naming the resolved path and 4-line JSON snippet."""
    missing = tmp_path / "single-agy-model" / "config.json"
    with pytest.raises(guard.ConfigError) as exc_info:
        guard.load_config(config_path=missing)
    msg = str(exc_info.value)
    assert str(missing) in msg
    assert '"model": "<model-slug>"' in msg
    assert '"effort": "<effort-or-null>"' in msg


def test_load_config_rejects_broken_symlink(tmp_path: Path) -> None:
    """Dangling symlink fails closed with ConfigError."""
    cfg_dir = tmp_path / "single-agy-model"
    cfg_dir.mkdir(parents=True)
    link = cfg_dir / "config.json"
    link.symlink_to(tmp_path / "does-not-exist.json")
    with pytest.raises(guard.ConfigError, match="not found"):
        guard.load_config(config_path=link)


def test_load_config_rejects_directory_at_config_path(tmp_path: Path) -> None:
    """Directory placed at config.json fails closed as non-regular file."""
    dir_as_config = tmp_path / "single-agy-model" / "config.json"
    dir_as_config.mkdir(parents=True)
    with pytest.raises(guard.ConfigError, match=r"not a regular file|Is a directory"):
        guard.load_config(config_path=dir_as_config)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo not available on this platform")
def test_load_config_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    """FIFO (named pipe) at config.json is rejected immediately without hanging."""
    cfg_dir = tmp_path / "single-agy-model"
    cfg_dir.mkdir(parents=True)
    fifo_path = cfg_dir / "config.json"
    os.mkfifo(fifo_path)
    with pytest.raises(guard.ConfigError, match="not a regular file"):
        guard.load_config(config_path=fifo_path)


def test_load_config_rejects_oversized_file(tmp_path: Path) -> None:
    """Config files larger than 64 KiB fail closed cleanly."""
    padding = "a" * (guard.MAX_CONFIG_BYTES + 10)
    cfg_path = _write_config(
        tmp_path,
        f'{{"model": "{padding}", "effort": "xhigh"}}',
    )
    with pytest.raises(guard.ConfigError, match="limit"):
        guard.load_config(config_path=cfg_path)


@pytest.mark.parametrize(
    ("raw_config", "expected_fragment"),
    [
        (b"", "empty"),
        (b"   \n", "not valid JSON"),
        (b"{not json", "not valid JSON"),
        (b"\xff\xfe\x80", "not valid UTF-8"),
        (b'\xef\xbb\xbf{"model":"gemini-4-neon","effort":"xhigh"}', "not valid JSON"),
        (b"[]", "JSON object"),
        (b"null", "JSON object"),
        (b'{"model":"a","model":"b","effort":"xhigh"}', "Duplicate JSON key"),
        (b'{"model":"gemini-4-neon","effort":NaN}', "Non-standard JSON constant"),
        (b'{"model":"gemini-4-neon","effort":"xhigh","extra":true}', "unknown key"),
        (b'{"model":"gemini-4-neon"}', "missing required key"),
        (b'{"effort":"xhigh"}', "missing required key"),
        (b"{}", "missing required key"),
        (b'{"model":"","effort":"xhigh"}', "Config 'model'"),
        (b'{"model":"Gemini-4-Neon","effort":"xhigh"}', "Config 'model'"),
        (b'{"model":"-gemini-4-neon","effort":"xhigh"}', "Config 'model'"),
        (b'{"model":"gemini-4-neon ","effort":"xhigh"}', "Config 'model'"),
        (b'{"model":"gemini-4-neon\\n","effort":"xhigh"}', "Config 'model'"),
        (b'{"model":123,"effort":"xhigh"}', "Config 'model'"),
        (b'{"model":null,"effort":"xhigh"}', "Config 'model'"),
        (b'{"model":"gemini-4-neon","effort":""}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon","effort":"XHigh"}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon","effort":"high.1"}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon","effort":"xhigh\\n"}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon","effort":true}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon","effort":1}', "Config 'effort'"),
        (b'{"model":"gemini-4-neon-xhigh","effort":"xhigh"}', "already ends with '-xhigh'"),
    ],
)
def test_load_config_rejects_invalid_configs(
    tmp_path: Path,
    raw_config: bytes,
    expected_fragment: str,
) -> None:
    """Every schema, encoding, duplicate-key, and double-effort violation fails closed."""
    cfg_path = _write_config(tmp_path, raw_config)
    with pytest.raises(guard.ConfigError) as exc_info:
        guard.load_config(config_path=cfg_path)
    msg = str(exc_info.value)
    assert expected_fragment in msg
    assert str(cfg_path) in msg
    assert '"model": "<model-slug>"' in msg


# --- PreInvocation Evaluation Tests ---


def test_pre_invocation_allows_exact_configured_slug() -> None:
    """Exact configured model slug is allowed with empty response."""
    payload: dict[str, object] = {
        "hookEventName": "PreInvocation",
        "modelName": "gemini-4-neon-xhigh",
        "invocationNum": 1,
        "conversationId": "conv-123",
    }
    assert guard.evaluate_pre_invocation(payload, "gemini-4-neon-xhigh") == {}
    assert guard.evaluate_pre_invocation({"modelName": "custom-fixed"}, "custom-fixed") == {}


@pytest.mark.parametrize(
    "disallowed_model",
    [
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
        "gemini-4-argon-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-3.8-flash-high",
        "flash",
        "flash_lite",
        "pro",
        "auto",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "claude-opus-5-5-low",
        "claude-sonnet-5-5-low",
        "gpt-oss-120b-medium",
        "Gemini 4 Neon (XHigh)",
        "",
        " ",
        "\t",
        "\n",
        " gemini-4-neon-xhigh",
        "gemini-4-neon-xhigh ",
        "gemini-4-neon-xhigh\n",
        "gemini-4-neon-xhigh\u00a0",
        "Gemini-4-Neon-XHigh",
        "GEMINI-4-NEON-XHIGH",
        "gemini-4-neon-xhigh-2",
        "x-gemini-4-neon-xhigh",
        "gemini-4-neon-xhigh\x00",
        "g\u0435mini-4-neon-xhigh",
        "gemini\u20104-neon-xhigh",
        "gemini-4-neon-xhigh\u200b",
    ],
)
def test_pre_invocation_blocks_disallowed_models(disallowed_model: str) -> None:
    """Every modelName other than exact configured slug must fail closed."""
    resp = guard.evaluate_pre_invocation(
        {"hookEventName": "PreInvocation", "modelName": disallowed_model},
        "gemini-4-neon-xhigh",
    )
    msg = _assert_pre_invocation_blocked(resp)
    assert "gemini-4-neon-xhigh" in msg


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"hookEventName": "PreInvocation"},
        {"modelName": None},
        {"modelName": 123},
        {"modelName": True},
        {"modelName": False},
        {"modelName": ["gemini-4-neon-xhigh"]},
        {"modelName": {"slug": "gemini-4-neon-xhigh"}},
        {"hookEventName": "PreToolUse", "modelName": "gemini-4-neon-xhigh"},
        {"hookEventName": "PostInvocation", "modelName": "gemini-4-neon-xhigh"},
        {"hookEventName": "", "modelName": "gemini-4-neon-xhigh"},
        {"hookEventName": None, "modelName": "gemini-4-neon-xhigh"},
        {"hookEventName": 42, "modelName": "gemini-4-neon-xhigh"},
        None,
        [],
        "gemini-4-neon-xhigh",
        42,
        True,
    ],
)
def test_pre_invocation_blocks_malformed_payloads(bad_payload: object) -> None:
    """Missing, non-string, non-dict, or wrong-event payloads must fail closed."""
    resp = guard.evaluate_pre_invocation(bad_payload, "gemini-4-neon-xhigh")
    _assert_pre_invocation_blocked(resp)


def test_pre_invocation_escapes_and_bounds_untrusted_model_value() -> None:
    """Control characters, non-ASCII, and huge strings are safely escaped and bounded."""
    ansi_value = "\x1b[31m" + ("a" * 500)
    resp = guard.evaluate_pre_invocation({"modelName": ansi_value}, "gemini-4-neon-xhigh")
    msg = _assert_pre_invocation_blocked(resp)
    assert "\x1b" not in msg
    assert "\\x1b" in msg
    assert "truncated" in msg
    assert len(msg) < 400


# --- PreToolUse(swarm) Evaluation Tests ---


@pytest.mark.parametrize(
    "args",
    [
        {"action": "add", "name": "worker", "brief": "do work"},
        {"action": "add", "name": "worker", "brief": "do work", "model": None},
        {"action": "add", "name": "worker", "brief": "do work", "model": ""},
        {"action": "add", "name": "worker", "brief": "do work", "model": "gemini-4-neon-xhigh"},
        {"action": "model", "name": "worker", "model": "gemini-4-neon-xhigh"},
        {"action": "model", "name": "worker", "model": ""},
        {"action": "model", "name": "worker"},
        {"action": "status"},
        {"action": "models", "all": True},
        {"action": "kill", "name": "worker"},
        {"action": "title", "title": "My Swarm"},
    ],
)
def test_pre_tool_use_swarm_allows_inherited_and_exact_slug(args: dict[str, object]) -> None:
    """Swarm calls with omitted/null/empty or exact configured slug return decision=allow."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_01",
            "name": "swarm",
            "args": args,
        },
    }
    resp = guard.evaluate_pre_tool_use_swarm(payload, "gemini-4-neon-xhigh")
    assert resp == {"decision": "allow"}
    assert str(resp["decision"]) != "auto_approve"


@pytest.mark.parametrize(
    "bad_model",
    [
        # Display names MUST be denied (no hardcoded display-name table)
        "Gemini 4 Neon (XHigh)",
        "Gemini 4 Neon (High)",
        # Other models & effort tiers
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-carbon-high",
        "gemini-4-argon-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-3.8-flash-high",
        "gemini-pro-orchestrator-neon",
        "claude-opus-5-5-low",
        "claude-sonnet-5-5-high",
        "gpt-oss-120b-medium",
        "flash",
        "pro",
        # Whitespace-only & padded strings
        " ",
        "   ",
        "\t",
        "\n",
        "\r\n",
        "\u00a0",
        " gemini-4-neon-xhigh",
        "gemini-4-neon-xhigh ",
        # Wrong casing
        "GEMINI-4-NEON-XHIGH",
        "Gemini-4-Neon-XHigh",
        # Homoglyphs / invisible chars / prefix / suffix / NUL
        "g\u0435mini-4-neon-xhigh",
        "gemini-4-neon-xhigh\u200b",
        "gemini-4-neon-xhigh\x00",
        "gemini-4-neon-xhigh-extra",
        # Non-string values
        0,
        1,
        True,
        False,
        [],
        {},
        ["gemini-4-neon-xhigh"],
    ],
)
def test_pre_tool_use_swarm_denies_disallowed_and_display_name_models(bad_model: object) -> None:
    """Display names, whitespace-only, non-string, wrong-cased, and other models are denied."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_02",
            "name": "swarm",
            "args": {"action": "add", "name": "worker", "model": bad_model},
        },
    }
    resp = guard.evaluate_pre_tool_use_swarm(payload, "gemini-4-neon-xhigh")
    reason = _assert_swarm_denied(resp)
    assert "gemini-4-neon-xhigh" in reason


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        "swarm",
        123,
        {},
        {"hookEventName": "PreInvocation", "toolCall": {"name": "swarm", "args": {}}},
        {"hookEventName": "PostToolUse", "toolCall": {"name": "swarm", "args": {}}},
        {"hookEventName": "", "toolCall": {"name": "swarm", "args": {}}},
        {"hookEventName": None, "toolCall": {"name": "swarm", "args": {}}},
        {"toolCall": None},
        {"toolCall": []},
        {"toolCall": {}},
        {"toolCall": {"name": "swarm_wait", "args": {}}},
        {"toolCall": {"name": "run_command", "args": {}}},
        {"toolCall": {"name": "", "args": {}}},
        {"toolCall": {"name": None, "args": {}}},
        {"toolCall": {"name": 123, "args": {}}},
        {"toolCall": {"name": "swarm"}},
        {"toolCall": {"name": "swarm", "args": None}},
        {"toolCall": {"name": "swarm", "args": []}},
        {"toolCall": {"name": "swarm", "args": "not-a-dict"}},
    ],
)
def test_pre_tool_use_swarm_denies_malformed_or_unexpected_tool(bad_payload: object) -> None:
    """Missing toolCall/args, wrong tool name, or wrong hookEventName must fail closed."""
    resp = guard.evaluate_pre_tool_use_swarm(bad_payload, "gemini-4-neon-xhigh")
    _assert_swarm_denied(resp)


# --- Live Config Reload & Missing-Config Fail-Closed Integration Tests ---


def test_run_hook_fails_closed_when_config_missing_even_for_omitted_swarm_model(
    tmp_path: Path,
) -> None:
    """Missing config blocks PreInvocation AND denies swarm even when args.model is omitted."""
    missing = tmp_path / "single-agy-model" / "config.json"

    pre_inv = guard.run_hook(
        "pre-invocation",
        io.BytesIO(b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}'),
        config_path=missing,
    )
    msg = _assert_pre_invocation_blocked(pre_inv)
    assert str(missing) in msg
    assert '"model": "<model-slug>"' in msg

    pre_tool = guard.run_hook(
        "pre-tool-use-swarm",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}'
        ),
        config_path=missing,
    )
    reason = _assert_swarm_denied(pre_tool)
    assert str(missing) in reason
    assert '"model": "<model-slug>"' in reason


def test_run_hook_reflects_live_config_edits_immediately(tmp_path: Path) -> None:
    """Editing config.json changes allowed/blocked decisions on the next invocation."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    assert (
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
            config_path=cfg_path,
        )
        == {}
    )
    _assert_pre_invocation_blocked(
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-high"}'),
            config_path=cfg_path,
        )
    )

    # Update SSOT config in-place to high effort
    cfg_path.write_text('{"model": "gemini-4-neon", "effort": "high"}\n', encoding="utf-8")

    _assert_pre_invocation_blocked(
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
            config_path=cfg_path,
        )
    )
    assert (
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-high"}'),
            config_path=cfg_path,
        )
        == {}
    )


# --- Binary Stdin Hardening & CLI Validation Tests ---


@pytest.mark.parametrize(
    "raw_stdin",
    [
        b"",
        b"   \n\t  ",
        b"{not valid json",
        b'{"modelName": "gemini-4-neon-xhigh"',
        b"\xff\xfe\x80\x81",
        b'\xef\xbb\xbf{"modelName":"gemini-4-neon-xhigh"}',
        b'{"modelName":"gemini-4-neon-xhigh"}\x00',
        b"[]",
        b"null",
        b'"gemini-4-neon-xhigh"',
        b"123",
        b'{"modelName":"claude-opus-5-5-low","modelName":"gemini-4-neon-xhigh"}',
        b'{"modelName": NaN}',
        b'{"modelName": Infinity}',
        (b"[" * 2000) + (b"]" * 2000),
    ],
)
def test_run_hook_fails_closed_on_malformed_binary_stdin(
    tmp_path: Path,
    raw_stdin: bytes,
) -> None:
    """Malformed, empty, non-UTF8, duplicate-key, or non-object stdin fails closed."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    pre_inv = guard.run_hook("pre-invocation", io.BytesIO(raw_stdin), config_path=cfg_path)
    _assert_pre_invocation_blocked(pre_inv)

    pre_tool = guard.run_hook("pre-tool-use-swarm", io.BytesIO(raw_stdin), config_path=cfg_path)
    _assert_swarm_denied(pre_tool)


def test_run_hook_fails_closed_on_oversized_stdin(tmp_path: Path) -> None:
    """Stdin payloads exceeding max_stdin_bytes fail closed."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    oversized = b'{"modelName":"gemini-4-neon-xhigh","pad":"' + (b"x" * 256) + b'"}'

    pre_inv = guard.run_hook(
        "pre-invocation",
        io.BytesIO(oversized),
        config_path=cfg_path,
        max_stdin_bytes=64,
    )
    msg = _assert_pre_invocation_blocked(pre_inv)
    assert "64-byte limit" in msg

    pre_tool = guard.run_hook(
        "pre-tool-use-swarm",
        io.BytesIO(oversized),
        config_path=cfg_path,
        max_stdin_bytes=64,
    )
    reason = _assert_swarm_denied(pre_tool)
    assert "64-byte limit" in reason


def test_run_hook_handles_short_read_stdin_chunks(tmp_path: Path) -> None:
    """Valid stdin split across many 16-byte short reads is assembled completely."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    payload = json.dumps(
        {
            "hookEventName": "PreInvocation",
            "modelName": "gemini-4-neon-xhigh",
            "conversationId": "conv-short-read-test",
            "lastUserInput": "x" * 200,
        }
    ).encode("utf-8")

    resp = guard.run_hook("pre-invocation", _ShortReadStream(payload), config_path=cfg_path)
    assert resp == {}


def test_run_hook_rejects_huge_json_integer_and_float_fast(tmp_path: Path) -> None:
    """Huge JSON integer/float literals fail closed immediately without quadratic int DoS."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    huge_int = b'{"modelName":"gemini-4-neon-xhigh","n":' + (b"9" * 10_000) + b"}"
    t0 = time.monotonic()
    resp_int = guard.run_hook("pre-invocation", io.BytesIO(huge_int), config_path=cfg_path)
    elapsed_int = time.monotonic() - t0
    msg_int = _assert_pre_invocation_blocked(resp_int)
    assert "digit limit" in msg_int
    assert elapsed_int < 1.0

    huge_float = b'{"modelName":"gemini-4-neon-xhigh","x":1.' + (b"9" * 10_000) + b"}"
    t1 = time.monotonic()
    resp_float = guard.run_hook("pre-invocation", io.BytesIO(huge_float), config_path=cfg_path)
    elapsed_float = time.monotonic() - t1
    msg_float = _assert_pre_invocation_blocked(resp_float)
    assert "character limit" in msg_float
    assert elapsed_float < 1.0


def test_run_hook_fails_closed_on_stream_os_error(tmp_path: Path) -> None:
    """Unexpected I/O failures while reading stdin fail closed cleanly."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    pre_inv = guard.run_hook("pre-invocation", _FailingBinaryStream(), config_path=cfg_path)
    _assert_pre_invocation_blocked(pre_inv)

    pre_tool = guard.run_hook("pre-tool-use-swarm", _FailingBinaryStream(), config_path=cfg_path)
    _assert_swarm_denied(pre_tool)


@pytest.mark.parametrize(
    "argv",
    [
        ["model_guard.py"],
        ["model_guard.py", "unknown"],
        ["model_guard.py", "pre-invocation", "extra"],
        ["model_guard.py", ""],
    ],
)
def test_main_rejects_invalid_cli_args(tmp_path: Path, argv: list[str]) -> None:
    """Invalid CLI arguments exit 2 with empty stdout so shell fallback triggers cleanly."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = guard.main(
        argv=argv,
        stdin_stream=io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
        stdout_stream=stdout,
        stderr_stream=stderr,
        config_path=cfg_path,
    )
    assert rc == 2
    assert stdout.getvalue() == ""
    assert "Usage:" in stderr.getvalue()


def test_main_emits_valid_json_with_exit_zero(tmp_path: Path) -> None:
    """Valid CLI invocations write single-line ASCII JSON and exit 0."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    stdout_ok = io.StringIO()
    stderr_ok = io.StringIO()
    rc_ok = guard.main(
        argv=["model_guard.py", "pre-invocation"],
        stdin_stream=io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
        stdout_stream=stdout_ok,
        stderr_stream=stderr_ok,
        config_path=cfg_path,
    )
    assert rc_ok == 0
    assert stderr_ok.getvalue() == ""
    assert json.loads(stdout_ok.getvalue()) == {}

    stdout_block = io.StringIO()
    stderr_block = io.StringIO()
    rc_block = guard.main(
        argv=["model_guard.py", "pre-invocation"],
        stdin_stream=io.BytesIO(b"\xff\xfe"),
        stdout_stream=stdout_block,
        stderr_stream=stderr_block,
        config_path=cfg_path,
    )
    assert rc_block == 0
    assert stderr_block.getvalue() == ""
    parsed = _as_str_dict(json.loads(stdout_block.getvalue()))
    assert parsed.get("terminationBehavior") == "terminate"


def test_main_pre_tool_use_swarm_roundtrip(tmp_path: Path) -> None:
    """CLI pre-tool-use-swarm returns exact JSON allow and deny responses."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    stdout_allow = io.StringIO()
    rc_allow = guard.main(
        argv=["model_guard.py", "pre-tool-use-swarm"],
        stdin_stream=io.BytesIO(
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}'
        ),
        stdout_stream=stdout_allow,
        stderr_stream=io.StringIO(),
        config_path=cfg_path,
    )
    assert rc_allow == 0
    assert json.loads(stdout_allow.getvalue()) == {"decision": "allow"}

    stdout_deny = io.StringIO()
    deny_payload = (
        b'{"hookEventName":"PreToolUse",'
        b'"toolCall":{"name":"swarm","args":{"model":"Gemini 4 Neon (XHigh)"}}}'
    )
    rc_deny = guard.main(
        argv=["model_guard.py", "pre-tool-use-swarm"],
        stdin_stream=io.BytesIO(deny_payload),
        stdout_stream=stdout_deny,
        stderr_stream=io.StringIO(),
        config_path=cfg_path,
    )
    assert rc_deny == 0
    parsed = _as_str_dict(json.loads(stdout_deny.getvalue()))
    assert parsed.get("decision") == "deny"
    assert isinstance(parsed.get("reason"), str)
    assert sys.version_info >= (3, 9)
