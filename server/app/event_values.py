"""Shared primitives for event payloads."""


def obj(value):
    return value if isinstance(value, dict) else {}


def text(value):
    return value if isinstance(value, str) else ''


def scalar(value):
    return str(value) if isinstance(value, (str, int)) else ''


def items(value):
    return value if isinstance(value, list) else []
