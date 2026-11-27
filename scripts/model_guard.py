#!/usr/bin/env python3
# Copyright (c) 2026 Richard Beauchamp
"""Fail-closed Antigravity lifecycle hook guard enforcing a single local SSOT model.

This script uses Python 3.9+ standard library modules exclusively and reads the
single-source-of-truth configuration file fresh on every invocation from:

- ``${XDG_CONFIG_HOME}/single-agy-model/config.json`` when ``XDG_CONFIG_HOME`` is set
  to a non-empty absolute path (per the XDG Base Directory Specification).
- ``~/.config/single-agy-model/config.json`` otherwise.

No default model or effort is hardcoded. If the config file is missing, unreadable,
or invalid, both hooks fail closed before inference with exit code 0 and an actionable
message showing the resolved path and required JSON structure.
"""

from __future__ import annotations

import json
import os
import re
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
    cast,
    overload,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

CONFIG_DIR_NAME: Final[str] = "single-agy-model"
CONFIG_FILE_NAME: Final[str] = "config.json"
REQUIRED_CONFIG_KEYS: Final[frozenset[str]] = frozenset({"model", "effort"})

MODEL_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9._-]*", re.ASCII)
EFFORT_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]*", re.ASCII)

EXPECTED_PRE_INVOCATION_EVENT: Final[str] = "PreInvocation"
EXPECTED_PRE_TOOL_USE_EVENT: Final[str] = "PreToolUse"
EXPECTED_SWARM_TOOL_NAME: Final[str] = "swarm"

CMD_PRE_INVOCATION: Final = "pre-invocation"
CMD_PRE_TOOL_USE_SWARM: Final = "pre-tool-use-swarm"

MAX_CONFIG_BYTES: Final[int] = 64 * 1024
MAX_STDIN_BYTES: Final[int] = 16 * 1024 * 1024
MAX_JSON_NUMBER_CHARS: Final[int] = 4300
READ_CHUNK_BYTES: Final[int] = 8192
MAX_DISPLAY_VALUE_CHARS: Final[int] = 120
EXPECTED_CLI_ARGC: Final[int] = 2

CONFIG_SNIPPET: Final[str] = '{\n  "model": "<model-slug>",\n  "effort": "<effort-or-null>"\n}'

HookMode = Literal["pre-invocation", "pre-tool-use-swarm"]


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


class PreInvocationAllowResponse(TypedDict):
    """Empty PreInvocation response permitting model execution."""


class PreInvocationBlockResponse(TypedDict):
    """PreInvocation response that terminates execution prior to inference."""

    injectSteps: list[InjectErrorStep]
    terminationBehavior: Literal["terminate"]


class PreToolUseAllowResponse(TypedDict):
    """PreToolUse response permitting the matched tool execution."""

    decision: Literal["allow"]


class PreToolUseDenyResponse(TypedDict):
    """PreToolUse response blocking the matched tool execution."""

    decision: Literal["deny"]
    reason: str


class PayloadError(ValueError):
    """Raised when hook stdin cannot be read, decoded, or parsed as a strict JSON object."""


class ConfigError(ValueError):
    """Raised when the local SSOT config file is missing, unreadable, or invalid."""


class _StrictJsonError(ValueError):
    """Internal error raised for strict JSON policy violations (duplicates, constants, big nums)."""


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


def _format_config_guidance(config_path: Path, detail: str) -> str:
    """Format an actionable fail-closed error showing config path and required 4-line JSON."""
    return f"{detail} Create or fix '{config_path}' with:\n{CONFIG_SNIPPET}"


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
    """Parse a JSON float while bounding literal length against pathological inputs."""
    if len(token) > MAX_JSON_NUMBER_CHARS:
        msg = f"JSON number exceeded the {MAX_JSON_NUMBER_CHARS}-character limit."
        raise _StrictJsonError(msg)
    return float(token)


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
    """Strictly decode bounded UTF-8 bytes into a JSON object without duplicate keys."""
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

    narrowed = _narrow_str_dict(parsed)
    if narrowed is None:
        msg = f"{label} must be a JSON object."
        raise ValueError(msg)
    return narrowed


