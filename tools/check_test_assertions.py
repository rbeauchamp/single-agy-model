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
from dataclasses import dataclass, field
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
_IGNORED_DIR_NAMES: Final[frozenset[str]] = frozenset({"__pycache__"})
_EMPTY_STRS: Final[frozenset[str]] = frozenset()
_EMPTY_INTS: Final[frozenset[int]] = frozenset()

_FuncNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]
_LoopNode = Union[ast.For, ast.AsyncFor, ast.While]
_LiveDefs = dict[str, frozenset[_FuncNode]]
_ConstScalar = Union[str, int, bool]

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
class _CollectionInit:
    """Statically known list/set/tuple initializer."""

    items: frozenset[tuple[str, _ConstScalar]]
    exact_len: int


@dataclass(frozen=True)
class _DictInit:
    """Statically known dict/Counter/defaultdict initializer."""

    keys: frozenset[tuple[str, _ConstScalar]]
    exact_len: int
    key_ints: dict[tuple[str, _ConstScalar], int] = field(default_factory=dict)


_StaticInit = Union[_IntInit, _BoolInit, _CollectionInit, _DictInit]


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


# --- Python 3.9+ Safe AST Introspection Helpers ---


def _stmt_list_attr(node: ast.AST, attr: str) -> list[ast.stmt]:
    """Read an optional statement-list attribute from an AST node safely."""
    raw: object = getattr(node, attr, None)
    if not isinstance(raw, list):
        return []
    items = cast("list[object]", raw)
    return [item for item in items if isinstance(item, ast.stmt)]


def _is_try_node(node: ast.AST) -> bool:
    """Return True for ``ast.Try`` and (on Python 3.11+) ``ast.TryStar``."""
    return isinstance(node, ast.Try) or type(node).__name__ == "TryStar"


def _try_parts(
    node: ast.AST,
) -> tuple[list[ast.stmt], list[ast.ExceptHandler], list[ast.stmt], list[ast.stmt]]:
    """Extract ``(body, handlers, orelse, finalbody)`` from ``Try`` or ``TryStar``."""
    if isinstance(node, ast.Try):
        return node.body, node.handlers, node.orelse, node.finalbody
    raw_handlers: object = getattr(node, "handlers", None)
    handlers: list[ast.ExceptHandler] = []
    if isinstance(raw_handlers, list):
        items = cast("list[object]", raw_handlers)
        handlers = [h for h in items if isinstance(h, ast.ExceptHandler)]
    return (
        _stmt_list_attr(node, "body"),
        handlers,
        _stmt_list_attr(node, "orelse"),
        _stmt_list_attr(node, "finalbody"),
    )


def _is_match_node(node: ast.AST) -> bool:
    """Return True for Python 3.10+ ``ast.Match`` nodes without requiring 3.10 types."""
    return type(node).__name__ == "Match" and hasattr(node, "cases") and hasattr(node, "subject")


def _match_subject_and_cases(node: ast.AST) -> tuple[ast.expr | None, list[ast.AST]]:
    """Extract ``(subject, cases)`` from a Python 3.10+ ``Match`` node."""
    raw_subject: object = getattr(node, "subject", None)
    subject = raw_subject if isinstance(raw_subject, ast.expr) else None
    raw_cases: object = getattr(node, "cases", None)
    cases: list[ast.AST] = []
    if isinstance(raw_cases, list):
        items = cast("list[object]", raw_cases)
        cases = [c for c in items if isinstance(c, ast.AST)]
    return subject, cases


def _match_pattern_names(pattern: ast.AST | None) -> frozenset[str]:
    """Collect variable names bound by a Python 3.10+ ``match`` pattern."""
    if pattern is None:
        return _EMPTY_STRS
    names: set[str] = set()
    for node in ast.walk(pattern):
        cls_name = type(node).__name__
        if cls_name in {"MatchAs", "MatchStar"}:
            name_obj: object = getattr(node, "name", None)
            if isinstance(name_obj, str) and name_obj:
                names.add(name_obj)
        elif cls_name == "MatchMapping":
            rest_obj: object = getattr(node, "rest", None)
            if isinstance(rest_obj, str) and rest_obj:
                names.add(rest_obj)
    return frozenset(names)


def _is_irrefutable_match_case(case: ast.AST) -> bool:
    """Return True if a ``match_case`` is an unguarded wildcard or capture pattern."""
    if getattr(case, "guard", None) is not None:
        return False
    pattern: object = getattr(case, "pattern", None)
    return (
        isinstance(pattern, ast.AST)
        and type(pattern).__name__ == "MatchAs"
        and getattr(pattern, "pattern", None) is None
    )


