"""Tests for mathnotes/latex_processor.py (LaTeX content dialect).

Standalone assert script (repo convention; pytest is not installed in the
builder container). Run:

    docker exec -i mathnotes-static-builder python3 - < test/test_latex_processor.py

Covers the prose-only emitter (Task 2) and block-environment parsing
(Task 3).
"""

import os
import sys
import traceback

from latexblocks.latex_processor import parse_latex_file, render_math, LatexDialectError  # noqa: E402
from latexblocks.structured_math import PageDoc, MathBlock, MathBlockType  # noqa: E402

DOC = "\\title{T}\n\\begin{document}\n%s\n\\end{document}"


def page(body):
    return parse_latex_file(DOC % body, filepath="content/test/page.tex")[1]


def prose(body):
    """Whole-page HTML when the page is prose-only."""
    doc = page(body)
    assert all(isinstance(it, str) for it in doc.items), doc.items
    return "\n".join(doc.items)


def meta(source):
    return parse_latex_file(source, filepath="content/test/page.tex")[0]


def expect_error(body, fragment):
    try:
        page(body)
        assert False, f"expected LatexDialectError mentioning {fragment!r}"
    except LatexDialectError as e:
        assert fragment in str(e), f"{e!r} does not mention {fragment!r}"


def test_metadata():
    m = meta("\\title{Compact Sets}\n\\description{Intro.}\n\\begin{document}x\\end{document}")
    assert m["title"] == "Compact Sets" and m["description"] == "Intro." and m["layout"] == "page"


def test_source_metadata():
    m = meta("\\title{T}\n\\source{title={A Book}, author={A. B.}, type=book}\n"
             "\\begin{document}x\\end{document}")
    assert m["sources"] == [{"title": "A Book", "author": "A. B.", "type": "book"}]


def test_paragraphs():
    assert prose("One.\n\nTwo.") == "<p>One.</p>\n<p>Two.</p>"


def test_inline_styles():
    h = prose("An \\emph{open} and \\textbf{closed} \\texttt{set}.")
    assert h == "<p>An <em>open</em> and <strong>closed</strong> <code>set</code>.</p>"


def test_escapes_and_specials():
    h = prose("50\\% of A \\& B, x \\_ y, a~b, \\dots, 5 \\$")
    assert "50% of A &amp; B" in h and "x _ y" in h and "a b" in h
    assert "..." in h and "5 &#36;" in h


def test_html_escaping_in_prose():
    assert prose("a < b > c") == "<p>a &lt; b &gt; c</p>"


def test_math_seam():
    m = render_math("x<y", False)
    assert m.startswith("<math") and 'alttext="x&lt;y"' in m
    d = render_math("\\int f", True)
    assert 'display="block"' in d and 'alttext="\\int f"' in d
    h = prose("Inline $a<b$ and display $$c \\to d$$ done.")
    assert 'alttext="a&lt;b"' in h and 'alttext="c \\to d"' in h
    assert 'display="block"' in h


def test_bal_eal_shorthand():
    h = prose("Before\n\\bal\na &= b \\\\\n&= c\n\\eal\nafter.")
    ref = prose("Before\n\\[\\begin{aligned}\na &= b \\\\\n&= c\n"
                "\\end{aligned}\\]\nafter.")
    assert h == ref, (h, ref)
    # \balance etc. must not be mistaken for \bal
    expect_error("\\balance", "balance")


def test_preexpansion_macro_parsing():
    from latexblocks.latex_processor import _parse_preexpansion_macros
    sty = ("junk before\n"
           "% BEGIN PRE-EXPANSION MACROS\n"
           "\\def\\bal{\\[\\begin{aligned}}\n"
           "\\def\\eal{\\end{aligned}\\]}\n"
           "% END PRE-EXPANSION MACROS\n"
           "\\def\\outside{ignored}\n")
    m = _parse_preexpansion_macros(sty)
    assert m == {"bal": "\\[\\begin{aligned}", "eal": "\\end{aligned}\\]"}, m
    # missing markers is a loud error, not a silent no-op
    try:
        _parse_preexpansion_macros("\\def\\bal{x}")
        assert False, "expected ValueError for missing markers"
    except ValueError:
        pass
    # multi-line bodies would break source-line mapping in errors
    try:
        _parse_preexpansion_macros("% BEGIN PRE-EXPANSION MACROS\n"
                                   "\\def\\x{a\nb}\n"
                                   "% END PRE-EXPANSION MACROS\n")
        assert False, "expected ValueError for multi-line body"
    except ValueError:
        pass


def test_preexpansion_from_real_sty():
    # latex/mathnotes.sty is the single source of truth shared with pdflatex
    from latexblocks.latex_processor import _load_preexpansion_macros
    m = _load_preexpansion_macros()
    assert m["bal"] == "\\[\\begin{aligned}" and m["eal"] == "\\end{aligned}\\]", m


def test_preexpansion_expansion_rules():
    from latexblocks.latex_processor import _expand_preexpansion
    macros = {"bx": "\\begin{xx}", "b": "B"}
    # longest name wins; \bxy matches neither (letter follows); bodies with
    # backslashes must not be re-escaped by the substitution
    s = _expand_preexpansion("\\bx \\bxy \\b{}", macros)
    assert s == "\\begin{xx} \\bxy B{}", s


