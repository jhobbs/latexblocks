"""Parses .tex content files (the mathnotes LaTeX dialect) directly into a
typed PageDoc: prose HTML segments plus MathBlock trees. References are
emitted as placeholder elements resolved later against the block index
(ref_resolver.py). render_math() is the single seam through which math
becomes output markup.
"""

import os
import re
from types import SimpleNamespace
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union

from pylatexenc import latexwalker, macrospec
from pylatexenc.latexwalker import (
    LatexCharsNode,
    LatexCommentNode,
    LatexEnvironmentNode,
    LatexGroupNode,
    LatexMacroNode,
    LatexMathNode,
    LatexSpecialsNode,
    LatexWalker,
)

from .structured_math import (
    MathBlockType,
    MathBlock,
    DefinedTerm,
    PageDoc,
    SectionLabel,
    body_text,
    finalize_blocks,
    check_term_collisions,
    CHILD_MARKER_RE,
    math_to_dollar_text,
)
from .mathml import MathConversionError, get_converter
from . import notation

import html as html_lib


def _read_brace_group(text: str, pos: int) -> Tuple[str, int]:
    """Return (contents, position after closing brace) for the {...} group at
    text[pos]. Brace-counted, backslash-escape aware. Returns ('', pos) if
    text[pos] != '{' (caller treats this as a missing argument)."""
    if pos >= len(text) or text[pos] != "{":
        return "", pos
    depth, i = 1, pos + 1
    while i < len(text) and depth > 0:
        if text[i] == "\\":
            i += 1
        elif text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[pos + 1:i - 1], i


def _wrap_notation_macros(latex: str) -> str:
    """Rewrite registered notation macros as \\class{notation-ref …}{<expansion>}
    so the emitted MathML carries an identifiable class for the resolver to stamp.
    Zero-argument macros (\\integers) are handled by a single regex pass.
    Parameterised macros (\\bigO{h^2}) are handled by a brace-balanced scan.
    The worker never sees notation names — expansions substitute here."""
    registry = notation.get_registry()
    if not registry:
        return latex

    zero = {name: exp for name, (exp, arity) in registry.items() if arity == 0}
    param = {name: (exp, arity) for name, (exp, arity) in registry.items() if arity > 0}

    if zero:
        names = "|".join(sorted(zero, key=len, reverse=True))
        pattern = re.compile(r"\\(" + names + r")(?![A-Za-z])")
        latex = pattern.sub(
            lambda m: "\\class{notation-ref notation-ref--%s}{%s}"
            % (m.group(1), zero[m.group(1)]),
            latex,
        )

    for name, (expansion, arity) in sorted(param.items(), key=lambda kv: -len(kv[0])):
        latex = _wrap_param_notation(latex, name, expansion, arity)

    return latex


def _wrap_param_notation(latex: str, name: str, expansion: str, arity: int) -> str:
    """Replace \\name{a1}…{aN} with the notation-wrapped expanded form."""
    result: List[str] = []
    search_pat = re.compile(r"\\" + re.escape(name) + r"(?![A-Za-z])")
    i = 0
    while i < len(latex):
        m = search_pat.search(latex, i)
        if not m:
            result.append(latex[i:])
            break
        result.append(latex[i:m.start()])
        pos = m.end()
        args: List[str] = []
        for _ in range(arity):
            while pos < len(latex) and latex[pos] in " \t\n":
                pos += 1
            arg, new_pos = _read_brace_group(latex, pos)
            if new_pos == pos:
                # no brace group — leave macro untouched and move past it
                args = []
                break
            args.append(arg)
            pos = new_pos
        if len(args) == arity:
            exp = expansion
            for j in range(arity, 0, -1):
                exp = exp.replace(f"#{j}", args[j - 1])
            result.append(
                f"\\class{{notation-ref notation-ref--{name}}}{{{exp}}}"
            )
            i = pos
        else:
            result.append(latex[m.start():m.end()])
            i = m.end()
    return "".join(result)


# Structural shorthand macros (\bal ... \eal): one-line \def's read from the
# PRE-EXPANSION MACROS section of the configured .sty (the single source of
# truth, shared with pdflatex) and expanded textually before the pylatexenc
# walk — pylatexenc parses surface syntax without expanding macros, so
# anything that changes document structure (like opening display math) must
# be substituted first. Bodies are required to be single-line so node
# positions keep mapping to source lines. Two forms:
#   \def\name{body}            every \name becomes body
#   \def\name#1\delim{body}    TeX's delimited parameter: \name takes the text
#                              up to the next \delim as #1. The idiom for
#                              wrapping an environment that scans its own body
#                              for a literal \end (amsmath's align*), which a
#                              plain \def\eal{\end{align*}} would hide.
_PREEXPANSION_DEF_RE = re.compile(r"\\def\\([A-Za-z]+)(?:#1\\([A-Za-z]+))?\{")


class DelimitedMacro(NamedTuple):
    """\\def\\name#1\\delimiter{body}: body with #1 = the text up to \\delimiter."""
    delimiter: str
    body: str


PreexpansionMacro = Union[str, DelimitedMacro]


class PreexpansionError(ValueError):
    """A pre-expansion macro use that cannot be expanded; `line` is 1-based."""
    def __init__(self, line: int, message: str):
        super().__init__(message)
        self.line = line


def _parse_preexpansion_macros(sty: str, sty_name: str = "the .sty file") -> Dict[str, PreexpansionMacro]:
    begin = sty.find("% BEGIN PRE-EXPANSION MACROS")
    end = sty.find("% END PRE-EXPANSION MACROS")
    if begin == -1 or end == -1 or end <= begin:
        raise ValueError(f"{sty_name}: PRE-EXPANSION MACROS markers not found")
    section = sty[begin:end]
    macros: Dict[str, PreexpansionMacro] = {}
    for m in _PREEXPANSION_DEF_RE.finditer(section):
        depth, i = 1, m.end()
        while i < len(section) and depth > 0:
            if section[i] == "\\":
                i += 1
            elif section[i] == "{":
                depth += 1
            elif section[i] == "}":
                depth -= 1
            i += 1
        if depth != 0:
            raise ValueError(f"{sty_name}: unbalanced braces in \\def\\{m.group(1)}")
        body = section[m.end():i - 1]
        if "\n" in body:
            raise ValueError(
                f"{sty_name}: \\def\\{m.group(1)} body spans multiple lines; "
                f"pre-expansion bodies must be single-line to preserve "
                f"source-line mapping")
        if m.group(2):
            if re.search(r"#(?!1)", body):
                raise ValueError(f"{sty_name}: \\def\\{m.group(1)}: only #1 is supported "
                                 f"in a delimited pre-expansion body")
            macros[m.group(1)] = DelimitedMacro(m.group(2), body)
        else:
            macros[m.group(1)] = body
    if not macros:
        raise ValueError(f"{sty_name}: no macros in PRE-EXPANSION MACROS section")
    return macros


def _load_preexpansion_macros() -> Dict[str, PreexpansionMacro]:
    from .config import sty_path
    path = sty_path()
    with open(path, "r", encoding="utf-8") as f:
        return _parse_preexpansion_macros(f.read(), path)


_preexpansion_macros: Optional[Dict[str, PreexpansionMacro]] = None