def _constant_key(expr: ast.expr) -> tuple[str, _ConstScalar] | None:
    """Extract a hashable, type-tagged scalar constant key for subscript/tag tracking."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, int, bool)):
        return type(expr.value).__name__, expr.value
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, ast.USub)
        and isinstance(expr.operand, ast.Constant)
        and isinstance(expr.operand.value, int)
        and not isinstance(expr.operand.value, bool)
    ):
        return "int", -expr.operand.value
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


def _func_param_names(fnode: _FuncNode) -> frozenset[str]:
    """Return all parameter names bound by ``fnode``."""
    params = [*fnode.args.posonlyargs, *fnode.args.args, *fnode.args.kwonlyargs]
    if fnode.args.vararg is not None:
        params.append(fnode.args.vararg)
    if fnode.args.kwarg is not None:
        params.append(fnode.args.kwarg)
    return frozenset(arg.arg for arg in params)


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
    elif _is_try_node(stmt):
        body, handlers, orelse, finalbody = _try_parts(stmt)
        blocks.append(body)
        blocks.extend(handler.body for handler in handlers)
        blocks.extend([orelse, finalbody])
    elif _is_match_node(stmt):
        _, cases = _match_subject_and_cases(stmt)
        blocks.extend(_stmt_list_attr(case, "body") for case in cases)
    return blocks


def _match_header_bindings(stmt: ast.AST) -> set[str]:
    """Return variable names bound by patterns in a Python 3.10+ ``match`` statement."""
    bound: set[str] = set()
    _, cases = _match_subject_and_cases(stmt)
    for case in cases:
        pat: object = getattr(case, "pattern", None)
        if isinstance(pat, ast.AST):
            bound.update(_match_pattern_names(pat))
    return bound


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
    if _is_try_node(stmt):
        _, handlers, _, _ = _try_parts(stmt)
        return {handler.name for handler in handlers if handler.name}
    if _is_match_node(stmt):
        return _match_header_bindings(stmt)
    return set()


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


def _try_node_has_escaping_assert(stmt: ast.AST, builtins_aliases: frozenset[str]) -> bool:
    """Return True if an ``assert`` inside ``stmt`` (a Try/TryStar) can escape outward."""
    body, handlers, orelse, finalbody = _try_parts(stmt)
    if any(
        _stmts_contain_escaping_assert(blk, builtins_aliases)
        for blk in (orelse, finalbody, *(h.body for h in handlers))
    ):
        return True
    if not _stmts_contain_escaping_assert(body, builtins_aliases):
        return False
    catching = next(
        (h for h in handlers if _handler_catches_assertion_error(h.type, builtins_aliases)),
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
        if _is_try_node(stmt):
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
    node: ast.AST,
    builtins_aliases: frozenset[str],
    ctx: _CheckContext,
) -> None:
    """Apply Rule (3) to one ``Try`` or ``TryStar`` node."""
    body, handlers, _, _ = _try_parts(node)
    if not handlers or not _stmts_contain_escaping_assert(body, builtins_aliases):
        return
    for handler in handlers:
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


def _apply_random_import(
    stmt: ast.Import | ast.ImportFrom,
    aliases: _RandomAliases,
    ctx: _CheckContext,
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


def _check_attr_random_call(call: ast.Call, state: _ScopeState, ctx: _CheckContext) -> None:
    """Check one ``owner.attr(...)`` call for unseeded ``random`` or ``rng.seed()``."""
    if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)):
        return
    owner = call.func.value.id
    attr = call.func.attr
    if owner in state.random_aliases.modules:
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
        owner in state.rng_vars
        and attr == "seed"
        and not _has_explicit_non_none_seed(call, kw_name="a")
    ):
        ctx.violations.append(
            Violation(
                path=ctx.path,
                line=call.lineno,
                code=CODE_UNSEEDED_RANDOM,
                message=f"{owner}.seed() requires an explicit non-None seed in tests",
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


def _check_random_calls_in_expr(node: ast.AST, state: _ScopeState, ctx: _CheckContext) -> None:
    """Check one expression or non-compound statement for unseeded ``random`` calls."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            _check_attr_random_call(sub, state, ctx)
            _check_name_random_call(sub, state, ctx)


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
        result = [item.context_expr for item in stmt.items]
    elif _is_try_node(stmt):
        result = []
    elif _is_match_node(stmt):
        subject, _ = _match_subject_and_cases(stmt)
        result = [subject] if subject is not None else []
    return result


def _check_stmt_header_random_calls(stmt: ast.stmt, state: _ScopeState, ctx: _CheckContext) -> None:
    """Check header expressions (or simple statements) for unseeded ``random`` calls."""
    headers = _compound_header_exprs(stmt)
    if headers is None:
        _check_random_calls_in_expr(stmt, state, ctx)
        return
    for expr in headers:
        _check_random_calls_in_expr(expr, state, ctx)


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
    """Recognize empty ``set()``, ``list()``, ``dict()``, ``Counter()``, ``defaultdict(...)``."""
    func_name: str | None = None
    if isinstance(expr.func, ast.Name):
        func_name = expr.func.id
    elif isinstance(expr.func, ast.Attribute):
        func_name = expr.func.attr
    if func_name in {"set", "list", "tuple"} and not expr.args and not expr.keywords:
        return _CollectionInit(items=frozenset(), exact_len=0)
    if func_name in {"dict", "Counter"} and not expr.args and not expr.keywords:
        return _DictInit(keys=frozenset(), exact_len=0)
    if func_name == "defaultdict" and len(expr.args) <= 1 and not expr.keywords:
        return _DictInit(keys=frozenset(), exact_len=0)
    return None


def _eval_static_dict(expr: ast.Dict) -> _DictInit | None:
    """Evaluate a literal dict into a ``_DictInit`` when all keys are concrete."""
    keys: set[tuple[str, _ConstScalar]] = set()
    key_ints: dict[tuple[str, _ConstScalar], int] = {}
    for key_expr, val_expr in zip(expr.keys, expr.values):
        if key_expr is None:
            return None
        ck = _constant_key(key_expr)
        if ck is not None:
            keys.add(ck)
            int_val = _eval_static_int_literal(val_expr)
            if int_val is not None:
                key_ints[ck] = int_val
    return _DictInit(keys=frozenset(keys), exact_len=len(expr.keys), key_ints=key_ints)


def _eval_static_init(expr: ast.expr) -> _StaticInit | None:
    """Classify a variable's initial literal value before a loop."""
    result: _StaticInit | None = None
    if isinstance(expr, ast.Constant) and isinstance(expr.value, bool):
        result = _BoolInit(value=expr.value)
    elif (int_val := _eval_static_int_literal(expr)) is not None:
        result = _IntInit(value=int_val)
    elif isinstance(expr, (ast.List, ast.Set, ast.Tuple)):
        if not any(isinstance(elt, ast.Starred) for elt in expr.elts):
            items = {ck for elt in expr.elts if (ck := _constant_key(elt)) is not None}
            result = _CollectionInit(items=frozenset(items), exact_len=len(expr.elts))
    elif isinstance(expr, ast.Dict):
        result = _eval_static_dict(expr)
    elif isinstance(expr, ast.Call):
        result = _eval_static_collection_call(expr)
    return result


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
    )


