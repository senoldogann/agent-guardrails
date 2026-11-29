"""land's reading of a changed Swift file (swift_source.py): which changes coverage can tie to tests (rules 5 to 7
of docs/land.md), and the Swift adapter's pure parts (lang_swift.py)."""

from __future__ import annotations

from typing import List, Tuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import lang_swift
import swift_source

SETTINGS = settings(max_examples=300, deadline=None, database=None)

BEFORE = '''import Foundation

/// A share of a whole, from 0 to 100.
public struct Percent: Sendable, Equatable {
    public let value: Double
    static let limit = 100.0

    var label: String { "\\(value)%" }

    public init(_ value: Double) {
        self.value = value
    }

    public func scaled(by factor: Double = 2) -> Double {
        return value * factor
    }

}

extension Percent {
    public static func make(_ value: Double) throws -> Percent {
        guard value >= 0 else { throw PercentError.negative(value) }
        return Percent(value)
    }

    public subscript(index: Int) -> Double {
        value + Double(index)
    }
}

public protocol Shape {
    func area() -> Double
    var name: String { get }
}
'''


def problems(after: str) -> Tuple[str, ...]:
    return swift_source.source_problems(BEFORE, after)


def changed(old: str, new: str) -> str:
    assert BEFORE.count(old) == 1, old
    return BEFORE.replace(old, new)


def test_the_fixture_scans() -> None:
    assert swift_source.test_problems(BEFORE) == ()
    assert problems(BEFORE) == ()


@pytest.mark.parametrize(
    "old, new",
    [
        ("return value * factor", "return value * factor * 1"),
        ("guard value >= 0 else", "guard value > -1 else"),
        ("self.value = value", "self.value = value + 0"),
        ("value + Double(index)", "value - Double(index)"),
        ('{ "\\(value)%" }', '{ "\\(value) %" }'),
        ("return Percent(value)", "let made = Percent(value)\n        return made"),
        ("return value * factor", "// scaled\n        return value * factor"),
        ("return value * factor", 'let note = "}"\n        return value * factor'),
        ("return value * factor", 'let note = """\n        } { func x() {\n        """\n        return value * factor'),
        ("return value * factor", 'let raw = #"}"\\(x)" { "#\n        return value * factor'),
        ("return value * factor", 'let nested = "\\("{" + "\\(1)")"\n        return value * factor'),
        ("return value * factor", "let closure = { (x: Int) in x }\n        return value * factor"),
        ("return value * factor", "/* } /* { */ } */ return value * factor"),
        ("return value * factor", "func local() -> Int { 1 }\n        return value * factor"),
        ("return value * factor", "struct Local { var x = 1 }\n        return value * factor"),
        ("return value * factor", "let ratio = value / factor\n        return ratio * factor * factor"),
        ("return value * factor", "let pattern = #/a{2}\"/#\n        return value * factor"),
        ("guard value >= 0 else { throw PercentError.negative(value) }", "guard value >= 0 else {\n            throw PercentError.negative(value)\n        }"),
    ],
)
def test_a_change_inside_a_body_is_tied_to_tests(old: str, new: str) -> None:
    assert problems(changed(old, new)) == ()


@pytest.mark.parametrize(
    "old, new",
    [
        ("public let value: Double", "public var value: Double"),
        ("static let limit = 100.0", "static let limit = 101.0"),
        ("static let limit = 100.0", "static let limit = 100.0\n    var extra = 0"),
        ("factor: Double = 2", "factor: Double = 3"),
        ("public func scaled", "@inlinable public func scaled"),
        ("public func scaled", "func scaled"),
        ("import Foundation", "import Foundation\nimport Darwin"),
        ("public struct Percent: Sendable, Equatable", "public struct Percent: Sendable, Hashable"),
        ("func area() -> Double", "func area() throws -> Double"),
        ("var name: String { get }", "var name: String { get set }"),
        ('var label: String { "\\(value)%" }', "var label: String { didSet { } }"),
        ('var label: String { "\\(value)%" }', 'var label: String = "" { didSet { } }'),
        ("public subscript(index: Int) -> Double {", "public subscript(index: Int) -> Float {"),
        ("    public init(_ value: Double) {\n        self.value = value\n    }\n", ""),
        ("extension Percent {", "extension Percent: CustomStringConvertible {"),
        ("public protocol Shape {", "#if DEBUG\npublic protocol Shape {"),
    ],
)
def test_a_change_outside_a_body_is_a_problem(old: str, new: str) -> None:
    found = problems(changed(old, new))
    assert found != () and "outside a function body" in found[0], found