def clear_preexpansion_cache() -> None:
    """Drop the cached PRE-EXPANSION MACROS table so the next parse reloads it
    from the (possibly reconfigured) .sty. Called by config.reset_state()."""
    global _preexpansion_macros
    _preexpansion_macros = None


def _expand_preexpansion(source: str,
                         macros: Optional[Dict[str, PreexpansionMacro]] = None) -> str:
    """Expand the PRE-EXPANSION macros textually. Delimited macros first (their
    argument may contain plain ones), then plain ones. Raises
    PreexpansionError for a delimited macro without its delimiter, a stray
    delimiter, or a nested use (TeX would pair them differently)."""
    if macros is None:
        global _preexpansion_macros
        if _preexpansion_macros is None:
            _preexpansion_macros = _load_preexpansion_macros()
        macros = _preexpansion_macros
    for name, macro in macros.items():
        if isinstance(macro, DelimitedMacro):
            source = _expand_delimited(source, name, macro)
    plain = {k: v for k, v in macros.items() if isinstance(v, str)}
    if not plain:
        return source
    names = "|".join(sorted(plain, key=len, reverse=True))
    pattern = re.compile(r"\\(" + names + r")(?![A-Za-z])")
    return pattern.sub(lambda m: plain[m.group(1)], source)


def _in_comment(source: str, pos: int) -> bool:
    """True if pos sits after an unescaped % on its line (TeX ignores it)."""
    line_start = source.rfind("\n", 0, pos) + 1
    return re.search(r"(?<!\\)%", source[line_start:pos]) is not None


def _expand_delimited(source: str, name: str, macro: DelimitedMacro) -> str:
    opener = re.compile(r"\\%s(?![A-Za-z])" % re.escape(name))
    closer = re.compile(r"\\%s(?![A-Za-z])" % re.escape(macro.delimiter))

    def uses(rx):
        return [m for m in rx.finditer(source) if not _in_comment(source, m.start())]

    def line(pos):
        return source.count("\n", 0, pos) + 1

    events = sorted([(m.start(), "open", m) for m in uses(opener)]
                    + [(m.start(), "close", m) for m in uses(closer)],
                    key=lambda e: e[0])
    out, pos, open_m = [], 0, None
    for at, kind, m in events:
        if kind == "open":
            if open_m is not None:
                raise PreexpansionError(
                    line(at), f"\\{name} inside an unfinished \\{name} ... \\{macro.delimiter} "
                              f"(opened on line {line(open_m.start())})")
            open_m = m
        else:
            if open_m is None:
                raise PreexpansionError(
                    line(at), f"\\{macro.delimiter} without a matching \\{name}")
            out.append(source[pos:open_m.start()])
            out.append(macro.body.replace("#1", source[open_m.end():m.start()]))
            pos, open_m = m.end(), None
    if open_m is not None:
        raise PreexpansionError(
            line(open_m.start()), f"\\{name} without a matching \\{macro.delimiter}")
    out.append(source[pos:])
    return "".join(out)


def render_math(latex: str, display: bool, alttext: Optional[str] = None) -> str:
    """THE math seam: every math node renders through this one function.

    Build-time MathML: delegate to the persistent MathJax node worker. The
    return value is serializer output — well-formed markup, inserted raw.
    Raises MathConversionError on unconvertible TeX; the emitter turns that
    into a LatexDialectError with file:line. `alttext` is the author's
    source when `latex` is not (display environments substitute placeholders
    for their \\intertext prose).
    """
    # TeX treats a newline as a space, but MathJax's \text{} swallows
    # newlines outright ("unstable\n equilibrium" -> "unstableequilibrium"),
    # so source files hard-wrapped inside math would lose spaces. Collapse
    # newlines (and surrounding indentation) to single spaces up front.
    stripped = re.sub(r"\s*\n\s*", " ", latex.strip())
    return get_converter().convert(
        _wrap_notation_macros(stripped), display,
        alttext=stripped if alttext is None else alttext)


class LatexDialectError(ValueError):
    """LaTeX outside the supported mathnotes dialect. Message is file:line: what."""


_BLOCK_ENV_NAMES = {t.value for t in MathBlockType}
_METADATA_MACROS = ("title", "description", "slug", "author", "date")
_IGNORED_MACROS = {"documentclass", "usepackage", "maketitle"}
_STYLE_MACROS = {"emph": "em", "textit": "em", "textbf": "strong", "texttt": "code"}
_ISLAND = "\x01"  # wraps block-level HTML islands inside a prose stream
_SECTION_LEVELS = {"section": 1, "subsection": 2, "subsubsection": 3, "paragraph": 4, "subparagraph": 5}
_ESCAPED_CHAR_MACROS = {"%", "&", "#", "_", "{", "}", " "}
# Standard LaTeX character-escape macros decoded to their literal characters
# in metadata arguments (_chars_arg): \_ \% \& \# \$ \{ \} plus the two named
# text-mode escapes. Anything else stays a hard error there — metadata values
# (titles, labels, ...) are plain text, never math or markup.
_CHARS_ARG_ESCAPES = {
    "_": "_", "%": "%", "&": "&", "#": "#", "$": "$", "{": "{", "}": "}",
    "textbackslash": "\\", "textasciitilde": "~",
}
_TABULAR_ALIGN = {"l": "left", "c": "center", "r": "right"}
# amsmath display environments, rendered whole by the math seam. Only the
# unnumbered forms: the site does not auto-number equations, so a numbered
# environment would number in the PDF but not on the page.
_DISPLAY_MATH_ENVS = {"align*", "gather*", "multline*", "equation*"}
_NUMBERED_MATH_ENVS = {"align", "gather", "multline", "equation"}
# \intertext{...} / \shortintertext{...} inside those: the argument is dialect
# prose, rendered here; the worker sees a placeholder in its place
_INTERTEXT_RE = re.compile(r"\\(?:short)?intertext\s*\{")
_INTERTEXT_PLACEHOLDER = "LBINTERTEXT%d"


def _nbsp_at_run_boundaries(html: str) -> str:
    """A space at either end of a text run next to a tag becomes U+00A0.

    Gecko applies MathML's token whitespace trimming to every text node
    under an mtext, HTML descendants included, so in Firefox the space
    before or after an inline element in \\intertext prose (inline math, a
    reference, \\emph) simply vanishes: "Because a and b" renders as
    "Becausea andb". No-break spaces are not trimmed, every engine draws
    them as a space, and lines still break at the element boundary
    (measured in Firefox 156, Chromium, WebKit)."""
    parts = re.split(r"(<[^>]+>)", html)
    for i in range(0, len(parts), 2):
        text = parts[i]
        if i > 0 and text.startswith(" "):
            text = "\u00a0" + text[1:]
        if i < len(parts) - 1 and text.endswith(" "):
            text = text[:-1] + "\u00a0"
        parts[i] = text
    return "".join(parts)

_THEOREM_LIKE = {"theorem", "lemma", "proposition"}
_ATTACHABLE_NOTES = {"note", "remark", "example", "intuition"}
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:-]*$")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


def _esc(text: str) -> str:
    return html_lib.escape(text, quote=False)


def _island(html_str: str) -> str:
    return f"{_ISLAND}{html_str}{_ISLAND}"


