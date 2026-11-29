"""land's reading of a changed Rust file: which changes coverage can tie to tests (rules 5 to 7 of docs/land.md).

The scanner in lang_rust.py is pure Python, so it is tested here directly, with fixed cases for each kind of item
and literal, and with Hypothesis properties over the fixture's lines.
"""

from __future__ import annotations

from typing import FrozenSet, List, Tuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import lang_rust

BEFORE = '''//! Prices.

use std::collections::BTreeMap;

pub const LIMIT: u32 = 10;
static NAMES: [&str; 2] = ["a", "b"];

/// A cart.
#[derive(Debug, Clone)]
pub struct Cart<'a> {
    pub items: Vec<u32>,
    pub label: &'a str,
}

pub enum Kind {
    Small = 1,
    Large = 2,
}

macro_rules! double {
    ($x:expr) => {{
        fn helper(v: u32) -> u32 { v * 2 }
        helper($x)
    }};
}

impl<'a> Cart<'a> {
    pub fn total(&self) -> u32 {
        let open = '{';
        let close = "}";
        let raw = r#"fn fake() { "# ;
        let _ = (open, close, raw, b'}', b"{");
        /* a { nested /* comment */ } */
        self.items.iter().sum()
    }

    pub fn label<'b>(&'b self) -> &'b str
    where
        'a: 'b,
    {
        self.label
    }
}

pub trait Priced {
    fn price(&self) -> u32;

    fn doubled(&self) -> u32 {
        double!(self.price())
    }
}

pub const fn limit_plus(extra: u32) -> u32 {
    LIMIT + extra
}

pub fn scaled<T: Into<u32>>(value: T, factor: u32) -> u32 {
    let lookup: BTreeMap<u32, u32> = BTreeMap::new();
    let _ = lookup.get(&0);
    value.into() * factor
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn totals() {
        let cart = Cart { items: vec![1, 2], label: "x" };
        assert_eq!(cart.total(), 3);
    }
}
'''


def problems(after: str, before: str = BEFORE) -> Tuple[str, ...]:
    return lang_rust.rust_source_problems(before, after)


def replaced(old: str, new: str) -> str:
    assert BEFORE.count(old) == 1, old
    return BEFORE.replace(old, new)


def test_the_fixture_reads_cleanly() -> None:
    assert problems(BEFORE) == ()
    assert lang_rust.rust_test_problems(BEFORE) == ()


@pytest.mark.parametrize(
    "old, new",
    [
        ("self.items.iter().sum()", "self.items.iter().sum::<u32>()"),
        ("        self.label\n", "        self.label.trim()\n"),
        ("double!(self.price())", "double!(self.price() + 0)"),
        ("value.into() * factor", "value.into() * factor * 1"),
        ("assert_eq!(cart.total(), 3);", "assert_eq!(cart.total(), 3, \"total\");"),
        ("let close = \"}\";", "let close = \"}}\";"),
        ("let open = '{';", "let open = '(';"),
    ],
)
def test_a_change_inside_a_function_body_is_tied_to_tests(old: str, new: str) -> None:
    assert problems(replaced(old, new)) == ()


def test_added_and_removed_body_lines_are_tied_to_tests() -> None:
    assert problems(replaced("        self.items.iter().sum()\n", "        let n = 0;\n        self.items.iter().sum::<u32>() + n\n")) == ()
    assert problems(replaced("    let _ = lookup.get(&0);\n", "")) == ()


def test_comments_and_blank_lines_anywhere_are_ignored() -> None:
    assert problems(replaced("pub const LIMIT: u32 = 10;\n", "pub const LIMIT: u32 = 10;\n// a note\n\n/* more */\n")) == ()
    assert problems(replaced("/// A cart.\n", "/// A cart of items.\n")) == ()
    assert problems(replaced("//! Prices.\n", "//! Prices and carts.\n")) == ()