def test_sections():
    h = prose("\\section{Big Idea}\nText.\n\\subsection{Small $x$ Idea}")
    assert '<h1 id="big-idea">Big Idea</h1>' in h
    assert '<h2 id="small-x-idea">' in h and 'alttext="x"' in h
    assert "<p>Text.</p>" in h


def test_lists():
    h = prose("\\begin{itemize}\n\\item one\n\\item two\n"
              "\\begin{enumerate}\n\\item a\n\\end{enumerate}\n\\end{itemize}")
    # <li> elements are newline-separated (not packed edge-to-edge): with no
    # whitespace between adjacent tags, plain-text extraction of the page
    # (screen readers, textContent) glues the last word of one item to the
    # first word of the next.
    assert h == "<ul>\n<li>one</li>\n<li>two\n<ol>\n<li>a</li>\n</ol></li>\n</ul>"


def test_list_item_verbatim_preserves_newlines():
    h = prose("\\begin{itemize}\n\\item text\n"
              "\\begin{verbatim}\nline1\nline2\n\\end{verbatim}\n\\end{itemize}")
    assert "<pre><code>line1\nline2</code></pre>" in h
    li_start, li_end = h.index("<li>"), h.rindex("</li>")
    assert "<pre><code>line1\nline2</code></pre>" in h[li_start:li_end]
    # no <p> ever wraps a block element
    assert "<p><ul" not in h and "<p><ol" not in h and "<p><pre" not in h


def test_code_blocks():
    h = prose("\\begin{lstlisting}[language=Python]\nx = 1 < 2\n\\end{lstlisting}")
    assert '<pre><code class="language-python">x = 1 &lt; 2</code></pre>' in h
    h2 = prose("\\begin{verbatim}\nplain & <raw>\n\\end{verbatim}")
    assert "<pre><code>plain &amp; &lt;raw&gt;</code></pre>" in h2


def test_html_comment_line_now_visible_in_prose():
    # The markdown-era whole-line-<!-- -->-is-invisible shim is gone: HTML
    # comments have no special meaning in the dialect, so a standalone
    # `<!-- ... -->` line is just literal (escaped) prose text now. Authors
    # should use LaTeX's native `%` comment instead.
    h = prose("One.\n\n<!-- TODO: fix this -->\n\nTwo.")
    assert h == "<p>One.</p>\n<p>&lt;!-- TODO: fix this --&gt;</p>\n<p>Two.</p>"


def test_html_comment_line_preserved_in_verbatim():
    # Regression: verbatim/lstlisting content was never touched by the
    # (now-removed) comment shim — it's byte-for-byte preserved either way.
    h = prose("\\begin{verbatim}\nline1\n<!-- this is html comment example -->\nline2\n\\end{verbatim}")
    assert ("<pre><code>line1\n&lt;!-- this is html comment example --&gt;\nline2</code></pre>"
            in h)


def test_href_and_images():
    h = prose("See \\href{https://example.com/a\\%20b}{the \\emph{site}}.")
    assert '<a href="https://example.com/a%20b">the <em>site</em></a>' in h
    h2 = prose("\\includegraphics[alt={A plot}]{plot.png}")
    assert '<img src="/mathnotes/test/plot.png" alt="A plot">' in h2
    h3 = prose("\\includegraphics[alt={A}, width=300px]{p.png}")
    assert '<img src="/mathnotes/test/p.png" alt="A" width="300">' in h3
    h4 = prose("\\includegraphics{/static/img.png}")
    assert '<img src="/static/img.png" alt="">' in h4


def test_placeholders():
    h = prose("Every \\dref{metric-space} has \\dref[a \\emph{nice}]{prop} form.")
    assert '<a data-dref="metric-space"></a>' in h
    assert '<a data-dref="prop">a <em>nice</em></a>' in h
    h2 = prose("See \\pagelink{compact-sets} and \\pagelink[this page]{other}.")
    assert '<a data-pagelink="compact-sets"></a>' in h2
    assert '<a data-pagelink="other">this page</a>' in h2
    h3 = prose("Intro.\n\n\\dembed{sequence}\n\nAfter.")
    assert '<div data-dembed="sequence"></div>' in h3
    assert "<p><div" not in h3  # dembed is block-level, never wrapped in <p>


def test_demo():
    h = prose("\\includedemo{pendulum}\n\nAnd \\includedemo{pendulum} again? No: new id.")
    assert '<div class="demo-component" data-demo="pendulum" id="demo-pendulum-0"></div>' in h
    assert 'id="demo-pendulum-1"' in h


def test_unsupported_still_loud():
    expect_error("\\badmacro{x}", "unsupported command")
    expect_error("\\begin{array}{c} x \\end{array}", "unsupported environment")


def test_dref_text_rejects_nested_link():
    expect_error("\\dref[see \\href{https://x.com}{this}]{lbl}",
                 "may not contain links or block-level content")


def test_dref_text_rejects_nested_dref():
    expect_error("\\dref[see \\dref{other}]{lbl}",
                 "may not contain links or block-level content")


def test_pagelink_text_rejects_nested_link():
    expect_error("\\pagelink[see \\href{https://x.com}{this}]{other-page}",
                 "may not contain links or block-level content")