def _paragraphize(stream: str) -> str:
    """Convert an inline-HTML stream with \\x01-wrapped block islands and
    blank-line paragraph breaks into final HTML."""
    out = []
    for i, part in enumerate(stream.split(_ISLAND)):
        if i % 2 == 1:
            out.append(part)
        else:
            for para in re.split(r"\n\s*\n", part):
                para = para.strip()
                if not para:
                    continue
                out.append(f"<p>{para}</p>")
    return "\n".join(out)


def _collapse_islands(stream: str) -> str:
    """Whitespace-collapse a prose stream (like ' '.join(s.split())) while
    leaving \\x01-wrapped islands — already-final HTML such as verbatim
    blocks or nested lists — untouched. Used for list-item text, where
    naive whitespace collapsing would destroy newlines inside embedded
    <pre><code> blocks."""
    parts = stream.split(_ISLAND)
    out = []
    for i, part in enumerate(parts):
        out.append(part if i % 2 == 1 else " ".join(part.split()))
    return "".join(out)


def _heading_id(title_html: str) -> str:
    return MathBlock.normalize_label_from_title(
        re.sub(r"<[^>]+>", "", math_to_dollar_text(title_html)))


class _LstlistingArgsParser(macrospec.VerbatimArgsParser):
    """Verbatim-content parser for \\begin{lstlisting}...\\end{lstlisting}.

    pylatexenc's VerbatimArgsParser hardcodes \\end{verbatim}; this variant
    scans for \\end{lstlisting} instead. Any leading [options] remain part of
    the verbatim text and are handled by the transpiler.
    """

    def __init__(self):
        super().__init__(verbatim_arg_type="verbatim-environment")

    def parse_args(self, w, pos, parsing_state=None):
        end_marker = r"\end{lstlisting}"
        endpos = w.s.find(end_marker, pos)
        if endpos == -1:
            raise latexwalker.LatexWalkerParseError(
                s=w.s, pos=pos, msg=r"Cannot find matching \end{lstlisting}"
            )
        len_ = endpos - pos
        argd = macrospec.ParsedVerbatimArgs(
            verbatim_chars_node=w.make_node(
                latexwalker.LatexCharsNode,
                parsing_state=parsing_state,
                chars=w.s[pos:pos + len_],
                pos=pos,
                len=len_,
            )
        )
        return (argd, pos, len_)


def _latex_context():
    ctx = latexwalker.get_default_latex_context_db()
    ctx.add_context_category(
        "mathnotes",
        prepend=True,
        macros=[
            macrospec.MacroSpec("dref", "[{"),
            macrospec.MacroSpec("@", "[{"),  # \@{label}: shorthand for \dref
            macrospec.MacroSpec("pagelink", "[{"),
            macrospec.MacroSpec("includedemo", "{"),
            macrospec.MacroSpec("dembed", "{"),
            macrospec.MacroSpec("description", "{"),
            macrospec.MacroSpec("slug", "{"),
            macrospec.MacroSpec("detach", ""),
            macrospec.MacroSpec("source", "{"),
            macrospec.MacroSpec("synonyms", "{"),
            macrospec.MacroSpec("term", "[{"),
            macrospec.MacroSpec("tags", "{"),
            macrospec.MacroSpec("notation", "{{"),
            macrospec.MacroSpec("href", "{{"),
            macrospec.MacroSpec("llm", "[{"),
            macrospec.MacroSpec("paragraph", "*[{"),
            macrospec.MacroSpec("subparagraph", "*[{"),
            macrospec.MacroSpec("includegraphics", "[{"),
        ],
        environments=[
            macrospec.EnvironmentSpec(name, "[") for name in sorted(_BLOCK_ENV_NAMES)
        ] + [
            macrospec.EnvironmentSpec("lstlisting", args_parser=_LstlistingArgsParser()),
            macrospec.EnvironmentSpec("tabular", "{"),
            macrospec.EnvironmentSpec("enumerate", "["),
            macrospec.EnvironmentSpec("llm", "["),
        ],
    )
    return ctx


_CONTEXT = _latex_context()


def parse_latex_file(source: str, filepath: str = "<latex>") -> Tuple[Dict[str, Any], PageDoc]:
    """Parse a .tex content file into (metadata, PageDoc)."""
    return _Parser(source, filepath).run()


