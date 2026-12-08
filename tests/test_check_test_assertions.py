# Copyright (c) 2026 Richard Beauchamp
"""Positive, negative, and CLI tests for tools/check_test_assertions.py."""

from __future__ import annotations

import ast
import io
import os
import stat
import subprocess
import sys
from pathlib import Path

import check_test_assertions as checker
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_SCRIPT_PATH = REPO_ROOT / "tools" / "check_test_assertions.py"
EXISTING_TEST_FILES = (
    REPO_ROOT / "tests" / "test_model_guard.py",
    REPO_ROOT / "tests" / "test_hooks_contract.py",
    REPO_ROOT / "tests" / "test_e2e_agy.py",
)

PY39_CHECKER_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "argparse",
        "ast",
        "collections",
        "contextlib",
        "dataclasses",
        "pathlib",
        "sys",
        "typing",
    }
)


def _codes_and_lines(source: str, *, path: str = "tests/sample.py") -> list[tuple[str, int, str]]:
    """Run check_source and return ``(path, line, code)`` tuples for exact assertions."""
    return [(v.path, v.line, v.code) for v in checker.check_source(source, path=path)]


# --- Tool Contract & Existing Suite Cleanliness ---


def test_checker_script_executable_and_py39_stdlib_only() -> None:
    """Verify tools/check_test_assertions.py is 0755 executable and imports only py39 stdlib."""
    mode = stat.S_IMODE(CHECKER_SCRIPT_PATH.stat().st_mode)
    assert mode & stat.S_IXUSR
    assert mode & stat.S_IXGRP
    assert mode & stat.S_IXOTH

    source = CHECKER_SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CHECKER_SCRIPT_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])

    assert imported <= PY39_CHECKER_STDLIB_MODULES, (
        f"Unexpected imports: {imported - PY39_CHECKER_STDLIB_MODULES}"
    )


def test_existing_repository_test_files_pass_checker_cleanly() -> None:
    """Existing test files pass the pure AST checker with zero violations."""
    checked, violations = checker.check_files(EXISTING_TEST_FILES)
    assert checked == len(EXISTING_TEST_FILES)
    assert violations == [], [v.format() for v in violations]


def test_checker_cli_runs_isolated_under_current_and_system_python() -> None:
    """CLI runs cleanly under both current Python -I and /usr/bin/python3 -I on tests/."""
    interpreters: list[str] = [sys.executable]
    system_python = Path("/usr/bin/python3")
    if system_python.is_file() and os.access(system_python, os.X_OK):
        interpreters.append(str(system_python))

    for interp in interpreters:
        res = subprocess.run(
            [interp, "-I", str(CHECKER_SCRIPT_PATH), "tests"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert res.returncode == 0, f"{interp}: stdout={res.stdout}\nstderr={res.stderr}"
        assert "AST vacuous-assertion check passed" in res.stdout


# --- Rule (1): vacuous-tuple-assert ---


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            'def test_bad(x: int) -> None:\n    assert (x == 1, "mismatch")\n',
            2,
        ),
        (
            "def test_single(x: int) -> None:\n    y = x + 1\n    assert (y,)\n",
            3,
        ),
        (
            "def test_mixed_star(x: int, rest: list[int]) -> None:\n    assert (x, *rest)\n",
            2,
        ),
        (
            (
                "def test_multiline(x: int) -> None:\n"
                "    assert (\n"
                "        x == 1,\n"
                '        "msg",\n'
                "    )\n"
            ),
            2,
        ),
    ],
)
def test_rule1_rejects_non_empty_tuple_assertions(source: str, expected_line: int) -> None:
    """Non-empty tuple assertions fail with exact path:line and vacuous-tuple-assert."""
    assert _codes_and_lines(source, path="tests/t1.py") == [
        ("tests/t1.py", expected_line, checker.CODE_VACUOUS_TUPLE)
    ]


@pytest.mark.parametrize(
    "source",
    [
        'def test_ok(x: int) -> None:\n    assert x == 1, "mismatch"\n',
        "def test_unreachable() -> None:\n    assert ()\n",
        "def test_starred_only(xs: list[int]) -> None:\n    assert (*xs,)\n",
    ],
)
def test_rule1_allows_valid_assertions(source: str) -> None:
    """Proper message assertions, empty tuple, and starred-only tuple pass Rule 1."""
    assert checker.check_source(source, path="tests/t1_ok.py") == []


# --- Rule (2): vacuous-const-assert ---


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        ("def test_true() -> None:\n    assert True\n", 2),
        ("def test_int() -> None:\n    assert 1\n", 2),
        ("def test_neg_int() -> None:\n    assert -1\n", 2),
        ("def test_plus_int() -> None:\n    assert +2\n", 2),
        ("def test_invert_zero() -> None:\n    assert ~0\n", 2),
        ('def test_str() -> None:\n    assert "always truthy"\n', 2),
        ('def test_bytes() -> None:\n    assert b"ok"\n', 2),
        ("def test_ellipsis() -> None:\n    assert ...\n", 2),
        ('def test_fstr(x: str) -> None:\n    assert f"failed: {x}"\n', 2),
        ("def test_list(x: int) -> None:\n    assert [x]\n", 2),
        ("def test_set() -> None:\n    assert {1}\n", 2),
        ('def test_dict(v: int) -> None:\n    assert {"k": v}\n', 2),
        ("def test_not_false() -> None:\n    assert not False\n", 2),
        ("def test_not_zero() -> None:\n    assert not 0\n", 2),
        ('def test_not_empty_str() -> None:\n    assert not ""\n', 2),
        ("def test_not_none() -> None:\n    assert not None\n", 2),
        ("def test_not_empty_tuple() -> None:\n    assert not ()\n", 2),
        ("def test_not_empty_list() -> None:\n    assert not []\n", 2),
        ("def test_not_empty_dict() -> None:\n    assert not {}\n", 2),
        ("def test_or_true(cond: bool) -> None:\n    assert cond or True\n", 2),
        ('def test_or_str(cond: bool) -> None:\n    assert cond or "fallback"\n', 2),
        ("def test_and_const() -> None:\n    assert True and 1\n", 2),
        ("def test_lambda() -> None:\n    assert lambda: False\n", 2),
        ("def test_ifexp(cond: bool) -> None:\n    assert True if cond else 1\n", 2),
    ],
)
def test_rule2_rejects_statically_truthy_constant_assertions(
    source: str,
    expected_line: int,
) -> None:
    """Statically always-truthy assertions fail with exact path:line and vacuous-const-assert."""
    assert _codes_and_lines(source, path="tests/t2.py") == [
        ("tests/t2.py", expected_line, checker.CODE_VACUOUS_CONST)
    ]


@pytest.mark.parametrize(
    "source",
    [
        'def test_false() -> None:\n    assert False, "unreachable"\n',
        "def test_zero() -> None:\n    assert 0\n",
        'def test_empty_str() -> None:\n    assert ""\n',
        "def test_none() -> None:\n    assert None\n",
        "def test_not_true() -> None:\n    assert not True\n",
        "def test_and_dynamic(cond: bool) -> None:\n    assert cond and True\n",
        'def test_fstr_dynamic_only(x: str) -> None:\n    assert f"{x}"\n',
        "def test_starred_list(xs: list[int]) -> None:\n    assert [*xs]\n",
        "def test_unpacked_dict(d: dict[str, int]) -> None:\n    assert {**d}\n",
        "def test_dynamic_ifexp(c: bool, a: int, b: int) -> None:\n    assert a if c else b\n",
    ],
)
def test_rule2_allows_non_vacuous_and_falsy_assertions(source: str) -> None:
    """Dynamic assertions and deliberate falsy markers pass Rule 2."""
    assert checker.check_source(source, path="tests/t2_ok.py") == []