def test_dref_text_plain_styling_still_fine():
    h = prose("\\dref[a \\emph{nice}]{prop}")
    assert '<a data-dref="prop">a <em>nice</em></a>' in h


def test_at_shorthand_is_dref():
    h = prose("See \\@{metric-space} and \\@[the spaces]{compact-set}.")
    assert '<a data-dref="metric-space"></a>' in h
    assert '<a data-dref="compact-set">the spaces</a>' in h


def test_at_shorthand_requires_label():
    expect_error("\\@{}", "requires a non-empty label")


def test_tabular_basic():
    h = prose("\\begin{tabular}{lr}\nA & B \\\\\n\\hline\nx & y \\\\\n\\end{tabular}")
    assert h == (
        "<table>\n"
        "<thead>\n"
        "<tr>\n"
        '<th style="text-align: left;">A</th>\n'
        '<th style="text-align: right;">B</th>\n'
        "</tr>\n"
        "</thead>\n"
        "<tbody>\n"
        "<tr>\n"
        '<td style="text-align: left;">x</td>\n'
        '<td style="text-align: right;">y</td>\n'
        "</tr>\n"
        "</tbody>\n"
        "</table>"
    )


def test_tabular_math_ampersand_not_split():
    # & inside $...$ is part of the opaque math node at the AST level (the
    # walker consumes the whole $...$ span before the tabular-row splitter
    # ever sees it), so a matrix cell must stay one cell, not two.
    h = prose("\\begin{tabular}{lc}\nSym & Val \\\\\n\\hline\n$H(X|Y)$ & "
              "$\\begin{pmatrix} a & b \\end{pmatrix}$ \\\\\n"
              "$I(X;Y)$ & $\\begin{pmatrix} c & d \\end{pmatrix}$ \\\\\n\\end{tabular}")
    assert 'alttext="H(X|Y)"' in h
    # header row renders as <th>, not <td>; two data rows x two columns = 4
    assert h.count("<td") == 4  # 2x2 table: the math & did not split a cell


def test_tabular_hline_ignored():
    h = prose("\\begin{tabular}{ll}\nA & B \\\\\n\\hline\nx & y \\\\\n\\end{tabular}")
    assert "hline" not in h
    assert '<td style="text-align: left;">x</td>' in h
    assert '<td style="text-align: left;">y</td>' in h


def test_tabular_without_header_hline_has_no_thead():
    h = prose("\\begin{tabular}{ll}\nA & B \\\\\nx & y \\\\\n\\end{tabular}")
    assert "<thead>" not in h and "<th" not in h
    assert h.count("<td") == 4


def test_tabular_later_hline_is_not_a_header():
    h = prose("\\begin{tabular}{ll}\nA & B \\\\\nx & y \\\\\n\\hline\n"
              "z & w \\\\\n\\end{tabular}")
    assert "<thead>" not in h
    assert h.count("<td") == 6


def test_tabular_too_many_cells_is_loud():
    expect_error("\\begin{tabular}{ll}\nA & B & C \\\\\n\\end{tabular}", "cells")


def test_tabular_bad_colspec_char_is_loud():
    expect_error("\\begin{tabular}{p{2cm}} x \\end{tabular}",
                 "unsupported tabular column spec character")


THM = ("\\begin{theorem}[Named]\\label{t1}\nBody $x$.\n\\end{theorem}\n"
       "\\begin{proof}\nBecause \\dref{t1}.\n\\end{proof}")


def test_block_basic():
    doc = page(THM)
    blocks = doc.top_blocks()
    assert len(blocks) == 1
    t = blocks[0]
    assert t.block_type == MathBlockType.THEOREM
    assert t.label == "t1" and t.title == "Named"
    assert t.body_html.startswith("<p>Body <math")
    assert 'alttext="x"' in t.body_html and t.body_html.endswith(".</p>")
    assert t.content == "Body $x$."   # alttext round-trip via body_text
    p = t.children[0]
    assert p.block_type == MathBlockType.PROOF and p.label == "proof-of-t1"
    assert p.parent is t
    assert '<a data-dref="t1"></a>' in p.body_html


def test_block_attachment_and_detach():
    doc = page(THM + "\n\\begin{note}\nA note.\n\\end{note}")
    t = doc.top_blocks()[0]
    assert [c.block_type.value for c in t.children] == ["proof", "note"]
    assert t.children[1].label == "t1-note"
    doc2 = page(THM + "\n\\detach\n\\begin{note}\nFree note.\n\\end{note}")
    assert [b.block_type.value for b in doc2.top_blocks()] == ["theorem", "note"]


def test_corollary_attaches_and_takes_proof():
    doc = page(THM + "\n\\begin{corollary}\\label{c1}\nCor.\n\\end{corollary}\n"
                     "\\begin{proof}\nCor proof.\n\\end{proof}")
    t = doc.top_blocks()[0]
    cor = [c for c in t.children if c.block_type == MathBlockType.COROLLARY][0]
    assert cor.label == "c1"
    assert cor.children[0].label == "proof-of-c1"


def test_literal_nesting_markers():
    doc = page("\\begin{theorem}\\label{t2}\nPre.\n"
               "\\begin{note}\nInner.\n\\end{note}\nPost.\n\\end{theorem}")
    t = doc.top_blocks()[0]
    assert "\x020\x02" in t.body_html
    assert t.children[0].body_html == "<p>Inner.</p>"
    assert "Inner" not in t.content  # child content excluded from parent snippet text


