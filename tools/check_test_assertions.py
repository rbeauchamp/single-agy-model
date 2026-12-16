#!/usr/bin/env python3
# Copyright (c) 2026 Richard Beauchamp
"""Static AST vacuous-assertion guard for ``tests/*.py``.

Uses the Python 3.9+ standard library exclusively. Separating pure zero-I/O AST
analysis (``check_source``, ``check_ast``) from file discovery and CLI reporting
(``collect_python_files``, ``check_files``, ``main``), this checker enforces five
structural test-assertion invariants with exact ``path:line`` diagnostics:

1. ``vacuous-tuple-assert``: non-empty tuple assertions such as ``assert (cond, "msg")``.
2. ``vacuous-const-assert``: statically always-truthy constant/literal assertions
   such as ``assert True``, ``assert 1``, non-empty literals, or ``assert cond or True``.
3. ``swallowed-assert-except``: ``try ... except`` handlers catching
   ``AssertionError``/``Exception``/``BaseException`` or bare ``except`` that swallow
   an ``assert`` via ``pass``, ``...``, ``continue``, or ``break``.
4. ``unwitnessed-conditional-loop-assert``: ``if``-conditional assertions inside loops
   (including early-exit ``if ...: continue/break/return`` guards before an ``assert``)
   lacking an accompanying positive post-loop execution/reachability count assertion.
5. ``unseeded-random`` and ``unwitnessed-property-loop``: unseeded global ``random.*``
   calls, seedless ``random.Random()`` / ``rng.seed()``, or ``random.Random(...)``
   property loops lacking a post-loop positive reachability/coverage witness assertion.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, TextIO, Union, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

CODE_SYNTAX_ERROR: Final[str] = "syntax-error"
CODE_MISSING_FILE: Final[str] = "missing-file"
CODE_READ_ERROR: Final[str] = "read-error"
CODE_NO_FILES: Final[str] = "no-files"
CODE_VACUOUS_TUPLE: Final[str] = "vacuous-tuple-assert"
CODE_VACUOUS_CONST: Final[str] = "vacuous-const-assert"
CODE_SWALLOWED_ASSERT: Final[str] = "swallowed-assert-except"
CODE_CONDITIONAL_LOOP_ASSERT: Final[str] = "unwitnessed-conditional-loop-assert"
CODE_UNSEEDED_RANDOM: Final[str] = "unseeded-random"
CODE_UNWITNESSED_PROPERTY_LOOP: Final[str] = "unwitnessed-property-loop"

_CATCHES_ASSERTION_NAMES: Final[frozenset[str]] = frozenset(
    {"AssertionError", "Exception", "BaseException"}
)
_WITNESS_MUTATION_METHODS: Final[frozenset[str]] = frozenset(
    {"add", "update", "append", "extend", "setdefault"}
)
_BROAD_MUTATION_METHODS: Final[frozenset[str]] = frozenset(
    {
        "add",
        "append",
        "appendleft",
        "extend",
        "extendleft",
        "insert",
        "setdefault",
        "symmetric_difference_update",
        "update",
    }
)
_CONTAINER_MUTATION_METHODS: Final[frozenset[str]] = frozenset(
    {
        "add",
        "append",
        "appendleft",
        "clear",
        "difference_update",
        "discard",
        "extend",
        "extendleft",
        "insert",
        "intersection_update",
        "pop",
        "popitem",
        "popleft",
        "remove",
        "setdefault",
        "subtract",
        "symmetric_difference_update",
        "update",
    }
)
_DICT_SHRINK_METHODS: Final[frozenset[str]] = frozenset({"clear", "pop", "popitem", "subtract"})
_IGNORED_DIR_NAMES: Final[frozenset[str]] = frozenset({"__pycache__"})
_EMPTY_STRS: Final[frozenset[str]] = frozenset()
_EMPTY_INTS: Final[frozenset[int]] = frozenset()

_FuncNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]
_LoopNode = Union[ast.For, ast.AsyncFor, ast.While]
_LiveDefs = dict[str, frozenset[_FuncNode]]
_ConstScalar = Union[str, int]

_SCOPE_BOUNDARY_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_LOOP_NODE_TYPES = (ast.For, ast.AsyncFor, ast.While)
_LOOP_OR_SCOPE_TYPES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.For,
    ast.AsyncFor,
    ast.While,
)


@dataclass(frozen=True)
class Violation:
    """One static AST vacuous-assertion finding with exact source location."""

    path: str
    line: int
    code: str
    message: str

    def format(self) -> str:
        """Return canonical ``path:line: code: message`` diagnostic text."""
        return f"{self.path}:{self.line}: {self.code}: {self.message}"


@dataclass(frozen=True)
class _RandomAliases:
    """Lexically visible imports originating from the standard-library ``random`` module."""

    modules: frozenset[str] = _EMPTY_STRS
    classes: frozenset[str] = _EMPTY_STRS
    functions: frozenset[str] = _EMPTY_STRS

    def without(self, names: frozenset[str]) -> _RandomAliases:
        """Return a copy with shadowed local names removed."""
        if not names:
            return self
        return _RandomAliases(
            modules=self.modules - names,
            classes=self.classes - names,
            functions=self.functions - names,
        )

    def with_added(
        self,
        *,
        modules: Iterable[str] = (),
        classes: Iterable[str] = (),
        functions: Iterable[str] = (),
    ) -> _RandomAliases:
        """Return a copy with newly imported aliases added."""
        return _RandomAliases(
            modules=self.modules | frozenset(modules),
            classes=self.classes | frozenset(classes),
            functions=self.functions | frozenset(functions),
        )


@dataclass(frozen=True)
class _VarWitness:
    """Witness token representing a pre-loop variable updated in a loop or branch."""

    name: str


@dataclass(frozen=True)
class _SubscriptWitness:
    """Witness token representing a constant-key subscript entry such as ``counts['a']``."""

    name: str
    key_type: str
    key_value: _ConstScalar


@dataclass(frozen=True)
class _TagWitness:
    """Witness token representing a constant tag added to a set or list."""

    name: str
    key_type: str
    key_value: _ConstScalar


_WitnessToken = Union[_VarWitness, _SubscriptWitness, _TagWitness]


@dataclass(frozen=True)
class _IntInit:
    """Statically known integer initializer (excluding booleans)."""

    value: int


@dataclass(frozen=True)
class _BoolInit:
    """Statically known boolean initializer."""

    value: bool


@dataclass(frozen=True)
class _NoneInit:
    """Statically known ``None`` initializer."""


@dataclass(frozen=True)
class _CollectionInit:
    """Statically known list/set/tuple initializer."""

    kind: str
    items: frozenset[tuple[str, _ConstScalar]]
    min_len: int
    max_len: int
    exact_len: int | None
    item_counts: dict[tuple[str, _ConstScalar], int] = field(default_factory=dict)
    has_dynamic_items: bool = False


@dataclass(frozen=True)
class _DictInit:
    """Statically known dict/Counter/defaultdict initializer."""

    keys: frozenset[tuple[str, _ConstScalar]]
    min_len: int
    max_len: int
    exact_len: int | None
    key_inits: dict[tuple[str, _ConstScalar], _StaticInit] = field(default_factory=dict)
    has_dynamic_keys: bool = False


_StaticInit = Union[_IntInit, _BoolInit, _NoneInit, _CollectionInit, _DictInit]


def _empty_static_init() -> dict[str, _StaticInit]:
    """Return a fresh typed empty static-initializer map."""
    return {}


@dataclass(frozen=True)
class _ScopeState:
    """Immutable flow state threaded through statements within one lexical scope."""

    defined: frozenset[str] = _EMPTY_STRS
    rng_vars: frozenset[str] = _EMPTY_STRS
    live_defs: _LiveDefs = field(default_factory=dict)
    base_helpers: frozenset[str] = _EMPTY_STRS
    random_aliases: _RandomAliases = field(default_factory=_RandomAliases)
    static_init: dict[str, _StaticInit] = field(default_factory=dict)
    proven_nonempty: frozenset[str] = _EMPTY_STRS
    proven_positive: frozenset[str] = _EMPTY_STRS
    tainted_baseline: frozenset[str] = _EMPTY_STRS


@dataclass(frozen=True)
class _PostLoopEnv:
    """Live witness environment during unconditional post-loop assertion analysis."""

    live_vars: frozenset[str]
    live_subscripts: frozenset[_SubscriptWitness]
    live_tags: frozenset[_TagWitness]
    var_aliases: dict[str, _WitnessToken]
    len_aliases: dict[str, _WitnessToken]
    static_init: Mapping[str, _StaticInit]
    proven_nonempty: frozenset[str]
    proven_positive: frozenset[str]
    pre_static_init: Mapping[str, _StaticInit] = field(default_factory=_empty_static_init)
    pre_proven_nonempty: frozenset[str] = _EMPTY_STRS
    pre_proven_positive: frozenset[str] = _EMPTY_STRS
    tainted_baseline: frozenset[str] = _EMPTY_STRS
    shrunk_dicts: frozenset[str] = _EMPTY_STRS


@dataclass(frozen=True)
class _BlockFlow:
    """Control-flow context threaded through sequential block checks."""

    trailing_stmts: Sequence[ast.stmt] = ()
    lexical_parent: _ScopeState | None = None
    unconditional_tail: bool = True
    post_invalidated: frozenset[str] = _EMPTY_STRS
    in_loop: bool = False


@dataclass
class _CheckContext:
    """Shared path and accumulator passed through block-level AST checks."""

    path: str
    violations: list[Violation]


@dataclass(frozen=True)
class _LoopCheckContext:
    """Immutable loop context shared while checking conditional assertion regions."""

    loop_node: _LoopNode
    eligible: frozenset[str]
    state: _ScopeState
    post_stmts: Sequence[ast.stmt]
    post_invalidated: frozenset[str] = _EMPTY_STRS


# --- AST Introspection Helpers ---


def _constant_key(expr: ast.expr) -> tuple[str, _ConstScalar] | None:
    """Extract a hashable, Python-equality-normalized scalar constant key."""
    if isinstance(expr, ast.Constant):
        if isinstance(expr.value, str):
            return "str", expr.value
        if isinstance(expr.value, int):
            return "int", int(expr.value)
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, (ast.UAdd, ast.USub))
        and isinstance(expr.operand, ast.Constant)
        and isinstance(expr.operand.value, int)
    ):
        val = int(expr.operand.value)
        return "int", (-val if isinstance(expr.op, ast.USub) else val)
    return None


def _target_plain_names(target: ast.expr) -> frozenset[str]:
    """Return plain variable names assigned directly by ``target``."""
    if isinstance(target, ast.Name):
        return frozenset({target.id})
    if isinstance(target, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for elt in target.elts:
            out.update(_target_plain_names(elt))
        return frozenset(out)
    if isinstance(target, ast.Starred):
        return _target_plain_names(target.value)
    return _EMPTY_STRS


def _target_subscript_roots(target: ast.expr) -> frozenset[str]:
    """Return root variable names mutated via subscript targets in ``target``."""
    if isinstance(target, ast.Subscript):
        root = _subscript_root_name(target)
        return frozenset({root}) if root is not None else _EMPTY_STRS
    if isinstance(target, (ast.Tuple, ast.List)):
        return _union_strs(_target_subscript_roots(elt) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _target_subscript_roots(target.value)
    return _EMPTY_STRS


def _union_strs(sets: Iterable[frozenset[str]]) -> frozenset[str]:
    """Return the typed union of zero or more string frozensets."""
    out: set[str] = set()
    for item in sets:
        out.update(item)
    return frozenset(out)


def _subscript_root_name(expr: ast.expr) -> str | None:
    """Return the root ``Name`` identifier of a variable or nested subscript chain."""
    cur = expr
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _names_in_expr(node: ast.AST) -> frozenset[str]:
    """Return all variable names loaded inside ``node``."""
    return frozenset(
        sub.id
        for sub in ast.walk(node)
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
    )


def _walk_scope_nodes(stmts: Sequence[ast.stmt]) -> Iterable[ast.AST]:
    """Yield AST nodes within ``stmts`` without descending into nested defs or classes."""
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        cur = stack.pop()
        if isinstance(cur, _SCOPE_BOUNDARY_TYPES):
            continue
        yield cur
        children = list(ast.iter_child_nodes(cur))
        stack.extend(reversed(children))


def _stmts_contain_assert_in_scope(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains an ``ast.Assert`` in the current lexical scope."""
    return any(isinstance(node, ast.Assert) for node in _walk_scope_nodes(stmts))


def _first_assert_line(stmts: Sequence[ast.stmt]) -> int | None:
    """Return the lowest line number of any ``ast.Assert`` in ``stmts`` within scope."""
    lines = [node.lineno for node in _walk_scope_nodes(stmts) if isinstance(node, ast.Assert)]
    return min(lines) if lines else None


def _args_param_names(args: ast.arguments) -> frozenset[str]:
    """Return all parameter names bound by ``args``."""
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg is not None:
        params.append(args.vararg)
    if args.kwarg is not None:
        params.append(args.kwarg)
    return frozenset(arg.arg for arg in params)


def _func_param_names(fnode: _FuncNode) -> frozenset[str]:
    """Return all parameter names bound by ``fnode``."""
    return _args_param_names(fnode.args)


def _walk_expr_in_scope(node: ast.AST) -> Iterable[ast.AST]:
    """Yield AST nodes within an expression without entering lambdas or nested scopes."""
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.Lambda, *_SCOPE_BOUNDARY_TYPES)):
            continue
        yield cur
        stack.extend(reversed(list(ast.iter_child_nodes(cur))))


def _mutated_call_roots_in_expr(
    node: ast.AST,
    methods: frozenset[str] = _CONTAINER_MUTATION_METHODS,
) -> frozenset[str]:
    """Return root variable names mutated via container method calls inside ``node``."""
    roots: set[str] = set()
    for sub in _walk_expr_in_scope(node):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr in methods
        ):
            root = _subscript_root_name(sub.func.value)
            if root is not None:
                roots.add(root)
    return frozenset(roots)


def _named_expr_targets_in_expr(node: ast.AST) -> frozenset[str]:
    """Return variable names bound by ``:=`` expressions inside ``node``."""
    names: set[str] = set()
    for sub in _walk_expr_in_scope(node):
        if isinstance(sub, ast.NamedExpr):
            names.update(_target_plain_names(sub.target))
    return frozenset(names)


def _bound_names_from_stmt(stmt: ast.stmt) -> set[str]:
    """Return variable names bound directly by a single non-recursive statement."""
    if isinstance(stmt, ast.Assign):
        return set(_union_strs(_target_plain_names(tgt) for tgt in stmt.targets))
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        return set(_target_plain_names(stmt.target))
    if isinstance(stmt, ast.Delete):
        return set(_union_strs(_target_plain_names(tgt) for tgt in stmt.targets))
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return {
            alias.asname or alias.name.split(".", 1)[0] for alias in stmt.names if alias.name != "*"
        }
    return set()


def _child_stmt_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """Return nested statement blocks owned by a compound statement in the same scope."""
    blocks: list[list[ast.stmt]] = []
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While, ast.If)):
        blocks.extend([stmt.body, stmt.orelse])
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        blocks.append(stmt.body)
    elif isinstance(stmt, ast.Try):
        blocks.append(stmt.body)
        blocks.extend(handler.body for handler in stmt.handlers)
        blocks.extend([stmt.orelse, stmt.finalbody])
    return blocks


def _compound_header_bindings(stmt: ast.stmt) -> set[str]:
    """Return variable names bound in the header of a compound statement."""
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return set(_target_plain_names(stmt.target))
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return set(
            _union_strs(
                _target_plain_names(item.optional_vars)
                for item in stmt.items
                if item.optional_vars is not None
            )
        )
    if isinstance(stmt, ast.Try):
        return {handler.name for handler in stmt.handlers if handler.name}
    return set()


def _stmt_target_subscript_roots(stmt: ast.stmt) -> frozenset[str]:
    """Return root variable names mutated via subscript targets directly on ``stmt``."""
    if isinstance(stmt, (ast.Assign, ast.Delete)):
        return _union_strs(_target_subscript_roots(tgt) for tgt in stmt.targets)
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
        return _target_subscript_roots(stmt.target)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _union_strs(
            _target_subscript_roots(item.optional_vars)
            for item in stmt.items
            if item.optional_vars is not None
        )
    return _EMPTY_STRS


def _stmt_direct_mutated_names(stmt: ast.stmt) -> frozenset[str]:
    """Return variable names bound, deleted, or mutated directly by ``stmt``."""
    mutated: set[str] = set()
    headers = _compound_header_exprs(stmt)
    expr_nodes: Sequence[ast.AST] = [stmt] if headers is None else headers
    for expr in expr_nodes:
        mutated.update(_mutated_call_roots_in_expr(expr))
        mutated.update(_named_expr_targets_in_expr(expr))

    if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
        mutated.add(stmt.name)
        return frozenset(mutated)

    mutated.update(_bound_names_from_stmt(stmt))
    mutated.update(_compound_header_bindings(stmt))
    mutated.update(_stmt_target_subscript_roots(stmt))
    if isinstance(stmt, ast.Try):
        for handler in stmt.handlers:
            if handler.type is not None:
                mutated.update(_mutated_call_roots_in_expr(handler.type))
                mutated.update(_named_expr_targets_in_expr(handler.type))
    return frozenset(mutated)


def _all_mutated_names_in_stmts(stmts: Sequence[ast.stmt]) -> frozenset[str]:
    """Return all variable names bound, deleted, or mutated within ``stmts`` in scope."""
    mutated: set[str] = set()
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        mutated.update(_stmt_direct_mutated_names(stmt))
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            continue
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    return frozenset(mutated)


def _stmt_rebound_or_deleted_names(stmt: ast.stmt) -> set[str]:
    """Return names rebound or key-deleted directly by one non-scope statement."""
    names: set[str] = set(_compound_header_bindings(stmt))
    if isinstance(stmt, (ast.Assign, ast.Import, ast.ImportFrom)):
        names.update(_bound_names_from_stmt(stmt))
    elif (isinstance(stmt, ast.AnnAssign) and stmt.value is not None) or (
        isinstance(stmt, ast.AugAssign) and not isinstance(stmt.op, (ast.Add, ast.BitOr))
    ):
        names.update(_target_plain_names(stmt.target))
    elif isinstance(stmt, ast.Delete):
        names.update(_bound_names_from_stmt(stmt))
        names.update(_stmt_target_subscript_roots(stmt))
    return names