# --- Rule (3): swallowed-assert-except ---


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            (
                "def test_pass(x: int) -> None:\n"
                "    try:\n"
                "        assert x == 1\n"
                "    except AssertionError:\n"
                "        pass\n"
            ),
            4,
        ),
        (
            (
                "def test_ellipsis(x: int) -> None:\n"
                "    try:\n"
                "        assert x == 1\n"
                "    except AssertionError:\n"
                "        ...\n"
            ),
            4,
        ),
        (
            (
                "def test_continue(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        try:\n"
                "            assert x == 1\n"
                "        except Exception:\n"
                "            continue\n"
            ),
            5,
        ),
        (
            (
                "def test_break(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        try:\n"
                "            assert x == 1\n"
                "        except BaseException:\n"
                "            break\n"
            ),
            5,
        ),
        (
            (
                "def test_bare(x: int) -> None:\n"
                "    try:\n"
                "        assert x == 1\n"
                "    except:\n"
                "        pass\n"
            ),
            4,
        ),
        (
            (
                "def test_tuple(x: int) -> None:\n"
                "    try:\n"
                "        assert x == 1\n"
                "    except (ValueError, AssertionError):\n"
                "        pass\n"
            ),
            4,
        ),
        (
            (
                "import builtins as b\n"
                "def test_builtins_alias(x: int) -> None:\n"
                "    try:\n"
                "        assert x == 1\n"
                "    except ((KeyError, b.AssertionError),):\n"
                "        ...\n"
            ),
            5,
        ),
        (
            (
                "def test_nested_outer_swallows(x: int) -> None:\n"
                "    try:\n"
                "        try:\n"
                "            assert x == 1\n"
                "        except ValueError:\n"
                "            pass\n"
                "    except Exception:\n"
                "        pass\n"
            ),
            7,
        ),
        (
            (
                "def test_reraise_outer_swallows(x: int) -> None:\n"
                "    try:\n"
                "        try:\n"
                "            assert x == 1\n"
                "        except AssertionError:\n"
                "            raise\n"
                "    except Exception:\n"
                "        pass\n"
            ),
            7,
        ),
        (
            (
                "def test_if_swallows(xs: list[int], flag: bool) -> None:\n"
                "    for x in xs:\n"
                "        try:\n"
                "            assert x == 1\n"
                "        except AssertionError:\n"
                "            if flag:\n"
                "                pass\n"
                "            else:\n"
                "                continue\n"
            ),
            5,
        ),
    ],
)
def test_rule3_rejects_swallowed_assert_except_handlers(source: str, expected_line: int) -> None:
    """Except handlers swallowing AssertionError fail with exact except line."""
    assert _codes_and_lines(source, path="tests/t3.py") == [
        ("tests/t3.py", expected_line, checker.CODE_SWALLOWED_ASSERT)
    ]


@pytest.mark.parametrize(
    "source",
    [
        (
            "def test_other_exc(x: int) -> None:\n"
            "    try:\n"
            "        assert x == 1\n"
            "    except ValueError:\n"
            "        pass\n"
        ),
        (
            "def test_reraise_first(x: int) -> None:\n"
            "    try:\n"
            "        assert x == 1\n"
            "    except AssertionError:\n"
            "        raise\n"
            "    except Exception:\n"
            "        pass\n"
        ),
        (
            "def test_handled(x: int) -> None:\n"
            "    caught = False\n"
            "    try:\n"
            "        assert x == 1\n"
            "    except AssertionError:\n"
            "        caught = True\n"
            "    assert caught\n"
        ),
        (
            "def test_no_assert() -> None:\n"
            "    try:\n"
            "        int('bad')\n"
            "    except Exception:\n"
            "        pass\n"
        ),
        (
            "def test_nested_def_assert() -> None:\n"
            "    try:\n"
            "        def inner(x: int) -> None:\n"
            "            assert x == 1\n"
            "    except Exception:\n"
            "        pass\n"
        ),
        (
            "def test_try_finally(x: int) -> None:\n"
            "    try:\n"
            "        assert x == 1\n"
            "    finally:\n"
            "        pass\n"
        ),
    ],
)
def test_rule3_allows_non_swallowing_try_blocks(source: str) -> None:
    """Non-catching, re-raising, handling, and try/finally blocks pass Rule 3."""
    assert checker.check_source(source, path="tests/t3_ok.py") == []


# --- Rule (4): unwitnessed-conditional-loop-assert ---


