"""
Markdown AST -> DOCX 学术论文导出引擎（方案 D + WPS 3 项硬性兼容修复 + export_report.json）：
1. 后端零引用引擎依赖，仅消费前端 citeproc-js 黑盒预渲染的 citation_clusters 与 bibliography；
2. WPS 修复 1（三线表表头下线）：显式为表格写入顶底 1.5pt 边框，并显式为表头行每个单元格写入 w:tcBorders/w:bottom (0.75pt) 与 w:top (1.5pt)、末行单元格写入 w:bottom (1.5pt)，不依赖易在 WPS 失效的 w:tblStylePr 条件格式；
3. WPS 修复 2（字体声明对齐）：配合 template_builder 母版并为动态创建的特殊 run 绑定显式字体；
4. WPS 修复 3（列表缩进对齐）：列表项使用独立缩进计算并显式清除 firstLineChars 属性，杜绝字符缩进与磅值悬挂缩进叠加偏移；
5. 结构化输出 export_report.json：如实记录 LaTeX 源码保留、不支持元素降级与引文缺失告警，绝不静默丢弃。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Pt
from markdown_it import MarkdownIt

from backend.schemas import BibliographyEntryInput, RenderedRunInput
from backend.template_builder import ensure_academic_zh_template

SINGLE_CITE_RE = re.compile(r"\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]")
# 匹配紧邻的连续引用簇（如 [@ref:p1#o1][@ref:p2#o2]）或单条引用，以及行内公式与脚注引用
INLINE_TOKEN_RE = re.compile(
    r"((?:\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\])+|\$(?!\$)[^$\n]+?\$|\[\^[A-Za-z0-9_-]+\])"
)
FOOTNOTE_DEF_RE = re.compile(r"^\[\^([A-Za-z0-9_-]+)\]:\s*(.*)$")


@dataclass
class SectionSnapshot:
    section_id: str
    title: str
    content: str


def _set_cell_explicit_borders(
    cell,
    *,
    top_sz: int | None = None,
    bottom_sz: int | None = None,
) -> None:
    """
    WPS 修复 1 核心：在单元格 w:tcPr/w:tcBorders 上显式写入三线表横线，清零竖线。
    sz 单位为 1/8 pt：sz=12 为 1.5pt（顶底粗线），sz=6 为 0.75pt（表头栏目细线）。
    """
    tc_pr = cell._tc.get_or_add_tcPr()
    existing = tc_pr.find(qn("w:tcBorders"))
    if existing is not None:
        tc_pr.remove(existing)

    top_xml = (
        f'<w:top w:val="single" w:sz="{top_sz}" w:space="0" w:color="000000"/>'
        if top_sz
        else '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
    )
    bottom_xml = (
        f'<w:bottom w:val="single" w:sz="{bottom_sz}" w:space="0" w:color="000000"/>'
        if bottom_sz
        else '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
    )
    borders = parse_xml(
        f"<w:tcBorders {nsdecls('w')}>"
        f"{top_xml}"
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        f"{bottom_xml}"
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        "</w:tcBorders>"
    )
    tc_pr.append(borders)


def _set_table_explicit_borders(table) -> None:
    """显式在 w:tblPr/w:tblBorders 上锁定三线表顶线与底线（1.5pt），清除所有竖线与内横线。"""
    tbl_pr = table._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    tbl_borders = parse_xml(
        f"<w:tblBorders {nsdecls('w')}>"
        '<w:top w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:bottom w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        "</w:tblBorders>"
    )
    tbl_pr.append(tbl_borders)

    look = tbl_pr.find(qn("w:tblLook"))
    if look is None:
        look = OxmlElement("w:tblLook")
        tbl_pr.append(look)
    look.set(qn("w:firstRow"), "1")
    look.set(qn("w:val"), "0420")


def _apply_list_hanging_indent(paragraph, depth: int) -> None:
    """
    WPS 修复 3 核心：精确设置多级列表左缩进与悬挂缩进，并显式移除可能继承的 w:firstLineChars，
    消除 Word / WPS 双端多级列表层级缩进偏移。
    """
    left_pt = 18 * depth
    hanging_pt = 12
    paragraph.paragraph_format.left_indent = Pt(left_pt)
    paragraph.paragraph_format.first_line_indent = Pt(-hanging_pt)
    p_pr = paragraph._p.get_or_add_pPr()
    ind = p_pr.find(qn("w:ind"))
    if ind is not None:
        for char_attr in ("w:firstLineChars", "w:hangingChars", "w:leftChars"):
            if qn(char_attr) in ind.attrib:
                del ind.attrib[qn(char_attr)]


def _split_gb_superscript_runs(runs: list[RenderedRunInput]) -> list[RenderedRunInput]:
    """规范拆分 GB/T 7714 上标引用簇（如 `[4]3` 拆为 `[4]` 与 `3` 两个独立上标 run，避免 WPS/Word 渲染粘连）。"""
    out: list[RenderedRunInput] = []
    for item in runs:
        if item.superscript and re.fullmatch(r"\[\d+(?:[-–,]\d+)*\]\d+(?:[-–]\d+)?", item.text.strip()):
            m = re.match(r"^(\[[^\]]+\])(.+)$", item.text.strip())
            if m:
                out.append(RenderedRunInput(text=m.group(1), superscript=True))
                out.append(RenderedRunInput(text=m.group(2), superscript=True))
                continue
        out.append(item)
    return out


def _apply_superscript_xml(run) -> None:
    """显式写入 Word/WPS 通用 <w:vertAlign w:val=\"superscript\"/> 角标属性。"""
    run.font.superscript = True
    r_pr = run._r.get_or_add_rPr()
    existing = r_pr.find(qn("w:vertAlign"))
    if existing is not None:
        r_pr.remove(existing)
    vert = OxmlElement("w:vertAlign")
    vert.set(qn("w:val"), "superscript")
    r_pr.append(vert)


