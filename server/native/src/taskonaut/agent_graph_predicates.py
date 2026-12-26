"""Bounded, side-effect-free predicates over native JSON values."""

import ast
import json
import math
import operator
from functools import lru_cache
from typing import Any


class PredicateError(ValueError):
    """The predicate or its values are invalid."""


class PredicateMissing(PredicateError):
    """A referenced name or key is absent."""


def validate_json_value(
    value: Any, *, max_items: int = 10000, max_size: int = 1024 * 1024, max_depth: int = 32,
    max_string: int | None = None,
) -> None:
    """Reject non-JSON values and bound traversal before using any operators."""
    remaining = max_items
    size = 0
    string_limit = max_size if max_string is None else max_string
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        remaining -= 1
        if remaining < 0 or depth > max_depth:
            raise PredicateError("JSON value exceeds bounds.")
        kind = type(item)
        size += 6  # conservatively covers separators, booleans and null
        if kind is str:
            if len(item) > string_limit:
                raise PredicateError("JSON string exceeds bounds.")
            size += len(json.dumps(item, ensure_ascii=True))
        elif kind is int:
            if item.bit_length() > 256:
                raise PredicateError("JSON integer exceeds bounds.")
            size += len(str(item))
        elif kind is float:
            if not math.isfinite(item):
                raise PredicateError("JSON number must be finite.")
            size += len(repr(item))
        elif kind in (bool, type(None)):
            pass
        elif kind is list:
            if len(item) > 10000:
                raise PredicateError("JSON array exceeds bounds.")
            stack.extend((v, depth + 1) for v in item)
        elif kind is dict:
            if len(item) > 10000:
                raise PredicateError("JSON object exceeds bounds.")
            for key, v in item.items():
                if type(key) is not str or len(key) > string_limit:
                    raise PredicateError("JSON object keys must be bounded strings.")
                size += len(json.dumps(key, ensure_ascii=True)) + 1
                stack.append((v, depth + 1))
        else:
            raise PredicateError("Only native JSON values are allowed.")
        if size > max_size:
            raise PredicateError("JSON value exceeds total size bound.")


_COMPARISONS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}


def _parse_predicate(expression: str) -> ast.Expression:
    if type(expression) is not str or len(expression) > 1000:
        raise PredicateError("Predicate expression is invalid.")
    return _validated_tree(expression.strip())


@lru_cache(maxsize=256)
def _validated_tree(expression: str) -> ast.Expression:
    """Share read-only syntax across manifest checks, never context or results."""
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise PredicateError("Invalid predicate syntax.") from exc
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > 256 or depth > 32:
            raise PredicateError("Predicate tree exceeds bounds.")
        if isinstance(node, ast.Call):
            if not (
                isinstance(node.func, ast.Name)
                and node.func.id == "len"
                and len(node.args) == 1
                and not node.keywords
            ):
                raise PredicateError("Only len with one argument is permitted.")
        elif isinstance(node, ast.Constant):
            validate_json_value(node.value)
        elif not isinstance(
            node,
            (
                ast.Expression,
                ast.Name,
                ast.Load,
                ast.Subscript,
                ast.UnaryOp,
                ast.Not,
                ast.BoolOp,
                ast.And,
                ast.Or,
                ast.Compare,
                ast.List,
                *tuple(_COMPARISONS),
            ),
        ):
            raise PredicateError("Unauthorized AST syntax in predicate.")
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return tree


def validate_predicate(expression: str) -> None:
    """Validate every branch of a predicate without evaluating context values."""
    _parse_predicate(expression)


def evaluate_predicate(expression: str, context: dict[str, Any]) -> bool:
    """Evaluate a strict boolean expression without executing user code."""
    if type(context) is not dict:
        raise PredicateError("Predicate context is invalid.")
    validate_json_value(context)
    tree = _parse_predicate(expression)

    def evaluate(node: ast.AST, depth: int = 0) -> Any:
        if depth > 32:
            raise PredicateError("Predicate depth exceeds bounds.")

        def child(n: ast.AST) -> Any:
            return evaluate(n, depth + 1)

        if isinstance(node, ast.Constant):
            validate_json_value(node.value)
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in context:
                raise PredicateMissing(f"Unknown variable '{node.id}' in predicate.")
            return context[node.id]
        if isinstance(node, ast.Subscript):
            value, key = child(node.value), child(node.slice)
            if type(value) is dict and type(key) is str:
                if key not in value:
                    raise PredicateMissing("Predicate key is missing.")
                return value[key]
            if type(value) is list and type(key) is int:
                if not -len(value) <= key < len(value):
                    raise PredicateMissing("Predicate index is missing.")
                return value[key]
            raise PredicateError("Invalid predicate subscript.")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = child(node.operand)
            if type(value) is not bool:
                raise PredicateError("Boolean operator requires booleans.")
            return not value
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            for part in node.values:
                value = child(part)
                if type(value) is not bool:
                    raise PredicateError("Boolean operator requires booleans.")
                if isinstance(node.op, ast.And) and not value:
                    return False
                if isinstance(node.op, ast.Or) and value:
                    return True
            return isinstance(node.op, ast.And)
        if isinstance(node, ast.Compare):
            left = child(node.left)
            for op, part in zip(node.ops, node.comparators, strict=True):
                function = _COMPARISONS.get(type(op))
                if function is None:
                    raise PredicateError("Unsupported comparison.")
                right = child(part)
                if isinstance(op, (ast.Is, ast.IsNot)) and right is not None and type(right) is not bool:
                    raise PredicateError("Identity comparisons require null or a boolean.")
                try:
                    matched = function(left, right)
                except (TypeError, ValueError) as exc:
                    raise PredicateError("Invalid comparison operands.") from exc
                if not matched:
                    return False
                left = right
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len":
            if len(node.args) != 1 or node.keywords:
                raise PredicateError("len requires one argument.")
            value = child(node.args[0])
            if type(value) not in (str, list, dict):
                raise PredicateError("len requires a JSON container.")
            return len(value)
        if isinstance(node, ast.List):
            value = [child(part) for part in node.elts]
            validate_json_value(value)
            return value
        raise PredicateError("Unauthorized AST syntax in predicate.")

    result = evaluate(tree.body)
    if type(result) is not bool:
        raise PredicateError("Predicate result must be boolean.")
    return result