@pytest.mark.parametrize(
    ("source", "expected_lines"),
    [
        (
            (
                "def test_no_witness(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            assert x < 10\n"
            ),
            [4],
        ),
        (
            (
                "def test_counter_outside_if(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        checked += 1\n"
                "        if x > 0:\n"
                "            assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_list_append_outside_and_inside_if(xs: list[int]) -> None:\n"
                "    hits: list[int] = []\n"
                "    for x in xs:\n"
                "        hits.append(0)\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert len(hits) > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_non_positive_gte_zero(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked >= 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_zero_count_assert(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_upper_bound_only(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked <= 10\n"
            ),
            [6],
        ),
        (
            (
                "def test_is_not_none_vacuous(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked is not None\n"
            ),
            [6],
        ),
        (
            (
                "def test_preinit_nonzero(xs: list[int]) -> None:\n"
                "    checked = 1\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_preinit_true_flag(xs: list[int]) -> None:\n"
                "    saw = True\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            saw = True\n"
                "            assert x < 10\n"
                "    assert saw\n"
            ),
            [6],
        ),
        (
            (
                "def test_clobbered_before_assert(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    checked = 1\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_conditional_post_assert(xs: list[int], flag: bool) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    if flag:\n"
                "        assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_shared_counter_if_else(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "        else:\n"
                "            checked += 1\n"
                "            assert x <= 0\n"
                "    assert checked > 0\n"
            ),
            [6, 9],
        ),
        (
            (
                "def test_else_unwitnessed(xs: list[int]) -> None:\n"
                "    pos = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            pos += 1\n"
                "            assert x < 10\n"
                "        else:\n"
                "            assert x <= 0\n"
                "    assert pos > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_continue_guard_unwitnessed(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        if x <= 0:\n"
                "            continue\n"
                "        assert x < 10\n"
            ),
            [5],
        ),
        (
            (
                "def test_nested_inner_if_unwitnessed(xs: list[int]) -> None:\n"
                "    outer_n = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            outer_n += 1\n"
                "            if x > 10:\n"
                "                assert x < 100\n"
                "    assert outer_n > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_prepopulated_dict_truthy_vacuous(xs: list[int]) -> None:\n"
                '    counts = {"a": 0, "b": 0}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["a"] += 1\n'
                "            assert x < 10\n"
                "    assert counts\n"
            ),
            [6],
        ),
        (
            (
                "class TestLoopInClass:\n"
                "    def test_method(self, xs: list[int]) -> None:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                assert x < 10\n"
            ),
            [5],
        ),
        (
            (
                "def test_set_neq_zero_vacuous(xs: list[int]) -> None:\n"
                "    seen: set[int] = set()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(x)\n"
                "            assert x < 10\n"
                "    assert seen != 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_none_neq_zero_vacuous(xs: list[int]) -> None:\n"
                "    saw = None\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            saw = x\n"
                "            assert x < 10\n"
                "    assert saw != 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_set_neq_dict_vacuous(xs: list[int]) -> None:\n"
                "    seen: set[int] = set()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(x)\n"
                "            assert x < 10\n"
                "    assert seen != {}\n"
            ),
            [6],
        ),
        (
            (
                "def test_set_neq_list_vacuous(xs: list[int]) -> None:\n"
                "    seen: set[int] = set()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(x)\n"
                "            assert x < 10\n"
                "    assert seen != []\n"
            ),
            [6],
        ),
        (
            (
                "def test_len_neq_list_vacuous(xs: list[int]) -> None:\n"
                "    seen: set[int] = set()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(x)\n"
                "            assert x < 10\n"
                "    assert len(seen) != []\n"
            ),
            [6],
        ),
        (
            (
                "def test_int_neq_list_vacuous(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked != []\n"
            ),
            [6],
        ),
        (
            (
                "def test_list_lexicographic_gt_vacuous(xs: list[int]) -> None:\n"
                "    hits = [99]\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert hits > [0, 0]\n"
            ),
            [6],
        ),
        (
            (
                "def test_list_lexicographic_gte_vacuous(xs: list[int]) -> None:\n"
                '    hits = ["z"]\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            hits.append("a")\n'
                "            assert x < 10\n"
                '    assert hits >= ["a", "b"]\n'
            ),
            [6],
        ),
        (
            (
                "def test_preexisting_tag_count_vacuous(xs: list[int]) -> None:\n"
                '    hits = ["pos"]\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            hits.append("pos")\n'
                "            assert x < 10\n"
                '    assert hits.count("pos") > 0\n'
            ),
            [6],
        ),
        (
            (
                "def test_issuperset_duplicate_list_vacuous(xs: list[int]) -> None:\n"
                '    seen = {"pos"}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen.add("pos")\n'
                "            assert x < 10\n"
                '    assert seen.issuperset(["pos", "pos"])\n'
            ),
            [6],
        ),
        (
            (
                "def test_pre_proven_positive_vacuous(checked: int, xs: list[int]) -> None:\n"
                "    assert checked > 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_proven_self_eq_vacuous(checked: int, xs: list[int]) -> None:\n"
                "    assert checked > 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == checked\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_proven_nonempty_vacuous(hits: list[int], xs: list[int]) -> None:\n"
                "    assert hits\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert hits\n"
            ),
            [6],
        ),
        (
            (
                "def test_attr_list_factory_not_builtin(api: object, xs: list[int]) -> None:\n"
                "    hits = api.list()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert hits != []\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_augassign_clobber(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    checked += 1\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_append_clobber(xs: list[int]) -> None:\n"
                "    hits: list[int] = []\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    hits.append(1)\n"
                "    assert len(hits) > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_alias_mutation_clobber(xs: list[int]) -> None:\n"
                "    hits: list[int] = []\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    alias = hits\n"
                "    alias.append(1)\n"
                "    assert len(hits) > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_subscript_clobber(xs: list[int]) -> None:\n"
                '    counts = {"a": 0}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["a"] += 1\n'
                "            assert x < 10\n"
                '    counts["a"] = 1\n'
                '    assert counts["a"] > 0\n'
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_one_arm_if_clobber(xs: list[int], flag: bool) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    if flag:\n"
                "        checked = 1\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_if_else_branch_clobber(xs: list[int], flag: bool) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    if flag:\n"
                "        checked = 1\n"
                "    else:\n"
                "        pass\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_subsequent_loop_clobber(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    for _ in [1]:\n"
                "        checked += 1\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_with_binding_clobber(xs: list[int], ctx: object) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    with ctx() as checked:\n"
                "        assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_delete_clobber(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    del checked\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_loop_try_except_else_conditional(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    try:\n"
                "        risky()\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_loop_in_try_except_else_conditional(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    try:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "        risky()\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        assert checked > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_loop_in_try_handler_clobber(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    try:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    except ValueError:\n"
                "        checked = 1\n"
                "    assert checked > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_pre_loop_augassign_invalidates_init(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    checked += 1\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_pre_loop_expected_decrement(xs: list[int]) -> None:\n"
                "    expected = 1\n"
                "    expected -= 1\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == expected\n"
            ),
            [8],
        ),
        (
            (
                "def test_sequential_loops_shared_counter(xs: list[int], ys: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for _ in xs:\n"
                "        checked += 1\n"
                "    for y in ys:\n"
                "        if y > 0:\n"
                "            checked += 1\n"
                "            assert y < 10\n"
                "    assert checked > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_pre_loop_append_invalidates_init(xs: list[int]) -> None:\n"
                "    hits: list[int] = []\n"
                "    hits.append(1)\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert len(hits) > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_pre_loop_clear_invalidates_nonempty(xs: list[int]) -> None:\n"
                "    assert xs\n"
                "    xs.clear()\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == len(xs)\n"
            ),
            [8],
        ),
        (
            (
                "def test_pre_loop_subscript_write_invalidates(xs: list[int]) -> None:\n"
                '    counts = {"a": 0}\n'
                '    counts["a"] = 1\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["a"] += 1\n'
                "            assert x < 10\n"
                '    assert counts["a"] > 0\n'
            ),
            [7],
        ),
        (
            (
                "expected = 0\n\n"
                "class TestClassAttrNoLeak:\n"
                "    expected = 5\n"
                "    def test_m(self, xs: list[int]) -> None:\n"
                "        checked = 0\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "        assert checked == expected\n"
            ),
            [10],
        ),
        (
            (
                "def test_with_conditional_continue_unwitnessed(\n"
                "    xs: list[int], ctx: object\n"
                ") -> None:\n"
                "    for x in xs:\n"
                "        with ctx():\n"
                "            if x <= 0:\n"
                "                continue\n"
                "        assert x > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_try_conditional_continue_unwitnessed(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        try:\n"
                "            if x <= 0:\n"
                "                continue\n"
                "        except ValueError:\n"
                "            pass\n"
                "        assert x > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_try_handler_continue_unwitnessed(xs: list[int]) -> None:\n"
                "    for x in xs:\n"
                "        try:\n"
                "            val = int(x)\n"
                "        except ValueError:\n"
                "            continue\n"
                "        assert val > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_in_loop_expected_zeroed(xs: list[int]) -> None:\n"
                "    expected = 3\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        expected = 0\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == expected\n"
            ),
            [8],
        ),
        (
            (
                "def test_in_loop_target_clobbers_expected(xs: list[int]) -> None:\n"
                "    expected = 3\n"
                "    checked = 0\n"
                "    for expected in xs:\n"
                "        if expected > 0:\n"
                "            checked += 1\n"
                "            assert expected < 10\n"
                "    assert checked == expected\n"
            ),
            [7],
        ),
        (
            (
                "def test_in_loop_clear_invalidates_len_bound(xs: list[int]) -> None:\n"
                "    assert xs\n"
                "    checked = 0\n"
                "    for x in list(xs):\n"
                "        xs.clear()\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == len(xs)\n"
            ),
            [8],
        ),
        (
            (
                "def test_in_loop_dict_clear_invalidates_all_values(xs: list[int]) -> None:\n"
                '    counts = {"pos": 0, "neg": 0}\n'
                "    for x in xs:\n"
                "        if x == 0:\n"
                "            counts.clear()\n"
                "        elif x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                "        else:\n"
                '            counts["neg"] += 1\n'
                "            assert x < 0\n"
                "    assert all(v > 0 for v in counts.values())\n"
            ),
            [8, 11],
        ),
        (
            (
                "def test_try_orelse_clobbers_witness(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    try:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        checked = 1\n"
                "    assert checked > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_try_orelse_early_return(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    try:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        return\n"
                "    assert checked > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_outer_loop_orelse_clobber_with_break(\n"
                "    xss: list[list[int]], flag: bool\n"
                ") -> None:\n"
                "    checked = 0\n"
                "    for xs in xss:\n"
                "        if flag:\n"
                "            break\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    else:\n"
                "        checked = 1\n"
                "    assert checked > 0\n"
            ),
            [11],
        ),
        (
            (
                "def test_outer_loop_orelse_return_in_try(xss: list[list[int]]) -> None:\n"
                "    checked = 0\n"
                "    try:\n"
                "        for xs in xss:\n"
                "            for x in xs:\n"
                "                if x > 0:\n"
                "                    checked += 1\n"
                "                    assert x < 10\n"
                "        else:\n"
                "            return\n"
                "    except ValueError:\n"
                "        pass\n"
                "    assert checked > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_dynamic_set_superset_collision(xs: list[int], a: int, b: int) -> None:\n"
                "    seen = {1}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(2)\n"
                "            assert x < 10\n"
                "    assert seen >= {a, b}\n"
            ),
            [6],
        ),
        (
            (
                "def test_dynamic_set_eq_collision(xs: list[int], a: int, b: int) -> None:\n"
                "    seen = {1}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(2)\n"
                "            assert x < 10\n"
                "    assert seen == {a, b}\n"
            ),
            [6],
        ),
        (
            (
                "def test_dynamic_dict_eq_collision(xs: list[int], k1: str, k2: str) -> None:\n"
                '    counts = {"a": 1}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["b"] = 1\n'
                "            assert x < 10\n"
                "    assert counts == {k1: 1, k2: 1}\n"
            ),
            [6],
        ),
        (
            (
                "def test_dynamic_set_len_bound(xs: list[int], a: int, b: int) -> None:\n"
                "    checked = 1\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == len({a, b})\n"
            ),
            [6],
        ),
        (
            (
                "def test_dynamic_set_len_neq_max(xs: list[int], a: int, b: int) -> None:\n"
                "    seen = {a, b}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(99)\n"
                "            assert x < 10\n"
                "    assert len(seen) != 2\n"
            ),
            [6],
        ),
        (
            (
                "def test_dynamic_dict_len_neq_max(xs: list[int], k1: str, k2: str) -> None:\n"
                "    counts = {k1: 1, k2: 2}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["z"] = 1\n'
                "            assert x < 10\n"
                "    assert len(counts) != 2\n"
            ),
            [6],
        ),
        (
            (
                "def test_int_bool_set_collision(xs: list[int]) -> None:\n"
                "    seen = {1}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            seen.add(2)\n"
                "            assert x < 10\n"
                "    assert seen == {1, True}\n"
            ),
            [6],
        ),
        (
            (
                "def test_copy_tainted_counter(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    checked += 1\n"
                "    total = checked\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            total += 1\n"
                "            assert x < 10\n"
                "    assert total > 0\n"
            ),
            [8],
        ),
        (
            (
                "def test_copy_nonempty_list(xs: list[int]) -> None:\n"
                "    a = [1]\n"
                "    b = a\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            b.append(x)\n"
                "            assert x < 10\n"
                "    assert len(b) > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_copy_proven_positive(checked: int, xs: list[int]) -> None:\n"
                "    assert checked > 0\n"
                "    total = checked\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            total += 1\n"
                "            assert x < 10\n"
                "    assert total > 0\n"
            ),
            [7],
        ),
        (
            (
                "def test_truthy_str_init(xs: list[int]) -> None:\n"
                '    seen = "init"\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen += "x"\n'
                "            assert x < 10\n"
                "    assert seen\n"
            ),
            [6],
        ),
        (
            (
                "def test_truthy_float_init(xs: list[int]) -> None:\n"
                "    total = 1.5\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            total += 1\n"
                "            assert x < 10\n"
                "    assert total > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_assert_membership_vacuous(hits: list[str], xs: list[int]) -> None:\n"
                '    assert "pos" in hits\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            hits.append("pos")\n'
                "            assert x < 10\n"
                '    assert "pos" in hits\n'
            ),
            [6],
        ),
        (
            (
                "def test_pre_assert_eq_container_vacuous(seen: set[str], xs: list[int]) -> None:\n"
                '    assert seen == {"pos"}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen.add("pos")\n'
                "            assert x < 10\n"
                "    assert len(seen) > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_assert_neq_empty_vacuous(hits: list[int], xs: list[int]) -> None:\n"
                "    assert hits != []\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            hits.append(x)\n"
                "            assert x < 10\n"
                "    assert hits\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_assert_set_superset_vacuous(seen: set[str], xs: list[int]) -> None:\n"
                '    assert seen >= {"pos"}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen.add("pos")\n'
                "            assert x < 10\n"
                "    assert seen\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_neq_unknown_kind_bound(xs: set[int]) -> None:\n"
                "    assert xs != []\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == len(xs)\n"
            ),
            [7],
        ),
        (
            (
                "def test_post_neq_unknown_kind_bound(xs: set[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert xs != []\n"
                "    assert checked == len(xs)\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_neq_list_all_values(\n"
                "    counts: dict[str, int], xs: list[int]\n"
                ") -> None:\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["pos"] = 1\n'
                "            assert x < 10\n"
                "    assert counts != [] and all(v > 0 for v in counts.values())\n"
            ),
            [7],
        ),
        (
            (
                "def test_pre_empty_str_in_bound(s: str) -> None:\n"
                '    assert "" in s\n'
                "    checked = 0\n"
                "    for ch in s:\n"
                "        if ch.isdigit():\n"
                "            checked += 1\n"
                '            assert ch != "9"\n'
                "    assert checked == len(s)\n"
            ),
            [7],
        ),
        (
            (
                "def test_post_empty_str_in_bound(s: str) -> None:\n"
                "    checked = 0\n"
                "    for ch in s:\n"
                "        if ch.isdigit():\n"
                "            checked += 1\n"
                '            assert ch != "9"\n'
                '    assert "" in s\n'
                "    assert checked == len(s)\n"
            ),
            [6],
        ),
        (
            (
                "def test_post_dynamic_in_bound(s: str, sub: str) -> None:\n"
                "    checked = 0\n"
                "    for ch in s:\n"
                "        if ch.isdigit():\n"
                "            checked += 1\n"
                '            assert ch != "9"\n'
                "    assert sub in s\n"
                "    assert checked == len(s)\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_empty_bytes_in_bound(data: bytes) -> None:\n"
                '    assert b"" in data\n'
                "    checked = 0\n"
                "    for b in data:\n"
                "        if b > 0:\n"
                "            checked += 1\n"
                "            assert b < 255\n"
                "    assert checked == len(data)\n"
            ),
            [7],
        ),
        (
            (
                "def test_post_empty_str_in_witness(xs: list[int]) -> None:\n"
                '    seen = ""\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen += "a"\n'
                "            assert x < 10\n"
                '    assert "" in seen\n'
            ),
            [6],
        ),
        (
            (
                "def test_pre_neq_zero_taints_gt(checked: int, xs: list[int]) -> None:\n"
                "    assert checked != 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_neq_zero_taints_truthy(checked: int, xs: list[int]) -> None:\n"
                "    assert checked != 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_is_true_taints_baseline(saw: bool, xs: list[int]) -> None:\n"
                "    assert saw is True\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            saw = True\n"
                "            assert x < 10\n"
                "    assert saw\n"
            ),
            [6],
        ),
        (
            (
                "def test_pre_is_true_not_len_bound(flag: bool, xs: list[int]) -> None:\n"
                "    assert flag is True\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    assert checked == len(flag)\n"
            ),
            [7],
        ),
        (
            (
                "def test_single_loop_orelse_clobber(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    else:\n"
                "        checked = 1\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_single_loop_orelse_return(xs: list[int]) -> None:\n"
                "    checked = 0\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                "            checked += 1\n"
                "            assert x < 10\n"
                "    else:\n"
                "        return\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_outer_loop_body_return(xss: list[list[int]]) -> None:\n"
                "    checked = 0\n"
                "    for xs in xss:\n"
                "        if not xs:\n"
                "            return\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [9],
        ),
        (
            (
                "def test_outer_target_rebind_witness(xs: list[int]) -> None:\n"
                "    for checked in [0, 5]:\n"
                "        for x in xs:\n"
                "            if x > 0:\n"
                "                checked += 1\n"
                "                assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [6],
        ),
        (
            (
                "def test_outer_if_else_cross_iter_witness(xss: list[list[int]]) -> None:\n"
                "    checked = 0\n"
                "    for xs in xss:\n"
                "        if not xs:\n"
                "            checked += 1\n"
                "        else:\n"
                "            for x in xs:\n"
                "                if x > 0:\n"
                "                    checked += 1\n"
                "                    assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [10],
        ),
        (
            (
                "def test_outer_if_else_cross_iter_bound(xss: list[list[int]]) -> None:\n"
                "    expected = 3\n"
                "    checked = 0\n"
                "    for xs in xss:\n"
                "        if not xs:\n"
                "            expected = 0\n"
                "        else:\n"
                "            for x in xs:\n"
                "                if x > 0:\n"
                "                    checked += 1\n"
                "                    assert x < 10\n"
                "    assert checked == expected\n"
            ),
            [11],
        ),
        (
            (
                "def test_outer_try_except_else_cross_iter(xss: list[list[int]]) -> None:\n"
                "    checked = 0\n"
                "    for xs in xss:\n"
                "        try:\n"
                "            risky(xs)\n"
                "        except ValueError:\n"
                "            checked += 1\n"
                "        else:\n"
                "            for x in xs:\n"
                "                if x > 0:\n"
                "                    checked += 1\n"
                "                    assert x < 10\n"
                "    assert checked > 0\n"
            ),
            [12],
        ),
        (
            (
                "def test_sibling_branch_dict_rebind(xs: list[int]) -> None:\n"
                '    counts = {"pos": 0}\n'
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                "        else:\n"
                '            counts = {"pos": 1}\n'
                '    assert counts["pos"] > 0\n'
            ),
            [6],
        ),
        (
            (
                "def test_sibling_branch_set_rebind(xs: list[int]) -> None:\n"
                "    seen: set[str] = set()\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            seen.add("pos")\n'
                "            assert x < 10\n"
                "        else:\n"
                '            seen = {"pos"}\n'
                '    assert "pos" in seen\n'
            ),
            [6],
        ),
        (
            (
                "def test_sibling_branch_dict_bitor_const_keys(xs: list[int]) -> None:\n"
                '    counts = {"pos": 0, "neg": 0}\n'
                "    for x in xs:\n"
                "        if x == 0:\n"
                '            counts |= {"pos": 1, "neg": 1}\n'
                "        elif x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                "        else:\n"
                '            counts["neg"] += 1\n'
                "            assert x < 0\n"
                "    assert all(v > 0 for v in counts.values())\n"
            ),
            [8, 11],
        ),
        (
            (
                "def test_sibling_branch_dict_bitor_dynamic(\n"
                "    xs: list[int], other: dict[str, int]\n"
                ") -> None:\n"
                '    counts = {"pos": 0, "neg": 0}\n'
                "    for x in xs:\n"
                "        if x == 0:\n"
                "            counts |= other\n"
                "        elif x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                "        else:\n"
                '            counts["neg"] += 1\n'
                "            assert x < 0\n"
                "    assert all(v > 0 for v in counts.values())\n"
            ),
            [10, 13],
        ),
        (
            (
                "def test_dynamic_subscript_write_outside_branch(\n"
                "    xs: list[int], k: str\n"
                ") -> None:\n"
                '    counts = {"pos": 0}\n'
                "    for x in xs:\n"
                "        counts[k] = 1\n"
                "        if x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                '    assert counts["pos"] > 0\n'
            ),
            [9],
        ),
        (
            (
                "def test_dynamic_update_outside_branch(\n"
                "    xs: list[int], other: dict[str, int]\n"
                ") -> None:\n"
                '    counts = {"pos": 0}\n'
                "    for x in xs:\n"
                "        counts.update(other)\n"
                "        if x > 0:\n"
                '            counts["pos"] += 1\n'
                "            assert x < 10\n"
                '    assert counts["pos"] > 0\n'
            ),
            [9],
        ),
        (
            (
                "def test_dynamic_set_add_outside_branch(xs: list[int], tag: str) -> None:\n"
                "    seen: set[str] = set()\n"
                "    for x in xs:\n"
                "        seen.add(tag)\n"
                "        if x > 0:\n"
                '            seen.add("pos")\n'
                "            assert x < 10\n"
                '    assert "pos" in seen\n'
            ),
            [7],
        ),
        (
            (
                "def test_list_iadd_const_tag_outside_branch(xs: list[int]) -> None:\n"
                "    hits: list[str] = []\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            hits.append("pos")\n'
                "            assert x < 10\n"
                "        else:\n"
                '            hits += ["pos"]\n'
                '    assert "pos" in hits\n'
            ),
            [6],
        ),
        (
            (
                "def test_falsy_subscript_outside_for_membership(xs: list[int]) -> None:\n"
                "    counts: dict[str, int] = {}\n"
                "    for x in xs:\n"
                "        if x > 0:\n"
                '            counts["pos"] = 1\n'
                "            assert x < 10\n"
                "        else:\n"
                '            counts["pos"] = 0\n'
                '    assert "pos" in counts\n'
            ),
            [6],
        ),
    ],
)
def test_rule4_rejects_unwitnessed_conditional_loop_assertions(
    source: str,
    expected_lines: list[int],
) -> None:
    """Conditional loop assertions lacking positive reachability witnesses fail at exact lines."""
    assert _codes_and_lines(source, path="tests/t4.py") == [
        ("tests/t4.py", line, checker.CODE_CONDITIONAL_LOOP_ASSERT) for line in expected_lines
    ]


@pytest.mark.parametrize(
    "source",
    [
        (
            "def test_unconditional_loop(xs: list[int]) -> None:\n"
            "    for x in xs:\n"
            "        assert x > 0\n"
        ),
        (
            "def test_counter_gt_zero(xs: list[int]) -> None:\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            checked += 1\n"
            "            assert x < 10\n"
            "    assert checked > 0\n"
        ),
        (
            "def test_counter_gte_one_and_chained(xs: list[int]) -> None:\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            assert x < 10\n"
            "            checked += 1\n"
            "    assert 1 <= checked <= 100\n"
        ),
        (
            "def test_list_witness_and_alias(xs: list[int]) -> None:\n"
            "    hits: list[int] = []\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            hits.append(x)\n"
            "            assert x < 10\n"
            "    hit_count = len(hits)\n"
            "    assert hit_count >= 1\n"
        ),
        (
            "def test_bool_flag_witness(xs: list[int]) -> None:\n"
            "    saw = False\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            saw = True\n"
            "            assert x < 10\n"
            "    assert saw\n"
        ),
        (
            "def test_tagged_set_if_else(xs: list[int]) -> None:\n"
            "    seen: set[str] = set()\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            '            seen.add("pos")\n'
            "            assert x < 10\n"
            "        else:\n"
            '            seen.add("neg")\n'
            "            assert x <= 0\n"
            '    assert seen == {"pos", "neg"}\n'
        ),
        (
            "def test_dict_counts_all_values(xs: list[int]) -> None:\n"
            '    counts = {"pos": 0, "neg": 0}\n'
            "    for x in xs:\n"
            "        if x > 0:\n"
            '            counts["pos"] += 1\n'
            "            assert x < 10\n"
            "        else:\n"
            '            counts["neg"] += 1\n'
            "            assert x <= 0\n"
            "    assert all(v > 0 for v in counts.values())\n"
        ),
        (
            "def test_continue_guard_witnessed(xs: list[int]) -> None:\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x <= 0:\n"
            "            continue\n"
            "        checked += 1\n"
            "        assert x < 10\n"
            "    assert checked > 0\n"
        ),
        (
            "def test_assert_before_break(xs: list[int]) -> None:\n"
            "    for x in xs:\n"
            "        assert x > 0\n"
            "        if x == 5:\n"
            "            break\n"
        ),
        (
            "def test_local_constant_expected(xs: list[int]) -> None:\n"
            "    expected = 3\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            checked += 1\n"
            "            assert x < 10\n"
            "    assert checked == expected\n"
        ),
        (
            "def test_proven_nonempty_input(xs: list[int]) -> None:\n"
            "    assert xs\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            checked += 1\n"
            "            assert x < 10\n"
            "    assert checked == len(xs)\n"
        ),
        (
            "def test_outer_if_around_loop(flag: bool, xs: list[int]) -> None:\n"
            "    if flag:\n"
            "        for x in xs:\n"
            "            assert x > 0\n"
        ),
        (
            "def test_if_without_assert(xs: list[int]) -> None:\n"
            "    out: list[int] = []\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            out.append(x)\n"
            "    assert out\n"
        ),
        (
            "def test_same_kind_neq_witnesses(xs: list[int]) -> None:\n"
            "    seen: set[int] = set()\n"
            "    hits: list[int] = []\n"
            "    counts: dict[str, int] = {}\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            seen.add(x)\n"
            "            assert x < 10\n"
            "        elif x < 0:\n"
            "            hits.append(x)\n"
            "            assert x > -10\n"
            "        else:\n"
            '            counts["z"] = 1\n'
            "            checked += 1\n"
            "            assert x == 0\n"
            "    assert seen != set()\n"
            "    assert hits != []\n"
            "    assert counts != {}\n"
            "    assert checked != 0\n"
        ),
        (
            "def test_set_strict_superset_and_tag_count_growth(xs: list[int]) -> None:\n"
            '    seen = {"a"}\n'
            '    hits = ["pos"]\n'
            "    for x in xs:\n"
            "        if x > 0:\n"
            '            seen.add("b")\n'
            "            assert x < 10\n"
            "        else:\n"
            '            hits.append("pos")\n'
            "            assert x <= 0\n"
            '    assert seen > {"a"}\n'
            '    assert hits.count("pos") >= 2\n'
        ),
        (
            "def test_with_conditional_continue_witnessed(xs: list[int], ctx: object) -> None:\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        with ctx():\n"
            "            if x <= 0:\n"
            "                continue\n"
            "        checked += 1\n"
            "        assert x > 0\n"
            "    assert checked > 0\n"
        ),
        (
            "def test_try_finally_without_handlers_witnessed(xs: list[int]) -> None:\n"
            "    checked = 0\n"
            "    try:\n"
            "        for x in xs:\n"
            "            if x > 0:\n"
            "                checked += 1\n"
            "                assert x < 10\n"
            "    finally:\n"
            "        assert checked > 0\n"
        ),
        (
            "def test_sequential_loops_reset_counter(xs: list[int], ys: list[int]) -> None:\n"
            "    checked = 0\n"
            "    for _ in xs:\n"
            "        checked += 1\n"
            "    checked = 0\n"
            "    for y in ys:\n"
            "        if y > 0:\n"
            "            checked += 1\n"
            "            assert y < 10\n"
            "    assert checked > 0\n"
        ),
        (
            "def test_dynamic_set_exceeds_max_len(xs: list[int], a: int, b: int) -> None:\n"
            "    seen = {a, b}\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            seen.add(x)\n"
            "            assert x < 10\n"
            "    assert len(seen) >= 3\n"
        ),
        (
            "def test_empty_set_eq_dynamic_set(xs: list[int], a: int, b: int) -> None:\n"
            "    seen: set[int] = set()\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            seen.add(x)\n"
            "            assert x < 10\n"
            "    assert seen == {a, b}\n"
        ),
        (
            "def test_pre_assert_nonempty_const_in_bound(xs: list[str]) -> None:\n"
            '    assert "pos" in xs\n'
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x:\n"
            "            checked += 1\n"
            "            assert len(x) < 10\n"
            "    assert checked == len(xs)\n"
        ),
        (
            "def test_pre_assert_static_init_dict_all_values(xs: list[int]) -> None:\n"
            '    counts = {"pos": 0, "neg": 0}\n'
            "    assert counts\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            '            counts["pos"] += 1\n'
            "            assert x < 10\n"
            "        else:\n"
            '            counts["neg"] += 1\n'
            "            assert x <= 0\n"
            "    assert all(v > 0 for v in counts.values())\n"
        ),
        (
            "def test_loop_without_break_witness_in_orelse(xs: list[int]) -> None:\n"
            "    checked = 0\n"
            "    for x in xs:\n"
            "        if x > 0:\n"
            "            checked += 1\n"
            "            assert x < 10\n"
            "    else:\n"
            "        assert checked > 0\n"
        ),
        (
            "def test_nested_loop_shared_counter(xss: list[list[int]]) -> None:\n"
            "    checked = 0\n"
            "    for xs in xss:\n"
            "        for x in xs:\n"
            "            if x > 0:\n"
            "                checked += 1\n"
            "                assert x < 10\n"
            "    assert checked > 0\n"
        ),
        (
            "def test_disjoint_const_dict_bitor_witnesses(xs: list[int]) -> None:\n"
            '    counts = {"pos": 0, "neg": 0}\n'
            "    for x in xs:\n"
            "        if x > 0:\n"
            '            counts |= {"pos": 1}\n'
            "            assert x < 10\n"
            "        else:\n"
            '            counts |= {"neg": 1}\n'
            "            assert x <= 0\n"
            "    assert all(v > 0 for v in counts.values())\n"
        ),
    ],
)
def test_rule4_allows_witnessed_and_unconditional_loops(source: str) -> None:
    """Properly witnessed conditional loops and unconditional loops pass Rule 4."""
    assert checker.check_source(source, path="tests/t4_ok.py") == []


# --- Rule (5): unseeded-random & unwitnessed-property-loop ---


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            "import random\n\ndef test_global() -> None:\n    assert random.randint(1, 5) >= 1\n",
            4,
        ),
        (
            "import random as rnd\n\ndef test_alias() -> None:\n    assert rnd.choice([1, 2])\n",
            4,
        ),
        (
            "import random\n\ndef test_global_seed() -> None:\n    random.seed(42)\n",
            4,
        ),
        (
            "import random\n\ndef test_seedless_ctor() -> None:\n    rng = random.Random()\n",
            4,
        ),
        (
            "import random\n\ndef test_none_seed() -> None:\n    rng = random.Random(None)\n",
            4,
        ),
        (
            "import random\n\ndef test_kw_none() -> None:\n    rng = random.Random(x=None)\n",
            4,
        ),
        (
            (
                "import random\n\n"
                "def test_star(args: tuple[int, ...]) -> None:\n"
                "    rng = random.Random(*args)\n"
            ),
            4,
        ),
        (
            "from random import Random\n\ndef test_cls() -> None:\n    rng = Random()\n",
            4,
        ),
        (
            "from random import randint\n\ndef test_fn() -> None:\n    assert randint(1, 5) >= 1\n",
            4,
        ),
        (
            "from random import *\n",
            1,
        ),
        (
            (
                "import random\n\n"
                "def test_reseed_none() -> None:\n"
                "    rng = random.Random(42)\n"
                "    rng.seed()\n"
            ),
            5,
        ),
        (
            (
                "def test_late_import() -> None:\n"
                "    assert random.randint(1, 5) >= 1\n\n"
                "import random\n"
            ),
            2,
        ),
        (
            (
                "import random\n\n"
                "def test_alias_reseed() -> None:\n"
                "    rng = random.Random(42)\n"
                "    r = rng\n"
                "    r.seed()\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "def test_tuple_unpack_reseed() -> None:\n"
                "    rng1, rng2 = random.Random(1), random.Random(2)\n"
                "    rng2.seed()\n"
            ),
            5,
        ),
        (
            (
                "import random\n\n"
                "def test_chained_seedless_call() -> None:\n"
                "    random.Random(42).seed()\n"
            ),
            4,
        ),
        (
            (
                "from random import Random\n\n"
                "def test_chained_cls_seedless_call() -> None:\n"
                "    Random(42).seed()\n"
            ),
            4,
        ),
        (
            (
                "import random\n\n"
                "def test_walrus_rng_reseed() -> None:\n"
                "    if (rng := random.Random(42)):\n"
                "        rng.seed()\n"
            ),
            5,
        ),
        (
            (
                "import random\n\n"
                "class TestClassAttrDoesNotMaskGlobalRandom:\n"
                '    random = "label"\n'
                "    def test_m(self) -> None:\n"
                "        assert random.randint(1, 5) >= 1\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "class TestClassIfMethodDoesNotMask:\n"
                '    random = "label"\n'
                "    if True:\n"
                "        def test_m(self) -> None:\n"
                "            assert random.randint(1, 5) >= 1\n"
            ),
            7,
        ),
        (
            (
                "import random\n\n"
                "class TestNestedClassDoesNotMask:\n"
                '    random = "label"\n'
                "    class Inner:\n"
                "        def test_m(self) -> None:\n"
                "            assert random.randint(1, 5) >= 1\n"
            ),
            7,
        ),
        (
            (
                "import random\n\n"
                "class TestClassLambdaDoesNotMask:\n"
                '    random = "label"\n'
                "    fn = lambda self, label=random.upper(): random.randint(1, 5)\n"
            ),
            5,
        ),
    ],
)
def test_rule5a_rejects_unseeded_random_usage(source: str, expected_line: int) -> None:
    """Global random calls, wildcard imports, and seedless Random()/seed() fail with exact line."""
    assert _codes_and_lines(source, path="tests/t5a.py") == [
        ("tests/t5a.py", expected_line, checker.CODE_UNSEEDED_RANDOM)
    ]


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            (
                "import random\n\n"
                "def test_unwitnessed() -> None:\n"
                "    rng = random.Random(42)\n"
                "    for _ in range(20):\n"
                "        x = rng.randint(1, 5)\n"
                "        assert x >= 1\n"
            ),
            5,
        ),
        (
            (
                "from random import Random as Rng\n\n"
                "def test_alias_cls() -> None:\n"
                "    rng = Rng(7)\n"
                "    for _ in range(10):\n"
                "        assert rng.randint(1, 5) >= 1\n"
            ),
            5,
        ),
        (
            (
                "import random\n\n"
                "def test_inline_ctor() -> None:\n"
                "    for seed in range(10):\n"
                "        assert random.Random(seed).randint(1, 5) >= 1\n"
            ),
            4,
        ),
        (
            (
                "import random\n\n"
                "def test_closure_helper() -> None:\n"
                "    rng = random.Random(1)\n"
                "    def pick() -> int:\n"
                "        return rng.randint(1, 5)\n"
                "    for _ in range(10):\n"
                "        assert pick() >= 1\n"
            ),
            7,
        ),
        (
            (
                "import random\n\n"
                "def _run_prop(rng: random.Random) -> None:\n"
                "    for _ in range(10):\n"
                "        assert rng.randint(1, 5) >= 1\n"
            ),
            4,
        ),
        (
            (
                "import random\n\n"
                "def test_vacuous_witness_gte_zero() -> None:\n"
                "    rng = random.Random(42)\n"
                "    seen: set[int] = set()\n"
                "    for _ in range(20):\n"
                "        val = rng.randint(1, 5)\n"
                "        seen.add(val)\n"
                "        assert val >= 1\n"
                "    assert len(seen) >= 0\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "class TestProp:\n"
                "    def test_in_class(self) -> None:\n"
                "        rng = random.Random(9)\n"
                "        for _ in range(10):\n"
                "            assert rng.randint(1, 5) >= 1\n"
            ),
            6,
        ),
        (
            (
                "def test_loop_local_import_random() -> None:\n"
                "    for seed in range(10):\n"
                "        import random\n"
                "        assert random.Random(seed).randint(1, 5) >= 1\n"
            ),
            2,
        ),
        (
            (
                "def test_loop_local_from_import_random() -> None:\n"
                "    for seed in range(10):\n"
                "        from random import Random\n"
                "        assert Random(seed).randint(1, 5) >= 1\n"
            ),
            2,
        ),
        (
            (
                "import random\n\n"
                "def test_aliased_rng_property_loop() -> None:\n"
                "    rng = random.Random(42)\n"
                "    r = rng\n"
                "    for _ in range(10):\n"
                "        assert r.randint(1, 5) >= 1\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "def test_unpacked_rng_property_loop() -> None:\n"
                "    rng1, rng2 = random.Random(1), random.Random(2)\n"
                "    for _ in range(10):\n"
                "        assert rng1.randint(1, 5) >= 1\n"
            ),
            5,
        ),
        (
            (
                "import random\n\n"
                "def test_walrus_rng_property_loop() -> None:\n"
                "    if (rng := random.Random(42)):\n"
                "        for _ in range(10):\n"
                "            assert rng.randint(1, 5) >= 1\n"
            ),
            5,
        ),
        (
            (
                "import random\n\n"
                "def test_prop_loop_mutates_expected_bound() -> None:\n"
                "    rng = random.Random(42)\n"
                "    expected = 10\n"
                "    hits = 0\n"
                "    for _ in range(10):\n"
                "        expected = 0\n"
                "        hits += 1\n"
                "        assert rng.randint(1, 5) >= 1\n"
                "    assert hits == expected\n"
            ),
            7,
        ),
        (
            (
                "import random\n\n"
                "def test_prop_loop_orelse_clobber(n: int) -> None:\n"
                "    rng = random.Random(42)\n"
                "    hits = 0\n"
                "    for _ in range(n):\n"
                "        hits += 1\n"
                "        assert rng.randint(1, 5) >= 1\n"
                "    else:\n"
                "        hits = 1\n"
                "    assert hits > 0\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "def test_prop_loop_orelse_return(n: int) -> None:\n"
                "    rng = random.Random(42)\n"
                "    hits = 0\n"
                "    for _ in range(n):\n"
                "        hits += 1\n"
                "        assert rng.randint(1, 5) >= 1\n"
                "    else:\n"
                "        return\n"
                "    assert hits > 0\n"
            ),
            6,
        ),
        (
            (
                "import random\n\n"
                "def test_prop_loop_body_return() -> None:\n"
                "    rng = random.Random(42)\n"
                "    hits = 0\n"
                "    for _ in range(10):\n"
                "        val = rng.randint(0, 5)\n"
                "        assert val >= 0\n"
                "        if val == 0:\n"
                "            return\n"
                "        hits += 1\n"
                "    assert hits > 0\n"
            ),
            6,
        ),
    ],
)
def test_rule5b_rejects_unwitnessed_property_loops(source: str, expected_line: int) -> None:
    """Seeded random.Random property loops without positive post-loop witness fail at loop line."""
    assert _codes_and_lines(source, path="tests/t5b.py") == [
        ("tests/t5b.py", expected_line, checker.CODE_UNWITNESSED_PROPERTY_LOOP)
    ]


