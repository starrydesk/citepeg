"""
CitePeg v1.0.0 — Milestone 3-B AI 流式写作、后台托管并发状态机、独立 Draft Buffer 与事务转正模块

严格复用并落地 PoC #6 全部实测铁律：
1. 独立 Draft Buffer 与重启恢复：
   - AI 生成内容严格落入 `ai_writing_tasks` 表，绝不直接覆盖 `sections` 正文；
   - 客户端 `fetch` 断连仅注销当前订阅队列（零内存泄漏），绝不误杀后台生成协程；
   - 支持无客户端字符/字节 offset 的原子快照 + 单调递增 `seq` 续传（首帧必发 `event: snapshot`，后续仅发 `seq > snapshot_seq` 的 `delta`）；
   - 支持 `request_id` 并发雷群幂等防重（payload hash 不一致返回 409）与不可逆终态机（`running` -> `completed` / `failed` / `cancelled`）；
   - 未采纳的 Draft Buffer 持久化于 SQLite，重启软件后重开项目直接恢复显示。
2. SQLite 事务铁律：
   - 严禁跨本地检索或 LLM 网络请求持有 `BEGIN IMMEDIATE` 写事务；
   - 流式增量持久化采用 75 ms（位于 50–100 ms 区间）批量合写短事务节流，终态收敛强制原子落盘。
3. `project_revision` 精确边界：
   - 创建任务、流式合写 Draft Buffer、取消、失败、丢弃草稿、启动恢复**绝不递增** `project_revision`；
   - **仅在草稿采纳事务成功转正时递增一次（+1）**。
4. 选区冲突保护、引用防丢与 `[@ev:E001]` 事务转正：
   - 选区锚点同时校验 `prefix_context` + `selected_text` + `suffix_context` + `at_start` / `at_end` 边界标志与多处重复歧义，冲突一律 409 拦截，绝不自动合并；
   - 引用扫描采用非贪婪防吞噬正则 `\[@(?:ref|ev)(?:[^\[\]\n\r]*\]|[^\s\[\]]*)`，拦截残缺标记、遗漏既有引用、重复复用 `occ_id` 及幻觉引用/证据；
   - 检索层 `STRONG` 与 `WEAK` 候选一并传给 LLM，当 LLM 判定「证据不足」时拦截引用生成并提取友好补证方向引导；
   - 采纳时在单个 `BEGIN IMMEDIATE` 短事务内将 `[@ev:E001]` 转正为正式 `[@ref:pref_id#occ_id]` 与双页码 `CitationLocator`（无印刷页时严格保持 `None` 不污染引文），任意环节失败整事务原子回滚，确保零孤儿记录。
"""

from __future__ import annotations

import asyncio
from collections import Counter
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, AsyncIterator, Final, Optional
import uuid

from fastapi import HTTPException
from sqlalchemy import select, update

from backend.byok_adapter import (
    BoundByokCredentials,
    ByokConfigManager,
    ByokError,
    ByokHttpClientAdapter,
    install_byok_log_redaction,
    redact_sensitive_text,
)
from backend.database import DatabaseManager
from backend.models import (
    AiTaskEvidence,
    AiWritingTask,
    CitationLocator,
    Project,
    ProjectReference,
    ReferencePage,
    Section,
)
from backend.query_expander import AsyncExpansionCoordinator
from backend.retriever import ProjectLocalRetriever
from backend.schemas import (
    AiAdoptRequest,
    AiAdoptResponse,
    AiAnchorPayload,
    AiEvidenceOut,
    AiGenerateRequest,
    AiTaskSnapshotOut,
    AiTaskStatusId,
    AiWriteModeId,
    HitTierId,
    LocatorOut,
    PromotedEvidenceOut,
    RetrievalTierId,
    SearchHitOut,
    SectionOut,
)

install_byok_log_redaction()
logger = logging.getLogger("paperpilot.ai_writer")

# 流式持久化批量合写节流窗口：75 ms（严格满足 50–100 ms 规范区间）
DRAFT_FLUSH_INTERVAL_SEC: Final[float] = 0.075

# 不可逆终态集合：running -> completed | failed | cancelled
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset({"completed", "failed", "cancelled"})

# 引用与临时证据正则（严格沿用 PoC #6 坑点 #2 修复后的非贪婪防吞噬正则）
VALID_REF_RE = re.compile(r"\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]")
VALID_EV_RE = re.compile(r"\[@ev:([A-Za-z0-9_-]+)\]")
# 闭括号分支严禁跨越 '[' 或换行符，防止未闭合残缺标记吞噬后文合法引用
ANY_MARKER_RE = re.compile(r"\[@(?:ref|ev)(?:[^\[\]\n\r]*\]|[^\s\[\]]*)")

# 识别 LLM 输出「证据不足」前缀或标签
INSUFFICIENT_PREFIX_RE = re.compile(
    r"^\s*(?:[#>*\-]+\s*)?(?:\*\*|__)?\s*"
    r"(?:【\s*证据不足\s*】|\[\s*证据不足\s*\]|\[\s*INSUFFICIENT_EVIDENCE\s*\]|"
    r"INSUFFICIENT_EVIDENCE\s*[:：\-—]?|证据不足\s*[:：\-—，。,\n])"
    r"\s*(?:\*\*|__)?\s*",
    re.IGNORECASE,
)
INSUFFICIENT_INLINE_TAG_RE = re.compile(
    r"(?:【\s*证据不足\s*】|\[\s*INSUFFICIENT_EVIDENCE\s*\])",
    re.IGNORECASE,
)


def _generate_unique_occ_id(avoid: set[str]) -> str:
    """生成符合 M1/PoC #1 规范 (`o` + 8位十六进制) 且与项目现有全部 occ_id 零冲突的唯一标识。"""
    while True:
        cand = f"o{uuid.uuid4().hex[:8]}"
        if cand not in avoid:
            avoid.add(cand)
            return cand


def locate_anchor(current_content: str, anchor: AiAnchorPayload) -> dict[str, Any]:
    """
    基于「原始 Markdown 选区 + 前后文上下文 + at_start/at_end 起止边界」的精确唯一匹配定位：
    - 支持划词替换（`selected_text != ""`）与光标处插入（`selected_text == ""`）；
    - 检测到多处重复匹配歧义、选区被改、紧邻上下文被改或文首/文尾边界破坏时一律拒绝自动合并。
    """
    selected = anchor.selected_text
    prefix = anchor.prefix_context
    suffix = anchor.suffix_context
    at_start = bool(anchor.at_start)
    at_end = bool(anchor.at_end)

    needle = f"{prefix}{selected}{suffix}"
    if not needle:
        if at_start and at_end:
            if current_content == "":
                return {"ok": True, "span_start": 0, "span_end": 0, "matches": 1}
            return {
                "ok": False,
                "code": "CONFLICT_CONTEXT_MODIFIED",
                "matches": 0,
                "message": "原空白章节在生成期间已被写入新内容，拒绝自动合并。",
            }
        return {
            "ok": False,
            "code": "CONFLICT_EMPTY_ANCHOR",
            "matches": 0,
            "message": "选区与前后文上下文均为空，无法安全定位写入位置。",
        }

    positions: list[int] = []
    start = 0
    while True:
        idx = current_content.find(needle, start)
        if idx == -1:
            break
        valid_start = (not at_start) or (prefix != "") or (idx == 0)
        valid_end = (not at_end) or (suffix != "") or (idx + len(needle) == len(current_content))
        if valid_start and valid_end:
            positions.append(idx)
        start = idx + 1

    if len(positions) == 1:
        pos = positions[0]
        span_start = pos + len(prefix)
        span_end = span_start + len(selected)
        return {
            "ok": True,
            "span_start": span_start,
            "span_end": span_end,
            "matches": 1,
        }

    if len(positions) > 1:
        return {
            "ok": False,
            "code": "CONFLICT_AMBIGUOUS_MATCH",
            "matches": len(positions),
            "message": f"目标位置及上下文在当前正文中存在 {len(positions)} 处相同匹配，拒绝猜测替换，请重新选择后再试。",
        }

    if selected and selected in current_content:
        return {
            "ok": False,
            "code": "CONFLICT_CONTEXT_MODIFIED",
            "matches": 0,
            "message": "原选区紧邻的前后文上下文（或起止边界）已被修改，拒绝自动合并。",
        }
    if not selected:
        return {
            "ok": False,
            "code": "CONFLICT_CONTEXT_MODIFIED",
            "matches": 0,
            "message": "原光标处紧邻的前后文上下文已被修改，拒绝自动合并。",
        }
    return {
        "ok": False,
        "code": "CONFLICT_SELECTION_MODIFIED",
        "matches": 0,
        "message": "原选区正文在生成期间已被修改或删除，拒绝自动合并。",
    }