def test_a_new_function_is_a_problem() -> None:
    assert problems(BEFORE + "\nfunc helper() -> Int { 1 }\n") != ()


def test_comments_and_blank_lines_outside_bodies_are_ignored() -> None:
    after = changed("static let limit = 100.0", "// a note\n\n    static let limit = 100.0 /* the top */")
    assert problems(after) == ()


def test_a_body_reflowed_across_lines_is_tied_to_tests() -> None:
    assert problems(changed("{ throw PercentError.negative(value) }", "{\n            throw PercentError.negative(value)\n        }")) == ()


def test_a_parameter_list_reflowed_inside_parentheses_is_tied_to_tests() -> None:
    assert problems(changed("make(_ value: Double)", "make(\n        _ value: Double\n    )")) == ()


def test_a_line_break_outside_brackets_counts() -> None:
    assert problems(changed("static let limit = 100.0", "static let limit =\n        100.0")) != ()


def test_a_function_signature_is_a_problem_even_when_the_body_changes_too() -> None:
    assert problems(changed("return value * factor", "return value * factor * 1").replace("by factor", "with factor")) != ()


@pytest.mark.parametrize(
    "call",
    [
        'Bundle.module.url(forResource: "x", withExtension: "json")',
        "Bundle.main.bundlePath",
        "Bundle(for: Foo.self)",
        'NSClassFromString("Foo")',
        "#filePath",
        "#file",
        'FileManager.default.contents(atPath: "x")',
        "try Data(contentsOf: url)",
        "try String(contentsOf: url, encoding: .utf8)",
        'NSDictionary(contentsOfFile: "x")',
        'dlopen("x", 0)',
    ],
)
def test_reading_files_or_loading_by_name_is_a_problem(call: str) -> None:
    found = problems(changed("return value * factor", f"_ = {call}\n        return value * factor"))
    assert found != () and "reads files" in found[0], found


def test_a_dynamic_load_in_the_old_text_is_a_problem_too() -> None:
    before = BEFORE.replace("return value * factor", "_ = Bundle.main\n        return value * factor")
    assert swift_source.source_problems(before, BEFORE) != ()


def test_a_macro_or_plugin_implementation_is_a_problem() -> None:
    assert problems("import SwiftSyntaxMacros\n" + BEFORE) != ()


def test_array_append_contents_of_is_not_a_read() -> None:
    assert problems(changed("return value * factor", "var xs = [1]\n        xs.append(contentsOf: [2])\n        return value * factor")) == ()


@pytest.mark.parametrize(
    "broken",
    [
        BEFORE + "}\n",
        BEFORE + "struct Open {\n",
        BEFORE.replace("return value * factor", 'return "unterminated'),
        BEFORE.replace("return value * factor", 'let s = """\n        never closed'),
        BEFORE.replace("return value * factor", "/* never closed /* */"),
        BEFORE.replace("return value * factor", 'let s = "\\(value"'),
        BEFORE.replace("return value * factor", "let c = 'x'"),
        BEFORE.replace("return value * factor", "let s = #\"a\" \"\n        return 1"),
        BEFORE.replace("return value * factor", "return (value * factor]"),
        BEFORE.replace("return value * factor", "let r = /a+/"),
        BEFORE.replace("return value * factor", "let r = #/never closed"),
    ],
)
def test_text_the_scanner_cannot_read_is_a_problem(broken: str) -> None:
    found = problems(broken)
    assert found != () and "cannot be parsed" in found[0], found
    assert swift_source.test_problems(broken) != ()


def test_conditional_compilation_that_unbalances_braces_is_a_problem() -> None:
    after = BEFORE.replace(
        "    public init(_ value: Double) {\n",
        "#if DEBUG\n    public init(_ value: Double) {\n#else\n    public init(value: Double) {\n#endif\n",
    )
    assert problems(after) != ()


def test_member_init_calls_are_not_declarations() -> None:
    for text in ("let made = Percent.init { 1 }\n", "let made: Percent = .init { 1 }\n"):
        assert swift_source.source_problems(text, text.replace("{ 1 }", "{ 2 }")) != ()


def test_a_for_var_loop_at_top_level_is_not_a_property_body() -> None:
    text = "for var i: Int in [1] {\n    i += 1\n}\n"
    assert swift_source.source_problems(text, text.replace("i += 1", "i += 2")) != ()


def test_a_property_without_type_annotation_followed_by_a_block_is_not_a_body() -> None:
    text = "struct S {\n    var x = 1 {\n        didSet { print(x) }\n    }\n}\n"
    assert swift_source.source_problems(text, text.replace("print(x)", "print(x, x)")) != ()


