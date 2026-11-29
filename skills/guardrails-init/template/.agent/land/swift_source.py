"""land's reading of a changed Swift file (rules 5 to 7 of docs/land.md): pure, standard library only, Python 3.9.

There is no Swift parser in Python's standard library, so this module scans Swift text itself, as far as land needs:
comments (line, nested block), string literals (single-line, multi-line, raw with any number of `#`, and
interpolation `\\( ... )` holding any expression, nested strings and closures included), extended regex literals
`#/ ... /#`, identifiers, numbers, operators and brackets. It never guesses: text it cannot scan with confidence
(an unterminated literal or comment, unbalanced brackets, a character Swift has no use for outside literals, or a
`/` where Swift may start a bare regex literal) is an error, and land then runs the full suite.

Rule 5 compares the file's skeleton before and after the change: every token outside the bodies of `func`, `init`,
`deinit`, `subscript` and computed properties (`var name: Type { ... }`), with each body replaced by a placeholder.
Code in such a body runs only when it is called, so coverage ties it to the tests that called it. Everything else
(imports, attributes, type declarations, stored properties and their initial values, signatures and default
argument values, protocol requirements, conditional compilation) is declaration or initialization that coverage
does not tie to tests, so any change to the skeleton is a problem. Comments and whitespace are not part of the
skeleton, except where Swift reads whitespace: around operators, and line breaks between statements (see skeleton).

A computed property's placeholder names its accessors (get, set, willSet, didSet, ...), so turning a computed
property into a stored one with observers, or back, changes the skeleton. A property with an initial value
(`var x = 1 { didSet { ... } }`) keeps its observers in the skeleton.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple


class SwiftScanError(ValueError):
    """Swift text the scanner cannot read with confidence; the message names the line and what was found."""


@dataclass(frozen=True)
class Token:
    """One token. kind: word, pound (#if, #file), attribute (@MainActor), number, string, regex, punct or op.
    space: what precedes it, "" (nothing), " " (spaces or comments) or "\\n" (a line break)."""

    kind: str
    text: str
    line: int
    space: str


@dataclass(frozen=True)
class Scanned:
    """The tokens of a text and the position after the last one (for an interpolation, its closing parenthesis)."""

    tokens: Tuple[Token, ...]
    end: int


OPERATOR_CHARS = frozenset("/=-+!*%<>&|^~?")
PUNCTUATION = frozenset("()[]{},;:\\")
OPENING = {"(": ")", "[": "]", "{": "}"}
CLOSING = frozenset(")]}")
SPACE_RANK = {"": 0, " ": 1, "\n": 2}
# Tokens after which a `/` may start a bare regex literal (Swift 6 enables them): an expression can begin there.
REGEX_AFTER = frozenset("([{,;:")


def is_identifier_start(char: str) -> bool:
    return char.isalpha() or char == "_" or ord(char) > 127


def is_identifier_char(char: str) -> bool:
    return char.isalnum() or char == "_" or ord(char) > 127


def wider(space: str, other: str) -> str:
    return space if SPACE_RANK[space] >= SPACE_RANK[other] else other


def line_at(newlines: Sequence[int], position: int) -> int:
    """1-based line of a text position, from the sorted positions of the text's line breaks."""
    return bisect.bisect_right(newlines, position - 1) + 1


def newline_positions(text: str) -> List[int]:
    return [index for index, char in enumerate(text) if char == "\n"]


def tokenize(text: str) -> Tuple[Token, ...]:
    """Every token of a Swift text; SwiftScanError when it cannot be read with confidence or its brackets do not
    balance."""
    newlines = newline_positions(text)
    start = 0
    if text.startswith("#!"):
        start = text.find("\n") if "\n" in text else len(text)
    scanned = scan(text, start, newlines, False)
    bracket_pairs(scanned.tokens)
    return scanned.tokens


def scan(text: str, position: int, newlines: Sequence[int], in_interpolation: bool) -> Scanned:
    """Scans tokens from `position`; in an interpolation it stops at the `)` that closes it."""
    tokens: List[Token] = []
    space = "\n"
    depth = 0
    length = len(text)

    def fail(at: int, what: str) -> SwiftScanError:
        return SwiftScanError(f"line {line_at(newlines, at)}: {what}")

    def add(kind: str, start: int, end: int) -> None:
        nonlocal space
        tokens.append(Token(kind=kind, text=text[start:end], line=line_at(newlines, start), space=space))
        space = ""

    while position < length:
        char = text[position]
        following = text[position + 1] if position + 1 < length else ""
        if char == "\n":
            space = "\n"
            position += 1
        elif char in " \t\r\f\v":
            space = wider(space, " ")
            position += 1
        elif char == "/" and following == "/":
            end = text.find("\n", position)
            position = length if end < 0 else end
            space = wider(space, " ")
        elif char == "/" and following == "*":
            end = skip_block_comment(text, position)
            if end < 0:
                raise fail(position, "unterminated block comment")
            space = wider(space, "\n" if "\n" in text[position:end] else " ")
            position = end
        elif in_interpolation and char == ")" and depth == 0:
            return Scanned(tokens=tuple(tokens), end=position)
        elif char == '"' or (char == "#" and raw_string_hashes(text, position) > 0):
            end = skip_string(text, position, newlines)
            add("string", position, end)
            position = end
        elif char == "#" and extended_regex_hashes(text, position) > 0:
            end = skip_extended_regex(text, position)
            if end < 0:
                raise fail(position, "unterminated regex literal")
            add("regex", position, end)
            position = end
        elif char in "#@":
            end = position + 1
            if end >= length or not is_identifier_start(text[end]):
                raise fail(position, f"{char} without a name after it")
            while end < length and is_identifier_char(text[end]):
                end += 1
            add("pound" if char == "#" else "attribute", position, end)
            position = end
        elif char == "`":
            end = text.find("`", position + 1)
            if end < 0 or "\n" in text[position:end]:
                raise fail(position, "unterminated `identifier`")
            add("word", position, end + 1)
            position = end + 1
        elif is_identifier_start(char) or char == "$":
            end = position + 1
            while end < length and is_identifier_char(text[end]):
                end += 1
            add("word", position, end)
            position = end
        elif char.isdigit():
            end = skip_number(text, position)
            add("number", position, end)
            position = end
        elif char == "." and following != ".":
            add("punct", position, position + 1)
            position += 1
        elif char in OPERATOR_CHARS or char == ".":
            end = skip_operator(text, position)
            if char == "/" and end < length and not text[end].isspace() and regex_may_start(tokens, space):
                raise fail(position, "a `/` that Swift may read as the start of a bare regex literal")
            add("op", position, end)
            position = end
        elif char in PUNCTUATION:
            if in_interpolation and char == "(":
                depth += 1
            elif in_interpolation and char == ")":
                depth -= 1
            add("punct", position, position + 1)
            position += 1
        else:
            raise fail(position, f"unexpected character {char!r}")
    if in_interpolation:
        raise fail(position, "unterminated string interpolation")
    return Scanned(tokens=tuple(tokens), end=position)


def regex_may_start(tokens: Sequence[Token], space: str) -> bool:
    """Whether a `/` followed by a non-space may begin a bare regex literal: at the start of an expression (after
    an opening bracket, a separator, an operator or a keyword-like word) or after whitespace."""
    if not tokens or space != "":
        return True
    previous = tokens[-1]
    return previous.kind == "op" or (previous.kind == "punct" and previous.text in REGEX_AFTER)


def skip_block_comment(text: str, position: int) -> int:
    """The position after a nested /* ... */ comment, or -1 when it does not end."""
    depth = 0
    length = len(text)
    while position < length:
        if text.startswith("/*", position):
            depth += 1
            position += 2
        elif text.startswith("*/", position):
            depth -= 1
            position += 2
            if depth == 0:
                return position
        else:
            position += 1
    return -1


def raw_string_hashes(text: str, position: int) -> int:
    """The number of `#` that open a raw string literal at `position` (0 when none does)."""
    end = position
    while end < len(text) and text[end] == "#":
        end += 1
    return end - position if end < len(text) and text[end] == '"' and end > position else 0


def extended_regex_hashes(text: str, position: int) -> int:
    end = position
    while end < len(text) and text[end] == "#":
        end += 1
    return end - position if end < len(text) and text[end] == "/" and end > position else 0


def skip_extended_regex(text: str, position: int) -> int:
    """The position after #/ ... /# (with the same number of `#`), or -1 when it does not end."""
    hashes = extended_regex_hashes(text, position)
    closing = "/" + "#" * hashes
    index = position + hashes + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text.startswith(closing, index):
            return index + len(closing)
        else:
            index += 1
    return -1


def skip_string(text: str, position: int, newlines: Sequence[int]) -> int:
    """The position after the string literal that starts at `position`, interpolations included."""
    hashes = 0
    while text[position + hashes] == "#":
        hashes += 1
    index = position + hashes
    multi_line = text.startswith('"""', index)
    index += 3 if multi_line else 1
    closing = ('"""' if multi_line else '"') + "#" * hashes
    escape = "\\" + "#" * hashes
    length = len(text)
    while index < length:
        if text.startswith(escape, index):
            after = index + len(escape)
            if after < length and text[after] == "(":
                scanned = scan(text, after + 1, newlines, True)
                bracket_pairs(scanned.tokens)
                index = scanned.end + 1
            else:
                index = after + 1
        elif text.startswith(closing, index):
            return index + len(closing)
        elif text[index] == "\n" and not multi_line:
            break
        else:
            index += 1
    raise SwiftScanError(f"line {line_at(newlines, position)}: unterminated string literal")


def skip_number(text: str, position: int) -> int:
    end = position + 1
    length = len(text)
    while end < length:
        char = text[end]
        if char.isalnum() or char == "_":
            end += 1
        elif char == "." and end + 1 < length and text[end + 1].isdigit():
            end += 1
        elif char in "+-" and text[end - 1] in "eEpP" and not text[position:end].startswith(("0b", "0o")):
            end += 1
        else:
            break
    return end


def skip_operator(text: str, position: int) -> int:
    """The end of the operator at `position`: a run of operator characters (dots too when it starts with one) that
    stops before a comment."""
    allowed = OPERATOR_CHARS | frozenset(".") if text[position] == "." else OPERATOR_CHARS
    end = position + 1
    while end < len(text) and text[end] in allowed and not text.startswith(("//", "/*"), end):
        end += 1
    return end


def bracket_pairs(tokens: Sequence[Token]) -> Dict[int, int]:
    """Index of each opening bracket -> index of its closing one; SwiftScanError when they do not balance."""
    pairs: Dict[int, int] = {}
    stack: List[int] = []
    for index, token in enumerate(tokens):
        if token.kind != "punct":
            continue
        if token.text in OPENING:
            stack.append(index)
        elif token.text in CLOSING:
            if not stack or OPENING[tokens[stack[-1]].text] != token.text:
                raise SwiftScanError(f"line {token.line}: unbalanced {token.text!r}")
            pairs[stack.pop()] = index
    if stack:
        opened = tokens[stack[-1]]
        raise SwiftScanError(f"line {opened.line}: {opened.text!r} is never closed")
    return pairs


# A word that begins another declaration: a `func` or `init` that reaches one before a `{` has no body (a protocol
# requirement), and a `var` that does is stored.
DECLARATION_WORDS = frozenset(
    {
        "func", "init", "deinit", "subscript", "var", "let", "typealias", "associatedtype", "case", "struct", "class",
        "enum", "protocol", "extension", "actor", "import", "operator", "precedencegroup", "macro",
    }
)
BODY_WORDS = frozenset({"func", "init", "deinit", "subscript", "var"})
ACCESSOR_WORDS = frozenset(
    {"get", "set", "willSet", "didSet", "_read", "_modify", "read", "modify", "init", "unsafeAddress", "unsafeMutableAddress", "mutating", "nonmutating"}
)
# Words after which `var` binds a pattern, not a property: `for var x in`, `case var x`, `if var x`.
PATTERN_WORDS = frozenset({"for", "case", "if", "guard", "while"})


@dataclass(frozen=True)
class SkeletonEntry:
    """One token of the skeleton (a body is one entry): what it is and the line where it starts."""

    kind: str
    text: str
    space: str
    line: int


def body_start(tokens: Sequence[Token], index: int, end: int) -> Optional[int]:
    """The index of the `{` that opens the body of the declaration whose keyword is at `index`, or None when it has
    none: `func`, `init`, `deinit` and `subscript` bodies, and the accessor block of `var name: Type { ... }`."""
    keyword = tokens[index].text
    previous = tokens[index - 1] if index > 0 else None
    if previous is not None and previous.kind == "punct" and previous.text in (".", "\\"):
        return None
    if keyword == "var":
        if previous is not None and (
            (previous.kind == "word" and previous.text in PATTERN_WORDS) or (previous.kind == "punct" and previous.text in ",(")
        ):
            return None
        if index + 2 >= end or tokens[index + 1].kind != "word" or tokens[index + 2].text != ":":
            return None
    depth = 0
    for position in range(index + 1, end):
        token = tokens[position]
        if token.kind == "punct" and token.text in "([":
            depth += 1
        elif token.kind == "punct" and token.text in ")]":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0:
            if token.kind == "punct" and token.text == "{":
                return position
            if token.kind == "punct" and token.text in ("}", ";"):
                return None
            if token.kind == "op" and token.text == "=":
                return None
            if token.kind == "pound":
                return None
            if token.kind == "word" and (token.text in DECLARATION_WORDS or (keyword == "var" and token.text == "in")):
                return None
    return None


def accessors(tokens: Sequence[Token], opening: int, closing: int) -> str:
    """The accessor words directly inside a property's or subscript's block, e.g. "get,set"."""
    names: Set[str] = set()
    depth = 0
    for token in tokens[opening + 1 : closing]:
        if token.kind == "punct" and token.text in OPENING:
            depth += 1
        elif token.kind == "punct" and token.text in CLOSING:
            depth -= 1
        elif depth == 0 and token.kind == "word" and token.text in ACCESSOR_WORDS:
            names.add(token.text)
    return ",".join(sorted(names))


def skeleton(tokens: Sequence[Token]) -> Tuple[SkeletonEntry, ...]:
    """The tokens outside every body, with each body replaced by one placeholder entry.

    The whitespace before a token is kept where Swift reads it: around operators (prefix, postfix or infix), and
    line breaks outside parentheses and brackets (statements, trailing closures). Inside parentheses and brackets a
    line break next to an operator counts as a space, and elsewhere there whitespace is not kept."""
    pairs = bracket_pairs(tokens)
    entries: List[SkeletonEntry] = []
    depth = 0

    def emit(token: Token) -> None:
        nonlocal depth
        near_operator = token.kind == "op" or (bool(entries) and entries[-1].kind == "op")
        if depth == 0:
            space = token.space
        elif near_operator:
            space = " " if token.space == "\n" else token.space
        else:
            space = ""
        entries.append(SkeletonEntry(kind=token.kind, text=token.text, space=space, line=token.line))
        if token.kind == "punct" and token.text in "([":
            depth += 1
        elif token.kind == "punct" and token.text in ")]":
            depth -= 1

    index = 0
    end = len(tokens)
    while index < end:
        token = tokens[index]
        opening = body_start(tokens, index, end) if token.kind == "word" and token.text in BODY_WORDS else None
        if opening is None:
            emit(token)
            index += 1
            continue
        closing = pairs[opening]
        for position in range(index, opening + 1):
            emit(tokens[position])
        inner = "body" if token.text in ("func", "init", "deinit") else "accessors " + accessors(tokens, opening, closing)
        entries.append(SkeletonEntry(kind="body", text=inner, space="", line=tokens[opening].line))
        # The body's closing brace: the whitespace before it is the body's own.
        entries.append(SkeletonEntry(kind="punct", text="}", space="", line=tokens[closing].line))
        index = closing + 1
    return tuple(entries)


# Code or data loaded by a name computed at run time, files read at run time, and code that runs in the compiler
# (macros, package plugins): coverage of the full suite cannot tie a change near them to the tests it affects.
DYNAMIC_SWIFT = re.compile(
    r"\bNSClassFromString\b|\bNSSelectorFromString\b|\bobjc_(?:getClass|lookUpClass)\b|\bdl(?:open|sym)\b"
    r"|\bBundle\b|#bundle\b|#file(?:Path|ID)?\b|\bFileManager\b|\bFileHandle\b|\bfopen\b|\bfileURLWithPath\b"
    r"|\bforResource\b|\bcontentsOf(?:File|URL)\b"
    r"|\b(?:Data|NSData|String|NSString|NSDictionary|NSArray|InputStream|XMLParser)\s*\(\s*contentsOf\b"
    r"|\bSwiftSyntax\w*|\bCompilerPlugin\b|\bPackagePlugin\b"
)


def source_problems(before: str, after: str) -> Tuple[str, ...]:
    """Why a change to a Swift source file cannot be tied to the tests that executed it (rules 5 and 6); empty when
    every change lies inside a function, initializer, deinitializer, subscript or computed-property body."""
    skeletons: List[Tuple[SkeletonEntry, ...]] = []
    for label, text in (("before", before), ("after", after)):
        try:
            skeletons.append(skeleton(tokenize(text)))
        except SwiftScanError as error:
            return (f"cannot be parsed ({label} the change): {error}",)
    for text in (before, after):
        found = DYNAMIC_SWIFT.search(text)
        if found is not None:
            return (f"reads files, loads code by a computed name or runs in the compiler ({found.group(0)})",)
    old, new = skeletons
    for position in range(max(len(old), len(new))):
        old_entry = old[position] if position < len(old) else None
        new_entry = new[position] if position < len(new) else None
        if old_entry is None or new_entry is None or as_key(old_entry) != as_key(new_entry):
            line = new_entry.line if new_entry is not None else (old_entry.line if old_entry is not None else 0)
            side = "line" if new_entry is not None else "removed line"
            return (f"{side} {line} is outside a function body (declarations, stored properties, signatures)",)
    return ()


def as_key(entry: SkeletonEntry) -> Tuple[str, str, str]:
    return (entry.kind, entry.text, entry.space)


def test_problems(text: str) -> Tuple[str, ...]:
    """A changed test file runs with its whole test target; it only has to scan with balanced brackets (rule 7)."""
    try:
        tokenize(text)
    except SwiftScanError as error:
        return (f"cannot be parsed: {error}",)
    return ()