@pytest.mark.parametrize(
    "old, new",
    [
        ("pub const LIMIT: u32 = 10;", "pub const LIMIT: u32 = 11;"),
        ('static NAMES: [&str; 2] = ["a", "b"];', 'static NAMES: [&str; 2] = ["a", "c"];'),
        ("    pub items: Vec<u32>,", "    pub items: Vec<u64>,"),
        ("#[derive(Debug, Clone)]", "#[derive(Debug, Clone, PartialEq)]"),
        ("use std::collections::BTreeMap;", "use std::collections::{BTreeMap, HashMap};"),
        ("        fn helper(v: u32) -> u32 { v * 2 }", "        fn helper(v: u32) -> u32 { v * 3 }"),
        ("    Small = 1,", "    Small = 3,"),
        ("    LIMIT + extra", "    LIMIT + extra + 1"),
        ("pub fn scaled<T: Into<u32>>(value: T, factor: u32) -> u32 {", "pub fn scaled<T: Into<u32>>(value: T, factor: u32) -> u32 { // sig"),
        ("        'a: 'b,", "        'a: 'b + 'a,"),
        ("    fn price(&self) -> u32;", "    fn price(&self) -> u64;"),
        ("impl<'a> Cart<'a> {", "impl<'a> Cart<'a> { "),
        ("    #[test]\n    fn totals() {", "    #[test]\n    #[ignore]\n    fn totals() {"),
    ],
)
def test_a_change_outside_function_bodies_is_not(old: str, new: str) -> None:
    assert problems(replaced(old, new)) != ()


def test_a_new_or_removed_function_is_not() -> None:
    assert problems(BEFORE + "\npub fn extra() -> u32 {\n    1\n}\n") != ()
    removed = replaced("    fn doubled(&self) -> u32 {\n        double!(self.price())\n    }\n", "")
    assert any("removed line" in problem for problem in problems(removed))


def test_a_one_line_function_shares_its_line_with_the_signature() -> None:
    before = "fn one() -> u32 { 1 }\n"
    assert problems("fn one() -> u32 { 2 }\n", before) != ()


def test_a_const_fn_body_is_not_a_function_body() -> None:
    assert problems(replaced("    LIMIT + extra", "    extra + LIMIT")) != ()


def test_functions_inside_macro_invocations_are_not_function_bodies() -> None:
    before = "proptest! {\n    #[test]\n    fn holds(v in 0u32..10) {\n        prop_assert!(v < 10);\n    }\n}\n"
    assert problems(before.replace("v < 10", "v <= 10"), before) != ()


def test_functions_in_nested_modules_and_extern_blocks_are_read() -> None:
    before = (
        "mod outer {\n    pub mod inner {\n        pub fn f() -> u32 {\n            1\n        }\n    }\n}\n"
        'extern "C" {\n    fn c_side(x: i32) -> i32;\n}\n'
        'pub unsafe extern "C" fn exported() -> i32 {\n    0\n}\n'
    )
    assert problems(before.replace("            1\n", "            2\n"), before) == ()
    assert problems(before.replace("    0\n", "    1\n"), before) == ()
    assert problems(before.replace("fn c_side(x: i32)", "fn c_side(y: i32)"), before) != ()


def test_generic_arguments_with_braces_do_not_end_a_signature() -> None:
    before = "pub fn sized<const N: usize>() -> Wrapper<{ N + 1 }> {\n    Wrapper::new()\n}\n"
    assert problems(before.replace("Wrapper::new()", "Wrapper::default()"), before) == ()
    assert problems(before.replace("N + 1", "N + 2"), before) != ()


def test_raw_identifiers_are_not_keywords() -> None:
    before = "pub fn r#match() -> u32 {\n    let r#fn = 1;\n    r#fn\n}\n"
    assert problems(before.replace("let r#fn = 1;", "let r#fn = 2;"), before) == ()


@pytest.mark.parametrize(
    "line",
    [
        'let s = "fn x() { }";',
        "let s = r##\"a \"# } { \"##;",
        "let c = '}';",
        "let c = '\\'';",
        "let c = '\\\\';",
        "let c = '\\u{7d}';",
        "let b = b'{';",
        'let b = br#"}"#;',
        'let c = c"}";',
        "/* } /* { */ } */",
        "// }",
        "let s = \"\\\"}\";",
    ],
)
def test_braces_inside_literals_and_comments_do_not_confuse_the_scanner(line: str) -> None:
    before = "pub fn f<'a>(x: &'a str) -> &'a str {\n    let n = 0;\n    x\n}\n"
    after = before.replace("    let n = 0;\n", f"    {line}\n")
    assert lang_rust.rust_test_problems(after) == ()
    assert problems(after, before) == ()


def test_lifetimes_and_labels_are_not_char_literals() -> None:
    before = "fn f<'a, 'b: 'a>(x: &'a u8, _y: &'b u8) -> &'a u8 {\n    'outer: loop {\n        break 'outer;\n    }\n    x\n}\n"
    assert lang_rust.rust_test_problems(before) == ()
    assert problems(before.replace("break 'outer;", "break 'outer ;"), before) == ()