def test_protocol_requirements_have_no_body() -> None:
    text = "protocol P {\n    func f()\n    init(x: Int)\n    var y: Int { get }\n}\n"
    assert swift_source.source_problems(text, text.replace("func f()", "func f() async")) != ()


def test_a_test_file_only_has_to_scan() -> None:
    text = 'import Testing\n\n@Suite struct ATests {\n    @Test(arguments: [1, 2]) func doubles(x: Int) { #expect(x * 2 > x) }\n}\n'
    assert swift_source.test_problems(text) == ()
    assert swift_source.test_problems(text + "}") != ()


def test_a_shebang_line_is_skipped() -> None:
    assert swift_source.test_problems("#!/usr/bin/env swift\nprint(1)\n") == ()


def swift_literal(text: str) -> str:
    """A Swift string literal holding `text`."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return '"' + escaped + '"'


TEXT = st.text(st.characters(blacklist_categories=("Cs",)), max_size=40)


@SETTINGS
@given(TEXT)
def test_any_string_literal_inside_a_body_is_tied_to_tests(text: str) -> None:
    after = changed("return value * factor", f"_ = {swift_literal(text)}\n        return value * factor")
    found = problems(after)
    assert found == () or "reads files" in found[0], found


@SETTINGS
@given(TEXT)
def test_any_string_literal_outside_a_body_is_a_problem(text: str) -> None:
    after = changed("static let limit = 100.0", f"static let limit = 100.0\n    static let text = {swift_literal(text)}")
    assert problems(after) != ()


@SETTINGS
@given(st.lists(st.sampled_from([" ", "  ", "/* c */", "/* a /* nested */ b */"]), min_size=1, max_size=5))
def test_extra_spaces_and_comments_between_tokens_on_a_line_change_nothing(fillers: List[str]) -> None:
    after = BEFORE.replace("static let limit = 100.0", "static let" + "".join(fillers) + "limit = 100.0")
    assert problems(after) == ()


@SETTINGS
@given(st.text(max_size=200))
def test_the_scanner_fails_only_with_its_own_error(text: str) -> None:
    try:
        swift_source.skeleton(swift_source.tokenize(text))
    except swift_source.SwiftScanError:
        pass
    assert isinstance(swift_source.source_problems(text, text), tuple)
    assert isinstance(swift_source.test_problems(text), tuple)


DESCRIPTION = {
    "targets": [
        {"name": "TextTests", "c99name": "TextTests", "path": "Tests/TextTests", "type": "test"},
        {"name": "Text", "c99name": "Text", "path": "Sources/Text", "type": "library"},
        {"name": "DomainTests", "c99name": "DomainTests", "path": "Tests/DomainTests", "type": "test"},
    ]
}


def test_test_targets_come_from_the_package_description() -> None:
    targets = lang_swift.test_targets_from(DESCRIPTION)
    assert [target.name for target in targets] == ["DomainTests", "TextTests"]


def test_a_target_path_outside_the_package_is_refused() -> None:
    with pytest.raises(lang_swift.AdapterError):
        lang_swift.test_targets_from({"targets": [{"name": "T", "c99name": "T", "path": "../T", "type": "test"}]})


def test_selected_tests_and_test_files_run_their_whole_targets() -> None:
    targets = lang_swift.test_targets_from(DESCRIPTION)
    chosen, outside = lang_swift.targets_for(
        ["Tests/TextTests/ShoutTests.swift", "Tests/TextTests/Helpers.swift", "Tests/Fixtures/a.json"], targets
    )
    assert [target.name for target in chosen] == ["TextTests"]
    assert outside == ("Tests/Fixtures/a.json",)
    assert lang_swift.filter_for(targets) == r"^(DomainTests|TextTests)\."


def test_a_target_directory_prefix_is_not_a_match() -> None:
    targets = lang_swift.test_targets_from(DESCRIPTION)
    assert lang_swift.target_of("Tests/TextTestsMore/A.swift", targets) == ()


def test_covered_files_are_those_with_executed_lines_or_functions() -> None:
    def entry(name: str, lines: int, functions: int) -> object:
        return {"filename": name, "summary": {"lines": {"covered": lines}, "functions": {"covered": functions}}}

    export = {"data": [{"files": [entry("/r/a.swift", 3, 1), entry("/r/b.swift", 0, 0), entry("/r/c.swift", 0, 1)]}]}
    assert lang_swift.covered_paths(export) == ("/r/a.swift", "/r/c.swift")
    with pytest.raises(lang_swift.AdapterError):
        lang_swift.covered_paths({"data": [{"files": [{"filename": "/r/a.swift"}]}]})