def _state_assign_value(
    state: _ScopeState,
    assigned: frozenset[str],
    value: ast.expr,
) -> _ScopeState:
    """Update ``state`` after binding ``assigned`` names to ``value``."""
    is_rng = _is_random_instance_ctor(value, state.random_aliases)
    new_rng = (state.rng_vars | assigned) if is_rng else (state.rng_vars - assigned)
    new_init = {k: v for k, v in state.static_init.items() if k not in assigned}
    if len(assigned) == 1:
        only_name = next(iter(assigned))
        evaluated = _eval_static_init(value)
        if evaluated is not None:
            new_init[only_name] = evaluated
    return _ScopeState(
        defined=state.defined | assigned,
        rng_vars=new_rng,
        live_defs=_drop_names_from_defs(state.live_defs, assigned),
        base_helpers=state.base_helpers - assigned,
        random_aliases=state.random_aliases.without(assigned),
        static_init=new_init,
        proven_nonempty=state.proven_nonempty - assigned,
        proven_positive=state.proven_positive - assigned,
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
    )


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
        bound = frozenset(_bound_names_from_stmt(stmt))
        result = (False, _state_drop_bindings(state, bound, keep_defined=True))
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
        elif (
            isinstance(stmt, (ast.If, ast.With, ast.AsyncWith))
            or _is_try_node(stmt)
            or _is_match_node(stmt)
        ):
            hit, cur = _scan_rng_compound(stmt, cur, helpers)
        else:
            hit = _expr_uses_rng(stmt, cur.rng_vars, helpers, cur.random_aliases)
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
    assigned = _union_strs(_target_plain_names(t) for t in targets)
    if isinstance(value, ast.Call) and _is_random_instance_ctor(value, state.random_aliases):
        if _ctor_args_use_rng(value, state.rng_vars, helpers, state.random_aliases):
            return True, state
        return False, _state_assign_value(state, assigned, value)
    if _expr_uses_rng(value, state.rng_vars, helpers, state.random_aliases):
        return True, state
    return False, _state_assign_value(state, assigned, value)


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
    if (body_out.rng_vars - body_in.rng_vars) or _defs_grew(body_in.live_defs, body_out.live_defs):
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
    hit1, out1 = _scan_rng_stmts(stmt.body, state)
    if hit1:
        return True, out1
    hit2, out2 = _scan_rng_stmts(stmt.orelse, state)
    return (True, out2) if hit2 else (False, _merge_states(out1, out2))


