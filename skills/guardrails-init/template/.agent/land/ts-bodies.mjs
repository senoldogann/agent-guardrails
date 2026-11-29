/**
 * land's reader of JavaScript and TypeScript sources (used by .agent/land/lang_node.py; docs/land.md rules 5 and 7).
 *
 * Reads {"texts": [<source>, ...]} as JSON on stdin and prints {"parser": <name@version>, "results": [...]} with
 * one result per text: {"lines": <one character per line>} or {"error": <why it does not parse>}. A line is
 * "b" when everything on it lies inside a function body (between the braces of a function declaration or
 * expression, a block-bodied arrow function, a method, a constructor or an accessor), "c" when it holds only
 * whitespace and comments, and "o" otherwise (module-level code, class bodies, decorators, signatures, parameters
 * and default values, type declarations). Lines are split at \n, \r\n and \r only; the caller refuses other line
 * separators.
 *
 * The file name is unknown, so each text is parsed as TypeScript and as TSX (JavaScript and JSX parse as either).
 * A text that parses without syntax errors in only one of them is read that way; when both parse, a line is "b"
 * or "c" only if it is in both readings. A text that parses in neither is an error.
 *
 * The parser is the project's own `typescript` package, resolved from the current directory: its classic API up
 * to version 6, its `typescript/unstable/*` API from version 7. Without it the script exits with status 1 and
 * says why on stderr; the caller then treats every change as one coverage cannot tie to tests.
 */
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

const fail = (message) => {
	process.stderr.write(`ts-bodies: ${message}\n`);
	process.exit(1);
};

const projectRequire = createRequire(path.join(process.cwd(), "package.json"));

const typescriptVersion = () => {
	try {
		return String(projectRequire("typescript/package.json").version);
	} catch (error) {
		return fail(`the project's typescript package cannot be loaded from ${process.cwd()}: ${error.message}`);
	}
};

const FUNCTION_KINDS = [
	"FunctionDeclaration",
	"FunctionExpression",
	"ArrowFunction",
	"MethodDeclaration",
	"Constructor",
	"GetAccessor",
	"SetAccessor",
];

/** Offsets of the line starts and ends (without the line break) of a text. */
const lineSpans = (text) => {
	const spans = [];
	const breaks = /\r\n|\r|\n/g;
	let start = 0;
	for (let found = breaks.exec(text); found !== null; found = breaks.exec(text)) {
		spans.push([start, found.index]);
		start = found.index + found[0].length;
	}
	spans.push([start, text.length]);
	return spans;
};

const isSpace = (character) => /\s/.test(character);

/** Merged, sorted [start, end) ranges. */
const merged = (ranges) => {
	const sorted = [...ranges].sort((a, b) => a[0] - b[0]);
	const out = [];
	for (const [start, end] of sorted) {
		const last = out.at(-1);
		if (last !== undefined && start <= last[1]) last[1] = Math.max(last[1], end);
		else out.push([start, end]);
	}
	return out;
};

/** Whether every non-space character in [start, end) lies in one of the comment ranges. */
const onlyComments = (text, start, end, comments) => {
	let position = start;
	while (position < end) {
		if (isSpace(text[position])) {
			position += 1;
			continue;
		}
		const comment = comments.find(([from, to]) => from <= position && position < to);
		if (comment === undefined) return false;
		position = comment[1];
	}
	return true;
};

/**
 * One character per line ("b", "c" or "o", see above) from a parsed source: `bodies` are the [start, end)
 * interiors of function bodies, `comments` the comment ranges found in the trivia around every node.
 */
const classify = (text, bodies, comments) => {
	const commentRanges = merged(comments);
	return lineSpans(text)
		.map(([lineStart, lineEnd]) => {
			let start = lineStart;
			let end = lineEnd;
			while (start < end && isSpace(text[start])) start += 1;
			while (end > start && isSpace(text[end - 1])) end -= 1;
			if (start === end || onlyComments(text, start, end, commentRanges)) return "c";
			return bodies.some(([from, to]) => from <= start && end <= to) ? "b" : "o";
		})
		.join("");
};

/**
 * Walks a parsed source file and returns its line classes. `api` abstracts the two TypeScript APIs:
 * kinds (SyntaxKind), children(node, visit), start(node), leading(text, pos) and trailing(text, pos).
 */
const linesOf = (api, sourceFile, text) => {
	const functionKinds = new Set(FUNCTION_KINDS.map((name) => api.kinds[name]));
	const bodies = [];
	const comments = [];
	const addComments = (ranges) => {
		for (const range of ranges ?? []) comments.push([range.pos, range.end]);
	};
	const visit = (node) => {
		addComments(api.leading(text, node.pos));
		addComments(api.trailing(text, node.end));
		const body = node.body;
		if (functionKinds.has(node.kind) && body !== undefined && body.kind === api.kinds.Block) {
			const open = api.start(body);
			if (text[open] !== "{" || text[body.end - 1] !== "}") {
				throw new Error(`a function body at offset ${open} is not enclosed in braces`);
			}
			bodies.push([open + 1, body.end - 1]);
		}
		api.children(node, visit);
	};
	visit(sourceFile);
	return classify(text, bodies, comments);
};