def _stmt_direct_dict_shrink_names(stmt: ast.stmt) -> frozenset[str]:
    """Return variable names rebound or shrunk by key-removing operations directly on ``stmt``."""
    shrunk: set[str] = set()
    headers = _compound_header_exprs(stmt)
    expr_nodes: Sequence[ast.AST] = [stmt] if headers is None else headers
    for expr in expr_nodes:
        shrunk.update(_mutated_call_roots_in_expr(expr, _DICT_SHRINK_METHODS))
        shrunk.update(_named_expr_targets_in_expr(expr))

    if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
        shrunk.add(stmt.name)
        return frozenset(shrunk)

    shrunk.update(_stmt_rebound_or_deleted_names(stmt))
    if isinstance(stmt, ast.Try):
        for handler in stmt.handlers:
            if handler.type is not None:
                shrunk.update(_mutated_call_roots_in_expr(handler.type, _DICT_SHRINK_METHODS))
                shrunk.update(_named_expr_targets_in_expr(handler.type))
    return frozenset(shrunk)


def _dict_shrunk_or_rebound_in_stmts(stmts: Sequence[ast.stmt]) -> frozenset[str]:
    """Return all dict variable names rebound or key-shrunk anywhere in ``stmts``."""
    shrunk: set[str] = set()
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        shrunk.update(_stmt_direct_dict_shrink_names(stmt))
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            continue
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    return frozenset(shrunk)


def _func_local_bound_names(fnode: _FuncNode) -> frozenset[str]:
    """Return names bound locally inside ``fnode`` excluding ``global``/``nonlocal``."""
    bound: set[str] = set()
    declared_nonlocal: set[str] = set()
    stack: list[ast.stmt] = list(fnode.body)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            bound.add(stmt.name)
            continue
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            declared_nonlocal.update(stmt.names)
            continue
        bound.update(_bound_names_from_stmt(stmt))
        bound.update(_compound_header_bindings(stmt))
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    for node in _walk_scope_nodes(fnode.body):
        if isinstance(node, ast.NamedExpr):
            bound.update(_target_plain_names(node.target))
    return _func_param_names(fnode) | frozenset(bound - declared_nonlocal)


def _func_header_exprs(fnode: _FuncNode) -> list[ast.expr]:
    """Return expressions evaluated in the enclosing scope when ``fnode`` is defined."""
    return [
        *fnode.decorator_list,
        *fnode.args.defaults,
        *(d for d in fnode.args.kw_defaults if d is not None),
    ]


def _free_reads_and_calls(fnode: _FuncNode) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(free_reads, free_calls)`` referenced by ``fnode`` outside its locals."""
    fn_locals = _func_local_bound_names(fnode)
    reads: set[str] = set()
    calls: set[str] = set()
    stack: list[ast.AST] = list(fnode.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sub_reads, sub_calls = _free_reads_and_calls(cur)
            reads.update(sub_reads)
            calls.update(sub_calls)
            continue
        if isinstance(cur, ast.ClassDef):
            stack.extend((*cur.decorator_list, *cur.bases, *(kw.value for kw in cur.keywords)))
            continue
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            reads.add(cur.id)
        elif isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name):
            calls.add(cur.func.id)
        stack.extend(ast.iter_child_nodes(cur))

    header_reads: set[str] = set()
    header_calls: set[str] = set()
    for expr in _func_header_exprs(fnode):
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                header_reads.add(sub.id)
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                header_calls.add(sub.func.id)

    return frozenset(reads - fn_locals) | frozenset(header_reads), (
        frozenset(calls - fn_locals) | frozenset(header_calls)
    )


# --- Rule (1) & Rule (2): Vacuous Tuple & Constant Assertions ---


def _static_unary_truthiness(expr: ast.UnaryOp) -> bool | None:
    """Evaluate static truthiness of unary ``not``, ``+``, ``-``, and ``~`` literals."""
    if isinstance(expr.op, ast.Not):
        inner = _static_truthiness(expr.operand)
        return None if inner is None else not inner
    if not isinstance(expr.operand, ast.Constant):
        return None
    val = expr.operand.value
    if isinstance(expr.op, (ast.UAdd, ast.USub)) and isinstance(val, (int, float, complex)):
        return bool(val)
    if isinstance(expr.op, ast.Invert) and isinstance(val, int):
        if isinstance(val, bool):
            return True
        return bool(~val)
    return None


def _static_boolop_truthiness(expr: ast.BoolOp) -> bool | None:
    """Evaluate static truthiness of ``and`` / ``or`` expressions."""
    results = [_static_truthiness(v) for v in expr.values]
    if isinstance(expr.op, ast.Or):
        if any(r is True for r in results):
            return True
        return False if all(r is False for r in results) else None
    if any(r is False for r in results):
        return False
    return True if all(r is True for r in results) else None


def _static_container_truthiness(expr: ast.expr) -> bool | None:
    """Evaluate static truthiness of container and f-string literals."""
    result: bool | None = None
    if isinstance(expr, (ast.List, ast.Set, ast.Tuple)):
        if not expr.elts:
            result = False
        elif any(not isinstance(e, ast.Starred) for e in expr.elts):
            result = True
    elif isinstance(expr, ast.Dict):
        if not expr.keys:
            result = False
        elif any(k is not None for k in expr.keys):
            result = True
    elif isinstance(expr, ast.JoinedStr):
        if not expr.values:
            result = False
        elif any(
            isinstance(part, ast.Constant) and isinstance(part.value, str) and bool(part.value)
            for part in expr.values
        ):
            result = True
    return result


def _static_ifexp_truthiness(expr: ast.IfExp) -> bool | None:
    """Evaluate static truthiness of a ternary ``a if cond else b`` expression."""
    cond = _static_truthiness(expr.test)
    if cond is True:
        return _static_truthiness(expr.body)
    if cond is False:
        return _static_truthiness(expr.orelse)
    body_t = _static_truthiness(expr.body)
    else_t = _static_truthiness(expr.orelse)
    return body_t if body_t is not None and body_t == else_t else None


def _static_truthiness(expr: ast.expr) -> bool | None:
    """Return True if ``expr`` is statically always truthy, False if always falsy, else None."""
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, ast.Lambda):
        return True
    if isinstance(expr, ast.UnaryOp):
        return _static_unary_truthiness(expr)
    if isinstance(expr, ast.BoolOp):
        return _static_boolop_truthiness(expr)
    if isinstance(expr, ast.IfExp):
        return _static_ifexp_truthiness(expr)
    return _static_container_truthiness(expr)


def _check_assert_node(node: ast.Assert, ctx: _CheckContext) -> None:
    """Apply Rules (1) and (2) to one ``ast.Assert`` node."""
    if isinstance(node.test, ast.Tuple) and any(
        not isinstance(elt, ast.Starred) for elt in node.test.elts
    ):
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=node.lineno,
                code=CODE_VACUOUS_TUPLE,
                message=(
                    "non-empty tuple assertion is always truthy; remove surrounding parentheses"
                ),
            )
        )
        return
    if _static_truthiness(node.test) is True:
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=node.lineno,
                code=CODE_VACUOUS_CONST,
                message="assertion condition is statically always truthy",
            )
        )


# --- Rule (3): Swallowed Assert Except ---


def _collect_builtins_aliases(tree: ast.AST) -> frozenset[str]:
    """Collect module aliases bound to ``builtins`` across ``tree``."""
    aliases: set[str] = {"builtins"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "builtins":
                    aliases.add(alias.asname or alias.name)
    return frozenset(aliases)


def _handler_catches_assertion_error(
    exc_type: ast.expr | None,
    builtins_aliases: frozenset[str],
) -> bool:
    """Return True if an ``except`` type clause can catch ``AssertionError``."""
    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Name):
        return exc_type.id in _CATCHES_ASSERTION_NAMES
    if isinstance(exc_type, ast.Attribute):
        return (
            isinstance(exc_type.value, ast.Name)
            and exc_type.value.id in builtins_aliases
            and exc_type.attr in _CATCHES_ASSERTION_NAMES
        )
    if isinstance(exc_type, ast.Tuple):
        return any(_handler_catches_assertion_error(e, builtins_aliases) for e in exc_type.elts)
    return False


def _handler_swallows(body: Sequence[ast.stmt]) -> bool:
    """Return True if every statement in an ``except`` handler swallows the exception."""
    if not body:
        return True
    for stmt in body:
        if isinstance(stmt, (ast.Pass, ast.Continue, ast.Break)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.If):
            if _handler_swallows(stmt.body) and _handler_swallows(stmt.orelse):
                continue
            return False
        return False
    return True


def _stmts_contain_raise_in_scope(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains any ``raise`` statement in scope."""
    return any(isinstance(node, ast.Raise) for node in _walk_scope_nodes(stmts))


def _try_node_has_escaping_assert(stmt: ast.Try, builtins_aliases: frozenset[str]) -> bool:
    """Return True if an ``assert`` inside ``stmt`` can escape outward."""
    if any(
        _stmts_contain_escaping_assert(blk, builtins_aliases)
        for blk in (stmt.orelse, stmt.finalbody, *(h.body for h in stmt.handlers))
    ):
        return True
    if not _stmts_contain_escaping_assert(stmt.body, builtins_aliases):
        return False
    catching = next(
        (h for h in stmt.handlers if _handler_catches_assertion_error(h.type, builtins_aliases)),
        None,
    )
    return catching is None or _stmts_contain_raise_in_scope(catching.body)


def _stmts_contain_escaping_assert(
    stmts: Sequence[ast.stmt],
    builtins_aliases: frozenset[str],
) -> bool:
    """Return True if an ``assert`` in ``stmts`` can escape to an enclosing ``try``."""
    for stmt in stmts:
        if isinstance(stmt, ast.Assert):
            return True
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            continue
        if isinstance(stmt, ast.Try):
            if _try_node_has_escaping_assert(stmt, builtins_aliases):
                return True
            continue
        if any(
            _stmts_contain_escaping_assert(block, builtins_aliases)
            for block in _child_stmt_blocks(stmt)
        ):
            return True
    return False


def _check_try_node(
    node: ast.Try,
    builtins_aliases: frozenset[str],
    ctx: _CheckContext,
) -> None:
    """Apply Rule (3) to one ``ast.Try`` node."""
    if not node.handlers or not _stmts_contain_escaping_assert(node.body, builtins_aliases):
        return
    for handler in node.handlers:
        if _handler_catches_assertion_error(handler.type, builtins_aliases):
            if _handler_swallows(handler.body):
                ctx.violations.append(
                    Violation(
                        path=ctx.path,
                        line=handler.lineno,
                        code=CODE_SWALLOWED_ASSERT,
                        message="except handler swallows AssertionError from assert inside try",
                    )
                )
            break


# --- Rule (5a): Unseeded Random Detection ---


def _has_explicit_non_none_seed(call: ast.Call, *, kw_name: str) -> bool:
    """Return True if ``call`` passes an explicit non-``None`` seed argument."""
    if call.args:
        arg0 = call.args[0]
        if isinstance(arg0, ast.Starred):
            return False
        return not (isinstance(arg0, ast.Constant) and arg0.value is None)
    for kw in call.keywords:
        if kw.arg == kw_name:
            return not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
    return False


def _is_random_instance_ctor(expr: ast.expr, aliases: _RandomAliases) -> bool:
    """Return True if ``expr`` constructs a ``random.Random(...)`` instance."""
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in aliases.modules
        and func.attr == "Random"
    ):
        return True
    return isinstance(func, ast.Name) and func.id in aliases.classes


def _is_rng_expr(expr: ast.expr, state: _ScopeState) -> bool:
    """Return True if ``expr`` evaluates to a tracked ``random.Random`` instance."""
    cur = expr
    while isinstance(cur, ast.NamedExpr):
        cur = cur.value
    if _is_random_instance_ctor(cur, state.random_aliases):
        return True
    return isinstance(cur, ast.Name) and cur.id in state.rng_vars


def _apply_random_import(
    stmt: ast.Import | ast.ImportFrom,
    aliases: _RandomAliases,
    ctx: _CheckContext | None = None,
) -> _RandomAliases:
    """Update visible ``random`` aliases for one import statement and flag wildcard imports."""
    bound = frozenset(
        alias.asname or alias.name.split(".", 1)[0] for alias in stmt.names if alias.name != "*"
    )
    updated = aliases.without(bound)
    if isinstance(stmt, ast.Import):
        added = [alias.asname or alias.name for alias in stmt.names if alias.name == "random"]
        return updated.with_added(modules=added)
    if stmt.level != 0 or stmt.module != "random":
        return updated

    added_cls: list[str] = []
    added_fns: list[str] = []
    for alias in stmt.names:
        if alias.name == "*":
            if ctx is not None:
                ctx.violations.append(
                    Violation(
                        path=ctx.path,
                        line=stmt.lineno,
                        code=CODE_UNSEEDED_RANDOM,
                        message=(
                            "wildcard import 'from random import *' in test; "
                            "use an explicit seeded random.Random(<seed>) instance"
                        ),
                    )
                )
            continue
        target_name = alias.asname or alias.name
        if alias.name == "Random":
            added_cls.append(target_name)
        else:
            added_fns.append(target_name)
    return updated.with_added(classes=added_cls, functions=added_fns)


def _state_apply_import(
    stmt: ast.Import | ast.ImportFrom,
    state: _ScopeState,
    ctx: _CheckContext | None = None,
) -> _ScopeState:
    """Apply an ``import`` or ``from ... import`` statement to ``state``."""
    bound = frozenset(_bound_names_from_stmt(stmt))
    dropped = _state_drop_bindings(state, bound, keep_defined=True)
    new_aliases = _apply_random_import(stmt, state.random_aliases, ctx)
    return _ScopeState(
        defined=dropped.defined,
        rng_vars=dropped.rng_vars,
        live_defs=dropped.live_defs,
        base_helpers=dropped.base_helpers,
        random_aliases=new_aliases,
        static_init=dropped.static_init,
        proven_nonempty=dropped.proven_nonempty,
        proven_positive=dropped.proven_positive,
        tainted_baseline=dropped.tainted_baseline,
    )


def _check_attr_random_call(call: ast.Call, state: _ScopeState, ctx: _CheckContext) -> None:
    """Check one ``owner.attr(...)`` call for unseeded ``random`` or ``rng.seed()``."""
    if not isinstance(call.func, ast.Attribute):
        return
    receiver = call.func.value
    attr = call.func.attr
    if isinstance(receiver, ast.Name) and receiver.id in state.random_aliases.modules:
        owner = receiver.id
        if attr == "Random":
            if not _has_explicit_non_none_seed(call, kw_name="x"):
                ctx.violations.append(
                    Violation(
                        path=ctx.path,
                        line=call.lineno,
                        code=CODE_UNSEEDED_RANDOM,
                        message="random.Random() requires an explicit non-None seed in tests",
                    )
                )
        else:
            ctx.violations.append(
                Violation(
                    path=ctx.path,
                    line=call.lineno,
                    code=CODE_UNSEEDED_RANDOM,
                    message=(
                        f"global {owner}.{attr}() call in test; "
                        "use an explicit seeded random.Random(<seed>) instance"
                    ),
                )
            )
    elif (
        attr == "seed"
        and _is_rng_expr(receiver, state)
        and not _has_explicit_non_none_seed(call, kw_name="a")
    ):
        label = receiver.id if isinstance(receiver, ast.Name) else "random.Random()"
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=call.lineno,
                code=CODE_UNSEEDED_RANDOM,
                message=f"{label}.seed() requires an explicit non-None seed in tests",
            )
        )


def _check_name_random_call(call: ast.Call, state: _ScopeState, ctx: _CheckContext) -> None:
    """Check one direct ``name(...)`` call against imported ``random`` classes/functions."""
    if not isinstance(call.func, ast.Name):
        return
    name = call.func.id
    if name in state.random_aliases.classes:
        if not _has_explicit_non_none_seed(call, kw_name="x"):
            ctx.violations.append(
                Violation(
                    path=ctx.path,
                    line=call.lineno,
                    code=CODE_UNSEEDED_RANDOM,
                    message="Random() requires an explicit non-None seed in tests",
                )
            )
    elif name in state.random_aliases.functions:
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=call.lineno,
                code=CODE_UNSEEDED_RANDOM,
                message=(
                    f"global random function {name}() call in test; "
                    "use an explicit seeded random.Random(<seed>) instance"
                ),
            )
        )


def _check_lambda_random_calls(
    node: ast.Lambda,
    state: _ScopeState,
    ctx: _CheckContext,
    *,
    lexical_parent: _ScopeState | None = None,
) -> _ScopeState:
    """Check default values and body of a lambda without leaking lambda-local bindings."""
    cur = state
    for default in node.args.defaults:
        cur = _check_random_calls_in_expr(default, cur, ctx, lexical_parent=lexical_parent)
    for kw_default in node.args.kw_defaults:
        if kw_default is not None:
            cur = _check_random_calls_in_expr(kw_default, cur, ctx, lexical_parent=lexical_parent)
    lam_base = cur if lexical_parent is None else lexical_parent
    lam_state = _state_drop_bindings(lam_base, _args_param_names(node.args), keep_defined=True)
    _check_random_calls_in_expr(node.body, lam_state, ctx)
    return cur


def _check_boolop_random_calls(
    node: ast.BoolOp,
    state: _ScopeState,
    ctx: _CheckContext,
    *,
    lexical_parent: _ScopeState | None = None,
) -> _ScopeState:
    """Check short-circuiting ``and``/``or`` operands and merge conditional ``:=`` bindings."""
    if not node.values:
        return state
    cur = _check_random_calls_in_expr(node.values[0], state, ctx, lexical_parent=lexical_parent)
    for val in node.values[1:]:
        branch = _check_random_calls_in_expr(val, cur, ctx, lexical_parent=lexical_parent)
        cur = _merge_states(cur, branch)
    return cur


