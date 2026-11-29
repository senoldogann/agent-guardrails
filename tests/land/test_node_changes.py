"""land's reading of a changed JS or TS file (lang_node.py and ts-bodies.mjs): which changes coverage can tie to
tests (rules 5 to 7 of docs/land.md).

The parser cases need node, pnpm and the `typescript` package, which a module fixture installs into a throwaway
project (from pnpm's store when it is there) for the classic API (5.x) and the native one (7.x). Without them those
cases are skipped and say why. The fail-closed cases run everywhere.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Iterator, Tuple

import pytest

import lang_node

TYPESCRIPT_VERSIONS = ("5.9.3", "7.0.2")

BEFORE = """// Prices.
import { round } from "./round.ts";

export const LIMIT = 10;

export interface Item {
  price: number;
}

/** Sum of the items. */
export function total(items: Item[]): number {
  return round(items.reduce((sum, item) => sum + item.price, 0));
}

export const scaled = (value: number, factor = 2): number => {
  return value * factor;
};

export const double = (value: number): number =>
  value * 2;

export class Cart {
  size = 3;

  constructor(private readonly items: Item[]) {
    this.items = items;
  }

  get count(): number {
    return this.items.length;
  }

  @logged
  label(): string {
    return `cart of ${this.size}`;
  }
}

export const view = (name: string) => {
  return <b>{name}</b>;
};
"""


@pytest.fixture(scope="module", params=TYPESCRIPT_VERSIONS)
def typescript_project(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A throwaway project with the given `typescript` version installed, or a skip saying what is missing."""
    version = str(request.param)
    missing = [tool for tool in ("node", "pnpm") if shutil.which(tool) is None]
    if missing:
        pytest.skip(f"needs {' and '.join(missing)} to install typescript {version}")
    project = tmp_path_factory.mktemp(f"typescript-{version}")
    (project / "package.json").write_text('{"name": "land-parser-test", "private": true}\n')
    done = subprocess.run(
        ["pnpm", "add", "--prefer-offline", f"typescript@{version}"], cwd=project, capture_output=True, text=True
    )
    if done.returncode != 0:
        pytest.skip(f"typescript {version} cannot be installed (offline?): {done.stderr.strip()[-300:]}")
    yield project