def _scan_rng_with(
    stmt: ast.With | ast.AsyncWith,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan a ``with`` statement inside a loop for direct RNG use."""
    bound: set[str] = set()
    aliases = state.random_aliases
    for item in stmt.items:
        if _expr_uses_rng(item.context_expr, state.rng_vars, helpers, aliases):
            return True, state
        if item.optional_vars is not None:
            if _expr_uses_rng(item.optional_vars, state.rng_vars, helpers, aliases):
                return True, state
            bound.update(_target_plain_names(item.optional_vars))
    return _scan_rng_stmts(
        stmt.body, _state_drop_bindings(state, frozenset(bound), keep_defined=True)
    )


def _scan_rng_compound(
    stmt: ast.stmt,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan ``if``/``with``/``try``/``match`` inside a loop for direct RNG use."""
    if isinstance(stmt, ast.If):
        return _scan_rng_if(stmt, state, helpers)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _scan_rng_with(stmt, state, helpers)
    if _is_try_node(stmt):
        return _scan_rng_try(stmt, state)
    return _scan_rng_match(stmt, state, helpers)


def _scan_rng_try(stmt: ast.AST, state: _ScopeState) -> tuple[bool, _ScopeState]:
    """Scan a ``Try``/``TryStar`` statement inside a loop for RNG use."""
    body, handlers, orelse, finalbody = _try_parts(stmt)
    hit_b, body_out = _scan_rng_stmts(body, state)
    if hit_b:
        return True, body_out
    h_in = _merge_states(state, body_out)
    exits: list[_ScopeState] = []
    if orelse:
        hit_o, o_out = _scan_rng_stmts(orelse, body_out)
        if hit_o:
            return True, o_out
        exits.append(o_out)
    else:
        exits.append(body_out)
    for handler in handlers:
        drop = frozenset({handler.name}) if handler.name else _EMPTY_STRS
        hit_h, h_out = _scan_rng_stmts(
            handler.body, _state_drop_bindings(h_in, drop, keep_defined=True)
        )
        if hit_h:
            return True, h_out
        exits.append(h_out)
    if not handlers:
        exits.append(state)
    merged = _merge_states(*exits)
    return _scan_rng_stmts(finalbody, merged) if finalbody else (False, merged)


def _scan_rng_match(
    stmt: ast.AST,
    state: _ScopeState,
    helpers: frozenset[str],
) -> tuple[bool, _ScopeState]:
    """Scan a Python 3.10+ ``Match`` statement inside a loop for RNG use."""
    subject, cases = _match_subject_and_cases(stmt)
    if subject is not None and _expr_uses_rng(
        subject, state.rng_vars, helpers, state.random_aliases
    ):
        return True, state
    exits: list[_ScopeState] = []
    has_wild = False
    for case in cases:
        pat: object = getattr(case, "pattern", None)
        pnames = _match_pattern_names(pat if isinstance(pat, ast.AST) else None)
        c_in = _state_drop_bindings(state, pnames, keep_defined=True)
        guard: object = getattr(case, "guard", None)
        if isinstance(guard, ast.expr):
            c_helpers = _compute_rng_helpers(c_in.live_defs, c_in.rng_vars, c_in.base_helpers)
            if _expr_uses_rng(guard, c_in.rng_vars, c_helpers, c_in.random_aliases):
                return True, c_in
        hit_c, c_out = _scan_rng_stmts(_stmt_list_attr(case, "body"), c_in)
        if hit_c:
            return True, c_out
        exits.append(c_out)
        if _is_irrefutable_match_case(case):
            has_wild = True
    if not has_wild or not exits:
        exits.append(state)
    return False, _merge_states(*exits)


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
    if (body_out.rng_vars - body_in.rng_vars) or _defs_grew(body_in.live_defs, body_out.live_defs):
        hit2, _ = _scan_rng_stmts(loop_node.body, _merge_states(body_in, body_out))
        return hit2
    return False


# --- Witness Collection & Positive Post-Loop Assertion Verification ---


def _eligible_loop_vars(loop_node: _LoopNode, state: _ScopeState) -> frozenset[str]:
    """Return pre-loop variables eligible to serve as reachability/coverage witnesses."""
    clobbered: set[str] = set()
    if isinstance(loop_node, (ast.For, ast.AsyncFor)):
        clobbered.update(_target_plain_names(loop_node.target))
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
        if isinstance(arg0, ast.Dict):
            for key_expr in arg0.keys:
                if key_expr is not None and (ck := _constant_key(key_expr)) is not None:
                    out.add(_SubscriptWitness(name=root, key_type=ck[0], key_value=ck[1]))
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
        if isinstance(stmt.op, ast.BitOr):
            for kt, kv in _tags_from_literal_container(stmt.value):
                out.add(_TagWitness(name=stmt.target.id, key_type=kt, key_value=kv))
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
    if _is_try_node(stmt):
        body, handlers, orelse, finalbody = _try_parts(stmt)
        return [
            (body, True),
            *((h.body, True) for h in handlers),
            (orelse, True),
            (finalbody, branch_flag),
        ]
    if _is_match_node(stmt):
        _, cases = _match_subject_and_cases(stmt)
        return [(_stmt_list_attr(case, "body"), True) for case in cases]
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


def _initial_floor_for_token(
    token: _WitnessToken,
    static_init: Mapping[str, _StaticInit],
) -> int:
    """Return known pre-loop numeric/length baseline for ``token`` (0 when unknown)."""
    if isinstance(token, _VarWitness):
        init = static_init.get(token.name)
        if isinstance(init, _IntInit):
            return init.value
        if isinstance(init, (_CollectionInit, _DictInit)):
            return init.exact_len
        return 0
    if isinstance(token, _SubscriptWitness):
        init = static_init.get(token.name)
        if isinstance(init, _DictInit):
            return init.key_ints.get((token.key_type, token.key_value), 0)
    return 0


def _token_already_truthy_at_init(
    token: _WitnessToken,
    static_init: Mapping[str, _StaticInit],
) -> bool:
    """Return True if ``token`` was statically already truthy/present before the loop."""
    init = static_init.get(token.name)
    if isinstance(token, _VarWitness):
        if isinstance(init, _BoolInit):
            return init.value
        if isinstance(init, _IntInit):
            return init.value != 0
        return isinstance(init, (_CollectionInit, _DictInit)) and init.exact_len > 0
    if isinstance(token, _SubscriptWitness):
        return (
            isinstance(init, _DictInit)
            and init.key_ints.get((token.key_type, token.key_value), 0) != 0
        )
    return isinstance(init, _CollectionInit) and (token.key_type, token.key_value) in init.items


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


def _comparison_proves_positive(
    token: _WitnessToken,
    op: ast.cmpop,
    bound: ast.expr,
    env: _PostLoopEnv,
) -> bool:
    """Return True if ``token <op> bound`` proves strictly positive growth above init floor."""
    floor = _initial_floor_for_token(token, env.static_init)
    num = _eval_static_int(bound, env.static_init)
    proven = False
    if isinstance(op, ast.Gt):
        proven = (
            num >= floor
            if num is not None
            else (floor == 0 and _expr_is_known_positive_count(bound, env))
        )
    elif isinstance(op, (ast.GtE, ast.Eq)):
        proven = (
            num > floor
            if num is not None
            else (floor == 0 and _expr_is_known_positive_count(bound, env))
        )
    elif isinstance(op, ast.NotEq):
        if num is not None:
            proven = num == floor
        else:
            empty_init = _eval_static_init(bound)
            proven = (
                floor == 0
                and isinstance(empty_init, (_CollectionInit, _DictInit))
                and empty_init.exact_len == 0
            )
    return proven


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


def _check_membership_and_set_compare(
    lhs: ast.expr,
    op: ast.cmpop,
    rhs: ast.expr,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Detect ``'tag' in seen``, ``seen == {'a', 'b'}``, and subset/superset comparisons."""
    if isinstance(op, ast.In) and isinstance(rhs, ast.Name):
        ck = _constant_key(lhs)
        if ck is not None:
            tag_tok = _TagWitness(name=rhs.id, key_type=ck[0], key_value=ck[1])
            if _token_is_live(tag_tok, env) and not _token_already_truthy_at_init(
                tag_tok, env.static_init
            ):
                out.add(tag_tok)
            sub_tok = _SubscriptWitness(name=rhs.id, key_type=ck[0], key_value=ck[1])
            init = env.static_init.get(rhs.id)
            if _token_is_live(sub_tok, env) and (
                not isinstance(init, _DictInit) or ck not in init.keys
            ):
                out.add(sub_tok)
        var_tok = _VarWitness(rhs.id)
        if _token_is_live(var_tok, env) and not _token_already_truthy_at_init(
            var_tok, env.static_init
        ):
            out.add(var_tok)

    if isinstance(op, (ast.Eq, ast.GtE, ast.Gt)) and isinstance(lhs, ast.Name):
        _record_container_literal_match(lhs.id, rhs, env, out)
    if isinstance(op, (ast.Eq, ast.LtE, ast.Lt)) and isinstance(rhs, ast.Name):
        _record_container_literal_match(rhs.id, lhs, env, out)


def _record_container_literal_match(
    name: str,
    literal_expr: ast.expr,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Record witnesses proven by ``name == <non-empty literal>`` or ``name >= <literal set>``."""
    for kt, kv in _tags_from_literal_container(literal_expr):
        tag_tok = _TagWitness(name=name, key_type=kt, key_value=kv)
        if _token_is_live(tag_tok, env) and not _token_already_truthy_at_init(
            tag_tok, env.static_init
        ):
            out.add(tag_tok)
    lit_init = _eval_static_init(literal_expr)
    if isinstance(lit_init, (_CollectionInit, _DictInit)) and lit_init.exact_len > 0:
        var_tok = _VarWitness(name)
        floor = _initial_floor_for_token(var_tok, env.static_init)
        if _token_is_live(var_tok, env) and lit_init.exact_len > floor:
            out.add(var_tok)
        if isinstance(lit_init, _DictInit):
            for kt, kv in lit_init.keys:
                sub_tok = _SubscriptWitness(name=name, key_type=kt, key_value=kv)
                if _token_is_live(sub_tok, env):
                    init_val = lit_init.key_ints.get((kt, kv))
                    if init_val is None or init_val > _initial_floor_for_token(
                        sub_tok, env.static_init
                    ):
                        out.add(sub_tok)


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
            if tok is not None and not _token_already_truthy_at_init(tok, env.static_init):
                out.add(tok)
        if isinstance(op, ast.Is) and isinstance(lhs, ast.Constant) and lhs.value is True:
            tok, _ = _resolve_metric_token(rhs, env)
            if tok is not None and not _token_already_truthy_at_init(tok, env.static_init):
                out.add(tok)

        lhs_tok, _ = _resolve_metric_token(lhs, env)
        if lhs_tok is not None and _comparison_proves_positive(lhs_tok, op, rhs, env):
            out.add(lhs_tok)

        flipped = _flip_cmp_op(op)
        rhs_tok, _ = _resolve_metric_token(rhs, env)
        if (
            rhs_tok is not None
            and flipped is not None
            and _comparison_proves_positive(rhs_tok, flipped, lhs, env)
        ):
            out.add(rhs_tok)

        _check_membership_and_set_compare(lhs, op, rhs, env, out)


def _check_all_values_positive_call(
    call: ast.Call,
    env: _PostLoopEnv,
    out: set[_WitnessToken],
) -> None:
    """Recognize ``all(v > 0 for v in counts.values())`` when ``counts`` is known non-empty."""
    if len(call.args) != 1 or not isinstance(call.args[0], ast.GeneratorExp):
        return
    gen = call.args[0]
    if len(gen.generators) != 1 or gen.generators[0].ifs:
        return
    comp = gen.generators[0]
    if not (
        isinstance(comp.target, ast.Name)
        and isinstance(comp.iter, ast.Call)
        and isinstance(comp.iter.func, ast.Attribute)
        and comp.iter.func.attr == "values"
        and isinstance(comp.iter.func.value, ast.Name)
        and not comp.iter.args
        and not comp.iter.keywords
    ):
        return
    dict_name = comp.iter.func.value.id
    loop_var = comp.target.id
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
    if _VarWitness(loop_var) not in _collect_positive_witnesses_in_expr(gen.elt, probe_env):
        return
    init = env.static_init.get(dict_name)
    if isinstance(init, _DictInit) and init.exact_len > 0:
        for kt, kv in init.keys:
            sub_tok = _SubscriptWitness(name=dict_name, key_type=kt, key_value=kv)
            if _token_is_live(sub_tok, env) and init.key_ints.get((kt, kv), 0) == 0:
                out.add(sub_tok)
    elif dict_name in env.proven_nonempty:
        var_tok = _VarWitness(dict_name)
        if _token_is_live(var_tok, env):
            out.add(var_tok)


def _check_any_call_witness(arg: ast.expr, env: _PostLoopEnv, out: set[_WitnessToken]) -> None:
    """Recognize ``any(w)`` or ``any(... for x in w)`` as proving ``w`` non-empty."""
    if isinstance(arg, ast.GeneratorExp) and len(arg.generators) == 1:
        iter_expr = arg.generators[0].iter
        if isinstance(iter_expr, ast.Name):
            var_tok = _VarWitness(iter_expr.id)
            if _token_is_live(var_tok, env) and not _token_already_truthy_at_init(
                var_tok, env.static_init
            ):
                out.add(var_tok)
        return
    tok, _ = _resolve_metric_token(arg, env)
    if tok is not None and not _token_already_truthy_at_init(tok, env.static_init):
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
            if tok is not None and not _token_already_truthy_at_init(tok, env.static_init):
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
        _record_container_literal_match(call.func.value.id, call.args[0], env, out)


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
            newly_nonempty = frozenset(t.name for t in found if isinstance(t, _VarWitness))
            if newly_nonempty:
                cur_env = _PostLoopEnv(
                    live_vars=cur_env.live_vars,
                    live_subscripts=cur_env.live_subscripts,
                    live_tags=cur_env.live_tags,
                    var_aliases=cur_env.var_aliases,
                    len_aliases=cur_env.len_aliases,
                    static_init=cur_env.static_init,
                    proven_nonempty=cur_env.proven_nonempty | newly_nonempty,
                    proven_positive=cur_env.proven_positive | newly_nonempty,
                )
        return out

    if isinstance(expr, ast.Compare):
        _check_compare_witnesses(expr, env, out)
        return out

    if isinstance(expr, ast.Call):
        _check_call_witnesses(expr, env, out)
        return out

    tok, _ = _resolve_metric_token(expr, env)
    if tok is not None and not _token_already_truthy_at_init(tok, env.static_init):
        out.add(tok)
    return out


def _update_post_loop_env_for_assign(
    targets: Sequence[ast.expr],
    value: ast.expr,
    env: _PostLoopEnv,
) -> _PostLoopEnv:
    """Track simple post-loop aliases and drop overwritten witness variables."""
    assigned = _union_strs(_target_plain_names(t) for t in targets)
    if not assigned:
        return env
    new_live_vars = env.live_vars - assigned
    new_live_subs = frozenset(s for s in env.live_subscripts if s.name not in assigned)
    new_live_tags = frozenset(t for t in env.live_tags if t.name not in assigned)
    new_var_aliases = {k: v for k, v in env.var_aliases.items() if k not in assigned}
    new_len_aliases = {k: v for k, v in env.len_aliases.items() if k not in assigned}
    new_init = {k: v for k, v in env.static_init.items() if k not in assigned}

    if len(assigned) == 1:
        only_name = next(iter(assigned))
        tok, is_len = _resolve_metric_token(value, env)
        if tok is not None:
            if is_len:
                new_len_aliases[only_name] = tok
            else:
                new_var_aliases[only_name] = tok
        else:
            lit_init = _eval_static_init(value)
            if lit_init is not None:
                new_init[only_name] = lit_init

    return _PostLoopEnv(
        live_vars=new_live_vars,
        live_subscripts=new_live_subs,
        live_tags=new_live_tags,
        var_aliases=new_var_aliases,
        len_aliases=new_len_aliases,
        static_init=new_init,
        proven_nonempty=env.proven_nonempty - assigned,
        proven_positive=env.proven_positive - assigned,
    )


def _apply_post_loop_assert(
    stmt: ast.Assert,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> _PostLoopEnv:
    """Record positive witnesses and proven non-empty/positive vars from one post-loop assert."""
    proven.update(_collect_positive_witnesses_in_expr(stmt.test, cur))
    extra_pos, extra_nonempty = _proven_vars_from_assert(stmt.test, cur.static_init)
    if not (extra_pos or extra_nonempty):
        return cur
    return _PostLoopEnv(
        live_vars=cur.live_vars,
        live_subscripts=cur.live_subscripts,
        live_tags=cur.live_tags,
        var_aliases=cur.var_aliases,
        len_aliases=cur.len_aliases,
        static_init=cur.static_init,
        proven_nonempty=cur.proven_nonempty | extra_nonempty,
        proven_positive=cur.proven_positive | extra_pos,
    )


def _scan_post_loop_try(
    stmt: ast.AST,
    cur: _PostLoopEnv,
    proven: set[_WitnessToken],
) -> _PostLoopEnv:
    """Scan unconditional parts of a post-loop ``Try``/``TryStar`` statement."""
    body, _, orelse, finalbody = _try_parts(stmt)
    for part in (body, orelse, finalbody):
        if part:
            sub_proven, cur = _scan_post_loop_must_assert(part, cur)
            proven.update(sub_proven)
    return cur


def _scan_post_loop_must_assert(
    stmts: Sequence[ast.stmt],
    env: _PostLoopEnv,
) -> tuple[set[_WitnessToken], _PostLoopEnv]:
    """Collect witness tokens unconditionally asserted positive across ``stmts``."""
    proven: set[_WitnessToken] = set()
    cur = env
    for stmt in stmts:
        if isinstance(stmt, _SCOPE_BOUNDARY_TYPES):
            continue
        if isinstance(stmt, ast.Assert):
            cur = _apply_post_loop_assert(stmt, cur, proven)
        elif isinstance(stmt, ast.Assign):
            cur = _update_post_loop_env_for_assign(stmt.targets, stmt.value, cur)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            cur = _update_post_loop_env_for_assign([stmt.target], stmt.value, cur)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            sub_proven, cur = _scan_post_loop_must_assert(stmt.body, cur)
            proven.update(sub_proven)
        elif isinstance(stmt, ast.If) and stmt.orelse:
            b_proven, _ = _scan_post_loop_must_assert(stmt.body, cur)
            e_proven, _ = _scan_post_loop_must_assert(stmt.orelse, cur)
            proven.update(b_proven & e_proven)
        elif _is_try_node(stmt):
            cur = _scan_post_loop_try(stmt, cur, proven)
        elif isinstance(stmt, (ast.Return, ast.Raise)):
            break
    return proven, cur


def _has_positive_post_loop_witness(
    post_stmts: Sequence[ast.stmt],
    state: _ScopeState,
    candidates: set[_WitnessToken],
) -> bool:
    """Return True if unconditional post-loop assertions verify any token in ``candidates``."""
    if not candidates:
        return False
    env = _PostLoopEnv(
        live_vars=frozenset(t.name for t in candidates if isinstance(t, _VarWitness)),
        live_subscripts=frozenset(t for t in candidates if isinstance(t, _SubscriptWitness)),
        live_tags=frozenset(t for t in candidates if isinstance(t, _TagWitness)),
        var_aliases={},
        len_aliases={},
        static_init=state.static_init,
        proven_nonempty=state.proven_nonempty,
        proven_positive=state.proven_positive,
    )
    proven, _ = _scan_post_loop_must_assert(post_stmts, env)
    return bool(proven & candidates)


def _proven_vars_from_assert(
    expr: ast.expr,
    static_init: Mapping[str, _StaticInit],
) -> tuple[frozenset[str], frozenset[str]]:
    """Extract variable names proven positive or non-empty by ``assert <expr>``."""
    pos: set[str] = set()
    nonempty: set[str] = set()
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        for val in expr.values:
            p, n = _proven_vars_from_assert(val, static_init)
            pos.update(p)
            nonempty.update(n)
        return frozenset(pos), frozenset(nonempty)
    if isinstance(expr, ast.Name):
        nonempty.add(expr.id)
    elif (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in {"bool", "len"}
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Name)
    ):
        nonempty.add(expr.args[0].id)
    elif isinstance(expr, ast.Compare):
        operands = [expr.left, *expr.comparators]
        for idx, op in enumerate(expr.ops):
            lhs, rhs = operands[idx], operands[idx + 1]
            _record_proven_compare(lhs, op, rhs, static_init, out=(pos, nonempty))
            flipped = _flip_cmp_op(op)
            if flipped is not None:
                _record_proven_compare(rhs, flipped, lhs, static_init, out=(pos, nonempty))
    return frozenset(pos), frozenset(nonempty)


def _record_proven_compare(
    lhs: ast.expr,
    op: ast.cmpop,
    rhs: ast.expr,
    static_init: Mapping[str, _StaticInit],
    *,
    out: tuple[set[str], set[str]],
) -> None:
    """Record one side of a comparison proving a variable positive or non-empty."""
    pos, nonempty = out
    num = _eval_static_int(rhs, static_init)
    if num is None:
        return
    is_pos = (
        (isinstance(op, ast.Gt) and num >= 0)
        or (isinstance(op, (ast.GtE, ast.Eq)) and num > 0)
        or (isinstance(op, ast.NotEq) and num == 0)
    )
    if not is_pos:
        return
    if isinstance(lhs, ast.Name):
        pos.add(lhs.id)
    elif (
        isinstance(lhs, ast.Call)
        and isinstance(lhs.func, ast.Name)
        and lhs.func.id == "len"
        and len(lhs.args) == 1
        and isinstance(lhs.args[0], ast.Name)
    ):
        nonempty.add(lhs.args[0].id)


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


def _stmts_contain_loop_exit(stmts: Sequence[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains ``continue``, ``break``, or ``return`` for this loop."""
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (ast.Continue, ast.Break, ast.Return)):
            return True
        if isinstance(stmt, _LOOP_OR_SCOPE_TYPES):
            continue
        for block in _child_stmt_blocks(stmt):
            stack.extend(block)
    return False


def _stmt_can_conditionally_exit_loop(stmt: ast.stmt) -> bool:
    """Return True if ``stmt`` is an ``if`` that may exit the current loop iteration early."""
    if not isinstance(stmt, ast.If):
        return False
    return any(_stmts_contain_loop_exit(branch) for branch in _flatten_if_branches(stmt))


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
    exclusive_candidates = region_witnesses - outside_witnesses
    if not _has_positive_post_loop_witness(
        loop_ctx.post_stmts, loop_ctx.state, exclusive_candidates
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
                tail = block[idx + 1 :]
                if (
                    tail
                    and _stmt_can_conditionally_exit_loop(stmt)
                    and _stmts_contain_assert_in_scope(tail)
                ):
                    _check_conditional_region(tail, loop_ctx, ctx)
                continue
            for child_block in _child_stmt_blocks(stmt):
                walk_loop_block(child_block)

    walk_loop_block(loop_ctx.loop_node.body)


# --- Unified Block-Level Analyzer ---


def _check_try_block(
    stmt: ast.AST,
    state: _ScopeState,
    trailing_stmts: Sequence[ast.stmt],
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze ``Try``/``TryStar`` blocks and thread flow state cleanly."""
    body, handlers, orelse, finalbody = _try_parts(stmt)
    body_out = _check_block(body, state, [*orelse, *finalbody, *trailing_stmts], ctx)
    h_in = _merge_states(state, body_out)
    exits: list[_ScopeState] = []
    if orelse:
        exits.append(_check_block(orelse, body_out, [*finalbody, *trailing_stmts], ctx))
    else:
        exits.append(body_out)
    for handler in handlers:
        drop = frozenset({handler.name}) if handler.name else _EMPTY_STRS
        exits.append(
            _check_block(
                handler.body,
                _state_drop_bindings(h_in, drop, keep_defined=True),
                [*finalbody, *trailing_stmts],
                ctx,
            )
        )
    if not handlers:
        exits.append(state)
    merged = _merge_states(*exits)
    if finalbody:
        return _check_block(finalbody, merged, trailing_stmts, ctx)
    return merged


def _check_match_block(
    stmt: ast.AST,
    state: _ScopeState,
    trailing_stmts: Sequence[ast.stmt],
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze Python 3.10+ ``Match`` blocks and thread flow state cleanly."""
    _, cases = _match_subject_and_cases(stmt)
    exits: list[_ScopeState] = []
    has_wild = False
    for case in cases:
        pat: object = getattr(case, "pattern", None)
        pnames = _match_pattern_names(pat if isinstance(pat, ast.AST) else None)
        c_in = _state_drop_bindings(state, pnames, keep_defined=True)
        guard: object = getattr(case, "guard", None)
        if isinstance(guard, ast.expr):
            _check_random_calls_in_expr(guard, c_in, ctx)
        exits.append(_check_block(_stmt_list_attr(case, "body"), c_in, trailing_stmts, ctx))
        if _is_irrefutable_match_case(case):
            has_wild = True
    if not has_wild or not exits:
        exits.append(state)
    return _merge_states(*exits)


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


def _check_loop_block(
    stmt: _LoopNode,
    state: _ScopeState,
    rest_after: Sequence[ast.stmt],
    ctx: _CheckContext,
) -> _ScopeState:
    """Check Rules (4) and (5b) on ``stmt`` and recurse into loop body and ``orelse``."""
    eligible = _eligible_loop_vars(stmt, state)
    loop_ctx = _LoopCheckContext(
        loop_node=stmt,
        eligible=eligible,
        state=state,
        post_stmts=rest_after,
    )
    _check_conditional_assertions_in_loop(loop_ctx, ctx)

    if _loop_uses_rng(stmt, state) and _stmts_contain_assert_in_scope(stmt.body):
        candidates = _collect_witnesses(stmt.body, eligible, in_branch=False)
        if not _has_positive_post_loop_witness(rest_after, state, candidates):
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
    body_in = _state_drop_bindings(state, target_names, keep_defined=True)
    body_trailing: list[ast.stmt] = (
        list(rest_after) if _stmts_contain_break_in_loop(stmt.body) else [*stmt.orelse, *rest_after]
    )
    body_out = _check_block(stmt.body, body_in, body_trailing, ctx)
    orelse_out = _check_block(stmt.orelse, _merge_states(state, body_out), rest_after, ctx)
    return _merge_states(state, body_out, orelse_out)


def _check_func_def(stmt: _FuncNode, state: _ScopeState, ctx: _CheckContext) -> _ScopeState:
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
    )
    outer_helpers = _compute_rng_helpers(
        enclosing.live_defs, enclosing.rng_vars, enclosing.base_helpers
    )
    fn_params = _func_param_names(stmt)
    fn_locals = _func_local_bound_names(stmt)
    rng_params = _func_rng_param_names(stmt, enclosing.random_aliases)
    body_state = _ScopeState(
        defined=(enclosing.defined - fn_locals) | fn_params,
        rng_vars=(enclosing.rng_vars - fn_locals) | rng_params,
        live_defs={},
        base_helpers=outer_helpers - fn_locals,
        random_aliases=enclosing.random_aliases.without(fn_locals),
        static_init={k: v for k, v in enclosing.static_init.items() if k not in fn_locals},
        proven_nonempty=enclosing.proven_nonempty - fn_locals,
        proven_positive=enclosing.proven_positive - fn_locals,
    )
    _check_block(stmt.body, body_state, (), ctx)
    return enclosing


def _check_class_def(stmt: ast.ClassDef, state: _ScopeState, ctx: _CheckContext) -> _ScopeState:
    """Register ``stmt`` in the enclosing scope and analyze its class body."""
    enclosing = _state_drop_bindings(state, frozenset({stmt.name}), keep_defined=True)
    class_state = _ScopeState(
        defined=enclosing.defined,
        rng_vars=enclosing.rng_vars,
        live_defs={},
        base_helpers=_compute_rng_helpers(
            enclosing.live_defs, enclosing.rng_vars, enclosing.base_helpers
        ),
        random_aliases=enclosing.random_aliases,
        static_init=enclosing.static_init,
        proven_nonempty=enclosing.proven_nonempty,
        proven_positive=enclosing.proven_positive,
    )
    _check_block(stmt.body, class_state, (), ctx)
    return enclosing


def _check_simple_stmt(
    stmt: ast.stmt,
    state: _ScopeState,
    ctx: _CheckContext,
) -> _ScopeState | None:
    """Update scope state for import/delete/assign/assert statements, or return None."""
    result: _ScopeState | None = None
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        bound = frozenset(_bound_names_from_stmt(stmt))
        dropped = _state_drop_bindings(state, bound, keep_defined=True)
        new_aliases = _apply_random_import(stmt, state.random_aliases, ctx)
        result = _ScopeState(
            defined=dropped.defined,
            rng_vars=dropped.rng_vars,
            live_defs=dropped.live_defs,
            base_helpers=dropped.base_helpers,
            random_aliases=new_aliases,
            static_init=dropped.static_init,
            proven_nonempty=dropped.proven_nonempty,
            proven_positive=dropped.proven_positive,
        )
    elif isinstance(stmt, ast.Delete):
        result = _state_drop_bindings(
            state, frozenset(_bound_names_from_stmt(stmt)), keep_defined=False
        )
    elif isinstance(stmt, ast.Assign):
        assigned = _union_strs(_target_plain_names(t) for t in stmt.targets)
        result = _state_assign_value(state, assigned, stmt.value)
    elif isinstance(stmt, ast.AnnAssign):
        assigned = _target_plain_names(stmt.target)
        result = (
            _state_assign_value(state, assigned, stmt.value)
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
            )
        )
    elif isinstance(stmt, ast.Assert):
        extra_pos, extra_nonempty = _proven_vars_from_assert(stmt.test, state.static_init)
        result = (
            _ScopeState(
                defined=state.defined,
                rng_vars=state.rng_vars,
                live_defs=state.live_defs,
                base_helpers=state.base_helpers,
                random_aliases=state.random_aliases,
                static_init=state.static_init,
                proven_nonempty=state.proven_nonempty | extra_nonempty,
                proven_positive=state.proven_positive | extra_pos,
            )
            if (extra_pos or extra_nonempty)
            else state
        )
    return result


def _check_block(
    stmts: Sequence[ast.stmt],
    state: _ScopeState,
    trailing_stmts: Sequence[ast.stmt],
    ctx: _CheckContext,
) -> _ScopeState:
    """Analyze a sequential statement block for Rules (4), (5a), and (5b)."""
    cur = state
    for idx, stmt in enumerate(stmts):
        rest_after = [*stmts[idx + 1 :], *trailing_stmts]
        _check_stmt_header_random_calls(stmt, cur, ctx)

        simple_next = _check_simple_stmt(stmt, cur, ctx)
        if simple_next is not None:
            cur = simple_next
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = _check_func_def(stmt, cur, ctx)
        elif isinstance(stmt, ast.ClassDef):
            cur = _check_class_def(stmt, cur, ctx)
        elif isinstance(stmt, _LOOP_NODE_TYPES):
            cur = _check_loop_block(stmt, cur, rest_after, ctx)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            bound = _union_strs(
                _target_plain_names(item.optional_vars)
                for item in stmt.items
                if item.optional_vars is not None
            )
            cur = _check_block(
                stmt.body,
                _state_drop_bindings(cur, bound, keep_defined=True),
                rest_after,
                ctx,
            )
        elif isinstance(stmt, ast.If):
            out_b = _check_block(stmt.body, cur, rest_after, ctx)
            out_e = _check_block(stmt.orelse, cur, rest_after, ctx)
            cur = _merge_states(out_b, out_e)
        elif _is_try_node(stmt):
            cur = _check_try_block(stmt, cur, rest_after, ctx)
        elif _is_match_node(stmt):
            cur = _check_match_block(stmt, cur, rest_after, ctx)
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
        elif _is_try_node(node):
            _check_try_node(node, builtins_aliases, ctx)

    initial_state = _ScopeState(random_aliases=_collect_module_random_aliases(tree.body))
    _check_block(tree.body, initial_state, (), ctx)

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


def collect_python_files(raw_paths: Sequence[str]) -> tuple[list[Path], list[Violation]]:
    """Expand file and directory CLI targets into deterministic Python file paths."""
    files: list[Path] = []
    violations: list[Violation] = []
    seen: set[Path] = set()

    for raw in raw_paths:
        target = Path(raw)
        if target.is_dir():
            found = [
                candidate
                for candidate in sorted(target.rglob("*.py"))
                if not _is_ignored_path(candidate, target)
            ]
            if not found:
                violations.append(
                    Violation(
                        path=raw,
                        line=1,
                        code=CODE_NO_FILES,
                        message="directory contains no Python files to check",
                    )
                )
                continue
            for candidate in found:
                if candidate.is_symlink() and not candidate.exists():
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
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(candidate)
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