def analyze_citations(
    orig_selected: str,
    draft_text: str,
    known_evidences: dict[str, AiTaskEvidence],
) -> dict[str, Any]:
    """
    校验原选区与草稿中的正式引用 `[@ref:pref_id#occ_id]` 及临时证据 `[@ev:E001]`：
    - 捕获未闭合或格式残缺的损坏标记（不吞噬后文合法引用）；
    - 检测原选区已有正式引用是否遗漏；
    - 拦截重复复用同一 `occ_id`；
    - 拦截 AI 凭空伪造的未知 `[@ref:...]` 或不在本任务候选集内的 `[@ev:...]`.
    """
    orig_refs = [m.group(0) for m in VALID_REF_RE.finditer(orig_selected)]
    orig_ref_counts = Counter(orig_refs)
    orig_ref_set = set(orig_refs)

    malformed: list[str] = []
    valid_draft_refs: list[str] = []
    valid_draft_evs: list[str] = []

    for m in ANY_MARKER_RE.finditer(draft_text):
        token = m.group(0)
        if VALID_REF_RE.fullmatch(token):
            valid_draft_refs.append(token)
        elif VALID_EV_RE.fullmatch(token):
            valid_draft_evs.append(token)
        else:
            malformed.append(token)

    draft_ref_counts = Counter(valid_draft_refs)
    draft_ref_set = set(valid_draft_refs)

    missing_refs = sorted(orig_ref_set - draft_ref_set)
    hallucinated_refs = sorted(draft_ref_set - orig_ref_set)
    duplicate_occ_refs = sorted(
        ref for ref, cnt in draft_ref_counts.items() if cnt > max(1, orig_ref_counts.get(ref, 0))
    )

    hallucinated_evs: list[str] = []
    valid_ev_ids: list[str] = []
    for ev_token in valid_draft_evs:
        ev_m = VALID_EV_RE.fullmatch(ev_token)
        assert ev_m is not None
        ev_id = ev_m.group(1)
        if ev_id not in known_evidences:
            hallucinated_evs.append(ev_token)
        else:
            valid_ev_ids.append(ev_id)

    return {
        "orig_refs": sorted(orig_ref_set),
        "draft_refs": sorted(draft_ref_set),
        "missing_refs": missing_refs,
        "malformed_refs": malformed,
        "hallucinated_refs": hallucinated_refs,
        "duplicate_occ_refs": duplicate_occ_refs,
        "hallucinated_evidences": sorted(set(hallucinated_evs)),
        "valid_ev_ids": valid_ev_ids,
    }


def evaluate_insufficient_evidence_output(
    raw_draft: str,
    *,
    retrieval_tier: str,
    topic_hint: str,
) -> tuple[bool, Optional[str], str]:
    """
    解析 LLM 终态文本是否判定为「证据不足」：
    - 若判定为「证据不足」，彻底剥离任何意外残留的 `[@ev:...]` / `[@ref:...]` 标记，确保零非法引用；
    - 提取或补齐友好的补证方向建议（提示缺失哪类证据或建议补充什么方向的文献，避免生硬报错）。
    """
    stripped = (raw_draft or "").strip()
    if not stripped:
        return False, None, raw_draft

    # 兼容 JSON 格式拒答（如 {"insufficient_evidence": true, "guidance": "..."}）
    if stripped.startswith("{") and stripped.endswith("}"):
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(stripped)
            if isinstance(obj, dict) and (
                obj.get("insufficient_evidence") is True
                or str(obj.get("status") or "").upper() == "INSUFFICIENT_EVIDENCE"
            ):
                raw_guide = str(
                    obj.get("missing_evidence_guidance")
                    or obj.get("guidance")
                    or obj.get("reason")
                    or ""
                ).strip()
                clean_guide = ANY_MARKER_RE.sub("", raw_guide).strip()
                if len(clean_guide) < 6:
                    clean_guide = _build_default_missing_guidance(retrieval_tier, topic_hint)
                return True, clean_guide, f"【证据不足】{clean_guide}"

    m_prefix = INSUFFICIENT_PREFIX_RE.match(stripped)
    has_inline_tag = INSUFFICIENT_INLINE_TAG_RE.search(stripped) is not None
    is_exact_short = stripped in ("证据不足", "【证据不足】", "[INSUFFICIENT_EVIDENCE]", "INSUFFICIENT_EVIDENCE")

    if not (m_prefix or has_inline_tag or is_exact_short):
        return False, None, raw_draft

    if m_prefix:
        body = stripped[m_prefix.end() :].strip()
    else:
        body = INSUFFICIENT_INLINE_TAG_RE.sub("", stripped).strip()

    # 严防模型在解释“为什么某条候选证据不相关”时顺手写出 [@ev:E001] 导致误生成引用
    clean_body = ANY_MARKER_RE.sub("", body)
    clean_body = re.sub(r"\s{2,}", " ", clean_body).strip(" ：:—-")
    if len(clean_body) < 6:
        clean_body = _build_default_missing_guidance(retrieval_tier, topic_hint)

    clean_draft_display = f"【证据不足】{clean_body}"
    return True, clean_body, clean_draft_display


# 常见写作指令套话，在自动构造检索词（用户留空 retrieval_query）时剥离，避免稀释 IDF 覆盖率误触发 WEAK 拒答
_PROMPT_BOILERPLATE_RE = re.compile(
    r"(请结合项目文献证据|请结合本地文献|请根据提供的文献|请根据上述文献|请结合文献|"
    r"撰写或润色当前学术段落|撰写|润色|改写|扩写|总结|综述|说明需补充哪类文献|"
    r"若证据支持请标注对应证据引用|若证据不足请说明需补充哪类文献|标注引用|带引用|"
    r"不要使用多余寒暄|用学术语言|学术化|段落|当前|内容|以下|关于|方面|研究一下|一下)"
)


def derive_auto_retrieval_query(prompt: str, selected_text: str) -> str:
    """当用户未手动填写检索词时，从指令和选区提取精简核心词，避免长套话稀释 IDF 覆盖率。"""
    cleaned_prompt = _PROMPT_BOILERPLATE_RE.sub(" ", prompt or "")
    cleaned_prompt = re.sub(r"[，。；：、！？,.!?;:（）()\[\]【】\"'“”‘’]+", " ", cleaned_prompt)
    cleaned_prompt = re.sub(r"\s+", " ", cleaned_prompt).strip()

    cleaned_sel = re.sub(r"\[@(?:ref|ev):[^\]]+\]", " ", selected_text or "")
    cleaned_sel = re.sub(r"\s+", " ", cleaned_sel).strip()[:120]

    if cleaned_prompt and cleaned_sel:
        return f"{cleaned_prompt} {cleaned_sel}"[:240].strip()
    if cleaned_prompt:
        return cleaned_prompt[:240].strip()
    if cleaned_sel:
        return cleaned_sel[:240].strip()
    return (prompt or "").strip()[:120]


def _build_default_missing_guidance(
    retrieval_tier: str,
    topic_hint: str,
    *,
    query_was_auto_derived: bool = False,
) -> str:
    short_topic = re.sub(r"\s+", " ", (topic_hint or "当前论点")).strip()[:42]
    if retrieval_tier == "NONE":
        hint_q = (
            "（提示：您留空了「检索证据关键词」，系统自动提取的关键词未命中切片；可在输入框手动填写 2～4 个核心术语重试。）"
            if query_was_auto_derived
            else "（请确认左侧文献库已导入并解析包含该主题的 PDF。）"
        )
        return (
            f"当前项目文献库未检索到与「{short_topic}」相关的文献切片（这并非 API Key 或网络故障）。"
            f"建议先导入该研究方向的论文/教材 PDF，或缩短并精炼检索词后重试。{hint_q}"
        )
    if query_was_auto_derived:
        return (
            f"当前检索词为留空后自动提取（命中分级：{retrieval_tier}），长指令可能稀释了关键词匹配度导致候选片段不足以支撑「{short_topic}」。"
            "这并非 API Key 或网络故障：建议在「检索证据关键词」手动输入 2～4 个核心术语后再生成，或补充直接论述该主题的文献。"
        )
    return (
        f"当前本地文献检索到的候选片段（分级：{retrieval_tier}）不足以直接支撑「{short_topic}」的核心论断（这并非 API Key 或网络故障）。"
        "建议补充包含该主题直接实验数据、方法定义或权威结论方向的文献，或调整检索关键词。"
    )


# P1: 常见 AI 元话语开场/结尾/注释行拦截正则（仅在非证据不足模式下剥离）
_META_OPENING_LINE_RE = re.compile(
    r"^\s*(?:好的|当然|没问题|明白了|收到|下面|以下|根据您提供|基于您提供|结合您提供|作为(?:一个)?\s*AI|"
    r"我已(?:为您)?|这里(?:是|为)|以下是(?:为您)?(?:撰写|改写|润色|整理|生成))"
    r"[^。\n]{0,80}(?:[:：。！!]\s*)$"
)
_META_CLOSING_LINE_RE = re.compile(
    r"^\s*(?:如需|如果您?(?:需要|希望|还有)|希望(?:以上|这[段篇])|说明[:：]|注[:：]|备注[:：]|【(?:说明|备注|提示|注)】)"
    r"[^\n]{0,160}$"
)
_META_INLINE_PREFIX_RE = re.compile(
    r"^\s*(?:以下是(?:为您)?(?:撰写|改写|润色|整理|生成)的(?:学术)?(?:段落|内容|正文|版本)?[:：]\s*|"
    r"改写后(?:的(?:段落|内容|正文))?[:：]\s*|"
    r"润色后(?:的(?:段落|内容|正文))?[:：]\s*|"
    r"好的[，,。！!]?\s*)"
)


