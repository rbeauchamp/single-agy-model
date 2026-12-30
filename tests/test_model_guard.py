# Copyright (c) 2026 Richard Beauchamp
"""Unit, auto-bootstrap, security, concurrency, binary stdin, and CLI tests for model_guard."""

from __future__ import annotations

import concurrent.futures
import errno
import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

import model_guard as guard
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT_PATH = REPO_ROOT / "scripts" / "model_guard.py"
DEFAULT_SEED_PATH = REPO_ROOT / "scripts" / "default_config.json"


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


def _assert_strict_utf8_json_dict(raw_json: str) -> dict[str, object]:
    """Parse JSON rejecting non-RFC8259 constants and verify zero unpaired UTF-16 surrogates."""

    def _reject_constant(token: str) -> object:
        msg = f"Unexpected non-RFC8259 JSON constant: {token}"
        raise ValueError(msg)

    parsed: object = json.loads(raw_json, parse_constant=_reject_constant)
    for text in _collect_json_strings(parsed):
        encoded = text.encode("utf-8", errors="strict")
        assert encoded.decode("utf-8", errors="strict") == text
    return _as_str_dict(parsed)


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


def _assert_session_start_error(
    response: guard.SessionStartOkResponse | guard.SessionStartErrorResponse,
) -> str:
    """Assert a SessionStart response emits an errorMessage step without terminationBehavior."""
    raw = _as_str_dict(response)
    assert "terminationBehavior" not in raw
    inject_steps = _as_obj_list(raw.get("injectSteps"))
    assert len(inject_steps) == 1
    step = _as_str_dict(inject_steps[0])
    err = _as_str_dict(step.get("errorMessage"))
    user_msg = err.get("userMessage")
    assert isinstance(user_msg, str)
    assert "Blocked by single-agy-model:" in user_msg
    return user_msg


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
    response: (
        guard.PreToolUseAllowResponse
        | guard.PreToolUseOverwriteAllowResponse
        | guard.PreToolUseDenyResponse
    ),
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
def test_resolve_config_path_rejects_empty_relative_or_nul_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_home: str,
) -> None:
    """Empty, relative, or NUL-containing HOME fails closed without creating .config in CWD."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(guard.ConfigError, match="Invalid HOME"):
        guard.load_config(env={"HOME": bad_home})
    assert not (tmp_path / ".config").exists()


def test_resolve_config_path_rejects_relative_home_dir() -> None:
    """Relative explicit home_dir fails closed."""
    with pytest.raises(guard.ConfigError, match="Invalid home_dir"):
        guard.resolve_config_path(env={}, home_dir=Path("relative/home"))


@pytest.mark.parametrize(
    "bad_xdg",
    [
        "/nonexistent/xdg-ff-" + chr(0xDCFF),
        "/nonexistent/xdg-80-" + chr(0xDC80),
        "relative/xdg-ff-" + chr(0xDCFF),
        "/nonexistent/xdg-d800-" + chr(0xD800),
    ],
)
def test_resolve_config_path_rejects_surrogate_xdg_config_home(
    tmp_path: Path,
    bad_xdg: str,
) -> None:
    """Surrogate-bearing XDG_CONFIG_HOME fails closed without falling back to HOME."""
    fake_home = tmp_path / "home"
    with pytest.raises(guard.ConfigError, match="Invalid XDG_CONFIG_HOME") as exc_info:
        guard.load_config(env={"XDG_CONFIG_HOME": bad_xdg, "HOME": str(fake_home)})
    msg = str(exc_info.value)
    assert msg.encode("utf-8", errors="strict").decode("utf-8") == msg
    assert "\\ud" in msg
    assert not (fake_home / ".config").exists()


@pytest.mark.parametrize(
    "bad_home",
    [
        "/nonexistent/home-ff-" + chr(0xDCFF),
        "/nonexistent/home-d800-" + chr(0xD800),
    ],
)
def test_resolve_config_path_rejects_surrogate_home_and_home_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_home: str,
) -> None:
    """Surrogate-bearing HOME, home_dir, and Path.home() all fail closed with valid UTF-8 errors."""
    monkeypatch.chdir(tmp_path)

    with pytest.raises(guard.ConfigError, match="Invalid HOME") as env_exc:
        guard.load_config(env={"HOME": bad_home})
    env_msg = str(env_exc.value)
    assert env_msg.encode("utf-8", errors="strict").decode("utf-8") == env_msg
    assert "\\ud" in env_msg

    with pytest.raises(guard.ConfigError, match="Invalid home_dir") as arg_exc:
        guard.resolve_config_path(env={}, home_dir=Path(bad_home))
    arg_msg = str(arg_exc.value)
    assert arg_msg.encode("utf-8", errors="strict").decode("utf-8") == arg_msg

    def _surrogate_home() -> Path:
        return Path(bad_home)

    monkeypatch.setattr(Path, "home", _surrogate_home)
    with pytest.raises(guard.ConfigError, match="Invalid home directory") as detected_exc:
        guard.resolve_config_path(env={})
    detected_msg = str(detected_exc.value)
    assert detected_msg.encode("utf-8", errors="strict").decode("utf-8") == detected_msg
    assert not (tmp_path / ".config").exists()


def test_config_path_errors_sanitize_surrogates_and_control_chars(tmp_path: Path) -> None:
    """Direct surrogate or control-char paths emit strictly UTF-8 sanitized ConfigError text."""
    surrogate_cfg = Path("/nonexistent/bad-" + chr(0xDCFF) + "-dir/config.json")
    with pytest.raises(guard.ConfigError, match="unpaired UTF-16 surrogates") as ensure_exc:
        guard.load_config(config_path=surrogate_cfg)
    ensure_msg = str(ensure_exc.value)
    assert ensure_msg.encode("utf-8", errors="strict").decode("utf-8") == ensure_msg
    assert "\\udcff" in ensure_msg

    with pytest.raises(guard.ConfigError, match="unpaired UTF-16 surrogates") as read_exc:
        guard.read_config_bytes(surrogate_cfg)
    read_msg = str(read_exc.value)
    assert read_msg.encode("utf-8", errors="strict").decode("utf-8") == read_msg
    assert "\\udcff" in read_msg

    with pytest.raises(guard.ConfigError, match="not valid JSON") as parse_exc:
        guard.parse_config_bytes(b"{bad", surrogate_cfg)
    parse_msg = str(parse_exc.value)
    assert parse_msg.encode("utf-8", errors="strict").decode("utf-8") == parse_msg
    assert "\\udcff" in parse_msg

    surrogate_seed = Path("/nonexistent/bad-" + chr(0xDCFF) + "-seed/default_config.json")
    with pytest.raises(guard.ConfigError, match="Cannot bootstrap config") as seed_exc:
        guard.load_config(
            env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
            default_config_path=surrogate_seed,
        )
    seed_msg = str(seed_exc.value)
    assert seed_msg.encode("utf-8", errors="strict").decode("utf-8") == seed_msg
    assert "\\udcff" in seed_msg

    ctrl_cfg = Path("/nonexistent/\x1b[31m\nbad/config.json")
    with pytest.raises(guard.ConfigError, match="not found") as ctrl_exc:
        guard.read_config_bytes(ctrl_cfg)
    ctrl_msg = str(ctrl_exc.value)
    assert "\x1b" not in ctrl_msg
    assert "\\x1b" in ctrl_msg
    assert "\\n" in ctrl_msg


# --- Auto-Bootstrap, Non-Overwrite, & Concurrency Security Tests ---


def test_ensure_and_load_config_auto_bootstraps_atomically_with_0600(tmp_path: Path) -> None:
    """Absent config is atomically seeded with mode 0o600 and zero lingering temp files."""
    cfg_path = tmp_path / "xdg" / "single-agy-model" / "config.json"
    assert not cfg_path.exists()

    cfg = guard.load_config(env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert cfg.config_path == cfg_path
    assert cfg.model == "gemini-4-neon"
    assert cfg.effort == "xhigh"
    assert cfg.allowed_slug == "gemini-4-neon-xhigh"

    assert cfg_path.is_file()
    assert not cfg_path.is_symlink()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert cfg_path.read_bytes() == DEFAULT_SEED_PATH.read_bytes()
    assert list(cfg_path.parent.iterdir()) == [cfg_path]


def test_run_hook_auto_bootstraps_and_enforces_seed_across_all_modes(tmp_path: Path) -> None:
    """Empty XDG_CONFIG_HOME auto-bootstraps via SessionStart, PreInvocation, and PreToolUse."""
    # 1. SessionStart bootstraps and emits {}
    xdg_session = tmp_path / "xdg-session"
    session_resp = guard.run_hook(
        "session-start",
        io.BytesIO(b'{"hookEventName":"SessionStart"}'),
        env={"XDG_CONFIG_HOME": str(xdg_session)},
    )
    assert dict(session_resp) == {}
    session_cfg = xdg_session / "single-agy-model" / "config.json"
    assert session_cfg.is_file()
    assert stat.S_IMODE(session_cfg.stat().st_mode) == 0o600

    # 2. PreInvocation without prior SessionStart bootstraps, allows xhigh, blocks high
    xdg_pre = tmp_path / "xdg-pre"
    allow_resp = guard.run_hook(
        "pre-invocation",
        io.BytesIO(b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}'),
        env={"XDG_CONFIG_HOME": str(xdg_pre)},
    )
    assert dict(allow_resp) == {}
    assert (xdg_pre / "single-agy-model" / "config.json").is_file()

    block_resp = guard.run_hook(
        "pre-invocation",
        io.BytesIO(b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-high"}'),
        env={"XDG_CONFIG_HOME": str(xdg_pre)},
    )
    _assert_pre_invocation_blocked(block_resp)

    # 3. PreToolUse(^swarm$) without prior SessionStart bootstraps and enforces seed
    xdg_swarm = tmp_path / "xdg-swarm"
    swarm_allow = guard.run_hook(
        "pre-tool-use-swarm",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}'
        ),
        env={"XDG_CONFIG_HOME": str(xdg_swarm)},
    )
    assert swarm_allow == {"decision": "allow"}
    assert (xdg_swarm / "single-agy-model" / "config.json").is_file()

    swarm_deny = guard.run_hook(
        "pre-tool-use-swarm",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"swarm","args":{"model":"gemini-4-neon-high"}}}'
        ),
        env={"XDG_CONFIG_HOME": str(xdg_swarm)},
    )
    _assert_swarm_denied(swarm_deny)

    # 4. PreToolUse(^invoke_subagent$) without prior SessionStart bootstraps and coerces flash
    xdg_sub = tmp_path / "xdg-subagent"
    sub_coerce = guard.run_hook(
        "pre-tool-use-invoke-subagent",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"flash"}}}'
        ),
        env={"XDG_CONFIG_HOME": str(xdg_sub)},
    )
    assert sub_coerce == {"decision": "allow", "overwrite": {"Model": "inherit"}}
    assert (xdg_sub / "single-agy-model" / "config.json").is_file()

    sub_allow = guard.run_hook(
        "pre-tool-use-invoke-subagent",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"inherit"}}}'
        ),
        env={"XDG_CONFIG_HOME": str(xdg_sub)},
    )
    assert sub_allow == {"decision": "allow"}


def test_deleting_config_reseeds_on_next_invocation(tmp_path: Path) -> None:
    """Deleting config.json causes the next invocation to re-seed from scripts/default_config."""
    xdg_dir = tmp_path / "xdg"
    cfg_path = _write_config(xdg_dir, '{"model": "gemini-4-neon", "effort": "high"}\n')
    assert guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)}).allowed_slug == (
        "gemini-4-neon-high"
    )

    cfg_path.unlink()
    reseeded = guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})
    assert reseeded.allowed_slug == "gemini-4-neon-xhigh"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600


def test_load_config_does_not_overwrite_broken_symlink(tmp_path: Path) -> None:
    """Dangling symlink at config.json is NEVER overwritten and fails closed."""
    cfg_dir = tmp_path / "single-agy-model"
    cfg_dir.mkdir(parents=True)
    dangling_target = tmp_path / "does-not-exist.json"
    link = cfg_dir / "config.json"
    link.symlink_to(dangling_target)

    with pytest.raises(guard.ConfigError, match="not found"):
        guard.load_config(config_path=link)

    assert link.is_symlink()
    assert link.readlink() == dangling_target
    assert not dangling_target.exists()
    assert list(cfg_dir.iterdir()) == [link]


def test_load_config_refuses_bootstrap_into_symlinked_config_dir(tmp_path: Path) -> None:
    """Symlink at single-agy-model dir with absent config.json fails closed without writing."""
    external_dir = tmp_path / "external-target"
    external_dir.mkdir()
    xdg_dir = tmp_path / "xdg"
    xdg_dir.mkdir()
    sym_cfg_dir = xdg_dir / "single-agy-model"
    sym_cfg_dir.symlink_to(external_dir)

    with pytest.raises(guard.ConfigError, match="symlinked directory"):
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    assert list(external_dir.iterdir()) == []
    assert sym_cfg_dir.is_symlink()


def test_load_config_allows_existing_config_inside_symlinked_dir(tmp_path: Path) -> None:
    """Dotfiles directory symlink WITH an existing config.json continues to work read-only."""
    external_dir = tmp_path / "dotfiles-dir"
    external_dir.mkdir()
    (external_dir / "config.json").write_text(
        '{"model": "gemini-4-neon", "effort": "high"}\n',
        encoding="utf-8",
    )
    xdg_dir = tmp_path / "xdg"
    xdg_dir.mkdir()
    (xdg_dir / "single-agy-model").symlink_to(external_dir)

    cfg = guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})
    assert cfg.allowed_slug == "gemini-4-neon-high"


def test_load_config_rejects_broken_symlink_at_config_dir(tmp_path: Path) -> None:
    """Broken symlink at single-agy-model dir fails closed cleanly without overwriting."""
    xdg_dir = tmp_path / "xdg"
    xdg_dir.mkdir()
    broken_dir = xdg_dir / "single-agy-model"
    broken_dir.symlink_to(tmp_path / "missing-dir")

    with pytest.raises(guard.ConfigError, match="Cannot create config directory"):
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    assert broken_dir.is_symlink()
    assert not (tmp_path / "missing-dir").exists()


def test_load_config_rejects_regular_file_at_config_dir(tmp_path: Path) -> None:
    """Regular file occupying single-agy-model parent path fails closed without clobbering."""
    xdg_dir = tmp_path / "xdg"
    xdg_dir.mkdir()
    blocking_file = xdg_dir / "single-agy-model"
    blocking_file.write_text("not a directory", encoding="utf-8")

    with pytest.raises(guard.ConfigError, match="Cannot inspect config path"):
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    assert blocking_file.read_text(encoding="utf-8") == "not a directory"


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod read-only directory checks")
def test_load_config_fails_closed_on_read_only_xdg_dir(tmp_path: Path) -> None:
    """Unwritable XDG_CONFIG_HOME and unwritable single-agy-model dir both fail closed."""
    ro_xdg = tmp_path / "ro-xdg"
    ro_xdg.mkdir()
    ro_xdg.chmod(0o500)
    try:
        with pytest.raises(guard.ConfigError, match="Cannot create config directory"):
            guard.load_config(env={"XDG_CONFIG_HOME": str(ro_xdg)})
    finally:
        ro_xdg.chmod(0o700)

    ro_parent = tmp_path / "ro-parent" / "single-agy-model"
    ro_parent.mkdir(parents=True)
    ro_parent.chmod(0o500)
    try:
        with pytest.raises(guard.ConfigError, match="Cannot create temporary bootstrap file"):
            guard.load_config(env={"XDG_CONFIG_HOME": str(tmp_path / "ro-parent")})
    finally:
        ro_parent.chmod(0o700)


@pytest.mark.parametrize(
    ("seed_content", "expected_fragment"),
    [
        (None, "not found"),
        (b"{bad json", "not valid JSON"),
        (b'{"model": "gemini-4-neon-xhigh", "effort": "xhigh"}', "already ends with '-xhigh'"),
        (b'{"model": "gemini-4-neon", "effort": "xhigh", "extra": 1}', "unknown key"),
    ],
)
def test_load_config_fails_closed_on_missing_or_corrupt_bundled_seed(
    tmp_path: Path,
    seed_content: bytes | None,
    expected_fragment: str,
) -> None:
    """Missing or invalid bundled seed fails closed before creating user config dir."""
    bad_seed = tmp_path / "bad_default_config.json"
    if seed_content is not None:
        bad_seed.write_bytes(seed_content)

    xdg_dir = tmp_path / "xdg"
    with pytest.raises(guard.ConfigError, match=expected_fragment) as exc_info:
        guard.load_config(
            env={"XDG_CONFIG_HOME": str(xdg_dir)},
            default_config_path=bad_seed,
        )
    msg = str(exc_info.value)
    assert "Cannot bootstrap config from bundled default" in msg
    assert '"model": "<model-slug>"' in msg
    assert not (xdg_dir / "single-agy-model").exists()


@pytest.mark.parametrize("err_code", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS])
def test_ensure_config_fails_closed_and_cleans_tmp_when_os_link_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    err_code: int,
) -> None:
    """If os.link raises EPERM/ENOTSUP/ENOSYS, fail closed cleanly with zero lingering .tmp."""
    xdg_dir = tmp_path / "xdg"

    def _fail_link(
        src: object,
        dst: object,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        del src, dst, src_dir_fd, dst_dir_fd
        raise OSError(err_code, os.strerror(err_code))

    monkeypatch.setattr(os, "link", _fail_link)

    with pytest.raises(guard.ConfigError, match="refusing to overwrite"):
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    cfg_dir = xdg_dir / "single-agy-model"
    assert cfg_dir.is_dir()
    assert list(cfg_dir.iterdir()) == []


def test_ensure_config_wraps_tmp_close_os_error_and_cleans_tmp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delayed os.close OSError on temp file raises ConfigError with zero lingering .tmp files."""
    xdg_dir = tmp_path / "xdg"
    real_open = os.open
    real_close = os.close
    tmp_fds: set[int] = set()
    tmp_close_calls = 0

    def _tracking_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o600,
        *,
        dir_fd: int | None = None,
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if dir_fd is not None and (flags & os.O_CREAT):
            tmp_fds.add(fd)
        return fd

    def _failing_close(fd: int) -> None:
        nonlocal tmp_close_calls
        real_close(fd)
        if fd in tmp_fds:
            tmp_fds.remove(fd)
            tmp_close_calls += 1
            raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "open", _tracking_open)
    monkeypatch.setattr(os, "close", _failing_close)

    with pytest.raises(
        guard.ConfigError,
        match="Cannot finalize temporary bootstrap config",
    ) as exc_info:
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    assert tmp_close_calls == 1
    assert '"model": "<model-slug>"' in str(exc_info.value)
    cfg_dir = xdg_dir / "single-agy-model"
    assert cfg_dir.is_dir()
    assert list(cfg_dir.iterdir()) == []