def test_definition_synonyms_tags():
    doc = page("\\begin{definition}[Gizmo]\\synonyms{gadget}\\tags{testing}\nA gizmo.\n"
               "\\end{definition}")
    d = doc.top_blocks()[0]
    assert d.label == "gizmo"
    assert ("gadget", "gadget") in d.synonyms
    assert ("Gizmoes", "gizmoes") in d.auto_generated_synonyms  # generate_plural: words ending in 'o' get +es
    assert d.tags == ["testing"]
    assert d.metadata["synonyms"] == "gadget"  # raw string kept for data-attrs


def test_prose_between_blocks_order():
    doc = page("Before.\n" + THM + "\nAfter.")
    kinds = [type(it).__name__ for it in doc.items]
    assert kinds == ["str", "MathBlock", "str"]
    assert doc.items[0] == "<p>Before.</p>" and doc.items[2] == "<p>After.</p>"


def test_unlabeled_theorem_auto_labels():
    doc = page("\\begin{theorem}\nFirst.\n\\end{theorem}\n"
               "\\begin{theorem}\nSecond.\n\\end{theorem}")
    blocks = doc.top_blocks()
    assert [b.label for b in blocks] == ["theorem-1", "theorem-2"]


def test_block_errors():
    expect_error("\\begin{proof}\nOrphan.\n\\end{proof}", "no preceding theorem")
    expect_error("\\begin{itemize}\\item \\begin{theorem}x\\end{theorem}\\end{itemize}",
                 "nested inside a non-block construct")


def test_unconvertible_math_is_dialect_error_with_line():
    import tempfile
    src = "\\title{T}\n\nGood text.\n\n$\\notarealmacro$\n"
    with tempfile.NamedTemporaryFile("w", suffix=".tex", delete=False) as f:
        f.write(src)
    try:
        parse_latex_file(src, filepath=f.name)
        assert False, "expected LatexDialectError"
    except LatexDialectError as e:
        assert f.name in str(e) and ":5:" in str(e)
    finally:
        os.remove(f.name)


def test_render_math_wraps_registered_notation():
    from latexblocks import notation
    notation.set_registry({"integers": ("\\mathbb{Z}", 0)})
    try:
        mml = render_math("x \\in \\integers", display=False)
        assert "notation-ref--integers" in mml, mml
        assert 'alttext="x \\in \\integers"' in mml, mml
        # word boundary: \integersquared must NOT match (and errors as undefined)
        try:
            render_math("\\integersquared", display=False)
            assert False, "expected MathConversionError for \\integersquared"
        except AssertionError:
            raise
        except Exception:
            pass
    finally:
        notation.reset_registry()


def test_notation_declaration_parsed():
    from latexblocks import notation
    notation.set_registry({"integers": ("\\mathbb{Z}", 0)})
    try:
        doc = page(
            "\\begin{definition}[Integers]\\label{integers}\n"
            "\\notation{\\integers}{\\mathbb{Z}}\n"
            "Body text.\n\\end{definition}"
        )
        blk = doc.top_blocks()[0]
        assert blk.notations == [("integers", "\\mathbb{Z}")], blk.notations
        assert "\\notation" not in blk.body_html
        # declaration must not leave an empty paragraph behind
        assert "<p></p>" not in blk.body_html
    finally:
        notation.reset_registry()


def test_notation_outside_block_is_error():
    from latexblocks import notation
    notation.set_registry({"integers": ("\\mathbb{Z}", 0)})
    try:
        expect_error("\\notation{\\integers}{\\mathbb{Z}}", "\\notation")
    finally:
        notation.reset_registry()


def test_notation_mismatch_with_registry_is_error():
    from latexblocks import notation
    # Pre-scan saw nothing: parse/scan drift. _parse_notation retries with a
    # real rescan before erroring, so the probe name must be one that can
    # never appear in actual repo content.
    notation.set_registry({})
    try:
        expect_error(
            "\\begin{definition}[Drift Probe]\n"
            "\\notation{\\zzqdriftprobe}{\\mathbb{T}}\nBody.\n\\end{definition}",
            "pre-scan",
        )
    finally:
        notation.reset_registry()


def test_duplicate_notation_name_in_block_is_error():
    from latexblocks import notation
    notation.set_registry({"integers": ("\\mathbb{Z}", 0)})
    try:
        expect_error(
            "\\begin{definition}[Integers]\n"
            "\\notation{\\integers}{\\mathbb{Z}}\n"
            "\\notation{\\integers}{\\mathbb{Z}}\nBody.\n\\end{definition}",
            "more than once",
        )
    finally:
        notation.reset_registry()


def test_render_math_without_registry_unchanged():
    from latexblocks import notation
    notation.set_registry({})
    try:
        mml = render_math("x^2", display=False)
        assert "notation-ref" not in mml
    finally:
        notation.reset_registry()


def test_explanation_env_parses_and_renders():
    _, doc = parse_latex_file(
        "\\begin{explanation}[How It Works]\n\\label{how-it-works}\n"
        "Body prose.\n\\end{explanation}\n")
    blocks = doc.top_blocks()
    assert len(blocks) == 1
    b = blocks[0]
    assert b.block_type.value == "explanation"
    assert b.title == "How It Works" and b.label == "how-it-works"
    assert b.css_class == "math-block math-explanation"
    assert b.display_name == "Explanation"