def _list_counter(number: int, style: str) -> str:
    """An enumitem counter value: \\alph* -> a, \\roman* -> iv, ..."""
    if style in ("alph", "Alph"):
        letters = ""
        while number:
            number, rem = divmod(number - 1, 26)
            letters = chr(ord("a") + rem) + letters
        return letters.upper() if style == "Alph" else letters
    if style in ("roman", "Roman"):
        numerals = ""
        for value, digits in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"),
                              (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
                              (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
            count, number = divmod(number, value)
            numerals += digits * count
        return numerals.upper() if style == "Roman" else numerals
    return str(number)


class _Parser:
    def __init__(self, source: str, filepath: str):
        try:
            self.source = _expand_preexpansion(source)
        except PreexpansionError as e:
            raise LatexDialectError(f"{filepath}:{e.line}: {e}") from e
        self.filepath = filepath
        self._demo_counter = 0
        self._in_llm = False
        # DefinedTerms collected by \term while parsing a block's body;
        # None outside a block (where \term is an error)
        self._term_sink: Optional[List[DefinedTerm]] = None
        # Labeled sections (\\section{...}\\label{...}); _last_heading is the
        # (title, id) of the heading _macro most recently rendered
        self._sections: List[SectionLabel] = []
        self._last_heading: Optional[Tuple[str, str]] = None

    def run(self) -> Tuple[Dict[str, Any], PageDoc]:
        try:
            walker = LatexWalker(self.source, latex_context=_CONTEXT, tolerant_parsing=False)
            nodes, _, _ = walker.get_latex_nodes()
        except latexwalker.LatexWalkerParseError as e:
            raise LatexDialectError(f"{self.filepath}: {e}") from e

        metadata: Dict[str, Any] = {"layout": "page"}
        body = nodes
        for n in nodes:
            if isinstance(n, LatexEnvironmentNode) and n.environmentname == "document":
                body = n.nodelist
                break
        self._scan_metadata(nodes, metadata)
        if body is not nodes:
            self._scan_metadata(body, metadata)

        items = self._build_items(body)
        top_blocks = [it for it in items if isinstance(it, MathBlock)]
        try:
            finalize_blocks(top_blocks)
        except ValueError as e:
            raise LatexDialectError(f"{self.filepath}: {e}") from e
        problems = check_term_collisions(top_blocks)
        if problems:
            line, message = problems[0]
            raise LatexDialectError(f"{self.filepath}:{line}: {message}")
        return metadata, PageDoc(items=items, sections=self._sections)

    # --- helpers ---

    def _err(self, node, message: str):
        line = self.source[: node.pos].count("\n") + 1
        raise LatexDialectError(f"{self.filepath}:{line}: {message}")

    def _chars_arg(self, macro_node) -> str:
        """Plain-text mandatory (last) argument of a macro, e.g. \\label{...}.

        Standard LaTeX character-escape macros (\\_ \\% \\& \\# \\$ \\{ \\}
        \\textbackslash \\textasciitilde) decode to their literal characters,
        and specials nodes (--, ---, `, ', ~, ...) decode to their literal
        source text. Any other macro, environment, or math node still raises
        — metadata values are plain text, never math or markup.

        \\textbackslash and \\textasciitilde take no arguments of their own
        (pylatexenc's default context gives them an empty argspec), so the
        standard authoring idiom of following them with an empty group to
        stop gobbling (\\textbackslash{}, \\textasciitilde{}) arrives as a
        separate, empty LatexGroupNode immediately after the macro node in
        this same nodelist — not as part of the macro's own args. Tolerate
        exactly that shape; a non-empty group still raises, same as any
        other unrecognized construct here."""
        args = macro_node.nodeargd.argnlist if macro_node.nodeargd else []
        group = args[-1] if args else None
        if group is None:
            self._err(macro_node, f"\\{macro_node.macroname} requires an argument")
        parts: List[str] = []
        skip_empty_group = False
        for n in group.nodelist:
            if skip_empty_group:
                skip_empty_group = False
                if isinstance(n, LatexGroupNode) and not n.nodelist:
                    continue
            if isinstance(n, LatexCharsNode):
                parts.append(n.chars)
            elif isinstance(n, LatexCommentNode):
                continue
            elif isinstance(n, LatexSpecialsNode):
                parts.append(n.specials_chars)
            elif isinstance(n, LatexMacroNode) and n.macroname in _CHARS_ARG_ESCAPES:
                parts.append(_CHARS_ARG_ESCAPES[n.macroname])
                if n.macroname in ("textbackslash", "textasciitilde"):
                    skip_empty_group = True
            else:
                self._err(
                    macro_node,
                    f"\\{macro_node.macroname} argument must be plain text "
                    f"(no math or commands)",
                )
        text = "".join(parts).strip()
        if not text:
            self._err(macro_node, f"\\{macro_node.macroname} argument must be plain text")
        return text

    def _llm_model(self, n, arg) -> str:
        """Plain-text model id from an llm marker's optional argument."""
        if any(not isinstance(c, (LatexCharsNode, LatexCommentNode))
               for c in arg.nodelist):
            self._err(n, "llm model id must be plain text like claude-fable-5")
        text = "".join(c.chars for c in arg.nodelist
                       if isinstance(c, LatexCharsNode)).strip()
        if not text or not _MODEL_ID_RE.match(text):
            self._err(n, f"invalid llm model id '{text}' — model id must "
                         "match [A-Za-z0-9][A-Za-z0-9._:-]*")
        return text

    def _llm_env_html(self, n) -> str:
        if self._in_llm:
            self._err(n, "llm environments may not nest inside llm-marked prose")
        args = n.nodeargd.argnlist if n.nodeargd else []
        model = None
        if args and args[0] is not None:
            model = self._llm_model(n, args[0])
        self._in_llm = True
        try:
            inner = _paragraphize(self._prose(list(n.nodelist)))
        finally:
            self._in_llm = False
        if not inner.strip():
            self._err(n, "llm environment is empty")
        attrs = ' data-ai-disclosure="ai-generated"'
        if model:
            attrs += f' data-ai-model="{model}"'
        return f"<div{attrs}>\n{inner}\n</div>"

    def _url_text(self, group, n) -> str:
        """URL/path text from a braced group: chars, specials (~), and
        escaped characters (\\% \\# etc., hyperref's documented URL form)."""
        parts = []
        for c in group.nodelist:
            if isinstance(c, LatexCharsNode):
                parts.append(c.chars)
            elif isinstance(c, LatexSpecialsNode):
                parts.append(c.specials_chars)
            elif isinstance(c, LatexMacroNode) and c.macroname in _ESCAPED_CHAR_MACROS | {"$"}:
                parts.append(c.macroname)
            elif isinstance(c, LatexGroupNode):
                parts.append(self._url_text(c, n))
            elif isinstance(c, LatexCommentNode):
                self._err(n, "escape % as \\% inside URLs/paths")
            else:
                self._err(n, "URLs/paths must be plain text (escape specials with \\)")
        return "".join(parts).strip()

    def _scan_metadata(self, nodes, metadata: Dict[str, Any]):
        for n in nodes:
            if isinstance(n, LatexMacroNode) and n.macroname in _METADATA_MACROS:
                metadata[n.macroname] = self._chars_arg(n)
            elif isinstance(n, LatexMacroNode) and n.macroname == "source":
                metadata.setdefault("sources", []).append(self._parse_source(n))

    def _parse_source(self, n) -> Dict[str, str]:
        """Parse \\source{key=value, key={braced value}, ...} into a dict.

        Mirrors the sources.yaml entry schema; braced values may contain
        commas, bare values may not.
        """
        args = n.nodeargd.argnlist if n.nodeargd else []
        group = args[-1] if args else None
        if group is None:
            self._err(n, "\\source requires an argument")
        parts: List[str] = []
        groups: List[Any] = []
        for c in group.nodelist:
            if isinstance(c, LatexCharsNode):
                parts.append(c.chars)
            elif isinstance(c, LatexGroupNode):
                parts.append(f"\x00{len(groups)}\x00")
                groups.append(c)
            elif isinstance(c, LatexCommentNode):
                parts.append(c.comment_post_space)
            else:
                self._err(c, "\\source values must be plain text or {braced text}")
        entry: Dict[str, str] = {}
        for piece in "".join(parts).split(","):
            piece = piece.strip()
            if not piece:
                continue
            if "=" not in piece:
                self._err(n, f"\\source expects key=value pairs, got '{piece}'")
            key, value = piece.split("=", 1)
            key, value = key.strip(), value.strip()
            placeholder = re.fullmatch(r"\x00(\d+)\x00", value)
            if placeholder:
                value = self._prose(groups[int(placeholder.group(1))].nodelist).strip()
            if not key or not value:
                self._err(n, "\\source keys and values must be non-empty")
            entry[key] = value
        if not entry:
            self._err(n, "\\source requires at least one key=value pair")
        return entry

    # --- item assembly (block environments extended in Task 3) ---

    def _build_items(self, nodes) -> list:
        items: list = []
        prose_buf: List[str] = []
        anchor: Optional[MathBlock] = None
        proof_target: Optional[MathBlock] = None
        # (title, id) of a just-emitted heading a following \\label may name
        heading: Optional[Tuple[str, str]] = None

        def flush_prose():
            if prose_buf:
                html_str = _paragraphize("".join(prose_buf))
                prose_buf.clear()
                if html_str:
                    items.append(html_str)

        def flush_anchor():
            nonlocal anchor, proof_target
            if anchor is not None:
                items.append(anchor)
            anchor = None
            proof_target = None

        for n in nodes:
            if isinstance(n, LatexEnvironmentNode) and n.environmentname in _BLOCK_ENV_NAMES:
                flush_prose()
                blk = self._parse_block_env(n)
                name = n.environmentname
                if name in _THEOREM_LIKE or name == "exercise":
                    flush_anchor()
                    anchor = blk
                    proof_target = blk
                elif name in ("definition", "axiom", "explanation", "result",
                              "intent", "background", "hypothesis", "conclusion",
                              "variant", "claim"):
                    flush_anchor()
                    items.append(blk)
                elif name == "corollary":
                    if anchor is not None:
                        blk.parent = anchor
                        anchor.children.append(blk)
                    else:
                        anchor = blk
                    proof_target = blk
                elif name == "proof":
                    if proof_target is None:
                        self._err(n, "proof has no preceding theorem-like statement")
                    blk.parent = proof_target
                    proof_target.children.append(blk)
                elif name == "solution":
                    if anchor is None or anchor.block_type != MathBlockType.EXERCISE:
                        self._err(n, "solution has no preceding exercise")
                    blk.parent = anchor
                    anchor.children.append(blk)
                else:  # _ATTACHABLE_NOTES
                    if anchor is not None:
                        blk.parent = anchor
                        anchor.children.append(blk)
                    else:
                        items.append(blk)
            elif isinstance(n, LatexMacroNode) and n.macroname == "detach":
                flush_anchor()
            elif isinstance(n, LatexMacroNode) and n.macroname == "source":
                continue
            elif isinstance(n, LatexMacroNode) and n.macroname in _SECTION_LEVELS:
                flush_anchor()
                prose_buf.append(self._macro(n))
                heading = self._last_heading
                continue
            elif (isinstance(n, LatexMacroNode) and n.macroname == "label"
                  and heading is not None):
                self._add_section_label(n, *heading)
                heading = None
                continue
            elif isinstance(n, LatexCharsNode) and not n.chars.strip():
                if anchor is None:
                    prose_buf.append(re.sub(r"\n[ \t]+", "\n", n.chars))
                continue
            elif isinstance(n, LatexCommentNode):
                continue
            else:
                flush_anchor()
                prose_buf.append(self._prose([n]))
            heading = None
        flush_anchor()
        flush_prose()
        return items

    def _extract_env_metadata(self, body, env_node, extracted, notations):
        """Pull \\notation/\\label/\\synonyms/\\tags out of a block env's
        direct children, descending into llm marker environments so the
        marker is transparent to block metadata."""
        i = 0
        while i < len(body):
            child = body[i]
            if isinstance(child, LatexMacroNode) and child.macroname == "notation":
                notations.append(self._parse_notation(child))
                del body[i]
                continue
            if isinstance(child, LatexMacroNode) and child.macroname in (
                    "label", "synonyms", "tags"):
                name = child.macroname
                if name in extracted:
                    self._err(child,
                              f"multiple \\{name} commands in one environment")
                if (name == "synonyms"
                        and env_node.environmentname != "definition"):
                    self._err(child, "\\synonyms is only supported on "
                                     "definition environments")
                value = self._chars_arg(child)
                if name == "label" and not _LABEL_RE.match(value):
                    self._err(child, f"invalid block label '{value}'")
                extracted[name] = value
                del body[i]
                continue
            if (isinstance(child, LatexEnvironmentNode)
                    and child.environmentname == "llm"):
                child.nodelist = self._extract_env_metadata(
                    list(child.nodelist), env_node, extracted, notations)
                i += 1
                continue
            i += 1
        return body

    def _parse_block_env(self, n) -> MathBlock:
        outer_sink = self._term_sink
        self._term_sink = None  # \term may not appear in a block title
        try:
            return self._parse_block_env_inner(n)
        finally:
            self._term_sink = outer_sink

    def _parse_block_env_inner(self, n) -> MathBlock:
        title = None
        args = n.nodeargd.argnlist if n.nodeargd else []
        if args and args[0] is not None:
            title = body_text(self._prose(args[0].nodelist))
        extracted: Dict[str, str] = {}
        notations: List[Tuple[str, str]] = []
        body = self._extract_env_metadata(list(n.nodelist), n, extracted,
                                          notations)
        terms: List[DefinedTerm] = []
        self._term_sink = terms
        seen_notation_names = set()
        for notation_name, _ in notations:
            if notation_name in seen_notation_names:
                self._err(n, f"\\{notation_name} declared more than once in this block")
            seen_notation_names.add(notation_name)

        children: List[MathBlock] = []
        pieces: List[str] = []
        buffer: List[Any] = []

        def flush_buffer():
            if buffer:
                pieces.append(self._prose(buffer))
                buffer.clear()

        for child in body:
            if isinstance(child, LatexEnvironmentNode) and child.environmentname in _BLOCK_ENV_NAMES:
                flush_buffer()
                pieces.append(_island(f"\x02{len(children)}\x02"))
                children.append(self._parse_block_env(child))
            else:
                buffer.append(child)
        flush_buffer()

        body_html = _paragraphize("".join(pieces))
        metadata = {k: v for k, v in extracted.items()}
        blk = MathBlock(
            block_type=MathBlockType(n.environmentname),
            content=body_text(CHILD_MARKER_RE.sub(" ", body_html)),
            title=title,
            label=extracted.get("label"),
            metadata=metadata,
        )
        blk.body_html = body_html
        blk.children = children
        blk.notations = notations
        blk.terms = terms
        for c in children:
            c.parent = blk
        return blk

    def _parse_notation(self, n) -> Tuple[str, str]:
        """\\notation{\\name}{expansion}: name from a single macro node,
        expansion verbatim. Must agree with the notation pre-scan — a
        mismatch means notation.scan_file's regex and this parse have
        drifted."""
        name_group, exp_group = n.nodeargd.argnlist
        inner = [c for c in name_group.nodelist
                 if not (isinstance(c, LatexCharsNode) and not c.chars.strip())]
        if len(inner) != 1 or not isinstance(inner[0], LatexMacroNode):
            self._err(n, "\\notation's first argument must be a single macro like {\\integers}")
        name = inner[0].macroname
        expansion = exp_group.latex_verbatim().strip()
        if expansion.startswith("{") and expansion.endswith("}"):
            expansion = expansion[1:-1].strip()
        reg_entry = notation.get_registry().get(name)
        if reg_entry is None or reg_entry[0] != expansion:
            # Not necessarily drift: this file may have just been edited and
            # parsed before the build's refresh point (build_index refreshes
            # after build_url_mappings has already re-parsed changed files).
            # Rescan once before declaring the scan and the parser diverged.
            notation.refresh_registry()
        registry = notation.get_registry()
        reg_entry = registry.get(name)
        if reg_entry is None or reg_entry[0] != expansion:
            self._err(
                n,
                f"\\notation{{\\{name}}} disagrees with the pre-scan registry "
                f"(scan saw {reg_entry!r}) — notation.scan_file and the "
                f"parser have drifted",
            )
        return name, expansion

    def _prose(self, nodes) -> str:
        out = []
        for n in nodes:
            if isinstance(n, LatexCharsNode):
                out.append(_esc(re.sub(r"\n[ \t]+", "\n", n.chars)))
            elif isinstance(n, LatexCommentNode):
                out.append(re.sub(r"\n[ \t]+", "\n", n.comment_post_space))
            elif isinstance(n, LatexGroupNode):
                out.append(self._prose(n.nodelist))
            elif isinstance(n, LatexMacroNode):
                out.append(self._macro(n))
            elif isinstance(n, LatexMathNode):
                out.append(self._math(n))
            elif isinstance(n, LatexSpecialsNode):
                out.append(" " if n.specials_chars == "~" else n.specials_chars)
            elif isinstance(n, LatexEnvironmentNode):
                out.append(self._environment(n))
            else:
                self._err(n, f"unsupported LaTeX construct ({type(n).__name__})")
        return "".join(out)

    def _macro(self, n) -> str:
        name = n.macroname
        if name == "llm":
            if self._in_llm:
                self._err(n, "\\llm may not nest inside llm-marked prose")
            args = n.nodeargd.argnlist if n.nodeargd else []
            group = args[-1] if args else None
            if group is None or not hasattr(group, "nodelist"):
                self._err(n, "\\llm requires a braced argument")
            model = None
            if len(args) >= 2 and args[0] is not None:
                model = self._llm_model(n, args[0])
            self._in_llm = True
            try:
                inner = self._prose(group.nodelist)
            finally:
                self._in_llm = False
            stripped = inner.strip()
            if not stripped:
                self._err(n, "\\llm argument is empty")
            attrs = ' data-ai-disclosure="ai-generated"'
            if model:
                attrs += f' data-ai-model="{model}"'
            lead = inner[: len(inner) - len(inner.lstrip())]
            trail = inner[len(inner.rstrip()):]
            return f"{lead}<span{attrs}>{stripped}</span>{trail}"
        if name in _STYLE_MACROS:
            args = n.nodeargd.argnlist if n.nodeargd else []
            group = args[-1] if args else None
            if group is None:
                self._err(n, f"\\{name} requires an argument")
            tag = _STYLE_MACROS[name]
            inner = self._prose(group.nodelist)
            stripped = inner.strip()
            if not stripped:
                self._err(n, f"\\{name} argument is empty")
            # edge whitespace moves outside the tag (mirrors markdown's
            # intra-word emphasis rule); renders identically
            lead = inner[: len(inner) - len(inner.lstrip())]
            trail = inner[len(inner.rstrip()):]
            return f"{lead}<{tag}>{stripped}</{tag}>{trail}"
        if name == "term":
            return self._term(n)
        if name in _SECTION_LEVELS:
            if self._in_llm:
                self._err(n, "sectioning commands may not appear inside "
                             "llm-marked prose")
            lvl = _SECTION_LEVELS[name]
            arg = n.nodeargd.argnlist[-1]
            if not isinstance(arg, LatexGroupNode):
                self._err(n, f"\\{name} requires a braced title: \\{name}{{Title}}")
            title = self._prose(arg.nodelist).strip()
            self._last_heading = (title, _heading_id(title))
            return _island(f'<h{lvl} id="{_heading_id(title)}">{title}</h{lvl}>')
        if name in ("dots", "ldots"):
            return "..."
        if name == "textasciitilde":
            return "~"
        if name == "textasciicircum":
            return "^"
        if name == "$":
            # A bare $ in DOM text would pair with another under MathJax's
            # delimiter scan; emit the HTML entity instead
            return "&#36;"
        if name in _ESCAPED_CHAR_MACROS:
            return _esc(name)
        if name == "href":
            url_group, text_group = n.nodeargd.argnlist[-2], n.nodeargd.argnlist[-1]
            url = self._url_text(url_group, n)
            if not url:
                self._err(n, "\\href requires a plain-text URL")
            return f'<a href="{html_lib.escape(url, quote=True)}">{self._prose(text_group.nodelist).strip()}</a>'
        if name == "includegraphics":
            opt, mand = n.nodeargd.argnlist
            path = self._url_text(mand, n)
            if not path:
                self._err(n, "\\includegraphics requires a path")
            options: Dict[str, str] = {}
            if opt is not None:
                groups = [c for c in opt.nodelist if isinstance(c, LatexGroupNode)]
                flat = "".join(
                    c.chars if isinstance(c, LatexCharsNode) else "\x00"
                    for c in opt.nodelist
                )
                group_index = 0
                for piece in flat.split(","):
                    piece = piece.strip()
                    if not piece:
                        continue
                    if "=" not in piece:
                        self._err(n, "\\includegraphics options must be key=value pairs")
                    key, value = piece.split("=", 1)
                    key, value = key.strip(), value.strip()
                    if value == "\x00":
                        value = self._prose(groups[group_index].nodelist).strip()
                        group_index += 1
                    if key not in ("alt", "title", "width", "height"):
                        self._err(n, f"\\includegraphics option '{key}' has no meaning on the site (alt, title, width, height)")
                    options[key] = value
            src = self._fix_image_path(path)
            attrs = [f'src="{html_lib.escape(src, quote=True)}"',
                     f'alt="{html_lib.escape(options.get("alt", ""), quote=True)}"']
            if "title" in options:
                attrs.append(f'title="{html_lib.escape(options["title"], quote=True)}"')
            for key in ("width", "height"):
                if key in options:
                    value = options[key]
                    if value.endswith("px"):
                        value = value[:-2]
                    attrs.append(f'{key}="{html_lib.escape(value, quote=True)}"')
            return f'<img {" ".join(attrs)}>'
        if name in ("dref", "@"):
            return self._dref(n)
        if name == "pagelink":
            return self._pagelink(n)
        if name == "dembed":
            return self._dembed(n)
        if name == "includedemo":
            return self._includedemo(n)
        if name in _METADATA_MACROS or name in _IGNORED_MACROS or name == "detach":
            return ""
        if name == "label":
            self._err(n, "\\label is only supported at the top of a block environment "
                         "or directly after a sectioning command")
        if name in ("synonyms", "tags", "notation"):
            self._err(n, f"\\{name} is only supported at the top of a block environment")
        if name == "source":
            self._err(n, "\\source is only supported at page level, outside block environments")
        self._err(n, f"unsupported command \\{name} — extend the dialect in latex_processor.py if needed")

    def _term(self, n) -> str:
        """\\term[syn, syn]{text}: a term the enclosing block (any type)
        defines. Renders like \\textbf, with the term's label as the id so
        references to it land on the word itself, followed by any synonyms
        as "(also: syn, syn)"."""
        if self._term_sink is None:
            self._err(n, "\\term is only supported inside the body of a "
                         "block environment")
        opt, mand = n.nodeargd.argnlist
        inner = self._prose(mand.nodelist)
        stripped = inner.strip()
        if not stripped:
            self._err(n, "\\term argument is empty")
        if "<a " in stripped or _ISLAND in stripped:
            self._err(n, "\\term text may not contain links or block-level content")
        title = body_text(stripped)
        label = MathBlock.normalize_label_from_title(title)
        if not label:
            self._err(n, f"\\term{{{title}}} yields an empty label")
        synonyms: List[Tuple[str, str]] = []
        if opt is not None:
            if any(not isinstance(c, (LatexCharsNode, LatexCommentNode, LatexSpecialsNode))
                   for c in opt.nodelist):
                self._err(n, "\\term synonyms must be plain text like "
                             "[point estimate, estimated value]")
            raw = "".join(c.chars if isinstance(c, LatexCharsNode) else
                          c.specials_chars if isinstance(c, LatexSpecialsNode) else ""
                          for c in opt.nodelist)
            for syn in raw.split(","):
                syn = syn.strip().strip('"')
                if syn:
                    synonyms.append((syn, MathBlock.normalize_label_from_title(syn)))
        if any(t.label == label for t in self._term_sink):
            self._err(n, f"\\term{{{title}}} appears more than once in this definition")
        self._term_sink.append(DefinedTerm(
            title=title, label=label, synonyms=synonyms,
            line=self.source[: n.pos].count("\n") + 1))
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        also = ""
        if synonyms:
            names = ", ".join(html_lib.escape(syn) for syn, _ in synonyms)
            also = f' <span class="term-synonyms">(also: {names})</span>'
        return (f'{lead}<strong class="defined-term" id="{label}">'
                f'{stripped}</strong>{also}{trail}')

    def _fix_image_path(self, path: str) -> str:
        if re.match(r"^(https?:|data:|/)", path):
            return path
        from .config import get_config
        cfg = get_config()
        directory = os.path.dirname(self.filepath)
        root = cfg.content_dir.rstrip("/")
        if directory == root:
            directory = ""
        elif directory.startswith(root + "/"):
            directory = directory[len(root) + 1:]
        return f"{cfg.url_prefix}/{directory}/{path}".replace("//", "/")

    def _check_ref_text(self, n, text: str) -> None:
        """Optional-text arguments to \\dref/\\pagelink render through _prose,
        which can emit <a ...> (nested \\href/\\dref/\\pagelink) or an
        \\x01-wrapped block-level island. Both silently corrupt the
        resolver's non-greedy regex pairing over the emitted placeholders,
        so reject them here instead."""
        if "<a " in text or _ISLAND in text:
            self._err(n, f"\\{n.macroname} text may not contain links or block-level content")

    def _dref(self, n) -> str:
        opt, mand = n.nodeargd.argnlist
        label = "".join(c.chars for c in mand.nodelist if isinstance(c, LatexCharsNode)).strip()
        if not label:
            self._err(n, f"\\{n.macroname} requires a non-empty label")
        text = self._prose(opt.nodelist).strip() if opt is not None else ""
        self._check_ref_text(n, text)
        return f'<a data-dref="{html_lib.escape(label, quote=True)}">{text}</a>'

    def _add_section_label(self, n, title: str, heading_id: str) -> None:
        label = self._chars_arg(n).strip()
        if not label:
            self._err(n, "\\label requires a non-empty label")
        key = MathBlock.normalize_label_from_title(label)
        for other in self._sections:
            if MathBlock.normalize_label_from_title(other.label) == key:
                self._err(n, f"section label '{label}' is already used on line {other.line}")
        self._sections.append(SectionLabel(
            label=label, title=title, heading_id=heading_id,
            line=self.source[: n.pos].count("\n") + 1))

    def _pagelink(self, n) -> str:
        opt, mand = n.nodeargd.argnlist
        slug = "".join(c.chars for c in mand.nodelist if isinstance(c, LatexCharsNode)).strip()
        if not slug:
            self._err(n, "\\pagelink requires a non-empty slug")
        text = self._prose(opt.nodelist).strip() if opt is not None else ""
        self._check_ref_text(n, text)
        return f'<a data-pagelink="{html_lib.escape(slug, quote=True)}">{text}</a>'

    def _dembed(self, n) -> str:
        label = self._chars_arg(n)
        return _island(f'<div data-dembed="{html_lib.escape(label, quote=True)}"></div>')

    def _includedemo(self, n) -> str:
        demo = self._chars_arg(n)
        demo_id = f"demo-{demo}-{self._demo_counter}"
        self._demo_counter += 1
        return _island(
            f'<div class="demo-component" data-demo="{demo}" id="{demo_id}"></div>'
        )

    def _math(self, n) -> str:
        verbatim = n.latex_verbatim()
        open_d, close_d = n.delimiters
        inner = verbatim[len(open_d): len(verbatim) - len(close_d)].strip()
        try:
            return render_math(inner, n.displaytype == "display")
        except MathConversionError as e:
            self._err(n, f"math does not convert to MathML: {e}")

    def _display_math_env_html(self, n) -> str:
        """align*, gather*, ...: the environment renders whole through the
        math seam, except the argument of each \\intertext / \\shortintertext,
        which is dialect prose (references, emphasis, inline math, ...). That
        prose is parsed in text mode at its real source position (so errors
        keep their line) and rendered by _prose; the worker gets a plain-text
        placeholder in its place and the HTML is spliced into the prose block
        it emits (an HTML span inside mtext, so links and nested math are
        legal there)."""
        start, end = n.pos, n.pos + n.len
        pieces: List[str] = []
        fragments: List[str] = []
        cursor = start
        for m in _INTERTEXT_RE.finditer(self.source, start, end):
            if m.start() < cursor:  # inside a previous argument
                continue
            arg_start = m.end()
            walker = LatexWalker(self.source, latex_context=_CONTEXT, tolerant_parsing=False)
            try:
                nodes, pos, length = walker.get_latex_nodes(
                    pos=arg_start, stop_upon_closing_brace="}")
            except latexwalker.LatexWalkerParseError as e:
                raise LatexDialectError(f"{self.filepath}: {e}") from e
            closing = pos + length - 1  # index of the matching brace
            # newlines in the prose would let paragraph splitting cut the
            # span (TeX reads them as spaces; a blank line is tolerated the
            # way MathJax tolerated it)
            html = _nbsp_at_run_boundaries(
                re.sub(r"[ \t]*\n\s*", " ", self._prose(nodes)))
            if _ISLAND in html:
                self._err(SimpleNamespace(pos=arg_start),
                          "block-level content is not allowed in \\intertext prose")
            pieces.append(self.source[cursor:arg_start] + _INTERTEXT_PLACEHOLDER % len(fragments))
            fragments.append(html)
            cursor = closing
        pieces.append(self.source[cursor:end])
        try:
            mml = render_math("".join(pieces).strip(), True,
                              alttext=self.source[start:end].strip())
        except MathConversionError as e:
            self._err(n, f"math does not convert to MathML: {e}")
        for i, html in enumerate(fragments):
            placeholder = _INTERTEXT_PLACEHOLDER % i
            if mml.count(placeholder) > 1:
                raise LatexDialectError(
                    f"{self.filepath}: internal: intertext placeholder {placeholder} "
                    f"appears {mml.count(placeholder)} times in the MathML")
            # (zero: the \\intertext sat in a TeX comment the worker dropped)
            mml = mml.replace(placeholder, html)
        return mml

    def _environment(self, n) -> str:
        name = n.environmentname
        if name in ("itemize", "enumerate"):
            return _island(self._list_html(n, ordered=(name == "enumerate")))
        if name in ("verbatim", "lstlisting"):
            return self._code_html(n)
        if name == "tabular":
            return _island(self._tabular_html(n))
        if name in _DISPLAY_MATH_ENVS:
            return self._display_math_env_html(n)
        if name in _NUMBERED_MATH_ENVS:
            self._err(n, f"numbered {name} is unsupported (the site does not number "
                         f"equations): use {name}* and \\tag{{...}} where a number is wanted")
        if name == "llm":
            return _island(self._llm_env_html(n))
        if name in _BLOCK_ENV_NAMES:
            self._err(
                n,
                f"{name} environment nested inside a non-block construct — block "
                f"environments may nest only directly inside other block environments",
            )
        self._err(n, f"unsupported environment '{name}'")

    def _code_html(self, n) -> str:
        """verbatim / lstlisting environments become <pre><code> blocks."""
        text = n.nodeargd.verbatim_text
        lang = ""
        if n.environmentname == "lstlisting":
            options = re.match(r"^\[([^\]]*)\]", text)
            if options:
                text = text[options.end():]
                lang_opt = re.search(r"language\s*=\s*([A-Za-z0-9+#-]+)", options.group(1))
                if lang_opt:
                    lang = lang_opt.group(1).lower()
        lang_attr = f' class="language-{lang}"' if lang else ""
        code = _esc(text.strip("\n"))
        return _island(f"<pre><code{lang_attr}>{code}</code></pre>")

    def _tabular_colspec(self, n, group) -> List[str]:
        """Column alignments from a tabular's mandatory {colspec} argument.
        Only l/c/r are supported (| and whitespace ignored); anything else
        (e.g. p{2cm}) is a loud error naming the offending character."""
        text = group.latex_verbatim()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        aligns = []
        for ch in text:
            if ch in _TABULAR_ALIGN:
                aligns.append(_TABULAR_ALIGN[ch])
            elif ch == "|" or ch.isspace():
                continue
            else:
                self._err(n, f"unsupported tabular column spec character '{ch}' "
                              f"(only l, c, r, and | are supported)")
        if not aligns:
            self._err(n, "tabular column spec has no l/c/r columns")
        return aligns

    def _tabular_html(self, n) -> str:
        """tabular environment -> <table>. Rows split on the `\\\\` row
        terminator (a LatexMacroNode named '\\\\'); cells split on top-level
        `&` (a LatexSpecialsNode) — math nodes like $a & b$ are opaque at
        this level, so `&` inside math never splits a cell. The first row is
        a <thead> header only when an `\\hline` directly follows it (the
        usual LaTeX header idiom); otherwise every row is body. Other
        `\\hline` nodes are dropped (PDF-only decoration)."""
        args = n.nodeargd.argnlist if n.nodeargd else []
        group = args[-1] if args else None
        if group is None:
            self._err(n, "\\begin{tabular} requires a column-spec argument")
        aligns = self._tabular_colspec(n, group)

        def is_blank_row(nodes) -> bool:
            return all(isinstance(c, LatexCharsNode) and not c.chars.strip()
                       for c in nodes)

        rows: List[List[Any]] = [[]]
        has_header = False
        for child in n.nodelist:
            if isinstance(child, LatexMacroNode) and child.macroname == "hline":
                if len(rows) == 2 and is_blank_row(rows[1]):
                    has_header = True
                continue
            if isinstance(child, LatexMacroNode) and child.macroname == "\\":
                rows.append([])
            else:
                rows[-1].append(child)

        while rows and is_blank_row(rows[-1]):
            rows.pop()

        def render_row(nodes, tag: str) -> str:
            cells: List[List[Any]] = [[]]
            for c in nodes:
                if isinstance(c, LatexSpecialsNode) and c.specials_chars == "&":
                    cells.append([])
                else:
                    cells[-1].append(c)
            if len(cells) > len(aligns):
                self._err(n, f"tabular row has {len(cells)} cells, more than "
                              f"the {len(aligns)}-column spec")
            tds = []
            for i, align in enumerate(aligns):
                text = _collapse_islands(self._prose(cells[i])) if i < len(cells) else ""
                tds.append(f'<{tag} style="text-align: {align};">{text}</{tag}>')
            return "<tr>\n" + "\n".join(tds) + "\n</tr>"

        out = ["<table>"]
        if has_header:
            out.append("<thead>")
            out.append(render_row(rows[0], "th"))
            out.append("</thead>")
        out.append("<tbody>")
        for row in rows[1:] if has_header else rows:
            out.append(render_row(row, "td"))
        out.append("</tbody>")
        out.append("</table>")
        return "\n".join(out)

    def _list_label_template(self, n) -> Optional[Tuple[str, str, str]]:
        """enumitem's `[label=(\\alph*)]` on an enumerate -> (prefix,
        counter, suffix), or None without options. The label must hold
        exactly one counter (\\alph* \\Alph* \\arabic* \\roman* \\Roman*)
        amid plain text; any other option is a loud error."""
        args = n.nodeargd.argnlist if n.nodeargd else []
        opt = args[0] if args else None
        if opt is None:
            return None
        raw = opt.latex_verbatim()[1:-1].strip()
        m = re.fullmatch(r"label\s*=\s*(.*)", raw, re.S)
        if not m:
            self._err(n, "enumerate options must be label=..., e.g. "
                         "\\begin{enumerate}[label=(\\alph*)]")
        label = m.group(1).strip()
        if label.startswith("{") and label.endswith("}"):
            label = label[1:-1]
        counters = list(re.finditer(r"\\(alph|Alph|arabic|roman|Roman)\*", label))
        prefix = label[: counters[0].start()] if len(counters) == 1 else ""
        suffix = label[counters[0].end():] if len(counters) == 1 else ""
        if len(counters) != 1 or any(c in prefix + suffix for c in "\\{}$"):
            self._err(n, "enumerate label must be plain text around exactly one "
                         "counter: \\alph*, \\Alph*, \\arabic*, \\roman*, or \\Roman*")
        return prefix, counters[0].group(1), suffix

    def _list_html(self, n, ordered: bool) -> str:
        """Raw (un-islanded) <ul>/<ol> HTML. Callers own island-wrapping: the
        top-level call in _environment wraps once; recursive sublist calls
        here embed the raw result directly in the parent <li> so a nested
        list never contributes extra \\x01 sentinels to the prose stream.

        <li> elements are newline-joined (matching the old markdown
        renderer's list output) rather than packed edge-to-edge: with no
        separating whitespace between adjacent tags, a word ending one item
        and a word starting the next collapse into a single glued token in
        any plain-text extraction of the page (screen readers, textContent,
        this site's own semantic-diff harness)."""
        items: List[list] = []
        for child in n.nodelist:
            if isinstance(child, LatexMacroNode) and child.macroname == "item":
                items.append([])
            elif isinstance(child, LatexCommentNode):
                continue
            elif not items:
                if isinstance(child, LatexCharsNode) and not child.chars.strip():
                    continue
                self._err(child, "list content before the first \\item")
            else:
                items[-1].append(child)
        tag = "ol" if ordered else "ul"
        template = self._list_label_template(n) if ordered else None
        lis = []
        for number, item in enumerate(items, 1):
            sublists = [c for c in item if isinstance(c, LatexEnvironmentNode)
                        and c.environmentname in ("itemize", "enumerate")]
            sub_ids = {id(s) for s in sublists}
            text_nodes = [c for c in item if id(c) not in sub_ids]
            inner = _collapse_islands(self._prose(text_nodes))
            for sub in sublists:
                inner += "\n" + self._list_html(sub, sub.environmentname == "enumerate")
            if template:
                prefix, counter, suffix = template
                label = html_lib.escape(prefix + _list_counter(number, counter) + suffix)
                inner = f'<span class="list-label">{label}</span> {inner}'
            lis.append(f"<li>{inner}</li>")
        open_tag = f'<{tag} class="labeled-list">' if template else f'<{tag}>'
        return open_tag + '\n' + "\n".join(lis) + f'\n</{tag}>'