/** The reading of one text from its TS and TSX parses: {lines} or {error}. */
const combine = (asTs, asTsx) => {
	if (asTs.error !== undefined && asTsx.error !== undefined) return { error: asTs.error };
	if (asTs.error !== undefined) return asTsx;
	if (asTsx.error !== undefined) return asTs;
	const rank = { c: 0, b: 1, o: 2 };
	const length = Math.max(asTs.lines.length, asTsx.lines.length);
	let lines = "";
	for (let index = 0; index < length; index += 1) {
		const a = asTs.lines[index] ?? "o";
		const b = asTsx.lines[index] ?? "o";
		lines += rank[a] >= rank[b] ? a : b;
	}
	return { lines };
};

const describeDiagnostic = (diagnostic, flatten) => {
	const message = flatten(diagnostic);
	return `${message} (offset ${diagnostic.start ?? diagnostic.pos})`;
};

/** TypeScript up to 6: ts.createSourceFile, and ts.transpileModule for the syntax errors. */
const classicReader = () => {
	const ts = projectRequire("typescript");
	if (typeof ts.createSourceFile !== "function" || typeof ts.transpileModule !== "function") {
		return fail("the project's typescript package has no createSourceFile or transpileModule");
	}
	const api = {
		kinds: ts.SyntaxKind,
		children: (node, visit) => {
			ts.forEachChild(node, (child) => {
				visit(child);
			});
		},
		leading: (text, pos) => ts.getLeadingCommentRanges(text, pos),
		trailing: (text, pos) => ts.getTrailingCommentRanges(text, pos),
	};
	const flatten = (diagnostic) => ts.flattenDiagnosticMessageText(diagnostic.messageText, " ");
	const parse = (text, fileName, scriptKind) => {
		const transpiled = ts.transpileModule(text, {
			fileName,
			reportDiagnostics: true,
			compilerOptions: { jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.ESNext },
		});
		const errors = (transpiled.diagnostics ?? []).filter((d) => d.category === ts.DiagnosticCategory.Error);
		if (errors.length > 0) return { error: describeDiagnostic(errors[0], flatten) };
		const sourceFile = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true, scriptKind);
		return { lines: linesOf({ ...api, start: (node) => node.getStart(sourceFile) }, sourceFile, text) };
	};
	return {
		read: (texts) =>
			texts.map((text) =>
				combine(parse(text, "land.ts", ts.ScriptKind.TS), parse(text, "land.tsx", ts.ScriptKind.TSX)),
			),
		close: () => undefined,
	};
};

/** TypeScript 7: the typescript/unstable/* API over a virtual file system that holds only the texts. */
const nativeReader = async () => {
	const load = (name) => import(projectRequire.resolve(name));
	const [{ API }, { createVirtualFileSystem }, ast] = await Promise.all([
		load("typescript/unstable/sync"),
		load("typescript/unstable/fs"),
		load("typescript/unstable/ast"),
	]);
	const api = {
		kinds: ast.SyntaxKind,
		children: (node, visit) => {
			node.forEachChild((child) => {
				visit(child);
			});
		},
		start: (node) => node.getStart(),
		leading: (text, pos) => ast.getLeadingCommentRanges(text, pos),
		trailing: (text, pos) => ast.getTrailingCommentRanges(text, pos),
	};
	let client;
	return {
		read: (texts) => {
			const files = {};
			const names = texts.map((_, index) => [`/land/t${index}.ts`, `/land/t${index}.tsx`]);
			texts.forEach((text, index) => {
				files[names[index][0]] = text;
				files[names[index][1]] = text;
			});
			files["/land/tsconfig.json"] = JSON.stringify({
				compilerOptions: { jsx: "preserve", noLib: true, noResolve: true, types: [] },
				files: names.flat(),
			});
			client = new API({ cwd: "/land", fs: createVirtualFileSystem(files) });
			const project = client.updateSnapshot({ openProject: "/land/tsconfig.json" }).getProject("/land/tsconfig.json");
			if (project === undefined) throw new Error("TypeScript did not open the virtual project");
			const parse = (text, fileName) => {
				const errors = project.program.getSyntacticDiagnostics(fileName);
				if (errors.length > 0) return { error: describeDiagnostic(errors[0], (d) => String(d.text ?? d.messageText)) };
				const sourceFile = project.program.getSourceFile(fileName);
				if (sourceFile === undefined || sourceFile.text !== text) {
					throw new Error(`TypeScript did not return the text of ${fileName}`);
				}
				return { lines: linesOf(api, sourceFile, text) };
			};
			return texts.map((text, index) => combine(parse(text, names[index][0]), parse(text, names[index][1])));
		},
		close: () => client?.close(),
	};
};

const main = async () => {
	const input = JSON.parse(readFileSync(0, "utf8"));
	if (!Array.isArray(input.texts) || !input.texts.every((text) => typeof text === "string")) {
		return fail('stdin must be {"texts": [<string>, ...]}');
	}
	const version = typescriptVersion();
	const major = Number.parseInt(version.split(".")[0], 10);
	const reader = major >= 7 ? await nativeReader() : classicReader();
	try {
		const results = reader.read(input.texts);
		process.stdout.write(`${JSON.stringify({ parser: `typescript@${version}`, results })}\n`);
	} finally {
		reader.close();
	}
};

main().catch((error) => fail(error instanceof Error ? (error.stack ?? error.message) : String(error)));