def test_explanation_never_attaches_to_theorem():
    _, doc = parse_latex_file(
        "\\begin{theorem}[T]\n\\label{t}\nStatement.\n\\end{theorem}\n"
        "\\begin{explanation}\nStandalone gloss.\n\\end{explanation}\n")
    blocks = doc.top_blocks()
    # both blocks are top-level: the explanation did NOT become the theorem's child
    assert [b.block_type.value for b in blocks] == ["theorem", "explanation"]
    assert blocks[0].children == []


def test_result_env_parses_and_renders():
    _, doc = parse_latex_file(
        "\\begin{result}[The floor-zero collapse]\n\\label{slopesweep-collapse}\n"
        "Any schedule that ends at uniform loses the rule it built.\n\\end{result}\n")
    blocks = doc.top_blocks()
    assert len(blocks) == 1
    b = blocks[0]
    assert b.block_type.value == "result"
    assert b.title == "The floor-zero collapse" and b.label == "slopesweep-collapse"
    assert b.css_class == "math-block math-result"
    assert b.display_name == "Result"


def test_variant_and_claim_envs_parse_and_render():
    for env, label in (("variant", "mirror-v1-variant-s2-e4-blk"),
                       ("claim", "mirror-v1-claim-blk-2to0-mean-final")):
        _, doc = parse_latex_file(
            f"\\begin{{{env}}}[Some title]\n\\label{{{label}}}\n"
            f"Body text.\n\\end{{{env}}}\n")
        blocks = doc.top_blocks()
        assert len(blocks) == 1
        b = blocks[0]
        assert b.block_type.value == env
        assert b.title == "Some title" and b.label == label
        assert b.css_class == f"math-block math-{env}"
        assert b.display_name == env.title()


def test_variant_and_claim_never_attach_to_theorem():
    for env in ("variant", "claim"):
        _, doc = parse_latex_file(
            "\\begin{theorem}\nT.\n\\end{theorem}\n"
            f"\\begin{{{env}}}\nB.\n\\end{{{env}}}\n")
        blocks = doc.top_blocks()
        assert len(blocks) == 2, f"{env} attached to preceding theorem"


def test_report_env_types_parse_and_render():
    # intent / hypothesis / conclusion: the experiment-report block family,
    # all behaving like result (standalone item, title + label)
    for env, display in (("intent", "Intent"), ("hypothesis", "Hypothesis"),
                         ("conclusion", "Conclusion"), ("background", "Background"),
                         ("variant", "Variant"), ("claim", "Claim")):
        _, doc = parse_latex_file(
            f"\\begin{{{env}}}[Core statement]\n\\label{{exp-{env}}}\n"
            f"Body prose.\n\\end{{{env}}}\n")
        blocks = doc.top_blocks()
        assert len(blocks) == 1
        b = blocks[0]
        assert b.block_type.value == env
        assert b.title == "Core statement" and b.label == f"exp-{env}"
        assert b.css_class == f"math-block math-{env}"
        assert b.display_name == display


def test_hypothesis_never_attaches_to_theorem():
    _, doc = parse_latex_file(
        "\\begin{theorem}[T]\n\\label{t}\nStatement.\n\\end{theorem}\n"
        "\\begin{hypothesis}\nStandalone expectation.\n\\end{hypothesis}\n")
    blocks = doc.top_blocks()
    assert [b.block_type.value for b in blocks] == ["theorem", "hypothesis"]
    assert blocks[0].children == []


def test_result_never_attaches_to_theorem():
    _, doc = parse_latex_file(
        "\\begin{theorem}[T]\n\\label{t}\nStatement.\n\\end{theorem}\n"
        "\\begin{result}\nStandalone finding.\n\\end{result}\n")
    blocks = doc.top_blocks()
    # both blocks are top-level: the result did NOT become the theorem's child
    assert [b.block_type.value for b in blocks] == ["theorem", "result"]
    assert blocks[0].children == []


def test_author_and_date_metadata():
    """Dated, attributed pages (a posting, a note) carry the two standard
    LaTeX macros for it rather than a sidecar file."""
    m = meta("\\title{T}\n\\author{Jason Hobbs}\n\\date{2026-08-28}\n"
             "\\begin{document}x\\end{document}")
    assert m["author"] == "Jason Hobbs" and m["date"] == "2026-08-28"


def test_author_and_date_are_optional():
    m = meta("\\title{T}\n\\begin{document}x\\end{document}")
    assert "author" not in m and "date" not in m


def test_author_decodes_char_escapes_like_other_metadata():
    m = meta("\\title{T}\n\\author{A \\& B}\n\\begin{document}x\\end{document}")
    assert m["author"] == "A & B"


def test_author_and_date_do_not_emit_prose():
    """Metadata macros are consumed, not rendered: an author line must not
    also appear in the body the page emits."""
    doc = parse_latex_file(
        "\\title{T}\n\\author{Jason Hobbs}\n\\date{2026-08-28}\n"
        "\\begin{document}\nBody.\n\\end{document}",
        filepath="content/test/page.tex")[1]
    body = "\n".join(it for it in doc.items if isinstance(it, str))
    assert "Jason Hobbs" not in body and "2026-08-28" not in body