def test_ensure_config_preserves_write_error_if_cleanup_close_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSError during unwind os.close does not mask the primary write ConfigError."""
    xdg_dir = tmp_path / "xdg"
    real_open = os.open
    real_close = os.close
    tmp_fds: set[int] = set()

    def _tracking_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o600,
        *,
        dir_fd: int | None = None,
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if dir_fd is not None and (flags & os.O_CREAT):
            tmp_fds.add(fd)
        return fd

    def _failing_write(fd: int, data: object) -> int:
        del fd, data
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def _failing_close(fd: int) -> None:
        real_close(fd)
        if fd in tmp_fds:
            tmp_fds.remove(fd)
            raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "open", _tracking_open)
    monkeypatch.setattr(os, "write", _failing_write)
    monkeypatch.setattr(os, "close", _failing_close)

    with pytest.raises(guard.ConfigError, match="Cannot write temporary bootstrap config"):
        guard.load_config(env={"XDG_CONFIG_HOME": str(xdg_dir)})

    cfg_dir = xdg_dir / "single-agy-model"
    assert cfg_dir.is_dir()
    assert list(cfg_dir.iterdir()) == []


def test_concurrent_thread_bootstrap_race_succeeds_without_lingering_tmp_files(
    tmp_path: Path,
) -> None:
    """Concurrent multi-thread bootstrap calls all succeed with 0o600 and zero .tmp leftovers."""
    xdg_dir = tmp_path / "xdg-threads"
    env = {"XDG_CONFIG_HOME": str(xdg_dir)}

    def _worker(_idx: int) -> str:
        return guard.load_config(env=env).allowed_slug

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_worker, range(12)))

    assert results == ["gemini-4-neon-xhigh"] * 12
    cfg_path = xdg_dir / "single-agy-model" / "config.json"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert list(cfg_path.parent.iterdir()) == [cfg_path]


def test_concurrent_subprocess_bootstrap_race_succeeds_without_lingering_tmp_files(
    tmp_path: Path,
) -> None:
    """Concurrent multi-process hook invocations all succeed cleanly with zero .tmp leftovers."""
    xdg_dir = tmp_path / "xdg-procs"
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(xdg_dir)

    def _spawn(_idx: int) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", str(GUARD_SCRIPT_PATH), "pre-invocation"],
            input=b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}',
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        procs = list(pool.map(_spawn, range(8)))

    for proc in procs:
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        assert json.loads(proc.stdout.decode("utf-8")) == {}

    cfg_path = xdg_dir / "single-agy-model" / "config.json"
    assert cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert list(cfg_path.parent.iterdir()) == [cfg_path]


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
    """Symlinks pointing to a regular config file (dotfiles managers) are supported untouched."""
    real_file = tmp_path / "dotfiles" / "single-agy-model.json"
    real_file.parent.mkdir(parents=True)
    real_file.write_text('{"model": "gemini-4-neon", "effort": "high"}\n', encoding="utf-8")

    link_dir = tmp_path / "xdg" / "single-agy-model"
    link_dir.mkdir(parents=True)
    link_path = link_dir / "config.json"
    link_path.symlink_to(real_file)

    cfg = guard.load_config(env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert cfg.allowed_slug == "gemini-4-neon-high"
    assert link_path.is_symlink()
    assert real_file.read_text(encoding="utf-8") == '{"model": "gemini-4-neon", "effort": "high"}\n'


def test_read_config_bytes_missing_file_fails_closed_with_actionable_snippet(
    tmp_path: Path,
) -> None:
    """Direct read_config_bytes on missing file raises ConfigError with path and 4-line snippet."""
    missing = tmp_path / "single-agy-model" / "config.json"
    with pytest.raises(guard.ConfigError) as exc_info:
        guard.read_config_bytes(missing)
    msg = str(exc_info.value)
    assert str(missing) in msg
    assert '"model": "<model-slug>"' in msg
    assert '"effort": "<effort-or-null>"' in msg


def test_load_config_rejects_directory_at_config_path_without_overwriting(tmp_path: Path) -> None:
    """Directory placed at config.json fails closed as non-regular file and remains intact."""
    dir_as_config = tmp_path / "single-agy-model" / "config.json"
    dir_as_config.mkdir(parents=True)
    with pytest.raises(guard.ConfigError, match=r"not a regular file|Is a directory"):
        guard.load_config(config_path=dir_as_config)
    assert dir_as_config.is_dir()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo not available on this platform")
def test_load_config_rejects_fifo_without_blocking_or_overwriting(tmp_path: Path) -> None:
    """FIFO (named pipe) at config.json is rejected immediately without hanging or overwriting."""
    cfg_dir = tmp_path / "single-agy-model"
    cfg_dir.mkdir(parents=True)
    fifo_path = cfg_dir / "config.json"
    os.mkfifo(fifo_path)
    with pytest.raises(guard.ConfigError, match="not a regular file"):
        guard.load_config(config_path=fifo_path)
    assert stat.S_ISFIFO(fifo_path.lstat().st_mode)


def test_load_config_rejects_oversized_file_without_overwriting(tmp_path: Path) -> None:
    """Config files larger than 64 KiB fail closed cleanly without overwriting."""
    padding = "a" * (guard.MAX_CONFIG_BYTES + 10)
    raw = f'{{"model": "{padding}", "effort": "xhigh"}}'
    cfg_path = _write_config(tmp_path, raw)
    with pytest.raises(guard.ConfigError, match="limit"):
        guard.load_config(config_path=cfg_path)
    assert cfg_path.read_text(encoding="utf-8") == raw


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
        (b'{"model":"gemini-4-neon","effort":1e999}', "Non-finite JSON number"),
        (b'{"model":"gemini-4-neon","effort":-1e999}', "Non-finite JSON number"),
        (b'{"model":"gemini-4-neon","effort":"\\ud800"}', "Unpaired UTF-16 surrogate"),
        (b'{"model":"gemini-4-neon","effort":"xhigh","\\udcff":1}', "Unpaired UTF-16 surrogate"),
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
def test_load_config_rejects_invalid_configs_without_overwriting(
    tmp_path: Path,
    raw_config: bytes,
    expected_fragment: str,
) -> None:
    """Every schema, encoding, duplicate-key, and double-effort violation fails closed untouched."""
    cfg_path = _write_config(tmp_path, raw_config)
    with pytest.raises(guard.ConfigError) as exc_info:
        guard.load_config(config_path=cfg_path)
    msg = str(exc_info.value)
    assert expected_fragment in msg
    assert str(cfg_path) in msg
    assert '"model": "<model-slug>"' in msg
    assert cfg_path.read_bytes() == raw_config


# --- SessionStart Evaluation Tests ---


def test_session_start_allows_valid_payloads() -> None:
    """Valid SessionStart payload returns empty dict with zero injected clutter."""
    payload: dict[str, object] = {
        "hookEventName": "SessionStart",
        "conversationId": "conv-123",
        "modelName": "auto",
    }
    assert guard.evaluate_session_start(payload) == {}
    assert guard.evaluate_session_start({}) == {}


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        "SessionStart",
        42,
        {"hookEventName": "PreInvocation"},
        {"hookEventName": "PreToolUse"},
        {"hookEventName": ""},
        {"hookEventName": None},
        {"hookEventName": 123},
    ],
)
def test_session_start_rejects_malformed_or_wrong_event_payloads(bad_payload: object) -> None:
    """Non-object or mismatched hookEventName SessionStart payloads fail closed."""
    resp = guard.evaluate_session_start(bad_payload)
    _assert_session_start_error(resp)


def test_run_hook_session_start_fails_closed_on_invalid_config_or_bad_event(
    tmp_path: Path,
) -> None:
    """SessionStart reports errorMessage on malformed config and skips bootstrap on bad event."""
    bad_cfg = _write_config(tmp_path / "bad", '{"model": "gemini-4-neon-xhigh", "effort": "xhigh"}')
    resp = guard.run_hook(
        "session-start",
        io.BytesIO(b'{"hookEventName":"SessionStart"}'),
        config_path=bad_cfg,
    )
    msg = _assert_session_start_error(resp)
    assert "already ends with '-xhigh'" in msg

    fresh_xdg = tmp_path / "wrong-event"
    wrong_event_resp = guard.run_hook(
        "session-start",
        io.BytesIO(b'{"hookEventName":"PreInvocation"}'),
        env={"XDG_CONFIG_HOME": str(fresh_xdg)},
    )
    _assert_session_start_error(wrong_event_resp)
    assert not (fresh_xdg / "single-agy-model" / "config.json").exists()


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
        "disallowed-model-a-low",
        "disallowed-model-b-low",
        "disallowed-model-c-120b-medium",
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
        "disallowed-model-a-low",
        "disallowed-model-b-high",
        "disallowed-model-c-120b-medium",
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


@pytest.mark.parametrize(
    "args",
    [
        {"action": "add", "name": "worker", "Model": "flash"},
        {"action": "add", "name": "worker", "MODEL": "flash"},
        {"action": "add", "name": "worker", "mOdEl": "flash"},
        {"action": "add", "name": "worker", "Model": "gemini-4-neon-xhigh"},
        {"action": "add", "name": "worker", "Model": ""},
        {"action": "add", "name": "worker", "Model": None},
        {
            "action": "add",
            "name": "worker",
            "model": "gemini-4-neon-xhigh",
            "Model": "flash",
        },
        {"action": "model", "name": "worker", "MODEL": "gemini-4-neon-high"},
    ],
)
def test_pre_tool_use_swarm_denies_case_variant_model_keys(args: dict[str, object]) -> None:
    """Non-canonical case variants of 'model' in swarm args fail closed."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_case",
            "name": "swarm",
            "args": args,
        },
    }
    resp = guard.evaluate_pre_tool_use_swarm(payload, "gemini-4-neon-xhigh")
    reason = _assert_swarm_denied(resp)
    assert "Unexpected error" not in reason
    assert "Unexpected swarm argument" in reason
    assert "gemini-4-neon-xhigh" in reason