@pytest.mark.parametrize(
    "text",
    [
        "fn f() {\n",
        "fn f() }\n",
        "fn f() { (]\n",
        'fn f() { let s = "open; }\n',
        "fn f() { let s = r#\"open\"; }\n",
        "fn f() { /* open }\n",
        "fn f() { let c = '\\n; }\n",
        "fn f() { let c = ' ; }\n",
        "fn f()\n",
    ],
)
def test_text_the_scanner_cannot_read_is_a_problem(text: str) -> None:
    assert any("cannot be read" in problem for problem in problems(text, "fn f() {}\n"))
    assert any("cannot be read" in problem for problem in problems("fn f() {}\n", text))
    assert lang_rust.rust_test_problems(text) != ()


@pytest.mark.parametrize(
    "line",
    [
        'let s = include_str!("data.txt");',
        'let s = include_bytes!("data.bin");',
        'include!("generated.rs");',
        'let v = env!("CARGO_PKG_VERSION");',
        'let v = option_env!("X");',
        'let s = std::fs::read_to_string("a").unwrap();',
        'let f = File::open("a").unwrap();',
        'let b = fs::read("a").unwrap();',
        'let d = fs::read_dir(".").unwrap();',
    ],
)
def test_embedding_or_reading_files_is_a_problem_even_inside_a_body(line: str) -> None:
    before = "pub fn f() -> u32 {\n    let n = 0;\n    n\n}\n"
    found = problems(before.replace("    let n = 0;\n", f"    {line}\n    let n = 0;\n"), before)
    assert any("embeds or reads files" in problem for problem in found)


def test_a_path_attribute_anywhere_is_a_problem() -> None:
    before = '#[path = "other.rs"]\nmod other;\n\npub fn f() -> u32 {\n    1\n}\n'
    assert any("embeds or reads files" in problem for problem in problems(before.replace("    1\n", "    2\n"), before))


def test_a_test_file_only_has_to_be_read() -> None:
    assert lang_rust.rust_test_problems("use x::y;\nconst N: u32 = 3;\n\n#[test]\nfn t() {\n    assert_eq!(N, 3);\n}\n") == ()
    assert lang_rust.rust_test_problems("#[test]\nfn t() {\n") != ()


# Properties over the fixture's lines.

SETTINGS = settings(max_examples=200, deadline=None, database=None)
LINES = BEFORE.splitlines(keepends=True)
OUTSIDE: FrozenSet[int] = lang_rust.lines_outside_function_bodies(BEFORE)
TOKEN_LINES: FrozenSet[int] = frozenset(
    line for token in lang_rust.tokens_of(BEFORE) for line in range(token.first, token.last + 1)
)
INSIDE: Tuple[int, ...] = tuple(sorted(TOKEN_LINES - OUTSIDE))


def test_the_fixture_has_lines_of_both_kinds() -> None:
    assert len(INSIDE) > 10 and len(OUTSIDE) > 10


def with_line(position: int, line: str) -> str:
    lines: List[str] = list(LINES)
    lines.insert(position, line)
    return "".join(lines)


@SETTINGS
@given(st.integers(min_value=0, max_value=len(LINES)), st.sampled_from(["\n", "// note\n", "    /* note */\n", "/// doc\n"]))
def test_inserting_a_comment_only_line_never_creates_a_problem(position: int, line: str) -> None:
    assert problems(with_line(position, line)) == ()


@SETTINGS
@given(st.sampled_from(sorted(OUTSIDE)), st.sampled_from([" 0", " + 1", " x"]))
def test_any_change_to_a_line_outside_function_bodies_is_a_problem(number: int, suffix: str) -> None:
    lines: List[str] = list(LINES)
    lines[number - 1] = lines[number - 1].rstrip("\n") + suffix + "\n"
    assert problems("".join(lines)) != ()


@SETTINGS
@given(st.sampled_from(INSIDE), st.sampled_from([" ", "  ", "\t"]))
def test_reindenting_a_line_inside_a_function_body_is_tied_to_tests(number: int, indent: str) -> None:
    lines: List[str] = list(LINES)
    lines[number - 1] = indent + lines[number - 1]
    assert problems("".join(lines)) == ()


@SETTINGS
@given(st.text(alphabet=st.sampled_from(list("{}()[]'\"#r/*\\ab\n ;fn<>")), max_size=60))
def test_the_scanner_never_crashes_and_never_passes_unreadable_text(text: str) -> None:
    found = problems(text, "fn f() {}\n")
    try:
        lang_rust.lines_outside_function_bodies(text)
    except lang_rust.ScanError:
        assert any("cannot be read" in problem for problem in found)