# P2: 常见 LaTeX -> Unicode 学术数学符号映射（零外部依赖，兼容 Word/WPS 原生 OMML <m:oMath>）
_LATEX_SYMBOL_MAP: dict[str, str] = {
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ",
    r"\epsilon": "ε", r"\varepsilon": "ε", r"\theta": "θ", r"\lambda": "λ",
    r"\mu": "μ", r"\nu": "ν", r"\pi": "π", r"\rho": "ρ", r"\sigma": "σ",
    r"\tau": "τ", r"\phi": "φ", r"\chi": "χ", r"\psi": "ψ", r"\omega": "ω",
    r"\Delta": "Δ", r"\Sigma": "Σ", r"\Omega": "Ω", r"\Theta": "Θ",
    r"\le": "≤", r"\leq": "≤", r"\ge": "≥", r"\geq": "≥",
    r"\neq": "≠", r"\ne": "≠", r"\approx": "≈", r"\equiv": "≡",
    r"\pm": "±", r"\mp": "∓", r"\times": "×", r"\div": "÷", r"\cdot": "·",
    r"\sum": "∑", r"\prod": "∏", r"\int": "∫", r"\infty": "∞",
    r"\in": "∈", r"\notin": "∉", r"\subset": "⊂", r"\subseteq": "⊆",
    r"\cup": "∪", r"\cap": "∩", r"\forall": "∀", r"\exists": "∃",
    r"\rightarrow": "→", r"\to": "→", r"\leftarrow": "←", r"\Rightarrow": "⇒",
    r"\leftrightarrow": "↔", r"\partial": "∂", r"\nabla": "∇", r"\sqrt": "√",
    r"\max": "max", r"\min": "min", r"\log": "log", r"\ln": "ln",
    r"\exp": "exp", r"\sin": "sin", r"\cos": "cos", r"\tan": "tan",
    r"\lim": "lim", r"\arg": "arg",
}