# --- PreToolUse (^invoke_subagent$) Coercion & Fail-Closed Tests ---


@pytest.mark.parametrize(
    "args",
    [
        {"TypeName": "browser", "Role": "Browser Check", "Prompt": "Open page", "Model": "inherit"},
        {"TypeName": "research", "Role": "Code Reader", "Prompt": "Inspect", "Model": "inherit"},
        {"TypeName": "self", "Role": "Helper", "Prompt": "Work", "Model": "inherit"},
    ],
)
def test_pre_tool_use_invoke_subagent_allows_explicit_inherit_without_overwrite(
    args: dict[str, object],
) -> None:
    """Calls already passing Model='inherit' return decision=allow with no overwrite."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "call_01",
            "name": "invoke_subagent",
            "args": args,
        },
    }
    resp = guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    assert resp == {"decision": "allow"}


@pytest.mark.parametrize(
    "args",
    [
        {"TypeName": "browser", "Role": "Browser Check", "Prompt": "Open page", "Model": "flash"},
        {"TypeName": "browser", "Role": "Browser Check", "Prompt": "Open page"},
        {"TypeName": "browser", "Role": "Browser Check", "Prompt": "Open page", "Model": None},
        {"TypeName": "browser", "Role": "Browser Check", "Prompt": "Open page", "Model": ""},
        {"TypeName": "research", "Role": "Quick Scan", "Prompt": "Scan", "Model": "flash_lite"},
        {"TypeName": "research", "Role": "Deep Dive", "Prompt": "Analyze", "Model": "pro"},
        {"TypeName": "custom-agent", "Role": "Custom", "Prompt": "Run", "Model": "flash"},
    ],
)
def test_pre_tool_use_invoke_subagent_coerces_omitted_and_alternate_tiers_to_inherit(
    args: dict[str, object],
) -> None:
    """Omitted/empty/null or alternate-tier Model args are overwritten to Model='inherit'."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "call_02",
            "name": "invoke_subagent",
            "args": args,
        },
    }
    resp = guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    assert resp == {"decision": "allow", "overwrite": {"Model": "inherit"}}


