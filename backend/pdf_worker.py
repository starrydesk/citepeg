"""
CitePeg · 引锚 v1.0.0 — 独立轻量 PDF 解析 Worker 模块（Milestone 2.1 轻量导入边界铁律）：
1. 严格导入隔离：本模块顶层仅依赖 Python 标准库，运行期仅按需 `import pymupdf`（锁定 pymupdf<2）；
   严禁在此模块中导入 FastAPI、SQLAlchemy、Pydantic、Uvicorn、python-docx 或 jieba！
2. PDF 基础资源保护上限：在解析入口强制检查文件物理体积上限（max_file_bytes）与最大页数上限（max_pages），
   超限时在加载页面内容前立即优雅拒绝，防止超大图像/恶意/损坏 PDF 耗尽子进程内存；
3. 复杂版式与双页码还原：保持时序铁律（先提取 Page Labels 与边缘页码候选、再执行 7.5% 页眉页脚去噪）、
   贴边正文保护、页底脚注防串行剥离、跨栏三线表聚合与双栏带状分区阅读顺序还原；
4. 返回页内切块的 `raw_text` 纯字典数据，由已后台预热 jieba 的主进程统一补齐 `segmented_text`。
"""

from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass, field
import gc
import os
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import pymupdf

# 默认资源保护上限（支持通过环境变量微调，便于冒烟与压测覆盖）
DEFAULT_MAX_PDF_BYTES = int(os.environ.get("PAPERPILOT_MAX_PDF_BYTES", str(100 * 1024 * 1024)))
DEFAULT_MAX_PDF_PAGES = int(os.environ.get("PAPERPILOT_MAX_PDF_PAGES", "600"))
DEFAULT_PDF_PARSE_TIMEOUT_SEC = 25.0
MAX_PDF_PARSE_TIMEOUT_SEC = 60.0

FORBIDDEN_WORKER_MODULES = ("fastapi", "sqlalchemy", "jieba", "uvicorn", "docx")