def test_metadata_title_decodes_char_escapes():
    m = meta("\\title{s5\\_e0}\n\\begin{document}x\\end{document}")
    assert m["title"] == "s5_e0"


def test_metadata_title_decodes_percent_and_underscore():
    m = meta("\\title{50\\%_dropout}\n\\begin{document}x\\end{document}")
    assert m["title"] == "50%_dropout"


def test_metadata_title_decodes_ampersand_and_braces():
    m = meta("\\title{a \\& b\\_c \\{d\\} \\#e \\$f}\n\\begin{document}x\\end{document}")
    assert m["title"] == "a & b_c {d} #e $f"


def test_metadata_title_decodes_textbackslash_and_tilde():
    m = meta("\\title{x\\textbackslash y\\textasciitilde z}\n\\begin{document}x\\end{document}")
    assert m["title"] == "x\\y~z"


def test_metadata_title_decodes_brace_terminated_textbackslash():
    m = meta("\\title{a\\textbackslash{}b}\n\\begin{document}x\\end{document}")
    assert m["title"] == "a\\b"


def test_metadata_title_decodes_brace_terminated_textasciitilde():
    m = meta("\\title{x\\textasciitilde{}y}\n\\begin{document}x\\end{document}")
    assert m["title"] == "x~y"


def test_metadata_title_rejects_nonempty_group_after_textbackslash():
    try:
        meta("\\title{a\\textbackslash{bc}d}\n\\begin{document}x\\end{document}")
        assert False, "expected LatexDialectError for non-empty group after \\textbackslash"
    except LatexDialectError as e:
        assert "plain text" in str(e)


def test_block_bracket_title_textbackslash_still_unsupported():
    """Regression pin: bracket-arg block titles route through _prose/_macro,
    a separate code path from _chars_arg's escape-table decoding. _macro has
    no \\textbackslash case (unlike \\textasciitilde, which it does handle),
    so this was already a LatexDialectError before the _chars_arg brace-group
    fix and remains one after it — unaffected regression-wise."""
    try:
        page("\\begin{result}[a\\textbackslash{}b]\nBody.\n\\end{result}")
        assert False, "expected LatexDialectError for \\textbackslash in a bracket title"
    except LatexDialectError as e:
        assert "textbackslash" in str(e)


def test_metadata_title_keeps_specials_literal():
    m = meta("\\title{a--b}\n\\begin{document}x\\end{document}")
    assert m["title"] == "a--b"


def test_metadata_title_rejects_math():
    try:
        meta("\\title{bad $x$ title}\n\\begin{document}x\\end{document}")
        assert False, "expected LatexDialectError for math in \\title"
    except LatexDialectError as e:
        assert "plain text" in str(e)


def test_metadata_title_rejects_href():
    try:
        meta("\\title{bad \\href{http://x}{y} title}\n\\begin{document}x\\end{document}")
        assert False, "expected LatexDialectError for \\href in \\title"
    except LatexDialectError as e:
        assert "plain text" in str(e)


def test_block_optional_title_decodes_char_escapes():
    _, doc = parse_latex_file(
        "\\begin{result}[a \\& b\\_c]\n\\label{r1}\nBody.\n\\end{result}\n")
    b = doc.top_blocks()[0]
    assert b.title == "a & b_c" and b.label == "r1"


def test_label_decodes_char_escapes():
    _, doc = parse_latex_file(
        "\\begin{theorem}[T]\n\\label{x\\_y}\nBody.\n\\end{theorem}\n")
    b = doc.top_blocks()[0]
    assert b.label == "x_y"


def test_llm_inline_marks_span():
    assert prose("Before \\llm{drafted text} after.") == (
        '<p>Before <span data-ai-disclosure="ai-generated">drafted text'
        '</span> after.</p>')


def test_llm_inline_model_attr():
    html = prose("\\llm[claude-fable-5]{drafted}.")
    assert ('<span data-ai-disclosure="ai-generated" '
            'data-ai-model="claude-fable-5">drafted</span>') in html


def test_llm_inline_styles_nest_inside():
    html = prose("\\llm{plain \\emph{stressed} plain}")
    assert '<em>stressed</em>' in html and 'data-ai-disclosure' in html


def test_llm_inline_empty_is_error():
    expect_error("\\llm{  }", "empty")


def test_llm_inline_does_not_nest():
    expect_error("\\llm{a \\llm{b} c}", "nest")


def test_llm_inline_bad_model_id():
    expect_error("\\llm[claude fable]{x}", "model id")


def test_llm_env_wraps_paragraphs():
    html = prose(
        "\\begin{llm}[claude-fable-5]\nPara one.\n\nPara two.\n\\end{llm}")
    assert html == (
        '<div data-ai-disclosure="ai-generated" '
        'data-ai-model="claude-fable-5">\n'
        '<p>Para one.</p>\n<p>Para two.</p>\n</div>')


def test_llm_env_no_model_arg():
    html = prose("\\begin{llm}\nBody.\n\\end{llm}")
    assert html.startswith('<div data-ai-disclosure="ai-generated">')
    assert 'data-ai-model' not in html


