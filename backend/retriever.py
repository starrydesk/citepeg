"""
CitePeg · 引锚 v1.0.0 — 项目隔离本地 SQLite FTS5 + jieba 检索引擎与覆盖率自适应 Guarded RRF 融合模块
严格遵循 ARCHITECTURE_V1.md 第 4.3 节与 PoC #5 / PoC #7 评审锁定规范（含 M2.1 jieba 预热失败显式降级兜底）：
1. FTS5 分词器：tokenize = "unicode61 tokenchars '-/.'" + 所有 MATCH 词元双引号字面量转义（escape_fts_token）；
2. 零写锁并发只读查询：检索全程使用独立 SQLite 只读事务，且在异步查询扩展等待期间零数据库连接占用；
3. 严禁单条 FTS5 OR 平权混拼扩展词：采用“原始通道 + 增量去重扩展通道（novel_toks = exp_toks - orig_toks）”双路分离检索；
4. 覆盖率自适应 Guarded RRF：
   - max_orig_cov >= 0.75 -> `precision_guard_rrf`（精确护栏模式，锁定精确标准号/专业标识零漂移退化）；
   - max_orig_cov < 0.75  -> `recall_rescue_rrf`（语义搭救模式，打通口语查术语、中查英、缩写与全称互查）；
5. 非静默降级：显式输出 `search_mode: "basic" | "expanded"` 与 `fallback_reason` / `degraded`；
   当 jieba 后台预热失败或超时时，立即通过显式 ready 事件唤醒并使用内置降级分词器完成检索，绝不无限期死等；
6. 安全高亮摘要：同时生成 HTML 实体安全转义的 `<mark>` 摘要与零 XSS 的结构化 `highlight_segments`。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import html
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Final, Optional

from backend.query_expander import (
    DEFAULT_EXPANSION_TIMEOUT_MS,
    AsyncExpansionCoordinator,
    ExpansionResult,
)

# PoC #7 & M3-A/M3-B 盲测准入冻结门控阈值（严禁擅自微调过拟合；禁止引入任何 0.030 等 RRF 绝对分数或分差阈值）
FROZEN_COVERAGE_GATE_THRESHOLD: Final[float] = 0.75
from backend.schemas import (
    ExpanderProviderId,
    HighlightSegmentOut,
    HitTierId,
    ProjectSearchResponse,
    RetrievalTierId,
    SearchHitOut,
    SearchModeId,
)
from backend.tokenizer import (
    escape_fts_token,
    extract_query_tokens,
    start_jieba_warmup_background,
    tokenize_for_fts,
    unique_preserve_order,
    wait_for_jieba_ready,
)


@dataclass
class _ProjectIdfSnapshot:
    epoch: int
    total_chunks: int
    chunk_token_sets: dict[str, set[str]]
    token_idf: dict[str, float]


def build_highlight_snippet(
    raw_text: str,
    highlight_terms: list[str],
    max_window_chars: int = 190,
) -> tuple[str, list[HighlightSegmentOut]]:
    """
    围绕命中关键词构建上下文窗口，并生成：
    1. HTML 转义后包裹 `<mark>...</mark>` 的安全字符串 `highlight_snippet`；
    2. 供前端 React 安全渲染的结构化片段数组 `highlight_segments`。
    """
    clean_text = re.sub(r"\s+", " ", raw_text).strip()
    if not clean_text:
        return "", []

    valid_terms = sorted(
        {t.strip() for t in highlight_terms if t and len(t.strip()) >= 2},
        key=lambda s: len(s),
        reverse=True,
    )

    if not valid_terms:
        clipped = clean_text if len(clean_text) <= max_window_chars else (clean_text[:max_window_chars] + "…")
        return html.escape(clipped), [HighlightSegmentOut(text=clipped, highlighted=False)]

    pattern = re.compile("|".join(re.escape(t) for t in valid_terms), re.IGNORECASE)
    first_match = pattern.search(clean_text)

    if len(clean_text) <= max_window_chars or first_match is None:
        window_text = clean_text if len(clean_text) <= max_window_chars else (clean_text[:max_window_chars] + "…")
    else:
        center = (first_match.start() + first_match.end()) // 2
        half = max_window_chars // 2
        start = max(0, center - half)
        end = min(len(clean_text), start + max_window_chars)
        start = max(0, end - max_window_chars)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(clean_text) else ""
        window_text = f"{prefix}{clean_text[start:end]}{suffix}"

    segments: list[HighlightSegmentOut] = []
    html_parts: list[str] = []
    last_idx = 0

    for m in pattern.finditer(window_text):
        m_start, m_end = m.start(), m.end()
        if m_start > last_idx:
            plain = window_text[last_idx:m_start]
            segments.append(HighlightSegmentOut(text=plain, highlighted=False))
            html_parts.append(html.escape(plain))
        matched_str = window_text[m_start:m_end]
        segments.append(HighlightSegmentOut(text=matched_str, highlighted=True))
        html_parts.append(f"<mark>{html.escape(matched_str)}</mark>")
        last_idx = m_end

    if last_idx < len(window_text):
        tail = window_text[last_idx:]
        segments.append(HighlightSegmentOut(text=tail, highlighted=False))
        html_parts.append(html.escape(tail))

    if not segments:
        segments.append(HighlightSegmentOut(text=window_text, highlighted=False))
        html_parts.append(html.escape(window_text))

    return "".join(html_parts), segments


def summarize_retrieval_tier(hits: list[SearchHitOut]) -> tuple[RetrievalTierId, int, float]:
    """
    M3-B 锁死三档检索状态输出（彻底移除 0.030 等任何 RRF 绝对分数或分差拒答阈值）：
    - 无候选片段 -> `NONE`；
    - Top-5 中任意片段满足「仅使用原始查询词（去停用词，语料库缺词按最大 IDF 计入分母）的单切片 IDF 覆盖率 >= 0.75」-> `STRONG`；
    - 其余情况 -> `WEAK`。
    同时返回命中唯一文献篇数 `matched_doc_count` 与 Top-5 最高原始词覆盖率 `top5_max_orig_coverage`。
    """
    if not hits:
        return "NONE", 0, 0.0
    matched_doc_count = len({h.pref_id for h in hits})
    top5 = hits[:5]
    top5_max_cov = max((h.orig_coverage for h in top5), default=0.0)
    is_strong = any(h.hit_tier == "STRONG" for h in top5)
    return ("STRONG" if is_strong else "WEAK"), matched_doc_count, round(top5_max_cov, 4)


class ProjectLocalRetriever:
    """
    面向项目的本地 SQLite FTS5 + Guarded RRF 检索引擎。
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._project_epochs: dict[str, int] = {}
        self._idf_cache: dict[str, _ProjectIdfSnapshot] = {}
        # jieba 词典预热通过显式状态控制器提交至后台守护线程（带 ready_event 与 error path 立即唤醒保护）
        start_jieba_warmup_background()

    def invalidate_project(self, project_id: str) -> None:
        """当项目上传/删除 PDF 或变更页码映射时递增 epoch，触发下次查询刷新内存统计快照。"""
        with self._lock:
            self._project_epochs[project_id] = self._project_epochs.get(project_id, 0) + 1
            self._idf_cache.pop(project_id, None)

    def _open_read_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA query_only=ON;")
        return conn

    def _get_or_load_idf_snapshot(self, conn: sqlite3.Connection, project_id: str) -> _ProjectIdfSnapshot:
        with self._lock:
            target_epoch = self._project_epochs.get(project_id, 0)
            cached = self._idf_cache.get(project_id)
            if cached is not None and cached.epoch == target_epoch:
                return cached

        rows = conn.execute(
            "SELECT chunk_id, segmented_text FROM pdf_chunks WHERE project_id = ?;",
            (project_id,),
        ).fetchall()

        df_counter: Counter[str] = Counter()
        chunk_token_sets: dict[str, set[str]] = {}
        for chunk_id, seg_text in rows:
            tok_set = set((seg_text or "").split())
            chunk_token_sets[str(chunk_id)] = tok_set
            for t in tok_set:
                df_counter[t] += 1

        n_docs = max(len(rows), 1)
        token_idf: dict[str, float] = {}
        for tok, df in df_counter.items():
            token_idf[tok] = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

        snap = _ProjectIdfSnapshot(
            epoch=target_epoch,
            total_chunks=len(rows),
            chunk_token_sets=chunk_token_sets,
            token_idf=token_idf,
        )
        with self._lock:
            if self._project_epochs.get(project_id, 0) == target_epoch:
                self._idf_cache[project_id] = snap
        return snap

    @staticmethod
    def _compute_idf_coverage(
        query_tokens: list[str],
        chunk_id: str,
        snap: _ProjectIdfSnapshot,
    ) -> float:
        if not query_tokens:
            return 0.0
        chunk_toks = snap.chunk_token_sets.get(chunk_id, set())
        max_unknown_idf = math.log(1.0 + (max(snap.total_chunks, 1) + 0.5) / 0.5)
        total_w = 0.0
        hit_w = 0.0
        for t in query_tokens:
            w = snap.token_idf.get(t, max_unknown_idf)
            total_w += w
            if t in chunk_toks:
                hit_w += w
        return (hit_w / total_w) if total_w > 0 else 0.0

    @staticmethod
    def _execute_fts_query(
        conn: sqlite3.Connection,
        *,
        project_id: str,
        pref_id: Optional[str],
        fts_expr: str,
        limit: int,
    ) -> list[tuple[str, str, str, int, Optional[str], int, str, float]]:
        if not fts_expr:
            return []
        if pref_id:
            sql = """
                SELECT
                    chunk_id,
                    doc_id,
                    pref_id,
                    physical_page,
                    printed_page,
                    chunk_index,
                    raw_text,
                    bm25(pdf_chunks_fts) AS bm25_raw
                FROM pdf_chunks_fts
                WHERE pdf_chunks_fts MATCH ? AND project_id = ? AND pref_id = ?
                ORDER BY bm25_raw ASC
                LIMIT ?;
            """
            return conn.execute(sql, (fts_expr, project_id, pref_id, limit)).fetchall()

        sql = """
            SELECT
                chunk_id,
                doc_id,
                pref_id,
                physical_page,
                printed_page,
                chunk_index,
                raw_text,
                bm25(pdf_chunks_fts) AS bm25_raw
            FROM pdf_chunks_fts
            WHERE pdf_chunks_fts MATCH ? AND project_id = ?
            ORDER BY bm25_raw ASC
            LIMIT ?;
        """
        return conn.execute(sql, (fts_expr, project_id, limit)).fetchall()

    @staticmethod
    def _build_expansion_fts_expr(
        orig_tokens: list[str],
        expanded_terms: list[str],
        *,
        force_fallback_tokenizer: bool = False,
    ) -> tuple[str, list[set[str]], list[str]]:
        """
        构造增量去重扩展通道 FTS5 表达式（novel_toks = exp_toks - orig_toks）：
        - 严格剔除原查询已包含的词元，防止类似 'transformer' 的多义词在双通道重复计分；
        - 对纯英文多词短语（2~4 词）同时构建紧耦合 AND 子句与核心词元子句。
        """
        orig_set = set(orig_tokens)
        clauses: list[str] = []
        phrase_token_sets: list[set[str]] = []
        novel_highlight_terms: list[str] = []

        for phrase in expanded_terms:
            p_toks = unique_preserve_order(
                tokenize_for_fts(phrase, drop_stopwords=True, force_fallback=force_fallback_tokenizer)
            )
            novel_toks = [t for t in p_toks if t not in orig_set]
            if not novel_toks:
                continue
            phrase_token_sets.append(set(novel_toks))
            novel_highlight_terms.extend(novel_toks)

            ascii_only = all(t.isascii() for t in novel_toks)
            if ascii_only and 2 <= len(novel_toks) <= 4:
                and_clause = "(" + " AND ".join(escape_fts_token(t) for t in novel_toks) + ")"
                clauses.append(and_clause)
                for t in novel_toks:
                    if len(t) >= 3:
                        clauses.append(escape_fts_token(t))
            else:
                for t in novel_toks:
                    clauses.append(escape_fts_token(t))

        return (
            " OR ".join(unique_preserve_order(clauses)),
            phrase_token_sets,
            unique_preserve_order(novel_highlight_terms),
        )

    @staticmethod
    def _load_ref_metadata_map(
        conn: sqlite3.Connection,
        project_id: str,
    ) -> dict[str, tuple[str, Optional[int]]]:
        rows = conn.execute(
            "SELECT pref_id, title, year FROM \"references\" WHERE project_id = ?;",
            (project_id,),
        ).fetchall()
        return {
            str(pref_id): (str(title), int(year) if year is not None else None)
            for pref_id, title, year in rows
        }

    def _run_local_baseline_sync(
        self,
        *,
        project_id: str,
        pref_id: Optional[str],
        orig_toks: list[str],
        strict_non_stop_toks: list[str],
        raw_query: str,
        top_k: int,
    ) -> tuple[list[SearchHitOut], float, float]:
        t_local = time.perf_counter()
        conn = self._open_read_conn()
        try:
            snap = self._get_or_load_idf_snapshot(conn, project_id)
            ref_meta = self._load_ref_metadata_map(conn, project_id)

            fts_or = " OR ".join(escape_fts_token(t) for t in orig_toks)
            pool_limit = max(top_k, 25)
            or_rows = self._execute_fts_query(
                conn, project_id=project_id, pref_id=pref_id, fts_expr=fts_or, limit=pool_limit
            )

            row_map: dict[str, tuple[str, str, str, int, Optional[str], int, str, float]] = {}
            strict_ids: set[str] = set()
            for r in or_rows:
                row_map[str(r[0])] = r

            if len(orig_toks) >= 2:
                fts_and = " AND ".join(escape_fts_token(t) for t in orig_toks)
                for r in self._execute_fts_query(
                    conn, project_id=project_id, pref_id=pref_id, fts_expr=fts_and, limit=15
                ):
                    cid = str(r[0])
                    strict_ids.add(cid)
                    if cid not in row_map:
                        row_map[cid] = r

            ordered_rows = sorted(row_map.values(), key=lambda x: float(x[7]))
            highlight_terms = unique_preserve_order([raw_query.strip(), *orig_toks])

            hits: list[SearchHitOut] = []
            max_cov = 0.0
            for rank_idx, row in enumerate(ordered_rows[:top_k], start=1):
                cid, doc_id, p_id, phys_page, prt_page, chk_idx, raw_text, bm25_raw = row
                cid_str = str(cid)
                cov = self._compute_idf_coverage(strict_non_stop_toks, cid_str, snap)
                if cov > max_cov:
                    max_cov = cov
                hit_tier: HitTierId = "STRONG" if cov >= FROZEN_COVERAGE_GATE_THRESHOLD else "WEAK"
                ref_title, ref_year = ref_meta.get(str(p_id), ("未知文献", None))
                clean_prt = str(prt_page).strip() if prt_page is not None and str(prt_page).strip() else None
                snippet_html, segments = build_highlight_snippet(str(raw_text), highlight_terms)
                hits.append(
                    SearchHitOut(
                        chunk_id=cid_str,
                        doc_id=str(doc_id),
                        pref_id=str(p_id),
                        ref_title=ref_title,
                        ref_year=ref_year,
                        physical_page=int(phys_page),
                        printed_page=clean_prt,
                        chunk_index=int(chk_idx),
                        score=round(-float(bm25_raw), 6),
                        orig_coverage=round(cov, 4),
                        hit_tier=hit_tier,
                        orig_rank=rank_idx,
                        exp_rank=None,
                        is_strict_anchor=bool(strict_non_stop_toks)
                        and ((cid_str in strict_ids) or (cov >= 0.85)),
                        raw_text=str(raw_text),
                        highlight_snippet=snippet_html,
                        highlight_segments=segments,
                    )
                )

            local_ms = (time.perf_counter() - t_local) * 1000.0
            return hits, round(max_cov, 4), round(local_ms, 3)
        finally:
            conn.close()

    def _run_guarded_rrf_sync(
        self,
        *,
        project_id: str,
        pref_id: Optional[str],
        orig_toks: list[str],
        strict_non_stop_toks: list[str],
        raw_query: str,
        expanded_terms: list[str],
        fts_exp: str,
        phrase_token_sets: list[set[str]],
        novel_highlight_terms: list[str],
        top_k: int,
        candidate_pool: int = 35,
        rrf_k: int = 20,
    ) -> tuple[list[SearchHitOut], str, float, float]:
        t_local = time.perf_counter()
        conn = self._open_read_conn()
        try:
            snap = self._get_or_load_idf_snapshot(conn, project_id)
            ref_meta = self._load_ref_metadata_map(conn, project_id)

            fts_orig_or = " OR ".join(escape_fts_token(t) for t in orig_toks)
            orig_rows = self._execute_fts_query(
                conn,
                project_id=project_id,
                pref_id=pref_id,
                fts_expr=fts_orig_or,
                limit=max(candidate_pool, top_k),
            )

            strict_ids: set[str] = set()
            if len(orig_toks) >= 2:
                fts_orig_and = " AND ".join(escape_fts_token(t) for t in orig_toks)
                for r in self._execute_fts_query(
                    conn, project_id=project_id, pref_id=pref_id, fts_expr=fts_orig_and, limit=15
                ):
                    strict_ids.add(str(r[0]))
                    if all(str(existing[0]) != str(r[0]) for existing in orig_rows):
                        orig_rows.append(r)

            orig_rows.sort(key=lambda x: float(x[7]))

            exp_rows = (
                self._execute_fts_query(
                    conn,
                    project_id=project_id,
                    pref_id=pref_id,
                    fts_expr=fts_exp,
                    limit=max(candidate_pool, top_k),
                )
                if fts_exp
                else []
            )

            candidates: dict[str, dict[str, object]] = {}
            max_orig_cov = 0.0

            for rank_idx, row in enumerate(orig_rows, start=1):
                cid, doc_id, p_id, phys_page, prt_page, chk_idx, raw_text, bm25_raw = row
                cid_str = str(cid)
                cov = self._compute_idf_coverage(strict_non_stop_toks, cid_str, snap)
                if cov > max_orig_cov:
                    max_orig_cov = cov
                candidates[cid_str] = {
                    "chunk_id": cid_str,
                    "doc_id": str(doc_id),
                    "pref_id": str(p_id),
                    "physical_page": int(phys_page),
                    "printed_page": prt_page,
                    "chunk_index": int(chk_idx),
                    "raw_text": str(raw_text),
                    "orig_rank": rank_idx,
                    "orig_bm25": -float(bm25_raw),
                    "exp_rank": None,
                    "exp_bm25": 0.0,
                    "orig_cov": cov,
                    "is_strict": bool(strict_non_stop_toks)
                    and ((cid_str in strict_ids) or (cov >= 0.85)),
                }

            for rank_idx, row in enumerate(exp_rows, start=1):
                cid, doc_id, p_id, phys_page, prt_page, chk_idx, raw_text, bm25_raw = row
                cid_str = str(cid)
                if cid_str in candidates:
                    candidates[cid_str]["exp_rank"] = rank_idx
                    candidates[cid_str]["exp_bm25"] = -float(bm25_raw)
                else:
                    cov = self._compute_idf_coverage(strict_non_stop_toks, cid_str, snap)
                    if cov > max_orig_cov:
                        max_orig_cov = cov
                    candidates[cid_str] = {
                        "chunk_id": cid_str,
                        "doc_id": str(doc_id),
                        "pref_id": str(p_id),
                        "physical_page": int(phys_page),
                        "printed_page": prt_page,
                        "chunk_index": int(chk_idx),
                        "raw_text": str(raw_text),
                        "orig_rank": None,
                        "orig_bm25": 0.0,
                        "exp_rank": rank_idx,
                        "exp_bm25": -float(bm25_raw),
                        "orig_cov": cov,
                        "is_strict": bool(strict_non_stop_toks) and (cov >= 0.85),
                    }

            precision_guard_active = max_orig_cov >= FROZEN_COVERAGE_GATE_THRESHOLD
            w_orig = 1.0
            w_exp = 0.25 if precision_guard_active else 0.68
            strict_bonus = 0.035
            fusion_detail = "precision_guard_rrf" if precision_guard_active else "recall_rescue_rrf"

            highlight_terms = unique_preserve_order(
                [raw_query.strip(), *orig_toks, *expanded_terms, *novel_highlight_terms]
            )

            scored_hits: list[SearchHitOut] = []
            for cid_str, item in candidates.items():
                orig_rank = item["orig_rank"]
                exp_rank = item["exp_rank"]
                orig_cov = float(item["orig_cov"])  # type: ignore[arg-type]
                is_strict = bool(item["is_strict"])
                hit_tier: HitTierId = (
                    "STRONG" if orig_cov >= FROZEN_COVERAGE_GATE_THRESHOLD else "WEAK"
                )

                score = 0.0
                if isinstance(orig_rank, int):
                    cov_factor = 0.25 + 0.75 * orig_cov
                    score += (w_orig * cov_factor) / (rrf_k + orig_rank)
                    if is_strict:
                        score += strict_bonus

                if isinstance(exp_rank, int):
                    chunk_toks = snap.chunk_token_sets.get(cid_str, set())
                    matched_groups = sum(1 for g in phrase_token_sets if chunk_toks & g)
                    group_ratio = min(matched_groups / max(len(phrase_token_sets), 1), 1.0)
                    exp_factor = 0.80 + 0.20 * group_ratio
                    if precision_guard_active and orig_cov == 0.0:
                        exp_factor *= 0.50
                    score += (w_exp * exp_factor) / (rrf_k + exp_rank)

                p_id = str(item["pref_id"])
                ref_title, ref_year = ref_meta.get(p_id, ("未知文献", None))
                prt_raw = item["printed_page"]
                clean_prt = str(prt_raw).strip() if prt_raw is not None and str(prt_raw).strip() else None
                raw_txt = str(item["raw_text"])
                snippet_html, segments = build_highlight_snippet(raw_txt, highlight_terms)

                scored_hits.append(
                    SearchHitOut(
                        chunk_id=cid_str,
                        doc_id=str(item["doc_id"]),
                        pref_id=p_id,
                        ref_title=ref_title,
                        ref_year=ref_year,
                        physical_page=int(item["physical_page"]),  # type: ignore[arg-type]
                        printed_page=clean_prt,
                        chunk_index=int(item["chunk_index"]),  # type: ignore[arg-type]
                        score=round(score, 6),
                        orig_coverage=round(orig_cov, 4),
                        hit_tier=hit_tier,
                        orig_rank=orig_rank if isinstance(orig_rank, int) else None,
                        exp_rank=exp_rank if isinstance(exp_rank, int) else None,
                        is_strict_anchor=is_strict,
                        raw_text=raw_txt,
                        highlight_snippet=snippet_html,
                        highlight_segments=segments,
                    )
                )

            scored_hits.sort(
                key=lambda h: (
                    h.score,
                    h.orig_coverage,
                    -(h.orig_rank if h.orig_rank is not None else 9999),
                    -(h.exp_rank if h.exp_rank is not None else 9999),
                ),
                reverse=True,
            )

            local_ms = (time.perf_counter() - t_local) * 1000.0
            return scored_hits[:top_k], fusion_detail, round(max_orig_cov, 4), round(local_ms, 3)
        finally:
            conn.close()

    async def search_project(
        self,
        *,
        project_id: str,
        query: str,
        top_k: int = 10,
        pref_id: Optional[str] = None,
        enable_query_expansion: bool = False,
        expander_provider: ExpanderProviderId = "local_academic",
        timeout_ms: float = DEFAULT_EXPANSION_TIMEOUT_MS,
        language: Optional[str] = None,
        prompt_version_override: Optional[str] = None,
        expansion_config_version_override: Optional[str] = None,
        coordinator: AsyncExpansionCoordinator,
    ) -> ProjectSearchResponse:
        t_all = time.perf_counter()

        # M2.1 显式等待 jieba 后台预热就绪事件（预热失败或超时立即唤醒并进入降级错误分支，绝不死等）
        jieba_ok, jieba_err = await asyncio.to_thread(wait_for_jieba_ready, 10.0)
        jieba_degrade_reason = f"jieba_warmup_failed:{jieba_err}" if not jieba_ok else None

        # 严格去停用词原始查询词（专供单切片 IDF 覆盖率与 STRONG/WEAK 判定，语料库缺词按最大 IDF 计入分母）
        strict_non_stop_toks = unique_preserve_order(
            tokenize_for_fts(query, drop_stopwords=True, force_fallback=(not jieba_ok))
        )
        orig_toks = extract_query_tokens(query, force_fallback=(not jieba_ok))

        if not orig_toks:
            total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
            return ProjectSearchResponse(
                project_id=project_id,
                query=query,
                retrieval_tier="NONE",
                matched_doc_count=0,
                top5_max_orig_coverage=0.0,
                search_mode="basic",
                fallback_reason=jieba_degrade_reason or "empty_query_tokens",
                degraded=not jieba_ok,
                degrade_reason=jieba_degrade_reason,
                fusion_mode="empty_safe_noop",
                max_orig_coverage=0.0,
                expanded_terms=[],
                cache_hit=False,
                local_retrieval_ms=0.0,
                expansion_ms=0.0,
                total_ms=total_ms,
                hits=[],
            )

        if not enable_query_expansion:
            hits, max_cov, local_ms = self._run_local_baseline_sync(
                project_id=project_id,
                pref_id=pref_id,
                orig_toks=orig_toks,
                strict_non_stop_toks=strict_non_stop_toks,
                raw_query=query,
                top_k=top_k,
            )
            r_tier, doc_cnt, top5_cov = summarize_retrieval_tier(hits)
            total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
            return ProjectSearchResponse(
                project_id=project_id,
                query=query,
                retrieval_tier=r_tier,
                matched_doc_count=doc_cnt,
                top5_max_orig_coverage=top5_cov,
                search_mode="basic",
                fallback_reason=jieba_degrade_reason or "expansion_disabled",
                degraded=not jieba_ok,
                degrade_reason=jieba_degrade_reason,
                fusion_mode="fts5_bm25_only",
                max_orig_coverage=max_cov,
                expanded_terms=[],
                cache_hit=False,
                local_retrieval_ms=local_ms,
                expansion_ms=0.0,
                total_ms=total_ms,
                hits=hits,
            )

        exp_res: ExpansionResult = await coordinator.expand(
            query,
            provider_id=expander_provider,
            timeout_ms=timeout_ms,
            language=language,
            prompt_version_override=prompt_version_override,
            config_version_override=expansion_config_version_override,
        )
        ck_fp = exp_res.cache_key.fingerprint() if exp_res.cache_key is not None else None
        ck_dict = exp_res.cache_key.to_components_dict() if exp_res.cache_key is not None else None

        if exp_res.degraded or not exp_res.expanded_terms:
            hits, max_cov, local_ms = self._run_local_baseline_sync(
                project_id=project_id,
                pref_id=pref_id,
                orig_toks=orig_toks,
                strict_non_stop_toks=strict_non_stop_toks,
                raw_query=query,
                top_k=top_k,
            )
            r_tier, doc_cnt, top5_cov = summarize_retrieval_tier(hits)
            total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
            reason = exp_res.degrade_reason or "empty_expansion_terms"
            if jieba_degrade_reason:
                reason = f"{reason};{jieba_degrade_reason}"
            return ProjectSearchResponse(
                project_id=project_id,
                query=query,
                retrieval_tier=r_tier,
                matched_doc_count=doc_cnt,
                top5_max_orig_coverage=top5_cov,
                search_mode="basic",
                fallback_reason=reason,
                degraded=True,
                degrade_reason=reason,
                fusion_mode="fts5_bm25_only",
                max_orig_coverage=max_cov,
                expanded_terms=[],
                cache_hit=False,
                cache_key_fingerprint=ck_fp,
                cache_key_components=ck_dict,
                local_retrieval_ms=local_ms,
                expansion_ms=exp_res.latency_ms,
                total_ms=total_ms,
                hits=hits,
            )

        fts_exp, phrase_token_sets, novel_highlight_terms = self._build_expansion_fts_expr(
            orig_toks,
            exp_res.expanded_terms,
            force_fallback_tokenizer=(not jieba_ok),
        )
        if not fts_exp:
            hits, max_cov, local_ms = self._run_local_baseline_sync(
                project_id=project_id,
                pref_id=pref_id,
                orig_toks=orig_toks,
                strict_non_stop_toks=strict_non_stop_toks,
                raw_query=query,
                top_k=top_k,
            )
            r_tier, doc_cnt, top5_cov = summarize_retrieval_tier(hits)
            total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
            reason = "no_novel_expansion_tokens"
            if jieba_degrade_reason:
                reason = f"{reason};{jieba_degrade_reason}"
            return ProjectSearchResponse(
                project_id=project_id,
                query=query,
                retrieval_tier=r_tier,
                matched_doc_count=doc_cnt,
                top5_max_orig_coverage=top5_cov,
                search_mode="basic",
                fallback_reason=reason,
                degraded=True,
                degrade_reason=reason,
                fusion_mode="fts5_bm25_only",
                max_orig_coverage=max_cov,
                expanded_terms=exp_res.expanded_terms,
                cache_hit=exp_res.cache_hit,
                cache_key_fingerprint=ck_fp,
                cache_key_components=ck_dict,
                local_retrieval_ms=local_ms,
                expansion_ms=exp_res.latency_ms,
                total_ms=total_ms,
                hits=hits,
            )

        hits, fusion_detail, max_cov, local_ms = self._run_guarded_rrf_sync(
            project_id=project_id,
            pref_id=pref_id,
            orig_toks=orig_toks,
            strict_non_stop_toks=strict_non_stop_toks,
            raw_query=query,
            expanded_terms=exp_res.expanded_terms,
            fts_exp=fts_exp,
            phrase_token_sets=phrase_token_sets,
            novel_highlight_terms=novel_highlight_terms,
            top_k=top_k,
        )
        r_tier, doc_cnt, top5_cov = summarize_retrieval_tier(hits)
        total_ms = round((time.perf_counter() - t_all) * 1000.0, 3)
        search_mode: SearchModeId = "expanded"
        return ProjectSearchResponse(
            project_id=project_id,
            query=query,
            retrieval_tier=r_tier,
            matched_doc_count=doc_cnt,
            top5_max_orig_coverage=top5_cov,
            search_mode=search_mode,
            fallback_reason=None,
            degraded=not jieba_ok,
            degrade_reason=jieba_degrade_reason,
            fusion_mode=fusion_detail,
            max_orig_coverage=max_cov,
            expanded_terms=exp_res.expanded_terms,
            cache_hit=exp_res.cache_hit,
            cache_key_fingerprint=ck_fp,
            cache_key_components=ck_dict,
            local_retrieval_ms=local_ms,
            expansion_ms=exp_res.latency_ms,
            total_ms=total_ms,
            hits=hits,
        )