def strip_meta_discourse(text: str) -> tuple[str, list[str]]:
    """
    P1: 剥离混入正文草稿的 AI 元话语（寒暄开场、改写说明、结尾客套等），保留学术正文与引用标记。
    返回 (清洗后正文, 被剥离的元话语片段列表)。
    """
    if not text or not text.strip():
        return text, []

    removed: list[str] = []
    lines = text.splitlines()

    # 1. 剥离首部独立元话语行
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and _META_OPENING_LINE_RE.match(lines[0]):
        removed.append(lines.pop(0).strip())
        while lines and not lines[0].strip():
            lines.pop(0)

    # 2. 剥离首行行内元话语前缀
    if lines:
        m_pre = _META_INLINE_PREFIX_RE.match(lines[0])
        if m_pre:
            removed.append(m_pre.group(0).strip())
            lines[0] = lines[0][m_pre.end() :].lstrip()

    # 3. 剥离尾部独立元话语/备注行
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and _META_CLOSING_LINE_RE.match(lines[-1]):
        removed.append(lines.pop().strip())
        while lines and not lines[-1].strip():
            lines.pop()

    cleaned = "\n".join(lines).strip()
    # 安全兜底：若整段都被误删为空，则保留原文不破坏用户输出
    if not cleaned:
        return text, []
    return cleaned, removed


def compute_overlap_metrics(
    draft_text: str,
    evidences: list[Any],
    *,
    ngram_size: int = 8,
    high_ratio_threshold: float = 0.25,
    high_contiguous_threshold: int = 13,
) -> dict[str, Any]:
    """
    P1: 计算草稿与候选证据切片的局部 n-gram 重合率与最长连续重合字数，提示潜在逐字搬用/查重风险。
    """
    def _normalize_for_overlap(s: str) -> str:
        s = ANY_MARKER_RE.sub("", s or "")
        s = re.sub(r"[\s，。；：、！？,.!?;:（）()\[\]【】\"'“”‘’—\-·]+", "", s)
        return s.lower()

    norm_draft = _normalize_for_overlap(draft_text)
    if len(norm_draft) < ngram_size or not evidences:
        return {
            "max_overlap_ratio": 0.0,
            "max_contiguous_chars": 0,
            "flagged_ev_id": None,
            "overlap_warning": None,
        }

    draft_ngrams = {
        norm_draft[i : i + ngram_size]
        for i in range(len(norm_draft) - ngram_size + 1)
    }
    max_ratio = 0.0
    max_contig = 0
    flagged_ev_id: Optional[str] = None

    for ev in evidences:
        snippet = getattr(ev, "quote_snippet", None)
        if snippet is None and isinstance(ev, dict):
            snippet = ev.get("quote_snippet", "")
        ev_id = getattr(ev, "ev_id", None)
        if ev_id is None and isinstance(ev, dict):
            ev_id = ev.get("ev_id")
        norm_ev = _normalize_for_overlap(str(snippet or ""))
        if len(norm_ev) < ngram_size:
            continue

        ev_ngrams = {
            norm_ev[i : i + ngram_size]
            for i in range(len(norm_ev) - ngram_size + 1)
        }
        hit_count = len(draft_ngrams & ev_ngrams)
        ratio = hit_count / max(len(draft_ngrams), 1)

        # 快速最长连续重合估算（从匹配的 ngram 出发向右延伸）
        contig = 0
        for i in range(len(norm_draft) - ngram_size + 1):
            sub = norm_draft[i : i + ngram_size]
            if sub in ev_ngrams:
                pos = norm_ev.find(sub)
                while pos != -1:
                    k = ngram_size
                    while (
                        i + k < len(norm_draft)
                        and pos + k < len(norm_ev)
                        and norm_draft[i + k] == norm_ev[pos + k]
                    ):
                        k += 1
                    if k > contig:
                        contig = k
                    pos = norm_ev.find(sub, pos + 1)

        if ratio > max_ratio or contig > max_contig:
            if ratio > max_ratio:
                max_ratio = ratio
            if contig > max_contig:
                max_contig = contig
            flagged_ev_id = str(ev_id) if ev_id else flagged_ev_id

    warning: Optional[str] = None
    if max_contig >= high_contiguous_threshold or max_ratio >= high_ratio_threshold:
        ev_label = f" [{flagged_ev_id}]" if flagged_ev_id else ""
        warning = (
            f"查重风险提示：与候选文献{ev_label}存在连续 {max_contig} 字重合"
            f"（局部 {ngram_size}-gram 重合率 {max_ratio * 100:.1f}%），建议进一步用自己语言重组改写。"
        )

    return {
        "max_overlap_ratio": round(max_ratio, 4),
        "max_contiguous_chars": int(max_contig),
        "flagged_ev_id": flagged_ev_id if warning else None,
        "overlap_warning": warning,
    }