def test_llm_env_label_inside_block_still_extracted():
    _, doc = parse_latex_file(
        "\\begin{result}[R]\n\\begin{llm}[claude-fable-5]\n\\label{r-one}\n"
        "Body prose.\n\\end{llm}\n\\end{result}\n")
    b = doc.top_blocks()[0]
    assert b.label == "r-one"
    assert 'data-ai-disclosure="ai-generated"' in b.body_html
    assert '\\label' not in b.body_html and 'r-one</p>' not in b.body_html


def test_llm_env_does_not_nest():
    expect_error("\\begin{llm}\nouter\n\\begin{llm}\ninner\n\\end{llm}\n"
                 "\\end{llm}", "nest")


def test_llm_env_rejects_sections():
    expect_error("\\begin{llm}\n\\section{X}\nBody.\n\\end{llm}",
                 "section")


def test_llm_env_rejects_block_envs_inside():
    expect_error("\\begin{llm}\n\\begin{result}[R]\nr\n\\end{result}\n"
                 "\\end{llm}", "block")


def test_llm_env_empty_is_error():
    expect_error("\\begin{llm}\n\n\\end{llm}", "empty")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:
            failures += 1
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()


def test_section_without_braced_title_is_loud():
    expect_error("\\subsection[Short]\nBody text.", "requires a braced title")


def test_enumerate_label_alph():
    h = prose("\\begin{enumerate}[label=(\\alph*)]\n\\item one\n\\item two\n\\end{enumerate}")
    assert h == ('<ol class="labeled-list">\n'
                 '<li><span class="list-label">(a)</span> one</li>\n'
                 '<li><span class="list-label">(b)</span> two</li>\n'
                 '</ol>')


def test_enumerate_label_counter_styles():
    items = "".join("\\item x\n" for _ in range(4))
    for counter, fourth in [("Alph", "D"), ("arabic", "4"), ("roman", "iv"), ("Roman", "IV")]:
        h = prose(f"\\begin{{enumerate}}[label=\\{counter}*.]\n{items}\\end{{enumerate}}")
        assert f'<span class="list-label">{fourth}.</span>' in h, (counter, h)


def test_enumerate_label_nested():
    h = prose("\\begin{enumerate}\n\\item outer\n\\begin{enumerate}[label=(\\roman*)]\n"
              "\\item inner\n\\end{enumerate}\n\\end{enumerate}")
    assert h.startswith("<ol>\n<li>outer")
    assert '<ol class="labeled-list">\n<li><span class="list-label">(i)</span> inner</li>' in h


def test_enumerate_label_errors_are_loud():
    expect_error("\\begin{enumerate}[(a)]\n\\item x\n\\end{enumerate}", "label=")
    expect_error("\\begin{enumerate}[label=(a)]\n\\item x\n\\end{enumerate}", "counter")
    expect_error("\\begin{enumerate}[label=\\alph*\\alph*]\n\\item x\n\\end{enumerate}",
                 "counter")


def test_starred_display_math_environments():
    for env in ("align*", "gather*", "multline*", "equation*"):
        body = "a &= b \\\\ c &= d" if env == "align*" else "a = b"
        h = prose(f"Before\n\\begin{{{env}}}\n{body}\n\\end{{{env}}}\nafter.")
        assert 'display="block"' in h, (env, h)
        assert f'alttext="\\begin{{{env}}}' in h, (env, h)
        assert h.startswith("<p>Before") and h.rstrip().endswith("after.</p>"), h
    h = prose("\\begin{align*} a &= b \\tag{1} \\end{align*}")
    assert "<mtable" in h


def test_numbered_display_math_environment_is_loud():
    expect_error("\\begin{align} a &= b \\end{align}", "align*")
    expect_error("\\begin{equation} a = b \\end{equation}", "equation*")


def test_display_math_environment_bad_tex_is_loud():
    expect_error("\\begin{align*} \\notamacro \\end{align*}", "MathML")


def test_intertext_in_display_math_environment():
    h = prose("\\begin{align*}\na &= b \\\\\n\\intertext{and so, with $x<1$,}\nc &= d\n\\end{align*}")
    assert 'class="has-intertext"' in h
    # the prose is rendered by _prose: inline math is a full <math> element
    # a space next to an inline element is U+00A0 (Gecko trims plain ones)
    assert '<span class="intertext-text">and so, with\u00a0<math ' in h
    assert h.count("<math") == 2 and "LBINTERTEXT" not in h
    h = prose("\\begin{align*} a &= b \\shortintertext{so} c &= d \\end{align*}")
    assert 'class="intertext intertext-short"' in h


def test_intertext_prose_is_dialect_prose():
    h = prose("\\begin{align*}\na &= b \\\\\n\\intertext{so \\@{foo}, \\emph{very} $x<1$ {grouped}, "
              "and \\dref[custom]{bar}}\nc &= d\n\\end{align*}")
    span = h[h.index('<span class="intertext-text">'):]
    assert span.startswith('<span class="intertext-text">so\u00a0<a data-dref="foo"></a>,\u00a0<em>very</em>\u00a0<math ')
    assert 'alttext="x&lt;1"' in span
    assert '<a data-dref="bar">custom</a>' in span
    assert "\u00a0grouped," in span and "{grouped}" not in span
    assert h.count("<math") == 2 and "LBINTERTEXT" not in h
    # the display's own alttext is the author's source, placeholders and all
    assert "\\intertext{so \\@{foo}, \\emph{very} $x&lt;1$ {grouped}" in h[: h.index("<mtable")]