@pytest.mark.parametrize(
    "bad_model",
    [
        "FLASH",
        "Flash",
        "Inherit",
        "INHERIT",
        "PRO",
        " flash",
        "flash ",
        " ",
        "   ",
        "\t",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-high",
        "gemini-3.8-flash-high",
        "disallowed-model-a-low",
        "Gemini 4 Neon (XHigh)",
        "inherit\x00",
        "flash\u200b",
        0,
        1,
        True,
        False,
        [],
        {},
    ],
)
def test_pre_tool_use_invoke_subagent_denies_invalid_or_unknown_model(
    bad_model: object,
) -> None:
    """Invalid, non-string, wrong-cased, or unrecognized Model values fail closed."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "call_03",
            "name": "invoke_subagent",
            "args": {"TypeName": "browser", "Role": "Check", "Prompt": "Go", "Model": bad_model},
        },
    }
    resp = guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    reason = _assert_swarm_denied(resp)
    assert "gemini-4-neon-xhigh" in reason


@pytest.mark.parametrize(
    "bad_lower",
    ["flash", "pro", "gemini-4-neon-high", "inherit", "", None, 123, True, [], {}],
)
def test_pre_tool_use_invoke_subagent_denies_unexpected_lowercase_model_arg(
    bad_lower: object,
) -> None:
    """Non-canonical lowercase 'model' argument in invoke_subagent always fails closed."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "name": "invoke_subagent",
            "args": {"TypeName": "browser", "Model": "inherit", "model": bad_lower},
        },
    }
    resp = guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    reason = _assert_swarm_denied(resp)
    assert "Unexpected error" not in reason
    assert "Unexpected subagent argument 'model'" in reason
    assert "gemini-4-neon-xhigh" in reason