def _check_random_calls_in_expr(
    node: ast.AST,
    state: _ScopeState,
    ctx: _CheckContext,
    *,
    lexical_parent: _ScopeState | None = None,
) -> _ScopeState:
    """Check one expression or simple statement for unseeded ``random`` and ``:=`` bindings."""
    if isinstance(node, ast.Lambda):
        return _check_lambda_random_calls(node, state, ctx, lexical_parent=lexical_parent)
    if isinstance(node, ast.NamedExpr):
        cur = _check_random_calls_in_expr(node.value, state, ctx, lexical_parent=lexical_parent)
        return _state_assign_targets(cur, [node.target], node.value)
    if isinstance(node, ast.BoolOp):
        return _check_boolop_random_calls(node, state, ctx, lexical_parent=lexical_parent)
    if isinstance(node, ast.IfExp):
        t_state = _check_random_calls_in_expr(node.test, state, ctx, lexical_parent=lexical_parent)
        b_state = _check_random_calls_in_expr(
            node.body, t_state, ctx, lexical_parent=lexical_parent
        )
        e_state = _check_random_calls_in_expr(
            node.orelse, t_state, ctx, lexical_parent=lexical_parent
        )
        return _merge_states(b_state, e_state)
    cur = state
    for child in ast.iter_child_nodes(node):
        cur = _check_random_calls_in_expr(child, cur, ctx, lexical_parent=lexical_parent)
    if isinstance(node, ast.Call):
        _check_attr_random_call(node, cur, ctx)
        _check_name_random_call(node, cur, ctx)
    return cur


def _compound_header_exprs(stmt: ast.stmt) -> list[ast.expr] | None:
    """Return header expressions of a compound statement, or None for simple statements."""
    result: list[ast.expr] | None = None
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        result = _func_header_exprs(stmt)
    elif isinstance(stmt, ast.ClassDef):
        result = [*stmt.decorator_list, *stmt.bases, *(kw.value for kw in stmt.keywords)]
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        result = [stmt.iter, stmt.target]
    elif isinstance(stmt, (ast.While, ast.If)):
        result = [stmt.test]
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        result = [
            expr
            for item in stmt.items
            for expr in (
                (item.context_expr, item.optional_vars)
                if item.optional_vars is not None
                else (item.context_expr,)
            )
        ]
    elif isinstance(stmt, ast.Try):
        result = []
    return result


def _check_stmt_header_random_calls(
    stmt: ast.stmt,
    state: _ScopeState,
    ctx: _CheckContext,
    *,
    lexical_parent: _ScopeState | None = None,
) -> _ScopeState:
    """Check header expressions (or simple statements) for unseeded ``random`` and ``:=``."""
    headers = _compound_header_exprs(stmt)
    if headers is None:
        return _check_random_calls_in_expr(stmt, state, ctx, lexical_parent=lexical_parent)
    cur = state
    for expr in headers:
        cur = _check_random_calls_in_expr(expr, cur, ctx, lexical_parent=lexical_parent)
    return cur


def _invalidate_stmt_header_call_mutations(stmt: ast.stmt, state: _ScopeState) -> _ScopeState:
    """Invalidate flow facts for variables mutated by container calls in ``stmt`` expressions."""
    headers = _compound_header_exprs(stmt)
    nodes: Sequence[ast.AST] = [stmt] if headers is None else headers
    mutated = _union_strs(_mutated_call_roots_in_expr(node) for node in nodes)
    return _state_mutate_vars(state, mutated)


# --- Static Initializer Tracking ---


def _eval_static_int_literal(expr: ast.expr) -> int | None:
    """Return integer value for an integer literal (excluding booleans)."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        if isinstance(expr.value, bool):
            return None
        return expr.value
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, (ast.UAdd, ast.USub))
        and isinstance(expr.operand, ast.Constant)
        and isinstance(expr.operand.value, int)
        and not isinstance(expr.operand.value, bool)
    ):
        return -expr.operand.value if isinstance(expr.op, ast.USub) else expr.operand.value
    return None


def _eval_static_collection_call(expr: ast.Call) -> _StaticInit | None:
    """Recognize empty stdlib collection constructors such as ``set()`` or ``dict()``."""
    if expr.keywords:
        return None
    result: _StaticInit | None = None
    if isinstance(expr.func, ast.Name):
        func_name = expr.func.id
        if func_name in {"set", "list", "tuple"} and not expr.args:
            result = _CollectionInit(
                kind=func_name, items=frozenset(), min_len=0, max_len=0, exact_len=0
            )
        elif (func_name in {"dict", "Counter"} and not expr.args) or (
            func_name == "defaultdict" and len(expr.args) <= 1
        ):
            result = _DictInit(keys=frozenset(), min_len=0, max_len=0, exact_len=0)
    elif (
        isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id == "collections"
        and (
            (expr.func.attr == "Counter" and not expr.args)
            or (expr.func.attr == "defaultdict" and len(expr.args) <= 1)
        )
    ):
        result = _DictInit(keys=frozenset(), min_len=0, max_len=0, exact_len=0)
    return result


def _eval_static_collection(expr: ast.List | ast.Set | ast.Tuple) -> _CollectionInit | None:
    """Evaluate a literal list, set, or tuple into a ``_CollectionInit``."""
    if any(isinstance(elt, ast.Starred) for elt in expr.elts):
        return None
    if isinstance(expr, ast.List):
        kind = "list"
    elif isinstance(expr, ast.Set):
        kind = "set"
    else:
        kind = "tuple"
    items: set[tuple[str, _ConstScalar]] = set()
    item_counts: dict[tuple[str, _ConstScalar], int] = {}
    num_dynamic = 0
    for elt in expr.elts:
        ck = _constant_key(elt)
        if ck is None:
            num_dynamic += 1
            continue
        items.add(ck)
        if kind == "set":
            item_counts[ck] = 1
        else:
            item_counts[ck] = item_counts.get(ck, 0) + 1
    has_dynamic = num_dynamic > 0
    if kind == "set":
        if has_dynamic:
            min_len = max(len(items), 1)
            max_len = len(items) + num_dynamic
            exact_len: int | None = None
        else:
            min_len = max_len = len(items)
            exact_len = len(items)
    else:
        min_len = max_len = len(expr.elts)
        exact_len = len(expr.elts)
    return _CollectionInit(
        kind=kind,
        items=frozenset(items),
        min_len=min_len,
        max_len=max_len,
        exact_len=exact_len,
        item_counts=item_counts,
        has_dynamic_items=has_dynamic,
    )


def _eval_static_dict(expr: ast.Dict) -> _DictInit | None:
    """Evaluate a literal dict into a ``_DictInit`` when no ``**`` unpacking is present."""
    keys: set[tuple[str, _ConstScalar]] = set()
    key_inits: dict[tuple[str, _ConstScalar], _StaticInit] = {}
    num_dynamic = 0
    for key_expr, val_expr in zip(expr.keys, expr.values):
        if key_expr is None:
            return None
        ck = _constant_key(key_expr)
        if ck is None:
            num_dynamic += 1
            key_inits.clear()
            continue
        keys.add(ck)
        val_init = _eval_static_init(val_expr)
        if val_init is not None:
            key_inits[ck] = val_init
        else:
            key_inits.pop(ck, None)
    has_dynamic_keys = num_dynamic > 0
    if has_dynamic_keys:
        min_len = max(len(keys), 1)
        max_len = len(keys) + num_dynamic
        exact_len: int | None = None
    else:
        min_len = max_len = len(keys)
        exact_len = len(keys)
    return _DictInit(
        keys=frozenset(keys),
        min_len=min_len,
        max_len=max_len,
        exact_len=exact_len,
        key_inits=key_inits,
        has_dynamic_keys=has_dynamic_keys,
    )


def _eval_static_init(expr: ast.expr) -> _StaticInit | None:
    """Classify a variable's initial literal value before a loop."""
    result: _StaticInit | None = None
    if isinstance(expr, ast.Constant) and expr.value is None:
        result = _NoneInit()
    elif isinstance(expr, ast.Constant) and isinstance(expr.value, bool):
        result = _BoolInit(value=expr.value)
    elif (int_val := _eval_static_int_literal(expr)) is not None:
        result = _IntInit(value=int_val)
    elif isinstance(expr, (ast.List, ast.Set, ast.Tuple)):
        result = _eval_static_collection(expr)
    elif isinstance(expr, ast.Dict):
        result = _eval_static_dict(expr)
    elif isinstance(expr, ast.Call):
        result = _eval_static_collection_call(expr)
    return result


def _static_init_is_nonzero(init: _StaticInit) -> bool:
    """Return True if ``init`` represents a non-zero or non-empty baseline value."""
    if isinstance(init, _IntInit):
        return init.value != 0
    if isinstance(init, _BoolInit):
        return init.value
    if isinstance(init, (_CollectionInit, _DictInit)):
        return init.max_len > 0
    return False


def _eval_static_int(expr: ast.expr, static_init: Mapping[str, _StaticInit]) -> int | None:
    """Resolve an integer literal, constant variable, or ``len(<literal-var>)``."""
    lit = _eval_static_int_literal(expr)
    if lit is not None:
        return lit
    if isinstance(expr, ast.Name):
        init = static_init.get(expr.id)
        return init.value if isinstance(init, _IntInit) else None
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "len"
        and len(expr.args) == 1
        and not expr.keywords
    ):
        arg = expr.args[0]
        target_init = (
            static_init.get(arg.id) if isinstance(arg, ast.Name) else _eval_static_init(arg)
        )
        if isinstance(target_init, (_CollectionInit, _DictInit)):
            return target_init.exact_len
    return None


# --- Live Definitions & RNG Helper Propagation ---


def _copy_live_defs(defs: _LiveDefs) -> _LiveDefs:
    """Shallow-copy a live-definition map."""
    return dict(defs)


def _merge_live_defs(*maps: _LiveDefs) -> _LiveDefs:
    """Merge live function-definition maps by unioning candidate definitions per name."""
    out: dict[str, set[_FuncNode]] = {}
    for mapping in maps:
        for name, fnodes in mapping.items():
            if fnodes:
                out.setdefault(name, set()).update(fnodes)
    return {name: frozenset(fnodes) for name, fnodes in out.items()}


def _drop_names_from_defs(defs: _LiveDefs, names: frozenset[str]) -> _LiveDefs:
    """Return a copy of ``defs`` excluding ``names``."""
    if not names:
        return dict(defs)
    return {k: v for k, v in defs.items() if k not in names}


def _defs_grew(before: _LiveDefs, after: _LiveDefs) -> bool:
    """Return True if ``after`` contains any function definition absent from ``before``."""
    return any(bool(fnodes - before.get(name, frozenset())) for name, fnodes in after.items())


def _compute_rng_helpers(
    live_defs: _LiveDefs,
    rng_vars: frozenset[str],
    base_helpers: frozenset[str],
) -> frozenset[str]:
    """Compute transitive closure of helper functions capturing or calling an RNG."""
    if not live_defs or not (rng_vars or base_helpers):
        return base_helpers
    helpers: set[str] = set(base_helpers)
    changed = True
    while changed:
        changed = False
        for fname, fnodes in live_defs.items():
            if fname in helpers:
                continue
            for fnode in fnodes:
                reads, calls = _free_reads_and_calls(fnode)
                if (reads & rng_vars) or (calls & helpers):
                    helpers.add(fname)
                    changed = True
                    break
    return frozenset(helpers)


def _expr_uses_rng(
    expr: ast.AST,
    rng_vars: frozenset[str],
    rng_helpers: frozenset[str],
    aliases: _RandomAliases,
) -> bool:
    """Return True if ``expr`` references an RNG variable, RNG helper, or ``Random(...)``."""
    for node in ast.walk(expr):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in rng_vars:
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in rng_helpers
        ):
            return True
        if isinstance(node, ast.expr) and _is_random_instance_ctor(node, aliases):
            return True
    return False


def _aliases_grew(before: _RandomAliases, after: _RandomAliases) -> bool:
    """Return True if ``after`` introduces any ``random`` alias absent from ``before``."""
    return bool(
        (after.modules - before.modules)
        or (after.classes - before.classes)
        or (after.functions - before.functions)
    )


def _merge_states(*states: _ScopeState) -> _ScopeState:
    """Merge branch flow states conservatively for RNG and definition tracking."""
    first = states[0]
    defined = _union_strs(s.defined for s in states)
    rng_vars = _union_strs(s.rng_vars for s in states)
    live_defs = _merge_live_defs(*(s.live_defs for s in states))
    base_helpers = _union_strs(s.base_helpers for s in states)
    aliases = _RandomAliases(
        modules=_union_strs(s.random_aliases.modules for s in states),
        classes=_union_strs(s.random_aliases.classes for s in states),
        functions=_union_strs(s.random_aliases.functions for s in states),
    )
    common_init = {
        k: v
        for k, v in first.static_init.items()
        if all(s.static_init.get(k) == v for s in states[1:])
    }
    all_init_keys = _union_strs(frozenset(s.static_init.keys()) for s in states)
    tainted = set(_union_strs(s.tainted_baseline for s in states))
    for key in all_init_keys:
        if key not in common_init and any(
            key in s.defined
            and (key not in s.static_init or _static_init_is_nonzero(s.static_init[key]))
            for s in states
        ):
            tainted.add(key)
    proven_nonempty = first.proven_nonempty.intersection(*(s.proven_nonempty for s in states[1:]))
    proven_positive = first.proven_positive.intersection(*(s.proven_positive for s in states[1:]))
    return _ScopeState(
        defined=defined,
        rng_vars=rng_vars,
        live_defs=live_defs,
        base_helpers=base_helpers,
        random_aliases=aliases,
        static_init=common_init,
        proven_nonempty=proven_nonempty,
        proven_positive=proven_positive,
        tainted_baseline=frozenset(tainted),
    )


def _unwrap_named_expr(expr: ast.expr) -> ast.expr:
    """Unwrap nested ``:=`` expressions to their underlying value expression."""
    cur = expr
    while isinstance(cur, ast.NamedExpr):
        cur = cur.value
    return cur


def _name_alias_is_tainted(src_name: str, state: _ScopeState) -> bool:
    """Return True if copying ``src_name`` inherits a possibly non-zero/non-empty baseline."""
    if (
        src_name in state.tainted_baseline
        or src_name in state.proven_positive
        or src_name in state.proven_nonempty
    ):
        return True
    src_init = state.static_init.get(src_name)
    return isinstance(src_init, (_CollectionInit, _DictInit)) and _static_init_is_nonzero(src_init)


def _bind_target_value(
    target: ast.expr,
    value: ast.expr,
    state: _ScopeState,
    out: tuple[set[str], dict[str, _StaticInit], set[str]],
) -> None:
    """Propagate RNG taint and static initializers from ``value`` into ``target``."""
    tainted_rng, inits, self_mutated = out
    val = _unwrap_named_expr(value)
    if isinstance(target, ast.Name):
        if _is_rng_expr(val, state):
            tainted_rng.add(target.id)
            return
        evaluated = _eval_static_init(val)
        if evaluated is not None:
            inits[target.id] = evaluated
        elif isinstance(val, ast.Name) and isinstance(
            state.static_init.get(val.id), (_IntInit, _BoolInit, _NoneInit)
        ):
            inits[target.id] = state.static_init[val.id]
        elif (
            _static_truthiness(val) is True
            or (isinstance(val, ast.Name) and _name_alias_is_tainted(val.id, state))
            or target.id in _names_in_expr(val)
        ):
            self_mutated.add(target.id)
        return
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(val, (ast.Tuple, ast.List))
        and len(target.elts) == len(val.elts)
        and not any(isinstance(elt, ast.Starred) for elt in target.elts)
        and not any(isinstance(elt, ast.Starred) for elt in val.elts)
    ):
        for sub_tgt, sub_val in zip(target.elts, val.elts):
            _bind_target_value(sub_tgt, sub_val, state, out)


def _state_mutate_vars(state: _ScopeState, names: frozenset[str]) -> _ScopeState:
    """Invalidate static initializers and proven facts for in-place mutated variables."""
    if not names:
        return state
    return _ScopeState(
        defined=state.defined,
        rng_vars=state.rng_vars,
        live_defs=state.live_defs,
        base_helpers=state.base_helpers,
        random_aliases=state.random_aliases,
        static_init={k: v for k, v in state.static_init.items() if k not in names},
        proven_nonempty=state.proven_nonempty - names,
        proven_positive=state.proven_positive - names,
        tainted_baseline=state.tainted_baseline | names,
    )


def _state_assign_targets(
    state: _ScopeState,
    targets: Sequence[ast.expr],
    value: ast.expr,
) -> _ScopeState:
    """Update ``state`` after binding ``targets`` to ``value``."""
    sub_roots = _union_strs(_target_subscript_roots(tgt) for tgt in targets)
    cur = _state_mutate_vars(state, sub_roots)
    assigned = _union_strs(_target_plain_names(tgt) for tgt in targets)
    if not assigned:
        return cur
    tainted_rng: set[str] = set()
    inits: dict[str, _StaticInit] = {}
    self_mutated: set[str] = set()
    for tgt in targets:
        _bind_target_value(tgt, value, cur, (tainted_rng, inits, self_mutated))
    new_init = {k: v for k, v in cur.static_init.items() if k not in assigned}
    new_init.update(inits)
    return _ScopeState(
        defined=cur.defined | assigned,
        rng_vars=(cur.rng_vars - assigned) | frozenset(tainted_rng),
        live_defs=_drop_names_from_defs(cur.live_defs, assigned),
        base_helpers=cur.base_helpers - assigned,
        random_aliases=cur.random_aliases.without(assigned),
        static_init=new_init,
        proven_nonempty=cur.proven_nonempty - assigned,
        proven_positive=cur.proven_positive - assigned,
        tainted_baseline=(cur.tainted_baseline - assigned) | frozenset(self_mutated),
    )


def _state_drop_bindings(
    state: _ScopeState,
    names: frozenset[str],
    *,
    keep_defined: bool,
) -> _ScopeState:
    """Drop RNG/helper/init tracking for newly bound or deleted names."""
    if not names:
        return state
    return _ScopeState(
        defined=(state.defined | names) if keep_defined else (state.defined - names),
        rng_vars=state.rng_vars - names,
        live_defs=_drop_names_from_defs(state.live_defs, names),
        base_helpers=state.base_helpers - names,
        random_aliases=state.random_aliases.without(names),
        static_init={k: v for k, v in state.static_init.items() if k not in names},
        proven_nonempty=state.proven_nonempty - names,
        proven_positive=state.proven_positive - names,
        tainted_baseline=state.tainted_baseline - names,
    )