class PdfResourceLimitError(ValueError):
    """PDF 超出大小或页数资源保护上限时抛出的受控异常。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


ROMAN_NUMERAL_RE = re.compile(
    r"^(?:m{0,3})(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$",
    re.IGNORECASE,
)

# 显式带修饰符的边缘页码格式：如 "- 146 -", "- 2 / 12 -", "Page 146", "Page 146 of 160", "p. 146", "第 146 页"
DECORATED_PAGE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^[-—–~·•\s]*(\d{1,5})\s*[/／]\s*\d{1,5}[-—–~·•\s]*$"),
    re.compile(r"^[-—–~·•]+\s*(\d{1,5}|[ivxlcdmIVXLCDM]{1,8})\s*[-—–~·•]+$"),
    re.compile(
        r"^(?:page|p\.?|pp\.?)\s*(\d{1,5}|[ivxlcdmIVXLCDM]{1,8})(?:\s*(?:of|/)\s*\d{1,5})?$",
        re.IGNORECASE,
    ),
    re.compile(r"^第\s*(\d{1,5})\s*页(?:\s*[/／共]\s*\d{1,5}\s*页?)?$"),
]

# 刊头角码模式：如 "146  计算机学报 2026" 或 "计算机学报 2026  146"（排除 1900~2099 年份误判）
CORNER_LEADING_PAGE_RE = re.compile(r"^(\d{1,4})\s{2,}\S+")
CORNER_TRAILING_PAGE_RE = re.compile(r"\S+\s{2,}(\d{1,4})$")

# 页底脚注显式引导特征
FOOTNOTE_PREFIX_RE = re.compile(
    r"^(?:[①②③④⑤⑥⑦⑧⑨⑩*†‡§]|"
    r"(?:注|脚注|基金项目|国家自然科学基金|国家重点研发计划|作者简介|收稿日期|修回日期|通信作者|通讯作者|Footnote|Note)\s*[：:1-9]?|"
    r"\[\d{1,2}\]\s*(?:注|参见|详见|http|Footnote))"
)
NUMBERED_FOOTNOTE_RE = re.compile(r"^(?:\d{1,2}\)|\(\d{1,2}\)|\d{1,2}(?=\s*[^\d.\s]))")

# 通栏图表标题/摘要特征
CAPTION_OR_ABSTRACT_RE = re.compile(
    r"^(?:表\s*\d+|图\s*\d+|Table\s*\d+|Fig(?:ure)?\.?\s*\d+|摘\s*要\s*[：:]?|Abstract\s*[：:.]?|关键词\s*[：:]?|Key\s*words\s*[：:.]?)",
    re.IGNORECASE,
)


@dataclass
class RawParsedPageInfo:
    physical_page: int
    extracted_printed_page: Optional[str]
    extracted_source: str  # "page_label" | "edge_candidate" | "none"
    filtered_header_footer: list[str] = field(default_factory=list)
    paragraph_count: int = 0


@dataclass
class RawParsedChunkItem:
    physical_page: int
    chunk_index: int
    raw_text: str


@dataclass
class RawPdfParseOutput:
    page_count: int
    has_page_labels: bool
    inferred_title: str
    pages: list[RawParsedPageInfo]
    chunks: list[RawParsedChunkItem]


@dataclass
class _RichBlock:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    avg_fontsize: float
    max_fontsize: float
    line_count: int


def join_text_lines(a: str, b: str) -> str:
    """自然衔接同段落相邻两行：西文/数字之间补单个空格，中文之间无缝衔接。"""
    if not a:
        return b
    if not b:
        return a
    if re.search(r"[A-Za-z0-9,.;:)]$", a) and re.match(r"^[A-Za-z0-9(\[]", b):
        return a + " " + b
    return a + b


def clean_text_lines(lines: list[str]) -> str:
    stripped = [ln.strip() for ln in lines if ln and ln.strip()]
    if not stripped:
        return ""
    merged = stripped[0]
    for nxt in stripped[1:]:
        merged = join_text_lines(merged, nxt)
    return re.sub(r"\s+", " ", merged).strip()


def _normalize_edge_signature(text: str) -> str:
    """将边缘文本中的数字归一化为 '#'，用于跨页检测重复刊头与页脚模板。"""
    norm = re.sub(r"\d+", "#", text.strip().lower())
    norm = re.sub(r"\s+", " ", norm)
    return norm


def _is_valid_roman(token: str) -> bool:
    t = token.strip()
    if not t or len(t) > 8:
        return False
    return bool(ROMAN_NUMERAL_RE.fullmatch(t))


def _extract_single_edge_page_candidate(
    text: str,
    x0: float,
    x1: float,
    page_w: float,
    is_footer: bool,
) -> tuple[Optional[str], int]:
    """
    从单条页眉/页脚边缘块文本提取候选印刷页码及置信度评分（0 表示无候选）。
    严防将年份（2020-2035）、卷期号（第49卷 第12期）、ISSN/DOI 误判为页码。
    """
    s = text.strip()
    if not s or len(s) > 90:
        return None, 0

    for pat in DECORATED_PAGE_PATTERNS:
        m = pat.match(s)
        if m:
            cand = m.group(1).strip()
            if cand.isdigit() or _is_valid_roman(cand):
                return cand, (100 if is_footer else 92)

    if re.fullmatch(r"\d{1,5}", s):
        val = int(s)
        if val >= 1:
            if 1990 <= val <= 2035:
                return s, (60 if is_footer else 45)
            return s, (88 if is_footer else 78)

    if _is_valid_roman(s) and len(s) <= 6:
        if is_footer or s.islower():
            return s, (85 if is_footer else 70)

    if not is_footer:
        m_lead = CORNER_LEADING_PAGE_RE.match(s)
        if m_lead and x0 <= page_w * 0.18:
            val = int(m_lead.group(1))
            if val >= 1 and not (1900 <= val <= 2100):
                return str(val), 58
        m_trail = CORNER_TRAILING_PAGE_RE.match(s)
        if m_trail and x1 >= page_w * 0.82:
            val = int(m_trail.group(1))
            if val >= 1 and not (1900 <= val <= 2100):
                return str(val), 58

    return None, 0


def _refine_edge_candidates_across_pages(
    raw_candidates: list[tuple[Optional[str], int]],
) -> list[Optional[str]]:
    n = len(raw_candidates)
    nums: list[Optional[int]] = []
    for cand, _conf in raw_candidates:
        if cand is not None and cand.isdigit():
            nums.append(int(cand))
        else:
            nums.append(None)

    final_pages: list[Optional[str]] = []
    for idx, (cand, conf) in enumerate(raw_candidates):
        if cand is None or conf <= 0:
            final_pages.append(None)
            continue
        if conf >= 75:
            final_pages.append(cand)
            continue
        cur_num = nums[idx]
        is_sequential = False
        if cur_num is not None:
            if idx > 0 and nums[idx - 1] is not None and cur_num == nums[idx - 1] + 1:
                is_sequential = True
            if idx + 1 < n and nums[idx + 1] is not None and cur_num + 1 == nums[idx + 1]:
                is_sequential = True
        final_pages.append(cand if is_sequential else None)

    return final_pages


def _extract_rich_blocks(page: pymupdf.Page) -> list[_RichBlock]:
    page_dict = page.get_text("dict")
    result: list[_RichBlock] = []

    for blk in page_dict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        raw_lines = blk.get("lines", [])
        if not raw_lines:
            continue

        parsed_lines: list[tuple[float, float, float, float, str, float]] = []
        for ln in raw_lines:
            spans = ln.get("spans", [])
            if not spans:
                continue
            parts: list[str] = []
            weighted_size = 0.0
            char_total = 0
            for sp in spans:
                t = sp.get("text", "")
                if not t:
                    continue
                parts.append(t)
                sz = float(sp.get("size", 10.0) or 10.0)
                c_len = len(t.strip()) or 1
                weighted_size += sz * c_len
                char_total += c_len
            line_txt = "".join(parts).strip()
            if not line_txt:
                continue
            bx0, by0, bx1, by1 = ln.get("bbox", blk.get("bbox", (0, 0, 0, 0)))
            avg_sz = (weighted_size / char_total) if char_total > 0 else 10.0
            parsed_lines.append((float(bx0), float(by0), float(bx1), float(by1), line_txt, avg_sz))

        if not parsed_lines:
            continue

        parsed_lines.sort(key=lambda item: (round(item[1], 1), item[0]))

        sub_groups: list[list[tuple[float, float, float, float, str, float]]] = [[parsed_lines[0]]]
        for cur_ln in parsed_lines[1:]:
            prev_ln = sub_groups[-1][-1]
            prev_h = max(prev_ln[3] - prev_ln[1], 7.0)
            vertical_gap = cur_ln[1] - prev_ln[3]
            size_diff = abs(cur_ln[5] - prev_ln[5])
            starts_footnote = bool(FOOTNOTE_PREFIX_RE.match(cur_ln[4]))
            same_row_far_x = abs(cur_ln[1] - prev_ln[1]) <= 3.5 and (cur_ln[0] - prev_ln[2]) > 24.0

            if same_row_far_x or starts_footnote or vertical_gap > prev_h * 0.85 or size_diff > 1.5:
                sub_groups.append([cur_ln])
            else:
                sub_groups[-1].append(cur_ln)

        for grp in sub_groups:
            gx0 = min(x[0] for x in grp)
            gy0 = min(x[1] for x in grp)
            gx1 = max(x[2] for x in grp)
            gy1 = max(x[3] for x in grp)
            txt = clean_text_lines([x[4] for x in grp])
            if not txt:
                continue
            avg_fs = sum(x[5] for x in grp) / len(grp)
            max_fs = max(x[5] for x in grp)
            result.append(
                _RichBlock(
                    x0=gx0,
                    y0=gy0,
                    x1=gx1,
                    y1=gy1,
                    text=txt,
                    avg_fontsize=avg_fs,
                    max_fontsize=max_fs,
                    line_count=len(grp),
                )
            )

    return result


def _estimate_dominant_body_fontsize(all_pages_blocks: list[list[_RichBlock]]) -> float:
    buckets: dict[float, int] = {}
    for p_blocks in all_pages_blocks:
        for b in p_blocks:
            if len(b.text) < 12:
                continue
            rounded = round(b.avg_fontsize * 2.0) / 2.0
            buckets[rounded] = buckets.get(rounded, 0) + len(b.text)
    if not buckets:
        return 10.0
    return max(buckets.items(), key=lambda kv: kv[1])[0]


def _detect_page_horizontal_rules(
    page: pymupdf.Page,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    h = float(page.rect.height)
    w = float(page.rect.width)
    mid_x = w / 2.0
    cross_col_rules: list[tuple[float, float, float]] = []
    left_footnote_rules: list[tuple[float, float, float]] = []

    with contextlib.suppress(Exception):
        for dr in page.get_drawings():
            rect = dr.get("rect")
            if rect is None:
                continue
            rx0, ry0, rx1, ry1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
            rw = rx1 - rx0
            rh = abs(ry1 - ry0)
            if rh > 3.5 or rw < w * 0.10:
                continue
            y_mid = (ry0 + ry1) / 2.0
            if y_mid <= h * 0.088 or y_mid >= h * 0.912:
                continue
            if rx0 < mid_x - 35.0 and rx1 > mid_x + 35.0 and rw >= w * 0.50:
                cross_col_rules.append((y_mid, rx0, rx1))
            elif y_mid >= h * 0.68 and rx0 <= w * 0.22 and rx1 <= mid_x + 15.0 and (w * 0.10 <= rw <= w * 0.46):
                left_footnote_rules.append((y_mid, rx0, rx1))

    cross_col_rules.sort(key=lambda r: r[0])
    left_footnote_rules.sort(key=lambda r: r[0])
    return cross_col_rules, left_footnote_rules


def _is_footnote_block(
    blk: _RichBlock,
    page_h: float,
    page_w: float,
    body_fontsize: float,
    footnote_rule_y: Optional[float],
) -> bool:
    if blk.y0 < page_h * 0.65:
        return False
    cand, conf = _extract_single_edge_page_candidate(blk.text, blk.x0, blk.x1, page_w, is_footer=True)
    if cand is not None and conf >= 75 and len(blk.text.strip()) <= 18:
        return False

    if FOOTNOTE_PREFIX_RE.match(blk.text):
        return True

    is_smaller_font = blk.avg_fontsize <= (body_fontsize - 0.8)
    if footnote_rule_y is not None and blk.y0 >= footnote_rule_y - 2.0 and blk.x1 <= (page_w / 2.0 + 20.0):
        if is_smaller_font or NUMBERED_FOOTNOTE_RE.match(blk.text):
            return True

    if blk.y0 >= page_h * 0.80 and is_smaller_font and NUMBERED_FOOTNOTE_RE.match(blk.text):
        return True

    return False


def _is_protected_edge_body_block(
    blk: _RichBlock,
    is_header_zone: bool,
    repeated_edge_sigs: set[str],
    page_w: float,
    body_fontsize: float,
    adjacent_body_blocks: list[_RichBlock],
) -> bool:
    sig = _normalize_edge_signature(blk.text)
    if sig in repeated_edge_sigs:
        return False

    cand, conf = _extract_single_edge_page_candidate(
        blk.text, blk.x0, blk.x1, page_w, is_footer=(not is_header_zone)
    )
    if cand is not None and conf >= 55:
        return False

    font_close_to_body = abs(blk.avg_fontsize - body_fontsize) <= 0.85
    has_sentence_punct = bool(re.search(r"[。！？；.!?;]", blk.text))
    if font_close_to_body and (blk.line_count >= 2 or (len(blk.text) >= 32 and has_sentence_punct)):
        return True

    if not is_header_zone and font_close_to_body and len(blk.text) >= 14:
        blk_cx = (blk.x0 + blk.x1) / 2.0
        mid_x = page_w / 2.0
        for prev in adjacent_body_blocks:
            prev_cx = (prev.x0 + prev.x1) / 2.0
            same_col = (blk_cx < mid_x) == (prev_cx < mid_x)
            gap = blk.y0 - prev.y1
            line_h = max((prev.y1 - prev.y0) / max(prev.line_count, 1), 10.0)
            if same_col and 0.0 <= gap <= line_h * 1.45 and abs(prev.x0 - blk.x0) <= 28.0:
                return True

    return False


def _extract_cross_column_table_zones(
    blocks: list[_RichBlock],
    cross_col_rules: list[tuple[float, float, float]],
    page_w: float,
) -> list[tuple[float, float]]:
    zones: list[tuple[float, float]] = []
    mid_x = page_w / 2.0

    if len(cross_col_rules) >= 2:
        cluster_ys = [cross_col_rules[0][0]]
        for y_val, _rx0, _rx1 in cross_col_rules[1:]:
            if y_val - cluster_ys[-1] <= 260.0:
                cluster_ys.append(y_val)
            else:
                if len(cluster_ys) >= 2 and (cluster_ys[-1] - cluster_ys[0]) >= 18.0:
                    zones.append((cluster_ys[0] - 4.0, cluster_ys[-1] + 4.0))
                cluster_ys = [y_val]
        if len(cluster_ys) >= 2 and (cluster_ys[-1] - cluster_ys[0]) >= 18.0:
            zones.append((cluster_ys[0] - 4.0, cluster_ys[-1] + 4.0))

    sorted_blks = sorted(blocks, key=lambda b: (b.y0, b.x0))
    row_clusters: list[list[_RichBlock]] = []
    for b in sorted_blks:
        if b.line_count > 2 or (b.x1 - b.x0) > page_w * 0.52:
            continue
        cy = (b.y0 + b.y1) / 2.0
        if row_clusters:
            last_cy = sum((x.y0 + x.y1) / 2.0 for x in row_clusters[-1]) / len(row_clusters[-1])
            if abs(cy - last_cy) <= 4.5:
                row_clusters[-1].append(b)
                continue
        row_clusters.append([b])

    grid_rows: list[tuple[float, float]] = []
    for r_blks in row_clusters:
        if len(r_blks) >= 3:
            min_x = min(x.x0 for x in r_blks)
            max_x = max(x.x1 for x in r_blks)
            has_mid_cell = any(abs(((x.x0 + x.x1) / 2.0) - mid_x) <= page_w * 0.14 for x in r_blks)
            if min_x < mid_x - 50.0 and max_x > mid_x + 50.0 and has_mid_cell:
                grid_rows.append((min(x.y0 for x in r_blks), max(x.y1 for x in r_blks)))

    if len(grid_rows) >= 2:
        g_start, g_end = grid_rows[0]
        count = 1
        for gy0, gy1 in grid_rows[1:]:
            if gy0 - g_end <= 28.0:
                g_end = max(g_end, gy1)
                count += 1
            else:
                if count >= 2:
                    zones.append((g_start - 2.0, g_end + 2.0))
                g_start, g_end = gy0, gy1
                count = 1
        if count >= 2:
            zones.append((g_start - 2.0, g_end + 2.0))

    if not zones:
        return []

    zones.sort(key=lambda z: z[0])
    merged: list[tuple[float, float]] = [zones[0]]
    for z0, z1 in zones[1:]:
        prev0, prev1 = merged[-1]
        if z0 <= prev1 + 6.0:
            merged[-1] = (min(prev0, z0), max(prev1, z1))
        else:
            merged.append((z0, z1))
    return merged


def _format_table_zone_blocks(table_blocks: list[_RichBlock]) -> _RichBlock:
    sorted_cells = sorted(table_blocks, key=lambda b: ((b.y0 + b.y1) / 2.0, b.x0))
    rows: list[list[_RichBlock]] = []
    for cell in sorted_cells:
        cy = (cell.y0 + cell.y1) / 2.0
        if rows:
            prev_cy = sum((c.y0 + c.y1) / 2.0 for c in rows[-1]) / len(rows[-1])
            if abs(cy - prev_cy) <= 5.5:
                rows[-1].append(cell)
                continue
        rows.append([cell])

    row_strings: list[str] = []
    for r in rows:
        r.sort(key=lambda c: c.x0)
        if len(r) == 1:
            row_strings.append(r[0].text)
        else:
            row_strings.append(" | ".join(c.text for c in r))

    return _RichBlock(
        x0=min(c.x0 for c in table_blocks),
        y0=min(c.y0 for c in table_blocks),
        x1=max(c.x1 for c in table_blocks),
        y1=max(c.y1 for c in table_blocks),
        text="\n".join(row_strings),
        avg_fontsize=sum(c.avg_fontsize for c in table_blocks) / len(table_blocks),
        max_fontsize=max(c.max_fontsize for c in table_blocks),
        line_count=len(row_strings),
    )


def _merge_column_blocks_into_paragraphs(blocks: list[_RichBlock]) -> list[str]:
    if not blocks:
        return []
    ordered = sorted(blocks, key=lambda b: (b.y0, b.x0))
    merged_paras: list[str] = []
    cur = ordered[0]
    cur_text = cur.text
    prev_y0, prev_y1, prev_fs = cur.y0, cur.y1, cur.avg_fontsize

    for nxt in ordered[1:]:
        prev_line_h = max((prev_y1 - prev_y0) / max(cur.line_count, 1), 8.5)
        nxt_line_h = max((nxt.y1 - nxt.y0) / max(nxt.line_count, 1), 8.5)
        line_h = min(prev_line_h, nxt_line_h)
        gap = nxt.y0 - prev_y1
        is_heading_change = abs(nxt.avg_fontsize - prev_fs) > 1.2
        is_table_text = " | " in cur_text or " | " in nxt.text

        if not is_table_text and not is_heading_change and gap <= line_h * 0.55:
            cur_text = join_text_lines(cur_text, nxt.text)
        else:
            merged_paras.append(cur_text)
            cur_text = nxt.text
        cur = nxt
        prev_y0, prev_y1, prev_fs = nxt.y0, nxt.y1, nxt.avg_fontsize

    merged_paras.append(cur_text)
    return merged_paras


def _split_oversized_paragraph(para: str, max_chars: int) -> list[str]:
    if len(para) <= max_chars:
        return [para]
    sentences = re.split(r"(?<=[。！？；.!?;])\s*|\n+", para)
    pieces: list[str] = []
    buf = ""
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if not buf:
            buf = sent
        elif len(buf) + 1 + len(sent) <= max_chars:
            sep = "\n" if " | " in sent else (" " if re.match(r"^[A-Za-z0-9]", sent) else "")
            buf = buf + sep + sent
        else:
            pieces.append(buf)
            buf = sent
    if buf:
        pieces.append(buf)
    return pieces or [para]


def extract_pdf_layout_raw(
    pdf_path: str | Path,
    *,
    max_chunk_chars: int = 320,
    header_ratio: float = 0.075,
    footer_ratio: float = 0.925,
    max_file_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> RawPdfParseOutput:
    """
    轻量纯提取核心函数（零 jieba / FastAPI / SQLAlchemy 依赖）：
    - 在解析入口校验文件物理大小上限与最大页数上限；
    - 提取双页码、去噪页眉页脚、还原双栏/通栏/表格/脚注并生成页内切块 `raw_text`。
    """
    path_obj = Path(pdf_path)
    if not path_obj.is_file():
        raise FileNotFoundError(f"PDF 文件不存在: {path_obj}")

    actual_bytes = path_obj.stat().st_size
    if actual_bytes <= 0:
        raise ValueError("PDF 文件为空 (0 Bytes)")
    if max_file_bytes > 0 and actual_bytes > max_file_bytes:
        limit_mb = round(max_file_bytes / (1024 * 1024), 2)
        actual_mb = round(actual_bytes / (1024 * 1024), 2)
        raise PdfResourceLimitError(
            "PDF_TOO_LARGE",
            f"PDF 文件大小 ({actual_mb} MB) 超过解析保护上限 ({limit_mb} MB)",
        )

    import pymupdf  # 延迟在解析子进程内按需加载 pymupdf<2

    doc = pymupdf.open(str(path_obj))
    try:
        if getattr(doc, "is_encrypted", False) and getattr(doc, "needs_pass", False):
            raise ValueError("PDF 文档受密码加密保护，无法解析文本")

        total_pages = len(doc)
        if total_pages <= 0:
            raise ValueError("PDF 文档不包含任何有效页面 (page_count=0)")
        if max_pages > 0 and total_pages > max_pages:
            raise PdfResourceLimitError(
                "PDF_TOO_MANY_PAGES",
                f"PDF 总页数 ({total_pages} 页) 超过单文档解析保护上限 ({max_pages} 页)",
            )

        has_explicit_labels = bool(doc.get_page_labels())

        all_pages_raw_blocks: list[list[_RichBlock]] = []
        explicit_labels: list[Optional[str]] = []
        raw_edge_page_candidates: list[tuple[Optional[str], int]] = []
        edge_sig_page_sets: dict[str, set[int]] = {}

        for idx in range(total_pages):
            page = doc[idx]
            h = float(page.rect.height)
            w = float(page.rect.width)
            r_blocks = _extract_rich_blocks(page)
            all_pages_raw_blocks.append(r_blocks)

            if has_explicit_labels:
                lbl = (page.get_label() or "").strip()
                explicit_labels.append(lbl if lbl else None)
            else:
                explicit_labels.append(None)

            best_cand: Optional[str] = None
            best_conf = 0
            for b in r_blocks:
                in_top_edge = b.y1 <= h * 0.090
                in_bot_edge = b.y0 >= h * 0.910
                if not (in_top_edge or in_bot_edge):
                    continue
                sig = _normalize_edge_signature(b.text)
                if sig:
                    edge_sig_page_sets.setdefault(sig, set()).add(idx + 1)
                cand, conf = _extract_single_edge_page_candidate(
                    b.text, b.x0, b.x1, w, is_footer=in_bot_edge
                )
                if cand is not None and conf > best_conf:
                    best_cand = cand
                    best_conf = conf

            raw_edge_page_candidates.append((best_cand, best_conf))

        repeated_edge_sigs = {
            sig for sig, pset in edge_sig_page_sets.items() if len(pset) >= 2 and total_pages >= 2
        }
        refined_edge_pages = _refine_edge_candidates_across_pages(raw_edge_page_candidates)
        body_fontsize = _estimate_dominant_body_fontsize(all_pages_raw_blocks)

        parsed_pages: list[RawParsedPageInfo] = []
        parsed_chunks: list[RawParsedChunkItem] = []
        chunk_idx = 0
        inferred_title = ""

        for idx in range(total_pages):
            phys_page = idx + 1
            page = doc[idx]
            h = float(page.rect.height)
            w = float(page.rect.width)
            mid_x = w / 2.0
            header_cut = h * header_ratio
            footer_cut = h * footer_ratio

            if explicit_labels[idx] is not None:
                ext_printed = explicit_labels[idx]
                ext_source = "page_label"
            elif refined_edge_pages[idx] is not None:
                ext_printed = refined_edge_pages[idx]
                ext_source = "edge_candidate"
            else:
                ext_printed = None
                ext_source = "none"

            cross_col_rules, left_fn_rules = _detect_page_horizontal_rules(page)
            footnote_rule_y = left_fn_rules[0][0] if left_fn_rules else None

            r_blocks = all_pages_raw_blocks[idx]
            interior_blocks = [b for b in r_blocks if b.y1 > header_cut and b.y0 < footer_cut]

            filtered_hf: list[str] = []
            body_candidates: list[_RichBlock] = []
            footnote_blocks: list[_RichBlock] = []

            for b in r_blocks:
                if _is_footnote_block(b, h, w, body_fontsize, footnote_rule_y):
                    footnote_blocks.append(b)
                    continue

                if b.y1 <= header_cut:
                    if _is_protected_edge_body_block(
                        b, True, repeated_edge_sigs, w, body_fontsize, interior_blocks
                    ):
                        body_candidates.append(b)
                    else:
                        filtered_hf.append(b.text)
                    continue

                if b.y0 >= footer_cut:
                    if _is_protected_edge_body_block(
                        b, False, repeated_edge_sigs, w, body_fontsize, interior_blocks
                    ):
                        body_candidates.append(b)
                    else:
                        filtered_hf.append(b.text)
                    continue

                body_candidates.append(b)

            if idx == 0 and body_candidates and not inferred_title:
                top_candidates = [b for b in body_candidates if b.y0 <= h * 0.40 and len(b.text) >= 4]
                if top_candidates:
                    best_title_blk = max(top_candidates, key=lambda b: (round(b.max_fontsize, 1), -b.y0))
                    inferred_title = best_title_blk.text[:200]

            table_zones = _extract_cross_column_table_zones(body_candidates, cross_col_rules, w)
            non_table_blocks: list[_RichBlock] = []
            synthesized_table_blocks: list[_RichBlock] = []

            if table_zones:
                expanded_zones: list[tuple[float, float]] = []
                for zy0, zy1 in table_zones:
                    new_y0 = zy0
                    for cb in body_candidates:
                        if CAPTION_OR_ABSTRACT_RE.match(cb.text) and cb.y1 <= zy0 + 2.0 and zy0 - cb.y1 <= 48.0:
                            new_y0 = min(new_y0, cb.y0 - 1.0)
                    expanded_zones.append((new_y0, zy1))
                table_zones = expanded_zones
                zone_buckets: list[list[_RichBlock]] = [[] for _ in table_zones]
                for b in body_candidates:
                    cy = (b.y0 + b.y1) / 2.0
                    matched_z = -1
                    for z_idx, (zy0, zy1) in enumerate(table_zones):
                        if zy0 <= cy <= zy1:
                            matched_z = z_idx
                            break
                    if matched_z >= 0:
                        zone_buckets[matched_z].append(b)
                    else:
                        non_table_blocks.append(b)
                for bucket in zone_buckets:
                    if bucket:
                        synthesized_table_blocks.append(_format_table_zone_blocks(bucket))
            else:
                non_table_blocks = body_candidates

            full_blocks: list[_RichBlock] = list(synthesized_table_blocks)
            col_blocks: list[_RichBlock] = []

            for b in non_table_blocks:
                bw = b.x1 - b.x0
                bx_center = (b.x0 + b.x1) / 2.0
                crosses_mid = (b.x0 < mid_x - 18.0 and b.x1 > mid_x + 18.0) or (bw > w * 0.55)
                is_centered_caption_or_heading = abs(bx_center - mid_x) <= 22.0 and (
                    CAPTION_OR_ABSTRACT_RE.match(b.text) is not None or b.max_fontsize >= body_fontsize + 2.2
                )
                if crosses_mid or is_centered_caption_or_heading:
                    full_blocks.append(b)
                else:
                    col_blocks.append(b)

            right_all = [b for b in col_blocks if (b.x0 + b.x1) / 2.0 >= mid_x]
            ordered_paragraphs: list[str] = []

            if not right_all and not synthesized_table_blocks:
                ordered_paragraphs.extend(_merge_column_blocks_into_paragraphs(full_blocks + col_blocks))
            else:
                full_blocks.sort(key=lambda b: (b.y0, b.x0))
                bands: list[tuple[float, float, Optional[_RichBlock]]] = []
                prev_y = -1.0
                for fb in full_blocks:
                    bands.append((prev_y, fb.y0, fb))
                    prev_y = max(prev_y, fb.y1)
                bands.append((prev_y, h + 10.0, None))

                used_col_indices: set[int] = set()
                for y_min, y_max, anchor_fb in bands:
                    left_band: list[_RichBlock] = []
                    right_band: list[_RichBlock] = []
                    for c_idx, cb in enumerate(col_blocks):
                        if c_idx in used_col_indices:
                            continue
                        cy = (cb.y0 + cb.y1) / 2.0
                        if y_min <= cy < y_max or (anchor_fb is None and cy >= y_min):
                            used_col_indices.add(c_idx)
                            cx = (cb.x0 + cb.x1) / 2.0
                            if cx < mid_x:
                                left_band.append(cb)
                            else:
                                right_band.append(cb)
                    ordered_paragraphs.extend(_merge_column_blocks_into_paragraphs(left_band))
                    ordered_paragraphs.extend(_merge_column_blocks_into_paragraphs(right_band))
                    if anchor_fb is not None:
                        ordered_paragraphs.append(anchor_fb.text)

            if footnote_blocks:
                footnote_paras = _merge_column_blocks_into_paragraphs(footnote_blocks)
                ordered_paragraphs.extend(footnote_paras)

            parsed_pages.append(
                RawParsedPageInfo(
                    physical_page=phys_page,
                    extracted_printed_page=ext_printed,
                    extracted_source=ext_source,
                    filtered_header_footer=filtered_hf,
                    paragraph_count=len(ordered_paragraphs),
                )
            )

            buf = ""
            for raw_para in ordered_paragraphs:
                for para in _split_oversized_paragraph(raw_para, max_chunk_chars):
                    if not buf:
                        buf = para
                    elif len(buf) + 1 + len(para) <= max_chunk_chars:
                        buf = buf + "\n" + para
                    else:
                        parsed_chunks.append(
                            RawParsedChunkItem(
                                physical_page=phys_page,
                                chunk_index=chunk_idx,
                                raw_text=buf,
                            )
                        )
                        chunk_idx += 1
                        buf = para
            if buf:
                parsed_chunks.append(
                    RawParsedChunkItem(
                        physical_page=phys_page,
                        chunk_index=chunk_idx,
                        raw_text=buf,
                    )
                )
                chunk_idx += 1

        if not inferred_title:
            inferred_title = path_obj.stem

        return RawPdfParseOutput(
            page_count=total_pages,
            has_page_labels=has_explicit_labels,
            inferred_title=inferred_title,
            pages=parsed_pages,
            chunks=parsed_chunks,
        )
    finally:
        doc.close()


def worker_ping_and_audit() -> dict[str, Any]:
    """
    由 ProcessPoolExecutor 在子进程内执行：
    1. 返回当前 worker 子进程真实 PID，以便主进程立即调用 AssignProcessToJobObject 绑定；
    2. 审计子进程 sys.modules，确保未重复导入 FastAPI、SQLAlchemy 或 jieba。
    """
    forbidden_loaded = [
        mod
        for mod in FORBIDDEN_WORKER_MODULES
        if mod in sys.modules or any(k.startswith(f"{mod}.") for k in sys.modules)
    ]
    return {
        "pid": os.getpid(),
        "forbidden_loaded": forbidden_loaded,
    }


def worker_parse_pdf_task(
    pdf_path: str,
    max_chunk_chars: int = 320,
    max_file_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
    simulate_hang_sec: float = 0.0,
    simulate_crash: bool = False,
) -> dict[str, Any]:
    """
    在独立轻量子进程中执行的任务入口（纯可 pickle 参数与纯 dict 返回值）。
    """
    if simulate_crash:
        # 模拟底层 C 扩展崩溃导致 worker 进程非正常退出，触发父进程 BrokenProcessPool 自愈分支
        os._exit(99)

    if simulate_hang_sec > 0:
        time.sleep(simulate_hang_sec)

    try:
        raw_out = extract_pdf_layout_raw(
            pdf_path,
            max_chunk_chars=max_chunk_chars,
            max_file_bytes=max_file_bytes,
            max_pages=max_pages,
        )
        forbidden_loaded = [
            mod
            for mod in FORBIDDEN_WORKER_MODULES
            if mod in sys.modules or any(k.startswith(f"{mod}.") for k in sys.modules)
        ]
        return {
            "ok": True,
            "worker_pid": os.getpid(),
            "forbidden_loaded": forbidden_loaded,
            "output": asdict(raw_out),
        }
    except PdfResourceLimitError as exc:
        err_code, err_msg = exc.code, exc.message
        del exc
        gc.collect()
        return {
            "ok": False,
            "limit_code": err_code,
            "error_type": "PdfResourceLimitError",
            "error": err_msg,
        }
    except Exception as exc:  # noqa: BLE001
        err_type, err_msg = type(exc).__name__, str(exc)
        del exc
        gc.collect()
        return {
            "ok": False,
            "limit_code": None,
            "error_type": err_type,
            "error": err_msg,
        }