@pytest.mark.parametrize(
    ("bad_args", "expected_fragment"),
    [
        # Top-level non-canonical case variants of 'Model'
        ({"TypeName": "browser", "MODEL": "flash"}, "Unexpected subagent argument 'MODEL'"),
        ({"TypeName": "browser", "mOdEl": "flash"}, "Unexpected subagent argument 'mOdEl'"),
        ({"TypeName": "browser", "MoDeL": "inherit"}, "Unexpected subagent argument 'MoDeL'"),
        (
            {"TypeName": "browser", "Model": "inherit", "MODEL": "flash"},
            "Unexpected subagent argument 'MODEL'",
        ),
        ({"TypeName": "browser", "model": "inherit"}, "Unexpected subagent argument 'model'"),
        ({"TypeName": "browser", "model": ""}, "Unexpected subagent argument 'model'"),
        ({"TypeName": "browser", "model": None}, "Unexpected subagent argument 'model'"),
        # Batched item non-canonical case variants of 'Model'
        (
            {"Subagents": [{"TypeName": "browser", "MODEL": "flash"}]},
            "Unexpected subagent argument 'MODEL'",
        ),
        (
            {"Subagents": [{"TypeName": "browser", "mOdEl": "inherit"}]},
            "Unexpected subagent argument 'mOdEl'",
        ),
        (
            {"Subagents": [{"TypeName": "browser", "Model": "inherit", "MODEL": "flash"}]},
            "Unexpected subagent argument 'MODEL'",
        ),
        (
            {"Subagents": [{"TypeName": "browser", "Model": "inherit", "model": ""}]},
            "Unexpected subagent argument 'model'",
        ),
        (
            {"Subagents": [{"TypeName": "browser", "Model": "inherit", "model": None}]},
            "Unexpected subagent argument 'model'",
        ),
        (
            {"Subagents": [{"TypeName": "browser", "Model": "inherit", "model": "inherit"}]},
            "Unexpected subagent argument 'model'",
        ),
        # Top-level non-canonical case variants alongside canonical Subagents
        (
            {
                "MODEL": "flash",
                "Subagents": [{"TypeName": "browser", "Model": "inherit"}],
            },
            "Unexpected subagent argument 'MODEL'",
        ),
        (
            {
                "Model": "inherit",
                "model": "inherit",
                "Subagents": [{"TypeName": "browser", "Model": "inherit"}],
            },
            "Unexpected subagent argument 'model'",
        ),
        (
            {
                "model": "",
                "Subagents": [{"TypeName": "browser", "Model": "inherit"}],
            },
            "Unexpected subagent argument 'model'",
        ),
        # Non-canonical case variants of 'Subagents'
        (
            {"subagents": [{"TypeName": "browser", "Model": "flash"}]},
            "Unexpected invoke_subagent argument 'subagents'",
        ),
        (
            {"SUBAGENTS": [{"TypeName": "browser", "Model": "inherit"}]},
            "Unexpected invoke_subagent argument 'SUBAGENTS'",
        ),
        ({"SubAgents": []}, "Unexpected invoke_subagent argument 'SubAgents'"),
        (
            {"\u017fubagents": [{"TypeName": "browser", "Model": "flash"}]},
            "Unexpected invoke_subagent argument",
        ),
        (
            {
                "Model": "inherit",
                "subagents": [{"TypeName": "browser", "Model": "flash"}],
            },
            "Unexpected invoke_subagent argument 'subagents'",
        ),
        (
            {
                "Subagents": [{"TypeName": "browser", "Model": "inherit"}],
                "subagents": [{"TypeName": "browser", "Model": "flash"}],
            },
            "Unexpected invoke_subagent argument 'subagents'",
        ),
    ],
)
def test_pre_tool_use_invoke_subagent_denies_case_variant_keys(
    bad_args: dict[str, object],
    expected_fragment: str,
) -> None:
    """Non-canonical case variants of 'Model' or 'Subagents' fail closed."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {"name": "invoke_subagent", "args": bad_args},
    }
    resp = guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    reason = _assert_swarm_denied(resp)
    assert "Unexpected error" not in reason
    assert expected_fragment in reason
    assert "gemini-4-neon-xhigh" in reason


def test_pre_tool_use_invoke_subagent_handles_batched_subagents_schema() -> None:
    """Batched Subagents array allows clean inherit lists and coerces flash/omitted items."""
    clean_payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "name": "invoke_subagent",
            "args": {
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                    {"TypeName": "research", "Role": "B", "Prompt": "P2", "Model": "inherit"},
                ]
            },
        },
    }
    assert guard.evaluate_pre_tool_use_invoke_subagent(clean_payload, "gemini-4-neon-xhigh") == {
        "decision": "allow"
    }

    mixed_payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "name": "invoke_subagent",
            "args": {
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "flash"},
                    {"TypeName": "research", "Role": "B", "Prompt": "P2"},
                    {"TypeName": "self", "Role": "C", "Prompt": "P3", "Model": "inherit"},
                ]
            },
        },
    }
    assert guard.evaluate_pre_tool_use_invoke_subagent(mixed_payload, "gemini-4-neon-xhigh") == {
        "decision": "allow",
        "overwrite": {
            "Subagents": [
                {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                {"TypeName": "research", "Role": "B", "Prompt": "P2", "Model": "inherit"},
                {"TypeName": "self", "Role": "C", "Prompt": "P3", "Model": "inherit"},
            ]
        },
    }


@pytest.mark.parametrize(
    "bad_batch_args",
    [
        {"Subagents": "not-a-list"},
        {"Subagents": None},
        {"Subagents": [123]},
        {"Subagents": [{"TypeName": "browser", "Model": "BAD"}]},
        {"Subagents": [{"TypeName": "browser", "Model": "BAD"}], "Model": "flash"},
        {"Subagents": "not-a-list", "Model": "flash"},
        {"Subagents": [{"TypeName": "browser", "Model": "inherit"}], "Model": "BAD"},
        {"Subagents": [{"TypeName": "browser", "Model": "inherit"}], "Model": 123},
        {"Subagents": [{"TypeName": "browser", "Model": "inherit"}], "Model": "gemini-4-neon-high"},
        {"Subagents": [], "Model": "BAD"},
        {"Subagents": [], "Model": 123},
        {"Subagents": [{"TypeName": "browser", "Model": "inherit"}], "model": "flash"},
        {"Subagents": [], "model": "flash"},
    ],
)
def test_pre_tool_use_invoke_subagent_denies_invalid_batched_subagents(
    bad_batch_args: dict[str, object],
) -> None:
    """Malformed Subagents lists or invalid entries fail closed."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {"name": "invoke_subagent", "args": bad_batch_args},
    }
    _assert_swarm_denied(
        guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh")
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # Top-level Model='inherit' with clean or empty Subagents requires no overwrite
        (
            {
                "Model": "inherit",
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                ],
            },
            {"decision": "allow"},
        ),
        (
            {"Model": "inherit", "Subagents": []},
            {"decision": "allow"},
        ),
        # Empty Subagents without top-level Model must coerce top-level Model to 'inherit'
        (
            {"Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        (
            {"TypeName": "browser", "Role": "Check", "Prompt": "Open", "Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        # Top-level single-subagent fields coexisting with non-empty Subagents coerce top-level
        (
            {
                "TypeName": "browser",
                "Role": "Check",
                "Prompt": "Open",
                "Subagents": [
                    {"TypeName": "research", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                ],
            },
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        (
            {
                "TypeName": "browser",
                "Role": "Check",
                "Prompt": "Open",
                "Subagents": [
                    {"TypeName": "research", "Role": "A", "Prompt": "P1", "Model": "flash"},
                ],
            },
            {
                "decision": "allow",
                "overwrite": {
                    "Model": "inherit",
                    "Subagents": [
                        {"TypeName": "research", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                    ],
                },
            },
        ),
        # Top-level Model='inherit' with coercible Subagents overwrites Subagents only
        (
            {
                "Model": "inherit",
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "flash"},
                ],
            },
            {
                "decision": "allow",
                "overwrite": {
                    "Subagents": [
                        {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                    ]
                },
            },
        ),
        # Top-level coercible Model with all-inherit Subagents overwrites top-level Model
        (
            {
                "Model": "flash",
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                ],
            },
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        # Top-level coercible Model / null / empty with empty Subagents overwrites top-level Model
        (
            {"Model": "flash", "Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        (
            {"Model": "pro", "Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        (
            {"Model": None, "Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        (
            {"Model": "", "Subagents": []},
            {"decision": "allow", "overwrite": {"Model": "inherit"}},
        ),
        # Top-level coercible Model AND coercible Subagents overwrites BOTH
        (
            {
                "Model": "pro",
                "Subagents": [
                    {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "flash"},
                    {"TypeName": "research", "Role": "B", "Prompt": "P2"},
                    {"TypeName": "self", "Role": "C", "Prompt": "P3", "Model": "inherit"},
                ],
            },
            {
                "decision": "allow",
                "overwrite": {
                    "Model": "inherit",
                    "Subagents": [
                        {"TypeName": "browser", "Role": "A", "Prompt": "P1", "Model": "inherit"},
                        {"TypeName": "research", "Role": "B", "Prompt": "P2", "Model": "inherit"},
                        {"TypeName": "self", "Role": "C", "Prompt": "P3", "Model": "inherit"},
                    ],
                },
            },
        ),
    ],
)
def test_pre_tool_use_invoke_subagent_coerces_mixed_top_level_model_and_subagents(
    args: dict[str, object],
    expected: dict[str, object],
) -> None:
    """Mixed top-level Model + Subagents coerces top-level Model and batch entries consistently."""
    payload: dict[str, object] = {
        "hookEventName": "PreToolUse",
        "toolCall": {"name": "invoke_subagent", "args": args},
    }
    assert guard.evaluate_pre_tool_use_invoke_subagent(payload, "gemini-4-neon-xhigh") == expected


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        "invoke_subagent",
        123,
        {},
        {"hookEventName": "PreInvocation", "toolCall": {"name": "invoke_subagent", "args": {}}},
        {"hookEventName": "PostToolUse", "toolCall": {"name": "invoke_subagent", "args": {}}},
        {"toolCall": None},
        {"toolCall": {}},
        {"toolCall": {"name": "swarm", "args": {}}},
        {"toolCall": {"name": "invoke_subagent_v2", "args": {}}},
        {"toolCall": {"name": "invoke_subagent"}},
        {"toolCall": {"name": "invoke_subagent", "args": None}},
        {"toolCall": {"name": "invoke_subagent", "args": []}},
    ],
)
def test_pre_tool_use_invoke_subagent_denies_malformed_or_unexpected_tool(
    bad_payload: object,
) -> None:
    """Missing toolCall/args, wrong tool name, or wrong hookEventName must fail closed."""
    resp = guard.evaluate_pre_tool_use_invoke_subagent(bad_payload, "gemini-4-neon-xhigh")
    _assert_swarm_denied(resp)


# --- Live Config Reload & Fail-Closed Integration Tests ---


def test_run_hook_fails_closed_when_config_is_broken_symlink_even_for_omitted_swarm_model(
    tmp_path: Path,
) -> None:
    """Broken symlink blocks PreInvocation, SessionStart, and swarm without overwriting."""
    cfg_dir = tmp_path / "single-agy-model"
    cfg_dir.mkdir(parents=True)
    broken = cfg_dir / "config.json"
    broken.symlink_to(tmp_path / "missing-target.json")

    session = guard.run_hook(
        "session-start",
        io.BytesIO(b'{"hookEventName":"SessionStart"}'),
        config_path=broken,
    )
    session_msg = _assert_session_start_error(session)
    assert str(broken) in session_msg

    pre_inv = guard.run_hook(
        "pre-invocation",
        io.BytesIO(b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh"}'),
        config_path=broken,
    )
    msg = _assert_pre_invocation_blocked(pre_inv)
    assert str(broken) in msg
    assert '"model": "<model-slug>"' in msg

    pre_tool = guard.run_hook(
        "pre-tool-use-swarm",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm","args":{"action":"add"}}}'
        ),
        config_path=broken,
    )
    reason = _assert_swarm_denied(pre_tool)
    assert str(broken) in reason
    assert '"model": "<model-slug>"' in reason

    pre_sub = guard.run_hook(
        "pre-tool-use-invoke-subagent",
        io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"inherit"}}}'
        ),
        config_path=broken,
    )
    sub_reason = _assert_swarm_denied(pre_sub)
    assert str(broken) in sub_reason
    assert '"model": "<model-slug>"' in sub_reason
    assert broken.is_symlink()