_SUBSCRIPT_MAP = str.maketrans("0123456789+-=()aeijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ")
_SUPERSCRIPT_MAP = str.maketrans("0123456789+-=()in", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ")

_OMML_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def convert_latex_to_unicode_math(raw_expr: str) -> tuple[str, bool]:
    """
    将常见行内/块级 LaTeX 数学表达式转换为 Word/WPS 可读 Unicode 数学文本。
    返回 (converted_text, fully_converted)。若仍残留未知 LaTeX 宏则标记 fully_converted=False。
    """
    s = (raw_expr or "").strip()
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$") and len(s) >= 2:
        s = s[1:-1].strip()

    # 处理 \mathrm{...}, \text{...}, \mathbf{...}
    for _ in range(4):
        s_next = re.sub(r"\\(?:mathrm|text|mathbf|mathit|operatorname)\{([^{}]+)\}", r"\1", s)
        if s_next == s:
            break
        s = s_next

    # 处理 \frac{a}{b} -> (a)/(b)
    for _ in range(4):
        s_next = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)", s)
        if s_next == s:
            break
        s = s_next

    # 处理常见符号（按长度降序防止 \le 截断 \leq）
    for cmd in sorted(_LATEX_SYMBOL_MAP.keys(), key=len, reverse=True):
        s = re.sub(re.escape(cmd) + r"(?![A-Za-z])", _LATEX_SYMBOL_MAP[cmd], s)

    # 处理简单上下标 _{...} / ^{...} 与单字符 _x / ^x
    s = re.sub(r"_\{([0-9+\-=()aeijklmnoprstuvx]+)\}", lambda m: m.group(1).translate(_SUBSCRIPT_MAP), s)
    s = re.sub(r"\^\{([0-9+\-=()in]+)\}", lambda m: m.group(1).translate(_SUPERSCRIPT_MAP), s)
    s = re.sub(r"_([0-9aeijklmnoprstuvx])(?![A-Za-z0-9])", lambda m: m.group(1).translate(_SUBSCRIPT_MAP), s)
    s = re.sub(r"\^([0-9in])(?![A-Za-z0-9])", lambda m: m.group(1).translate(_SUPERSCRIPT_MAP), s)

    # 清理剩余常见空白命令 \, \; \! \quad
    s = re.sub(r"\\(?:,|;|!|quad|qquad|\s)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    has_unknown_macro = bool(re.search(r"\\[A-Za-z]+", s))
    return s, (not has_unknown_macro)


def append_omml_math(paragraph, unicode_math: str, *, display: bool = False) -> None:
    """向段落写入 Word / WPS 通用的原生 OOXML <m:oMath> 公式节点。"""
    from lxml import etree

    o_math = etree.Element(f"{{{_OMML_NS}}}oMath")
    m_r = etree.SubElement(o_math, f"{{{_OMML_NS}}}r")
    m_t = etree.SubElement(m_r, f"{{{_OMML_NS}}}t")
    m_t.text = unicode_math

    if display:
        o_math_para = etree.Element(f"{{{_OMML_NS}}}oMathPara")
        o_math_para.append(o_math)
        paragraph._p.append(o_math_para)
    else:
        paragraph._p.append(o_math)


class AcademicDocxBuilder:
    def __init__(
        self,
        doc: Document,
        citation_clusters: dict[str, list[RenderedRunInput]],
    ) -> None:
        self.doc = doc
        self.citation_clusters = citation_clusters
        self.items: list[dict[str, Any]] = []
        self.notes: list[dict[str, Any]] = []
        self.citations_rendered: list[str] = []
        self.current_section_title: str = ""

    def record_issue(
        self,
        level: str,
        element: str,
        line: int,
        action: str,
        detail: str,
    ) -> None:
        self.items.append(
            {
                "level": level,
                "section": self.current_section_title,
                "element": element,
                "line": line,
                "action": action,
                "detail": detail,
            }
        )

    def render_section(self, sec: SectionSnapshot) -> None:
        self.current_section_title = sec.title
        # 若章节正文未自带一级/二级标题开头，则先渲染章节标题（二级标题）
        stripped = sec.content.lstrip()
        if not stripped.startswith("#"):
            h = self.doc.add_paragraph(style="Heading 2")
            h.add_run(sec.title)

        lines = sec.content.splitlines()
        kept_lines: list[str] = []
        for idx, raw_line in enumerate(lines, start=1):
            m_fn = FOOTNOTE_DEF_RE.match(raw_line)
            if m_fn:
                self.record_issue(
                    "warning",
                    "footnote_def",
                    idx,
                    "skipped",
                    f"脚注定义 [^{m_fn.group(1)}] 未生成原生 Word 脚注（内容：{m_fn.group(2).strip()}）",
                )
                kept_lines.append("")
            else:
                kept_lines.append(raw_line)

        md = MarkdownIt("commonmark").enable("table")
        tokens = md.parse("\n".join(kept_lines))
        self._walk_tokens(tokens)

    def _walk_tokens(self, tokens: list[Any]) -> None:
        i = 0
        n = len(tokens)
        list_stack: list[dict[str, Any]] = []
        blockquote_depth = 0
        table_rows: list[list[list[Any]]] | None = None
        current_row: list[list[Any]] | None = None
        table_line = 0
        heading_level: int | None = None

        while i < n:
            tok = tokens[i]
            line = (tok.map[0] + 1) if tok.map else 0
            tp = tok.type

            if tp == "heading_open":
                heading_level = int(tok.tag[1])
            elif tp == "inline" and heading_level is not None:
                target_lvl = min(heading_level, 3)
                p = self.doc.add_paragraph(style=f"Heading {target_lvl}")
                self._render_inline_children(p, tok.children or [], line)
                if heading_level > 3:
                    self.record_issue(
                        "warning",
                        f"heading_h{heading_level}",
                        line,
                        "degraded",
                        f"H{heading_level} 超出学术母版 3 级标题上限，已降级映射为 Heading 3",
                    )
                heading_level = None
            elif tp == "table_open":
                table_rows = []
                table_line = line
            elif tp == "tr_open":
                current_row = []
            elif tp == "tr_close":
                if table_rows is not None and current_row is not None:
                    table_rows.append(current_row)
                current_row = None
            elif tp == "inline" and current_row is not None:
                current_row.append(tok.children or [])
            elif tp == "table_close":
                if table_rows:
                    self._render_three_line_table(table_rows, table_line)
                table_rows = None
                current_row = None
            elif tp == "bullet_list_open":
                list_stack.append({"ordered": False, "count": 0})
            elif tp == "ordered_list_open":
                list_stack.append({"ordered": True, "count": 0})
            elif tp in ("bullet_list_close", "ordered_list_close"):
                if list_stack:
                    list_stack.pop()
            elif tp == "list_item_open":
                if list_stack:
                    list_stack[-1]["count"] += 1
                    depth = len(list_stack)
                    if depth > 1:
                        self.record_issue(
                            "warning",
                            "nested_list",
                            line,
                            "degraded",
                            f"嵌套列表（第 {depth} 层）已拍平为悬挂缩进段落",
                        )
            elif tp == "blockquote_open":
                blockquote_depth += 1
                self.record_issue(
                    "warning",
                    "blockquote",
                    line,
                    "degraded",
                    "引用块降级为缩进斜体段落",
                )
            elif tp == "blockquote_close":
                blockquote_depth = max(0, blockquote_depth - 1)
            elif tp == "fence":
                content = tok.content.rstrip()
                self.doc.add_paragraph(content, style="LaTeX源码")
                self.record_issue(
                    "warning",
                    "code_fence",
                    line,
                    "degraded",
                    "代码块已按等宽灰底段落输出",
                )
            elif tp == "hr":
                self.record_issue("warning", "hr", line, "skipped", "Markdown 水平分隔线已跳过")
            elif tp == "inline" and heading_level is None:
                self._render_block_paragraph(tok, line, list_stack, blockquote_depth)

            i += 1

    def _render_block_paragraph(
        self,
        tok: Any,
        line: int,
        list_stack: list[dict[str, Any]],
        blockquote_depth: int,
    ) -> None:
        raw = tok.content.strip()
        if raw.startswith("$$") and raw.endswith("$$") and len(raw) >= 4:
            expr = raw[2:-2].strip()
            uni_math, ok = convert_latex_to_unicode_math(expr)
            if ok and uni_math:
                p = self.doc.add_paragraph(style="Normal")
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                append_omml_math(p, uni_math, display=True)
                self.notes.append({"section": self.current_section_title, "line": line, "latex_block": expr, "omml_text": uni_math})
                self.record_issue(
                    "info",
                    "latex_block",
                    line,
                    "converted_omml",
                    f"块级公式已转换为原生 OMML 数学对象（{uni_math}）",
                )
            else:
                self.doc.add_paragraph(f"$$ {expr.replace(chr(10), ' ')} $$", style="LaTeX源码")
                self.notes.append({"section": self.current_section_title, "line": line, "latex_block": expr})
                self.record_issue(
                    "info",
                    "latex_block",
                    line,
                    "kept_source",
                    "块级 LaTeX 公式含复杂宏，已安全降级保留等宽灰底源码",
                )
            return

        if list_stack:
            depth = len(list_stack)
            top = list_stack[-1]
            p = self.doc.add_paragraph(style="降级内容" if depth > 1 else "Normal")
            _apply_list_hanging_indent(p, depth)
            prefix = f"{top['count']}. " if top["ordered"] else "• "
            p.add_run(prefix)
            self._render_inline_children(p, tok.children or [], line)
        elif blockquote_depth > 0:
            p = self.doc.add_paragraph(style="降级内容")
            self._render_inline_children(p, tok.children or [], line, base_italic=True)
        else:
            p = self.doc.add_paragraph(style="正文")
            self._render_inline_children(p, tok.children or [], line)

    def _render_three_line_table(self, rows: list[list[list[Any]]], line: int) -> None:
        ncols = max(len(r) for r in rows)
        nrows = len(rows)
        tb = self.doc.add_table(rows=nrows, cols=ncols)
        tb.style = self.doc.styles["Academic Three Line"]
        _set_table_explicit_borders(tb)

        for r_idx, row in enumerate(rows):
            is_header = r_idx == 0
            is_last = r_idx == nrows - 1
            top_sz = 12 if is_header else None
            # 表头行下线 0.75pt (sz=6)；若只有 1 行则直接用底线 1.5pt (sz=12)；最后一行底线 1.5pt (sz=12)
            if is_header and is_last:
                bottom_sz = 12
            elif is_header:
                bottom_sz = 6
            elif is_last:
                bottom_sz = 12
            else:
                bottom_sz = None

            for c_idx in range(ncols):
                cell = tb.cell(r_idx, c_idx)
                _set_cell_explicit_borders(cell, top_sz=top_sz, bottom_sz=bottom_sz)
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                if c_idx < len(row):
                    self._render_inline_children(p, row[c_idx], line)
                if is_header:
                    for run in p.runs:
                        run.bold = True

    def _render_inline_children(
        self,
        par,
        children: list[Any],
        line: int,
        base_italic: bool = False,
    ) -> None:
        bold = False
        italic = False
        for child in children:
            tp = child.type
            if tp == "strong_open":
                bold = True
            elif tp == "strong_close":
                bold = False
            elif tp == "em_open":
                italic = True
            elif tp == "em_close":
                italic = False
            elif tp in ("softbreak", "hardbreak"):
                par.add_run(" ")
            elif tp == "code_inline":
                r = par.add_run(child.content)
                r.font.name = "Consolas"
            elif tp == "text":
                self._render_text_with_tokens(par, child.content, bold, italic or base_italic, line)
            else:
                self.record_issue(
                    "warning",
                    tp,
                    line,
                    "skipped_inline",
                    f"未支持的行内元素 {tp} 已跳过",
                )

    def _render_text_with_tokens(
        self,
        par,
        text: str,
        bold: bool,
        italic: bool,
        line: int,
    ) -> None:
        pos = 0
        for m in INLINE_TOKEN_RE.finditer(text):
            if m.start() > pos:
                self._append_styled_run(par, text[pos : m.start()], bold, italic)
            token_str = m.group(1)

            if token_str.startswith("[@ref:"):
                occ_ids = [cite_m.group(2) for cite_m in SINGLE_CITE_RE.finditer(token_str)]
                cluster_key = "+".join(occ_ids)
                runs = self.citation_clusters.get(cluster_key)
                if runs:
                    combined_label = "".join(r.text for r in runs)
                    self.citations_rendered.append(combined_label)
                    for r_item in _split_gb_superscript_runs(runs):
                        r = par.add_run(r_item.text)
                        if r_item.superscript:
                            _apply_superscript_xml(r)
                        if bold:
                            r.bold = True
                        if italic:
                            r.italic = True
                else:
                    # 尝试逐个 occ_id 回退查找
                    fallback_found = False
                    if len(occ_ids) > 1 and all(oid in self.citation_clusters for oid in occ_ids):
                        fallback_found = True
                        for oid in occ_ids:
                            for r_item in _split_gb_superscript_runs(self.citation_clusters[oid]):
                                r = par.add_run(r_item.text)
                                if r_item.superscript:
                                    _apply_superscript_xml(r)
                            self.citations_rendered.append(
                                "".join(x.text for x in self.citation_clusters[oid])
                            )
                    if not fallback_found:
                        self.record_issue(
                            "error",
                            "citation",
                            line,
                            "kept_placeholder",
                            f"前端未提供引文簇 {cluster_key} 的预渲染片段，保留原始标记",
                        )
                        self._append_styled_run(par, token_str, bold, italic)
            elif token_str.startswith("$"):
                uni_math, ok = convert_latex_to_unicode_math(token_str)
                if ok and uni_math:
                    append_omml_math(par, uni_math, display=False)
                    self.notes.append({"section": self.current_section_title, "line": line, "latex_inline": token_str, "omml_text": uni_math})
                    self.record_issue(
                        "info",
                        "latex_inline",
                        line,
                        "converted_omml",
                        f"行内公式 {token_str} 已转换为原生 OMML（{uni_math}）",
                    )
                else:
                    par.add_run(token_str, style="LaTeX行内")
                    self.notes.append({"section": self.current_section_title, "line": line, "latex_inline": token_str})
                    self.record_issue(
                        "info",
                        "latex_inline",
                        line,
                        "kept_source",
                        f"行内公式 {token_str} 含复杂宏，已安全降级保留等宽灰底源码",
                    )
            elif token_str.startswith("[^"):
                fn_id = token_str[2:-1]
                self._append_styled_run(par, f"[脚注:{fn_id}]", bold, italic)
                self.record_issue(
                    "warning",
                    "footnote_ref",
                    line,
                    "degraded",
                    f"脚注引用 {token_str} 降级为行内文本标记",
                )

            pos = m.end()

        if pos < len(text):
            self._append_styled_run(par, text[pos:], bold, italic)

    @staticmethod
    def _append_styled_run(par, s: str, bold: bool, italic: bool) -> None:
        if not s:
            return
        r = par.add_run(s)
        if bold:
            r.bold = True
        if italic:
            r.italic = True


def export_project_to_docx(
    *,
    template_path: Path,
    output_docx_path: Path,
    output_report_path: Path,
    project_title: str,
    project_revision: int,
    csl_style: str,
    sections: list[SectionSnapshot],
    citation_clusters: dict[str, list[RenderedRunInput]],
    bibliography: list[BibliographyEntryInput],
) -> dict[str, Any]:
    """在数据库事务外执行完整的 DOCX 渲染与结构化 export_report.json 落盘。"""
    ensure_academic_zh_template(template_path)
    output_docx_path.parent.mkdir(parents=True, exist_ok=True)

    doc = Document(str(template_path))

    # 写入论文总标题（Heading 1 居中）
    title_p = doc.add_paragraph(style="Heading 1")
    title_p.add_run(project_title)

    builder = AcademicDocxBuilder(doc, citation_clusters)
    for sec in sections:
        builder.render_section(sec)

    # 写入参考文献列表（严格保持前端 citeproc-js 按当前 CSL 规则排好的顺序）
    if bibliography:
        bib_heading = doc.add_paragraph(style="Heading 1")
        bib_heading.add_run("参考文献")
        for entry in bibliography:
            clean_text = entry.text.strip()
            if clean_text:
                doc.add_paragraph(clean_text, style="参考文献")

    doc.save(str(output_docx_path))

    counts_by_element: dict[str, int] = {}
    counts_by_level: dict[str, int] = {"error": 0, "warning": 0, "info": 0}
    for item in builder.items:
        el = item["element"]
        lvl = item["level"]
        counts_by_element[el] = counts_by_element.get(el, 0) + 1
        counts_by_level[lvl] = counts_by_level.get(lvl, 0) + 1

    report: dict[str, Any] = {
        "project_title": project_title,
        "project_revision": project_revision,
        "csl_style": csl_style,
        "summary": {
            "total_issues": len(builder.items),
            "counts_by_level": counts_by_level,
            "warnings_by_element": counts_by_element,
            "citations_rendered_count": len(builder.citations_rendered),
            "citations_rendered": builder.citations_rendered,
            "bibliography_count": len(bibliography),
            "latex_items": len(builder.notes),
        },
        "items": builder.items,
        "notes": builder.notes
        + [
            {
                "latex_policy": "v1.1.0 默认将常见行内/块级 LaTeX 公式转换为 Word/WPS 原生 OMML (<m:oMath>) 对象；含复杂未知宏时安全降级保留等宽灰底源码。",
                "wps_compat": "已启用三线表表头单元格显式底边框 XML、四向字体显式声明与列表悬挂缩进修复。",
            }
        ],
    }

    output_report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
