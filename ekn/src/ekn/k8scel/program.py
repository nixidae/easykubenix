"""Compile and run one expression as Kubernetes does."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast, override

import celpy
import lark
from celpy import celtypes
from celpy.celparser import CELParseError
from celpy.evaluation import (
    CELEvalError,
    Evaluator,
    Result,
    field_selection,
    macro_has,
    member_macros,
    optional_entry,
    qualified_name,
)

from ekn.k8scel.library import FUNCTIONS, GLOBAL_FUNCTIONS, MACROS, TYPES, declared
from ekn.k8scel.literals import kubernetes_literal
from ekn.k8scel.typed import Object
from ekn.k8scel.values import cel_type, failure, type_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from celpy.evaluation import Activation

type Tree = lark.Tree[lark.Token]


class _Literal(celtypes.MapType):
    """A map with keys that celpy's own refuses. Only `m[key]` refuses them in Kubernetes."""

    __slots__ = ()

    @override
    def __getitem__(self, key: Any) -> Any:
        return dict.__getitem__(self, key)

    @override
    def __eq__(self, other: object) -> bool:
        return super().__eq__(other)

    __hash__ = None  # type: ignore[assignment]  # as every dict


class _Evaluator(Evaluator):
    @override
    def macro_expression(self, ast: Tree) -> Callable[[Activation], Result]:
        return lambda activation: cast("Result", type(self)(ast, activation=activation).visit(ast))

    @override
    def macro_has_eval(self, exprlist: Tree) -> Result:
        """`has(e.f)`. A field that does not fit its schema is an error."""
        member, name = field_selection(exprlist)
        value: Any = self.visit(member)
        if isinstance(value, Object) and name in value and isinstance(value[name], CELEvalError):
            return cast("Result", value[name])
        return macro_has(self.activation, name, lambda _: value)

    @override
    def mapinits(self, tree: Tree) -> Result:
        """A map literal. The last of two equal keys wins, and more types than celpy has may be a key."""
        values = self.visit_children(tree)
        for value in values:
            if isinstance(value, CELEvalError):
                return value
        found = _Literal()
        for key_tree, key, item in zip(tree.children[0::2], values[0::2], values[1::2], strict=True):
            optional = cast("Tree", key_tree).data == "opt_expr"
            for name, value in optional_entry(key, item) if optional else [(key, item)]:
                if isinstance(value, CELEvalError):
                    return value
                if isinstance(name, bytes | list | dict | celtypes.OptionalType):
                    return failure(f"unsupported key type: {type_name(cel_type(name))}")
                # Not `found[name]`, which refuses null, a duration and a type.
                dict.__setitem__(found, name, value)
        return found


class _Runner(celpy.InterpretedRunner):
    @override
    def evaluate(self, context: Any) -> celtypes.Value:
        return _Evaluator(ast=self.ast, activation=self.new_activation()).evaluate(context)


@dataclass(frozen=True, slots=True)
class Program:
    """An expression that Kubernetes 1.*minor* would look up every name of."""

    runner: celpy.Runner
    #: The variables it reads.
    variables: frozenset[str]

    def run(self, activation: Mapping[str, Any]) -> Result:
        """The value, or the error."""
        try:
            return cast("Result", self.runner.evaluate({**TYPES, **activation}))
        except CELEvalError as exc:
            return exc
        except (TypeError, ValueError, ArithmeticError, LookupError) as exc:
            # celpy's macros let the errors of a value through.
            return failure(str(exc))


def _tokens(tree: Tree) -> list[Tree]:
    return [child for child in tree.children if isinstance(child, lark.Tree)]


def _arguments(tree: Tree) -> list[Tree]:
    """The arguments of a call node, whose last child is the list of them."""
    last = tree.children[-1]
    return _tokens(last) if isinstance(last, lark.Tree) and last.data == "exprlist" else []


@dataclass(frozen=True, slots=True)
class _Names:
    """The names that an expression uses and nothing in it binds."""

    minor: int

    def undeclared(self, tree: Tree, bound: frozenset[str]) -> Iterator[tuple[str, bool]]:
        """Each such name, and whether it is a variable. The others are functions that Kubernetes has not."""
        match tree.data:
            case "ident" | "dot_ident":
                name = str(tree.children[0])
                if name not in TYPES and (tree.data == "dot_ident" or name not in bound):
                    yield name, True
            case "ident_arg" | "dot_ident_arg":
                yield from self._call(tree, bound)
            case "member_dot_arg":
                yield from self._member_call(tree, bound)
            case "member_object":
                yield f"{qualified_name(cast('Tree', tree.children[0]))}{{}}", False
            case "member_dot" if self._qualified(tree, bound) in TYPES:
                pass
            case _:
                for child in _tokens(tree):
                    yield from self.undeclared(child, bound)

    @staticmethod
    def _qualified(tree: Tree, bound: frozenset[str]) -> str:
        name = qualified_name(tree)
        return "" if name is None or name.partition(".")[0] in bound else name

    def _call(self, tree: Tree, bound: frozenset[str]) -> Iterator[tuple[str, bool]]:
        name, arguments = str(tree.children[0]), _arguments(tree)
        if (name, len(arguments), False) not in MACROS and not declared(name, member=False, minor=self.minor):
            yield name, False
        for argument in arguments:
            yield from self.undeclared(argument, bound)

    def _member_call(self, tree: Tree, bound: frozenset[str]) -> Iterator[tuple[str, bool]]:
        receiver, name = cast("Tree", tree.children[0]), str(tree.children[1])
        arguments = _arguments(tree)
        namespace = self._qualified(receiver, bound)
        if namespace and f"{namespace}.{name}" in GLOBAL_FUNCTIONS:
            pass
        elif (name, len(arguments), True) in MACROS:
            yield from self.undeclared(receiver, bound)
            count = member_macros[name, len(arguments)].variables
            variables = {qualified_name(argument) or "" for argument in arguments[:count]}
            arguments, bound = arguments[count:], bound | variables
        elif declared(name, member=True, minor=self.minor):
            yield from self.undeclared(receiver, bound)
        else:
            # `nope.f(x)` is one unknown name, so say all of it.
            yield f"{namespace}.{name}" if namespace and "." not in namespace else name, False
            return
        for argument in arguments:
            yield from self.undeclared(argument, bound)


def _read_literals(tree: Tree) -> bool:
    """Give each literal of *tree* the text that Kubernetes reads. False when its parser refuses one."""
    for node in tree.iter_subtrees():
        if node.data == "literal":
            token = kubernetes_literal(cast("lark.Token", node.children[0]))
            if token is None:
                return False
            node.children[0] = token
    return True


_ENVIRONMENT = celpy.Environment(runner_class=_Runner)


def compile_expression(text: str, variables: frozenset[str], *, minor: int) -> Program | str:
    """*text* for Kubernetes 1.*minor*, where a rule may read *variables*.

    Kubernetes refuses an expression with a name it does not know. Here such
    an expression gives that name, or "syntax", because no verdict on an
    object follows from it.
    """
    try:
        tree = _ENVIRONMENT.compile(text)
    except CELParseError:
        return "syntax"
    if not _read_literals(tree):
        return "syntax"
    used = list(_Names(minor).undeclared(tree, frozenset()))
    for name, is_variable in used:
        if not is_variable or name not in variables:
            return name
    return Program(_ENVIRONMENT.program(tree, FUNCTIONS), frozenset(name for name, _ in used))