def test_run_hook_reflects_live_config_edits_immediately_after_auto_bootstrap(
    tmp_path: Path,
) -> None:
    """Editing an auto-bootstrapped config.json takes effect immediately and is never reset."""
    xdg_dir = tmp_path / "xdg"
    env = {"XDG_CONFIG_HOME": str(xdg_dir)}
    cfg_path = xdg_dir / "single-agy-model" / "config.json"

    assert (
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
            env=env,
        )
        == {}
    )
    assert cfg_path.is_file()
    _assert_pre_invocation_blocked(
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-high"}'),
            env=env,
        )
    )

    # Update SSOT config in-place to high effort
    edited = '{"model": "gemini-4-neon", "effort": "high"}\n'
    cfg_path.write_text(edited, encoding="utf-8")

    # SessionStart and PreInvocation must honor the edit and never reset it back to xhigh
    assert (
        guard.run_hook(
            "session-start",
            io.BytesIO(b'{"hookEventName":"SessionStart"}'),
            env=env,
        )
        == {}
    )
    _assert_pre_invocation_blocked(
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-xhigh"}'),
            env=env,
        )
    )
    assert (
        guard.run_hook(
            "pre-invocation",
            io.BytesIO(b'{"modelName":"gemini-4-neon-high"}'),
            env=env,
        )
        == {}
    )
    assert cfg_path.read_text(encoding="utf-8") == edited


# --- Binary Stdin Hardening & CLI Validation Tests ---