def _apply_named_exprs(node: ast.AST, state: _ScopeState) -> _ScopeState:
    """Apply ``:=`` bindings inside ``node`` without crossing into lambdas."""
    if isinstance(node, ast.Lambda):
        return state
    if isinstance(node, ast.NamedExpr):
        cur = _apply_named_exprs(node.value, state)
        return _state_assign_targets(cur, [node.target], node.value)
    cur = state
    for child in ast.iter_child_nodes(node):
        cur = _apply_named_exprs(child, cur)
    return cur


def _scan_rng_def_or_binding(
    stmt: ast.stmt,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState] | None:
    """Handle def/class/import/delete statements inside ``_scan_rng_stmts``."""
    aliases = state.random_aliases
    result: tuple[bool, _ScopeState] | None = None
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if any(
            _expr_uses_rng(expr, state.rng_vars, helpers, aliases)
            for expr in _func_header_exprs(stmt)
        ):
            result = (True, state)
        else:
            next_defs = _copy_live_defs(state.live_defs)
            next_defs[stmt.name] = frozenset({stmt})
            result = (
                False,
                _ScopeState(
                    defined=state.defined | {stmt.name},
                    rng_vars=state.rng_vars - {stmt.name},
                    live_defs=next_defs,
                    base_helpers=state.base_helpers - {stmt.name},
                    random_aliases=aliases.without(frozenset({stmt.name})),
                ),
            )
    elif isinstance(stmt, ast.ClassDef):
        header = (*stmt.decorator_list, *stmt.bases, *(kw.value for kw in stmt.keywords))
        if any(_expr_uses_rng(expr, state.rng_vars, helpers, aliases) for expr in header):
            result = (True, state)
        else:
            result = (False, _state_drop_bindings(state, frozenset({stmt.name}), keep_defined=True))
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
        result = (False, _state_apply_import(stmt, state))
    elif isinstance(stmt, ast.Delete):
        if any(_expr_uses_rng(t, state.rng_vars, helpers, aliases) for t in stmt.targets):
            result = (True, state)
        else:
            bound = frozenset(_bound_names_from_stmt(stmt))
            result = (False, _state_drop_bindings(state, bound, keep_defined=False))
    return result


def _scan_rng_stmts(stmts: Sequence[ast.stmt], state: _ScopeState) -> tuple[bool, _ScopeState]:
    """Return ``(uses_rng, exit_state)`` for statements directly owned by a loop."""
    cur = state
    for stmt in stmts:
        helpers = _compute_rng_helpers(cur.live_defs, cur.rng_vars, cur.base_helpers)
        handled = _scan_rng_def_or_binding(stmt, cur, helpers)
        if handled is not None:
            hit, cur = handled
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            hit, cur = _scan_rng_assign(stmt, cur, helpers)
        elif isinstance(stmt, _LOOP_NODE_TYPES):
            hit, cur = _scan_rng_nested_loop(stmt, cur, helpers)
        elif isinstance(stmt, (ast.If, ast.With, ast.AsyncWith, ast.Try)):
            hit, cur = _scan_rng_compound(stmt, cur, helpers)
        else:
            hit = _expr_uses_rng(stmt, cur.rng_vars, helpers, cur.random_aliases)
            if not hit:
                cur = _apply_named_exprs(stmt, cur)
        if hit:
            return True, cur
    return False, cur


def _ctor_args_use_rng(
    call: ast.Call,
    rng_vars: frozenset[str],
    helpers: frozenset[str],
    aliases: _RandomAliases,
) -> bool:
    """Return True if any argument passed to ``Random(...)`` itself uses an RNG."""
    args_and_kws: list[ast.expr] = [*call.args, *(kw.value for kw in call.keywords)]
    return any(_expr_uses_rng(expr, rng_vars, helpers, aliases) for expr in args_and_kws)


