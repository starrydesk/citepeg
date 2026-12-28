"""
CitePeg · 引锚 v1.0.0 — 双栏与复杂学术版式 PDF 解析器协调层与 Windows Job Object 子进程池（Milestone 2.1 加固版）：
1. 轻量 Worker 导入边界：子进程仅通过 `backend.pdf_worker` 加载标准库与 `pymupdf<2`，
   绝不在子进程中重复导入 FastAPI、SQLAlchemy 或 `jieba`；切块分词由已后台预热 `jieba` 的主进程统一完成；
2. Windows Job Object (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)：所有 PDF 解析 worker 子进程启动后第一时间绑定进
   Job Object，即便主进程 `CitePeg.exe` 被任务管理器或 `taskkill /F` 强杀，内核也会自动清场全部 worker；
3. 解析超时真杀进程与 BrokenProcessPool 自愈：基于单槽位隔离的 `ProcessPoolExecutor(max_workers=1)`，
   超时时绝不只放弃 `Future`，而是立即强杀卡死的 worker 进程并自动重建槽位；若因底层崩溃进入 `BrokenProcessPool`
   状态亦自动重建自愈，绝不阻塞后续导入；
4. 基础资源上限：统一强校验文件大小上限、最大页数上限与单次解析超时上限。
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, TimeoutError as FuturesTimeoutError
from concurrent.futures.process import BrokenProcessPool
import contextlib
from dataclasses import dataclass, field
import logging
import multiprocessing
from pathlib import Path
import threading
from typing import Any, Optional

from backend.pdf_worker import (
    DEFAULT_MAX_PDF_BYTES,
    DEFAULT_MAX_PDF_PAGES,
    DEFAULT_PDF_PARSE_TIMEOUT_SEC,
    MAX_PDF_PARSE_TIMEOUT_SEC,
    PdfResourceLimitError,
    RawPdfParseOutput,
    clean_text_lines,
    extract_pdf_layout_raw,
    join_text_lines,
    worker_parse_pdf_task,
    worker_ping_and_audit,
)
from backend.tokenizer import tokenize_for_fts
from backend.win32_primitives import WindowsJobObjectGuard

logger = logging.getLogger("paperpilot.pdf_parser")


@dataclass
class ParsedPageInfo:
    physical_page: int
    extracted_printed_page: Optional[str]
    extracted_source: str  # "page_label" | "edge_candidate" | "none"
    filtered_header_footer: list[str] = field(default_factory=list)
    paragraph_count: int = 0


@dataclass
class ParsedChunkItem:
    physical_page: int
    chunk_index: int
    raw_text: str
    segmented_text: str


@dataclass
class PdfParseOutput:
    page_count: int
    has_page_labels: bool
    inferred_title: str
    pages: list[ParsedPageInfo]
    chunks: list[ParsedChunkItem]


class PdfParseSubprocessError(RuntimeError):
    pass


class PdfParseTimeoutError(PdfParseSubprocessError):
    pass


class PdfInvalidTimeoutConfigError(ValueError):
    pass


def _hydrate_segmented_output(raw_out: RawPdfParseOutput) -> PdfParseOutput:
    """在主进程内使用已预热的 jieba（或降级分词器）为切块补齐 segmented_text。"""
    pages = [
        ParsedPageInfo(
            physical_page=p.physical_page,
            extracted_printed_page=p.extracted_printed_page,
            extracted_source=p.extracted_source,
            filtered_header_footer=list(p.filtered_header_footer),
            paragraph_count=p.paragraph_count,
        )
        for p in raw_out.pages
    ]
    chunks: list[ParsedChunkItem] = []
    for c in raw_out.chunks:
        seg = " ".join(tokenize_for_fts(c.raw_text, drop_stopwords=False))
        chunks.append(
            ParsedChunkItem(
                physical_page=c.physical_page,
                chunk_index=c.chunk_index,
                raw_text=c.raw_text,
                segmented_text=seg,
            )
        )
    return PdfParseOutput(
        page_count=raw_out.page_count,
        has_page_labels=raw_out.has_page_labels,
        inferred_title=raw_out.inferred_title,
        pages=pages,
        chunks=chunks,
    )


def _hydrate_segmented_output_from_dict(raw_dict: dict[str, Any]) -> PdfParseOutput:
    pages = [ParsedPageInfo(**p) for p in raw_dict["pages"]]
    chunks: list[ParsedChunkItem] = []
    for c in raw_dict["chunks"]:
        raw_text = str(c["raw_text"])
        seg = " ".join(tokenize_for_fts(raw_text, drop_stopwords=False))
        chunks.append(
            ParsedChunkItem(
                physical_page=int(c["physical_page"]),
                chunk_index=int(c["chunk_index"]),
                raw_text=raw_text,
                segmented_text=seg,
            )
        )
    return PdfParseOutput(
        page_count=int(raw_dict["page_count"]),
        has_page_labels=bool(raw_dict["has_page_labels"]),
        inferred_title=str(raw_dict["inferred_title"]),
        pages=pages,
        chunks=chunks,
    )


def parse_pdf_file(
    pdf_path: str | Path,
    *,
    max_chunk_chars: int = 320,
    header_ratio: float = 0.075,
    footer_ratio: float = 0.925,
    max_file_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> PdfParseOutput:
    """
    本地直接解析入口（供单测调用）：执行几何提取并补齐分词结果。
    """
    raw_out = extract_pdf_layout_raw(
        pdf_path,
        max_chunk_chars=max_chunk_chars,
        header_ratio=header_ratio,
        footer_ratio=footer_ratio,
        max_file_bytes=max_file_bytes,
        max_pages=max_pages,
    )
    return _hydrate_segmented_output(raw_out)


def resolve_effective_printed_page(
    *,
    physical_page: int,
    extracted_printed_page: Optional[str],
    extracted_source: str,
    page_offset: Optional[int],
    has_manual_override: bool,
    manual_printed_page: Optional[str],
) -> tuple[Optional[str], str]:
    """
    计算单页最终生效的 printed_page 与来源标识：
    1. 用户单页手动覆写优先（若手动清空则为 None，来源 "manual"）；
    2. 其次应用文献级全局 page_offset（printed = physical_page + page_offset；若 <= 0 则不强填负数，回退自动提取或 None）；
    3. 再次采用解析期提取的 Page Label 或边缘页码候选；
    4. 以上均无时严格返回 (None, "none") —— 绝不静默把 physical_page 充当 printed_page！
    """
    if has_manual_override:
        clean_manual = manual_printed_page.strip() if manual_printed_page else None
        return (clean_manual if clean_manual else None), "manual"

    if page_offset is not None:
        shifted = physical_page + int(page_offset)
        if shifted >= 1:
            return str(shifted), "offset"

    if extracted_printed_page is not None and extracted_printed_page.strip():
        src = extracted_source if extracted_source in ("page_label", "edge_candidate") else "edge_candidate"
        return extracted_printed_page.strip(), src

    return None, "none"


def validate_parse_timeout_sec(
    timeout_sec: Optional[float],
    *,
    default_timeout_sec: float = DEFAULT_PDF_PARSE_TIMEOUT_SEC,
    max_timeout_sec: float = MAX_PDF_PARSE_TIMEOUT_SEC,
) -> float:
    """校验并返回有效的单次 PDF 解析超时秒数，超限或非法时显式拒绝。"""
    if timeout_sec is None:
        return float(default_timeout_sec)
    val = float(timeout_sec)
    if val <= 0.0 or val > max_timeout_sec:
        raise PdfInvalidTimeoutConfigError(
            f"单次 PDF 解析超时时间必须在 (0, {max_timeout_sec:.0f}] 秒范围内，实际传入: {timeout_sec}"
        )
    return val


class _IsolatedProcessPoolSlot:
    """
    单 worker ProcessPoolExecutor 隔离槽位：
    - 每个槽位独占一个 ProcessPoolExecutor(max_workers=1)，使得超时强杀只精确处决卡死的那一个 worker，
      绝不误伤并发执行其他 PDF 解析任务的兄弟槽位；
    - worker 创建后立即握手获取真实 PID 并绑定进 Windows Job Object (KILL_ON_JOB_CLOSE)；
    - 超时强杀或遇到 BrokenProcessPool 时自动销毁旧池并重建新池。
    """

    def __init__(
        self,
        slot_id: int,
        ctx: multiprocessing.context.SpawnContext,
        get_job_guard: Any,
    ) -> None:
        self.slot_id = slot_id
        self._ctx = ctx
        self._get_job_guard = get_job_guard
        self.lock = threading.Lock()
        self._executor: Optional[ProcessPoolExecutor] = None
        self.worker_pid: Optional[int] = None
        self.job_assigned: bool = False
        self.last_forbidden_modules: list[str] = []
        self.timeout_kills: int = 0
        self.broken_rebuilds: int = 0

    def ensure_ready(self) -> ProcessPoolExecutor:
        if self._executor is not None:
            return self._executor

        executor = ProcessPoolExecutor(max_workers=1, mp_context=self._ctx)
        try:
            ping_info = executor.submit(worker_ping_and_audit).result(timeout=12.0)
            pid = int(ping_info["pid"])
            forbidden = list(ping_info.get("forbidden_loaded") or [])
            if forbidden:
                logger.warning("PDF worker 子进程检测到非预期重型模块导入: %s", forbidden)
            self.worker_pid = pid
            self.last_forbidden_modules = forbidden

            job_guard: Optional[WindowsJobObjectGuard] = self._get_job_guard()
            assigned = False
            if job_guard is not None and job_guard.active:
                assigned = job_guard.assign_pid(pid)
                for proc in (getattr(executor, "_processes", None) or {}).values():
                    if getattr(proc, "pid", None):
                        job_guard.assign_pid(int(proc.pid))
            self.job_assigned = assigned
            self._executor = executor
            return executor
        except Exception:
            self._terminate_and_discard_executor(executor, self.worker_pid)
            self._executor = None
            self.worker_pid = None
            self.job_assigned = False
            raise

    @staticmethod
    def _terminate_and_discard_executor(
        executor: Optional[ProcessPoolExecutor],
        known_pid: Optional[int],
    ) -> None:
        if executor is None:
            if known_pid:
                WindowsJobObjectGuard.terminate_pid_now(known_pid)
            return

        procs = list((getattr(executor, "_processes", None) or {}).values())
        for proc in procs:
            with contextlib.suppress(Exception):
                if proc.is_alive():
                    proc.kill()
        if known_pid:
            WindowsJobObjectGuard.terminate_pid_now(known_pid)

        for proc in procs:
            with contextlib.suppress(Exception):
                proc.join(timeout=2.0)

        with contextlib.suppress(Exception):
            executor.shutdown(wait=False, cancel_futures=True)

    def force_kill_and_rebuild(self, *, reason: str, should_rebuild: bool = True) -> None:
        old_exec = self._executor
        old_pid = self.worker_pid
        self._executor = None
        self.worker_pid = None
        self.job_assigned = False

        if reason == "timeout":
            self.timeout_kills += 1
        elif reason == "broken_pool":
            self.broken_rebuilds += 1

        self._terminate_and_discard_executor(old_exec, old_pid)

        if should_rebuild:
            with contextlib.suppress(Exception):
                self.ensure_ready()

    def shutdown_gracefully(self) -> None:
        old_exec = self._executor
        old_pid = self.worker_pid
        self._executor = None
        self.worker_pid = None
        self.job_assigned = False
        if old_exec is None:
            return
        try:
            old_exec.shutdown(wait=True, cancel_futures=True)
        except Exception:
            self._terminate_and_discard_executor(old_exec, old_pid)


class PdfParseSubprocessPool:
    """
    独立 PDF 解析子进程池（默认最大并发度 = 2，由 FastAPI lifespan 统一管理生命周期）：
    - Windows Job Object (KILL_ON_JOB_CLOSE) 防主进程强杀留孤儿；
    - 超时真正强杀卡死 worker 进程 + BrokenProcessPool 自动重建自愈；
    - 轻量 worker 导入隔离（子进程不导入 FastAPI、SQLAlchemy、jieba）。
    """

    def __init__(
        self,
        max_workers: int = 2,
        default_timeout_sec: float = DEFAULT_PDF_PARSE_TIMEOUT_SEC,
        max_timeout_sec: float = MAX_PDF_PARSE_TIMEOUT_SEC,
        max_file_bytes: int = DEFAULT_MAX_PDF_BYTES,
        max_pages: int = DEFAULT_MAX_PDF_PAGES,
    ) -> None:
        if not (1 <= max_workers <= 2):
            raise ValueError("架构规范限定 PDF 解析子进程池并发度为 1~2")
        self.max_workers = max_workers
        self.default_timeout_sec = default_timeout_sec
        self.max_timeout_sec = max_timeout_sec
        self.max_file_bytes = max_file_bytes
        self.max_pages = max_pages

        self._ctx = multiprocessing.get_context("spawn")
        self._job_guard: Optional[WindowsJobObjectGuard] = None
        self._job_lock = threading.Lock()
        self._slots = [
            _IsolatedProcessPoolSlot(idx, self._ctx, self._ensure_job_guard)
            for idx in range(max_workers)
        ]
        self._sema = threading.BoundedSemaphore(max_workers)
        self._rr_lock = threading.Lock()
        self._rr_idx = 0
        self._closed = False

    def _ensure_job_guard(self) -> WindowsJobObjectGuard:
        with self._job_lock:
            if self._job_guard is None:
                self._job_guard = WindowsJobObjectGuard()
            return self._job_guard

    def start(self) -> None:
        """由 FastAPI lifespan startup 调用，初始化 Windows Job Object（worker 按需惰性拉起以保护冷启动速度）。"""
        self._closed = False
        self._ensure_job_guard()

    def _acquire_free_slot(self) -> _IsolatedProcessPoolSlot:
        for slot in self._slots:
            if slot.lock.acquire(blocking=False):
                return slot
        with self._rr_lock:
            slot = self._slots[self._rr_idx % len(self._slots)]
            self._rr_idx += 1
        slot.lock.acquire()
        return slot

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "closed": self._closed,
            "max_workers": self.max_workers,
            "job_object_active": bool(self._job_guard and self._job_guard.active),
            "limits": {
                "max_file_bytes": self.max_file_bytes,
                "max_pages": self.max_pages,
                "default_timeout_sec": self.default_timeout_sec,
                "max_timeout_sec": self.max_timeout_sec,
            },
            "slots": [
                {
                    "slot_id": s.slot_id,
                    "worker_pid": s.worker_pid,
                    "job_assigned": s.job_assigned,
                    "forbidden_modules": s.last_forbidden_modules,
                    "timeout_kills": s.timeout_kills,
                    "broken_rebuilds": s.broken_rebuilds,
                }
                for s in self._slots
            ],
        }

    def parse_sync(
        self,
        pdf_path: str | Path,
        *,
        max_chunk_chars: int = 320,
        timeout_sec: Optional[float] = None,
        simulate_hang_sec: float = 0.0,
        simulate_crash: bool = False,
    ) -> PdfParseOutput:
        if self._closed:
            raise PdfParseSubprocessError("PDF 解析子进程池已关闭")

        effective_timeout = validate_parse_timeout_sec(
            timeout_sec,
            default_timeout_sec=self.default_timeout_sec,
            max_timeout_sec=self.max_timeout_sec,
        )

        resolved_pdf = Path(pdf_path).resolve()
        if not resolved_pdf.is_file():
            raise PdfParseSubprocessError(f"PDF 文件不存在: {resolved_pdf}")
        file_bytes = resolved_pdf.stat().st_size
        if self.max_file_bytes > 0 and file_bytes > self.max_file_bytes:
            limit_mb = round(self.max_file_bytes / (1024 * 1024), 2)
            actual_mb = round(file_bytes / (1024 * 1024), 2)
            raise PdfResourceLimitError(
                "PDF_TOO_LARGE",
                f"PDF 文件大小 ({actual_mb} MB) 超过解析保护上限 ({limit_mb} MB)",
            )

        self._ensure_job_guard()
        self._sema.acquire()
        slot = self._acquire_free_slot()
        try:
            try:
                executor = slot.ensure_ready()
            except BrokenProcessPool as exc:
                slot.force_kill_and_rebuild(reason="broken_pool", should_rebuild=(not self._closed))
                executor = slot.ensure_ready()
                logger.warning("PDF 解析槽位 #%d 启动时从 BrokenProcessPool 自动重建: %s", slot.slot_id, exc)

            fut = executor.submit(
                worker_parse_pdf_task,
                str(resolved_pdf),
                int(max_chunk_chars),
                int(self.max_file_bytes),
                int(self.max_pages),
                float(simulate_hang_sec),
                bool(simulate_crash),
            )
            try:
                task_res: dict[str, Any] = fut.result(timeout=effective_timeout)
            except FuturesTimeoutError as exc:
                killed_pid = slot.worker_pid
                slot.force_kill_and_rebuild(reason="timeout", should_rebuild=(not self._closed))
                raise PdfParseTimeoutError(
                    f"PDF 解析超时（>{effective_timeout:.1f}s），已强杀卡死 worker 子进程 (pid={killed_pid}) 并自动重建槽位"
                ) from exc
            except BrokenProcessPool as exc:
                crashed_pid = slot.worker_pid
                slot.force_kill_and_rebuild(reason="broken_pool", should_rebuild=(not self._closed))
                raise PdfParseSubprocessError(
                    f"BrokenProcessPool: PDF 解析子进程异常终止 (pid={crashed_pid})，进程池已自动重建自愈"
                ) from exc
            except PdfResourceLimitError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise PdfParseSubprocessError(f"{type(exc).__name__}: {exc}") from exc

            if not task_res.get("ok", True):
                limit_code = task_res.get("limit_code")
                err_msg = str(task_res.get("error") or "未知解析错误")
                if limit_code:
                    raise PdfResourceLimitError(str(limit_code), err_msg)
                err_type = str(task_res.get("error_type") or "RuntimeError")
                raise PdfParseSubprocessError(f"{err_type}: {err_msg}")

            slot.last_forbidden_modules = list(task_res.get("forbidden_loaded") or [])
            return _hydrate_segmented_output_from_dict(task_res["output"])
        finally:
            slot.lock.release()
            self._sema.release()

    def close(self) -> None:
        self._closed = True
        for slot in self._slots:
            with slot.lock:
                slot.shutdown_gracefully()
        with self._job_lock:
            if self._job_guard is not None:
                self._job_guard.close()
                self._job_guard = None