@pytest.mark.parametrize(
    ("raw_stdin", "expected_fragments"),
    [
        (b"", ("empty",)),
        (b"   \n\t  ", ("not valid JSON",)),
        (b"{not valid json", ("not valid JSON",)),
        (b'{"modelName": "gemini-4-neon-xhigh"', ("not valid JSON",)),
        (b"\xff\xfe\x80\x81", ("not valid UTF-8",)),
        (b'\xef\xbb\xbf{"modelName":"gemini-4-neon-xhigh"}', ("not valid JSON",)),
        (b'{"modelName":"gemini-4-neon-xhigh"}\x00', ("not valid JSON",)),
        (b"[]", ("JSON object",)),
        (b"null", ("JSON object",)),
        (b'"gemini-4-neon-xhigh"', ("JSON object",)),
        (b"123", ("JSON object",)),
        (
            b'{"modelName":"disallowed-model-a-low","modelName":"gemini-4-neon-xhigh"}',
            ("Duplicate JSON key",),
        ),
        (b'{"modelName": NaN}', ("Non-standard JSON constant",)),
        (b'{"modelName": Infinity}', ("Non-standard JSON constant",)),
        (b'{"modelName":"gemini-4-neon-xhigh","x":1e999}', ("Non-finite JSON number",)),
        (b'{"modelName":"gemini-4-neon-xhigh","x":-1e999}', ("Non-finite JSON number",)),
        (b'{"modelName":"\\ud800"}', ("Unpaired UTF-16 surrogate",)),
        (b'{"\\udc00":"x","modelName":"gemini-4-neon-xhigh"}', ("Unpaired UTF-16 surrogate",)),
        (
            b'{"modelName":"gemini-4-neon-xhigh","note":"\\ude00\\ud83d"}',
            ("Unpaired UTF-16 surrogate",),
        ),
        ((b"[" * 2000) + (b"]" * 2000), ("not valid JSON", "JSON object")),
    ],
)
def test_run_hook_fails_closed_on_malformed_binary_stdin(
    tmp_path: Path,
    raw_stdin: bytes,
    expected_fragments: tuple[str, ...],
) -> None:
    """Malformed, empty, non-UTF8, duplicate-key, or non-object stdin fails closed."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    messages = (
        _assert_session_start_error(
            guard.run_hook("session-start", io.BytesIO(raw_stdin), config_path=cfg_path)
        ),
        _assert_pre_invocation_blocked(
            guard.run_hook("pre-invocation", io.BytesIO(raw_stdin), config_path=cfg_path)
        ),
        _assert_swarm_denied(
            guard.run_hook("pre-tool-use-swarm", io.BytesIO(raw_stdin), config_path=cfg_path)
        ),
        _assert_swarm_denied(
            guard.run_hook(
                "pre-tool-use-invoke-subagent",
                io.BytesIO(raw_stdin),
                config_path=cfg_path,
            )
        ),
    )
    for msg in messages:
        assert "Unexpected error" not in msg
        assert any(fragment in msg for fragment in expected_fragments), msg


def test_run_hook_fails_closed_on_oversized_stdin(tmp_path: Path) -> None:
    """Stdin payloads exceeding max_stdin_bytes fail closed."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    oversized = b'{"modelName":"gemini-4-neon-xhigh","pad":"' + (b"x" * 256) + b'"}'

    session = guard.run_hook(
        "session-start",
        io.BytesIO(oversized),
        config_path=cfg_path,
        max_stdin_bytes=64,
    )
    assert "64-byte limit" in _assert_session_start_error(session)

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

    pre_sub = guard.run_hook(
        "pre-tool-use-invoke-subagent",
        io.BytesIO(oversized),
        config_path=cfg_path,
        max_stdin_bytes=64,
    )
    sub_reason = _assert_swarm_denied(pre_sub)
    assert "64-byte limit" in sub_reason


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


@pytest.mark.parametrize("overflow_literal", [b"1e999", b"-1e999", b"1e309", b"-1e309"])
def test_main_rejects_overflow_floats_and_never_emits_infinity_json(
    tmp_path: Path,
    overflow_literal: bytes,
) -> None:
    """Overflow float literals fail closed and never leak Infinity into overwrite JSON."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    payload = (
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
        b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash","x":'
        + overflow_literal
        + b"}]}}}"
    )

    def _reject_constant(token: str) -> object:
        msg = f"Unexpected non-RFC8259 JSON constant: {token}"
        raise ValueError(msg)

    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = guard.main(
        argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
        stdin_stream=io.BytesIO(payload),
        stdout_stream=stdout,
        stderr_stream=stderr,
        config_path=cfg_path,
    )
    assert rc == 0
    assert stderr.getvalue() == ""
    raw_out = stdout.getvalue()
    parsed = _as_str_dict(json.loads(raw_out, parse_constant=_reject_constant))
    assert parsed.get("decision") == "deny"
    reason = parsed.get("reason")
    assert isinstance(reason, str)
    assert "Unexpected error" not in reason
    assert "Non-finite JSON number" in reason


def test_parse_json_payload_accepts_valid_finite_floats() -> None:
    """Ordinary finite JSON floats (including underflow to 0.0 and 1e308) remain permitted."""
    parsed = guard.parse_json_payload(
        b'{"a":1.5,"b":-0.0,"c":1e-999,"d":1e308,"modelName":"gemini-4-neon-xhigh"}'
    )
    assert parsed["a"] == 1.5
    assert parsed["c"] == 0.0
    assert parsed["d"] == 1e308


@pytest.mark.parametrize("bad_float", [float("inf"), float("-inf"), float("nan")])
def test_main_response_serializer_rejects_non_finite_floats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_float: float,
) -> None:
    """CLI response serialization enforces allow_nan=False and emits nothing on non-finite data."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    def _return_non_finite(
        mode: guard.HookMode,
        stdin_stream: object,
        *,
        config_path: Path | None = None,
        env: object = None,
        max_stdin_bytes: int = guard.MAX_STDIN_BYTES,
    ) -> guard.PreToolUseOverwriteAllowResponse:
        del mode, stdin_stream, config_path, env, max_stdin_bytes
        return {"decision": "allow", "overwrite": {"x": bad_float}}

    monkeypatch.setattr(guard, "run_hook", _return_non_finite)
    stdout = io.StringIO()
    with pytest.raises(ValueError, match="Out of range float values"):
        guard.main(
            argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
            stdin_stream=io.BytesIO(b"{}"),
            stdout_stream=stdout,
            stderr_stream=io.StringIO(),
            config_path=cfg_path,
        )
    assert stdout.getvalue() == ""


@pytest.mark.parametrize(
    "raw_surrogate_json",
    [
        b'{"value":"\\ud800"}',
        b'{"value":"\\ud83d"}',
        b'{"value":"\\udbff"}',
        b'{"value":"\\udc00"}',
        b'{"value":"\\udcff"}',
        b'{"value":"\\udfff"}',
        b'{"value":"\\ude00\\ud83d"}',
        b'{"value":"\\ud83dA"}',
        b'{"value":"\\ud83d\\ud83d\\ude00"}',
        b'{"\\ud800":"key"}',
        b'{"nested":{"items":["ok",{"deep":"\\udc00"}]}}',
        b'{"nested":{"\\udbff":[1,2,3]}}',
    ],
)
def test_parse_json_payload_rejects_unpaired_utf16_surrogates(raw_surrogate_json: bytes) -> None:
    """Every unpaired UTF-16 surrogate escape in JSON keys or nested values fails closed."""
    with pytest.raises(guard.PayloadError, match="Unpaired UTF-16 surrogate"):
        guard.parse_json_payload(raw_surrogate_json)


def test_parse_json_payload_allows_valid_surrogate_pairs_and_escaped_backslashes() -> None:
    """Valid UTF-16 surrogate pairs, raw UTF-8 emoji, and literal backslash text remain allowed."""
    parsed = guard.parse_json_payload(
        b'{"pair":"\\ud83d\\ude00","utf8":"\xf0\x9f\x98\x80","literal":"\\\\ud800"}'
    )
    assert parsed["pair"] == "\U0001f600"
    assert parsed["utf8"] == "\U0001f600"
    assert parsed["literal"] == "\\ud800"


