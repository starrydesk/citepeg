"""
中英文学术文本分词与 SQLite FTS5 安全查询转义模块（严格沿用 PoC #5 & PoC #7 锁定规范 + M2.1 预热失败兜底）：
1. FTS5 虚表分词器统一配合：tokenize = "unicode61 tokenchars '-/.'"
2. 保留含 '-' / '/' 的学术标准编号与复合词元（如 GB/T、7714-2025、citeproc-js），其余片段采用 jieba.cut_for_search；
3. 所有送入 FTS5 MATCH 的词元统一经双引号字面量转义（escape_fts_token），彻底阻断 '-' / 'NOT' / ':' / '*' 等语法冲突与注入；
4. M2.1 稳定性加固：为 jieba 后台线程预热补齐显式 `ready` 事件与错误状态分支（error path）——
   一旦预热失败，记录错误并在 finally 中立即置位 ready 事件唤醒所有等待方，自动切换内置轻量正则+CJK 分词降级兜底，绝不让首次检索无限期死等。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Iterable, Optional

import jieba

logger = logging.getLogger("paperpilot.tokenizer")

# 中文及英文常见检索降噪停用词表（沿用 PoC #5 + PoC #7）
CN_STOPWORDS: set[str] = {
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一", "一个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "自己", "这", "如何", "怎么", "什么", "时候", "那批", "以及", "并", "与", "为",
    "对", "将", "通过", "进行", "中", "里", "呢", "吗", "啊", "把", "被", "让",
    "等", "及", "其", "该", "可", "the", "of", "in", "and", "to", "a", "for", "with", "on", "by",
}

# 允许保留中英文词、数字及常见学术编号连字符/斜杠/点号
TOKEN_CLEAN_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff./\-_]*$")
CODE_PATTERN = re.compile(r"[A-Za-z0-9]+(?:[/-][A-Za-z0-9]+)+")
FALLBACK_ASCII_OR_CJK_RE = re.compile(r"[A-Za-z0-9]+(?:[./\-_][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")


def _default_jieba_init_probe() -> None:
    list(jieba.cut_for_search("预热中文学术分词器 GB/T 7714-2025"))


class JiebaWarmupController:
    """
    显式管理 jieba 后台线程预热生命周期：
    - 具备显式 `ready_event` (threading.Event) 与错误状态分支；
    - 无论预热成功或抛出任何异常，`finally` 块必然触发 `ready_event.set()` 立即唤醒所有等待方；
    - 支持有限超时等待，杜绝首次检索无限期死等。
    """

    def __init__(self, init_fn: Callable[[], None] = _default_jieba_init_probe) -> None:
        self._init_fn = init_fn
        self._lock = threading.Lock()
        self.ready_event = threading.Event()
        self._started = False
        self._succeeded = False
        self._error_message: Optional[str] = None
        self._duration_ms: Optional[float] = None

    def start_background(self) -> None:
        """幂等提交后台预热守护线程。"""
        with self._lock:
            if self._started:
                return
            self._started = True

        threading.Thread(
            target=self._run_warmup,
            name="paperpilot-jieba-warmup",
            daemon=True,
        ).start()

    def _run_warmup(self) -> None:
        t0 = time.perf_counter()
        try:
            self._init_fn()
            dur = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._lock:
                self._succeeded = True
                self._error_message = None
                self._duration_ms = dur
        except BaseException as exc:  # noqa: BLE001
            dur = round((time.perf_counter() - t0) * 1000.0, 2)
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.error("jieba 后台预热失败，将立即唤醒等待方并启用正则分词降级兜底: %s", err_msg)
            with self._lock:
                self._succeeded = False
                self._error_message = err_msg
                self._duration_ms = dur
        finally:
            # 核心保障：无论成功还是异常，无条件置位 ready 事件，确保零死等
            self.ready_event.set()

    def wait_ready(self, timeout_sec: float = 10.0) -> tuple[bool, Optional[str]]:
        """
        等待预热完成并返回 `(succeeded, error_message)`。
        若尚未启动则自动触发后台启动；若超出 timeout_sec 仍未响应则立即返回超时降级状态。
        """
        if not self._started:
            self.start_background()

        signaled = self.ready_event.wait(timeout=max(0.01, float(timeout_sec)))
        if not signaled:
            timeout_msg = f"jieba_warmup_timeout_{timeout_sec:.1f}s"
            logger.error("等待 jieba 预热超时 (%s)，立即降级返回防止检索死等", timeout_msg)
            return False, timeout_msg

        with self._lock:
            return self._succeeded, self._error_message

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            if not self._started:
                state = "idle"
            elif not self.ready_event.is_set():
                state = "warming"
            elif self._succeeded:
                state = "ready"
            else:
                state = "failed"
            return {
                "state": state,
                "ready": self.ready_event.is_set(),
                "succeeded": self._succeeded,
                "error": self._error_message,
                "duration_ms": self._duration_ms,
            }


_GLOBAL_WARMUP = JiebaWarmupController()


def start_jieba_warmup_background() -> None:
    """在后台线程幂等启动 jieba 词典预热。"""
    _GLOBAL_WARMUP.start_background()


def wait_for_jieba_ready(timeout_sec: float = 10.0) -> tuple[bool, Optional[str]]:
    """显式等待全局 jieba 预热完成或失败唤醒。"""
    return _GLOBAL_WARMUP.wait_ready(timeout_sec=timeout_sec)


def get_jieba_warmup_status() -> dict[str, Any]:
    """获取当前 jieba 预热健康状态快照。"""
    return _GLOBAL_WARMUP.status_snapshot()


def warmup_jieba(timeout_sec: float = 10.0) -> bool:
    """兼容同步预热入口：等待预热完成并返回是否成功（失败不阻塞、不抛未捕获异常）。"""
    ok, _err = _GLOBAL_WARMUP.wait_ready(timeout_sec=timeout_sec)
    return ok


def _fallback_tokenize_segment(segment: str, drop_stopwords: bool = False) -> list[str]:
    """当 jieba 预热异常或超时不可用时的内置零依赖学术分词降级兜底（英文词元 + CJK 单字/双字切分）。"""
    out: list[str] = []
    for m in FALLBACK_ASCII_OR_CJK_RE.finditer(segment):
        piece = m.group(0).strip().lower()
        if not piece:
            continue
        if piece.isascii():
            if TOKEN_CLEAN_RE.match(piece) and not (drop_stopwords and piece in CN_STOPWORDS):
                out.append(piece)
        else:
            # 连续中文片段：输出双字 bigram + 单字以保障基础 FTS5 召回
            n = len(piece)
            if n == 1:
                if not (drop_stopwords and piece in CN_STOPWORDS):
                    out.append(piece)
            else:
                for i in range(n - 1):
                    bg = piece[i : i + 2]
                    if not (drop_stopwords and bg in CN_STOPWORDS):
                        out.append(bg)
                for ch in piece:
                    if not (drop_stopwords and ch in CN_STOPWORDS):
                        out.append(ch)
    return out


def tokenize_for_fts(
    text: str,
    drop_stopwords: bool = False,
    *,
    force_fallback: bool = False,
) -> list[str]:
    """
    中英文混合学术分词：
    - 优先识别并整体保护 GB/T、7714-2025、citeproc-js 等带 '/' 或 '-' 的复合学术标识；
    - 若 jieba 预热就绪则使用 jieba.cut_for_search 生成细粒度检索词元；
    - 若 jieba 预热失败/超时（或显式 force_fallback=True），自动切换轻量降级分词器，绝不死等或崩溃。
    """
    if not text:
        return []

    use_jieba = False
    if not force_fallback:
        ok, _err = wait_for_jieba_ready(timeout_sec=10.0)
        use_jieba = ok

    cleaned_input = text.replace("\x00", " ")
    tokens: list[str] = []
    parts = re.split(r"([A-Za-z0-9]+(?:[/-][A-Za-z0-9]+)+)", cleaned_input)
    for part in parts:
        if not part:
            continue
        if CODE_PATTERN.fullmatch(part):
            tokens.append(part.lower())
        elif use_jieba:
            try:
                for tok in jieba.cut_for_search(part):
                    tok = tok.strip().lower()
                    if not tok:
                        continue
                    if not TOKEN_CLEAN_RE.match(tok):
                        continue
                    if drop_stopwords and tok in CN_STOPWORDS:
                        continue
                    tokens.append(tok)
            except Exception as exc:  # noqa: BLE001
                logger.warning("jieba 分词运行期异常，自动回退正则分词: %s", exc)
                tokens.extend(_fallback_tokenize_segment(part, drop_stopwords=drop_stopwords))
        else:
            tokens.extend(_fallback_tokenize_segment(part, drop_stopwords=drop_stopwords))
    return tokens


def unique_preserve_order(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def extract_query_tokens(query: str, *, force_fallback: bool = False) -> list[str]:
    """提取查询词元；若去停用词后为空，则回退尝试保留停用词的合法词元，仍为空则返回 []。"""
    toks = unique_preserve_order(
        tokenize_for_fts(query, drop_stopwords=True, force_fallback=force_fallback)
    )
    if not toks:
        toks = unique_preserve_order(
            tokenize_for_fts(query, drop_stopwords=False, force_fallback=force_fallback)
        )
    return toks


def escape_fts_token(tok: str) -> str:
    """
    将单个词元转义为 FTS5 安全双引号字面量。
    在 FTS5 中，双引号包裹的字符串将 '-' / 'NOT' / 'OR' / 'AND' / 'NEAR' / ':' / '*' / '^' 均视为普通字符。
    """
    safe = tok.replace("\x00", "").replace('"', '""').strip()
    return f'"{safe}"'