def _validate_absolute_home(candidate: Path, source: str) -> Path:
    """Verify a resolved home directory is non-empty, NUL-free, and absolute."""
    raw = os.fspath(candidate)
    if raw == "" or "\x00" in raw or not candidate.is_absolute():
        msg = (
            f"Invalid {source} directory ({_format_value_for_message(raw)}): "
            "must be a non-empty absolute path to locate "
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
    if xdg_config_home != "" and "\x00" not in xdg_config_home:
        xdg_path = Path(xdg_config_home)
        if xdg_path.is_absolute():
            return xdg_path / CONFIG_DIR_NAME / CONFIG_FILE_NAME

    if home_dir is not None:
        base_home = _validate_absolute_home(home_dir, "home_dir")
    elif "HOME" in effective_env:
        raw_home = effective_env["HOME"]
        if raw_home == "" or "\x00" in raw_home:
            msg = (
                f"Invalid HOME environment variable ({_format_value_for_message(raw_home)}): "
                "must be a non-empty absolute path to locate "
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


def _open_config_fd(config_path: Path) -> int:
    """Open ``config_path`` read-only and non-blocking so FIFOs never hang."""
    path_str = os.fspath(config_path)
    if "\x00" in path_str:
        msg = _format_config_guidance(config_path, "Invalid config path containing NUL byte.")
        raise ConfigError(msg)

    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    try:
        return os.open(path_str, flags)
    except FileNotFoundError as exc:
        msg = _format_config_guidance(config_path, f"Config file not found at '{config_path}'.")
        raise ConfigError(msg) from exc
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = _format_config_guidance(
            config_path,
            f"Cannot open config file '{config_path}' ({reason}).",
        )
        raise ConfigError(msg) from exc


def _read_regular_fd(fd: int, config_path: Path, max_bytes: int) -> bytes:
    """Verify an open file descriptor is a regular file and read up to ``max_bytes``."""
    try:
        file_stat = os.fstat(fd)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        msg = _format_config_guidance(
            config_path,
            f"Failed inspecting config file '{config_path}' ({reason}).",
        )
        raise ConfigError(msg) from exc

    if not stat.S_ISREG(file_stat.st_mode):
        msg = _format_config_guidance(
            config_path,
            f"Config path '{config_path}' is not a regular file.",
        )
        raise ConfigError(msg)
    if file_stat.st_size > max_bytes:
        msg = _format_config_guidance(
            config_path,
            f"Config file '{config_path}' exceeded the {max_bytes}-byte limit.",
        )
        raise ConfigError(msg)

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
        msg = _format_config_guidance(
            config_path,
            f"Failed reading config file '{config_path}' ({reason}).",
        )
        raise ConfigError(msg) from exc

    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        msg = _format_config_guidance(
            config_path,
            f"Config file '{config_path}' exceeded the {max_bytes}-byte limit.",
        )
        raise ConfigError(msg)
    return raw


def read_config_bytes(config_path: Path, *, max_bytes: int = MAX_CONFIG_BYTES) -> bytes:
    """Safely read bounded bytes from a regular file (following symlinks, rejecting FIFOs/dirs)."""
    fd = _open_config_fd(config_path)
    try:
        return _read_regular_fd(fd, config_path, max_bytes)
    finally:
        os.close(fd)


def parse_config_bytes(
    raw_bytes: bytes,
    config_path: Path,
    *,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> ModelPolicyConfig:
    """Validate raw SSOT config bytes against the closed ``{model, effort}`` schema."""
    try:
        cfg = _parse_strict_json_object(
            raw_bytes,
            max_bytes=max_bytes,
            label=f"Config file '{config_path}'",
        )
    except ValueError as exc:
        msg = _format_config_guidance(config_path, str(exc))
        raise ConfigError(msg) from exc

    keys = set(cfg.keys())
    unknown_keys = sorted(keys - REQUIRED_CONFIG_KEYS)
    if unknown_keys:
        joined = ", ".join(ascii(key) for key in unknown_keys)
        msg = _format_config_guidance(
            config_path,
            f"Config file '{config_path}' contains unknown key(s): {joined}.",
        )
        raise ConfigError(msg)

    missing_keys = sorted(REQUIRED_CONFIG_KEYS - keys)
    if missing_keys:
        joined = ", ".join(ascii(key) for key in missing_keys)
        msg = _format_config_guidance(
            config_path,
            f"Config file '{config_path}' is missing required key(s): {joined}.",
        )
        raise ConfigError(msg)

    model = cfg["model"]
    if not isinstance(model, str) or MODEL_SLUG_RE.fullmatch(model) is None:
        msg = _format_config_guidance(
            config_path,
            f"Config 'model' ({_format_value_for_message(model)}) must match "
            "'^[a-z0-9][a-z0-9._-]*$'.",
        )
        raise ConfigError(msg)

    effort = cfg["effort"]
    if effort is None:
        return ModelPolicyConfig(
            model=model,
            effort=None,
            allowed_slug=model,
            config_path=config_path,
        )

    if not isinstance(effort, str) or EFFORT_SLUG_RE.fullmatch(effort) is None:
        msg = _format_config_guidance(
            config_path,
            f"Config 'effort' ({_format_value_for_message(effort)}) must be null or match "
            "'^[a-z0-9][a-z0-9_-]*$'.",
        )
        raise ConfigError(msg)

    suffix = f"-{effort}"
    if model.endswith(suffix):
        msg = _format_config_guidance(
            config_path,
            f"Config 'model' ({_format_value_for_message(model)}) already ends with "
            f"'{suffix}'; remove the duplicate effort suffix from 'model' or set 'effort' to null.",
        )
        raise ConfigError(msg)

    return ModelPolicyConfig(
        model=model,
        effort=effort,
        allowed_slug=f"{model}-{effort}",
        config_path=config_path,
    )


def load_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> ModelPolicyConfig:
    """Load and strictly validate the local SSOT configuration file fresh from disk."""
    resolved_path = (
        resolve_config_path(env=env, home_dir=home_dir) if config_path is None else config_path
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


def _extract_swarm_args(payload: object) -> tuple[dict[str, object] | None, str | None]:
    """Validate PreToolUse envelope and return ``(swarm_args, error_detail)``."""
    data = _narrow_str_dict(payload)
    if data is None:
        return None, "Invalid PreToolUse payload: expected a JSON object."

    event_error = _validate_hook_event(data, EXPECTED_PRE_TOOL_USE_EVENT)
    if event_error is not None:
        return None, event_error

    tool_call = _narrow_str_dict(data.get("toolCall"))
    if tool_call is None:
        return None, "Missing or invalid 'toolCall' object."

    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or tool_name != EXPECTED_SWARM_TOOL_NAME:
        detail = (
            f"Unexpected toolCall.name {_format_value_for_message(tool_name)}; "
            f"expected '{EXPECTED_SWARM_TOOL_NAME}'."
        )
        return None, detail

    tool_args = _narrow_str_dict(tool_call.get("args"))
    if tool_args is None:
        return None, "Missing or invalid 'toolCall.args' object for swarm."

    return tool_args, None


def evaluate_pre_tool_use_swarm(
    payload: object,
    allowed_slug: str,
) -> PreToolUseAllowResponse | PreToolUseDenyResponse:
    """Evaluate a ``PreToolUse`` payload for ``swarm`` against the configured model slug."""
    tool_args, envelope_error = _extract_swarm_args(payload)
    if envelope_error is not None or tool_args is None:
        detail = envelope_error or "Invalid PreToolUse payload."
        return _deny_swarm(
            f"{detail} Only '{allowed_slug}' or an inherited model (omitted/empty) is permitted."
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


def _serialize_response(
    response: (
        PreInvocationAllowResponse
        | PreInvocationBlockResponse
        | PreToolUseAllowResponse
        | PreToolUseDenyResponse
    ),
) -> str:
    """Serialize a hook response as compact ASCII-only JSON with a trailing newline."""
    return json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n"


def parse_mode(argv: Sequence[str]) -> HookMode | None:
    """Validate CLI arguments and return the requested hook subcommand or ``None``."""
    if len(argv) != EXPECTED_CLI_ARGC:
        return None
    subcommand = argv[1]
    if subcommand == CMD_PRE_INVOCATION:
        return CMD_PRE_INVOCATION
    if subcommand == CMD_PRE_TOOL_USE_SWARM:
        return CMD_PRE_TOOL_USE_SWARM
    return None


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
    mode: HookMode,
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> (
    PreInvocationAllowResponse
    | PreInvocationBlockResponse
    | PreToolUseAllowResponse
    | PreToolUseDenyResponse
): ...


def run_hook(
    mode: HookMode,
    stdin_stream: BinaryIO,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_stdin_bytes: int = MAX_STDIN_BYTES,
) -> (
    PreInvocationAllowResponse
    | PreInvocationBlockResponse
    | PreToolUseAllowResponse
    | PreToolUseDenyResponse
):
    """Execute the guard for ``mode`` on ``stdin_stream``, always failing closed on error."""
    try:
        payload = read_stdin_payload(stdin_stream, max_bytes=max_stdin_bytes)
        config = load_config(config_path=config_path, env=env)
        if mode == CMD_PRE_INVOCATION:
            return evaluate_pre_invocation(payload, config.allowed_slug)
        return evaluate_pre_tool_use_swarm(payload, config.allowed_slug)
    except (PayloadError, ConfigError) as exc:
        if mode == CMD_PRE_INVOCATION:
            return _block_pre_invocation(str(exc))
        return _deny_swarm(str(exc))
    except Exception:  # noqa: BLE001 — fail closed on any unexpected I/O or runtime error
        if mode == CMD_PRE_INVOCATION:
            return _block_pre_invocation("Unexpected error while evaluating hook guard.")
        return _deny_swarm("Unexpected error while evaluating hook guard.")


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
        effective_stderr.write("Usage: model_guard.py <pre-invocation|pre-tool-use-swarm>\n")
        effective_stderr.flush()
        return 2

    response = run_hook(mode, effective_stdin, config_path=config_path)
    effective_stdout.write(_serialize_response(response))
    effective_stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
