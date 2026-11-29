"""land's reading of a changed Python file: which changes coverage can tie to tests (rules 5 to 7 of docs/land.md)."""

from __future__ import annotations

import land

BEFORE = '''"""Prices."""

LIMIT = 10


def total(items: list[int]) -> int:
    """Sum of the items."""
    return sum(items)


class Cart:
    size = 3

    def count(self) -> int:
        return self.size


def scaled(value: int, factor: int = 2) -> int:
    return value * factor
'''


def problems(after: str, before: str = BEFORE) -> tuple[str, ...]:
    return land.python_source_problems(before, after)


def test_a_change_inside_a_function_body_is_tied_to_tests() -> None:
    assert problems(BEFORE.replace("return sum(items)", "return sum(items) + 0")) == ()


def test_a_change_inside_a_method_body_is_tied_to_tests() -> None:
    assert problems(BEFORE.replace("return self.size", "return self.size + 0")) == ()


def test_comments_and_blank_lines_outside_functions_are_ignored() -> None:
    assert problems(BEFORE.replace("LIMIT = 10\n", "LIMIT = 10\n# a note\n\n")) == ()


def test_a_module_constant_is_not() -> None:
    assert problems(BEFORE.replace("LIMIT = 10", "LIMIT = 11")) != ()


def test_a_class_attribute_is_not() -> None:
    assert problems(BEFORE.replace("size = 3", "size = 4")) != ()


def test_a_default_argument_is_not() -> None:
    assert problems(BEFORE.replace("factor: int = 2", "factor: int = 3")) != ()


def test_a_decorator_is_not() -> None:
    assert problems(BEFORE.replace("def total", "@staticmethod\ndef total")) != ()


def test_a_removed_function_is_not() -> None:
    after = BEFORE.replace('def scaled(value: int, factor: int = 2) -> int:\n    return value * factor\n', "")
    assert problems(after) != ()


def test_a_new_import_is_not() -> None:
    assert problems("import json\n" + BEFORE) != ()


def test_loading_code_by_a_computed_name_is_not() -> None:
    after = BEFORE.replace("return sum(items)", 'return __import__("math").fsum(items)')
    assert any("computed name" in problem for problem in problems(after))
    after = BEFORE.replace("return sum(items)", 'return importlib.import_module("m").f(items)')
    assert any("computed name" in problem for problem in problems(after))


def test_a_file_that_cannot_be_parsed_is_not() -> None:
    assert any("cannot be parsed" in problem for problem in problems(BEFORE.replace("def total", "def total(")))


def test_a_test_file_only_has_to_parse() -> None:
    assert land.python_test_problems("import pytest\nLIMIT = 3\n\ndef test_x():\n    assert LIMIT\n") == ()
    assert land.python_test_problems("def test_x(:\n") != ()