@pytest.mark.parametrize(
    "source",
    [
        (
            "import random\n\n"
            "def test_witnessed_prop() -> None:\n"
            "    rng = random.Random(42)\n"
            "    seen: set[int] = set()\n"
            "    for _ in range(50):\n"
            "        val = rng.randint(1, 5)\n"
            "        seen.add(val)\n"
            "        assert 1 <= val <= 5\n"
            "    assert len(seen) >= 2\n"
        ),
        (
            "import random\n\n"
            "def test_kw_seed_and_reseed() -> None:\n"
            "    rng = random.Random(x=42)\n"
            "    rng.seed(99)\n"
            "    hits = 0\n"
            "    for _ in range(10):\n"
            "        hits += 1\n"
            "        assert rng.randint(1, 5) >= 1\n"
            "    assert hits == 10\n"
        ),
        (
            "import random\n\n"
            "def test_setup_loop_without_assert() -> None:\n"
            "    rng = random.Random(42)\n"
            "    samples = [rng.randint(1, 5) for _ in range(10)]\n"
            "    built: list[int] = []\n"
            "    for _ in range(5):\n"
            "        built.append(rng.randint(1, 5))\n"
            "    assert len(samples) == 10\n"
            "    assert len(built) == 5\n"
        ),
        ("import random\n\ndef helper(random: object) -> None:\n    assert random is not None\n"),
        (
            "import random\n\n"
            "X = 1\n\n"
            "class TestClassRngAttrNoLeak:\n"
            "    X = random.Random(42)\n"
            "    def test_method(self) -> None:\n"
            "        for _ in range(5):\n"
            "            assert X == 1\n"
        ),
        (
            "import random\n\n"
            "class TestClassHeaderUsesClassAttr:\n"
            '    random = "label"\n'
            "    def test_method(self, label: str = random.upper()) -> None:\n"
            "        assert label == 'LABEL'\n"
        ),
    ],
)
def test_rule5_allows_seeded_and_witnessed_random_usage(source: str) -> None:
    """Explicitly seeded random.Random with positive post-loop witnesses passes Rule 5."""
    assert checker.check_source(source, path="tests/t5_ok.py") == []


