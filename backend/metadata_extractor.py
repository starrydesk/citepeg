"""
CitePeg · 引锚 v1.1.0 — 文献类型与基础书目元数据启发式识别（仅提取可验证特征，绝不凭空编造）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Optional

# 强图书/教材特征词
_BOOK_STRONG_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bISBN(?:-1[03])?\s*[:：]?\s*([0-9Xx][0-9Xx\- ]{8,20})", re.IGNORECASE),
    re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*版"),
    re.compile(r"\b(\d+(?:st|nd|rd|th))\s+ed(?:ition|\.)?\b", re.IGNORECASE),
    re.compile(r"(人民卫生出版社|高等教育出版社|清华大学出版社|北京大学出版社|机械工业出版社|科学出版社|电子工业出版社|化学工业出版社|中国人民大学出版社|商务印书馆|人民教育出版社|国防工业出版社|浙江大学出版社|复旦大学出版社|上海交通大学出版社|西安交通大学出版社|南京大学出版社|武汉大学出版社|[\u4e00-\u9fa5]{2,12}出版社)"),
    re.compile(r"(Press|Publisher|Publishing|Springer|Elsevier|Wiley|O'Reilly|MIT Press|Cambridge University Press|Oxford University Press)", re.IGNORECASE),
]

_BOOK_KEYWORD_RE = re.compile(
    r"(教材|教科书|专著|导论|概论|教程|手册|指南|百科|规划教材|高等学校|普通高等教育|主编|编著|副主编|出版时间|CIP\s*数据|图书在版编目|edition|textbook|monograph|handbook|edited\s+by)",
    re.IGNORECASE,
)

_THESIS_RE = re.compile(
    r"(硕士学位论文|博士学位论文|学位论文|毕业论文|Master['’]s\s+thesis|Ph\.?\s*D\.?\s+(?:thesis|dissertation)|dissertation)",
    re.IGNORECASE,
)

_JOURNAL_STRONG_RE = re.compile(
    r"(\bISSN\s*[:：]?\s*\d{4}-?\d{3}[\dXx]|\bDOI\s*[:：]?\s*10\.\d{4,}|第\s*\d+\s*卷\s*第?\s*\d+\s*期|\bVol\.?\s*\d+|\bJournal\s+of\b|收稿日期|修回日期|基金项目|中图分类号|文章编号|文献标志码)",
    re.IGNORECASE,
)

_ISBN_EXTRACT_RE = re.compile(
    r"\bISBN(?:-1[03])?\s*[:：]?\s*((?:97[89][\- ]?)?(?:\d[\- ]?){9}[\dXx])\b",
    re.IGNORECASE,
)

_EDITION_ZH_RE = re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*版")
_EDITION_EN_RE = re.compile(r"\b(\d+(?:st|nd|rd|th))\s+ed(?:ition|\.)?\b", re.IGNORECASE)

_PUBLISHER_ZH_RE = re.compile(r"([\u4e00-\u9fa5]{2,14}出版社|商务印书馆)")
_PUBLISHER_PLACE_ZH_RE = re.compile(
    r"(北京|上海|天津|重庆|广州|深圳|南京|杭州|武汉|成都|西安|长沙|沈阳|哈尔滨|长春|济南|青岛|合肥|福州|厦门|郑州|昆明|兰州|太原|石家庄|南昌|南宁|贵阳|乌鲁木齐|呼和浩特|海口|银川|西宁|拉萨|香港|台北)\s*[:：]\s*[\u4e00-\u9fa5]{2,14}(?:出版社|商务印书馆)"
)

_EDITOR_ZH_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,4}(?:[\s、,，]+[\u4e00-\u9fa5]{2,4}){0,2})\s*(?:主编|编著|总主编)"
)

_CN_DIGIT_MAP = {
    "一": "1",
    "二": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
    "十": "10",
}


def _normalize_zh_edition(raw: str) -> str:
    s = raw.strip()
    if s.isdigit():
        return f"{s}版"
    if s in _CN_DIGIT_MAP:
        return f"{_CN_DIGIT_MAP[s]}版"
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_DIGIT_MAP:
        return f"1{_CN_DIGIT_MAP[s[1]]}版"
    return f"第{s}版"


@dataclass
class InferredReferenceMetadata:
    ref_type: str = "article-journal"
    edition: str = ""
    publisher: str = ""
    publisher_place: str = ""
    isbn: str = ""
    editors: list[dict[str, str]] = field(default_factory=list)


def infer_reference_metadata(filename: str, sample_text: str) -> InferredReferenceMetadata:
    """
    基于文件名与 PDF 前若干切片文本启发式识别文献类型与基础书目元数据：
    - 优先识别教材/图书（book -> GB/T 7714 `[M]`）、学位论文（thesis -> `[D]`），其余保持 `article-journal`（`[J]`）；
    - 仅提取正则明确命中的版次、出版社、出版地、ISBN、主编，绝不猜测或编造缺失字段。
    """
    combined = f"{filename or ''}\n{sample_text or ''}"
    meta = InferredReferenceMetadata()

    isbn_m = _ISBN_EXTRACT_RE.search(combined)
    if isbn_m:
        meta.isbn = re.sub(r"\s+", "", isbn_m.group(1)).upper()

    ed_zh = _EDITION_ZH_RE.search(combined)
    if ed_zh:
        meta.edition = _normalize_zh_edition(ed_zh.group(1))
    else:
        ed_en = _EDITION_EN_RE.search(combined)
        if ed_en:
            meta.edition = f"{ed_en.group(1)} ed."

    place_m = _PUBLISHER_PLACE_ZH_RE.search(combined)
    if place_m:
        meta.publisher_place = place_m.group(1).strip()

    pub_m = _PUBLISHER_ZH_RE.search(combined)
    if pub_m:
        meta.publisher = pub_m.group(1).strip()

    ed_name_m = _EDITOR_ZH_RE.search(combined)
    if ed_name_m:
        raw_names = re.split(r"[\s、,，]+", ed_name_m.group(1).strip())
        for nm in raw_names:
            clean = nm.strip()
            if 2 <= len(clean) <= 4:
                meta.editors.append({"family": clean[0], "given": clean[1:], "literal": ""})

    # 评分判定文献类型
    book_score = 0
    if meta.isbn:
        book_score += 4
    if meta.edition:
        book_score += 2
    if meta.publisher:
        book_score += 2
    if _BOOK_KEYWORD_RE.search(combined):
        book_score += 2
    if _EDITOR_ZH_RE.search(combined):
        book_score += 2

    journal_score = len(_JOURNAL_STRONG_RE.findall(combined))
    is_thesis = bool(_THESIS_RE.search(combined))

    if is_thesis and book_score < 4:
        meta.ref_type = "thesis"
    elif book_score >= 3 and book_score >= journal_score:
        meta.ref_type = "book"
    elif any(p.search(filename or "") for p in _BOOK_STRONG_PATTERNS[:3]) and journal_score == 0:
        meta.ref_type = "book"
    elif _BOOK_KEYWORD_RE.search(filename or "") and journal_score == 0:
        meta.ref_type = "book"
    else:
        meta.ref_type = "article-journal"

    return meta


def format_ref_type_label(ref_type: Optional[str]) -> str:
    """将 CSL ref_type 映射为中文显示标签与 GB/T 7714 文献类型标识。"""
    t = (ref_type or "article-journal").strip().lower()
    mapping = {
        "article-journal": "期刊论文 [J]",
        "book": "图书/教材 [M]",
        "chapter": "图书析出文献 [M]",
        "thesis": "学位论文 [D]",
        "paper-conference": "会议论文 [C]",
        "report": "报告 [R]",
        "standard": "标准 [S]",
        "webpage": "电子文献 [EB/OL]",
    }
    return mapping.get(t, f"其他 ({t})")