def test_intertext_prose_errors_keep_their_line():
    expect_error("Line one.\n\n\\begin{align*}\na &= b \\\\\n\\intertext{so \\foo{x} here}\nc &= d\n\\end{align*}",
                 "page.tex:7: unsupported command \\foo")  # DOC prepends 2 lines
    expect_error("\\begin{align*} a &= b \\\\ \\intertext{\\begin{itemize}\\item x\\end{itemize}} "
                 "c &= d \\end{align*}", "block-level content is not allowed in \\intertext prose")


def test_intertext_outside_alignment_is_loud():
    # \bal...\eal is aligned, where amsmath rejects \intertext too
    expect_error("\\bal a &= b \\\\ \\intertext{x} c &= d \\eal", "Invalid use of \\intertext")


def test_blank_line_inside_math_keeps_alttext_intact():
    # MathJax treats a blank line inside math as a space (pdflatex would
    # reject it; existing content relies on the tolerance). render_math
    # collapses newlines in math source to single spaces (MathJax's \text{}
    # would otherwise swallow them), so no raw newline reaches the alttext
    # and paragraph splitting never cuts the attribute in two.
    h = prose("Before\n\\[ a\n\n+ b \\]\nafter.")
    assert h.count("<p>") == 1, h
    assert 'alttext="a + b"' in h, h
    h = prose("\\begin{align*} a &= b \\\\ \\intertext{one\n\ntwo} c &= d \\end{align*}")
    assert h.count("<p>") == 1 and "one two" in h, h


def test_nbsp_at_run_boundaries():
    from latexblocks.latex_processor import _nbsp_at_run_boundaries as f
    assert f("a <em>b</em> c") == "a\u00a0<em>b</em>\u00a0c"
    assert f("<em> b </em>") == "<em>\u00a0b\u00a0</em>"
    assert f("x</math> <a>y</a>") == "x</math>\u00a0<a>y</a>"
    assert f(" lead and trail ") == " lead and trail "  # only next to a tag
    assert f('<math alttext="a b"><mi>x</mi></math>') == '<math alttext="a b"><mi>x</mi></math>'


def test_preexpansion_delimited_macro_parsing():
    from latexblocks.latex_processor import _parse_preexpansion_macros, DelimitedMacro
    m = _parse_preexpansion_macros("% BEGIN PRE-EXPANSION MACROS\n"
                                   "\\def\\bal#1\\eal{\\begin{align*}#1\\end{align*}}\n"
                                   "\\def\\zz{Z}\n"
                                   "% END PRE-EXPANSION MACROS\n")
    assert m == {"bal": DelimitedMacro("eal", "\\begin{align*}#1\\end{align*}"), "zz": "Z"}, m
    try:
        _parse_preexpansion_macros("% BEGIN PRE-EXPANSION MACROS\n\\def\\x#1\\y{#2}\n"
                                   "% END PRE-EXPANSION MACROS\n")
        assert False, "expected ValueError for #2"
    except ValueError as e:
        assert "only #1" in str(e)


def test_preexpansion_delimited_expansion():
    from latexblocks.latex_processor import _expand_preexpansion, DelimitedMacro, PreexpansionError
    macros = {"bal": DelimitedMacro("eal", "\\begin{align*}#1\\end{align*}"), "zz": "Z"}
    src = "a\n\\bal\nx &= \\zz \\\\\ny\n\\eal.\n\\balance \\bal q\\eal"
    out = _expand_preexpansion(src, macros)
    assert out == ("a\n\\begin{align*}\nx &= Z \\\\\ny\n\\end{align*}.\n"
                   "\\balance \\begin{align*} q\\end{align*}"), out
    assert out.count("\n") == src.count("\n")  # line mapping preserved
    # TeX ignores comments, so does the expander
    assert (_expand_preexpansion("% see \\bal\n\\bal x\\eal % and \\eal", macros)
            == "% see \\bal\n\\begin{align*} x\\end{align*} % and \\eal")
    for bad, fragment, line in [
            ("a\n\\bal x", "\\bal without a matching \\eal", 2),
            ("x\\eal", "\\eal without a matching \\bal", 1),
            ("\\bal a\n\\bal b \\eal", "\\bal inside an unfinished", 2)]:
        try:
            _expand_preexpansion(bad, macros)
            assert False, bad
        except PreexpansionError as e:
            assert fragment in str(e) and e.line == line, (bad, str(e), e.line)


def test_bal_as_align_star_via_delimited_macro():
    import latexblocks.latex_processor as lp
    saved = lp._preexpansion_macros
    lp._preexpansion_macros = {"bal": lp.DelimitedMacro("eal", "\\begin{align*}#1\\end{align*}")}
    try:
        h = prose("Before\n\\bal\na &= b \\\\\n\\intertext{so $x$}\nc &= d\n\\eal\nafter.")
        ref = prose("Before\n\\begin{align*}\na &= b \\\\\n\\intertext{so $x$}\nc &= d\n"
                    "\\end{align*}\nafter.")
        assert h == ref, (h, ref)
        assert 'class="intertext-text"' in h
        expect_error("text\n\n\\bal a &= b", "page.tex:5: \\bal without a matching \\eal")
    finally:
        lp._preexpansion_macros = saved