def _scan_rng_assign(
    stmt: ast.Assign | ast.AnnAssign,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan one assignment statement for RNG use and update ``rng_vars``."""
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    for tgt in targets:
        if _expr_uses_rng(tgt, state.rng_vars, helpers, state.random_aliases):
            return True, state
    value = stmt.value
    if value is None:
        return False, state
    if isinstance(value, ast.Call) and _is_random_instance_ctor(value, state.random_aliases):
        if _ctor_args_use_rng(value, state.rng_vars, helpers, state.random_aliases):
            return True, state
        return False, _state_assign_targets(state, targets, value)
    if _expr_uses_rng(value, state.rng_vars, helpers, state.random_aliases):
        return True, state
    cur = _apply_named_exprs(value, state)
    return False, _state_assign_targets(cur, targets, value)


def _scan_rng_nested_loop(
    stmt: _LoopNode,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan a nested loop inside an outer loop for direct RNG use."""
    if _stmts_contain_assert_in_scope(stmt.body):
        return False, state
    aliases = state.random_aliases
    header_exprs: list[ast.expr] = (
        [stmt.iter, stmt.target] if isinstance(stmt, (ast.For, ast.AsyncFor)) else [stmt.test]
    )
    if any(_expr_uses_rng(e, state.rng_vars, helpers, aliases) for e in header_exprs):
        return True, state
    inner_tgt = (
        _target_plain_names(stmt.target)
        if isinstance(stmt, (ast.For, ast.AsyncFor))
        else _EMPTY_STRS
    )
    body_in = _state_drop_bindings(state, inner_tgt, keep_defined=True)
    hit_b, body_out = _scan_rng_stmts(stmt.body, body_in)
    if hit_b:
        return True, body_out
    if (
        (body_out.rng_vars - body_in.rng_vars)
        or _defs_grew(body_in.live_defs, body_out.live_defs)
        or _aliases_grew(body_in.random_aliases, body_out.random_aliases)
    ):
        hit_b2, body_out = _scan_rng_stmts(stmt.body, _merge_states(body_in, body_out))
        if hit_b2:
            return True, body_out
    hit_o, else_out = _scan_rng_stmts(stmt.orelse, _merge_states(state, body_out))
    return (True, else_out) if hit_o else (False, _merge_states(state, body_out, else_out))


def _scan_rng_if(
    stmt: ast.If,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan an ``if`` statement inside a loop for direct RNG use."""
    if _expr_uses_rng(stmt.test, state.rng_vars, helpers, state.random_aliases):
        return True, state
    after_test = _apply_named_exprs(stmt.test, state)
    hit1, out1 = _scan_rng_stmts(stmt.body, after_test)
    if hit1:
        return True, out1
    hit2, out2 = _scan_rng_stmts(stmt.orelse, after_test)
    return (True, out2) if hit2 else (False, _merge_states(out1, out2))


def _scan_rng_with(
    stmt: ast.With | ast.AsyncWith,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan a ``with`` statement inside a loop for direct RNG use."""
    bound: set[str] = set()
    cur = state
    for item in stmt.items:
        if _expr_uses_rng(item.context_expr, cur.rng_vars, helpers, cur.random_aliases):
            return True, cur
        cur = _apply_named_exprs(item.context_expr, cur)
        if item.optional_vars is not None:
            if _expr_uses_rng(item.optional_vars, cur.rng_vars, helpers, cur.random_aliases):
                return True, cur
            cur = _apply_named_exprs(item.optional_vars, cur)
            bound.update(_target_plain_names(item.optional_vars))
    return _scan_rng_stmts(
        stmt.body,
        _state_drop_bindings(cur, frozenset(bound), keep_defined=True),
    )


def _scan_rng_compound(
    stmt: ast.If | ast.With | ast.AsyncWith | ast.Try,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan ``if``/``with``/``try`` inside a loop for direct RNG use."""
    if isinstance(stmt, ast.If):
        return _scan_rng_if(stmt, state, helpers)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _scan_rng_with(stmt, state, helpers)
    return _scan_rng_try(stmt, state)


def _scan_rng_try(stmt: ast.Try, state: _ScopeState) -> tuple[bool, _ScopeState]:
    """Scan an ``ast.Try`` statement inside a loop for RNG use."""
    hit_b, body_out = _scan_rng_stmts(stmt.body, state)
    if hit_b:
        return True, body_out
    h_in = _merge_states(state, body_out)
    exits: list[_ScopeState] = []
    if stmt.orelse:
        hit_o, o_out = _scan_rng_stmts(stmt.orelse, body_out)
        if hit_o:
            return True, o_out
        exits.append(o_out)
    else:
        exits.append(body_out)
    for handler in stmt.handlers:
        h_helpers = _compute_rng_helpers(h_in.live_defs, h_in.rng_vars, h_in.base_helpers)
        if handler.type is not None and _expr_uses_rng(
            handler.type, h_in.rng_vars, h_helpers, h_in.random_aliases
        ):
            return True, h_in
        drop = frozenset({handler.name}) if handler.name else _EMPTY_STRS
        hit_h, h_out = _scan_rng_stmts(
            handler.body, _state_drop_bindings(h_in, drop, keep_defined=True)
        )
        if hit_h:
            return True, h_out
        exits.append(h_out)
    if not stmt.handlers:
        exits.append(state)
    merged = _merge_states(*exits)
    return _scan_rng_stmts(stmt.finalbody, merged) if stmt.finalbody else (False, merged)


def _loop_uses_rng(loop_node: _LoopNode, state: _ScopeState) -> bool:
    """Return True if ``loop_node`` directly uses an RNG variable, helper, or constructor."""
    helpers = _compute_rng_helpers(state.live_defs, state.rng_vars, state.base_helpers)
    aliases = state.random_aliases
    header_exprs: list[ast.expr] = (
        [loop_node.iter, loop_node.target]
        if isinstance(loop_node, (ast.For, ast.AsyncFor))
        else [loop_node.test]
    )
    if any(_expr_uses_rng(e, state.rng_vars, helpers, aliases) for e in header_exprs):
        return True
    target_names = (
        _target_plain_names(loop_node.target)
        if isinstance(loop_node, (ast.For, ast.AsyncFor))
        else _EMPTY_STRS
    )
    body_in = _state_drop_bindings(state, target_names, keep_defined=True)
    hit, body_out = _scan_rng_stmts(loop_node.body, body_in)
    if hit:
        return True
    if (
        (body_out.rng_vars - body_in.rng_vars)
        or _defs_grew(body_in.live_defs, body_out.live_defs)
        or _aliases_grew(body_in.random_aliases, body_out.random_aliases)
    ):
        hit2, _ = _scan_rng_stmts(loop_node.body, _merge_states(body_in, body_out))
        return hit2
    return False


# --- Witness Collection & Positive Post-Loop Assertion Verification ---


def _eligible_loop_vars(loop_node: _LoopNode, state: _ScopeState) -> frozenset[str]:
    """Return pre-loop variables eligible to serve as reachability/coverage witnesses."""
    clobbered: set[str] = set()
    if isinstance(loop_node, (ast.For, ast.AsyncFor)):
        clobbered.update(_target_plain_names(loop_node.target))
        clobbered.update(_target_subscript_roots(loop_node.target))
    else:
        clobbered.update(_named_expr_targets_in_expr(loop_node.test))
    for stmt in loop_node.body:
        if isinstance(stmt, ast.Assign):
            rhs_names = _names_in_expr(stmt.value)
            for tgt in stmt.targets:
                clobbered.update(_target_plain_names(tgt) - rhs_names)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            rhs_names = _names_in_expr(stmt.value)
            clobbered.update(_target_plain_names(stmt.target) - rhs_names)
    return state.defined - state.rng_vars - frozenset(clobbered)


def _subscript_witness_from_target(
    target: ast.Subscript,
    eligible: frozenset[str],
) -> tuple[str | None, _SubscriptWitness | None]:
    """Extract root variable and optional constant-key subscript witness."""
    root = _subscript_root_name(target)
    if root not in eligible:
        return None, None
    if isinstance(target.value, ast.Name):
        ck = _constant_key(target.slice)
        if ck is not None:
            return root, _SubscriptWitness(name=root, key_type=ck[0], key_value=ck[1])
    return root, None


def _tags_from_literal_container(expr: ast.expr) -> list[tuple[str, _ConstScalar]]:
    """Extract constant scalar tags from a literal set/list/tuple."""
    if not isinstance(expr, (ast.Set, ast.List, ast.Tuple)):
        return []
    return [ck for elt in expr.elts if (ck := _constant_key(elt)) is not None]


def _record_dict_key_witnesses(root: str, expr: ast.expr, out: set[_WitnessToken]) -> None:
    """Record constant-key subscript witnesses from a literal ``ast.Dict`` expression."""
    if not isinstance(expr, ast.Dict):
        return
    for key_expr in expr.keys:
        if key_expr is not None and (ck := _constant_key(key_expr)) is not None:
            out.add(_SubscriptWitness(name=root, key_type=ck[0], key_value=ck[1]))


def _record_method_arg_witnesses(
    root: str,
    method: str,
    arg0: ast.expr,
    out: set[_WitnessToken],
) -> None:
    """Record constant tag/key witness tokens from a collection mutation method argument."""
    if method in {"add", "append"}:
        ck = _constant_key(arg0)
        if ck is not None:
            out.add(_TagWitness(name=root, key_type=ck[0], key_value=ck[1]))
    elif method in {"update", "extend"}:
        for key_type, key_val in _tags_from_literal_container(arg0):
            out.add(_TagWitness(name=root, key_type=key_type, key_value=key_val))
        _record_dict_key_witnesses(root, arg0, out)
    elif method == "setdefault":
        ck = _constant_key(arg0)
        if ck is not None:
            out.add(_SubscriptWitness(name=root, key_type=ck[0], key_value=ck[1]))


def _collect_method_witnesses_in_expr(
    node: ast.AST,
    eligible: frozenset[str],
    out: set[_WitnessToken],
) -> None:
    """Record mutating collection calls within one expression or simple statement."""
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)):
            continue
        method = sub.func.attr
        if method not in _WITNESS_MUTATION_METHODS:
            continue
        root = _subscript_root_name(sub.func.value)
        if root not in eligible:
            continue
        out.add(_VarWitness(root))
        if sub.args:
            _record_method_arg_witnesses(root, method, sub.args[0], out)


def _record_assign_witnesses(
    targets: Sequence[ast.expr],
    value: ast.expr,
    eligible: frozenset[str],
    *,
    in_branch: bool,
    out: set[_WitnessToken],
) -> None:
    """Record witness mutations from ``Assign`` or ``AnnAssign`` targets."""
    rhs_names = _names_in_expr(value)
    rhs_falsy = _static_truthiness(value) is False
    for tgt in targets:
        if isinstance(tgt, ast.Subscript):
            root, sub_tok = _subscript_witness_from_target(tgt, eligible)
            if root is not None:
                out.add(_VarWitness(root))
            if sub_tok is not None and not rhs_falsy:
                out.add(sub_tok)
            continue
        plain = _target_plain_names(tgt) & eligible
        if in_branch:
            if not rhs_falsy:
                for name in plain:
                    out.add(_VarWitness(name))
        else:
            for name in plain & rhs_names:
                out.add(_VarWitness(name))


def _is_noop_augassign(stmt: ast.AugAssign) -> bool:
    """Return True if an augmented assignment cannot increase a counter or collection."""
    if not isinstance(stmt.op, (ast.Add, ast.BitOr)):
        return True
    if isinstance(stmt.op, ast.Add):
        int_val = _eval_static_int_literal(stmt.value)
        if int_val is not None and int_val <= 0:
            return True
    return False


def _record_augassign_witnesses(
    stmt: ast.AugAssign,
    eligible: frozenset[str],
    out: set[_WitnessToken],
) -> None:
    """Record witness mutations from one non-no-op ``AugAssign`` statement."""
    if _is_noop_augassign(stmt):
        return
    if isinstance(stmt.target, ast.Name) and stmt.target.id in eligible:
        out.add(_VarWitness(stmt.target.id))
        if isinstance(stmt.op, (ast.BitOr, ast.Add)):
            for kt, kv in _tags_from_literal_container(stmt.value):
                out.add(_TagWitness(name=stmt.target.id, key_type=kt, key_value=kv))
        if isinstance(stmt.op, ast.BitOr):
            _record_dict_key_witnesses(stmt.target.id, stmt.value, out)
    elif isinstance(stmt.target, ast.Subscript):
        root, sub_tok = _subscript_witness_from_target(stmt.target, eligible)
        if root is not None:
            out.add(_VarWitness(root))
        if sub_tok is not None:
            out.add(sub_tok)


def _record_direct_stmt_witnesses(
    stmt: ast.stmt,
    eligible: frozenset[str],
    *,
    in_branch: bool,
    out: set[_WitnessToken],
) -> None:
    """Record direct witness mutations from one statement without recursing into child blocks."""
    if isinstance(stmt, ast.AugAssign):
        _record_augassign_witnesses(stmt, eligible, out)
    elif isinstance(stmt, ast.Assign):
        _record_assign_witnesses(stmt.targets, stmt.value, eligible, in_branch=in_branch, out=out)
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        _record_assign_witnesses([stmt.target], stmt.value, eligible, in_branch=in_branch, out=out)

    headers = _compound_header_exprs(stmt)
    if headers is None:
        _collect_method_witnesses_in_expr(stmt, eligible, out)
    else:
        for expr in headers:
            _collect_method_witnesses_in_expr(expr, eligible, out)


def _child_blocks_with_branch_flags(
    stmt: ast.stmt,
    *,
    branch_flag: bool,
) -> list[tuple[list[ast.stmt], bool]]:
    """Return ``(child_stmts, child_in_branch)`` pairs for compound statements."""
    if isinstance(stmt, ast.If):
        return [(stmt.body, True), (stmt.orelse, True)]
    if isinstance(stmt, _LOOP_NODE_TYPES):
        return [(stmt.body, branch_flag), (stmt.orelse, True)]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [(stmt.body, branch_flag)]
    if isinstance(stmt, ast.Try):
        return [
            (stmt.body, True),
            *((h.body, True) for h in stmt.handlers),
            (stmt.orelse, True),
            (stmt.finalbody, branch_flag),
        ]
    return []


def _collect_witnesses(
    stmts: Sequence[ast.stmt],
    eligible: frozenset[str],
    *,
    in_branch: bool,
    exclude_ids: frozenset[int] = _EMPTY_INTS,
) -> set[_WitnessToken]:
    """Collect witness tokens mutated inside ``stmts`` (skipping excluded statement IDs)."""
    out: set[_WitnessToken] = set()
    if not eligible:
        return out

    def scan(block: Sequence[ast.stmt], *, branch_flag: bool) -> None:
        for stmt in block:
            if id(stmt) in exclude_ids or isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
                continue
            _record_direct_stmt_witnesses(stmt, eligible, in_branch=branch_flag, out=out)
            for child_block, child_flag in _child_blocks_with_branch_flags(
                stmt, branch_flag=branch_flag
            ):
                scan(child_block, branch_flag=child_flag)

    scan(stmts, branch_flag=in_branch)
    return out


def _initial_floor_for_var(name: str, env: _PostLoopEnv) -> int | None:
    """Return known pre-loop numeric/length baseline for a variable, or None if unbounded."""
    init = env.pre_static_init.get(name)
    if isinstance(init, _IntInit):
        return init.value
    if isinstance(init, (_CollectionInit, _DictInit)):
        return init.max_len
    if isinstance(init, (_BoolInit, _NoneInit)):
        return None
    if name in env.pre_proven_positive or name in env.pre_proven_nonempty:
        return None
    return 0


def _initial_floor_for_subscript(token: _SubscriptWitness, env: _PostLoopEnv) -> int | None:
    """Return known pre-loop baseline for a subscript witness, or None if unbounded."""
    init = env.pre_static_init.get(token.name)
    if isinstance(init, _DictInit):
        ck = (token.key_type, token.key_value)
        if ck in init.keys:
            val_init = init.key_inits.get(ck)
            if isinstance(val_init, _IntInit):
                return val_init.value
            if isinstance(val_init, (_CollectionInit, _DictInit)):
                return val_init.max_len
            return None
        return None if init.has_dynamic_keys else 0
    if init is None:
        return None if token.name in env.pre_proven_nonempty else 0
    return None


def _initial_floor_for_tag(token: _TagWitness, env: _PostLoopEnv) -> int | None:
    """Return known pre-loop occurrence count for a tag witness, or None if unbounded."""
    init = env.pre_static_init.get(token.name)
    if isinstance(init, _CollectionInit):
        if init.has_dynamic_items:
            return None
        return init.item_counts.get((token.key_type, token.key_value), 0)
    if init is None:
        return None if token.name in env.pre_proven_nonempty else 0
    return None


def _initial_floor_for_token(token: _WitnessToken, env: _PostLoopEnv) -> int | None:
    """Return known pre-loop numeric/length baseline for ``token``, or None when unbounded."""
    if token.name in env.tainted_baseline:
        return None
    if isinstance(token, _VarWitness):
        return _initial_floor_for_var(token.name, env)
    if isinstance(token, _SubscriptWitness):
        return _initial_floor_for_subscript(token, env)
    return _initial_floor_for_tag(token, env)


def _key_maybe_present_at_init(token: _SubscriptWitness, env: _PostLoopEnv) -> bool:
    """Return True if a constant key might already exist in ``token.name`` before the loop."""
    if token.name in env.tainted_baseline:
        return True
    init = env.pre_static_init.get(token.name)
    if isinstance(init, _DictInit):
        return init.has_dynamic_keys or (token.key_type, token.key_value) in init.keys
    if init is None:
        return token.name in env.pre_proven_nonempty
    return True


def _subscript_already_truthy_at_init(token: _SubscriptWitness, env: _PostLoopEnv) -> bool:
    """Return True if a subscript witness was statically truthy/unknown before the loop."""
    init = env.pre_static_init.get(token.name)
    if isinstance(init, _DictInit):
        ck = (token.key_type, token.key_value)
        if ck in init.keys:
            val_init = init.key_inits.get(ck)
            return val_init is None or _static_init_is_nonzero(val_init)
        return init.has_dynamic_keys
    return token.name in env.pre_proven_nonempty if init is None else True


def _token_already_truthy_at_init(token: _WitnessToken, env: _PostLoopEnv) -> bool:
    """Return True if ``token`` was statically already truthy/present before the loop."""
    if token.name in env.tainted_baseline:
        return True
    init = env.pre_static_init.get(token.name)
    if isinstance(token, _VarWitness):
        return (
            token.name in env.pre_proven_positive
            or token.name in env.pre_proven_nonempty
            or (init is not None and _static_init_is_nonzero(init))
        )
    if isinstance(token, _SubscriptWitness):
        return _subscript_already_truthy_at_init(token, env)
    if isinstance(init, _CollectionInit):
        return init.has_dynamic_items or (token.key_type, token.key_value) in init.items
    return token.name in env.pre_proven_nonempty if init is None else True


def _token_value_init(token: _WitnessToken, env: _PostLoopEnv) -> _StaticInit | None:
    """Return the pre-loop ``_StaticInit`` of ``token`` when directly known."""
    init = env.pre_static_init.get(token.name)
    if isinstance(token, _VarWitness):
        return init
    if isinstance(token, _SubscriptWitness) and isinstance(init, _DictInit):
        return init.key_inits.get((token.key_type, token.key_value))
    return None


def _token_len_is_exact(token: _WitnessToken, env: _PostLoopEnv) -> bool:
    """Return True if ``len(token)`` has an exact pre-loop baseline rather than a range."""
    val_init = _token_value_init(token, env)
    if isinstance(val_init, (_CollectionInit, _DictInit)):
        return val_init.exact_len is not None
    return True


def _token_is_live(token: _WitnessToken, env: _PostLoopEnv) -> bool:
    """Return True if ``token`` has not been clobbered before the assertion."""
    if isinstance(token, _VarWitness):
        return token.name in env.live_vars
    if isinstance(token, _SubscriptWitness):
        return token in env.live_subscripts
    return token in env.live_tags


def _resolve_name_metric(name: str, env: _PostLoopEnv) -> tuple[_WitnessToken | None, bool]:
    """Resolve one bare variable reference to a live witness token."""
    if name in env.len_aliases:
        tok = env.len_aliases[name]
        return (tok, True) if _token_is_live(tok, env) else (None, False)
    if name in env.var_aliases:
        tok = env.var_aliases[name]
        return (tok, False) if _token_is_live(tok, env) else (None, False)
    tok = _VarWitness(name)
    return (tok, False) if _token_is_live(tok, env) else (None, False)


def _resolve_call_metric(call: ast.Call, env: _PostLoopEnv) -> tuple[_WitnessToken | None, bool]:
    """Resolve ``len(w)`` or ``w.count(tag)`` to a live witness token."""
    if len(call.args) != 1 or call.keywords:
        return None, False
    if isinstance(call.func, ast.Name) and call.func.id == "len":
        inner, _ = _resolve_metric_token(call.args[0], env)
        return (inner, True) if inner is not None else (None, False)
    if (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "count"
        and isinstance(call.func.value, ast.Name)
    ):
        ck = _constant_key(call.args[0])
        if ck is not None:
            tag_tok = _TagWitness(name=call.func.value.id, key_type=ck[0], key_value=ck[1])
            if _token_is_live(tag_tok, env):
                return tag_tok, True
    return None, False


def _resolve_metric_token(expr: ast.expr, env: _PostLoopEnv) -> tuple[_WitnessToken | None, bool]:
    """Resolve ``expr`` to ``(witness_token, is_len_metric)`` if it measures a live witness."""
    if isinstance(expr, ast.Name):
        return _resolve_name_metric(expr.id, env)
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name):
        ck = _constant_key(expr.slice)
        if ck is not None:
            sub_tok = _SubscriptWitness(name=expr.value.id, key_type=ck[0], key_value=ck[1])
            if _token_is_live(sub_tok, env):
                return sub_tok, False
    if isinstance(expr, ast.Call):
        return _resolve_call_metric(expr, env)
    return None, False


def _expr_is_known_positive_count(expr: ast.expr, env: _PostLoopEnv) -> bool:
    """Return True if ``expr`` is statically positive or previously asserted positive."""
    val = _eval_static_int(expr, env.static_init)
    if val is not None:
        return val > 0
    if isinstance(expr, ast.Name) and expr.id in env.proven_positive:
        return True
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "len"
        and len(expr.args) == 1
        and not expr.keywords
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in env.proven_nonempty
    )


def _numeric_compare_proves_positive(
    floor: int,
    op: ast.cmpop,
    bound: ast.expr,
    env: _PostLoopEnv,
    *,
    allow_neq: bool,
) -> bool:
    """Return True if a numeric comparison against ``bound`` proves growth above ``floor``."""
    num = _eval_static_int(bound, env.static_init)
    if isinstance(op, ast.Gt):
        return (
            num >= floor
            if num is not None
            else (floor == 0 and _expr_is_known_positive_count(bound, env))
        )
    if isinstance(op, (ast.GtE, ast.Eq)):
        return (
            num > floor
            if num is not None
            else (floor == 0 and _expr_is_known_positive_count(bound, env))
        )
    if isinstance(op, ast.NotEq) and allow_neq:
        return num is not None and num == floor
    return False


def _empty_container_neq_proves_positive(
    val_init: _CollectionInit | _DictInit,
    floor: int,
    bound: ast.expr,
) -> bool:
    """Return True if ``container != <empty same-kind container>`` proves non-emptiness."""
    if floor != 0:
        return False
    bound_init = _eval_static_init(bound)
    if isinstance(val_init, _CollectionInit):
        return (
            isinstance(bound_init, _CollectionInit)
            and bound_init.kind == val_init.kind
            and bound_init.exact_len == 0
        )
    return isinstance(bound_init, _DictInit) and bound_init.exact_len == 0


def _comparison_proves_positive(
    token: _WitnessToken,
    op: ast.cmpop,
    bound: ast.expr,
    env: _PostLoopEnv,
    *,
    is_len_metric: bool,
) -> bool:
    """Return True if ``token <op> bound`` proves strictly positive growth above init floor."""
    floor = _initial_floor_for_token(token, env)
    if floor is None:
        return False
    if isinstance(token, _VarWitness) and token.name in _names_in_expr(bound):
        return False
    if is_len_metric:
        return _numeric_compare_proves_positive(
            floor, op, bound, env, allow_neq=_token_len_is_exact(token, env)
        )
    val_init = _token_value_init(token, env)
    if isinstance(val_init, (_CollectionInit, _DictInit)):
        return isinstance(op, ast.NotEq) and _empty_container_neq_proves_positive(
            val_init, floor, bound
        )
    return _numeric_compare_proves_positive(
        floor,
        op,
        bound,
        env,
        allow_neq=isinstance(val_init, _IntInit),
    )


def _flip_cmp_op(op: ast.cmpop) -> ast.cmpop | None:
    """Flip an inequality/equality operator when the metric appears on the right-hand side."""
    if isinstance(op, ast.Lt):
        return ast.Gt()
    if isinstance(op, ast.LtE):
        return ast.GtE()
    if isinstance(op, ast.Gt):
        return ast.Lt()
    if isinstance(op, ast.GtE):
        return ast.LtE()
    if isinstance(op, (ast.Eq, ast.NotEq)):
        return op
    return None


def _is_set_expr(expr: ast.expr) -> bool:
    """Return True if ``expr`` statically evaluates to a set literal or empty ``set()``."""
    lit_init = _eval_static_init(expr)
    return isinstance(lit_init, _CollectionInit) and lit_init.kind == "set"


def _is_nonempty_membership_lhs(expr: ast.expr) -> bool:
    """Return True if ``expr`` is a constant that cannot match empty ``str`` or ``bytes``."""
    if isinstance(expr, ast.Constant):
        if isinstance(expr.value, (str, bytes)):
            return len(expr.value) > 0
        return True
    return _eval_static_int_literal(expr) is not None


def _check_in_membership_witness(
    lhs: ast.expr,
    rhs: ast.Name,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Record tag, subscript, and container witnesses proven by ``lhs in rhs``."""
    ck = _constant_key(lhs)
    if ck is not None:
        tag_tok = _TagWitness(name=rhs.id, key_type=ck[0], key_value=ck[1])
        if _token_is_live(tag_tok, env) and not _token_already_truthy_at_init(tag_tok, env):
            out.add(tag_tok)
        sub_tok = _SubscriptWitness(name=rhs.id, key_type=ck[0], key_value=ck[1])
        if _token_is_live(sub_tok, env) and not _key_maybe_present_at_init(sub_tok, env):
            out.add(sub_tok)
    var_tok = _VarWitness(rhs.id)
    proves_nonempty = _is_nonempty_membership_lhs(lhs) or isinstance(
        env.pre_static_init.get(rhs.id), (_CollectionInit, _DictInit)
    )
    if (
        proves_nonempty
        and _token_is_live(var_tok, env)
        and not _token_already_truthy_at_init(var_tok, env)
    ):
        out.add(var_tok)


def _check_membership_and_set_compare(
    lhs: ast.expr,
    op: ast.cmpop,
    rhs: ast.expr,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Detect ``'tag' in seen``, ``seen == {'a', 'b'}``, and set superset comparisons."""
    if isinstance(op, ast.In) and isinstance(rhs, ast.Name):
        _check_in_membership_witness(lhs, rhs, env, out)
    if isinstance(op, ast.Eq):
        if isinstance(lhs, ast.Name):
            _record_eq_container_match(lhs.id, rhs, env, out)
        if isinstance(rhs, ast.Name):
            _record_eq_container_match(rhs.id, lhs, env, out)
    elif isinstance(op, (ast.GtE, ast.Gt)) and isinstance(lhs, ast.Name) and _is_set_expr(rhs):
        _record_set_superset_match(lhs.id, rhs, env, out, strict=isinstance(op, ast.Gt))
    elif isinstance(op, (ast.LtE, ast.Lt)) and isinstance(rhs, ast.Name) and _is_set_expr(lhs):
        _record_set_superset_match(rhs.id, lhs, env, out, strict=isinstance(op, ast.Lt))


def _record_set_superset_match(
    name: str,
    literal_expr: ast.expr,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
    *,
    strict: bool,
) -> None:
    """Record witnesses proven by ``name >= {'a'}``, ``name > set()``, or ``issuperset``."""
    lit_init = _eval_static_init(literal_expr)
    if not isinstance(lit_init, _CollectionInit):
        return
    for kt, kv in lit_init.items:
        tag_tok = _TagWitness(name=name, key_type=kt, key_value=kv)
        if _token_is_live(tag_tok, env) and not _token_already_truthy_at_init(tag_tok, env):
            out.add(tag_tok)
    var_tok = _VarWitness(name)
    floor = _initial_floor_for_token(var_tok, env)
    if not _token_is_live(var_tok, env) or floor is None:
        return
    if lit_init.kind == "set":
        min_len = lit_init.min_len
    else:
        min_len = max(len(lit_init.items), 1 if lit_init.min_len > 0 else 0)
    if (strict and min_len >= floor) or (not strict and min_len > floor):
        out.add(var_tok)


def _record_eq_dict_match(
    name: str,
    lit_init: _DictInit,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Record subscript witnesses proven by ``name == <literal dict>``."""
    for kt, kv in lit_init.keys:
        sub_tok = _SubscriptWitness(name=name, key_type=kt, key_value=kv)
        if not _token_is_live(sub_tok, env):
            continue
        val_init = lit_init.key_inits.get((kt, kv))
        if isinstance(val_init, _IntInit):
            sub_floor = _initial_floor_for_token(sub_tok, env)
            if sub_floor is not None and val_init.value > sub_floor:
                out.add(sub_tok)
        elif not _key_maybe_present_at_init(sub_tok, env) and (
            val_init is None or _static_init_is_nonzero(val_init)
        ):
            out.add(sub_tok)


def _record_eq_container_match(
    name: str,
    literal_expr: ast.expr,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Record witnesses proven by ``name == <non-empty literal container>``."""
    lit_init = _eval_static_init(literal_expr)
    if not isinstance(lit_init, (_CollectionInit, _DictInit)) or lit_init.min_len <= 0:
        return
    var_tok = _VarWitness(name)
    floor = _initial_floor_for_token(var_tok, env)
    if _token_is_live(var_tok, env) and floor is not None and lit_init.min_len > floor:
        out.add(var_tok)
    if isinstance(lit_init, _CollectionInit):
        for (kt, kv), count in lit_init.item_counts.items():
            tag_tok = _TagWitness(name=name, key_type=kt, key_value=kv)
            tag_floor = _initial_floor_for_token(tag_tok, env)
            if _token_is_live(tag_tok, env) and tag_floor is not None and count > tag_floor:
                out.add(tag_tok)
        return
    _record_eq_dict_match(name, lit_init, env, out)


def _check_compare_witnesses(
    expr: ast.Compare,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Collect witness tokens positively asserted by a comparison chain."""
    operands: list[ast.expr] = [expr.left, *expr.comparators]
    for idx, op in enumerate(expr.ops):
        lhs = operands[idx]
        rhs = operands[idx + 1]
        if isinstance(op, ast.Is) and isinstance(rhs, ast.Constant) and rhs.value is True:
            tok, _ = _resolve_metric_token(lhs, env)
            if tok is not None and not _token_already_truthy_at_init(tok, env):
                out.add(tok)
        if isinstance(op, ast.Is) and isinstance(lhs, ast.Constant) and lhs.value is True:
            tok, _ = _resolve_metric_token(rhs, env)
            if tok is not None and not _token_already_truthy_at_init(tok, env):
                out.add(tok)

        lhs_tok, lhs_is_len = _resolve_metric_token(lhs, env)
        if lhs_tok is not None and _comparison_proves_positive(
            lhs_tok, op, rhs, env, is_len_metric=lhs_is_len
        ):
            out.add(lhs_tok)

        flipped = _flip_cmp_op(op)
        rhs_tok, rhs_is_len = _resolve_metric_token(rhs, env)
        if (
            rhs_tok is not None
            and flipped is not None
            and _comparison_proves_positive(rhs_tok, flipped, lhs, env, is_len_metric=rhs_is_len)
        ):
            out.add(rhs_tok)

        _check_membership_and_set_compare(lhs, op, rhs, env, out)


def _extract_dict_values_gen(call: ast.Call) -> tuple[str, str, ast.expr] | None:
    """Extract ``(dict_name, loop_var, elt)`` from ``all(<elt> for <var> in <d>.values())``."""
    if len(call.args) != 1 or not isinstance(call.args[0], ast.GeneratorExp):
        return None
    gen = call.args[0]
    if len(gen.generators) != 1 or gen.generators[0].ifs:
        return None
    comp = gen.generators[0]
    if (
        isinstance(comp.target, ast.Name)
        and isinstance(comp.iter, ast.Call)
        and isinstance(comp.iter.func, ast.Attribute)
        and comp.iter.func.attr == "values"
        and isinstance(comp.iter.func.value, ast.Name)
        and not comp.iter.args
        and not comp.iter.keywords
    ):
        return comp.iter.func.value.id, comp.target.id, gen.elt
    return None


def _check_all_values_positive_call(
    call: ast.Call,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Recognize ``all(v > 0 for v in counts.values())`` when ``counts`` is known non-empty."""
    parsed = _extract_dict_values_gen(call)
    if parsed is None:
        return
    dict_name, loop_var, elt = parsed
    probe_env = _PostLoopEnv(
        live_vars=frozenset({loop_var}),
        live_subscripts=frozenset(),
        live_tags=frozenset(),
        var_aliases={},
        len_aliases={},
        static_init={k: v for k, v in env.static_init.items() if k != loop_var},
        proven_nonempty=env.proven_nonempty - {loop_var},
        proven_positive=env.proven_positive - {loop_var},
    )
    if _VarWitness(loop_var) not in _collect_positive_witnesses_in_expr(elt, probe_env):
        return
    if dict_name in env.tainted_baseline:
        return
    init = env.pre_static_init.get(dict_name)
    if dict_name not in env.shrunk_dicts and isinstance(init, _DictInit) and init.min_len > 0:
        for kt, kv in init.keys:
            sub_tok = _SubscriptWitness(name=dict_name, key_type=kt, key_value=kv)
            val_init = init.key_inits.get((kt, kv))
            if (
                _token_is_live(sub_tok, env)
                and isinstance(val_init, _IntInit)
                and val_init.value == 0
            ):
                out.add(sub_tok)
    elif dict_name in env.proven_nonempty:
        var_tok = _VarWitness(dict_name)
        if _token_is_live(var_tok, env) and not _token_already_truthy_at_init(var_tok, env):
            out.add(var_tok)


def _check_any_call_witness(arg: ast.expr, env: _PostLoopEnv, out: set[_WitnessToken]) -> None:
    """Recognize ``any(w)`` or ``any(... for x in w)`` as proving ``w`` non-empty."""
    if isinstance(arg, ast.GeneratorExp) and len(arg.generators) == 1:
        iter_expr = arg.generators[0].iter
        if isinstance(iter_expr, ast.Name):
            var_tok = _VarWitness(iter_expr.id)
            if _token_is_live(var_tok, env) and not _token_already_truthy_at_init(var_tok, env):
                out.add(var_tok)
        return
    tok, _ = _resolve_metric_token(arg, env)
    if tok is not None and not _token_already_truthy_at_init(tok, env):
        out.add(tok)


def _check_call_witnesses(
    call: ast.Call,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Collect witnesses proven by ``bool(w)``, ``len(w)``, ``any(...)``, ``issuperset(...)``."""
    if len(call.args) != 1 or call.keywords:
        return
    if isinstance(call.func, ast.Name):
        if call.func.id in {"bool", "len"}:
            tok, _ = _resolve_metric_token(call.args[0], env)
            if tok is not None and not _token_already_truthy_at_init(tok, env):
                out.add(tok)
        elif call.func.id == "any":
            _check_any_call_witness(call.args[0], env, out)
        elif call.func.id == "all":
            _check_all_values_positive_call(call, env, out)
    elif (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "issuperset"
        and isinstance(call.func.value, ast.Name)
    ):
        _record_set_superset_match(call.func.value.id, call.args[0], env, out, strict=False)


def _collect_positive_witnesses_in_expr(
    expr: ast.expr,
    env: _PostLoopEnv,
) -> set[_WitnessToken]:
    """Return witness tokens positively proven by ``assert <expr>``."""
    out: set[_WitnessToken] = set()
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        cur_env = env
        for val in expr.values:
            found = _collect_positive_witnesses_in_expr(val, cur_env)
            out.update(found)
            extra_pos, extra_nonempty, _ = _proven_vars_from_assert(val, cur_env.static_init)
            newly_nonempty = extra_nonempty | frozenset(
                t.name for t in found if isinstance(t, _VarWitness)
            )
            if extra_pos or newly_nonempty:
                cur_env = replace(
                    cur_env,
                    proven_nonempty=cur_env.proven_nonempty | newly_nonempty,
                    proven_positive=cur_env.proven_positive | extra_pos,
                )
        return out

    if isinstance(expr, ast.Compare):
        _check_compare_witnesses(expr, env, out)
        return out

    if isinstance(expr, ast.Call):
        _check_call_witnesses(expr, env, out)
        return out

    tok, _ = _resolve_metric_token(expr, env)
    if tok is not None and not _token_already_truthy_at_init(tok, env):
        out.add(tok)
    return out


def _invalidate_post_loop_env(
    env: _PostLoopEnv,
    names: frozenset[str],
    *,
    propagate_aliases: bool = True,
) -> _PostLoopEnv:
    """Drop witnesses, aliases, static inits, and proven facts affected by ``names``."""
    if not names:
        return env
    effective = (
        names | frozenset(env.var_aliases[k].name for k in names if k in env.var_aliases)
        if propagate_aliases
        else names
    )
    return replace(
        env,
        live_vars=env.live_vars - effective,
        live_subscripts=frozenset(s for s in env.live_subscripts if s.name not in effective),
        live_tags=frozenset(t for t in env.live_tags if t.name not in effective),
        var_aliases={
            k: v
            for k, v in env.var_aliases.items()
            if k not in effective and v.name not in effective
        },
        len_aliases={
            k: v
            for k, v in env.len_aliases.items()
            if k not in effective and v.name not in effective
        },
        static_init={k: v for k, v in env.static_init.items() if k not in effective},
        proven_nonempty=env.proven_nonempty - effective,
        proven_positive=env.proven_positive - effective,
    )


def _merge_post_loop_envs(env1: _PostLoopEnv, env2: _PostLoopEnv) -> _PostLoopEnv:
    """Intersect two post-loop branch environments so mutations on either path invalidate."""
    return replace(
        env1,
        live_vars=env1.live_vars & env2.live_vars,
        live_subscripts=env1.live_subscripts & env2.live_subscripts,
        live_tags=env1.live_tags & env2.live_tags,
        var_aliases={k: v for k, v in env1.var_aliases.items() if env2.var_aliases.get(k) == v},
        len_aliases={k: v for k, v in env1.len_aliases.items() if env2.len_aliases.get(k) == v},
        static_init={k: v for k, v in env1.static_init.items() if env2.static_init.get(k) == v},
        proven_nonempty=env1.proven_nonempty & env2.proven_nonempty,
        proven_positive=env1.proven_positive & env2.proven_positive,
    )


def _update_post_loop_env_for_assign(
    targets: Sequence[ast.expr],
    value: ast.expr,
    env: _PostLoopEnv,
) -> _PostLoopEnv:
    """Track simple post-loop aliases and drop overwritten or subscript-mutated witnesses."""
    sub_roots = _union_strs(_target_subscript_roots(t) for t in targets)
    assigned = _union_strs(_target_plain_names(t) for t in targets)
    after_sub = _invalidate_post_loop_env(env, sub_roots, propagate_aliases=True)
    dropped = _invalidate_post_loop_env(after_sub, assigned, propagate_aliases=False)
    if len(assigned) != 1:
        return dropped
    only_name = next(iter(assigned))
    new_var_aliases = dict(dropped.var_aliases)
    new_len_aliases = dict(dropped.len_aliases)
    new_init = dict(dropped.static_init)
    tok, is_len = _resolve_metric_token(value, env)
    if tok is not None and _token_is_live(tok, dropped):
        if is_len:
            new_len_aliases[only_name] = tok
        else:
            new_var_aliases[only_name] = tok
    else:
        lit_init = _eval_static_init(value)
        if lit_init is not None:
            new_init[only_name] = lit_init
    return replace(
        dropped,
        var_aliases=new_var_aliases,
        len_aliases=new_len_aliases,
        static_init=new_init,
    )


def _apply_post_loop_assert(
    stmt: ast.Assert,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> _PostLoopEnv:
    """Record positive witnesses and proven non-empty/positive vars from one post-loop assert."""
    mutated = _mutated_call_roots_in_expr(stmt) | _named_expr_targets_in_expr(stmt)
    cur = _invalidate_post_loop_env(cur, mutated)
    proven.update(_collect_positive_witnesses_in_expr(stmt.test, cur))
    extra_pos, extra_nonempty, _ = _proven_vars_from_assert(stmt.test, cur.static_init)
    if not (extra_pos or extra_nonempty):
        return cur
    return replace(
        cur,
        proven_nonempty=cur.proven_nonempty | extra_nonempty,
        proven_positive=cur.proven_positive | extra_pos,
    )


def _scan_post_loop_try(
    stmt: ast.Try,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> tuple[_PostLoopEnv, bool]:
    """Scan unconditional parts of a post-loop ``ast.Try`` and invalidate mutated witnesses."""
    if not stmt.handlers:
        b_proven, cur, b_silent = _scan_post_loop_must_assert(stmt.body, cur)
        proven.update(b_proven)
        f_proven, cur, f_silent = _scan_post_loop_must_assert(stmt.finalbody, cur)
        proven.update(f_proven)
        return cur, (b_silent or f_silent)

    handler_bodies = [s for h in stmt.handlers for s in h.body]
    mutated = (
        _all_mutated_names_in_stmts(stmt.body)
        | _all_mutated_names_in_stmts(stmt.orelse)
        | _all_mutated_names_in_stmts(handler_bodies)
        | frozenset(h.name for h in stmt.handlers if h.name)
        | _union_strs(
            _mutated_call_roots_in_expr(h.type) | _named_expr_targets_in_expr(h.type)
            for h in stmt.handlers
            if h.type is not None
        )
    )
    cur = _invalidate_post_loop_env(cur, mutated)
    f_proven, cur, f_silent = _scan_post_loop_must_assert(stmt.finalbody, cur)
    proven.update(f_proven)
    may_exit = (
        f_silent
        or _stmts_contain_loop_exit(stmt.body)
        or _stmts_contain_loop_exit(stmt.orelse)
        or _stmts_contain_loop_exit(handler_bodies)
    )
    return cur, may_exit


def _scan_post_loop_if(
    stmt: ast.If,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> tuple[_PostLoopEnv, bool]:
    """Scan a post-loop ``if`` statement, propagating branch mutations and exits."""
    cur = _invalidate_post_loop_env(
        cur,
        _mutated_call_roots_in_expr(stmt.test) | _named_expr_targets_in_expr(stmt.test),
    )
    if not stmt.orelse:
        if _stmts_contain_loop_exit(stmt.body):
            return cur, True
        return _invalidate_post_loop_env(cur, _all_mutated_names_in_stmts(stmt.body)), False
    b_proven, cur_b, b_silent = _scan_post_loop_must_assert(stmt.body, cur)
    e_proven, cur_e, e_silent = _scan_post_loop_must_assert(stmt.orelse, cur)
    proven.update(b_proven & e_proven)
    return _merge_post_loop_envs(cur_b, cur_e), (b_silent or e_silent)


def _scan_post_loop_with(
    stmt: ast.With | ast.AsyncWith,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> tuple[_PostLoopEnv, bool]:
    """Scan a post-loop ``with`` statement after invalidating header bindings and mutations."""
    header_mutated = _stmt_direct_mutated_names(stmt)
    cur = _invalidate_post_loop_env(cur, header_mutated)
    sub_proven, cur, sub_silent = _scan_post_loop_must_assert(stmt.body, cur)
    proven.update(sub_proven)
    return cur, sub_silent


def _scan_post_loop_simple(
    stmt: ast.stmt,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> _PostLoopEnv:
    """Apply one non-branching post-loop statement to ``cur`` and ``proven``."""
    if isinstance(stmt, ast.Assert):
        return _apply_post_loop_assert(stmt, cur, proven)
    if isinstance(stmt, ast.Assign):
        cur = _invalidate_post_loop_env(
            cur, _mutated_call_roots_in_expr(stmt) | _named_expr_targets_in_expr(stmt)
        )
        return _update_post_loop_env_for_assign(stmt.targets, stmt.value, cur)
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        cur = _invalidate_post_loop_env(
            cur, _mutated_call_roots_in_expr(stmt) | _named_expr_targets_in_expr(stmt)
        )
        return _update_post_loop_env_for_assign([stmt.target], stmt.value, cur)
    return _invalidate_post_loop_env(cur, _stmt_direct_mutated_names(stmt))


def _scan_post_loop_must_assert(
    stmts: Sequence[ast.stmt],
    env: _PostLoopEnv,
) -> tuple[set[_WitnessToken], _PostLoopEnv, bool]:
    """Collect witness tokens unconditionally asserted positive across ``stmts``."""
    proven: set[_WitnessToken] = set()
    cur = env
    silent_exit = False
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Break, ast.Continue)):
            silent_exit = True
            break
        if isinstance(stmt, ast.Raise):
            break
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            cur, silent_exit = _scan_post_loop_with(stmt, cur, proven)
        elif isinstance(stmt, ast.If):
            cur, silent_exit = _scan_post_loop_if(stmt, cur, proven)
        elif isinstance(stmt, ast.Try):
            cur, silent_exit = _scan_post_loop_try(stmt, cur, proven)
        elif isinstance(stmt, _LOOP_NODE_TYPES):
            cur = _invalidate_post_loop_env(cur, _all_mutated_names_in_stmts([stmt]))
            silent_exit = _stmts_contain_return_in_scope([stmt])
        else:
            cur = _scan_post_loop_simple(stmt, cur, proven)
        if silent_exit:
            break
    return proven, cur, silent_exit


def _has_positive_post_loop_witness(
    post_stmts: Sequence[ast.stmt],
    state: _ScopeState,
    candidates: set[_WitnessToken],
    *,
    loop_node: _LoopNode,
    post_invalidated: frozenset[str] = _EMPTY_STRS,
) -> bool:
    """Return True if unconditional post-loop assertions verify any token in ``candidates``."""
    if not candidates:
        return False
    loop_mutated = _all_mutated_names_in_stmts([loop_node])
    bound_invalidated = post_invalidated | loop_mutated
    shrunk_dicts = _dict_shrunk_or_rebound_in_stmts([loop_node])
    env = _PostLoopEnv(
        live_vars=frozenset(
            t.name
            for t in candidates
            if isinstance(t, _VarWitness) and t.name not in post_invalidated
        ),
        live_subscripts=frozenset(
            t
            for t in candidates
            if isinstance(t, _SubscriptWitness) and t.name not in post_invalidated
        ),
        live_tags=frozenset(
            t for t in candidates if isinstance(t, _TagWitness) and t.name not in post_invalidated
        ),
        var_aliases={},
        len_aliases={},
        static_init={k: v for k, v in state.static_init.items() if k not in bound_invalidated},
        proven_nonempty=state.proven_nonempty - bound_invalidated,
        proven_positive=state.proven_positive - bound_invalidated,
        pre_static_init=state.static_init,
        pre_proven_nonempty=state.proven_nonempty,
        pre_proven_positive=state.proven_positive,
        tainted_baseline=state.tainted_baseline,
        shrunk_dicts=shrunk_dicts,
    )
    proven, _, _ = _scan_post_loop_must_assert(post_stmts, env)
    return bool(proven & candidates)


def _record_proven_call(
    call: ast.Call,
    *,
    out: tuple[set[str], set[str]],
) -> None:
    """Record non-empty or baseline-tainted variable names from one call assertion."""
    if len(call.args) != 1 or call.keywords:
        return
    nonempty, tainted = out
    arg = call.args[0]
    if isinstance(call.func, ast.Name):
        if call.func.id in {"bool", "len"} and isinstance(arg, ast.Name):
            nonempty.add(arg.id)
        elif call.func.id == "any":
            if isinstance(arg, ast.Name):
                nonempty.add(arg.id)
            elif (
                isinstance(arg, ast.GeneratorExp)
                and len(arg.generators) == 1
                and isinstance(arg.generators[0].iter, ast.Name)
            ):
                nonempty.add(arg.generators[0].iter.id)
    elif (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "issuperset"
        and isinstance(call.func.value, ast.Name)
    ):
        arg_init = _eval_static_init(arg)
        if isinstance(arg_init, _CollectionInit) and arg_init.min_len > 0:
            nonempty.add(call.func.value.id)
        elif not (isinstance(arg_init, _CollectionInit) and arg_init.exact_len == 0):
            tainted.add(call.func.value.id)


def _container_kinds_compatible(
    lhs_init: _StaticInit | None,
    rhs_init: _CollectionInit | _DictInit,
) -> bool:
    """Return True if ``lhs_init`` has a known container kind matching ``rhs_init``."""
    if lhs_init is None:
        return False
    if isinstance(rhs_init, _CollectionInit):
        return isinstance(lhs_init, _CollectionInit) and lhs_init.kind == rhs_init.kind
    return isinstance(lhs_init, _DictInit)


def _record_proven_container_compare(
    lhs: ast.expr,
    op: ast.cmpop,
    rhs: ast.expr,
    static_init: Mapping[str, _StaticInit],
    *,
    out: tuple[set[str], set[str]],
) -> None:
    """Record container, membership, or identity comparison facts into ``(nonempty, tainted)``."""
    nonempty, tainted = out
    if isinstance(op, ast.In) and isinstance(rhs, ast.Name):
        tainted.add(rhs.id)
        if _is_nonempty_membership_lhs(lhs):
            nonempty.add(rhs.id)
        return
    if not isinstance(lhs, ast.Name):
        return
    if isinstance(op, ast.Is) and isinstance(rhs, ast.Constant) and rhs.value is True:
        tainted.add(lhs.id)
        return
    rhs_init = _eval_static_init(rhs)
    if not isinstance(rhs_init, (_CollectionInit, _DictInit)):
        return
    is_set_rhs = isinstance(rhs_init, _CollectionInit) and rhs_init.kind == "set"
    if (
        (isinstance(op, ast.Eq) and rhs_init.min_len > 0)
        or (isinstance(op, ast.GtE) and is_set_rhs and rhs_init.min_len > 0)
        or (isinstance(op, ast.Gt) and is_set_rhs)
    ):
        nonempty.add(lhs.id)
    elif isinstance(op, ast.NotEq) and rhs_init.exact_len == 0:
        if _container_kinds_compatible(static_init.get(lhs.id), rhs_init):
            nonempty.add(lhs.id)
        else:
            tainted.add(lhs.id)


def _proven_vars_from_assert(
    expr: ast.expr,
    static_init: Mapping[str, _StaticInit],
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Extract ``(proven_pos, proven_nonempty, baseline_tainted)`` from ``assert <expr>``."""
    pos: set[str] = set()
    nonempty: set[str] = set()
    tainted: set[str] = set()
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        for val in expr.values:
            p, n, t = _proven_vars_from_assert(val, static_init)
            pos.update(p)
            nonempty.update(n)
            tainted.update(t)
        return frozenset(pos), frozenset(nonempty), frozenset(tainted)
    if isinstance(expr, ast.Name):
        nonempty.add(expr.id)
    elif isinstance(expr, ast.Call):
        _record_proven_call(expr, out=(nonempty, tainted))
    elif isinstance(expr, ast.Compare):
        operands = [expr.left, *expr.comparators]
        for idx, op in enumerate(expr.ops):
            lhs, rhs = operands[idx], operands[idx + 1]
            _record_proven_compare(lhs, op, rhs, static_init, out=(pos, nonempty, tainted))
            _record_proven_container_compare(lhs, op, rhs, static_init, out=(nonempty, tainted))
            flipped = _flip_cmp_op(op)
            if flipped is not None:
                _record_proven_compare(rhs, flipped, lhs, static_init, out=(pos, nonempty, tainted))
                _record_proven_container_compare(
                    rhs, flipped, lhs, static_init, out=(nonempty, tainted)
                )
            elif isinstance(op, ast.Is):
                _record_proven_container_compare(rhs, op, lhs, static_init, out=(nonempty, tainted))
    return frozenset(pos), frozenset(nonempty), frozenset(tainted)


def _record_proven_compare(
    lhs: ast.expr,
    op: ast.cmpop,
    rhs: ast.expr,
    static_init: Mapping[str, _StaticInit],
    *,
    out: tuple[set[str], set[str], set[str]],
) -> None:
    """Record one side of a comparison proving a variable positive, non-empty, or tainted."""
    pos, nonempty, tainted = out
    num = _eval_static_int(rhs, static_init)
    if num is None:
        return
    is_strict_pos = (isinstance(op, ast.Gt) and num >= 0) or (
        isinstance(op, (ast.GtE, ast.Eq)) and num > 0
    )
    is_strict_neg = (isinstance(op, ast.Lt) and num <= 0) or (
        isinstance(op, (ast.LtE, ast.Eq)) and num < 0
    )
    is_neq_zero = isinstance(op, ast.NotEq) and num == 0
    if isinstance(lhs, ast.Name):
        if is_strict_pos:
            pos.add(lhs.id)
        elif is_neq_zero or is_strict_neg:
            tainted.add(lhs.id)
    elif (
        (is_strict_pos or is_neq_zero)
        and isinstance(lhs, ast.Call)
        and len(lhs.args) == 1
        and not lhs.keywords
    ):
        if (
            isinstance(lhs.func, ast.Name)
            and lhs.func.id == "len"
            and isinstance(lhs.args[0], ast.Name)
        ):
            nonempty.add(lhs.args[0].id)
        elif (
            isinstance(lhs.func, ast.Attribute)
            and lhs.func.attr == "count"
            and isinstance(lhs.func.value, ast.Name)
        ):
            tainted.add(lhs.func.value.id)


# --- Rule (4): Unwitnessed Conditional Loop Assertions ---


def _flatten_if_branches(if_node: ast.If) -> list[list[ast.stmt]]:
    """Flatten an ``if / elif / ... / else`` chain into its distinct leaf branch bodies."""
    branches: list[list[ast.stmt]] = [if_node.body]
    orelse = if_node.orelse
    while len(orelse) == 1 and isinstance(orelse[0], ast.If):
        elif_node = orelse[0]
        branches.append(elif_node.body)
        orelse = elif_node.orelse
    if orelse:
        branches.append(orelse)
    return branches


def _stmts_contain_return_in_scope(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains a ``return`` statement in the current function scope."""
    return any(isinstance(node, ast.Return) for node in _walk_scope_nodes(stmts))


def _stmts_contain_loop_exit(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains ``continue``, ``break``, or ``return`` for this loop."""
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (ast.Continue, ast.Break, ast.Return)):
            return True
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            continue
        if isinstance(stmt, _LOOP_NODE_TYPES):
            if _stmts_contain_return_in_scope([stmt]):
                return True
            continue
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    return False


def _stmt_can_conditionally_exit_loop(stmt: ast.stmt) -> bool:
    """Return True if ``stmt`` may conditionally exit the current loop iteration early."""
    if isinstance(stmt, ast.If):
        return any(_stmts_contain_loop_exit(branch) for branch in _flatten_if_branches(stmt))
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return any(_stmt_can_conditionally_exit_loop(sub) for sub in stmt.body)
    if isinstance(stmt, ast.Try):
        if any(_stmts_contain_loop_exit(handler.body) for handler in stmt.handlers):
            return True
        if stmt.handlers and _stmts_contain_loop_exit(stmt.orelse):
            return True
        return any(
            _stmt_can_conditionally_exit_loop(sub)
            for block in _child_stmt_blocks(stmt)
            for sub in block
        )
    return False


def _is_pure_const_container(expr: ast.expr) -> bool:
    """Return True if ``expr`` is a set/list/tuple literal of purely constant scalar items."""
    return isinstance(expr, (ast.Set, ast.List, ast.Tuple)) and all(
        not isinstance(elt, ast.Starred) and _constant_key(elt) is not None for elt in expr.elts
    )


def _is_pure_const_dict(expr: ast.expr) -> bool:
    """Return True if ``expr`` is a dict literal whose keys are all non-None scalar constants."""
    return isinstance(expr, ast.Dict) and all(
        key_expr is not None and _constant_key(key_expr) is not None for key_expr in expr.keys
    )


def _call_is_narrow_witness_mutation(call: ast.Call, method: str) -> bool:
    """Return True if ``call`` writes only exact constant keys/tags extracted as witnesses."""
    if (
        not isinstance(call.func, ast.Attribute)
        or not isinstance(call.func.value, ast.Name)
        or call.keywords
    ):
        return False
    narrow = False
    if method in {"add", "append"}:
        narrow = len(call.args) == 1 and _constant_key(call.args[0]) is not None
    elif method == "setdefault":
        narrow = (
            bool(call.args)
            and not isinstance(call.args[0], ast.Starred)
            and _constant_key(call.args[0]) is not None
        )
    elif method == "extend":
        narrow = len(call.args) == 1 and _is_pure_const_container(call.args[0])
    elif method == "update":
        narrow = len(call.args) == 1 and (
            _is_pure_const_container(call.args[0]) or _is_pure_const_dict(call.args[0])
        )
    return narrow


def _record_target_broad_mutation(
    target: ast.expr,
    eligible: frozenset[str],
    roots: set[str],
    extra_tokens: set[_WitnessToken],
) -> None:
    """Record whole-variable rebinds and dynamic/constant subscript writes from ``target``."""
    if isinstance(target, ast.Name):
        if target.id in eligible:
            roots.add(target.id)
        return
    if isinstance(target, ast.Subscript):
        root = _subscript_root_name(target)
        if root not in eligible:
            return
        if isinstance(target.value, ast.Name) and (ck := _constant_key(target.slice)) is not None:
            extra_tokens.add(_SubscriptWitness(name=root, key_type=ck[0], key_value=ck[1]))
        else:
            roots.add(root)
        return
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _record_target_broad_mutation(elt, eligible, roots, extra_tokens)
    elif isinstance(target, ast.Starred):
        _record_target_broad_mutation(target.value, eligible, roots, extra_tokens)


def _record_outside_expr_broad_roots(
    expr: ast.AST,
    eligible: frozenset[str],
    roots: set[str],
) -> None:
    """Record walrus rebinds and dynamic/broad container calls inside one expression."""
    roots.update(_named_expr_targets_in_expr(expr) & eligible)
    for sub in _walk_expr_in_scope(expr):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr in _BROAD_MUTATION_METHODS
        ):
            root = _subscript_root_name(sub.func.value)
            if root in eligible and not _call_is_narrow_witness_mutation(sub, sub.func.attr):
                roots.add(root)


def _record_outside_augassign_broad(
    stmt: ast.AugAssign,
    eligible: frozenset[str],
    roots: set[str],
    extra_tokens: set[_WitnessToken],
) -> None:
    """Record non-literal or dynamic augmented-assignment mutations outside a branch."""
    if isinstance(stmt.target, ast.Name):
        if stmt.target.id not in eligible:
            return
        is_narrow_bitor = isinstance(stmt.op, ast.BitOr) and (
            _is_pure_const_container(stmt.value) or _is_pure_const_dict(stmt.value)
        )
        is_narrow_add = isinstance(stmt.op, ast.Add) and (
            _eval_static_int_literal(stmt.value) is not None or _is_pure_const_container(stmt.value)
        )
        if not (is_narrow_bitor or is_narrow_add):
            roots.add(stmt.target.id)
    elif isinstance(stmt.target, ast.Subscript):
        _record_target_broad_mutation(stmt.target, eligible, roots, extra_tokens)


def _record_outside_stmt_targets(
    stmt: ast.stmt,
    eligible: frozenset[str],
    roots: set[str],
    extra_tokens: set[_WitnessToken],
) -> None:
    """Record target-based broad root mutations and constant subscript writes for one statement."""
    if isinstance(stmt, ast.Assign):
        for tgt in stmt.targets:
            _record_target_broad_mutation(tgt, eligible, roots, extra_tokens)
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        _record_target_broad_mutation(stmt.target, eligible, roots, extra_tokens)
    elif isinstance(stmt, ast.AugAssign):
        _record_outside_augassign_broad(stmt, eligible, roots, extra_tokens)
    elif isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Delete)):
        roots.update(_bound_names_from_stmt(stmt) & eligible)
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        _record_target_broad_mutation(stmt.target, eligible, roots, extra_tokens)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if item.optional_vars is not None:
                _record_target_broad_mutation(item.optional_vars, eligible, roots, extra_tokens)


def _record_outside_broad_stmt(
    stmt: ast.stmt,
    eligible: frozenset[str],
    roots: set[str],
    extra_tokens: set[_WitnessToken],
) -> None:
    """Record broad root mutations and constant subscript writes for one statement."""
    headers = _compound_header_exprs(stmt)
    expr_nodes: Sequence[ast.AST] = [stmt] if headers is None else headers
    for expr in expr_nodes:
        _record_outside_expr_broad_roots(expr, eligible, roots)
    if isinstance(stmt, ast.Try):
        for handler in stmt.handlers:
            if handler.type is not None:
                _record_outside_expr_broad_roots(handler.type, eligible, roots)
            if handler.name and handler.name in eligible:
                roots.add(handler.name)
    if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
        if stmt.name in eligible:
            roots.add(stmt.name)
        return
    _record_outside_stmt_targets(stmt, eligible, roots, extra_tokens)


def _collect_outside_exclusions(
    stmts: Sequence[ast.stmt],
    eligible: frozenset[str],
    *,
    exclude_ids: frozenset[int],
) -> tuple[frozenset[str], set[_WitnessToken]]:
    """Collect roots broadly mutated and extra exact subscript writes outside ``exclude_ids``."""
    roots: set[str] = set()
    extra_tokens: set[_WitnessToken] = set()
    if not eligible:
        return _EMPTY_STRS, extra_tokens

    def scan(block: Sequence[ast.stmt]) -> None:
        for stmt in block:
            if id(stmt) in exclude_ids:
                continue
            _record_outside_broad_stmt(stmt, eligible, roots, extra_tokens)
            if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
                continue
            for child_block in _child_stmt_blocks(stmt):
                scan(child_block)

    scan(stmts)
    return frozenset(roots), extra_tokens


def _check_conditional_region(
    region_stmts: Sequence[ast.stmt],
    loop_ctx: _LoopCheckContext,
    ctx: _CheckContext,
) -> None:
    """Verify one conditional assertion region inside a loop has an exclusive witness."""
    assert_line = _first_assert_line(region_stmts)
    if assert_line is None:
        return
    region_ids = frozenset(id(stmt) for stmt in region_stmts)
    region_witnesses = _collect_witnesses(region_stmts, loop_ctx.eligible, in_branch=True)
    outside_witnesses = _collect_witnesses(
        loop_ctx.loop_node.body,
        loop_ctx.eligible,
        in_branch=True,
        exclude_ids=region_ids,
    )
    outside_broad_roots, outside_extra_tokens = _collect_outside_exclusions(
        loop_ctx.loop_node.body,
        loop_ctx.eligible,
        exclude_ids=region_ids,
    )
    exclusive_candidates = {
        tok
        for tok in (region_witnesses - outside_witnesses - outside_extra_tokens)
        if tok.name not in outside_broad_roots
    }
    if not _has_positive_post_loop_witness(
        loop_ctx.post_stmts,
        loop_ctx.state,
        exclusive_candidates,
        loop_node=loop_ctx.loop_node,
        post_invalidated=loop_ctx.post_invalidated,
    ):
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=assert_line,
                code=CODE_CONDITIONAL_LOOP_ASSERT,
                message=(
                    "if-conditional assertion inside loop lacks an accompanying positive "
                    "post-loop execution/reachability count assertion"
                ),
            )
        )


def _check_conditional_assertions_in_loop(
    loop_ctx: _LoopCheckContext,
    ctx: _CheckContext,
) -> None:
    """Apply Rule (4) to all ``if``-guarded assertion regions directly inside a loop."""

    def walk_loop_block(block: Sequence[ast.stmt]) -> None:
        for idx, stmt in enumerate(block):
            if isinstance(stmt, _LOOP_OR_SCOPE_TYPES):
                continue
            if isinstance(stmt, ast.If):
                for branch in _flatten_if_branches(stmt):
                    if _stmts_contain_assert_in_scope(branch):
                        _check_conditional_region(branch, loop_ctx, ctx)
                    walk_loop_block(branch)
            else:
                for child_block in _child_stmt_blocks(stmt):
                    walk_loop_block(child_block)
            tail = block[idx + 1 :]
            if (
                tail
                and _stmt_can_conditionally_exit_loop(stmt)
                and _stmts_contain_assert_in_scope(tail)
            ):
                _check_conditional_region(tail, loop_ctx, ctx)

    walk_loop_block(loop_ctx.loop_node.body)


# --- Unified Block-Level Analyzer ---


def _handler_mutated_names(handler: ast.ExceptHandler) -> frozenset[str]:
    """Return variable names bound or mutated by one ``except`` handler header and body."""
    mutated = _all_mutated_names_in_stmts(handler.body)
    if handler.name:
        mutated |= frozenset({handler.name})
    if handler.type is not None:
        mutated |= _mutated_call_roots_in_expr(handler.type) | _named_expr_targets_in_expr(
            handler.type
        )
    return mutated


def _check_try_handlers(
    stmt: ast.Try,
    h_in: _ScopeState,
    inner_flow: _BlockFlow,
    ctx: _CheckContext,
) -> list[_ScopeState]:
    """Analyze each ``except`` handler of ``stmt`` with cross-branch loop invalidation."""
    exits: list[_ScopeState] = []
    handler_mutated = [_handler_mutated_names(h) for h in stmt.handlers]
    orelse_mutated = _all_mutated_names_in_stmts(stmt.orelse) if inner_flow.in_loop else _EMPTY_STRS
    for idx, handler in enumerate(stmt.handlers):
        h_state = h_in
        if handler.type is not None:
            h_state = _check_random_calls_in_expr(
                handler.type, h_state, ctx, lexical_parent=inner_flow.lexical_parent
            )
            h_state = _state_mutate_vars(h_state, _mutated_call_roots_in_expr(handler.type))
        drop = frozenset({handler.name}) if handler.name else _EMPTY_STRS
        h_body_in = _state_drop_bindings(h_state, drop, keep_defined=True)
        if inner_flow.in_loop:
            other_mutated = orelse_mutated | _union_strs(
                m for j, m in enumerate(handler_mutated) if j != idx
            )
            h_flow = replace(
                inner_flow, post_invalidated=inner_flow.post_invalidated | other_mutated
            )
            h_body_in = _state_mutate_vars(h_body_in, other_mutated)
        else:
            h_flow = inner_flow
        exits.append(_check_block(handler.body, h_body_in, h_flow, ctx))
    return exits


def _check_try_block(
    stmt: ast.Try,
    state: _ScopeState,
    flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze ``ast.Try`` blocks and thread flow state cleanly."""
    inner_flow = _BlockFlow(
        trailing_stmts=[*stmt.finalbody, *flow.trailing_stmts],
        lexical_parent=flow.lexical_parent,
        unconditional_tail=flow.unconditional_tail,
        post_invalidated=flow.post_invalidated,
        in_loop=flow.in_loop,
    )
    all_handlers_mutated = _union_strs(_handler_mutated_names(h) for h in stmt.handlers)
    if not stmt.handlers:
        body_flow = inner_flow
        body_in = state
    else:
        handler_bodies = [s for h in stmt.handlers for s in h.body]
        handler_or_else_mutated = all_handlers_mutated | _all_mutated_names_in_stmts(stmt.orelse)
        after_try = (
            list(stmt.finalbody)
            if _stmts_contain_loop_exit(handler_bodies) or _stmts_contain_loop_exit(stmt.orelse)
            else [*stmt.finalbody, *flow.trailing_stmts]
        )
        body_flow = _BlockFlow(
            trailing_stmts=after_try,
            lexical_parent=flow.lexical_parent,
            unconditional_tail=False,
            post_invalidated=flow.post_invalidated | handler_or_else_mutated,
            in_loop=flow.in_loop,
        )
        body_in = _state_mutate_vars(state, handler_or_else_mutated) if flow.in_loop else state

    body_out = _check_block(stmt.body, body_in, body_flow, ctx)
    h_in = _merge_states(state, body_out)
    exits: list[_ScopeState] = []
    if stmt.orelse:
        if flow.in_loop and stmt.handlers:
            orelse_flow = replace(
                inner_flow, post_invalidated=inner_flow.post_invalidated | all_handlers_mutated
            )
            orelse_in = _state_mutate_vars(body_out, all_handlers_mutated)
        else:
            orelse_flow = inner_flow
            orelse_in = body_out
        exits.append(_check_block(stmt.orelse, orelse_in, orelse_flow, ctx))
    else:
        exits.append(body_out)
    exits.extend(_check_try_handlers(stmt, h_in, inner_flow, ctx))
    if not stmt.handlers:
        exits.append(state)
    merged = _merge_states(*exits)
    if stmt.finalbody:
        return _check_block(stmt.finalbody, merged, flow, ctx)
    return merged


def _stmts_contain_break_in_loop(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains a ``break`` targeting the enclosing loop."""
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, ast.Break):
            return True
        if isinstance(stmt, _LOOP_OR_SCOPE_TYPES):
            continue
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    return False


def _annotation_is_random_type(annotation: ast.expr | None, aliases: _RandomAliases) -> bool:
    """Return True if a parameter type annotation refers to ``random.Random``."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            parsed = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return False
        return _annotation_is_random_type(parsed, aliases)
    for node in ast.walk(annotation):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in aliases.modules
            and node.attr == "Random"
        ):
            return True
        if isinstance(node, ast.Name) and node.id in aliases.classes:
            return True
    return False


def _func_rng_param_names(fnode: _FuncNode, aliases: _RandomAliases) -> frozenset[str]:
    """Return parameter names annotated as ``random.Random``."""
    params = [*fnode.args.posonlyargs, *fnode.args.args, *fnode.args.kwonlyargs]
    return frozenset(
        arg.arg for arg in params if _annotation_is_random_type(arg.annotation, aliases)
    )


def _loop_after_flow(
    stmt: _LoopNode,
    flow: _BlockFlow,
) -> tuple[list[ast.stmt], frozenset[str]]:
    """Compute post-loop unconditional statements and invalidated names including ``orelse``."""
    if flow.unconditional_tail and not _stmts_contain_break_in_loop(stmt.body):
        after_trailing: list[ast.stmt] = [*stmt.orelse, *flow.trailing_stmts]
        after_invalidated = flow.post_invalidated
    else:
        after_trailing = [] if _stmts_contain_loop_exit(stmt.orelse) else list(flow.trailing_stmts)
        after_invalidated = flow.post_invalidated | _all_mutated_names_in_stmts(stmt.orelse)
    if _stmts_contain_return_in_scope(stmt.body):
        after_trailing = []
    return after_trailing, after_invalidated


def _check_loop_block(
    stmt: _LoopNode,
    state: _ScopeState,
    flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Check Rules (4) and (5b) on ``stmt`` and recurse into loop body and ``orelse``."""
    after_loop_trailing, after_loop_invalidated = _loop_after_flow(stmt, flow)
    eligible = _eligible_loop_vars(stmt, state)
    loop_ctx = _LoopCheckContext(
        loop_node=stmt,
        eligible=eligible,
        state=state,
        post_stmts=after_loop_trailing,
        post_invalidated=after_loop_invalidated,
    )
    _check_conditional_assertions_in_loop(loop_ctx, ctx)

    if _loop_uses_rng(stmt, state) and _stmts_contain_assert_in_scope(stmt.body):
        candidates = _collect_witnesses(stmt.body, eligible, in_branch=False)
        if not _has_positive_post_loop_witness(
            after_loop_trailing,
            state,
            candidates,
            loop_node=stmt,
            post_invalidated=after_loop_invalidated,
        ):
            ctx.violations.append(
                Violation(
                    path=ctx.path,
                    line=stmt.lineno,
                    code=CODE_UNWITNESSED_PROPERTY_LOOP,
                    message=(
                        "random.Random property loop lacks a post-loop positive assertion "
                        "verifying accumulated reachability/coverage witnesses"
                    ),
                )
            )

    target_names = (
        _target_plain_names(stmt.target)
        if isinstance(stmt, (ast.For, ast.AsyncFor))
        else _EMPTY_STRS
    )
    header_mutated = (
        target_names | _target_subscript_roots(stmt.target)
        if isinstance(stmt, (ast.For, ast.AsyncFor))
        else _named_expr_targets_in_expr(stmt.test) | _mutated_call_roots_in_expr(stmt.test)
    )
    body_in = _state_mutate_vars(
        _state_drop_bindings(state, target_names, keep_defined=True),
        header_mutated,
    )
    body_flow = _BlockFlow(
        trailing_stmts=after_loop_trailing,
        lexical_parent=flow.lexical_parent,
        unconditional_tail=flow.unconditional_tail,
        post_invalidated=after_loop_invalidated | header_mutated,
        in_loop=True,
    )
    body_out = _check_block(stmt.body, body_in, body_flow, ctx)
    orelse_out = _check_block(stmt.orelse, _merge_states(state, body_out), flow, ctx)
    return _merge_states(state, body_out, orelse_out)


def _check_func_def(
    stmt: _FuncNode,
    state: _ScopeState,
    flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Register ``stmt`` in the enclosing scope and analyze its body."""
    next_defs = _copy_live_defs(state.live_defs)
    next_defs[stmt.name] = frozenset({stmt})
    enclosing = _ScopeState(
        defined=state.defined | {stmt.name},
        rng_vars=state.rng_vars - {stmt.name},
        live_defs=next_defs,
        base_helpers=state.base_helpers - {stmt.name},
        random_aliases=state.random_aliases.without(frozenset({stmt.name})),
        static_init={k: v for k, v in state.static_init.items() if k != stmt.name},
        proven_nonempty=state.proven_nonempty - {stmt.name},
        proven_positive=state.proven_positive - {stmt.name},
        tainted_baseline=state.tainted_baseline - {stmt.name},
    )
    parent = enclosing if flow.lexical_parent is None else flow.lexical_parent
    outer_helpers = _compute_rng_helpers(parent.live_defs, parent.rng_vars, parent.base_helpers)
    fn_params = _func_param_names(stmt)
    fn_locals = _func_local_bound_names(stmt)
    rng_params = _func_rng_param_names(stmt, parent.random_aliases)
    body_state = _ScopeState(
        defined=(parent.defined - fn_locals) | fn_params,
        rng_vars=(parent.rng_vars - fn_locals) | rng_params,
        live_defs={},
        base_helpers=outer_helpers - fn_locals,
        random_aliases=parent.random_aliases.without(fn_locals),
        static_init={k: v for k, v in parent.static_init.items() if k not in fn_locals},
        proven_nonempty=parent.proven_nonempty - fn_locals,
        proven_positive=parent.proven_positive - fn_locals,
        tainted_baseline=parent.tainted_baseline - fn_locals,
    )
    _check_block(stmt.body, body_state, _BlockFlow(), ctx)
    return enclosing


def _check_class_def(
    stmt: ast.ClassDef,
    state: _ScopeState,
    flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Register ``stmt`` in the enclosing scope and analyze its class body."""
    enclosing = _state_drop_bindings(state, frozenset({stmt.name}), keep_defined=True)
    class_lexical = enclosing if flow.lexical_parent is None else flow.lexical_parent
    base = state if flow.lexical_parent is None else flow.lexical_parent
    class_state = _ScopeState(
        defined=base.defined,
        rng_vars=base.rng_vars,
        live_defs={},
        base_helpers=_compute_rng_helpers(base.live_defs, base.rng_vars, base.base_helpers),
        random_aliases=base.random_aliases,
        static_init=base.static_init,
        proven_nonempty=base.proven_nonempty,
        proven_positive=base.proven_positive,
        tainted_baseline=base.tainted_baseline,
    )
    _check_block(stmt.body, class_state, _BlockFlow(lexical_parent=class_lexical), ctx)
    return enclosing


def _check_simple_stmt(
    stmt: ast.stmt,
    state: _ScopeState,
    ctx: _CheckContext,
) -> _ScopeState | None:
    """Update scope state for import/delete/assign/augassign/assert statements, or return None."""
    result: _ScopeState | None = None
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        result = _state_apply_import(stmt, state, ctx)
    elif isinstance(stmt, ast.Delete):
        plain = _union_strs(_target_plain_names(tgt) for tgt in stmt.targets)
        sub_roots = _union_strs(_target_subscript_roots(tgt) for tgt in stmt.targets)
        result = _state_mutate_vars(
            _state_drop_bindings(state, plain, keep_defined=False),
            sub_roots,
        )
    elif isinstance(stmt, ast.Assign):
        result = _state_assign_targets(state, stmt.targets, stmt.value)
    elif isinstance(stmt, ast.AnnAssign):
        assigned = _target_plain_names(stmt.target)
        result = (
            _state_assign_targets(state, [stmt.target], stmt.value)
            if stmt.value is not None
            else _ScopeState(
                defined=state.defined | assigned,
                rng_vars=state.rng_vars,
                live_defs=state.live_defs,
                base_helpers=state.base_helpers,
                random_aliases=state.random_aliases,
                static_init=state.static_init,
                proven_nonempty=state.proven_nonempty,
                proven_positive=state.proven_positive,
                tainted_baseline=state.tainted_baseline,
            )
        )
    elif isinstance(stmt, ast.AugAssign):
        mutated = _target_plain_names(stmt.target) | _target_subscript_roots(stmt.target)
        result = _state_mutate_vars(state, mutated)
    elif isinstance(stmt, ast.Assert):
        extra_pos, extra_nonempty, extra_tainted = _proven_vars_from_assert(
            stmt.test, state.static_init
        )
        new_tainted = (extra_pos | extra_nonempty | extra_tainted) - frozenset(state.static_init)
        result = (
            replace(
                state,
                proven_nonempty=state.proven_nonempty | extra_nonempty,
                proven_positive=state.proven_positive | extra_pos,
                tainted_baseline=state.tainted_baseline | new_tainted,
            )
            if (extra_pos or extra_nonempty or new_tainted)
            else state
        )
    return result


def _check_if_block(
    stmt: ast.If,
    cur: _ScopeState,
    child_flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze ``ast.If`` branches with cross-iteration invalidation inside enclosing loops."""
    if child_flow.in_loop and stmt.orelse:
        body_mutated = _all_mutated_names_in_stmts(stmt.body)
        else_mutated = _all_mutated_names_in_stmts(stmt.orelse)
        body_if_flow = replace(
            child_flow,
            post_invalidated=child_flow.post_invalidated | else_mutated,
        )
        else_if_flow = replace(
            child_flow,
            post_invalidated=child_flow.post_invalidated | body_mutated,
        )
        out_b = _check_block(stmt.body, _state_mutate_vars(cur, else_mutated), body_if_flow, ctx)
        out_e = _check_block(stmt.orelse, _state_mutate_vars(cur, body_mutated), else_if_flow, ctx)
    else:
        out_b = _check_block(stmt.body, cur, child_flow, ctx)
        out_e = _check_block(stmt.orelse, cur, child_flow, ctx)
    return _merge_states(out_b, out_e)


def _check_block(
    stmts: Sequence[ast.stmt],
    state: _ScopeState,
    flow: _BlockFlow,
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze a sequential statement block for Rules (4), (5a), and (5b)."""
    cur = state
    for idx, stmt in enumerate(stmts):
        tail_stmts = stmts[idx + 1 :]
        if flow.unconditional_tail:
            rest_after: Sequence[ast.stmt] = [*tail_stmts, *flow.trailing_stmts]
            post_invalidated = flow.post_invalidated
        else:
            rest_after = [] if _stmts_contain_loop_exit(tail_stmts) else list(flow.trailing_stmts)
            post_invalidated = flow.post_invalidated | _all_mutated_names_in_stmts(tail_stmts)
        child_flow = _BlockFlow(
            trailing_stmts=rest_after,
            lexical_parent=flow.lexical_parent,
            unconditional_tail=flow.unconditional_tail,
            post_invalidated=post_invalidated,
            in_loop=flow.in_loop,
        )
        cur = _check_stmt_header_random_calls(stmt, cur, ctx, lexical_parent=flow.lexical_parent)
        cur = _invalidate_stmt_header_call_mutations(stmt, cur)

        simple_next = _check_simple_stmt(stmt, cur, ctx)
        if simple_next is not None:
            cur = simple_next
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = _check_func_def(stmt, cur, child_flow, ctx)
        elif isinstance(stmt, ast.ClassDef):
            cur = _check_class_def(stmt, cur, child_flow, ctx)
        elif isinstance(stmt, _LOOP_NODE_TYPES):
            cur = _check_loop_block(stmt, cur, child_flow, ctx)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            bound = _union_strs(
                _target_plain_names(item.optional_vars)
                for item in stmt.items
                if item.optional_vars is not None
            )
            sub_roots = _union_strs(
                _target_subscript_roots(item.optional_vars)
                for item in stmt.items
                if item.optional_vars is not None
            )
            with_state = _state_mutate_vars(
                _state_drop_bindings(cur, bound, keep_defined=True),
                sub_roots,
            )
            cur = _check_block(stmt.body, with_state, child_flow, ctx)
        elif isinstance(stmt, ast.If):
            cur = _check_if_block(stmt, cur, child_flow, ctx)
        elif isinstance(stmt, ast.Try):
            cur = _check_try_block(stmt, cur, child_flow, ctx)
    return cur


# --- Pure Zero-I/O Public API ---


def _collect_module_random_aliases(stmts: Sequence[ast.stmt]) -> _RandomAliases:
    """Pre-collect module-level ``random`` imports so functions defined above them see them."""
    mods: set[str] = set()
    classes: set[str] = set()
    funcs: set[str] = set()
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "random":
                    mods.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module == "random":
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                target_name = alias.asname or alias.name
                if alias.name == "Random":
                    classes.add(target_name)
                else:
                    funcs.add(target_name)
    return _RandomAliases(
        modules=frozenset(mods),
        classes=frozenset(classes),
        functions=frozenset(funcs),
    )


def check_ast(tree: ast.Module, *, path: str = "<string>") -> list[Violation]:
    """Run all five static AST vacuous-assertion checks on a parsed module."""
    ctx = _CheckContext(path=path, violations=[])
    builtins_aliases = _collect_builtins_aliases(tree)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            _check_assert_node(node, ctx)
        elif isinstance(node, ast.Try):
            _check_try_node(node, builtins_aliases, ctx)

    initial_state = _ScopeState(random_aliases=_collect_module_random_aliases(tree.body))
    _check_block(tree.body, initial_state, _BlockFlow(), ctx)

    return sorted(
        set(ctx.violations),
        key=lambda v: (v.path, v.line, v.code, v.message),
    )


def check_source(source: str, *, path: str = "<string>") -> list[Violation]:
    """Parse Python source text and run all static AST vacuous-assertion checks."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        err_line = exc.lineno if isinstance(exc.lineno, int) and exc.lineno > 0 else 1
        return [
            Violation(
                path=path,
                line=err_line,
                code=CODE_SYNTAX_ERROR,
                message=f"failed to parse Python source: {exc.msg}",
            )
        ]
    return check_ast(tree, path=path)


# --- Filesystem & CLI Perimeter ---


def _is_ignored_path(path: Path, root: Path) -> bool:
    """Return True if any relative path component under ``root`` should be skipped."""
    rel_parts = path.relative_to(root).parts[:-1]
    return any(part in _IGNORED_DIR_NAMES or part.startswith(".") for part in rel_parts)


def _collect_dir_python_files(
    raw: str,
    target: Path,
    seen: set[Path],
    files: list[Path],
    violations: list[Violation],
) -> None:
    """Expand one directory CLI target into regular Python files or discovery violations."""
    had_entry = False
    for candidate in sorted(target.rglob("*.py")):
        if _is_ignored_path(candidate, target):
            continue
        if candidate.is_symlink() and not candidate.exists():
            had_entry = True
            violations.append(
                Violation(
                    path=str(candidate),
                    line=1,
                    code=CODE_MISSING_FILE,
                    message="broken symlink cannot be checked",
                )
            )
            continue
        if not candidate.is_file():
            continue
        had_entry = True
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            files.append(candidate)
    if not had_entry:
        violations.append(
            Violation(
                path=raw,
                line=1,
                code=CODE_NO_FILES,
                message="directory contains no Python files to check",
            )
        )


def collect_python_files(raw_paths: Sequence[str]) -> tuple[list[Path], list[Violation]]:
    """Expand file and directory CLI targets into deterministic Python file paths."""
    files: list[Path] = []
    violations: list[Violation] = []
    seen: set[Path] = set()

    for raw in raw_paths:
        target = Path(raw)
        if target.is_dir():
            _collect_dir_python_files(raw, target, seen, files, violations)
        elif target.is_file():
            resolved = target.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(target)
        else:
            violations.append(
                Violation(
                    path=raw,
                    line=1,
                    code=CODE_MISSING_FILE,
                    message="path does not exist or is not a regular file",
                )
            )
    return files, violations


def check_files(paths: Sequence[Path]) -> tuple[int, list[Violation]]:
    """Read and check each Python source file, failing closed on I/O or UTF-8 errors."""
    violations: list[Violation] = []
    checked = 0
    for file_path in paths:
        checked += 1
        try:
            source = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(
                Violation(
                    path=str(file_path),
                    line=1,
                    code=CODE_READ_ERROR,
                    message=f"failed to read UTF-8 source: {exc}",
                )
            )
            continue
        violations.extend(check_source(source, path=str(file_path)))
    violations.sort(key=lambda v: (v.path, v.line, v.code, v.message))
    return checked, violations


def main(
    argv: Sequence[str] | None = None,
    stdout_stream: TextIO | None = None,
    stderr_stream: TextIO | None = None,
) -> int:
    """CLI entry point for checking Python test files against vacuous assertions."""
    out = sys.stdout if stdout_stream is None else stdout_stream
    err = sys.stderr if stderr_stream is None else stderr_stream

    parser = argparse.ArgumentParser(
        prog="check_test_assertions.py",
        description="Static AST vacuous-assertion guard for Python test files.",
    )
    parser.add_argument(
        "targets",
        nargs="+",
        help="Python test file or directory paths to scan.",
    )
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    raw_targets = cast("list[str]", args.targets)
    files, discovery_violations = collect_python_files(raw_targets)
    checked, check_violations = check_files(files)
    all_violations = sorted(
        [*discovery_violations, *check_violations],
        key=lambda v: (v.path, v.line, v.code, v.message),
    )

    if all_violations:
        for violation in all_violations:
            err.write(f"{violation.format()}\n")
        err.write(
            f"AST vacuous-assertion check failed with {len(all_violations)} violation(s) "
            f"across {checked} Python file(s).\n"
        )
        err.flush()
        return 1

    out.write(f"AST vacuous-assertion check passed ({checked} Python file(s)).\n")
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