def build_grounded_writing_messages(
    *,
    prompt: str,
    anchor: AiAnchorPayload,
    retrieval_query: str,
    retrieval_tier: str,
    evidences: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """构造带本地 `STRONG` + `WEAK` 候选证据上下文与友好拒答引导规范的学术写作 Prompt。"""
    orig_refs = sorted({m.group(0) for m in VALID_REF_RE.finditer(anchor.selected_text)})
    system_lines = [
        "你是 CitePeg · 引锚 本地优先学术论文写作助手。请严格遵循证据溯源与引用完整性规范：",
        "1. 仔细核对下方提供的本地候选文献证据（包含 STRONG 强匹配与 WEAK 可能匹配片段）是否能够真实支撑用户的写作论点或指令。",
        "2. 若候选证据足以支撑论点：直接输出学术正文 Markdown（不要包裹代码块或多余寒暄），并在引用某条候选证据的论断末尾严格使用 `[@ev:E001]` 格式标注（仅允许使用候选列表中真实存在的证据 ID，如 `[@ev:E001]`、`[@ev:E002]`；绝不编造不存在的证据 ID 或 `[@ref:...]`）。",
        "3. 若用户写作指令需要文献证据支撑，但候选证据为空（NONE）或现有候选证据均与论点无关/不足以支撑论断：请必须以 `【证据不足】` 开头，严禁输出任何 `[@ev:...]` 或伪造引用，并用 1～3 句话友好提示当前文献库缺失哪类关键证据、建议补充什么研究方向的学术文献。",
        "4. 严禁输出任何元话语（如“好的”、“以下是改写内容：”、“说明：”、“注：”或“如需进一步修改请告知”），仅输出可直接插入论文的正文。",
        "5. 原创改写约束：严格禁止连续 13 字及以上逐字照搬文献切片原文；必须综合多个片段，使用自己的学术表达重组句式与术语衔接（除标准专有名词/法规条文/公式数值外）。",
    ]
    if orig_refs:
        system_lines.append(
            f"6. 原选区中已包含正式引用标记：{', '.join(orig_refs)}。若你是在润色或改写原选区，必须原样且按唯一计数保留这些既有 `[@ref:...]` 标记，不得遗漏、篡改或重复复制同一个 `#occ_id`。"
        )
    else:
        system_lines.append("6. 严禁自行生成任何形如 `[@ref:...]` 的标记。")

    ev_lines: list[str] = []
    if not evidences:
        ev_lines.append(f"【本地检索状态：{retrieval_tier}（无候选文献切片）】")
    else:
        ev_lines.append(f"【本地检索状态：{retrieval_tier} · 共 {len(evidences)} 条候选证据片段】")
        for ev in evidences:
            yr = f" ({ev['ref_year']})" if ev.get("ref_year") else ""
            prt_str = f"印刷页 p.{ev['printed_page']}" if ev.get("printed_page") else "印刷页未确认"
            tier_lbl = "STRONG/强匹配" if ev["hit_tier"] == "STRONG" else "WEAK/可能匹配"
            ev_lines.append(
                f"- [{ev['ev_id']}] ({tier_lbl}) 《{ev['ref_title']}》{yr} [PDF p.{ev['physical_page']} / {prt_str}]:\n"
                f"  {ev['quote_snippet']}"
            )

    user_parts = [
        f"写作指令：{prompt.strip()}",
    ]
    if retrieval_query.strip():
        user_parts.append(f"关联检索词：{retrieval_query.strip()}")
    if anchor.selected_text:
        user_parts.append(f"当前待改写/扩写的选区原文：\n{anchor.selected_text}")
    else:
        ctx_preview = f"{anchor.prefix_context}【光标插入位置】{anchor.suffix_context}"
        user_parts.append(f"当前光标上下文：\n{ctx_preview}")
    user_parts.append("候选文献证据列表：\n" + "\n".join(ev_lines))

    return [
        {"role": "system", "content": "\n".join(system_lines)},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


@dataclass
class _AiTaskRuntime:
    task_id: str
    project_id: str
    section_id: str
    request_id: str
    mode: AiWriteModeId
    base_version: int
    anchor: AiAnchorPayload
    prompt: str
    retrieval_query: str
    retrieval_tier: RetrievalTierId
    evidences: list[AiEvidenceOut]
    created_at: float
    status: AiTaskStatusId = "running"
    terminal_reason: Optional[str] = None
    error_detail: Optional[str] = None
    draft_text: str = ""
    seq: int = 0
    insufficient_evidence: bool = False
    missing_evidence_guidance: Optional[str] = None
    flushed_seq: int = 0
    last_db_flush_mono: float = 0.0
    pending_flush_handle: Optional[asyncio.TimerHandle] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    subscribers: set[asyncio.Queue[Optional[dict[str, Any]]]] = field(default_factory=set)
    bg_task: Optional[asyncio.Task[None]] = None


class AiWritingCoordinator:
    """
    M3-B 进程级 AI 流式写作任务协调器：
    - 后台协程托管生成流，与客户端 HTTP 请求生命周期解耦；
    - 75 ms（50–100 ms）批量合写短事务节流落盘；
    - 全程严格守护 `project_revision` 精确边界与 `[@ev:E001]` 单事务转正原子性。
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        retriever: ProjectLocalRetriever,
        expansion_coordinator: AsyncExpansionCoordinator,
        byok_config: ByokConfigManager,
        byok_http: ByokHttpClientAdapter,
        flush_interval_sec: float = DRAFT_FLUSH_INTERVAL_SEC,
    ) -> None:
        self.db = db
        self.retriever = retriever
        self.expansion_coordinator = expansion_coordinator
        self.byok_config = byok_config
        self.byok_http = byok_http
        self.flush_interval_sec = max(0.05, min(0.10, float(flush_interval_sec)))
        self._registry_lock = asyncio.Lock()
        self._runtimes: dict[str, _AiTaskRuntime] = {}
        self.llm_calls_total: int = 0
        self.llm_calls_by_request: dict[str, int] = {}
        self.db_flush_batches_total: int = 0

    def recover_interrupted_tasks_on_startup(self) -> int:
        """
        启动自检：将上次进程退出时仍处于 `running` 的未完成任务收敛至 `cancelled` (`interrupted_by_restart`)，
        完整保留其最后一次节流落盘的 `draft_text`，且**绝不递增 `project_revision`**。
        已完成 (`completed`) 或已取消 (`cancelled`) 且未采纳的 Draft Buffer 原样保留供重开项目直接恢复。
        """
        now = time.time()
        with self.db.immediate_session() as session:
            res = session.execute(
                update(AiWritingTask)
                .where(AiWritingTask.status == "running")
                .values(
                    status="cancelled",
                    terminal_reason="interrupted_by_restart",
                    updated_at=now,
                )
            )
            return int(res.rowcount or 0)

    @staticmethod
    def compute_payload_hash(project_id: str, req: AiGenerateRequest) -> str:
        canonical = json.dumps(
            {
                "project_id": project_id,
                "section_id": req.section_id,
                "mode": req.mode,
                "base_version": req.base_version,
                "anchor": req.anchor.model_dump(),
                "prompt": req.prompt,
                "use_local_evidence": req.use_local_evidence,
                "retrieval_query": (req.retrieval_query or "").strip(),
                "pref_id": req.pref_id,
                "top_k_evidences": req.top_k_evidences,
                "multi_section_outline": [s.strip() for s in req.multi_section_outline if s.strip()],
                "enable_query_expansion": req.enable_query_expansion,
                "expander_provider": req.expander_provider,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def start_or_attach(
        self,
        *,
        project_id: str,
        req: AiGenerateRequest,
    ) -> tuple[str, bool]:
        """
        幂等创建或附着流式写作任务（支持 20+ 并发相同 `request_id` 雷群零重入）：
        - 任何本地检索与 BYOK 凭据解析均在 SQLite 写事务外执行；
        - 写事务仅执行毫秒级元数据插入，且绝不触碰 `project_revision`。
        """
        payload_hash = self.compute_payload_hash(project_id, req)

        async with self._registry_lock:
            # 1. 短事务检查项目/章节存在性与 request_id 幂等记录（微秒级）
            existing_task_id = await asyncio.to_thread(
                self._check_existing_or_validate_target_sync,
                project_id=project_id,
                req=req,
                payload_hash=payload_hash,
            )
            if existing_task_id is not None:
                return existing_task_id, False

            # 2. 校验 BYOK 凭据已配置（在创建任务前同步快速校验，避免无模型配置产生空任务）
            try:
                creds = self.byok_config.resolve_bound_credentials_for_call()
            except ByokError as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail={
                        "code": exc.code,
                        "message": redact_sensitive_text(exc.message),
                    },
                ) from None

            # 3. 在任何写事务外执行本地只读检索（同时保留 STRONG 与 WEAK 候选传给 LLM！）
            effective_query = ""
            retrieval_tier: RetrievalTierId = "NONE"
            search_hits: list[SearchHitOut] = []
            if req.use_local_evidence:
                outline_topics = [
                    s.strip() for s in (req.multi_section_outline or []) if s and s.strip()
                ]
                raw_q = (req.retrieval_query or "").strip()
                if not raw_q:
                    raw_q = derive_auto_retrieval_query(req.prompt, req.anchor.selected_text)
                effective_query = raw_q[:512]

                if outline_topics:
                    # P2: 多小节分轮检索（按每个小节独立召回并全局去重，突破单次 5 条切片限制）
                    per_sec_k = max(3, min(8, (req.top_k_evidences + len(outline_topics) - 1) // len(outline_topics) + 2))
                    merged_hits: list[SearchHitOut] = []
                    seen_chunks: set[str] = set()
                    best_tier: RetrievalTierId = "NONE"
                    for topic in outline_topics:
                        sec_q = f"{topic} {raw_q}".strip()[:256] if raw_q and raw_q not in topic else topic[:256]
                        sec_resp = await self.retriever.search_project(
                            project_id=project_id,
                            query=sec_q,
                            top_k=per_sec_k,
                            pref_id=req.pref_id,
                            enable_query_expansion=req.enable_query_expansion,
                            expander_provider=req.expander_provider,
                            timeout_ms=2000.0,
                            coordinator=self.expansion_coordinator,
                        )
                        if sec_resp.retrieval_tier == "STRONG":
                            best_tier = "STRONG"
                        elif sec_resp.retrieval_tier == "WEAK" and best_tier == "NONE":
                            best_tier = "WEAK"
                        for h in sec_resp.hits:
                            if h.chunk_id not in seen_chunks:
                                seen_chunks.add(h.chunk_id)
                                merged_hits.append(h)
                    retrieval_tier = best_tier
                    search_hits = merged_hits[: req.top_k_evidences]
                    effective_query = " | ".join(outline_topics)[:512]
                elif effective_query:
                    srch_resp = await self.retriever.search_project(
                        project_id=project_id,
                        query=effective_query,
                        top_k=req.top_k_evidences,
                        pref_id=req.pref_id,
                        enable_query_expansion=req.enable_query_expansion,
                        expander_provider=req.expander_provider,
                        timeout_ms=2000.0,
                        coordinator=self.expansion_coordinator,
                    )
                    retrieval_tier = srch_resp.retrieval_tier
                    search_hits = list(srch_resp.hits[: req.top_k_evidences])

            evidence_dicts: list[dict[str, Any]] = []
            evidence_outs: list[AiEvidenceOut] = []
            for idx, hit in enumerate(search_hits, start=1):
                ev_id = f"E{idx:03d}"
                clean_prt = (
                    hit.printed_page.strip()
                    if hit.printed_page is not None and hit.printed_page.strip()
                    else None
                )
                snippet = re.sub(r"\s+", " ", hit.raw_text).strip()[:420]
                ev_dict = {
                    "ev_id": ev_id,
                    "chunk_id": hit.chunk_id,
                    "pref_id": hit.pref_id,
                    "ref_title": hit.ref_title,
                    "ref_year": hit.ref_year,
                    "physical_page": int(hit.physical_page),
                    "printed_page": clean_prt,
                    "hit_tier": hit.hit_tier,
                    "orig_coverage": float(hit.orig_coverage),
                    "quote_snippet": snippet,
                }
                evidence_dicts.append(ev_dict)
                evidence_outs.append(AiEvidenceOut(**ev_dict))

            # 4. 毫秒级短写事务登记 running 任务与候选证据快照（绝不递增 project_revision！）
            task_id = f"task_{uuid.uuid4().hex[:12]}"
            now = time.time()
            await asyncio.to_thread(
                self._insert_new_task_sync,
                task_id=task_id,
                project_id=project_id,
                req=req,
                payload_hash=payload_hash,
                effective_query=effective_query,
                retrieval_tier=retrieval_tier,
                evidences=evidence_dicts,
                now=now,
            )

            runtime = _AiTaskRuntime(
                task_id=task_id,
                project_id=project_id,
                section_id=req.section_id,
                request_id=req.request_id,
                mode=req.mode,
                base_version=req.base_version,
                anchor=req.anchor,
                prompt=req.prompt,
                retrieval_query=effective_query,
                retrieval_tier=retrieval_tier,
                evidences=evidence_outs,
                created_at=now,
                last_db_flush_mono=time.monotonic(),
            )
            self._runtimes[task_id] = runtime
            self.llm_calls_total += 1
            self.llm_calls_by_request[req.request_id] = (
                self.llm_calls_by_request.get(req.request_id, 0) + 1
            )

            messages = build_grounded_writing_messages(
                prompt=req.prompt,
                anchor=req.anchor,
                retrieval_query=effective_query,
                retrieval_tier=retrieval_tier,
                evidences=evidence_dicts,
            )
            runtime.bg_task = asyncio.create_task(
                self._run_llm_stream_job(
                    runtime=runtime,
                    creds=creds,
                    messages=messages,
                    timeout_ms=req.timeout_ms,
                )
            )
            return task_id, True

    def _check_existing_or_validate_target_sync(
        self,
        *,
        project_id: str,
        req: AiGenerateRequest,
        payload_hash: str,
    ) -> Optional[str]:
        with self.db.immediate_session() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise HTTPException(status_code=404, detail={"code": "PROJECT_NOT_FOUND"})
            sec = session.get(Section, req.section_id)
            if sec is None or sec.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "SECTION_NOT_FOUND"})
            if req.pref_id is not None:
                ref = session.get(ProjectReference, req.pref_id)
                if ref is None or ref.project_id != project_id:
                    raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

            existing = session.scalars(
                select(AiWritingTask).where(AiWritingTask.request_id == req.request_id)
            ).first()
            if existing is not None:
                if existing.project_id != project_id or existing.payload_hash != payload_hash:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "IDEMPOTENCY_PAYLOAD_MISMATCH",
                            "message": "相同 request_id 但请求体参数不一致，拒绝复用。",
                        },
                    )
                return existing.task_id
            return None

    def _insert_new_task_sync(
        self,
        *,
        task_id: str,
        project_id: str,
        req: AiGenerateRequest,
        payload_hash: str,
        effective_query: str,
        retrieval_tier: str,
        evidences: list[dict[str, Any]],
        now: float,
    ) -> None:
        with self.db.immediate_session() as session:
            # 新发起的 Draft Buffer 自动取代同项目此前已结束但未采纳的旧草稿，防止采纳新草稿后旧历史草稿“诈尸”弹出
            session.execute(
                update(AiWritingTask)
                .where(
                    AiWritingTask.project_id == project_id,
                    AiWritingTask.adopted == 0,
                    AiWritingTask.dismissed == 0,
                    AiWritingTask.status != "running",
                )
                .values(dismissed=1, updated_at=now)
            )
            session.add(
                AiWritingTask(
                    task_id=task_id,
                    project_id=project_id,
                    section_id=req.section_id,
                    request_id=req.request_id,
                    payload_hash=payload_hash,
                    mode=req.mode,
                    base_version=req.base_version,
                    anchor_json=json.dumps(req.anchor.model_dump(), ensure_ascii=False),
                    prompt=req.prompt,
                    retrieval_query=effective_query,
                    retrieval_tier=retrieval_tier,
                    status="running",
                    terminal_reason=None,
                    error_detail=None,
                    draft_text="",
                    seq=0,
                    insufficient_evidence=0,
                    missing_evidence_guidance=None,
                    adopted=0,
                    dismissed=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            for ev in evidences:
                session.add(
                    AiTaskEvidence(
                        task_id=task_id,
                        ev_id=ev["ev_id"],
                        chunk_id=ev["chunk_id"],
                        pref_id=ev["pref_id"],
                        ref_title=ev["ref_title"],
                        ref_year=ev["ref_year"],
                        physical_page=ev["physical_page"],
                        printed_page=ev["printed_page"],
                        hit_tier=ev["hit_tier"],
                        orig_coverage=ev["orig_coverage"],
                        quote_snippet=ev["quote_snippet"],
                    )
                )

    def _flush_draft_progress_sync(self, task_id: str, draft_text: str, seq: int) -> bool:
        """
        50–100 ms 批量合写短事务：仅当任务仍为 `running` 且 `seq` 单调前进时更新 Draft Buffer，
        绝不跨网络请求持锁，且绝不递增 `project_revision`。
        """
        with self.db.immediate_session() as session:
            res = session.execute(
                update(AiWritingTask)
                .where(
                    AiWritingTask.task_id == task_id,
                    AiWritingTask.status == "running",
                    AiWritingTask.seq < seq,
                )
                .values(
                    draft_text=draft_text,
                    seq=seq,
                    updated_at=time.time(),
                )
            )
            return bool(res.rowcount and res.rowcount > 0)

    async def _flush_if_dirty(self, runtime: _AiTaskRuntime) -> None:
        async with runtime.lock:
            runtime.pending_flush_handle = None
            if runtime.status in TERMINAL_STATUSES or runtime.seq <= runtime.flushed_seq:
                return
            snap_text = runtime.draft_text
            snap_seq = runtime.seq
            runtime.flushed_seq = snap_seq
            runtime.last_db_flush_mono = time.monotonic()

        wrote = await asyncio.to_thread(
            self._flush_draft_progress_sync,
            runtime.task_id,
            snap_text,
            snap_seq,
        )
        if wrote:
            self.db_flush_batches_total += 1

    async def _append_delta(self, runtime: _AiTaskRuntime, delta: str) -> None:
        if not delta:
            return
        should_flush_now = False
        snap_text = ""
        snap_seq = 0

        async with runtime.lock:
            if runtime.status in TERMINAL_STATUSES:
                return
            runtime.seq += 1
            runtime.draft_text += delta
            snap_seq = runtime.seq
            snap_text = runtime.draft_text

            event_payload = {"event": "delta", "data": {"seq": snap_seq, "text": delta}}
            for q in list(runtime.subscribers):
                q.put_nowait(event_payload)

            now_mono = time.monotonic()
            elapsed = now_mono - runtime.last_db_flush_mono
            if elapsed >= self.flush_interval_sec:
                if runtime.pending_flush_handle is not None:
                    runtime.pending_flush_handle.cancel()
                    runtime.pending_flush_handle = None
                runtime.flushed_seq = snap_seq
                runtime.last_db_flush_mono = now_mono
                should_flush_now = True
            elif runtime.pending_flush_handle is None:
                delay = max(0.01, self.flush_interval_sec - elapsed)
                loop = asyncio.get_running_loop()
                runtime.pending_flush_handle = loop.call_later(
                    delay,
                    lambda: asyncio.create_task(self._flush_if_dirty(runtime)),
                )

        if should_flush_now:
            wrote = await asyncio.to_thread(
                self._flush_draft_progress_sync,
                runtime.task_id,
                snap_text,
                snap_seq,
            )
            if wrote:
                self.db_flush_batches_total += 1

    def _finalize_task_sync(
        self,
        *,
        task_id: str,
        status: AiTaskStatusId,
        terminal_reason: str,
        error_detail: Optional[str],
        final_text: str,
        final_seq: int,
        insufficient_evidence: bool,
        missing_evidence_guidance: Optional[str],
    ) -> bool:
        """原子终态落盘：`WHERE status == 'running'` 从数据库层锁死终态不可逆性，绝不触碰 `project_revision`。"""
        with self.db.immediate_session() as session:
            res = session.execute(
                update(AiWritingTask)
                .where(
                    AiWritingTask.task_id == task_id,
                    AiWritingTask.status == "running",
                )
                .values(
                    status=status,
                    terminal_reason=terminal_reason,
                    error_detail=error_detail,
                    draft_text=final_text,
                    seq=final_seq,
                    insufficient_evidence=1 if insufficient_evidence else 0,
                    missing_evidence_guidance=missing_evidence_guidance,
                    updated_at=time.time(),
                )
            )
            return bool(res.rowcount and res.rowcount > 0)

    async def _finalize(
        self,
        runtime: _AiTaskRuntime,
        *,
        status: AiTaskStatusId,
        terminal_reason: str,
        error_detail: Optional[str] = None,
    ) -> bool:
        async with runtime.lock:
            if runtime.status in TERMINAL_STATUSES:
                return False
            if runtime.pending_flush_handle is not None:
                runtime.pending_flush_handle.cancel()
                runtime.pending_flush_handle = None

            insuff = False
            guidance: Optional[str] = None
            final_text = runtime.draft_text
            effective_reason = terminal_reason

            if status == "completed":
                insuff, guidance, cleaned_display = evaluate_insufficient_evidence_output(
                    final_text,
                    retrieval_tier=runtime.retrieval_tier,
                    topic_hint=runtime.retrieval_query or runtime.prompt,
                )
                if insuff:
                    final_text = cleaned_display
                    effective_reason = "insufficient_evidence"
                else:
                    final_text, _stripped_meta = strip_meta_discourse(final_text)

            runtime.status = status
            runtime.terminal_reason = effective_reason
            runtime.error_detail = error_detail
            runtime.draft_text = final_text
            runtime.insufficient_evidence = insuff
            runtime.missing_evidence_guidance = guidance
            final_seq = runtime.seq

            await asyncio.to_thread(
                self._finalize_task_sync,
                task_id=runtime.task_id,
                status=status,
                terminal_reason=effective_reason,
                error_detail=error_detail,
                final_text=final_text,
                final_seq=final_seq,
                insufficient_evidence=insuff,
                missing_evidence_guidance=guidance,
            )
            self.db_flush_batches_total += 1

            digest = hashlib.sha256(final_text.encode("utf-8")).hexdigest()
            done_payload = {
                "event": "done",
                "data": {
                    "task_id": runtime.task_id,
                    "request_id": runtime.request_id,
                    "status": status,
                    "terminal_reason": effective_reason,
                    "error_detail": error_detail,
                    "seq": final_seq,
                    "draft_text": final_text,
                    "draft_length": len(final_text),
                    "draft_text_sha256": digest,
                    "insufficient_evidence": insuff,
                    "missing_evidence_guidance": guidance,
                },
            }
            for q in list(runtime.subscribers):
                q.put_nowait(done_payload)
                q.put_nowait(None)
            return True

    async def _run_llm_stream_job(
        self,
        *,
        runtime: _AiTaskRuntime,
        creds: BoundByokCredentials,
        messages: list[dict[str, str]],
        timeout_ms: float,
    ) -> None:
        timeout_sec = max(0.2, float(timeout_ms) / 1000.0)
        last_finish_reason = "stop"

        try:
            async with asyncio.timeout(timeout_sec):
                async for delta_text, finish_reason in self.byok_http.stream_chat_completions(
                    creds=creds,
                    messages=messages,
                    temperature=0.2,
                    timeout_sec=timeout_sec,
                ):
                    if runtime.cancel_event.is_set():
                        await self._finalize(
                            runtime,
                            status="cancelled",
                            terminal_reason="user_cancelled",
                        )
                        return

                    if finish_reason:
                        last_finish_reason = finish_reason
                    if delta_text:
                        await self._append_delta(runtime, delta_text)

                    if runtime.cancel_event.is_set():
                        await self._finalize(
                            runtime,
                            status="cancelled",
                            terminal_reason="user_cancelled",
                        )
                        return

            if runtime.cancel_event.is_set():
                await self._finalize(
                    runtime,
                    status="cancelled",
                    terminal_reason="user_cancelled",
                )
                return

            term_reason = "max_tokens" if last_finish_reason == "length" else "stop"
            await self._finalize(
                runtime,
                status="completed",
                terminal_reason=term_reason,
            )
        except asyncio.CancelledError:
            await self._finalize(
                runtime,
                status="cancelled",
                terminal_reason="user_cancelled",
            )
        except TimeoutError:
            if runtime.cancel_event.is_set():
                await self._finalize(
                    runtime,
                    status="cancelled",
                    terminal_reason="user_cancelled",
                )
            else:
                await self._finalize(
                    runtime,
                    status="failed",
                    terminal_reason="timeout",
                    error_detail=f"生成任务超过超时预算 ({int(timeout_ms)} ms)",
                )
        except ByokError as exc:
            clean_msg = redact_sensitive_text(exc.message, extra_secrets=(creds.api_key,))
            t_reason = "timeout" if "timeout" in exc.code else f"upstream_error:{exc.code}"
            await self._finalize(
                runtime,
                status="failed",
                terminal_reason=t_reason,
                error_detail=clean_msg,
            )
        except Exception as exc:  # noqa: BLE001
            clean_msg = redact_sensitive_text(
                f"{type(exc).__name__}: {exc}",
                extra_secrets=(creds.api_key,),
            )
            await self._finalize(
                runtime,
                status="failed",
                terminal_reason="upstream_error",
                error_detail=clean_msg,
            )

    async def cancel_task(self, *, project_id: str, task_id: str) -> AiTaskSnapshotOut:
        """显式取消后台生成任务（`running` -> `cancelled`）；若任务已处于终态则严格不可逆保持原状。"""
        runtime = self._runtimes.get(task_id)
        if runtime is not None and runtime.project_id == project_id:
            runtime.cancel_event.set()
            await self._finalize(
                runtime,
                status="cancelled",
                terminal_reason="user_cancelled",
            )
            if runtime.bg_task is not None and not runtime.bg_task.done():
                runtime.bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await runtime.bg_task
            return await asyncio.to_thread(
                self.get_task_snapshot_sync,
                project_id=project_id,
                task_id=task_id,
            )

        def _cancel_cold_sync() -> AiTaskSnapshotOut:
            with self.db.immediate_session() as session:
                row = session.get(AiWritingTask, task_id)
                if row is None or row.project_id != project_id:
                    raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
                if row.status == "running":
                    row.status = "cancelled"
                    row.terminal_reason = "user_cancelled"
                    row.updated_at = time.time()
                    session.flush()
            return self.get_task_snapshot_sync(project_id=project_id, task_id=task_id)

        return await asyncio.to_thread(_cancel_cold_sync)

    def dismiss_task_sync(self, *, project_id: str, task_id: str) -> AiTaskSnapshotOut:
        """丢弃/收起未采纳的已结束 Draft Buffer（绝不递增 `project_revision`）。"""
        with self.db.immediate_session() as session:
            row = session.get(AiWritingTask, task_id)
            if row is None or row.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
            if row.status == "running":
                raise HTTPException(
                    status_code=409,
                    detail={"code": "TASK_STILL_RUNNING", "message": "请先取消正在运行的生成任务后再丢弃草稿"},
                )
            row.dismissed = 1
            row.updated_at = time.time()
            session.flush()
        return self.get_task_snapshot_sync(project_id=project_id, task_id=task_id)

    def evict_runtime_for_cold_recovery_test(self, task_id: str) -> bool:
        """驱逐已进入终态的内存运行时，供冷恢复测试验证纯 SQLite 持久化快照与流恢复。"""
        rt = self._runtimes.get(task_id)
        if rt is not None and rt.status in TERMINAL_STATUSES:
            self._runtimes.pop(task_id, None)
            return True
        return False

    def _serialize_task_row_in_tx(
        self,
        session,
        row: AiWritingTask,
        *,
        reattached: bool = False,
    ) -> AiTaskSnapshotOut:
        rt = self._runtimes.get(row.task_id)
        ev_rows = list(
            session.scalars(
                select(AiTaskEvidence)
                .where(AiTaskEvidence.task_id == row.task_id)
                .order_by(AiTaskEvidence.ev_id.asc())
            ).all()
        )
        anchor_dict = json.loads(row.anchor_json or "{}")

        # 若任务仍在内存中高速流式输出（尚未到下一个 75 ms 节流写盘点），优先读取内存最新 seq 与 draft_text
        live_draft = row.draft_text
        live_seq = row.seq
        live_status = row.status
        if rt is not None and rt.status == "running" and rt.seq > row.seq:
            live_draft = rt.draft_text
            live_seq = rt.seq
            live_status = rt.status

        overlap = (
            compute_overlap_metrics(live_draft, ev_rows)
            if (not row.insufficient_evidence and live_draft and ev_rows)
            else {
                "max_overlap_ratio": 0.0,
                "max_contiguous_chars": 0,
                "overlap_warning": None,
            }
        )

        return AiTaskSnapshotOut(
            task_id=row.task_id,
            project_id=row.project_id,
            section_id=row.section_id,
            request_id=row.request_id,
            mode=row.mode,  # type: ignore[arg-type]
            base_version=row.base_version,
            anchor=AiAnchorPayload(**anchor_dict),
            prompt=row.prompt,
            retrieval_query=row.retrieval_query,
            retrieval_tier=row.retrieval_tier,  # type: ignore[arg-type]
            status=live_status,  # type: ignore[arg-type]
            terminal_reason=row.terminal_reason,
            error_detail=row.error_detail,
            seq=live_seq,
            draft_text=live_draft,
            draft_text_sha256=hashlib.sha256(live_draft.encode("utf-8")).hexdigest(),
            insufficient_evidence=bool(row.insufficient_evidence),
            missing_evidence_guidance=row.missing_evidence_guidance,
            max_overlap_ratio=float(overlap["max_overlap_ratio"]),
            max_contiguous_chars=int(overlap["max_contiguous_chars"]),
            overlap_warning=overlap["overlap_warning"],
            evidences=[
                AiEvidenceOut(
                    ev_id=e.ev_id,
                    chunk_id=e.chunk_id,
                    pref_id=e.pref_id,
                    ref_title=e.ref_title,
                    ref_year=e.ref_year,
                    physical_page=e.physical_page,
                    printed_page=e.printed_page,
                    hit_tier=e.hit_tier,  # type: ignore[arg-type]
                    orig_coverage=e.orig_coverage,
                    quote_snippet=e.quote_snippet,
                )
                for e in ev_rows
            ],
            adopted=bool(row.adopted),
            dismissed=bool(row.dismissed),
            adopted_version=row.adopted_version,
            adopted_project_revision=row.adopted_project_revision,
            reattached=reattached,
            subscribers_count=len(rt.subscribers) if rt is not None else 0,
            in_memory=rt is not None,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    def get_task_snapshot_sync(
        self,
        *,
        project_id: str,
        task_id: str,
        reattached: bool = False,
    ) -> AiTaskSnapshotOut:
        with self.db.immediate_session() as session:
            row = session.get(AiWritingTask, task_id)
            if row is None or row.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
            return self._serialize_task_row_in_tx(session, row, reattached=reattached)

    def get_latest_active_draft_in_tx(
        self,
        session,
        project_id: str,
        section_id: Optional[str] = None,
    ) -> Optional[AiTaskSnapshotOut]:
        """获取当前项目（或指定章节）最新一条未采纳、未丢弃且非失败空壳的 Draft Buffer（供重开项目自动恢复显示）。"""
        stmt = select(AiWritingTask).where(AiWritingTask.project_id == project_id)
        if section_id:
            stmt = stmt.where(AiWritingTask.section_id == section_id)
        stmt = stmt.order_by(AiWritingTask.created_at.desc())
        row = session.scalars(stmt).first()
        if row is None or row.adopted or row.dismissed or row.status == "failed":
            return None
        return self._serialize_task_row_in_tx(session, row, reattached=True)

    async def stream_task(
        self,
        *,
        project_id: str,
        task_id: str,
        reattached: bool = False,
        split_chunk_bytes: int = 0,
    ) -> AsyncIterator[bytes]:
        """
        基于 `fetch` 增量读取的原子快照优先流式生成器：
        1. 在 `runtime.lock` 内原子获取最新快照 (`seq`, `draft_text`, `status`, `evidences`) 并注册订阅队列；
        2. 首帧必发 `event: snapshot`（重连端直接用快照覆盖本地缓冲，零客户端字符/字节 offset）；
        3. 后续仅下发 `seq > snapshot_seq` 的增量 `event: delta`；
        4. 客户端断开仅移除订阅队列，绝不终止后台生成任务。
        """
        runtime = self._runtimes.get(task_id)
        queue: Optional[asyncio.Queue[Optional[dict[str, Any]]]] = None

        if runtime is not None and runtime.project_id == project_id:
            async with runtime.lock:
                snapshot_seq = runtime.seq
                snapshot_payload: dict[str, Any] = {
                    "task_id": runtime.task_id,
                    "project_id": runtime.project_id,
                    "section_id": runtime.section_id,
                    "request_id": runtime.request_id,
                    "mode": runtime.mode,
                    "base_version": runtime.base_version,
                    "retrieval_query": runtime.retrieval_query,
                    "retrieval_tier": runtime.retrieval_tier,
                    "status": runtime.status,
                    "terminal_reason": runtime.terminal_reason,
                    "error_detail": runtime.error_detail,
                    "seq": snapshot_seq,
                    "draft_text": runtime.draft_text,
                    "insufficient_evidence": runtime.insufficient_evidence,
                    "missing_evidence_guidance": runtime.missing_evidence_guidance,
                    "evidences": [e.model_dump() for e in runtime.evidences],
                    "reattached": reattached,
                }
                is_terminal = runtime.status in TERMINAL_STATUSES
                if not is_terminal:
                    queue = asyncio.Queue()
                    runtime.subscribers.add(queue)
        else:
            db_snap = await asyncio.to_thread(
                self.get_task_snapshot_sync,
                project_id=project_id,
                task_id=task_id,
                reattached=reattached,
            )
            snapshot_seq = db_snap.seq
            snapshot_payload = {
                "task_id": db_snap.task_id,
                "project_id": db_snap.project_id,
                "section_id": db_snap.section_id,
                "request_id": db_snap.request_id,
                "mode": db_snap.mode,
                "base_version": db_snap.base_version,
                "retrieval_query": db_snap.retrieval_query,
                "retrieval_tier": db_snap.retrieval_tier,
                "status": db_snap.status,
                "terminal_reason": db_snap.terminal_reason,
                "error_detail": db_snap.error_detail,
                "seq": snapshot_seq,
                "draft_text": db_snap.draft_text,
                "insufficient_evidence": db_snap.insufficient_evidence,
                "missing_evidence_guidance": db_snap.missing_evidence_guidance,
                "evidences": [e.model_dump() for e in db_snap.evidences],
                "reattached": reattached,
            }
            is_terminal = db_snap.status in TERMINAL_STATUSES

        def _encode_sse(event_name: str, data: dict[str, Any]) -> bytes:
            raw = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            return raw.encode("utf-8")

        async def _emit_bytes(payload: bytes) -> AsyncIterator[bytes]:
            if split_chunk_bytes and 1 <= split_chunk_bytes <= 64:
                for i in range(0, len(payload), split_chunk_bytes):
                    yield payload[i : i + split_chunk_bytes]
                    await asyncio.sleep(0)
            else:
                yield payload

        try:
            async for chunk in _emit_bytes(_encode_sse("snapshot", snapshot_payload)):
                yield chunk

            if is_terminal or queue is None:
                draft_str = str(snapshot_payload["draft_text"])
                done_data = {
                    "task_id": snapshot_payload["task_id"],
                    "request_id": snapshot_payload["request_id"],
                    "status": snapshot_payload["status"],
                    "terminal_reason": snapshot_payload["terminal_reason"],
                    "error_detail": snapshot_payload["error_detail"],
                    "seq": snapshot_payload["seq"],
                    "draft_text": draft_str,
                    "draft_length": len(draft_str),
                    "draft_text_sha256": hashlib.sha256(draft_str.encode("utf-8")).hexdigest(),
                    "insufficient_evidence": snapshot_payload["insufficient_evidence"],
                    "missing_evidence_guidance": snapshot_payload["missing_evidence_guidance"],
                }
                async for chunk in _emit_bytes(_encode_sse("done", done_data)):
                    yield chunk
                return

            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_name = str(item["event"])
                ev_data = dict(item["data"])
                if ev_name == "delta" and int(ev_data["seq"]) <= snapshot_seq:
                    continue
                async for chunk in _emit_bytes(_encode_sse(ev_name, ev_data)):
                    yield chunk
        finally:
            # 铁律：浏览器断连仅解除当前队列订阅，绝不取消 runtime.bg_task
            if runtime is not None and queue is not None:
                runtime.subscribers.discard(queue)

    def adopt_task_sync(
        self,
        *,
        project_id: str,
        task_id: str,
        body: AiAdoptRequest,
        fault_inject_after_locator_flush: bool = False,
    ) -> AiAdoptResponse:
        """
        在单个 `BEGIN IMMEDIATE` 短事务内原子完成选区冲突校验、引用防丢检查、`[@ev:E001]` 转正与 `project_revision + 1`：
        - 任意环节校验不通过或抛出异常，整个事务 100% 回滚，零孤儿 `CitationLocator`、零正文污染、`project_revision` 不变。
        """
        now = time.time()
        with self.db.immediate_session() as session:
            project = session.get(Project, project_id)
            if project is None:
                raise HTTPException(status_code=404, detail={"code": "PROJECT_NOT_FOUND"})

            task = session.get(AiWritingTask, task_id)
            if task is None or task.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})

            if task.adopted:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "ALREADY_ADOPTED",
                        "adopted_version": task.adopted_version,
                        "adopted_project_revision": task.adopted_project_revision,
                        "message": "该草稿已采纳写回正文，禁止重复采纳。",
                    },
                )

            if task.status == "running":
                raise HTTPException(
                    status_code=409,
                    detail={"code": "TASK_NOT_FINISHED", "status": task.status, "message": "生成尚未结束，请等待完成或先取消生成"},
                )

            if task.status == "failed":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "TASK_FAILED",
                        "terminal_reason": task.terminal_reason,
                        "message": "失败任务禁止采纳写回正文。",
                    },
                )

            if (
                task.status == "cancelled" or task.terminal_reason == "max_tokens"
            ) and not body.allow_cancelled_or_truncated:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "CANCELLED_OR_TRUNCATED_CONFIRMATION_REQUIRED",
                        "status": task.status,
                        "terminal_reason": task.terminal_reason,
                        "message": "该草稿为已取消或截断的不完整结果，需显式二次确认才允许采纳。",
                    },
                )

            # 二次防御核查：确保任何「证据不足」草稿严禁写入正文或产生非法引用
            insuff_recheck, guide_recheck, _ = evaluate_insufficient_evidence_output(
                task.draft_text,
                retrieval_tier=task.retrieval_tier,
                topic_hint=task.retrieval_query or task.prompt,
            )
            if task.insufficient_evidence or insuff_recheck:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "INSUFFICIENT_EVIDENCE",
                        "insufficient_evidence": True,
                        "missing_evidence_guidance": task.missing_evidence_guidance or guide_recheck,
                        "message": "当前候选文献证据不足以支撑该论点，已拦截引用写入，请参考补证建议补充相关文献。",
                    },
                )

            sec = session.get(Section, task.section_id)
            if sec is None or sec.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "SECTION_NOT_FOUND"})

            current_content = sec.content
            current_version = sec.version
            if body.strict_version and current_version != task.base_version:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "CONFLICT_VERSION_CHANGED",
                        "base_version": task.base_version,
                        "current_version": current_version,
                        "message": "当前章节版本已变更，拒绝自动合并。",
                    },
                )

            anchor = AiAnchorPayload(**json.loads(task.anchor_json or "{}"))
            if task.mode == "append_draft":
                span_start = len(current_content)
                span_end = len(current_content)
            else:
                loc_res = locate_anchor(current_content, anchor)
                if not loc_res["ok"]:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": loc_res["code"],
                            "base_version": task.base_version,
                            "current_version": current_version,
                            "matches": loc_res.get("matches", 0),
                            "message": loc_res["message"],
                        },
                    )
                span_start = int(loc_res["span_start"])
                span_end = int(loc_res["span_end"])

            ev_rows = list(
                session.scalars(
                    select(AiTaskEvidence)
                    .where(AiTaskEvidence.task_id == task_id)
                    .order_by(AiTaskEvidence.ev_id.asc())
                ).all()
            )
            known_evidences = {r.ev_id: r for r in ev_rows}

            cit_report = analyze_citations(anchor.selected_text, task.draft_text, known_evidences)
            hard_errors = (
                bool(cit_report["malformed_refs"])
                or bool(cit_report["hallucinated_refs"])
                or bool(cit_report["duplicate_occ_refs"])
                or bool(cit_report["hallucinated_evidences"])
            )
            if hard_errors:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "CITATION_INTEGRITY_FAILED",
                        "message": "检测到损坏引用标记或非法幻觉引用/证据 ID，已拦截写回并回滚。",
                        "report": cit_report,
                    },
                )

            if cit_report["missing_refs"] and not body.force_ignore_missing_refs:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "CITATION_MISSING",
                        "message": "改写草稿遗漏了原选区中的既有正式引用标记，已拦截写回。",
                        "report": cit_report,
                    },
                )

            # 加载项目全量有效文献 ID、最新页码映射与全部已有 occ_id，保障唯一性与外键完整性
            valid_prefs = set(
                session.scalars(
                    select(ProjectReference.pref_id).where(ProjectReference.project_id == project_id)
                ).all()
            )
            all_sections = list(
                session.scalars(
                    select(Section)
                    .where(Section.project_id == project_id)
                    .order_by(Section.sort_order.asc())
                ).all()
            )
            existing_locs = {
                loc_row.occ_id: loc_row
                for loc_row in session.scalars(
                    select(CitationLocator).where(CitationLocator.project_id == project_id)
                ).all()
            }
            used_occ_ids: set[str] = set(existing_locs.keys())
            for s_row in all_sections:
                for m_ref in VALID_REF_RE.finditer(s_row.content):
                    used_occ_ids.add(m_ref.group(2))

            # 查询实时 ReferencePage（若用户在生成后、采纳前刚校正了印刷页码，优先同步最新生效印刷页；无印刷页严格为 None）
            ref_page_rows = list(
                session.scalars(
                    select(ReferencePage).where(ReferencePage.project_id == project_id)
                ).all()
            )
            live_printed_lookup: dict[tuple[str, int], tuple[bool, Optional[str]]] = {
                (rp.pref_id, rp.physical_page): (
                    True,
                    rp.printed_page.strip() if rp.printed_page and rp.printed_page.strip() else None,
                )
                for rp in ref_page_rows
            }

            promoted_records: list[PromotedEvidenceOut] = []

            def _promote_match(match: re.Match[str]) -> str:
                ev_id = match.group(1)
                ev_obj = known_evidences[ev_id]
                if ev_obj.pref_id not in valid_prefs:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "REFERENCE_NOT_FOUND",
                            "ev_id": ev_id,
                            "pref_id": ev_obj.pref_id,
                            "message": f"证据 {ev_id} 关联的文献 {ev_obj.pref_id} 已被移除，整事务回滚。",
                        },
                    )
                has_live_page, live_prt = live_printed_lookup.get(
                    (ev_obj.pref_id, ev_obj.physical_page),
                    (False, None),
                )
                if has_live_page:
                    eff_printed = live_prt
                else:
                    eff_printed = (
                        ev_obj.printed_page.strip()
                        if ev_obj.printed_page is not None and ev_obj.printed_page.strip()
                        else None
                    )

                new_occ_id = _generate_unique_occ_id(used_occ_ids)
                new_loc = CitationLocator(
                    occ_id=new_occ_id,
                    project_id=project_id,
                    pref_id=ev_obj.pref_id,
                    section_id=sec.section_id,
                    physical_page=ev_obj.physical_page,
                    printed_page=eff_printed,
                    is_orphaned=0,
                    created_at=now,
                    updated_at=now,
                )
                session.add(new_loc)
                existing_locs[new_occ_id] = new_loc
                promoted_records.append(
                    PromotedEvidenceOut(
                        ev_id=ev_id,
                        occ_id=new_occ_id,
                        pref_id=ev_obj.pref_id,
                        physical_page=ev_obj.physical_page,
                        printed_page=eff_printed,
                    )
                )
                return f"[@ref:{ev_obj.pref_id}#{new_occ_id}]"

            promoted_draft = VALID_EV_RE.sub(_promote_match, task.draft_text)
            if promoted_records:
                session.flush()

            # 本地受控故障注入钩子：专门用于实测「CitationLocator 已 flush 入未提交 WAL 帧后中途异常 -> 整事务回滚零孤儿」
            if fault_inject_after_locator_flush:
                raise HTTPException(
                    status_code=500,
                    detail={
                        "code": "FAULT_INJECTED_AFTER_LOCATOR_FLUSH",
                        "message": "受控事务中断注入：验证 CitationLocator 与正文及 project_revision 原子回滚零孤儿",
                    },
                )

            new_content = (
                current_content[:span_start] + promoted_draft + current_content[span_end:]
            )
            sec_upd = session.execute(
                update(Section)
                .where(Section.section_id == sec.section_id, Section.version == current_version)
                .values(
                    content=new_content,
                    version=current_version + 1,
                    updated_at=now,
                )
            )
            if not sec_upd.rowcount or sec_upd.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "CONFLICT_CAS_FAILED", "message": "章节并发写入冲突，已原子回滚"},
                )

            new_sec_version = current_version + 1
            sec.content = new_content
            sec.version = new_sec_version
            sec.updated_at = now

            # 同步维护全项目活跃引用的 is_orphaned 标记（配合 Lazy GC）
            live_occ_to_sec: dict[str, tuple[str, str]] = {}
            for s_row in all_sections:
                txt_scan = new_content if s_row.section_id == sec.section_id else s_row.content
                for m_ref in VALID_REF_RE.finditer(txt_scan):
                    live_occ_to_sec[m_ref.group(2)] = (m_ref.group(1), s_row.section_id)

            for o_id, (_p_id, s_id) in live_occ_to_sec.items():
                if o_id in existing_locs:
                    existing_locs[o_id].is_orphaned = 0
                    existing_locs[o_id].section_id = s_id

            for o_id, loc_obj in existing_locs.items():
                if o_id not in live_occ_to_sec and loc_obj.is_orphaned == 0:
                    loc_obj.is_orphaned = 1
                    loc_obj.updated_at = now

            next_proj_rev = project.project_revision + 1
            task_upd = session.execute(
                update(AiWritingTask)
                .where(AiWritingTask.task_id == task_id, AiWritingTask.adopted == 0)
                .values(
                    adopted=1,
                    adopted_version=new_sec_version,
                    adopted_project_revision=next_proj_rev,
                    updated_at=now,
                )
            )
            if not task_upd.rowcount or task_upd.rowcount != 1:
                raise HTTPException(status_code=409, detail={"code": "ALREADY_ADOPTED"})

            project.project_revision = next_proj_rev
            project.updated_at = now
            session.flush()

            all_loc_outs = [
                LocatorOut(
                    occ_id=l_row.occ_id,
                    project_id=l_row.project_id,
                    pref_id=l_row.pref_id,
                    section_id=l_row.section_id,
                    physical_page=l_row.physical_page,
                    printed_page=l_row.printed_page,
                    is_orphaned=bool(l_row.is_orphaned),
                    updated_at=l_row.updated_at,
                )
                for l_row in session.scalars(
                    select(CitationLocator)
                    .where(CitationLocator.project_id == project_id)
                    .order_by(CitationLocator.created_at.asc())
                ).all()
            ]

            return AiAdoptResponse(
                ok=True,
                task_id=task_id,
                project_id=project_id,
                section_id=sec.section_id,
                base_version=task.base_version,
                previous_version=current_version,
                new_version=new_sec_version,
                project_revision=next_proj_rev,
                rebased=(current_version != task.base_version),
                promoted_evidences=promoted_records,
                section=SectionOut(
                    section_id=sec.section_id,
                    project_id=sec.project_id,
                    title=sec.title,
                    content=sec.content,
                    sort_order=sec.sort_order,
                    version=sec.version,
                    updated_at=sec.updated_at,
                ),
                locators=all_loc_outs,
            )

    async def aclose(self) -> None:
        """优雅关闭后台仍在运行的流式任务。"""
        tasks_to_await: list[asyncio.Task[None]] = []
        for rt in list(self._runtimes.values()):
            rt.cancel_event.set()
            if rt.pending_flush_handle is not None:
                rt.pending_flush_handle.cancel()
                rt.pending_flush_handle = None
            if rt.bg_task is not None and not rt.bg_task.done():
                rt.bg_task.cancel()
                tasks_to_await.append(rt.bg_task)
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)