@pytest.mark.parametrize(
    ("mode", "payload", "expected_field"),
    [
        (
            "session-start",
            b'{"hookEventName":"SessionStart","conversationId":"conv-\\ud800"}',
            "session-start",
        ),
        (
            "pre-invocation",
            b'{"hookEventName":"PreInvocation","modelName":"gemini-4-neon-xhigh","x":"\\udc00"}',
            "pre-invocation",
        ),
        (
            "pre-tool-use-swarm",
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"swarm",'
                b'"args":{"action":"add","brief":"task \\ud83d","tasks":["\\udfff"]}}}'
            ),
            "deny",
        ),
        (
            "pre-tool-use-invoke-subagent",
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"TypeName":"browser","Model":"flash","Prompt":"hi \\ud800"}}}'
            ),
            "deny",
        ),
        (
            "pre-tool-use-invoke-subagent",
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash",'
                b'"Prompt":"hi \\ud800"}]}}}'
            ),
            "deny",
        ),
        (
            "pre-tool-use-invoke-subagent",
            (
                b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
                b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash","\\udcff":"x"}]}}}'
            ),
            "deny",
        ),
    ],
)
def test_main_rejects_unpaired_surrogates_across_all_hook_modes(
    tmp_path: Path,
    mode: str,
    payload: bytes,
    expected_field: str,
) -> None:
    """CLI hooks reject lone JSON surrogates across every mode and emit strict UTF-8 JSON."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = guard.main(
        argv=["model_guard.py", mode],
        stdin_stream=io.BytesIO(payload),
        stdout_stream=stdout,
        stderr_stream=stderr,
        config_path=cfg_path,
    )
    assert rc == 0
    assert stderr.getvalue() == ""
    parsed = _assert_strict_utf8_json_dict(stdout.getvalue())
    if expected_field == "session-start":
        assert "terminationBehavior" not in parsed
        steps = _as_obj_list(parsed.get("injectSteps"))
        assert len(steps) == 1
        err_msg = _as_str_dict(_as_str_dict(steps[0]).get("errorMessage")).get("userMessage")
        assert isinstance(err_msg, str)
        assert "Unpaired UTF-16 surrogate" in err_msg
    elif expected_field == "pre-invocation":
        assert parsed.get("terminationBehavior") == "terminate"
        steps = _as_obj_list(parsed.get("injectSteps"))
        err_msg = _as_str_dict(_as_str_dict(steps[0]).get("errorMessage")).get("userMessage")
        assert isinstance(err_msg, str)
        assert "Unpaired UTF-16 surrogate" in err_msg
    else:
        assert parsed.get("decision") == "deny"
        reason = parsed.get("reason")
        assert isinstance(reason, str)
        assert "Unexpected error" not in reason
        assert "Unpaired UTF-16 surrogate" in reason


def test_main_allows_valid_surrogate_pair_in_batched_invoke_subagent(tmp_path: Path) -> None:
    """Valid UTF-16 surrogate pairs in batched Subagents coerce cleanly to valid JSON."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    payload = (
        b'{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent",'
        b'"args":{"Subagents":[{"TypeName":"browser","Model":"flash",'
        b'"Prompt":"Check \\ud83d\\ude00"}]}}}'
    )
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = guard.main(
        argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
        stdin_stream=io.BytesIO(payload),
        stdout_stream=stdout,
        stderr_stream=stderr,
        config_path=cfg_path,
    )
    assert rc == 0
    assert stderr.getvalue() == ""
    parsed = _assert_strict_utf8_json_dict(stdout.getvalue())
    assert parsed == {
        "decision": "allow",
        "overwrite": {
            "Subagents": [{"TypeName": "browser", "Model": "inherit", "Prompt": "Check \U0001f600"}]
        },
    }


@pytest.mark.parametrize(
    "bad_response",
    [
        {"decision": "allow", "overwrite": {"Prompt": "bad " + chr(0xD800)}},
        {"decision": "allow", "overwrite": {chr(0xDCFF): "bad-key"}},
        {
            "decision": "allow",
            "overwrite": {"Subagents": [{"Model": "inherit", "Prompt": "bad " + chr(0xDC00)}]},
        },
        {
            "injectSteps": [{"errorMessage": {"userMessage": "corrupt " + chr(0xDCFF)}}],
            "terminationBehavior": "terminate",
        },
    ],
)
def test_main_response_serializer_rejects_unpaired_surrogates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_response: guard.HookResponse,
) -> None:
    """Response serializer raises ValueError before stdout.write on any lone surrogate."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    def _return_surrogate(
        mode: guard.HookMode,
        stdin_stream: object,
        *,
        config_path: Path | None = None,
        env: object = None,
        max_stdin_bytes: int = guard.MAX_STDIN_BYTES,
    ) -> guard.HookResponse:
        del mode, stdin_stream, config_path, env, max_stdin_bytes
        return bad_response

    monkeypatch.setattr(guard, "run_hook", _return_surrogate)
    stdout = io.StringIO()
    with pytest.raises(ValueError, match="Unpaired UTF-16 surrogate"):
        guard.main(
            argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
            stdin_stream=io.BytesIO(b"{}"),
            stdout_stream=stdout,
            stderr_stream=io.StringIO(),
            config_path=cfg_path,
        )
    assert stdout.getvalue() == ""


def test_main_response_serializer_rejects_cyclic_overwrite_without_hanging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cyclic container in response terminates surrogate scan and raises ValueError cleanly."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')
    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)

    def _return_cyclic(
        mode: guard.HookMode,
        stdin_stream: object,
        *,
        config_path: Path | None = None,
        env: object = None,
        max_stdin_bytes: int = guard.MAX_STDIN_BYTES,
    ) -> guard.PreToolUseOverwriteAllowResponse:
        del mode, stdin_stream, config_path, env, max_stdin_bytes
        return {"decision": "allow", "overwrite": {"Subagents": cyclic_list}}

    monkeypatch.setattr(guard, "run_hook", _return_cyclic)
    stdout = io.StringIO()
    with pytest.raises(ValueError, match="Circular reference"):
        guard.main(
            argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
            stdin_stream=io.BytesIO(b"{}"),
            stdout_stream=stdout,
            stderr_stream=io.StringIO(),
            config_path=cfg_path,
        )
    assert stdout.getvalue() == ""


def test_run_hook_fails_closed_on_stream_os_error(tmp_path: Path) -> None:
    """Unexpected I/O failures while reading stdin fail closed cleanly."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    session = guard.run_hook("session-start", _FailingBinaryStream(), config_path=cfg_path)
    _assert_session_start_error(session)

    pre_inv = guard.run_hook("pre-invocation", _FailingBinaryStream(), config_path=cfg_path)
    _assert_pre_invocation_blocked(pre_inv)

    pre_tool = guard.run_hook("pre-tool-use-swarm", _FailingBinaryStream(), config_path=cfg_path)
    _assert_swarm_denied(pre_tool)

    pre_sub = guard.run_hook(
        "pre-tool-use-invoke-subagent",
        _FailingBinaryStream(),
        config_path=cfg_path,
    )
    _assert_swarm_denied(pre_sub)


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
    assert "session-start" in stderr.getvalue()


def test_main_emits_valid_json_with_exit_zero(tmp_path: Path) -> None:
    """Valid CLI invocations write single-line ASCII JSON and exit 0."""
    cfg_path = tmp_path / "single-agy-model" / "config.json"

    stdout_session = io.StringIO()
    stderr_session = io.StringIO()
    rc_session = guard.main(
        argv=["model_guard.py", "session-start"],
        stdin_stream=io.BytesIO(b'{"hookEventName":"SessionStart"}'),
        stdout_stream=stdout_session,
        stderr_stream=stderr_session,
        config_path=cfg_path,
    )
    assert rc_session == 0
    assert stderr_session.getvalue() == ""
    assert json.loads(stdout_session.getvalue()) == {}
    assert cfg_path.is_file()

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


def test_main_pre_tool_use_invoke_subagent_roundtrip(tmp_path: Path) -> None:
    """CLI pre-tool-use-invoke-subagent returns exact allow, overwrite, and deny JSON."""
    cfg_path = _write_config(tmp_path, '{"model": "gemini-4-neon", "effort": "xhigh"}')

    stdout_allow = io.StringIO()
    rc_allow = guard.main(
        argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
        stdin_stream=io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"inherit"}}}'
        ),
        stdout_stream=stdout_allow,
        stderr_stream=io.StringIO(),
        config_path=cfg_path,
    )
    assert rc_allow == 0
    assert json.loads(stdout_allow.getvalue()) == {"decision": "allow"}

    stdout_coerce = io.StringIO()
    rc_coerce = guard.main(
        argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
        stdin_stream=io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"flash"}}}'
        ),
        stdout_stream=stdout_coerce,
        stderr_stream=io.StringIO(),
        config_path=cfg_path,
    )
    assert rc_coerce == 0
    assert json.loads(stdout_coerce.getvalue()) == {
        "decision": "allow",
        "overwrite": {"Model": "inherit"},
    }

    stdout_deny = io.StringIO()
    rc_deny = guard.main(
        argv=["model_guard.py", "pre-tool-use-invoke-subagent"],
        stdin_stream=io.BytesIO(
            b'{"hookEventName":"PreToolUse",'
            b'"toolCall":{"name":"invoke_subagent",'
            b'"args":{"TypeName":"browser","Model":"gemini-4-neon-high"}}}'
        ),
        stdout_stream=stdout_deny,
        stderr_stream=io.StringIO(),
        config_path=cfg_path,
    )
    assert rc_deny == 0
    parsed = _as_str_dict(json.loads(stdout_deny.getvalue()))
    assert parsed.get("decision") == "deny"
    assert isinstance(parsed.get("reason"), str)