# --- Syntax Errors & CLI Boundary Tests ---


def test_check_source_reports_syntax_error_with_exact_line() -> None:
    """Invalid Python source fails closed with syntax-error at the offending line."""
    bad = "x = 1\ndef broken(:\n    pass\n"
    violations = checker.check_source(bad, path="tests/broken.py")
    assert len(violations) == 1
    assert violations[0].path == "tests/broken.py"
    assert violations[0].line == 2
    assert violations[0].code == checker.CODE_SYNTAX_ERROR


def test_cli_main_reports_exact_path_line_diagnostics_and_exit_codes(tmp_path: Path) -> None:
    """CLI exits 0 on clean dir, 1 with exact path:line on violations, and fails closed."""
    clean_file = tmp_path / "test_clean.py"
    clean_file.write_text("def test_ok(x: int) -> None:\n    assert x == 1\n", encoding="utf-8")

    out_ok = io.StringIO()
    err_ok = io.StringIO()
    rc_ok = checker.main([str(tmp_path)], stdout_stream=out_ok, stderr_stream=err_ok)
    assert rc_ok == 0
    assert "passed (1 Python file(s))" in out_ok.getvalue()
    assert err_ok.getvalue() == ""

    bad_file = tmp_path / "test_bad.py"
    bad_file.write_text(
        'def test_bad(x: int) -> None:\n    assert (x == 1, "msg")\n    assert True\n',
        encoding="utf-8",
    )

    out_bad = io.StringIO()
    err_bad = io.StringIO()
    rc_bad = checker.main([str(tmp_path)], stdout_stream=out_bad, stderr_stream=err_bad)
    assert rc_bad == 1
    assert out_bad.getvalue() == ""
    err_text = err_bad.getvalue()
    assert f"{bad_file}:2: {checker.CODE_VACUOUS_TUPLE}:" in err_text
    assert f"{bad_file}:3: {checker.CODE_VACUOUS_CONST}:" in err_text


