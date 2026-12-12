#!/usr/bin/env python3
# Copyright (c) 2026 Richard Beauchamp
"""Fail-closed Antigravity lifecycle hook guard enforcing a single local SSOT model.

This script uses Python 3.9+ standard library modules exclusively and reads the
single-source-of-truth configuration file fresh on every invocation from:

- ``${XDG_CONFIG_HOME}/single-agy-model/config.json`` when ``XDG_CONFIG_HOME`` is set
  to a non-empty absolute path (per the XDG Base Directory Specification).
- ``~/.config/single-agy-model/config.json`` otherwise.

No default model or effort is hardcoded in runtime code. If the resolved config
path does not exist yet (checked via ``os.lstat`` without following symlinks),
the guard atomically bootstraps it (mode ``0o600``) from the strictly validated
bundled seed at ``scripts/default_config.json`` without ever overwriting an
existing file, symlink, directory, or FIFO. If bootstrapping fails or an
existing config is unreadable or invalid, all hooks fail closed before inference
with exit code 0 and an actionable message showing the resolved path and
required JSON structure.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    Final,
    Literal,
    NoReturn,
    TextIO,
    TypedDict,
    Union,
    cast,
    overload,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

CONFIG_DIR_NAME: Final[str] = "single-agy-model"
CONFIG_FILE_NAME: Final[str] = "config.json"
DEFAULT_CONFIG_FILE_NAME: Final[str] = "default_config.json"
DEFAULT_CONFIG_PATH: Final[Path] = Path(__file__).resolve().with_name(DEFAULT_CONFIG_FILE_NAME)
REQUIRED_CONFIG_KEYS: Final[frozenset[str]] = frozenset({"model", "effort"})

MODEL_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9._-]*", re.ASCII)
EFFORT_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]*", re.ASCII)

EXPECTED_SESSION_START_EVENT: Final[str] = "SessionStart"
EXPECTED_PRE_INVOCATION_EVENT: Final[str] = "PreInvocation"
EXPECTED_PRE_TOOL_USE_EVENT: Final[str] = "PreToolUse"
EXPECTED_SWARM_TOOL_NAME: Final[str] = "swarm"
EXPECTED_INVOKE_SUBAGENT_TOOL_NAME: Final[str] = "invoke_subagent"

SUBAGENT_INHERIT_MODEL: Final[str] = "inherit"
COERCIBLE_SUBAGENT_TIERS: Final[frozenset[str]] = frozenset({"flash", "flash_lite", "pro"})

CMD_SESSION_START: Final = "session-start"
CMD_PRE_INVOCATION: Final = "pre-invocation"
CMD_PRE_TOOL_USE_SWARM: Final = "pre-tool-use-swarm"
CMD_PRE_TOOL_USE_INVOKE_SUBAGENT: Final = "pre-tool-use-invoke-subagent"

MAX_CONFIG_BYTES: Final[int] = 64 * 1024
MAX_STDIN_BYTES: Final[int] = 16 * 1024 * 1024
MAX_JSON_NUMBER_CHARS: Final[int] = 4300
READ_CHUNK_BYTES: Final[int] = 8192
MAX_DISPLAY_VALUE_CHARS: Final[int] = 120
EXPECTED_CLI_ARGC: Final[int] = 2
SURROGATE_CODE_POINT_MIN: Final[int] = 0xD800
SURROGATE_CODE_POINT_MAX: Final[int] = 0xDFFF

DIR_MODE: Final[int] = 0o700
CONFIG_FILE_MODE: Final[int] = 0o600
TEMP_FILE_MAX_ATTEMPTS: Final[int] = 5

CONFIG_SNIPPET: Final[str] = '{\n  "model": "<model-slug>",\n  "effort": "<effort-or-null>"\n}'

HookMode = Literal[
    "session-start",
    "pre-invocation",
    "pre-tool-use-swarm",
    "pre-tool-use-invoke-subagent",
]


@dataclass(frozen=True)
class ModelPolicyConfig:
    """Validated local SSOT model and effort configuration."""

    model: str
    effort: str | None
    allowed_slug: str
    config_path: Path


class ErrorMessagePayload(TypedDict):
    """Payload for an injected ``errorMessage`` step."""

    userMessage: str


class InjectErrorStep(TypedDict):
    """Injected error step displayed to the user without invoking the model."""

    errorMessage: ErrorMessagePayload


class SessionStartOkResponse(TypedDict):
    """Empty SessionStart response emitting zero injected clutter."""


class SessionStartErrorResponse(TypedDict):
    """SessionStart response surfacing a fail-closed bootstrap or validation error."""

    injectSteps: list[InjectErrorStep]


class PreInvocationAllowResponse(TypedDict):
    """Empty PreInvocation response permitting model execution."""


class PreInvocationBlockResponse(TypedDict):
    """PreInvocation response that terminates execution prior to inference."""

    injectSteps: list[InjectErrorStep]
    terminationBehavior: Literal["terminate"]


class PreToolUseAllowResponse(TypedDict):
    """PreToolUse response permitting the matched tool execution."""

    decision: Literal["allow"]


class PreToolUseOverwriteAllowResponse(TypedDict):
    """PreToolUse response permitting execution while coercing tool arguments."""

    decision: Literal["allow"]
    overwrite: dict[str, object]


class PreToolUseDenyResponse(TypedDict):
    """PreToolUse response blocking the matched tool execution."""

    decision: Literal["deny"]
    reason: str


HookResponse = Union[
    SessionStartOkResponse,
    SessionStartErrorResponse,
    PreInvocationAllowResponse,
    PreInvocationBlockResponse,
    PreToolUseAllowResponse,
    PreToolUseOverwriteAllowResponse,
    PreToolUseDenyResponse,
]


class PayloadError(ValueError):
    """Raised when hook stdin cannot be read, decoded, or parsed as a strict JSON object."""


class ConfigError(ValueError):
    """Raised when local SSOT config is missing, unreadable, unbootstrappable, or invalid."""


class _StrictJsonError(ValueError):
    """Internal error for strict JSON violations (duplicates, surrogates, non-finite, big nums)."""


class _ConfigDetailError(ValueError):
    """Internal error carrying an unformatted config read or validation detail."""


@dataclass(frozen=True)
class _PreToolUseArgsOk:
    """Validated ``PreToolUse`` tool arguments object."""

    args: dict[str, object]
    kind: Literal["ok"] = "ok"


@dataclass(frozen=True)
class _PreToolUseArgsError:
    """Fail-closed validation error for a ``PreToolUse`` payload envelope."""

    detail: str
    kind: Literal["error"] = "error"


_PreToolUseArgsResult = Union[_PreToolUseArgsOk, _PreToolUseArgsError]


@dataclass(frozen=True)
class _SubagentSpecAllow:
    """Subagent spec already satisfies ``Model='inherit'`` without overwrite."""

    kind: Literal["allow"] = "allow"


@dataclass(frozen=True)
class _SubagentSpecCoerce:
    """Subagent spec requires coercing ``Model`` to ``'inherit'``."""

    kind: Literal["coerce"] = "coerce"


@dataclass(frozen=True)
class _SubagentSpecDeny:
    """Subagent spec violates policy and must fail closed."""

    reason: str
    kind: Literal["deny"] = "deny"


_SubagentSpecResult = Union[_SubagentSpecAllow, _SubagentSpecCoerce, _SubagentSpecDeny]


@dataclass(frozen=True)
class _SubagentsBatchEmpty:
    """Validated ``Subagents`` batch is empty, requiring top-level ``Model`` inspection."""

    kind: Literal["empty"] = "empty"


@dataclass(frozen=True)
class _SubagentsBatchAllow:
    """Validated non-empty ``Subagents`` batch already satisfies ``Model='inherit'``."""

    kind: Literal["allow"] = "allow"


@dataclass(frozen=True)
class _SubagentsBatchCoerce:
    """Validated non-empty ``Subagents`` batch requiring a ``Subagents`` overwrite."""

    subagents: list[object]
    kind: Literal["coerce"] = "coerce"


@dataclass(frozen=True)
class _SubagentsBatchDeny:
    """Invalid ``Subagents`` value or entry that must fail closed."""

    reason: str
    kind: Literal["deny"] = "deny"


_SubagentsBatchResult = Union[
    _SubagentsBatchEmpty,
    _SubagentsBatchAllow,
    _SubagentsBatchCoerce,
    _SubagentsBatchDeny,
]


def _assert_never(value: NoReturn) -> NoReturn:
    """Enforce static exhaustiveness over closed ``Literal`` and union domains."""
    msg = f"Unhandled value: {value!r}"
    raise AssertionError(msg)


def _contains_surrogate(value: str) -> bool:
    """Return True if ``value`` contains any unpaired UTF-16 surrogate (U+D800..U+DFFF)."""
    if value.isascii():
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return True
    else:
        return False


def _validate_no_surrogates(
    value: object,
    *,
    error_cls: type[ValueError],
    context: str,
) -> None:
    """Reject unpaired UTF-16 surrogates iteratively in any nested string key or value."""
    stack: list[object] = [value]
    seen_containers: set[int] = set()
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if _contains_surrogate(current):
                msg = f"Unpaired UTF-16 surrogate in {context} is not permitted."
                raise error_cls(msg)
        elif isinstance(current, dict):
            mapping = cast("dict[object, object]", current)
            obj_id = id(mapping)
            if obj_id in seen_containers:
                continue
            seen_containers.add(obj_id)
            for key, item in mapping.items():
                stack.append(item)
                stack.append(key)
        elif isinstance(current, (list, tuple)):
            seq = cast("list[object] | tuple[object, ...]", current)
            obj_id = id(seq)
            if obj_id in seen_containers:
                continue
            seen_containers.add(obj_id)
            stack.extend(seq)


def _format_value_for_message(value: object) -> str:
    """Render an untrusted value safely as bounded ASCII for user-facing error text."""
    if isinstance(value, str):
        if len(value) == 0:
            return "<empty>"
        if len(value) > MAX_DISPLAY_VALUE_CHARS:
            prefix = ascii(value[:MAX_DISPLAY_VALUE_CHARS])
            return f"{prefix}...(truncated, len={len(value)})"
        return ascii(value)
    return f"<{type(value).__name__}>"


def _format_path_for_message(path: Path | str) -> str:
    """Render a filesystem path safely for error text without surrogates or control chars."""
    raw = os.fspath(path)
    if raw.isascii() and raw.isprintable():
        return raw
    return "".join(
        ascii(ch)[1:-1]
        if (SURROGATE_CODE_POINT_MIN <= ord(ch) <= SURROGATE_CODE_POINT_MAX or not ch.isprintable())
        else ch
        for ch in raw
    )


def _format_config_guidance(config_path: Path, detail: str) -> str:
    """Format an actionable fail-closed error showing config path and required 4-line JSON."""
    safe_path = _format_path_for_message(config_path)
    return f"{detail} Create or fix '{safe_path}' with:\n{CONFIG_SNIPPET}"


def _error_session_start(message: str) -> SessionStartErrorResponse:
    """Build a fail-closed SessionStart error response."""
    return {
        "injectSteps": [
            {
                "errorMessage": {
                    "userMessage": f"Blocked by single-agy-model: {message}",
                }
            }
        ]
    }


def _block_pre_invocation(message: str) -> PreInvocationBlockResponse:
    """Build a fail-closed PreInvocation termination response."""
    return {
        "injectSteps": [
            {
                "errorMessage": {
                    "userMessage": f"Blocked by single-agy-model: {message}",
                }
            }
        ],
        "terminationBehavior": "terminate",
    }


def _deny_swarm(message: str) -> PreToolUseDenyResponse:
    """Build a fail-closed PreToolUse denial response."""
    return {
        "decision": "deny",
        "reason": f"Blocked by single-agy-model: {message}",
    }


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Decode JSON objects while rejecting duplicate keys to avoid parser differentials."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            msg = f"Duplicate JSON key {_format_value_for_message(key)} is not permitted."
            raise _StrictJsonError(msg)
        result[key] = value
    return result


def _reject_json_constant(token: str) -> NoReturn:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    msg = f"Non-standard JSON constant {_format_value_for_message(token)} is not permitted."
    raise _StrictJsonError(msg)


def _parse_bounded_int(token: str) -> int:
    """Parse a JSON integer while bounding digit count against CVE-2020-10735 DoS on Python 3.9."""
    if len(token.lstrip("-")) > MAX_JSON_NUMBER_CHARS:
        msg = f"JSON integer exceeded the {MAX_JSON_NUMBER_CHARS}-digit limit."
        raise _StrictJsonError(msg)
    return int(token)


def _parse_bounded_float(token: str) -> float:
    """Parse a finite JSON float while bounding literal length against pathological inputs."""
    if len(token) > MAX_JSON_NUMBER_CHARS:
        msg = f"JSON number exceeded the {MAX_JSON_NUMBER_CHARS}-character limit."
        raise _StrictJsonError(msg)
    value = float(token)
    if not math.isfinite(value):
        msg = f"Non-finite JSON number {_format_value_for_message(token)} is not permitted."
        raise _StrictJsonError(msg)
    return value


def _narrow_str_dict(value: object) -> dict[str, object] | None:
    """Narrow an arbitrary object to ``dict[str, object]`` when all keys are strings."""
    if not isinstance(value, dict):
        return None
    raw_mapping = cast("dict[object, object]", value)
    narrowed: dict[str, object] = {}
    for raw_key, raw_val in raw_mapping.items():
        if not isinstance(raw_key, str):
            return None
        narrowed[raw_key] = raw_val
    return narrowed


def _parse_strict_json_object(
    raw_bytes: bytes,
    *,
    max_bytes: int,
    label: str,
) -> dict[str, object]:
    """Strictly decode bounded UTF-8 bytes into a JSON object without duplicate keys/surrogates."""
    if len(raw_bytes) > max_bytes:
        msg = f"{label} exceeded the {max_bytes}-byte limit."
        raise ValueError(msg)
    if len(raw_bytes) == 0:
        msg = f"{label} is empty."
        raise ValueError(msg)
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        msg = f"{label} is not valid UTF-8."
        raise ValueError(msg) from exc

    try:
        parsed: object = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
            parse_int=_parse_bounded_int,
            parse_float=_parse_bounded_float,
        )
    except _StrictJsonError:
        raise
    except (ValueError, RecursionError) as exc:
        msg = f"{label} is not valid JSON."
        raise ValueError(msg) from exc

    _validate_no_surrogates(parsed, error_cls=_StrictJsonError, context=label)

    narrowed = _narrow_str_dict(parsed)
    if narrowed is None:
        msg = f"{label} must be a JSON object."
        raise ValueError(msg)
    return narrowed


def _validate_absolute_home(candidate: Path, source: str) -> Path:
    """Verify a resolved home directory is non-empty, NUL-free, valid UTF-8, and absolute."""
    raw = os.fspath(candidate)
    if raw == "" or "\x00" in raw or _contains_surrogate(raw) or not candidate.is_absolute():
        msg = (
            f"Invalid {source} directory ({_format_value_for_message(raw)}): "
            "must be a non-empty valid UTF-8 absolute path to locate "
            f"~/.config/{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME}."
        )
        raise ConfigError(msg)
    return candidate


def resolve_config_path(
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Resolve the SSOT config path per the XDG Base Directory Specification."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    xdg_config_home = effective_env.get("XDG_CONFIG_HOME", "")
    if _contains_surrogate(xdg_config_home):
        msg = (
            "Invalid XDG_CONFIG_HOME environment variable "
            f"({_format_value_for_message(xdg_config_home)}): "
            "must be valid UTF-8 to locate "
            f"${{XDG_CONFIG_HOME}}/{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME}."
        )
        raise ConfigError(msg)
    if xdg_config_home != "" and "\x00" not in xdg_config_home:
        xdg_path = Path(xdg_config_home)
        if xdg_path.is_absolute():
            return xdg_path / CONFIG_DIR_NAME / CONFIG_FILE_NAME

    if home_dir is not None:
        base_home = _validate_absolute_home(home_dir, "home_dir")
    elif "HOME" in effective_env:
        raw_home = effective_env["HOME"]
        if raw_home == "" or "\x00" in raw_home or _contains_surrogate(raw_home):
            msg = (
                f"Invalid HOME environment variable ({_format_value_for_message(raw_home)}): "
                "must be a non-empty valid UTF-8 absolute path to locate "
                f"~/.config/{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME}."
            )
            raise ConfigError(msg)
        base_home = _validate_absolute_home(Path(raw_home), "HOME")
    else:
        try:
            detected_home = Path.home()
        except RuntimeError as exc:
            msg = (
                "Cannot determine user home directory to locate "
                f"~/.config/{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME}."
            )
            raise ConfigError(msg) from exc
        base_home = _validate_absolute_home(detected_home, "home")

    return base_home / ".config" / CONFIG_DIR_NAME / CONFIG_FILE_NAME


def _open_regular_file_fd(file_path: Path, label: str) -> int:
    """Open ``file_path`` read-only and non-blocking so FIFOs never hang."""
    path_str = os.fspath(file_path)
    if "\x00" in path_str:
        msg = f"Invalid {label} path containing NUL byte."
        raise _ConfigDetailError(msg)
    if _contains_surrogate(path_str):
        msg = f"Invalid {label} path containing unpaired UTF-16 surrogates."
        raise _ConfigDetailError(msg)

    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    safe_path = _format_path_for_message(file_path)
    try:
        return os.open(path_str, flags)
    except FileNotFoundError as exc:
        msg = f"{label} not found at '{safe_path}'."
        raise _ConfigDetailError(msg) from exc
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = f"Cannot open {label} '{safe_path}' ({reason})."
        raise _ConfigDetailError(msg) from exc


def _read_regular_fd(fd: int, file_path: Path, max_bytes: int, label: str) -> bytes:
    """Verify an open file descriptor is a regular file and read up to ``max_bytes``."""
    safe_path = _format_path_for_message(file_path)
    try:
        file_stat = os.fstat(fd)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = f"Failed inspecting {label} '{safe_path}' ({reason})."
        raise _ConfigDetailError(msg) from exc

    if not stat.S_ISREG(file_stat.st_mode):
        msg = f"{label} path '{safe_path}' is not a regular file."
        raise _ConfigDetailError(msg)
    if file_stat.st_size > max_bytes:
        msg = f"{label} '{safe_path}' exceeded the {max_bytes}-byte limit."
        raise _ConfigDetailError(msg)

    chunks: list[bytes] = []
    total = 0
    try:
        while total <= max_bytes:
            chunk = os.read(fd, min(READ_CHUNK_BYTES, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = f"Failed reading {label} '{safe_path}' ({reason})."
        raise _ConfigDetailError(msg) from exc

    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        msg = f"{label} '{safe_path}' exceeded the {max_bytes}-byte limit."
        raise _ConfigDetailError(msg)
    return raw


def _read_regular_file_bytes(file_path: Path, max_bytes: int, label: str) -> bytes:
    """Safely read bounded bytes from a regular file, raising ``_ConfigDetailError`` on error."""
    fd = _open_regular_file_fd(file_path, label)
    try:
        return _read_regular_fd(fd, file_path, max_bytes, label)
    finally:
        os.close(fd)


def read_config_bytes(config_path: Path, *, max_bytes: int = MAX_CONFIG_BYTES) -> bytes:
    """Safely read bounded bytes from a regular file (following symlinks, rejecting FIFOs/dirs)."""
    try:
        return _read_regular_file_bytes(config_path, max_bytes, "Config file")
    except _ConfigDetailError as exc:
        msg = _format_config_guidance(config_path, str(exc))
        raise ConfigError(msg) from exc


def _validate_config_bytes(
    raw_bytes: bytes,
    config_path: Path,
    *,
    max_bytes: int,
    label: str,
) -> ModelPolicyConfig:
    """Validate raw config bytes against the closed ``{model, effort}`` schema."""
    try:
        cfg = _parse_strict_json_object(
            raw_bytes,
            max_bytes=max_bytes,
            label=label,
        )
    except ValueError as exc:
        raise _ConfigDetailError(str(exc)) from exc

    keys = set(cfg.keys())
    unknown_keys = sorted(keys - REQUIRED_CONFIG_KEYS)
    if unknown_keys:
        joined = ", ".join(ascii(key) for key in unknown_keys)
        msg = f"{label} contains unknown key(s): {joined}."
        raise _ConfigDetailError(msg)

    missing_keys = sorted(REQUIRED_CONFIG_KEYS - keys)
    if missing_keys:
        joined = ", ".join(ascii(key) for key in missing_keys)
        msg = f"{label} is missing required key(s): {joined}."
        raise _ConfigDetailError(msg)

    model = cfg["model"]
    if not isinstance(model, str) or MODEL_SLUG_RE.fullmatch(model) is None:
        msg = (
            f"Config 'model' ({_format_value_for_message(model)}) must match "
            "'^[a-z0-9][a-z0-9._-]*$'."
        )
        raise _ConfigDetailError(msg)

    effort = cfg["effort"]
    if effort is None:
        return ModelPolicyConfig(
            model=model,
            effort=None,
            allowed_slug=model,
            config_path=config_path,
        )

    if not isinstance(effort, str) or EFFORT_SLUG_RE.fullmatch(effort) is None:
        msg = (
            f"Config 'effort' ({_format_value_for_message(effort)}) must be null or match "
            "'^[a-z0-9][a-z0-9_-]*$'."
        )
        raise _ConfigDetailError(msg)

    suffix = f"-{effort}"
    if model.endswith(suffix):
        msg = (
            f"Config 'model' ({_format_value_for_message(model)}) already ends with "
            f"'{suffix}'; remove the duplicate effort suffix from 'model' or set 'effort' to null."
        )
        raise _ConfigDetailError(msg)

    return ModelPolicyConfig(
        model=model,
        effort=effort,
        allowed_slug=f"{model}-{effort}",
        config_path=config_path,
    )


def parse_config_bytes(
    raw_bytes: bytes,
    config_path: Path,
    *,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> ModelPolicyConfig:
    """Validate raw SSOT config bytes against the closed ``{model, effort}`` schema."""
    safe_path = _format_path_for_message(config_path)
    try:
        return _validate_config_bytes(
            raw_bytes,
            config_path,
            max_bytes=max_bytes,
            label=f"Config file '{safe_path}'",
        )
    except _ConfigDetailError as exc:
        msg = _format_config_guidance(config_path, str(exc))
        raise ConfigError(msg) from exc


def _load_validated_seed_bytes(
    seed_path: Path,
    config_path: Path,
    max_bytes: int,
) -> bytes:
    """Read and strictly validate the bundled seed file before creating any user config files."""
    safe_seed = _format_path_for_message(seed_path)
    try:
        seed_bytes = _read_regular_file_bytes(seed_path, max_bytes, "Bundled default config")
        _validate_config_bytes(
            seed_bytes,
            seed_path,
            max_bytes=max_bytes,
            label=f"Bundled default config '{safe_seed}'",
        )
    except _ConfigDetailError as exc:
        msg = _format_config_guidance(
            config_path,
            f"Cannot bootstrap config from bundled default '{safe_seed}': {exc}",
        )
        raise ConfigError(msg) from exc
    return seed_bytes


def _open_bootstrap_dir_fd(parent_dir: Path, config_path: Path) -> int:
    """Open ``parent_dir`` without following a symlink at the leaf directory."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    safe_parent = _format_path_for_message(parent_dir)
    try:
        return os.open(os.fspath(parent_dir), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP or (exc.errno == errno.ENOTDIR and parent_dir.is_symlink()):
            detail = f"Refusing to bootstrap config inside symlinked directory '{safe_parent}'."
        else:
            reason = exc.strerror or type(exc).__name__
            detail = f"Cannot open config directory '{safe_parent}' ({reason})."
        msg = _format_config_guidance(config_path, detail)
        raise ConfigError(msg) from exc


def _create_temp_config_fd(dir_fd: int, config_path: Path) -> tuple[str, int]:
    """Create a unique sibling temp file in ``dir_fd`` with mode ``0o600``."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    safe_parent = _format_path_for_message(config_path.parent)
    last_exc: OSError | None = None
    for _ in range(TEMP_FILE_MAX_ATTEMPTS):
        tmp_name = f".{config_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(tmp_name, flags, CONFIG_FILE_MODE, dir_fd=dir_fd)
        except FileExistsError as exc:
            last_exc = exc
            continue
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            msg = _format_config_guidance(
                config_path,
                f"Cannot create temporary bootstrap file in '{safe_parent}' ({reason}).",
            )
            raise ConfigError(msg) from exc
        else:
            return tmp_name, fd

    reason = (last_exc.strerror if last_exc is not None else None) or "File exists"
    msg = _format_config_guidance(
        config_path,
        f"Cannot create unique temporary bootstrap file in '{safe_parent}' ({reason}).",
    )
    raise ConfigError(msg) from last_exc


def _write_all_fd(fd: int, data: bytes, config_path: Path) -> None:
    """Write all bytes in ``data`` to ``fd``, handling short writes cleanly."""
    safe_config = _format_path_for_message(config_path)
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            chunk_len = os.write(fd, view[written:])
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            msg = _format_config_guidance(
                config_path,
                f"Cannot write temporary bootstrap config for '{safe_config}' ({reason}).",
            )
            raise ConfigError(msg) from exc
        if chunk_len <= 0:
            msg = _format_config_guidance(
                config_path,
                f"Cannot write temporary bootstrap config for '{safe_config}' (short write).",
            )
            raise ConfigError(msg)
        written += chunk_len


def _close_bootstrap_tmp_fd(fd: int, config_path: Path) -> None:
    """Close temporary bootstrap file descriptor, wrapping flush/close errors as ConfigError."""
    safe_config = _format_path_for_message(config_path)
    try:
        os.close(fd)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = _format_config_guidance(
            config_path,
            f"Cannot finalize temporary bootstrap config for '{safe_config}' ({reason}).",
        )
        raise ConfigError(msg) from exc


def _link_bootstrap_config(dir_fd: int, tmp_name: str, config_path: Path) -> None:
    """Atomically publish ``tmp_name`` to ``config_path.name`` without overwriting."""
    safe_config = _format_path_for_message(config_path)
    try:
        os.link(tmp_name, config_path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except FileExistsError:
        # A concurrent hook or an existing entry already occupies config_path; never overwrite.
        return
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        unsupported_link_errnos = {
            errno.EPERM,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.ENOSYS,
            errno.EXDEV,
        }
        if exc.errno in unsupported_link_errnos:
            detail = (
                f"Filesystem does not support atomic non-overwriting link for "
                f"'{safe_config}' ({reason}); refusing to overwrite."
            )
        else:
            detail = f"Cannot publish bootstrap config '{safe_config}' ({reason})."
        msg = _format_config_guidance(config_path, detail)
        raise ConfigError(msg) from exc


def _write_and_publish_bootstrap_config(
    dir_fd: int,
    seed_bytes: bytes,
    config_path: Path,
) -> None:
    """Write ``seed_bytes`` to a unique temp file in ``dir_fd`` and link it atomically."""
    tmp_name, tmp_fd = _create_temp_config_fd(dir_fd, config_path)
    try:
        tmp_closed = False
        try:
            _write_all_fd(tmp_fd, seed_bytes, config_path)
            tmp_closed = True
            _close_bootstrap_tmp_fd(tmp_fd, config_path)
        finally:
            if not tmp_closed:
                with contextlib.suppress(OSError):
                    os.close(tmp_fd)
        _link_bootstrap_config(dir_fd, tmp_name, config_path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dir_fd)


def ensure_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    default_config_path: Path | None = None,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> Path:
    """Atomically bootstrap the local SSOT config if absent, never overwriting existing entries."""
    resolved_path = (
        resolve_config_path(env=env, home_dir=home_dir) if config_path is None else config_path
    )
    path_str = os.fspath(resolved_path)
    if "\x00" in path_str:
        msg = _format_config_guidance(resolved_path, "Invalid config path containing NUL byte.")
        raise ConfigError(msg)
    if _contains_surrogate(path_str):
        msg = _format_config_guidance(
            resolved_path,
            "Invalid config path containing unpaired UTF-16 surrogates.",
        )
        raise ConfigError(msg)

    safe_resolved = _format_path_for_message(resolved_path)
    try:
        os.lstat(path_str)
    except FileNotFoundError:
        pass
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = _format_config_guidance(
            resolved_path,
            f"Cannot inspect config path '{safe_resolved}' ({reason}).",
        )
        raise ConfigError(msg) from exc
    else:
        return resolved_path

    if resolved_path.name in {"", ".", ".."}:
        msg = _format_config_guidance(
            resolved_path,
            f"Invalid config filename for '{safe_resolved}'.",
        )
        raise ConfigError(msg)

    seed_path = DEFAULT_CONFIG_PATH if default_config_path is None else default_config_path
    seed_bytes = _load_validated_seed_bytes(seed_path, resolved_path, max_bytes)

    parent_dir = resolved_path.parent
    safe_parent = _format_path_for_message(parent_dir)
    try:
        parent_dir.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = _format_config_guidance(
            resolved_path,
            f"Cannot create config directory '{safe_parent}' ({reason}).",
        )
        raise ConfigError(msg) from exc

    dir_fd = _open_bootstrap_dir_fd(parent_dir, resolved_path)
    try:
        _write_and_publish_bootstrap_config(dir_fd, seed_bytes, resolved_path)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)

    return resolved_path


def load_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    default_config_path: Path | None = None,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> ModelPolicyConfig:
    """Auto-bootstrap (if absent) and strictly validate the local SSOT config fresh from disk."""
    resolved_path = ensure_config(
        config_path=config_path,
        env=env,
        home_dir=home_dir,
        default_config_path=default_config_path,
        max_bytes=max_bytes,
    )
    raw_bytes = read_config_bytes(resolved_path, max_bytes=max_bytes)
    return parse_config_bytes(raw_bytes, resolved_path, max_bytes=max_bytes)


def parse_json_payload(raw_bytes: bytes, *, max_bytes: int = MAX_STDIN_BYTES) -> dict[str, object]:
    """Strictly decode hook stdin UTF-8 bytes into a top-level JSON object."""
    try:
        return _parse_strict_json_object(
            raw_bytes,
            max_bytes=max_bytes,
            label="Hook stdin payload",
        )
    except ValueError as exc:
        raise PayloadError(str(exc)) from exc


def read_stdin_payload(
    stream: BinaryIO,
    *,
    max_bytes: int = MAX_STDIN_BYTES,
) -> dict[str, object]:
    """Read a bounded byte payload from ``stream`` across short reads and parse as a JSON object."""
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        chunk = stream.read(min(READ_CHUNK_BYTES, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return parse_json_payload(b"".join(chunks), max_bytes=max_bytes)


def _validate_hook_event(data: dict[str, object], expected_event: str) -> str | None:
    """Return an error detail if ``hookEventName`` is present and mismatches ``expected_event``."""
    if "hookEventName" not in data:
        return None
    hook_event = data["hookEventName"]
    if not isinstance(hook_event, str) or hook_event != expected_event:
        return (
            f"Unexpected hookEventName {_format_value_for_message(hook_event)}; "
            f"expected '{expected_event}'."
        )
    return None


def evaluate_session_start(
    payload: object,
) -> SessionStartOkResponse | SessionStartErrorResponse:
    """Validate a ``SessionStart`` hook payload envelope."""
    data = _narrow_str_dict(payload)
    if data is None:
        return _error_session_start("Invalid SessionStart payload: expected a JSON object.")

    event_error = _validate_hook_event(data, EXPECTED_SESSION_START_EVENT)
    if event_error is not None:
        return _error_session_start(event_error)

    return {}


def evaluate_pre_invocation(
    payload: object,
    allowed_slug: str,
) -> PreInvocationAllowResponse | PreInvocationBlockResponse:
    """Evaluate a ``PreInvocation`` payload and fail closed unless exact match succeeds."""
    data = _narrow_str_dict(payload)
    if data is None:
        return _block_pre_invocation(
            f"Invalid PreInvocation payload: expected a JSON object. "
            f"Only '{allowed_slug}' is permitted."
        )

    event_error = _validate_hook_event(data, EXPECTED_PRE_INVOCATION_EVENT)
    if event_error is not None:
        return _block_pre_invocation(f"{event_error} Only '{allowed_slug}' is permitted.")

    if "modelName" not in data:
        return _block_pre_invocation(
            f"Missing required 'modelName' field. Only '{allowed_slug}' is permitted."
        )

    model_name = data["modelName"]
    if not isinstance(model_name, str):
        return _block_pre_invocation(
            f"Invalid non-string 'modelName' ({_format_value_for_message(model_name)}). "
            f"Only '{allowed_slug}' is permitted."
        )

    if model_name != allowed_slug:
        return _block_pre_invocation(
            f"Model {_format_value_for_message(model_name)} is not permitted. "
            f"Only '{allowed_slug}' is permitted."
        )

    return {}


def _find_case_variant_key(mapping: Mapping[str, object], canonical: str) -> str | None:
    """Return the first key in ``mapping`` that differs from ``canonical`` only by case."""
    target = canonical.casefold()
    for key in mapping:
        if key != canonical and key.casefold() == target:
            return key
    return None


def _extract_pre_tool_use_args(
    payload: object,
    expected_tool_name: str,
) -> _PreToolUseArgsResult:
    """Validate PreToolUse envelope and return a discriminated args or error result."""
    data = _narrow_str_dict(payload)
    if data is None:
        return _PreToolUseArgsError(detail="Invalid PreToolUse payload: expected a JSON object.")

    event_error = _validate_hook_event(data, EXPECTED_PRE_TOOL_USE_EVENT)
    if event_error is not None:
        return _PreToolUseArgsError(detail=event_error)

    tool_call = _narrow_str_dict(data.get("toolCall"))
    if tool_call is None:
        return _PreToolUseArgsError(detail="Missing or invalid 'toolCall' object.")

    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or tool_name != expected_tool_name:
        detail = (
            f"Unexpected toolCall.name {_format_value_for_message(tool_name)}; "
            f"expected '{expected_tool_name}'."
        )
        return _PreToolUseArgsError(detail=detail)

    tool_args = _narrow_str_dict(tool_call.get("args"))
    if tool_args is None:
        return _PreToolUseArgsError(
            detail=f"Missing or invalid 'toolCall.args' object for {expected_tool_name}."
        )

    return _PreToolUseArgsOk(args=tool_args)


def evaluate_pre_tool_use_swarm(
    payload: object,
    allowed_slug: str,
) -> PreToolUseAllowResponse | PreToolUseDenyResponse:
    """Evaluate a ``PreToolUse`` payload for ``swarm`` against the configured model slug."""
    extracted = _extract_pre_tool_use_args(payload, EXPECTED_SWARM_TOOL_NAME)
    if extracted.kind == "error":
        return _deny_swarm(
            f"{extracted.detail} Only '{allowed_slug}' or an inherited model "
            "(omitted/empty) is permitted."
        )
    tool_args = extracted.args

    model_variant = _find_case_variant_key(tool_args, "model")
    if model_variant is not None:
        return _deny_swarm(
            f"Unexpected swarm argument {_format_value_for_message(model_variant)}; "
            f"use canonical 'model' with '{allowed_slug}' or omit it to inherit."
        )

    if "model" not in tool_args or tool_args["model"] is None:
        # Omitted or null `model` inherits the coordinator's model (which PreInvocation gates).
        return {"decision": "allow"}

    requested_model = tool_args["model"]
    if not isinstance(requested_model, str):
        return _deny_swarm(
            f"Invalid non-string swarm 'model' argument "
            f"({_format_value_for_message(requested_model)}). "
            f"Only '{allowed_slug}' or an inherited model (omitted/empty) is permitted."
        )

    if requested_model not in {"", allowed_slug}:
        return _deny_swarm(
            f"Swarm worker model {_format_value_for_message(requested_model)} is not permitted. "
            f"Only '{allowed_slug}' or an inherited model (omitted/empty) is permitted."
        )

    return {"decision": "allow"}


def _inspect_subagent_model_spec(
    spec: dict[str, object],
    allowed_slug: str,
) -> _SubagentSpecResult:
    """Validate a subagent spec and return an allow, coerce, or deny outcome."""
    model_variant = _find_case_variant_key(spec, "Model")
    if model_variant is not None:
        msg = (
            f"Unexpected subagent argument {_format_value_for_message(model_variant)}; "
            f"use canonical Model='{SUBAGENT_INHERIT_MODEL}' to inherit '{allowed_slug}'."
        )
        return _SubagentSpecDeny(reason=msg)

    if "Model" not in spec or spec["Model"] is None or spec["Model"] == "":
        return _SubagentSpecCoerce()

    requested = spec["Model"]
    if not isinstance(requested, str):
        msg = (
            f"Invalid non-string subagent 'Model' argument "
            f"({_format_value_for_message(requested)}). "
            f"Only '{SUBAGENT_INHERIT_MODEL}' is permitted to inherit '{allowed_slug}'."
        )
        return _SubagentSpecDeny(reason=msg)

    if requested == SUBAGENT_INHERIT_MODEL:
        return _SubagentSpecAllow()

    if requested in COERCIBLE_SUBAGENT_TIERS:
        return _SubagentSpecCoerce()

    msg = (
        f"Subagent Model {_format_value_for_message(requested)} is not permitted. "
        f"Only '{SUBAGENT_INHERIT_MODEL}' is permitted to inherit '{allowed_slug}'."
    )
    return _SubagentSpecDeny(reason=msg)


def _evaluate_subagents_batch(
    raw_subagents: object,
    allowed_slug: str,
) -> _SubagentsBatchResult:
    """Validate a batched ``Subagents`` list and return a discriminated batch outcome."""
    if not isinstance(raw_subagents, list):
        msg = (
            f"Invalid 'Subagents' argument ({_format_value_for_message(raw_subagents)}): "
            f"expected a list of subagent specs inheriting '{allowed_slug}'."
        )
        return _SubagentsBatchDeny(reason=msg)

    raw_items = cast("list[object]", raw_subagents)
    if not raw_items:
        return _SubagentsBatchEmpty()

    updated_specs: list[object] = []
    any_modified = False
    for raw_item in raw_items:
        spec = _narrow_str_dict(raw_item)
        if spec is None:
            msg = (
                f"Invalid entry in 'Subagents' ({_format_value_for_message(raw_item)}): "
                f"expected a JSON object inheriting '{allowed_slug}'."
            )
            return _SubagentsBatchDeny(reason=msg)
        spec_result = _inspect_subagent_model_spec(spec, allowed_slug)
        if spec_result.kind == "deny":
            return _SubagentsBatchDeny(reason=spec_result.reason)
        if spec_result.kind == "coerce":
            coerced = dict(spec)
            coerced["Model"] = SUBAGENT_INHERIT_MODEL
            updated_specs.append(coerced)
            any_modified = True
        elif spec_result.kind == "allow":
            updated_specs.append(spec)
        else:
            _assert_never(spec_result)

    return (
        _SubagentsBatchCoerce(subagents=updated_specs) if any_modified else _SubagentsBatchAllow()
    )


def _apply_top_level_subagent_overwrite(
    tool_args: dict[str, object],
    allowed_slug: str,
    overwrite: dict[str, object],
) -> PreToolUseDenyResponse | None:
    """Inspect top-level ``Model`` and record overwrite or return a deny response."""
    top_result = _inspect_subagent_model_spec(tool_args, allowed_slug)
    if top_result.kind == "deny":
        return _deny_swarm(top_result.reason)
    if top_result.kind == "coerce":
        overwrite["Model"] = SUBAGENT_INHERIT_MODEL
        return None
    if top_result.kind == "allow":
        return None
    _assert_never(top_result)


def _evaluate_batched_invoke_subagent_args(
    tool_args: dict[str, object],
    allowed_slug: str,
) -> PreToolUseAllowResponse | PreToolUseOverwriteAllowResponse | PreToolUseDenyResponse:
    """Validate and coerce ``invoke_subagent`` args containing a ``Subagents`` batch."""
    batch_result = _evaluate_subagents_batch(tool_args["Subagents"], allowed_slug)
    if batch_result.kind == "deny":
        return _deny_swarm(batch_result.reason)
    if batch_result.kind == "empty":
        batch_is_empty = True
        coerced_subagents: list[object] | None = None
    elif batch_result.kind == "allow":
        batch_is_empty = False
        coerced_subagents = None
    elif batch_result.kind == "coerce":
        batch_is_empty = False
        coerced_subagents = batch_result.subagents
    else:
        _assert_never(batch_result)

    overwrite: dict[str, object] = {}
    if batch_is_empty or len(tool_args) > 1:
        top_deny = _apply_top_level_subagent_overwrite(tool_args, allowed_slug, overwrite)
        if top_deny is not None:
            return top_deny

    if coerced_subagents is not None:
        overwrite["Subagents"] = coerced_subagents
    if overwrite:
        return {"decision": "allow", "overwrite": overwrite}
    return {"decision": "allow"}


def evaluate_pre_tool_use_invoke_subagent(
    payload: object,
    allowed_slug: str,
) -> PreToolUseAllowResponse | PreToolUseOverwriteAllowResponse | PreToolUseDenyResponse:
    """Evaluate a ``PreToolUse`` payload for ``invoke_subagent``, enforcing ``Model='inherit'``."""
    extracted = _extract_pre_tool_use_args(payload, EXPECTED_INVOKE_SUBAGENT_TOOL_NAME)
    if extracted.kind == "error":
        return _deny_swarm(
            f"{extracted.detail} Subagents must use Model='{SUBAGENT_INHERIT_MODEL}' "
            f"to inherit '{allowed_slug}'."
        )
    tool_args = extracted.args

    subagents_variant = _find_case_variant_key(tool_args, "Subagents")
    if subagents_variant is not None:
        return _deny_swarm(
            f"Unexpected invoke_subagent argument {_format_value_for_message(subagents_variant)}; "
            f"use canonical 'Subagents' and Model='{SUBAGENT_INHERIT_MODEL}' "
            f"to inherit '{allowed_slug}'."
        )

    if "Subagents" in tool_args:
        return _evaluate_batched_invoke_subagent_args(tool_args, allowed_slug)

    spec_result = _inspect_subagent_model_spec(tool_args, allowed_slug)
    if spec_result.kind == "deny":
        return _deny_swarm(spec_result.reason)
    if spec_result.kind == "coerce":
        return {"decision": "allow", "overwrite": {"Model": SUBAGENT_INHERIT_MODEL}}
    if spec_result.kind == "allow":
        return {"decision": "allow"}
    _assert_never(spec_result)


def _serialize_response(response: HookResponse) -> str:
    """Serialize a hook response as strict compact ASCII-only JSON with a trailing newline."""
    _validate_no_surrogates(response, error_cls=ValueError, context="hook response")
    serialized = (
        json.dumps(response, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
    )
    if _contains_surrogate(serialized):
        msg = "Unpaired UTF-16 surrogate in serialized hook response is not permitted."
        raise ValueError(msg)
    return serialized


def _fail_hook(mode: HookMode, message: str) -> HookResponse:
    """Build the fail-closed response matching ``mode``."""
    if mode == CMD_SESSION_START:
        return _error_session_start(message)
    if mode == CMD_PRE_INVOCATION:
        return _block_pre_invocation(message)
    if mode == CMD_PRE_TOOL_USE_SWARM:
        return _deny_swarm(message)
    if mode == CMD_PRE_TOOL_USE_INVOKE_SUBAGENT:
        return _deny_swarm(message)
    _assert_never(mode)


def parse_mode(argv: Sequence[str]) -> HookMode | None:
    """Validate CLI arguments and return the requested hook subcommand or ``None``."""
    if len(argv) != EXPECTED_CLI_ARGC:
        return None
    subcommand = argv[1]
    if subcommand == CMD_SESSION_START:
        return CMD_SESSION_START
    if subcommand == CMD_PRE_INVOCATION:
        return CMD_PRE_INVOCATION
    if subcommand == CMD_PRE_TOOL_USE_SWARM:
        return CMD_PRE_TOOL_USE_SWARM
    if subcommand == CMD_PRE_TOOL_USE_INVOKE_SUBAGENT:
        return CMD_PRE_TOOL_USE_INVOKE_SUBAGENT
    return None


def _dispatch_hook(
    mode: HookMode,
    payload: dict[str, object],
    *,
    config_path: Path | None,
    env: Mapping[str, str] | None,
) -> HookResponse:
    """Dispatch a validated stdin payload to the handler for ``mode``."""
    if mode == CMD_SESSION_START:
        session_check = evaluate_session_start(payload)
        if "injectSteps" in session_check:
            return session_check
        load_config(config_path=config_path, env=env)
        return {}
    config = load_config(config_path=config_path, env=env)
    if mode == CMD_PRE_INVOCATION:
        return evaluate_pre_invocation(payload, config.allowed_slug)
    if mode == CMD_PRE_TOOL_USE_SWARM:
        return evaluate_pre_tool_use_swarm(payload, config.allowed_slug)
    if mode == CMD_PRE_TOOL_USE_INVOKE_SUBAGENT:
        return evaluate_pre_tool_use_invoke_subagent(payload, config.allowed_slug)
    _assert_never(mode)


@overload
def run_hook(
    mode: Literal["session-start"],
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> SessionStartOkResponse | SessionStartErrorResponse: ...


@overload
def run_hook(
    mode: Literal["pre-invocation"],
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> PreInvocationAllowResponse | PreInvocationBlockResponse: ...


@overload
def run_hook(
    mode: Literal["pre-tool-use-swarm"],
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> PreToolUseAllowResponse | PreToolUseDenyResponse: ...


@overload
def run_hook(
    mode: Literal["pre-tool-use-invoke-subagent"],
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> PreToolUseAllowResponse | PreToolUseOverwriteAllowResponse | PreToolUseDenyResponse: ...


@overload
def run_hook(
    mode: HookMode,
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> HookResponse: ...


def run_hook(
    mode: HookMode,
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> HookResponse:
    """Execute the guard for ``mode`` on ``stdin_stream``, always failing closed on error."""
    try:
        payload = read_stdin_payload(stdin_stream, max_bytes=max_stdin_bytes)
        return _dispatch_hook(mode, payload, config_path=config_path, env=env)
    except (PayloadError, ConfigError) as exc:
        return _fail_hook(mode, str(exc))
    except Exception:  # noqa: BLE001 — fail closed on any unexpected I/O or runtime error
        return _fail_hook(mode, "Unexpected error while evaluating hook guard.")


def main(
    argv: Sequence[str] | None = None,
    stdin_stream: BinaryIO | None = None,
    stdout_stream: TextIO | None = None,
    stderr_stream: TextIO | None = None,
    *,
    config_path: Path | None = None,
) -> int:
    """CLI entry point for ``model_guard.py``."""
    effective_argv = sys.argv if argv is None else argv
    effective_stdin = sys.stdin.buffer if stdin_stream is None else stdin_stream
    effective_stdout = sys.stdout if stdout_stream is None else stdout_stream
    effective_stderr = sys.stderr if stderr_stream is None else stderr_stream

    mode = parse_mode(effective_argv)
    if mode is None:
        effective_stderr.write(
            "Usage: model_guard.py "
            "<session-start|pre-invocation|pre-tool-use-swarm|pre-tool-use-invoke-subagent>\n"
        )
        effective_stderr.flush()
        return 2

    response = run_hook(mode, effective_stdin, config_path=config_path)
    effective_stdout.write(_serialize_response(response))
    effective_stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
