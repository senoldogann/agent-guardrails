"""land's Rust adapter (see adapter.py): cargo's libtest, per-test coverage with cargo-llvm-cov, and a Rust scanner.

The map (build_units). Per-test coverage needs one process per test, because libtest runs a binary's tests as
threads of one process and LLVM writes one profile per process:
1. `cargo llvm-cov show-env --no-cfg-coverage` gives the environment that makes cargo build the workspace's own
   crates with `-C instrument-coverage` (through cargo-llvm-cov as the rustc wrapper; dependencies are not
   instrumented, and `cfg(coverage)` is not set, so the code under test is the code `make test` builds). The build
   goes to its own target directory (<target>/land-coverage), so it never mixes with the normal build.
2. `cargo test --no-run --message-format=json` in that environment builds every test target once and names the
   instrumented executables, which llvm-cov reads the coverage mapping from.
3. `make test-ids` in that environment lists the kit's test IDs exactly as the evidence pipeline names them.
4. Each test runs alone through cargo (`cargo test --locked <its target> -- --exact <name>`, so cargo's own
   environment, working directory and runner configuration apply), with its own LLVM_PROFILE_FILE pattern (%p:
   a subprocess the test starts writes its own profile next to it).
5. llvm-profdata merges the test's profiles and `llvm-cov export -format=lcov` over all instrumented executables
   lists every source file with an executed line. The unit's files are those that git tracks, plus the test's own
   kit file (its target's source file, such as src/lib.rs).
The LLVM tools are the ones cargo-llvm-cov uses: $LLVM_COV and $LLVM_PROFDATA, or the active toolchain's
llvm-tools component (`rustup component add llvm-tools`).

Rules 5 to 7 (source_problems, test_problems) use a small Rust scanner, standard library only: a tokenizer that
knows comments (line, nested block), string literals (plain, raw r#"..."#, byte, C), char literals and lifetimes,
and an item reader that finds the bodies of functions. It fails closed: what it cannot read is a problem.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

import land
from adapter import Adapter, AdapterError, UnitsRun

CARGO_LLVM_COV_VERSION = "0.9.0"
REPORTS = Path(".agent/reports/land/rust")


# ---------------------------------------------------------------------------------------------------------------
# The scanner (pure): tokens, bracket pairs, function bodies.


class ScanError(ValueError):
    """Rust text the scanner cannot classify with confidence (an unterminated literal, unbalanced brackets)."""


@dataclass(frozen=True)
class Token:
    """One token: kind is ident, punct, literal or lifetime; first and last are the 1-based lines it spans."""

    kind: str
    text: str
    first: int
    last: int


OPENERS = {"(": ")", "[": "]", "{": "}"}
CLOSERS = frozenset(OPENERS.values())
# Words that may precede `fn`, `impl`, `trait` or an extern block in an item's head.
QUALIFIERS = frozenset({"const", "async", "unsafe", "extern", "default", "safe"})
CONTAINERS = frozenset({"impl", "trait", "mod"})
STRING_PREFIXES = frozenset({"b", "c"})
RAW_PREFIXES = frozenset({"r", "br", "cr"})


def is_ident_start(char: str) -> bool:
    return char == "_" or char.isalpha()


def is_ident_char(char: str) -> bool:
    return char == "_" or char.isalnum()


def line_at(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def end_of_block_comment(text: str, start: int) -> int:
    """The index after the `*/` closing the (nested) block comment that opens at `start`."""
    depth = 0
    index = start
    while index < len(text):
        if text.startswith("/*", index):
            depth += 1
            index += 2
        elif text.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    raise ScanError(f"unterminated block comment at line {line_at(text, start)}")


def end_of_quoted(text: str, start: int) -> int:
    """The index after the closing quote of a string whose opening quote is at `start` (escapes respected)."""
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
        elif char == '"':
            return index + 1
        else:
            index += 1
    raise ScanError(f"unterminated string literal at line {line_at(text, start)}")


def end_of_raw(text: str, start: int) -> int:
    """The index after a raw string whose hashes or opening quote begin at `start` (r#"..."#)."""
    index = start
    while index < len(text) and text[index] == "#":
        index += 1
    if index >= len(text) or text[index] != '"':
        raise ScanError(f"malformed raw string literal at line {line_at(text, start)}")
    closing = '"' + "#" * (index - start)
    end = text.find(closing, index + 1)
    if end < 0:
        raise ScanError(f"unterminated raw string literal at line {line_at(text, start)}")
    return end + len(closing)


def end_of_char(text: str, start: int) -> Optional[int]:
    """The index after a char literal whose quote is at `start`, or None when the quote opens a lifetime."""
    if text.startswith("\\", start + 1):
        index = start + 3
        while index < len(text) and text[index] not in "'\n":
            index += 1
        if index >= len(text) or text[index] != "'":
            raise ScanError(f"unterminated char literal at line {line_at(text, start)}")
        return index + 1
    if start + 2 < len(text) and text[start + 2] == "'" and text[start + 1] != "\n":
        return start + 3
    if start + 1 < len(text) and is_ident_start(text[start + 1]):
        return None
    raise ScanError(f"a quote that is neither a char literal nor a lifetime at line {line_at(text, start)}")


def end_of_word(text: str, start: int) -> int:
    index = start
    while index < len(text) and is_ident_char(text[index]):
        index += 1
    return index


def end_of_number(text: str, start: int) -> int:
    index = end_of_word(text, start)
    if index + 1 < len(text) and text[index] == "." and text[index + 1].isdigit():
        index = end_of_word(text, index + 1)
    return index


def tokens_of(text: str) -> Tuple[Token, ...]:
    """The tokens of Rust source text, without whitespace and comments (doc comments included: they execute
    nothing, and `cargo test --tests` runs no doc tests)."""
    tokens: List[Token] = []
    index = 0
    line = 1
    counted = 0
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = len(text) if newline < 0 else newline
            continue
        if text.startswith("/*", index):
            index = end_of_block_comment(text, index)
            continue
        kind, end = token_end(text, index)
        line += text.count("\n", counted, index)
        counted = index
        tokens.append(Token(kind=kind, text=text[index:end], first=line, last=line + text.count("\n", index, end)))
        index = end
    return tuple(tokens)


def token_end(text: str, start: int) -> Tuple[str, int]:
    """The kind and end index of the token that starts at `start` (not whitespace, not a comment)."""
    char = text[start]
    if char == '"':
        return "literal", end_of_quoted(text, start)
    if char == "'":
        end = end_of_char(text, start)
        if end is None:
            return "lifetime", end_of_word(text, start + 1)
        return "literal", end
    if char.isdigit():
        return "literal", end_of_number(text, start)
    if is_ident_start(char):
        word_end = end_of_word(text, start)
        word = text[start:word_end]
        following = text[word_end] if word_end < len(text) else ""
        if word in STRING_PREFIXES and following == '"':
            return "literal", end_of_quoted(text, word_end)
        if word == "b" and following == "'":
            end = end_of_char(text, word_end)
            if end is None:
                raise ScanError(f"malformed byte literal at line {line_at(text, start)}")
            return "literal", end
        if word == "r" and following == "#" and word_end + 1 < len(text) and is_ident_start(text[word_end + 1]):
            return "ident", end_of_word(text, word_end + 1)
        if word in RAW_PREFIXES and following in ('"', "#"):
            return "literal", end_of_raw(text, word_end)
        return "ident", word_end
    if text.startswith("->", start):
        return "punct", start + 2
    return "punct", start + 1


def bracket_pairs(tokens: Sequence[Token]) -> Dict[int, int]:
    """Each opening bracket's index mapped to its closing bracket's index; unbalanced brackets raise ScanError."""
    pairs: Dict[int, int] = {}
    stack: List[int] = []
    for index, token in enumerate(tokens):
        if token.kind != "punct":
            continue
        if token.text in OPENERS:
            stack.append(index)
        elif token.text in CLOSERS:
            if not stack or OPENERS[tokens[stack[-1]].text] != token.text:
                raise ScanError(f"unbalanced {token.text!r} at line {token.first}")
            pairs[stack.pop()] = index
    if stack:
        opener = tokens[stack[-1]]
        raise ScanError(f"unclosed {opener.text!r} from line {opener.first}")
    return pairs


def is_punct(tokens: Sequence[Token], index: int, text: str) -> bool:
    return index < len(tokens) and tokens[index].kind == "punct" and tokens[index].text == text


def is_word(tokens: Sequence[Token], index: int, text: str) -> bool:
    return index < len(tokens) and tokens[index].kind == "ident" and tokens[index].text == text


def head_end(tokens: Sequence[Token], pairs: Mapping[int, int], start: int, end: int) -> Tuple[Optional[int], int]:
    """Reads an item head (a function signature, an impl, trait or mod head) from `start`: the index of the `{`
    opening its block, or None when `;` ends it, and the index after the item. Brackets nested in the head,
    including braces inside generic arguments, are skipped whole."""
    angles = 0
    index = start
    while index < end:
        token = tokens[index]
        if token.kind == "punct":
            if token.text == "{" and angles == 0:
                return index, pairs[index] + 1
            if token.text in OPENERS:
                index = pairs[index] + 1
                continue
            if token.text == "<":
                angles += 1
            elif token.text == ">":
                angles -= 1
                if angles < 0:
                    raise ScanError(f"unbalanced '>' in an item head at line {token.first}")
            elif token.text == ";" and angles == 0:
                return None, index + 1
        index += 1
    line = tokens[start - 1].first if start > 0 else 1
    raise ScanError(f"the item at line {line} has neither a body nor a ';'")


def skip_item(tokens: Sequence[Token], pairs: Mapping[int, int], start: int, end: int) -> int:
    """The index after an item that holds no function bodies land counts (struct, enum, union, use, const,
    static, type, macro_rules!, a macro invocation): it ends at `;` or after a `{...}` block."""
    index = start
    while index < end:
        token = tokens[index]
        if token.kind == "punct" and token.text in OPENERS:
            close = pairs[index]
            if token.text == "{":
                return close + 1
            index = close + 1
            continue
        if token.kind == "punct" and token.text == ";":
            return index + 1
        index += 1
    return end


def skip_attributes(tokens: Sequence[Token], pairs: Mapping[int, int], start: int, end: int) -> int:
    """The index after the attributes (#[...], #![...]) and the visibility (pub, pub(...)) at `start`."""
    index = start
    while index < end:
        if is_punct(tokens, index, "#"):
            bracket = index + 2 if is_punct(tokens, index + 1, "!") else index + 1
            if not is_punct(tokens, bracket, "["):
                raise ScanError(f"'#' that starts no attribute at line {tokens[index].first}")
            index = pairs[bracket] + 1
        elif is_word(tokens, index, "pub"):
            index = pairs[index + 1] + 1 if is_punct(tokens, index + 1, "(") else index + 1
        else:
            return index
    return index


def function_bodies(tokens: Sequence[Token], pairs: Mapping[int, int], start: int, end: int) -> List[Tuple[int, int]]:
    """The (open, close) token indices of the bodies of the functions declared among the items in [start, end),
    including methods of impl and trait blocks and functions of nested modules. A const fn's body is left out:
    the compiler evaluates it, so coverage cannot tie it to the tests that depend on it. Functions inside macro
    invocations (proptest!, macro_rules!) are left out too: the macro decides what they become."""
    bodies: List[Tuple[int, int]] = []
    index = start
    while index < end:
        index = skip_attributes(tokens, pairs, index, end)
        if index >= end:
            break
        head = index
        qualifiers: Set[str] = set()
        while head < end and tokens[head].kind == "ident" and tokens[head].text in QUALIFIERS:
            qualifiers.add(tokens[head].text)
            head += 1
            if tokens[head - 1].text == "extern" and head < end and tokens[head].kind == "literal":
                head += 1
        if is_word(tokens, head, "fn"):
            block, after = head_end(tokens, pairs, head + 1, end)
            if block is not None and "const" not in qualifiers:
                bodies.append((block, pairs[block]))
            index = after
        elif head < end and tokens[head].kind == "ident" and tokens[head].text in CONTAINERS:
            block, after = head_end(tokens, pairs, head + 1, end)
            if block is not None:
                bodies += function_bodies(tokens, pairs, block + 1, pairs[block])
            index = after
        elif "extern" in qualifiers and is_punct(tokens, head, "{"):
            bodies += function_bodies(tokens, pairs, head + 1, pairs[head])
            index = pairs[head] + 1
        else:
            index = skip_item(tokens, pairs, index, end)
    return bodies


def lines_outside_function_bodies(text: str) -> FrozenSet[int]:
    """Every line holding a token that is not inside a (non-const) function body, braces included in the body.
    Lines with no token (blank, or only comments) are never in it. Raises ScanError for text it cannot read."""
    tokens = tokens_of(text)
    pairs = bracket_pairs(tokens)
    inside = [False] * len(tokens)
    for first, last in function_bodies(tokens, pairs, 0, len(tokens)):
        for index in range(first, last + 1):
            inside[index] = True
    outside: Set[int] = set()
    for index, token in enumerate(tokens):
        if not inside[index]:
            outside.update(range(token.first, token.last + 1))
    return frozenset(outside)


# Code or data that a file names at compile time or reads at run time: coverage of the full suite cannot tie it to
# the tests that depend on it (rule 6). Matched on the whole text, comments included, which only errs towards the
# full suite.
DYNAMIC_RUST = re.compile(
    r"\binclude(?:_str|_bytes)?\s*!"
    r"|#\s*!?\s*\[\s*path\b"
    r"|\b(?:option_)?env\s*!"
    r"|\bread_to_string\b|\bread_dir\b|\bOpenOptions\b"
    r"|\bFile\s*::\s*open\b"
    r"|\bfs\s*::"
)


def rust_source_problems(before: str, after: str) -> Tuple[str, ...]:
    """Why a change to a Rust source file cannot be tied to the tests that executed it (rules 5 and 6).

    Coverage ties a line to a test only when the line runs during that test. Outside function bodies, Rust code is
    compiled, not run: items, constants, statics, types, trait and impl heads, signatures, attributes, `use` and
    `mod` declarations, macros, and const fn bodies. A changed line there (blank and comment-only lines aside) is
    reported, as is a file that embeds or reads files, and any text the scanner cannot read.
    """
    outside: List[FrozenSet[int]] = []
    for label, text in (("before", before), ("after", after)):
        try:
            outside.append(lines_outside_function_bodies(text))
        except ScanError as error:
            return (f"cannot be read ({label} the change): {error}",)
    for text in (before, after):
        found = DYNAMIC_RUST.search(text)
        if found is not None:
            return (f"embeds or reads files ({found.group(0).strip()})",)
    removed, added = land.changed_line_numbers(before, after)
    problems = [f"line {number} is outside a function body" for number in sorted(added) if number in outside[1]]
    problems += [f"removed line {number} was outside a function body" for number in sorted(removed) if number in outside[0]]
    return tuple(problems)


def rust_test_problems(text: str) -> Tuple[str, ...]:
    """A changed test file runs whole; the scanner only has to read it (rule 7)."""
    try:
        lines_outside_function_bodies(text)
    except ScanError as error:
        return (f"cannot be read: {error}",)
    return ()


# ---------------------------------------------------------------------------------------------------------------
# Cargo (side effects).


@dataclass(frozen=True)
class Target:
    """A cargo target that `cargo test --tests` builds: its package and the cargo arguments that select it."""

    package: str
    kinds: Tuple[str, ...]
    selector: Tuple[str, ...]


@dataclass(frozen=True)
class TestCase:
    """One kit test ID with the target that holds it and its libtest name (module path joined with ::)."""

    unit: str
    file: str
    name: str
    target: Target


def plain_environment() -> Dict[str, str]:
    """The environment for cargo: libtest output is parsed, so never coloured."""
    environment = dict(os.environ)
    environment["CARGO_TERM_COLOR"] = "never"
    return environment


def run_output(args: Sequence[str], environment: Mapping[str, str], what: str) -> str:
    """stdout of a command that must succeed; a failure raises AdapterError with the command's own output."""
    done = subprocess.run(list(args), env=dict(environment), capture_output=True, text=True)
    if done.returncode != 0:
        tail = (done.stderr.strip() or done.stdout.strip())[-3000:]
        raise AdapterError(f"{what} failed ({' '.join(args)}, status {done.returncode}): {tail}")
    return done.stdout


def selector_of(kinds: Sequence[str], name: str) -> Tuple[str, ...]:
    if "bin" in kinds:
        return ("--bin", name)
    if "test" in kinds:
        return ("--test", name)
    if "example" in kinds:
        return ("--example", name)
    if "bench" in kinds:
        return ("--bench", name)
    return ("--lib",)


def cargo_targets(environment: Mapping[str, str]) -> Tuple[Path, Dict[str, Target]]:
    """The target directory and every target `cargo test --tests` runs (test = true), by its source file relative
    to the project root: the file part of the kit's test IDs (results-libtest-ids)."""
    root = Path.cwd().resolve()
    value: object = json.loads(
        run_output(["cargo", "metadata", "--locked", "--no-deps", "--format-version", "1"], environment, "cargo metadata")
    )
    if not isinstance(value, dict) or not isinstance(value.get("packages"), list) or not isinstance(value.get("target_directory"), str):
        raise AdapterError("cargo metadata did not describe packages and a target directory")
    targets: Dict[str, Target] = {}
    for package in value["packages"]:
        if not isinstance(package, dict) or not isinstance(package.get("targets"), list):
            raise AdapterError("cargo metadata lists a package without targets")
        for target in package["targets"]:
            if not isinstance(target, dict) or target.get("test") is not True:
                continue
            kinds = tuple(str(kind) for kind in target.get("kind", []))
            source = Path(str(target.get("src_path"))).resolve()
            try:
                file = source.relative_to(root).as_posix()
            except ValueError as error:
                raise AdapterError(f"the test target {target.get('name')} lies outside the project: {source}") from error
            if file in targets:
                raise AdapterError(f"two test targets share the source file {file}; land cannot tell their tests apart")
            targets[file] = Target(package=str(package.get("name")), kinds=kinds, selector=selector_of(kinds, str(target.get("name"))))
    return Path(value["target_directory"]), targets


def cargo_test_args(target: Target) -> List[str]:
    return ["cargo", "test", "--locked", "--no-fail-fast", "-p", target.package, *target.selector]


def test_cases(units: Sequence[str], targets: Mapping[str, Target]) -> List[TestCase]:
    cases: List[TestCase] = []
    for unit in units:
        file, _, name = unit.partition("::")
        target = targets.get(file)
        if target is None or not name:
            raise AdapterError(f"the test {unit} names no test target cargo knows ({', '.join(sorted(targets))})")
        cases.append(TestCase(unit=unit, file=file, name=name.replace(" > ", "::"), target=target))
    return cases


def run_selection(units: Sequence[str], test_files: Sequence[str], results: Path) -> int:
    """Runs the selection as `make test` runs the suite (cargo test --locked --no-fail-fast, plain libtest output),
    one cargo run per test target: whole targets for the changed test files, exactly the named tests otherwise.
    results-libtest turns the combined output into the normalized results. A changed test file that is no test
    target (a helper module under tests/) has no tests of its own; the tests that executed it are among `units`."""
    environment = plain_environment()
    _, targets = cargo_targets(environment)
    whole = sorted(file for file in set(test_files) if file in targets)
    named: Dict[str, List[str]] = {}
    for case in test_cases(units, targets):
        if case.file not in whole:
            named.setdefault(case.file, []).append(case.name)
    results.parent.mkdir(parents=True, exist_ok=True)
    if not whole and not named:
        results.write_text("")
        return 0
    log = results.parent / "land.libtest.txt"
    status = 0
    with log.open("w") as output:
        for file in sorted(set(whole) | set(named)):
            args = cargo_test_args(targets[file])
            if file in named:
                args += ["--", "--exact", *sorted(set(named[file]))]
            done = subprocess.run(args, env=environment, stdout=output, stderr=subprocess.STDOUT)
            if done.returncode != 0 and status == 0:
                status = done.returncode
    print(log.read_text(), end="")
    converted = subprocess.run([".agent/bin/results-libtest", str(log)], capture_output=True, text=True)
    if converted.returncode != 0:
        raise AdapterError(f"results-libtest failed: {converted.stderr.strip()}")
    results.write_text(converted.stdout)
    return status


def coverage_environment(target_directory: Path) -> Dict[str, str]:
    """The environment cargo-llvm-cov gives for an instrumented build, in its own target directory."""
    environment = plain_environment()
    version = run_output(["cargo", "llvm-cov", "--version"], environment, "cargo llvm-cov --version").strip()
    if version.split()[-1:] != [CARGO_LLVM_COV_VERSION]:
        raise AdapterError(
            f"land needs cargo-llvm-cov {CARGO_LLVM_COV_VERSION}, found {version!r}: "
            f"cargo install --locked cargo-llvm-cov --version {CARGO_LLVM_COV_VERSION}"
        )
    shown = run_output(["cargo", "llvm-cov", "show-env", "--no-cfg-coverage"], environment, "cargo llvm-cov show-env")
    for line in shown.splitlines():
        words = shlex.split(line)
        if len(words) != 1 or "=" not in words[0]:
            raise AdapterError(f"cargo llvm-cov show-env printed a line land cannot read: {line!r}")
        key, value = words[0].split("=", 1)
        environment[key] = value
    if "RUSTC_WRAPPER" not in environment or "LLVM_PROFILE_FILE" not in environment:
        raise AdapterError("cargo llvm-cov show-env did not set RUSTC_WRAPPER and LLVM_PROFILE_FILE")
    environment["CARGO_TARGET_DIR"] = str(target_directory / "land-coverage")
    return environment


def llvm_tool(name: str, variable: str, environment: Mapping[str, str]) -> str:
    """An LLVM tool as cargo-llvm-cov finds it: $LLVM_COV / $LLVM_PROFDATA, else the toolchain's llvm-tools."""
    named = environment.get(variable)
    if named:
        return named
    rustc = environment.get("RUSTC", "rustc")
    sysroot = run_output([rustc, "--print", "sysroot"], environment, "rustc --print sysroot").strip()
    verbose = run_output([rustc, "-vV"], environment, "rustc -vV")
    host = [line.split(":", 1)[1].strip() for line in verbose.splitlines() if line.startswith("host:")]
    if len(host) != 1:
        raise AdapterError(f"rustc -vV names no host: {verbose.strip()}")
    path = Path(sysroot) / "lib" / "rustlib" / host[0] / "bin" / name
    if not path.is_file():
        raise AdapterError(f"{path} is missing: run `rustup component add llvm-tools`, or set {variable}")
    return str(path)


def instrumented_executables(environment: Mapping[str, str]) -> List[str]:
    """Builds every test target with instrumentation and returns the executables (test binaries and the binaries
    integration tests run), whose coverage mappings llvm-cov reads."""
    built = subprocess.run(
        ["cargo", "test", "--locked", "--tests", "--no-run", "--message-format=json"],
        env=dict(environment),
        capture_output=True,
        text=True,
    )
    if built.returncode != 0:
        raise AdapterError(f"the instrumented build failed (status {built.returncode}): {built.stderr.strip()[-3000:]}")
    executables: List[str] = []
    for line in built.stdout.splitlines():
        message: object = json.loads(line)
        if not isinstance(message, dict) or message.get("reason") != "compiler-artifact":
            continue
        target = message.get("target")
        if isinstance(target, dict) and "proc-macro" in target.get("kind", []):
            raise AdapterError(f"{target.get('src_path')} is a proc-macro: it runs at compile time, where coverage cannot see it")
        executable = message.get("executable")
        if isinstance(executable, str) and executable not in executables:
            executables.append(executable)
    if not executables:
        raise AdapterError("the instrumented build produced no executables")
    return executables


def outcome_of(output: str, name: str) -> str:
    """The libtest outcome of one test run alone: passed, ignored or failed (also when it did not report)."""
    for line in output.splitlines():
        if line.startswith(f"test {name} ... "):
            outcome = line[len(f"test {name} ... ") :]
            if outcome == "ok":
                return "passed"
            return "ignored" if outcome.startswith("ignored") else "failed"
    return "failed"


def executed_files(lcov: str, root: Path, tracked: FrozenSet[str]) -> Set[str]:
    """The tracked repository files with at least one executed line in an lcov report."""
    files: Set[str] = set()
    current: Optional[str] = None
    for line in lcov.splitlines():
        if line.startswith("SF:"):
            source = Path(line[3:]).resolve()
            relative = source.relative_to(root).as_posix() if source.is_relative_to(root) else None
            current = relative if relative in tracked else None
        elif line.startswith("DA:") and current is not None:
            fields = line[3:].split(",")
            if len(fields) >= 2 and int(fields[1]) > 0:
                files.add(current)
    return files


def llvm_version(printed: str) -> str:
    """The `LLVM version ...` line of `llvm-cov --version`."""
    found = [line.strip() for line in printed.splitlines() if "version" in line]
    if not found:
        raise AdapterError(f"llvm-cov --version printed no version: {printed.strip()}")
    return found[0]


def build_units() -> UnitsRun:
    """The full suite, one test per process with its own coverage profile (see the module's docstring)."""
    plain = plain_environment()
    target_directory, targets = cargo_targets(plain)
    environment = coverage_environment(target_directory)
    profdata = llvm_tool("llvm-profdata", "LLVM_PROFDATA", environment)
    llvm_cov = llvm_tool("llvm-cov", "LLVM_COV", environment)
    executables = instrumented_executables(environment)
    profiles = (REPORTS / "profiles").resolve()
    if profiles.exists():
        shutil.rmtree(profiles)
    profiles.mkdir(parents=True)
    listing = dict(environment, LLVM_PROFILE_FILE=str(profiles / "list-%p-%m.profraw"))
    ids = run_output(["make", "--no-print-directory", "-s", "test-ids"], listing, "make test-ids").splitlines()
    root = Path.cwd().resolve()
    tracked = frozenset(run_output(["git", "ls-files", "-z"], plain, "git ls-files").split("\0")) - {""}
    status = 0
    units: Dict[str, List[str]] = {}
    for number, case in enumerate(test_cases(ids, targets)):
        for stale in profiles.iterdir():
            stale.unlink()
        pattern = str(profiles / f"{number}-%p-%m.profraw")
        args = cargo_test_args(case.target) + ["--", "--exact", case.name]
        done = subprocess.run(args, env=dict(environment, LLVM_PROFILE_FILE=pattern), capture_output=True, text=True)
        outcome = outcome_of(done.stdout + done.stderr, case.name)
        if done.returncode != 0 or outcome == "failed":
            print(f"land map: {case.unit} failed (cargo status {done.returncode})")
            status = done.returncode or 1
        written = sorted(str(path) for path in profiles.glob(f"{number}-*.profraw"))
        files = {case.file}
        if written:
            merged = str(profiles / f"{number}.profdata")
            run_output([profdata, "merge", "-sparse", *written, "-o", merged], environment, "llvm-profdata merge")
            objects = [executables[0]] + [arg for executable in executables[1:] for arg in ("-object", executable)]
            lcov = run_output([llvm_cov, "export", "-format=lcov", f"-instr-profile={merged}", *objects], environment, "llvm-cov export")
            files |= executed_files(lcov, root, tracked)
        elif outcome == "passed":
            raise AdapterError(f"{case.unit} passed but wrote no coverage profile to {profiles}")
        units[case.unit] = sorted(files)
    shutil.rmtree(profiles)
    tools = {
        "cargo-llvm-cov": CARGO_LLVM_COV_VERSION,
        "rustc": run_output([environment.get("RUSTC", "rustc"), "--version"], plain, "rustc --version").strip(),
        "llvm-cov": llvm_version(run_output([llvm_cov, "--version"], plain, "llvm-cov --version")),
    }
    return UnitsRun(status=status, units=units, tools=tools)


ADAPTER = Adapter(
    name="rust",
    manifest="Cargo.toml",
    source_suffixes=(".rs",),
    reads_recorded=False,
    source_problems=rust_source_problems,
    test_problems=rust_test_problems,
    build_units=build_units,
    run_selection=run_selection,
)