def test_cli_main_fails_closed_on_missing_empty_broken_symlink_bad_utf8_and_no_args(
    tmp_path: Path,
) -> None:
    """Missing paths, empty dirs, broken symlinks, non-UTF8 files, and missing args fail closed."""
    # Missing args -> exit 2
    err_args = io.StringIO()
    assert checker.main([], stdout_stream=io.StringIO(), stderr_stream=err_args) == 2
    assert "usage:" in err_args.getvalue().lower()

    # Missing path -> exit 1
    missing = tmp_path / "nope.py"
    err_missing = io.StringIO()
    assert checker.main([str(missing)], stdout_stream=io.StringIO(), stderr_stream=err_missing) == 1
    assert f"{missing}:1: {checker.CODE_MISSING_FILE}:" in err_missing.getvalue()

    # Empty directory -> exit 1
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    err_empty = io.StringIO()
    assert checker.main([str(empty_dir)], stdout_stream=io.StringIO(), stderr_stream=err_empty) == 1
    assert f"{empty_dir}:1: {checker.CODE_NO_FILES}:" in err_empty.getvalue()

    # Directory containing only a foo.py/ subdirectory -> exit 1
    dir_only_py_subdir = tmp_path / "dir_with_py_subdir"
    (dir_only_py_subdir / "foo.py").mkdir(parents=True)
    err_subdir = io.StringIO()
    assert (
        checker.main(
            [str(dir_only_py_subdir)],
            stdout_stream=io.StringIO(),
            stderr_stream=err_subdir,
        )
        == 1
    )
    assert f"{dir_only_py_subdir}:1: {checker.CODE_NO_FILES}:" in err_subdir.getvalue()

    # Directory containing only a symlink to a directory named link.py -> exit 1
    dir_symlink_dir = tmp_path / "dir_with_py_dir_symlink"
    dir_symlink_dir.mkdir()
    (dir_symlink_dir / "link.py").symlink_to(empty_dir)
    err_symlink_dir = io.StringIO()
    assert (
        checker.main(
            [str(dir_symlink_dir)],
            stdout_stream=io.StringIO(),
            stderr_stream=err_symlink_dir,
        )
        == 1
    )
    assert f"{dir_symlink_dir}:1: {checker.CODE_NO_FILES}:" in err_symlink_dir.getvalue()

    # Broken symlink inside scanned directory -> exit 1
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    broken_link = sym_dir / "test_broken.py"
    broken_link.symlink_to(tmp_path / "does_not_exist.py")
    err_sym = io.StringIO()
    assert checker.main([str(sym_dir)], stdout_stream=io.StringIO(), stderr_stream=err_sym) == 1
    assert f"{broken_link}:1: {checker.CODE_MISSING_FILE}:" in err_sym.getvalue()

    # Non-UTF8 file -> exit 1
    bad_utf8 = tmp_path / "test_non_utf8.py"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    err_utf8 = io.StringIO()
    assert checker.main([str(bad_utf8)], stdout_stream=io.StringIO(), stderr_stream=err_utf8) == 1
    assert f"{bad_utf8}:1: {checker.CODE_READ_ERROR}:" in err_utf8.getvalue()