@pytest.fixture()
def in_project(typescript_project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(typescript_project)
    return typescript_project


def problems(after: str) -> Tuple[str, ...]:
    return lang_node.node_source_problems(BEFORE, after)


def changed(old: str, new: str) -> str:
    assert old in BEFORE, old
    return BEFORE.replace(old, new, 1)


@pytest.mark.usefixtures("in_project")
class TestRule5:
    def test_a_change_inside_a_function_body_is_tied_to_tests(self) -> None:
        assert problems(changed("return round(", "return 0 + round(")) == ()

    def test_a_change_inside_a_block_bodied_arrow_function_is_tied_to_tests(self) -> None:
        assert problems(changed("return value * factor;", "return factor * value;")) == ()

    def test_changes_inside_a_constructor_an_accessor_and_a_method_are_tied_to_tests(self) -> None:
        after = changed("this.items = items;", "this.items = [...items];")
        after = after.replace("return this.items.length;", "return this.items.length + 0;")
        after = after.replace("return `cart of ${this.size}`;", "return `a cart of ${this.size}`;")
        assert problems(after) == ()

    def test_a_change_inside_a_function_returning_jsx_is_tied_to_tests(self) -> None:
        assert problems(changed("return <b>{name}</b>;", "return <i>{name}</i>;")) == ()

    def test_a_new_line_inside_a_body_is_tied_to_tests(self) -> None:
        assert problems(changed("    return this.items.length;", "    const n = this.items.length;\n    return n;")) == ()

    def test_comments_and_blank_lines_outside_functions_are_ignored(self) -> None:
        after = changed("export const LIMIT = 10;\n", "export const LIMIT = 10;\n// a note\n/* another\n   one */\n\n")
        assert problems(after) == ()

    def test_a_module_constant_is_not(self) -> None:
        assert problems(changed("LIMIT = 10", "LIMIT = 11")) != ()

    def test_a_type_is_not(self) -> None:
        assert problems(changed("price: number;", "price: bigint;")) != ()

    def test_a_class_field_is_not(self) -> None:
        assert problems(changed("size = 3;", "size = 4;")) != ()

    def test_a_default_argument_is_not(self) -> None:
        assert problems(changed("factor = 2", "factor = 3")) != ()

    def test_a_signature_is_not(self) -> None:
        assert problems(changed("export function total(items: Item[])", "export function total(items: Item[], _x = 1)")) != ()

    def test_a_decorator_is_not(self) -> None:
        assert problems(changed("@logged", "@traced")) != ()

    def test_an_expression_bodied_arrow_function_is_not(self) -> None:
        assert problems(changed("  value * 2;", "  value * 3;")) != ()

    def test_a_new_import_is_not(self) -> None:
        assert problems('import "./setup.ts";\n' + BEFORE) != ()

    def test_a_removed_function_is_not(self) -> None:
        after = changed("export const double = (value: number): number =>\n  value * 2;\n", "")
        assert any("removed line" in problem for problem in problems(after))

    def test_a_static_require_inside_a_body_is_tied_to_tests(self) -> None:
        assert problems(changed("return value * factor;", 'const m = require("./m");\n  return m(value) * factor;')) == ()

    def test_a_file_that_cannot_be_parsed_is_not(self) -> None:
        found = problems(changed("export function total(", "export function total(("))
        assert any("cannot be parsed" in problem for problem in found)

    def test_javascript_and_jsx_parse(self) -> None:
        before = "export function f(a) {\n  return <div>{a}</div>;\n}\n"
        assert lang_node.node_source_problems(before, before.replace("<div>", "<span>").replace("</div>", "</span>")) == ()
        before = "module.exports = function f(a) {\n  return a + 1;\n};\n"
        assert lang_node.node_source_problems(before, before.replace("a + 1", "a + 2")) == ()


@pytest.mark.usefixtures("in_project")
class TestRule7:
    def test_a_test_file_only_has_to_parse(self) -> None:
        text = 'import { it } from "vitest";\nconst LIMIT = 3;\nit("x", () => {});\n'
        assert lang_node.node_test_problems(text) == ()
        assert lang_node.node_test_problems('it("x", () => {\n') != ()


@pytest.mark.parametrize(
    "code",
    [
        "return require(name);",
        "return require(`./${name}`);",
        "return import(name);",
        "return import.meta.glob('./*.ts');",
        "return eval(name);",
        "return new Function(name)();",
        "return (() => 0).constructor(name)();",
        'return fs.readFileSync("data.json", "utf8");',
        'return readFile("data.json");',
        'return createReadStream("data.json");',
        'return vm.runInThisContext("1");',
    ],
)
def test_loading_code_or_reading_files_at_run_time_is_not(code: str) -> None:
    found = problems(changed("return value * factor;", code))
    assert any("computed at run time" in problem for problem in found), found


@pytest.mark.parametrize("code", ['require("./m")', "require('./m')", 'import("./m")', 'import("./m", { with: {} })'])
def test_a_literal_require_or_import_is_not_dynamic(code: str) -> None:
    assert lang_node.DYNAMIC_NODE.search(code) is None


def test_an_unusual_line_separator_is_a_problem() -> None:
    assert problems(changed("return value * factor;", "return value * factor; ")) != ()
    assert lang_node.node_test_problems("it('x', () => {});\x0c\n") != ()


def test_without_node_every_change_is_a_problem(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    found = problems(changed("return value * factor;", "return factor * value;"))
    assert found and "cannot be parsed" in found[0]
    assert lang_node.node_test_problems("it('x', () => {});\n") != ()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run ts-bodies.mjs")
def test_without_the_typescript_package_every_change_is_a_problem(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A typescript package that cannot be loaded, so resolution never reaches a parent directory's copy.
    (tmp_path / "package.json").write_text('{"private": true}\n')
    broken = tmp_path / "node_modules" / "typescript"
    broken.mkdir(parents=True)
    (broken / "package.json").write_text(json.dumps({"name": "typescript", "version": "6.0.0", "main": "missing.js"}))
    monkeypatch.chdir(tmp_path)
    found = problems(changed("return value * factor;", "return factor * value;"))
    assert found and "cannot be parsed" in found[0], found
    assert lang_node.node_test_problems("it('x', () => {});\n") != ()
