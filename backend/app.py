"""
CitePeg FastAPI 应用工厂（Milestone 1 + Milestone 2 + Milestone 2.1 稳定性加固）：
- Host 请求头强校验（防范 DNS Rebinding）
- X-Session-Token 鉴权中间件（所有 /api/* 请求必须携带）
- FastAPI lifespan 统一生命周期管理（Windows Job Object 子进程池、异步扩展协调器与 SQLite Engine 关闭）
- 全程走 SQLAlchemy 2.0 BEGIN IMMEDIATE 短事务；正文/文献/章节/Locator/样式变更统一递增 project_revision
- PDF 稳定性加固（M2.1）：
  1) 临时文件流式写入 + fsync + 原子重命名落盘，按 SHA-256 哈希去重；
  2) 启动自检双向对账：自动回滚中断的半成品导入、标记未完成绑定为 failed、清理孤儿/残缺临时文件；
  3) 解析入口强校验文件体积上限、页数上限与单次解析超时上限；超时强杀 worker 与 BrokenProcessPool 自动自愈。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select, text, update

from backend.ai_writer import AiWritingCoordinator
from backend.byok_adapter import (
    ByokConfigManager,
    ByokError,
    ByokHttpClientAdapter,
    ByokPublicStatus,
    install_byok_log_redaction,
    redact_sensitive_text,
)
from backend.config import AppPaths
from backend.database import CURRENT_SCHEMA_VERSION, DatabaseManager, verify_sqlite_integrity
from backend.docx_exporter import SectionSnapshot, export_project_to_docx
from backend.project_archive import (
    ProjectArchiveError,
    export_project_to_zip,
    import_project_from_zip,
)
from backend.models import (
    CitationLocator,
    PdfChunk,
    Project,
    ProjectReference,
    ReferenceDocument,
    ReferencePage,
    Section,
)
from backend.pdf_parser import (
    PdfInvalidTimeoutConfigError,
    PdfParseOutput,
    PdfParseSubprocessError,
    PdfParseSubprocessPool,
    PdfParseTimeoutError,
    PdfResourceLimitError,
    resolve_effective_printed_page,
    validate_parse_timeout_sec,
)
from backend.pdf_worker import (
    DEFAULT_MAX_PDF_BYTES,
    DEFAULT_MAX_PDF_PAGES,
    DEFAULT_PDF_PARSE_TIMEOUT_SEC,
    MAX_PDF_PARSE_TIMEOUT_SEC,
)
from backend.metadata_extractor import infer_reference_metadata
from backend.query_expander import AsyncExpansionCoordinator
from backend.retriever import FROZEN_COVERAGE_GATE_THRESHOLD, ProjectLocalRetriever
from backend.schemas import (
    AiAdoptRequest,
    AiAdoptResponse,
    AiGenerateRequest,
    AiTaskSnapshotOut,
    AuthorItem,
    ByokConfigStatusOut,
    ByokConfigUpdateRequest,
    ByokConnectivityTestRequest,
    ByokConnectivityTestResponse,
    CustomHttpExpanderConfigRequest,
    DocxExportRequest,
    ExpanderConfigStatusOut,
    LocatorOut,
    LocatorUpsertItem,
    PageMappingPatchRequest,
    ProjectCreateRequest,
    ProjectDetailOut,
    ProjectPatchRequest,
    ProjectSearchRequest,
    ProjectSearchResponse,
    ProjectSummaryOut,
    ReferenceCreateOrUpdate,
    ReferenceOut,
    ReferencePageOut,
    ReferencePagesDetailOut,
    ReferencePdfSummaryOut,
    SectionCreateRequest,
    SectionOut,
    SectionReorderRequest,
    SectionUpdateRequest,
)
from backend.tokenizer import get_jieba_warmup_status

install_byok_log_redaction()

CITE_OCC_RE = re.compile(r"\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _serialize_pdf_doc(doc: ReferenceDocument | None) -> ReferencePdfSummaryOut | None:
    if doc is None:
        return None
    return ReferencePdfSummaryOut(
        doc_id=doc.doc_id,
        filename=doc.filename,
        file_size=doc.file_size,
        page_count=doc.page_count,
        chunk_count=doc.chunk_count,
        has_page_labels=bool(doc.has_page_labels),
        parse_status=doc.parse_status,
        parse_error=doc.parse_error,
        updated_at=doc.updated_at,
    )


def _serialize_ref(ref: ProjectReference) -> ReferenceOut:
    raw_authors = json.loads(ref.authors_json or "[]")
    raw_editors = json.loads(getattr(ref, "editors_json", None) or "[]")
    return ReferenceOut(
        pref_id=ref.pref_id,
        project_id=ref.project_id,
        global_ref_id=ref.global_ref_id,
        ref_type=ref.ref_type,
        title=ref.title,
        authors=[AuthorItem(**a) for a in raw_authors],
        editors=[AuthorItem(**e) for e in raw_editors],
        year=ref.year,
        edition=getattr(ref, "edition", "") or "",
        container_title=ref.container_title,
        volume=ref.volume,
        issue=ref.issue,
        pages=ref.pages,
        publisher=ref.publisher,
        publisher_place=ref.publisher_place,
        isbn=getattr(ref, "isbn", "") or "",
        doi=ref.doi,
        url=ref.url,
        language=ref.language,
        page_offset=ref.page_offset,
        pdf_doc=_serialize_pdf_doc(ref.pdf_document),
        updated_at=ref.updated_at,
    )


def _serialize_section(sec: Section) -> SectionOut:
    return SectionOut(
        section_id=sec.section_id,
        project_id=sec.project_id,
        title=sec.title,
        content=sec.content,
        sort_order=sec.sort_order,
        version=sec.version,
        updated_at=sec.updated_at,
    )


def _serialize_locator(loc: CitationLocator) -> LocatorOut:
    return LocatorOut(
        occ_id=loc.occ_id,
        project_id=loc.project_id,
        pref_id=loc.pref_id,
        section_id=loc.section_id,
        physical_page=loc.physical_page,
        printed_page=loc.printed_page,
        is_orphaned=bool(loc.is_orphaned),
        updated_at=loc.updated_at,
    )


def _is_valid_host(host_header: str, allowed_port: int | None) -> bool:
    """严格校验 Host 头，阻断 evil.com 或 127.0.0.1.evil.com 等 DNS Rebinding 攻击。"""
    if not host_header:
        return False
    host_clean = host_header.strip().lower()
    if allowed_port is not None:
        return host_clean in (f"127.0.0.1:{allowed_port}", "127.0.0.1")
    if host_clean == "127.0.0.1":
        return True
    if host_clean.startswith("127.0.0.1:"):
        port_part = host_clean.split(":", 1)[1]
        return port_part.isdigit()
    return False


def _extract_fault_injection(request: Request) -> tuple[float, bool]:
    """
    受控本地诊断钩子：仅当本地父进程显式设置环境变量 PAPERPILOT_ENABLE_FAULT_INJECTION=1 时生效，
    供便携包冒烟验收实测 worker 超时强杀、BrokenProcessPool 自愈与解析中途强杀恢复。默认生产态完全禁用。
    """
    if os.environ.get("PAPERPILOT_ENABLE_FAULT_INJECTION") != "1":
        return 0.0, False
    directive = (request.headers.get("x-paperpilot-fault-inject") or "").strip().lower()
    if not directive:
        return 0.0, False
    if directive == "worker_crash":
        return 0.0, True
    if directive.startswith("worker_hang_"):
        sec_part = directive.removeprefix("worker_hang_").removesuffix("s")
        with contextlib.suppress(ValueError):
            val = float(sec_part)
            if 0.0 < val <= 30.0:
                return val, False
    return 0.0, False


def _seed_demo_content(session, project: Project, now: float) -> None:
    """为新建演示项目填充开箱即用的学术文献、章节正文与双页码 Locator。"""
    ref_zh = ProjectReference(
        pref_id="pref_zh2023",
        project_id=project.project_id,
        ref_type="article-journal",
        title="基于大语言模型的学术文献检索与引文溯源研究",
        authors_json=json.dumps(
            [
                {"family": "张", "given": "三", "pinyin_family": "Zhang", "pinyin_given": "San"},
                {"family": "单", "given": "一", "pinyin_family": "Shan", "pinyin_given": "Yi"},
                {"family": "李", "given": "四", "pinyin_family": "Li", "pinyin_given": "Si"},
                {"family": "王", "given": "五", "pinyin_family": "Wang", "pinyin_given": "Wu"},
            ],
            ensure_ascii=False,
        ),
        year=2023,
        container_title="计算机学报",
        volume="46",
        issue="5",
        pages="1023-1035",
        doi="10.1234/cjc.2023.0501",
        language="zh-CN",
        created_at=now,
        updated_at=now,
    )
    ref_en = ProjectReference(
        pref_id="pref_en2024",
        project_id=project.project_id,
        ref_type="article-journal",
        title="Retrieval-augmented generation for reliable scholarly writing",
        authors_json=json.dumps(
            [
                {"family": "Smith", "given": "John Michael"},
                {"family": "Brown", "given": "Alice B."},
                {"family": "Miller", "given": "Tom"},
            ],
            ensure_ascii=False,
        ),
        year=2024,
        container_title="Journal of Informetrics",
        volume="18",
        issue="2",
        pages="101-120",
        doi="10.1016/j.joi.2024.101500",
        language="en-US",
        created_at=now,
        updated_at=now,
    )
    ref_book = ProjectReference(
        pref_id="pref_book2021",
        project_id=project.project_id,
        ref_type="book",
        title="现代信息检索导论",
        authors_json=json.dumps(
            [
                {"family": "刘", "given": "洋", "pinyin_family": "Liu", "pinyin_given": "Yang"},
                {"family": "陈", "given": "明", "pinyin_family": "Chen", "pinyin_given": "Ming"},
            ],
            ensure_ascii=False,
        ),
        year=2021,
        publisher="清华大学出版社",
        publisher_place="北京",
        language="zh-CN",
        page_offset=-12,
        created_at=now,
        updated_at=now,
    )
    session.add_all([ref_zh, ref_en, ref_book])

    sec1_id = _new_id("sec")
    sec1_md = (
        "## 一、研究背景与问题定义\n\n"
        "近年来，本地优先的学术写作工具受到广泛关注 [@ref:pref_zh2023#odemo01][@ref:pref_en2024#odemo02]。"
        "在严谨的引文规范下，物理页码与印刷页码必须解耦管理 [@ref:pref_book2021#odemo03]。\n\n"
        "下表展示了不同架构方案在双端排版中的对比实验数据：\n\n"
        "| 方案名称 | 引用引擎位置 | 三线表兼容 |\n"
        "| --- | --- | --- |\n"
        "| 旧版后端渲染 | Python 进程 | 依赖样式条件格式 |\n"
        "| CitePeg v1.1.1 | 前端 citeproc-js 黑盒 | 显式单元格边框 XML |\n\n"
        "检索融合得分可表示为行内公式 $S(d) = \\sum_i w_i / (k + r_i)$，其精确护栏门控定义如下：\n\n"
        "$$\n"
        "C_{\\max} = \\max_{d \\in D} \\mathrm{cov}_{\\mathrm{orig}}(d) \\ge 0.75\n"
        "$$\n"
    )
    sec1 = Section(
        section_id=sec1_id,
        project_id=project.project_id,
        title="一、研究背景与问题定义",
        content=sec1_md,
        sort_order=0,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(sec1)
    session.flush()

    session.add_all(
        [
            CitationLocator(
                occ_id="odemo01",
                project_id=project.project_id,
                pref_id="pref_zh2023",
                section_id=sec1_id,
                physical_page=3,
                printed_page=None,
                is_orphaned=0,
                created_at=now,
                updated_at=now,
            ),
            CitationLocator(
                occ_id="odemo02",
                project_id=project.project_id,
                pref_id="pref_en2024",
                section_id=sec1_id,
                physical_page=5,
                printed_page=None,
                is_orphaned=0,
                created_at=now,
                updated_at=now,
            ),
            CitationLocator(
                occ_id="odemo03",
                project_id=project.project_id,
                pref_id="pref_book2021",
                section_id=sec1_id,
                physical_page=27,
                printed_page="15",
                is_orphaned=0,
                created_at=now,
                updated_at=now,
            ),
        ]
    )


def _recover_interrupted_pdf_imports_on_startup(
    *,
    db: DatabaseManager,
    paths: AppPaths,
) -> dict[str, int]:
    """
    M2.1 启动自检清理：
    1. 回滚清理上次 `import-pdf` 解析中途异常强杀留下的半成品文献 (`parse_status == 'importing'`)，
       杜绝幽灵残缺文献或重启后重导造成重复文献；
    2. 将上次绑定已有文献 PDF 中途异常强杀留下的 `parse_status == 'parsing'` 记录明确标记为 `'failed'`，
       并清理其残缺页码/切片索引，保护用户原文献元数据不丢失；
    3. 校验已标记为 `'parsed'` 的文档物理 PDF 与页码记录完整性；
    4. 扫描外置 `pdfs/` 目录，逐个清理 `.tmp_*.part` 未完成临时文件以及无任何已解析记录引用的孤儿 PDF 文件。
    """
    now = time.time()
    cleaned_interrupted_imports = 0
    marked_failed_bindings = 0
    marked_inconsistent_docs = 0
    active_pdf_paths: set[Path] = set()
    pdfs_root = paths.pdfs_dir.resolve()
    data_root = paths.data_dir.resolve()

    with db.immediate_session() as session:
        docs = list(session.scalars(select(ReferenceDocument)).all())
        for doc in docs:
            if doc.parse_status == "importing":
                session.execute(
                    text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                    {"pid": doc.project_id, "pref": doc.pref_id},
                )
                ref_obj = session.get(ProjectReference, doc.pref_id)
                if ref_obj is not None:
                    session.delete(ref_obj)
                else:
                    session.delete(doc)
                cleaned_interrupted_imports += 1
            elif doc.parse_status == "parsing":
                session.execute(
                    text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                    {"pid": doc.project_id, "pref": doc.pref_id},
                )
                session.execute(delete(ReferencePage).where(ReferencePage.doc_id == doc.doc_id))
                session.execute(delete(PdfChunk).where(PdfChunk.doc_id == doc.doc_id))
                doc.parse_status = "failed"
                doc.parse_error = "上次 PDF 解析因进程异常中断未完成，请重新上传"
                doc.pdf_rel_path = ""
                doc.page_count = 0
                doc.chunk_count = 0
                doc.updated_at = now
                marked_failed_bindings += 1
            elif doc.parse_status == "parsed":
                valid_disk_file = False
                resolved_file: Path | None = None
                if doc.pdf_rel_path:
                    cand = (data_root / doc.pdf_rel_path).resolve()
                    if str(cand).startswith(str(pdfs_root)) and cand.is_file():
                        valid_disk_file = True
                        resolved_file = cand

                page_rows_count = int(
                    session.scalar(
                        select(func.count())
                        .select_from(ReferencePage)
                        .where(ReferencePage.doc_id == doc.doc_id)
                    )
                    or 0
                )
                if not valid_disk_file or (doc.page_count > 0 and page_rows_count != doc.page_count):
                    session.execute(
                        text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                        {"pid": doc.project_id, "pref": doc.pref_id},
                    )
                    session.execute(delete(ReferencePage).where(ReferencePage.doc_id == doc.doc_id))
                    session.execute(delete(PdfChunk).where(PdfChunk.doc_id == doc.doc_id))
                    doc.parse_status = "failed"
                    doc.parse_error = "启动自检发现本地 PDF 文件缺失或索引不完整，请重新上传"
                    doc.pdf_rel_path = ""
                    doc.page_count = 0
                    doc.chunk_count = 0
                    doc.updated_at = now
                    marked_inconsistent_docs += 1
                elif resolved_file is not None:
                    active_pdf_paths.add(resolved_file)

        session.flush()

    # 在数据库事务外对账清理外置 pdfs/ 目录中的残缺 .part 临时文件与孤儿 PDF 单文件
    cleaned_temp_files = 0
    cleaned_orphan_pdfs = 0
    if pdfs_root.is_dir():
        for file_entry in pdfs_root.rglob("*"):
            if not file_entry.is_file():
                continue
            resolved_entry = file_entry.resolve()
            if not str(resolved_entry).startswith(str(pdfs_root)):
                continue
            fname = resolved_entry.name
            if fname.startswith(".tmp_") or fname.endswith(".part"):
                with contextlib.suppress(OSError):
                    resolved_entry.unlink(missing_ok=True)
                    cleaned_temp_files += 1
            elif fname.lower().endswith(".pdf") and resolved_entry not in active_pdf_paths:
                with contextlib.suppress(OSError):
                    resolved_entry.unlink(missing_ok=True)
                    cleaned_orphan_pdfs += 1

    return {
        "cleaned_interrupted_imports": cleaned_interrupted_imports,
        "marked_failed_bindings": marked_failed_bindings,
        "marked_inconsistent_docs": marked_inconsistent_docs,
        "cleaned_temp_files": cleaned_temp_files,
        "cleaned_orphan_pdfs": cleaned_orphan_pdfs,
    }


def create_app(
    *,
    paths: AppPaths,
    session_token: str,
    allowed_port: int | None = None,
    frontend_dist_dir: Path | None = None,
    startup_timings: dict[str, float] | None = None,
) -> FastAPI:
    t_sqlite0 = time.perf_counter()
    db = DatabaseManager(paths.db_path, backups_dir=paths.backups_dir)
    db.init_schema()
    startup_recovery = _recover_interrupted_pdf_imports_on_startup(db=db, paths=paths)
    if startup_timings is not None:
        startup_timings["sqlite_init_ms"] = round((time.perf_counter() - t_sqlite0) * 1000.0, 2)

    pdf_pool = PdfParseSubprocessPool(
        max_workers=2,
        default_timeout_sec=DEFAULT_PDF_PARSE_TIMEOUT_SEC,
        max_timeout_sec=MAX_PDF_PARSE_TIMEOUT_SEC,
        max_file_bytes=DEFAULT_MAX_PDF_BYTES,
        max_pages=DEFAULT_MAX_PDF_PAGES,
    )

    t_jieba0 = time.perf_counter()
    retriever = ProjectLocalRetriever(paths.db_path)
    if startup_timings is not None:
        startup_timings["jieba_warmup_submit_ms"] = round((time.perf_counter() - t_jieba0) * 1000.0, 2)

    t_exp0 = time.perf_counter()
    byok_config = ByokConfigManager(paths.byok_config_path)
    byok_http = ByokHttpClientAdapter()
    expansion_coordinator = AsyncExpansionCoordinator(
        byok_config=byok_config,
        byok_http=byok_http,
        max_concurrency=4,
        max_terms=5,
    )
    ai_coordinator = AiWritingCoordinator(
        db=db,
        retriever=retriever,
        expansion_coordinator=expansion_coordinator,
        byok_config=byok_config,
        byok_http=byok_http,
    )
    startup_recovery["recovered_interrupted_ai_tasks"] = (
        ai_coordinator.recover_interrupted_tasks_on_startup()
    )
    if startup_timings is not None:
        startup_timings["expander_init_ms"] = round((time.perf_counter() - t_exp0) * 1000.0, 2)

    t_routes0 = time.perf_counter()

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI):
        t_life0 = time.perf_counter()
        pdf_pool.start()
        if startup_timings is not None:
            startup_timings["fastapi_lifespan_ms"] = round((time.perf_counter() - t_life0) * 1000.0, 2)
        try:
            yield
        finally:
            await ai_coordinator.aclose()
            await expansion_coordinator.aclose()
            await byok_http.aclose()
            pdf_pool.close()
            db.dispose()

    app = FastAPI(
        title="CitePeg Local Backend",
        version="1.1.1",
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
    )
    app.state.db = db
    app.state.paths = paths
    app.state.pdf_pool = pdf_pool
    app.state.retriever = retriever
    app.state.byok_config = byok_config
    app.state.byok_http = byok_http
    app.state.expansion_coordinator = expansion_coordinator
    app.state.ai_coordinator = ai_coordinator
    app.state.startup_recovery = startup_recovery

    @app.middleware("http")
    async def security_gate_middleware(request: Request, call_next):
        # 1. 强制校验 Host 头防范 DNS Rebinding
        host_hdr = request.headers.get("host", "")
        if not _is_valid_host(host_hdr, allowed_port):
            return JSONResponse(
                status_code=403,
                content={"detail": {"code": "INVALID_HOST", "message": "拒绝非本地绑定 Host 请求"}},
            )

        # 2. 所有 /api/* 接口强制校验 X-Session-Token
        if request.url.path.startswith("/api/"):
            provided = request.headers.get("x-session-token", "")
            if not provided or not secrets.compare_digest(provided, session_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": {"code": "UNAUTHORIZED", "message": "缺少或无效的 X-Session-Token"}},
                )

        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    # ------------------------------------------------------------------
    # 健康检查与项目生命周期 API
    # ------------------------------------------------------------------

    @app.get("/api/health")
    def get_health() -> dict[str, Any]:
        return {
            "status": "ok",
            "schema_version": CURRENT_SCHEMA_VERSION,
            "data_dir": str(paths.data_dir),
            "jieba_warmup": get_jieba_warmup_status(),
            "pdf_pool": pdf_pool.status_snapshot(),
            "startup_recovery": startup_recovery,
            "frozen_coverage_gate": FROZEN_COVERAGE_GATE_THRESHOLD,
            "byok_client_policies": byok_http.inspect_client_policies(),
        }

    @app.get("/api/projects", response_model=list[ProjectSummaryOut])
    def list_projects() -> list[ProjectSummaryOut]:
        with db.immediate_session() as session:
            rows = session.scalars(select(Project).order_by(Project.updated_at.desc())).all()
            return [
                ProjectSummaryOut(
                    project_id=p.project_id,
                    title=p.title,
                    csl_style=p.csl_style,
                    project_revision=p.project_revision,
                    created_at=p.created_at,
                    updated_at=p.updated_at,
                )
                for p in rows
            ]

    @app.post("/api/projects", response_model=ProjectDetailOut, status_code=201)
    def create_project(body: ProjectCreateRequest) -> ProjectDetailOut:
        now = time.time()
        project_id = _new_id("proj")
        with db.immediate_session() as session:
            project = Project(
                project_id=project_id,
                title=body.title.strip(),
                csl_style=body.csl_style,
                project_revision=1,
                created_at=now,
                updated_at=now,
            )
            session.add(project)
            session.flush()

            if body.seed_demo:
                _seed_demo_content(session, project, now)
            else:
                sec = Section(
                    section_id=_new_id("sec"),
                    project_id=project_id,
                    title="一、引言",
                    content="## 一、引言\n\n在此开始编写论文正文。\n",
                    sort_order=0,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(sec)

            session.flush()
            return _load_project_detail_in_tx(session, project_id, ai_coordinator)

    @app.get("/api/projects/{project_id}", response_model=ProjectDetailOut)
    def get_project(project_id: str) -> ProjectDetailOut:
        with db.immediate_session() as session:
            return _load_project_detail_in_tx(session, project_id, ai_coordinator)

    @app.patch("/api/projects/{project_id}", response_model=ProjectDetailOut)
    def patch_project(project_id: str, body: ProjectPatchRequest) -> ProjectDetailOut:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            changed = False
            if body.title is not None and body.title.strip() != project.title:
                project.title = body.title.strip()
                changed = True
            if body.csl_style is not None and body.csl_style != project.csl_style:
                project.csl_style = body.csl_style
                changed = True
            if changed:
                project.project_revision += 1
                project.updated_at = now
                session.flush()
            return _load_project_detail_in_tx(session, project_id, ai_coordinator)

    # ------------------------------------------------------------------
    # 章节编辑与排序 API
    # ------------------------------------------------------------------

    @app.post("/api/projects/{project_id}/sections", response_model=SectionOut, status_code=201)
    def create_section(project_id: str, body: SectionCreateRequest) -> SectionOut:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            existing = session.scalars(
                select(Section).where(Section.project_id == project_id).order_by(Section.sort_order.desc())
            ).first()
            next_order = (existing.sort_order + 1) if existing else 0
            sec = Section(
                section_id=_new_id("sec"),
                project_id=project_id,
                title=body.title.strip(),
                content=body.content,
                sort_order=next_order,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(sec)
            project.project_revision += 1
            project.updated_at = now
            session.flush()
            return _serialize_section(sec)

    @app.put("/api/projects/{project_id}/sections/{section_id}")
    def update_section(project_id: str, section_id: str, body: SectionUpdateRequest) -> dict[str, Any]:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            sec = session.get(Section, section_id)
            if sec is None or sec.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "SECTION_NOT_FOUND"})

            if body.expected_version is not None and sec.version != body.expected_version:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "SECTION_VERSION_CONFLICT",
                        "expected_version": body.expected_version,
                        "current_version": sec.version,
                        "message": "章节版本已变更，请刷新后重试",
                    },
                )

            valid_prefs = set(
                session.scalars(
                    select(ProjectReference.pref_id).where(ProjectReference.project_id == project_id)
                ).all()
            )

            for item in body.locators_upsert:
                if item.pref_id not in valid_prefs:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "REFERENCE_NOT_FOUND",
                            "pref_id": item.pref_id,
                            "message": f"文献 {item.pref_id} 不属于当前项目",
                        },
                    )
                _upsert_locator_in_tx(session, project_id, section_id, item, now)
            if body.locators_upsert:
                session.flush()

            if body.title is not None:
                sec.title = body.title.strip()
            sec.content = body.content
            sec.version += 1
            sec.updated_at = now

            all_sections = session.scalars(select(Section).where(Section.project_id == project_id)).all()
            live_occ_to_sec: dict[str, tuple[str, str]] = {}
            for s in all_sections:
                text_to_scan = body.content if s.section_id == section_id else s.content
                for m in CITE_OCC_RE.finditer(text_to_scan):
                    p_id, o_id = m.group(1), m.group(2)
                    live_occ_to_sec[o_id] = (p_id, s.section_id)

            existing_locs = {
                loc.occ_id: loc
                for loc in session.scalars(
                    select(CitationLocator).where(CitationLocator.project_id == project_id)
                ).all()
            }

            for o_id, (p_id, s_id) in live_occ_to_sec.items():
                if o_id in existing_locs:
                    loc_obj = existing_locs[o_id]
                    loc_obj.is_orphaned = 0
                    loc_obj.section_id = s_id
                elif p_id in valid_prefs:
                    session.add(
                        CitationLocator(
                            occ_id=o_id,
                            project_id=project_id,
                            pref_id=p_id,
                            section_id=s_id,
                            physical_page=None,
                            printed_page=None,
                            is_orphaned=0,
                            created_at=now,
                            updated_at=now,
                        )
                    )

            for o_id, loc_obj in existing_locs.items():
                if o_id not in live_occ_to_sec and loc_obj.is_orphaned == 0:
                    loc_obj.is_orphaned = 1
                    loc_obj.updated_at = now

            project.project_revision += 1
            project.updated_at = now
            session.flush()

            all_locs = session.scalars(
                select(CitationLocator).where(CitationLocator.project_id == project_id)
            ).all()
            return {
                "section": _serialize_section(sec).model_dump(),
                "project_revision": project.project_revision,
                "locators": [_serialize_locator(l).model_dump() for l in all_locs],
            }

    @app.post("/api/projects/{project_id}/sections/reorder")
    def reorder_sections(project_id: str, body: SectionReorderRequest) -> dict[str, Any]:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            secs = {
                s.section_id: s
                for s in session.scalars(select(Section).where(Section.project_id == project_id)).all()
            }
            if set(body.section_ids) != set(secs.keys()):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "INVALID_SECTION_ORDER", "message": "排序列表必须精确覆盖项目全部章节"},
                )
            for idx, sid in enumerate(body.section_ids):
                secs[sid].sort_order = idx
                secs[sid].updated_at = now
            project.project_revision += 1
            project.updated_at = now
            session.flush()
            return {"project_revision": project.project_revision}

    # ------------------------------------------------------------------
    # 项目文献与 Locator 双页码管理 API
    # ------------------------------------------------------------------

    @app.post("/api/projects/{project_id}/references", status_code=201)
    def create_reference(project_id: str, body: ReferenceCreateOrUpdate) -> dict[str, Any]:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = ProjectReference(
                pref_id=_new_id("pref"),
                project_id=project_id,
                ref_type=body.ref_type,
                title=body.title.strip(),
                authors_json=json.dumps([a.model_dump() for a in body.authors], ensure_ascii=False),
                editors_json=json.dumps([e.model_dump() for e in body.editors], ensure_ascii=False),
                year=body.year,
                edition=body.edition.strip(),
                container_title=body.container_title.strip(),
                volume=body.volume.strip(),
                issue=body.issue.strip(),
                pages=body.pages.strip(),
                publisher=body.publisher.strip(),
                publisher_place=body.publisher_place.strip(),
                isbn=body.isbn.strip(),
                doi=body.doi.strip(),
                url=body.url.strip(),
                language=body.language,
                page_offset=body.page_offset,
                created_at=now,
                updated_at=now,
            )
            session.add(ref)
            project.project_revision += 1
            project.updated_at = now
            session.flush()
            return {
                "reference": _serialize_ref(ref).model_dump(),
                "project_revision": project.project_revision,
            }

    @app.put("/api/projects/{project_id}/references/{pref_id}")
    def update_reference(project_id: str, pref_id: str, body: ReferenceCreateOrUpdate) -> dict[str, Any]:
        now = time.time()
        offset_changed = False
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if ref is None or ref.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

            offset_changed = ref.page_offset != body.page_offset
            ref.ref_type = body.ref_type
            ref.title = body.title.strip()
            ref.authors_json = json.dumps([a.model_dump() for a in body.authors], ensure_ascii=False)
            ref.editors_json = json.dumps([e.model_dump() for e in body.editors], ensure_ascii=False)
            ref.year = body.year
            ref.edition = body.edition.strip()
            ref.container_title = body.container_title.strip()
            ref.volume = body.volume.strip()
            ref.issue = body.issue.strip()
            ref.pages = body.pages.strip()
            ref.publisher = body.publisher.strip()
            ref.publisher_place = body.publisher_place.strip()
            ref.isbn = body.isbn.strip()
            ref.doi = body.doi.strip()
            ref.url = body.url.strip()
            ref.language = body.language
            ref.page_offset = body.page_offset
            ref.updated_at = now

            if offset_changed and ref.pdf_document is not None and ref.pdf_document.parse_status == "parsed":
                _recompute_ref_pages_and_chunks_in_tx(
                    session,
                    doc_id=ref.pdf_document.doc_id,
                    page_offset=ref.page_offset,
                    now=now,
                )

            project.project_revision += 1
            project.updated_at = now
            session.flush()
            result = {
                "reference": _serialize_ref(ref).model_dump(),
                "project_revision": project.project_revision,
            }
        retriever.invalidate_project(project_id)
        return result

    @app.delete("/api/projects/{project_id}/references/{pref_id}")
    def delete_reference(project_id: str, pref_id: str) -> dict[str, Any]:
        now = time.time()
        old_pdf_rel: str | None = None
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if ref is None or ref.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})
            if ref.pdf_document is not None and ref.pdf_document.pdf_rel_path:
                old_pdf_rel = ref.pdf_document.pdf_rel_path
            session.execute(
                text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                {"pid": project_id, "pref": pref_id},
            )
            session.delete(ref)
            project.project_revision += 1
            project.updated_at = now
            session.flush()
            new_rev = project.project_revision

        retriever.invalidate_project(project_id)
        _safe_unlink_unreferenced_pdf(db=db, paths=paths, pdf_rel_path=old_pdf_rel)
        return {"deleted": pref_id, "project_revision": new_rev}

    # ------------------------------------------------------------------
    # Milestone 2 + 2.1: PDF 原子落盘/SHA-256 去重、Job Object 隔离子进程解析与本地 Guarded RRF 检索 API
    # ------------------------------------------------------------------

    @app.post("/api/projects/{project_id}/references/{pref_id}/pdf")
    async def upload_reference_pdf(
        request: Request,
        project_id: str,
        pref_id: str,
        file: UploadFile = File(...),
        parse_timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = _validate_http_parse_timeout(parse_timeout_sec, pdf_pool)
        sim_hang_sec, sim_crash = _extract_fault_injection(request)

        # 第一步：微秒级校验项目与文献存在，不持有跨 I/O 事务
        with db.immediate_session() as session:
            _require_project(session, project_id)
            ref_check = session.get(ProjectReference, pref_id)
            if ref_check is None or ref_check.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

        # 第二步：在任何数据库事务外接收上传流至临时 .part 文件、校验文件头/大小并计算 SHA-256
        raw_filename, tmp_pdf_path, file_size, file_sha256 = await _receive_pdf_to_temp_outside_tx(
            paths=paths,
            project_id=project_id,
            upload=file,
            max_file_bytes=pdf_pool.max_file_bytes,
        )

        # 第三步：按 SHA-256 去重核查（自身相同幂等返回，同项目跨文献重复 409 拦截）
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref_cur = session.get(ProjectReference, pref_id)
            if ref_cur is None or ref_cur.project_id != project_id:
                _safe_unlink_single_pdf(paths, tmp_pdf_path)
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

            dup_doc = session.scalars(
                select(ReferenceDocument).where(
                    ReferenceDocument.project_id == project_id,
                    ReferenceDocument.sha256 == file_sha256,
                    ReferenceDocument.parse_status == "parsed",
                )
            ).first()
            if dup_doc is not None:
                dup_disk_ok = bool(
                    dup_doc.pdf_rel_path and (paths.data_dir / dup_doc.pdf_rel_path).resolve().is_file()
                )
                if dup_disk_ok:
                    _safe_unlink_single_pdf(paths, tmp_pdf_path)
                    if dup_doc.pref_id == pref_id:
                        page_rows = list(
                            session.scalars(
                                select(ReferencePage)
                                .where(ReferencePage.doc_id == dup_doc.doc_id)
                                .order_by(ReferencePage.physical_page.asc())
                            ).all()
                        )
                        return {
                            "reference": _serialize_ref(ref_cur).model_dump(),
                            "pages_detail": _build_pages_detail_out(ref_cur, dup_doc, page_rows).model_dump(),
                            "project_revision": project.project_revision,
                            "deduplicated": True,
                        }
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "DUPLICATE_PDF_SHA256",
                            "existing_pref_id": dup_doc.pref_id,
                            "sha256": file_sha256,
                            "message": f"当前项目中另一篇文献 ({dup_doc.pref_id}) 已绑定相同内容的 PDF 文件",
                        },
                    )

        # 第四步：在事务外原子重命名临时文件为正式内容寻址文件
        target_pdf_path, rel_path = _promote_temp_pdf_atomically(
            paths=paths,
            project_id=project_id,
            tmp_pdf_path=tmp_pdf_path,
            file_sha256=file_sha256,
        )

        # 若该文献此前尚未拥有已成功解析的 PDF，预登记 parse_status="parsing" 以便强杀中断或失败时可追踪标记
        had_valid_parsed_doc = False
        pre_now = time.time()
        with db.immediate_session() as session:
            ref_pre = session.get(ProjectReference, pref_id)
            if ref_pre is not None and ref_pre.project_id == project_id:
                if ref_pre.pdf_document is not None and ref_pre.pdf_document.parse_status == "parsed":
                    had_valid_parsed_doc = True
                elif ref_pre.pdf_document is None:
                    ref_pre.pdf_document = ReferenceDocument(
                        doc_id=_new_id("doc"),
                        project_id=project_id,
                        pref_id=pref_id,
                        filename=raw_filename,
                        pdf_rel_path=rel_path,
                        file_size=file_size,
                        sha256=file_sha256,
                        page_count=0,
                        chunk_count=0,
                        has_page_labels=0,
                        parse_status="parsing",
                        parse_error=None,
                        created_at=pre_now,
                        updated_at=pre_now,
                    )
                else:
                    ref_pre.pdf_document.filename = raw_filename
                    ref_pre.pdf_document.pdf_rel_path = rel_path
                    ref_pre.pdf_document.file_size = file_size
                    ref_pre.pdf_document.sha256 = file_sha256
                    ref_pre.pdf_document.parse_status = "parsing"
                    ref_pre.pdf_document.parse_error = None
                    ref_pre.pdf_document.updated_at = pre_now
                session.flush()

        # 第五步：在任何数据库事务外提交独立轻量子进程池完成解析
        try:
            parsed: PdfParseOutput = await asyncio.to_thread(
                pdf_pool.parse_sync,
                target_pdf_path,
                timeout_sec=effective_timeout,
                simulate_hang_sec=sim_hang_sec,
                simulate_crash=sim_crash,
            )
        except Exception as exc:
            if not had_valid_parsed_doc:
                _mark_binding_doc_failed(
                    db=db,
                    project_id=project_id,
                    pref_id=pref_id,
                    filename=raw_filename,
                    file_size=file_size,
                    sha256=file_sha256,
                    error_text=str(exc),
                )
            _safe_unlink_unreferenced_pdf(db=db, paths=paths, pdf_rel_path=rel_path)
            _raise_http_for_pdf_parse_exception(exc)

        # 第六步：开启毫秒级 BEGIN IMMEDIATE 短事务写入元数据、页码映射与 FTS5 切片，递增 project_revision
        now = time.time()
        old_pdf_rel: str | None = None
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if ref is None or ref.project_id != project_id:
                _safe_unlink_single_pdf(paths, target_pdf_path)
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

            if ref.pdf_document is not None:
                if ref.pdf_document.pdf_rel_path and ref.pdf_document.pdf_rel_path != rel_path:
                    old_pdf_rel = ref.pdf_document.pdf_rel_path
                session.delete(ref.pdf_document)
                session.flush()

            session.execute(
                text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                {"pid": project_id, "pref": pref_id},
            )

            doc_obj, page_objs = _persist_parsed_pdf_in_tx(
                session,
                project_id=project_id,
                pref_id=pref_id,
                page_offset=ref.page_offset,
                filename=raw_filename,
                pdf_rel_path=rel_path,
                file_size=file_size,
                sha256=file_sha256,
                parsed=parsed,
                now=now,
            )
            ref.pdf_document = doc_obj
            ref.updated_at = now
            project.project_revision += 1
            project.updated_at = now
            session.flush()

            payload = {
                "reference": _serialize_ref(ref).model_dump(),
                "pages_detail": _build_pages_detail_out(ref, doc_obj, page_objs).model_dump(),
                "project_revision": project.project_revision,
                "deduplicated": False,
            }

        retriever.invalidate_project(project_id)
        _safe_unlink_unreferenced_pdf(db=db, paths=paths, pdf_rel_path=old_pdf_rel)
        return payload

    @app.post("/api/projects/{project_id}/references/import-pdf", status_code=201)
    async def import_pdf_as_new_reference(
        request: Request,
        project_id: str,
        file: UploadFile = File(...),
        title: str | None = Form(default=None),
        language: str = Form(default="zh-CN"),
        year: int | None = Form(default=None),
        page_offset: int | None = Form(default=None),
        parse_timeout_sec: float | None = None,
    ):
        effective_timeout = _validate_http_parse_timeout(parse_timeout_sec, pdf_pool)
        sim_hang_sec, sim_crash = _extract_fault_injection(request)

        with db.immediate_session() as session:
            _require_project(session, project_id)

        # 第一步：在事务外流式写入临时 .part 文件、校验 %PDF- 头部与体积上限并计算 SHA-256
        raw_filename, tmp_pdf_path, file_size, file_sha256 = await _receive_pdf_to_temp_outside_tx(
            paths=paths,
            project_id=project_id,
            upload=file,
            max_file_bytes=pdf_pool.max_file_bytes,
        )

        # 第二步：按 SHA-256 哈希去重检查（若当前项目已导入相同 SHA-256 且已解析成功，幂等复用绝不重复插入）
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            dup_doc = session.scalars(
                select(ReferenceDocument).where(
                    ReferenceDocument.project_id == project_id,
                    ReferenceDocument.sha256 == file_sha256,
                    ReferenceDocument.parse_status == "parsed",
                )
            ).first()
            if dup_doc is not None:
                dup_ref = session.get(ProjectReference, dup_doc.pref_id)
                dup_disk_ok = bool(
                    dup_doc.pdf_rel_path and (paths.data_dir / dup_doc.pdf_rel_path).resolve().is_file()
                )
                if dup_ref is not None and dup_disk_ok:
                    _safe_unlink_single_pdf(paths, tmp_pdf_path)
                    dup_pages = list(
                        session.scalars(
                            select(ReferencePage)
                            .where(ReferencePage.doc_id == dup_doc.doc_id)
                            .order_by(ReferencePage.physical_page.asc())
                        ).all()
                    )
                    return JSONResponse(
                        status_code=200,
                        content={
                            "reference": _serialize_ref(dup_ref).model_dump(),
                            "pages_detail": _build_pages_detail_out(dup_ref, dup_doc, dup_pages).model_dump(),
                            "project_revision": project.project_revision,
                            "deduplicated": True,
                        },
                    )

        # 第三步：原子重命名临时文件为正式文件，并预登记 parse_status="importing" 半成品记录（防强杀遗留孤儿）
        target_pdf_path, rel_path = _promote_temp_pdf_atomically(
            paths=paths,
            project_id=project_id,
            tmp_pdf_path=tmp_pdf_path,
            file_sha256=file_sha256,
        )

        new_pref_id = _new_id("pref")
        clean_lang = "en-US" if language == "en-US" else "zh-CN"
        prelim_title = (title.strip() if title and title.strip() else Path(raw_filename).stem) or new_pref_id
        prelim_meta = infer_reference_metadata(raw_filename, "")
        pre_now = time.time()

        with db.immediate_session() as session:
            _require_project(session, project_id)
            pre_ref = ProjectReference(
                pref_id=new_pref_id,
                project_id=project_id,
                ref_type=prelim_meta.ref_type,
                title=prelim_title,
                authors_json="[]",
                editors_json=json.dumps(prelim_meta.editors, ensure_ascii=False),
                year=year,
                edition=prelim_meta.edition,
                publisher=prelim_meta.publisher,
                publisher_place=prelim_meta.publisher_place,
                isbn=prelim_meta.isbn,
                language=clean_lang,
                page_offset=page_offset,
                created_at=pre_now,
                updated_at=pre_now,
            )
            session.add(pre_ref)
            session.flush()
            session.add(
                ReferenceDocument(
                    doc_id=_new_id("doc"),
                    project_id=project_id,
                    pref_id=new_pref_id,
                    filename=raw_filename,
                    pdf_rel_path=rel_path,
                    file_size=file_size,
                    sha256=file_sha256,
                    page_count=0,
                    chunk_count=0,
                    has_page_labels=0,
                    parse_status="importing",
                    parse_error=None,
                    created_at=pre_now,
                    updated_at=pre_now,
                )
            )
            session.flush()

        # 第四步：在事务外调用轻量子进程池解析；若失败或超时则即时回滚半成品记录并清理无引用文件
        try:
            parsed: PdfParseOutput = await asyncio.to_thread(
                pdf_pool.parse_sync,
                target_pdf_path,
                timeout_sec=effective_timeout,
                simulate_hang_sec=sim_hang_sec,
                simulate_crash=sim_crash,
            )
        except Exception as exc:
            _cleanup_aborted_import_ref(db=db, project_id=project_id, pref_id=new_pref_id)
            _safe_unlink_unreferenced_pdf(db=db, paths=paths, pdf_rel_path=rel_path)
            _raise_http_for_pdf_parse_exception(exc)

        final_title = (title.strip() if title and title.strip() else parsed.inferred_title.strip()) or Path(
            raw_filename
        ).stem
        sample_head_text = "\n".join(c.raw_text for c in parsed.chunks[:12])
        inferred_meta = infer_reference_metadata(raw_filename, sample_head_text)

        # 第五步：短事务完成正式入库并递增 project_revision
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, new_pref_id)
            if ref is None:
                ref = ProjectReference(
                    pref_id=new_pref_id,
                    project_id=project_id,
                    ref_type=inferred_meta.ref_type,
                    title=final_title,
                    authors_json="[]",
                    editors_json=json.dumps(inferred_meta.editors, ensure_ascii=False),
                    year=year,
                    edition=inferred_meta.edition,
                    publisher=inferred_meta.publisher,
                    publisher_place=inferred_meta.publisher_place,
                    isbn=inferred_meta.isbn,
                    language=clean_lang,
                    page_offset=page_offset,
                    created_at=now,
                    updated_at=now,
                )
                session.add(ref)
                session.flush()
            else:
                ref.title = final_title
                ref.ref_type = inferred_meta.ref_type
                if not getattr(ref, "edition", ""):
                    ref.edition = inferred_meta.edition
                if not ref.publisher:
                    ref.publisher = inferred_meta.publisher
                if not ref.publisher_place:
                    ref.publisher_place = inferred_meta.publisher_place
                if not getattr(ref, "isbn", ""):
                    ref.isbn = inferred_meta.isbn
                if (not getattr(ref, "editors_json", "[]") or ref.editors_json == "[]") and inferred_meta.editors:
                    ref.editors_json = json.dumps(inferred_meta.editors, ensure_ascii=False)
                ref.updated_at = now
                if ref.pdf_document is not None:
                    session.delete(ref.pdf_document)
                    session.flush()

            doc_obj, page_objs = _persist_parsed_pdf_in_tx(
                session,
                project_id=project_id,
                pref_id=new_pref_id,
                page_offset=page_offset,
                filename=raw_filename,
                pdf_rel_path=rel_path,
                file_size=file_size,
                sha256=file_sha256,
                parsed=parsed,
                now=now,
            )
            ref.pdf_document = doc_obj
            project.project_revision += 1
            project.updated_at = now
            session.flush()

            payload = {
                "reference": _serialize_ref(ref).model_dump(),
                "pages_detail": _build_pages_detail_out(ref, doc_obj, page_objs).model_dump(),
                "project_revision": project.project_revision,
                "deduplicated": False,
            }

        retriever.invalidate_project(project_id)
        return payload

    @app.get("/api/projects/{project_id}/references/{pref_id}/pages", response_model=ReferencePagesDetailOut)
    def get_reference_pages(project_id: str, pref_id: str) -> ReferencePagesDetailOut:
        with db.immediate_session() as session:
            _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if ref is None or ref.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})
            doc_obj = ref.pdf_document
            page_rows: list[ReferencePage] = []
            if doc_obj is not None:
                page_rows = list(
                    session.scalars(
                        select(ReferencePage)
                        .where(ReferencePage.doc_id == doc_obj.doc_id)
                        .order_by(ReferencePage.physical_page.asc())
                    ).all()
                )
            return _build_pages_detail_out(ref, doc_obj, page_rows)

    @app.patch("/api/projects/{project_id}/references/{pref_id}/page-mapping")
    def patch_reference_page_mapping(
        project_id: str,
        pref_id: str,
        body: PageMappingPatchRequest,
    ) -> dict[str, Any]:
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if ref is None or ref.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

            if body.update_page_offset:
                ref.page_offset = body.page_offset
                ref.updated_at = now

            doc_obj = ref.pdf_document
            has_parsed_doc = doc_obj is not None and doc_obj.parse_status == "parsed"
            if body.page_overrides and not has_parsed_doc:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "PDF_NOT_BOUND", "message": "该文献尚未成功绑定本地 PDF，无法覆写单页印刷页码"},
                )

            page_rows: list[ReferencePage] = []
            if doc_obj is not None and has_parsed_doc:
                page_rows = list(
                    session.scalars(
                        select(ReferencePage)
                        .where(ReferencePage.doc_id == doc_obj.doc_id)
                        .order_by(ReferencePage.physical_page.asc())
                    ).all()
                )
                pages_by_phys = {p.physical_page: p for p in page_rows}
                for ov in body.page_overrides:
                    target_page = pages_by_phys.get(ov.physical_page)
                    if target_page is None:
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "INVALID_PHYSICAL_PAGE",
                                "physical_page": ov.physical_page,
                                "message": f"物理页码 {ov.physical_page} 超出文档范围 (1..{doc_obj.page_count})",
                            },
                        )
                    if ov.mode == "reset":
                        target_page.has_manual_override = 0
                        target_page.manual_printed_page = None
                    else:
                        clean_val = ov.printed_page.strip() if ov.printed_page is not None else None
                        target_page.has_manual_override = 1
                        target_page.manual_printed_page = clean_val if clean_val else None

                session.flush()
                page_rows = _recompute_ref_pages_and_chunks_in_tx(
                    session,
                    doc_id=doc_obj.doc_id,
                    page_offset=ref.page_offset,
                    now=now,
                )

            project.project_revision += 1
            project.updated_at = now
            session.flush()

            payload = {
                "reference": _serialize_ref(ref).model_dump(),
                "pages_detail": _build_pages_detail_out(ref, doc_obj, page_rows).model_dump(),
                "project_revision": project.project_revision,
            }

        retriever.invalidate_project(project_id)
        return payload

    @app.get("/api/projects/{project_id}/references/{pref_id}/pdf")
    def download_reference_pdf(project_id: str, pref_id: str) -> FileResponse:
        with db.immediate_session() as session:
            _require_project(session, project_id)
            ref = session.get(ProjectReference, pref_id)
            if (
                ref is None
                or ref.project_id != project_id
                or ref.pdf_document is None
                or ref.pdf_document.parse_status != "parsed"
                or not ref.pdf_document.pdf_rel_path
            ):
                raise HTTPException(status_code=404, detail={"code": "PDF_NOT_FOUND"})
            rel_path = ref.pdf_document.pdf_rel_path
            orig_filename = ref.pdf_document.filename

        target = (paths.data_dir / rel_path).resolve()
        if not str(target).startswith(str(paths.pdfs_dir.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail={"code": "PDF_FILE_MISSING"})
        return FileResponse(path=str(target), media_type="application/pdf", filename=orig_filename)

    @app.post("/api/projects/{project_id}/search", response_model=ProjectSearchResponse)
    async def search_project_endpoint(
        project_id: str,
        body: ProjectSearchRequest,
    ) -> ProjectSearchResponse:
        with db.immediate_session() as session:
            _require_project(session, project_id)
            if body.pref_id is not None:
                ref = session.get(ProjectReference, body.pref_id)
                if ref is None or ref.project_id != project_id:
                    raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})

        return await retriever.search_project(
            project_id=project_id,
            query=body.query,
            top_k=body.top_k,
            pref_id=body.pref_id,
            enable_query_expansion=body.enable_query_expansion,
            expander_provider=body.expander_provider,
            timeout_ms=body.timeout_ms,
            language=body.language,
            prompt_version_override=body.prompt_version_override,
            expansion_config_version_override=body.expansion_config_version_override,
            coordinator=expansion_coordinator,
        )

    # ------------------------------------------------------------------
    # Milestone 3-A: BYOK 外置独立配置、URL 强绑定与连通性测试 API
    # ------------------------------------------------------------------

    def _serialize_byok_status(st: ByokPublicStatus) -> ByokConfigStatusOut:
        return ByokConfigStatusOut(
            configured=st.configured,
            base_url=st.base_url,
            model=st.model,
            has_api_key=st.has_api_key,
            is_loopback=st.is_loopback,
            trust_env=st.trust_env,
            follow_redirects=st.follow_redirects,
            storage_backend=st.storage_backend,
            updated_at=st.updated_at,
            api_key_cleared_on_url_change=st.api_key_cleared_on_url_change,
            api_key_decrypt_failed=st.api_key_decrypt_failed,
            api_key_needs_reentry=st.api_key_needs_reentry,
            api_key_status_message=st.api_key_status_message,
        )

    @app.get("/api/settings/byok", response_model=ByokConfigStatusOut)
    def get_byok_settings() -> ByokConfigStatusOut:
        return _serialize_byok_status(byok_config.get_public_status())

    @app.put("/api/settings/byok", response_model=ByokConfigStatusOut)
    def put_byok_settings(body: ByokConfigUpdateRequest) -> ByokConfigStatusOut:
        try:
            st = byok_config.update_config(
                base_url=body.base_url,
                model=body.model,
                api_key=body.api_key,
                clear_api_key=body.clear_api_key,
                require_reconfirm_on_url_change=body.require_reconfirm_on_url_change,
            )
            return _serialize_byok_status(st)
        except ByokError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "code": exc.code,
                    "message": redact_sensitive_text(exc.message),
                },
            ) from None

    @app.delete("/api/settings/byok", response_model=ByokConfigStatusOut)
    def delete_byok_settings() -> ByokConfigStatusOut:
        st = byok_config.clear_config()
        expansion_coordinator.clear_provider_cache("byok")
        return _serialize_byok_status(st)

    @app.post("/api/settings/byok/test", response_model=ByokConnectivityTestResponse)
    async def test_byok_connectivity_endpoint(
        body: ByokConnectivityTestRequest,
    ) -> ByokConnectivityTestResponse:
        try:
            creds, used_saved_key = byok_config.resolve_credentials_for_connectivity_test(
                test_base_url=body.base_url,
                test_model=body.model,
                test_api_key=body.api_key,
            )
            probe_res = await byok_http.test_chat_connectivity(
                creds,
                timeout_sec=max(0.1, float(body.timeout_ms) / 1000.0),
            )
            return ByokConnectivityTestResponse(
                ok=True,
                base_url=probe_res["base_url"],
                model=probe_res["model"],
                is_loopback=probe_res["is_loopback"],
                trust_env=probe_res["trust_env"],
                follow_redirects=probe_res["follow_redirects"],
                used_saved_key=used_saved_key,
                latency_ms=probe_res["latency_ms"],
                reply_preview=probe_res["reply_preview"],
            )
        except ByokError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "code": exc.code,
                    "message": redact_sensitive_text(exc.message),
                },
            ) from None

    @app.get("/api/search/expander-config", response_model=ExpanderConfigStatusOut)
    def get_expander_config() -> ExpanderConfigStatusOut:
        s = expansion_coordinator.http_settings
        return ExpanderConfigStatusOut(
            custom_http_configured=bool(s.endpoint_url.strip()),
            endpoint_url=s.endpoint_url,
            model=s.model,
            has_api_key_in_memory=bool(s.api_key),
            default_timeout_ms=s.default_timeout_ms,
            cache_size=expansion_coordinator.cache_size,
            prompt_version=expansion_coordinator.prompt_version,
            expansion_config_version=expansion_coordinator.expansion_config_version,
        )

    @app.put("/api/search/expander-config", response_model=ExpanderConfigStatusOut)
    def put_expander_config(body: CustomHttpExpanderConfigRequest) -> ExpanderConfigStatusOut:
        try:
            expansion_coordinator.update_custom_http_settings(
                endpoint_url=body.endpoint_url,
                model=body.model,
                api_key=body.api_key,
                default_timeout_ms=body.timeout_ms,
            )
        except ByokError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "code": exc.code,
                    "message": redact_sensitive_text(exc.message),
                },
            ) from None
        s = expansion_coordinator.http_settings
        return ExpanderConfigStatusOut(
            custom_http_configured=bool(s.endpoint_url.strip()),
            endpoint_url=s.endpoint_url,
            model=s.model,
            has_api_key_in_memory=bool(s.api_key),
            default_timeout_ms=s.default_timeout_ms,
            cache_size=expansion_coordinator.cache_size,
            prompt_version=expansion_coordinator.prompt_version,
            expansion_config_version=expansion_coordinator.expansion_config_version,
        )

    # ------------------------------------------------------------------
    # Milestone 3-B: AI 流式写作、后台托管并发状态机、独立 Draft Buffer 与事务转正 API
    # ------------------------------------------------------------------

    def _extract_stream_chunk_split(request: Request) -> int:
        raw_hdr = (request.headers.get("x-paperpilot-stream-chunk-bytes") or "").strip()
        if raw_hdr.isdigit():
            val = int(raw_hdr)
            if 1 <= val <= 64:
                return val
        return 0

    @app.get("/api/ai/metrics")
    def get_ai_writer_metrics() -> dict[str, Any]:
        return {
            "llm_calls_total": ai_coordinator.llm_calls_total,
            "llm_calls_by_request": dict(ai_coordinator.llm_calls_by_request),
            "db_flush_batches_total": ai_coordinator.db_flush_batches_total,
            "flush_interval_ms": round(ai_coordinator.flush_interval_sec * 1000.0, 1),
        }

    @app.post("/api/projects/{project_id}/ai/generate")
    async def generate_ai_draft_stream_endpoint(
        request: Request,
        project_id: str,
        body: AiGenerateRequest,
    ) -> StreamingResponse:
        task_id, created_new = await ai_coordinator.start_or_attach(
            project_id=project_id,
            req=body,
        )
        split_bytes = _extract_stream_chunk_split(request)
        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Task-Id": task_id,
            "X-Idempotent-Reattached": "false" if created_new else "true",
        }
        return StreamingResponse(
            ai_coordinator.stream_task(
                project_id=project_id,
                task_id=task_id,
                reattached=(not created_new),
                split_chunk_bytes=split_bytes,
            ),
            media_type="text/event-stream; charset=utf-8",
            headers=headers,
        )

    @app.get("/api/projects/{project_id}/ai/tasks/{task_id}/stream")
    async def resume_ai_draft_stream_endpoint(
        request: Request,
        project_id: str,
        task_id: str,
    ) -> StreamingResponse:
        await asyncio.to_thread(
            ai_coordinator.get_task_snapshot_sync,
            project_id=project_id,
            task_id=task_id,
        )
        split_bytes = _extract_stream_chunk_split(request)
        return StreamingResponse(
            ai_coordinator.stream_task(
                project_id=project_id,
                task_id=task_id,
                reattached=True,
                split_chunk_bytes=split_bytes,
            ),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Task-Id": task_id,
            },
        )

    @app.get("/api/projects/{project_id}/ai/tasks/{task_id}", response_model=AiTaskSnapshotOut)
    async def get_ai_task_snapshot_endpoint(
        project_id: str,
        task_id: str,
    ) -> AiTaskSnapshotOut:
        return await asyncio.to_thread(
            ai_coordinator.get_task_snapshot_sync,
            project_id=project_id,
            task_id=task_id,
        )

    @app.get("/api/projects/{project_id}/ai/drafts/latest")
    def get_latest_project_ai_draft_endpoint(
        project_id: str,
        section_id: str | None = None,
    ) -> dict[str, Any]:
        with db.immediate_session() as session:
            _require_project(session, project_id)
            snap = ai_coordinator.get_latest_active_draft_in_tx(
                session,
                project_id=project_id,
                section_id=section_id,
            )
            return {"active_ai_draft": snap.model_dump() if snap is not None else None}

    @app.post("/api/projects/{project_id}/ai/tasks/{task_id}/cancel", response_model=AiTaskSnapshotOut)
    async def cancel_ai_task_endpoint(
        project_id: str,
        task_id: str,
    ) -> AiTaskSnapshotOut:
        return await ai_coordinator.cancel_task(
            project_id=project_id,
            task_id=task_id,
        )

    @app.post("/api/projects/{project_id}/ai/tasks/{task_id}/dismiss", response_model=AiTaskSnapshotOut)
    async def dismiss_ai_task_endpoint(
        project_id: str,
        task_id: str,
    ) -> AiTaskSnapshotOut:
        return await asyncio.to_thread(
            ai_coordinator.dismiss_task_sync,
            project_id=project_id,
            task_id=task_id,
        )

    @app.post("/api/projects/{project_id}/ai/tasks/{task_id}/adopt", response_model=AiAdoptResponse)
    async def adopt_ai_task_endpoint(
        request: Request,
        project_id: str,
        task_id: str,
        body: AiAdoptRequest,
    ) -> AiAdoptResponse:
        fault_inject_adopt = bool(
            os.environ.get("PAPERPILOT_ENABLE_FAULT_INJECTION") == "1"
            and (request.headers.get("x-paperpilot-fault-inject") or "").strip().lower()
            == "adopt_fail_after_locator_flush"
        )
        return await asyncio.to_thread(
            ai_coordinator.adopt_task_sync,
            project_id=project_id,
            task_id=task_id,
            body=body,
            fault_inject_after_locator_flush=fault_inject_adopt,
        )

    @app.put("/api/projects/{project_id}/locators/{occ_id}")
    def upsert_locator(project_id: str, occ_id: str, body: LocatorUpsertItem) -> dict[str, Any]:
        if occ_id != body.occ_id:
            raise HTTPException(status_code=422, detail={"code": "OCC_ID_MISMATCH"})
        now = time.time()
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            ref = session.get(ProjectReference, body.pref_id)
            if ref is None or ref.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "REFERENCE_NOT_FOUND"})
            loc = _upsert_locator_in_tx(session, project_id, None, body, now)
            project.project_revision += 1
            project.updated_at = now
            session.flush()
            return {
                "locator": _serialize_locator(loc).model_dump(),
                "project_revision": project.project_revision,
            }

    @app.post("/api/projects/{project_id}/locators/gc")
    def gc_orphaned_locators(project_id: str) -> dict[str, Any]:
        with db.immediate_session() as session:
            _require_project(session, project_id)
            orphans = session.scalars(
                select(CitationLocator).where(
                    CitationLocator.project_id == project_id,
                    CitationLocator.is_orphaned == 1,
                )
            ).all()
            removed_ids = [o.occ_id for o in orphans]
            for o in orphans:
                session.delete(o)
            session.flush()
            return {"removed_occ_ids": removed_ids, "count": len(removed_ids)}

    # ------------------------------------------------------------------
    # DOCX 导出与防过期 project_revision 校验 API
    # ------------------------------------------------------------------

    @app.post("/api/projects/{project_id}/export/docx")
    def export_docx_endpoint(project_id: str, body: DocxExportRequest) -> dict[str, Any]:
        with db.immediate_session() as session:
            project = _require_project(session, project_id)
            if project.project_revision != body.expected_project_revision:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "STALE_PROJECT_REVISION",
                        "expected_project_revision": body.expected_project_revision,
                        "current_project_revision": project.project_revision,
                        "message": (
                            f"项目已发生变更（提交版本 v{body.expected_project_revision} != "
                            f"数据库最新版本 v{project.project_revision}），请刷新同步后重新导出。"
                        ),
                    },
                )
            project_title = project.title
            project_rev = project.project_revision
            sec_rows = session.scalars(
                select(Section).where(Section.project_id == project_id).order_by(Section.sort_order.asc())
            ).all()
            if body.section_ids is not None:
                requested_sec_ids = set(body.section_ids)
                sec_rows = [s for s in sec_rows if s.section_id in requested_sec_ids]
                if not sec_rows:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "NO_VALID_SECTIONS_SELECTED",
                            "message": "指定的导出章节不存在或不属于当前项目。",
                        },
                    )
            project_pref_ids = set(
                session.scalars(
                    select(ProjectReference.pref_id).where(ProjectReference.project_id == project_id)
                ).all()
            )
            snapshots = [
                SectionSnapshot(section_id=s.section_id, title=s.title, content=s.content)
                for s in sec_rows
            ]

        # 严格按当前项目与所选章节正文实际引用的 pref_id 隔离参考文献，拦截无关/示例条目
        cited_pref_ids: set[str] = set()
        for snap in snapshots:
            for m_cite in CITE_OCC_RE.finditer(snap.content):
                p_id = m_cite.group(1)
                if p_id in project_pref_ids:
                    cited_pref_ids.add(p_id)

        filtered_bibliography = [
            entry
            for entry in body.bibliography
            if entry.pref_id is not None and entry.pref_id in cited_pref_ids
        ]
        filtered_out_count = len(body.bibliography) - len(filtered_bibliography)

        export_id = f"exp_r{project_rev}_{int(time.time() * 1000)}"
        project_export_dir = paths.exports_dir / project_id / export_id
        project_export_dir.mkdir(parents=True, exist_ok=True)
        docx_path = project_export_dir / "paper.docx"
        report_path = project_export_dir / "export_report.json"

        report = export_project_to_docx(
            template_path=paths.academic_zh_template,
            output_docx_path=docx_path,
            output_report_path=report_path,
            project_title=project_title,
            project_revision=project_rev,
            csl_style=body.csl_style,
            sections=snapshots,
            citation_clusters=body.citation_clusters,
            bibliography=filtered_bibliography,
        )
        if filtered_out_count > 0:
            report["summary"]["filtered_unreferenced_bib_count"] = filtered_out_count
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        return {
            "export_id": export_id,
            "project_id": project_id,
            "project_revision": project_rev,
            "docx_path": str(docx_path),
            "report_path": str(report_path),
            "download_url": f"/api/projects/{project_id}/exports/{export_id}/docx",
            "export_report": report,
        }

    @app.get("/api/projects/{project_id}/exports/{export_id}/docx")
    def download_exported_docx(project_id: str, export_id: str) -> FileResponse:
        if not re.match(r"^exp_r\d+_\d+$", export_id) or not re.match(r"^[A-Za-z0-9_-]+$", project_id):
            raise HTTPException(status_code=400, detail={"code": "INVALID_EXPORT_ID"})
        target = (paths.exports_dir / project_id / export_id / "paper.docx").resolve()
        if not str(target).startswith(str(paths.exports_dir.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail={"code": "EXPORT_FILE_NOT_FOUND"})
        return FileResponse(
            path=str(target),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"{project_id}_{export_id}.docx",
        )

    # ------------------------------------------------------------------
    # Milestone 4-A: SQLite WAL 一致性备份与项目 ZIP 安全往返 API
    # ------------------------------------------------------------------

    @app.post("/api/backup")
    def create_database_backup() -> dict[str, Any]:
        backup_path = db.create_backup(label="manual")
        integrity_ok = verify_sqlite_integrity(backup_path)
        return {
            "ok": integrity_ok,
            "filename": backup_path.name,
            "backup_path": str(backup_path),
            "size_bytes": backup_path.stat().st_size,
            "schema_version": CURRENT_SCHEMA_VERSION,
            "integrity_ok": integrity_ok,
        }

    @app.post("/api/projects/{project_id}/export/zip")
    def export_project_zip_endpoint(project_id: str) -> dict[str, Any]:
        if not re.match(r"^[A-Za-z0-9_-]+$", project_id):
            raise HTTPException(status_code=400, detail={"code": "INVALID_PROJECT_ID"})
        export_id = f"zip_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        export_dir = paths.exports_dir / project_id / export_id
        zip_path = export_dir / f"{project_id}.zip"
        try:
            summary = export_project_to_zip(
                db=db,
                paths=paths,
                project_id=project_id,
                output_zip_path=zip_path,
                byok_config=byok_config,
            )
        except ProjectArchiveError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from None
        return {
            "export_id": export_id,
            "project_id": project_id,
            "download_url": f"/api/projects/{project_id}/exports/{export_id}/zip",
            **summary,
        }

    @app.get("/api/projects/{project_id}/exports/{export_id}/zip")
    def download_exported_zip(project_id: str, export_id: str) -> FileResponse:
        if not re.match(r"^zip_\d+_[a-f0-9]{6}$", export_id) or not re.match(r"^[A-Za-z0-9_-]+$", project_id):
            raise HTTPException(status_code=400, detail={"code": "INVALID_EXPORT_ID"})
        target = (paths.exports_dir / project_id / export_id / f"{project_id}.zip").resolve()
        if not str(target).startswith(str(paths.exports_dir.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail={"code": "EXPORT_FILE_NOT_FOUND"})
        return FileResponse(
            path=str(target),
            media_type="application/zip",
            filename=f"{project_id}_{export_id}.zip",
        )

    @app.post("/api/projects/import/zip", status_code=201)
    async def import_project_zip_endpoint(file: UploadFile = File(...)) -> dict[str, Any]:
        tmp_upload = paths.exports_dir / f".import_{uuid.uuid4().hex[:10]}.zip.tmp"
        paths.exports_dir.mkdir(parents=True, exist_ok=True)
        try:
            with tmp_upload.open("wb") as out_f:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
            summary = import_project_from_zip(db=db, paths=paths, zip_path=tmp_upload)
            with db.immediate_session() as session:
                detail = _load_project_detail_in_tx(session, summary["project_id"], ai_coordinator)
            return {
                "ok": True,
                "import_summary": {
                    "section_count": summary["section_count"],
                    "reference_count": summary["reference_count"],
                    "locator_count": summary["locator_count"],
                    "pdf_count": summary["pdf_count"],
                },
                "project": detail.model_dump(),
            }
        except ProjectArchiveError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from None
        finally:
            with contextlib.suppress(OSError):
                if tmp_upload.exists():
                    tmp_upload.unlink()

    # ------------------------------------------------------------------
    # 可选静态前端托管（生产便携包同源模式，零磁盘写 Token）
    # ------------------------------------------------------------------
    if frontend_dist_dir and (frontend_dist_dir / "index.html").is_file():
        assets_dir = frontend_dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", response_class=HTMLResponse)
        def serve_index() -> HTMLResponse:
            raw_html = (frontend_dist_dir / "index.html").read_text(encoding="utf-8")
            bootstrap_js = (
                "<script>"
                f"window.__PAPERPILOT_RUNTIME__ = {json.dumps({'sessionToken': session_token})};"
                "</script>"
            )
            injected = raw_html.replace("</head>", f"{bootstrap_js}\n</head>", 1)
            return HTMLResponse(content=injected, headers={"Cache-Control": "no-store"})

    if startup_timings is not None:
        startup_timings["fastapi_app_mount_ms"] = round((time.perf_counter() - t_routes0) * 1000.0, 2)

    return app


def _require_project(session, project_id: str) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail={"code": "PROJECT_NOT_FOUND"})
    return project


def _upsert_locator_in_tx(
    session,
    project_id: str,
    section_id: str | None,
    item: LocatorUpsertItem,
    now: float,
) -> CitationLocator:
    clean_printed = item.printed_page.strip() if item.printed_page is not None else None
    if clean_printed == "":
        clean_printed = None

    loc = session.get(CitationLocator, item.occ_id)
    if loc is None:
        loc = CitationLocator(
            occ_id=item.occ_id,
            project_id=project_id,
            pref_id=item.pref_id,
            section_id=section_id,
            physical_page=item.physical_page,
            printed_page=clean_printed,
            is_orphaned=0,
            created_at=now,
            updated_at=now,
        )
        session.add(loc)
    else:
        if loc.project_id != project_id:
            raise HTTPException(status_code=409, detail={"code": "OCC_ID_CROSS_PROJECT_CONFLICT"})
        loc.pref_id = item.pref_id
        if section_id is not None:
            loc.section_id = section_id
        loc.physical_page = item.physical_page
        loc.printed_page = clean_printed
        loc.is_orphaned = 0
        loc.updated_at = now
    return loc


def _load_project_detail_in_tx(
    session,
    project_id: str,
    ai_coordinator: AiWritingCoordinator | None = None,
) -> ProjectDetailOut:
    project = _require_project(session, project_id)
    secs = session.scalars(
        select(Section).where(Section.project_id == project_id).order_by(Section.sort_order.asc())
    ).all()
    refs = session.scalars(
        select(ProjectReference)
        .where(ProjectReference.project_id == project_id)
        .order_by(ProjectReference.created_at.asc())
    ).all()
    locs = session.scalars(
        select(CitationLocator)
        .where(CitationLocator.project_id == project_id)
        .order_by(CitationLocator.created_at.asc())
    ).all()
    active_draft = (
        ai_coordinator.get_latest_active_draft_in_tx(session, project_id)
        if ai_coordinator is not None
        else None
    )
    return ProjectDetailOut(
        project_id=project.project_id,
        title=project.title,
        csl_style=project.csl_style,
        project_revision=project.project_revision,
        created_at=project.created_at,
        updated_at=project.updated_at,
        sections=[_serialize_section(s) for s in secs],
        references=[_serialize_ref(r) for r in refs],
        locators=[_serialize_locator(l) for l in locs],
        active_ai_draft=active_draft,
    )


def _validate_http_parse_timeout(
    parse_timeout_sec: float | None,
    pdf_pool: PdfParseSubprocessPool,
) -> float:
    try:
        return validate_parse_timeout_sec(
            parse_timeout_sec,
            default_timeout_sec=pdf_pool.default_timeout_sec,
            max_timeout_sec=pdf_pool.max_timeout_sec,
        )
    except PdfInvalidTimeoutConfigError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_PARSE_TIMEOUT",
                "max_timeout_sec": pdf_pool.max_timeout_sec,
                "message": str(exc),
            },
        ) from exc


def _raise_http_for_pdf_parse_exception(exc: Exception) -> None:
    if isinstance(exc, PdfResourceLimitError):
        status = 413 if exc.code == "PDF_TOO_LARGE" else 422
        raise HTTPException(
            status_code=status,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    if isinstance(exc, PdfInvalidTimeoutConfigError):
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_PARSE_TIMEOUT", "message": str(exc)},
        ) from exc
    if isinstance(exc, PdfParseTimeoutError):
        raise HTTPException(
            status_code=504,
            detail={"code": "PDF_PARSE_TIMEOUT", "message": str(exc)},
        ) from exc
    if isinstance(exc, PdfParseSubprocessError):
        raise HTTPException(
            status_code=422,
            detail={"code": "PDF_PARSE_FAILED", "message": f"PDF 解析失败: {exc}"},
        ) from exc
    raise HTTPException(
        status_code=500,
        detail={"code": "PDF_PARSE_INTERNAL_ERROR", "message": f"PDF 解析内部异常: {exc}"},
    ) from exc


def _safe_unlink_single_pdf(paths: AppPaths, target_path: Path | None) -> None:
    """仅允许清理外置 pdfs_dir 目录内的单个已废弃/损坏/临时 PDF 文件（带 Windows 句柄释放微退避重试）。"""
    if target_path is None:
        return
    with contextlib.suppress(OSError):
        resolved = target_path.resolve()
        if not str(resolved).startswith(str(paths.pdfs_dir.resolve())):
            return
        for attempt in range(8):
            if not resolved.is_file():
                return
            try:
                resolved.unlink(missing_ok=True)
                return
            except PermissionError:
                if attempt == 7:
                    return
                time.sleep(0.03)


def _safe_unlink_unreferenced_pdf(
    *,
    db: DatabaseManager,
    paths: AppPaths,
    pdf_rel_path: str | None,
) -> None:
    """仅在没有任何有效 ReferenceDocument 引用同一个内容寻址 pdf_rel_path 时删除物理单文件。"""
    if not pdf_rel_path:
        return
    with db.immediate_session() as session:
        ref_count = int(
            session.scalar(
                select(func.count())
                .select_from(ReferenceDocument)
                .where(
                    ReferenceDocument.pdf_rel_path == pdf_rel_path,
                    ReferenceDocument.parse_status == "parsed",
                )
            )
            or 0
        )
    if ref_count == 0:
        cand = (paths.data_dir / pdf_rel_path).resolve()
        _safe_unlink_single_pdf(paths, cand)


def _mark_binding_doc_failed(
    *,
    db: DatabaseManager,
    project_id: str,
    pref_id: str,
    filename: str,
    file_size: int,
    sha256: str,
    error_text: str,
) -> None:
    """当已有文献绑定 PDF 解析超时或失败时，将该文献的 ReferenceDocument 明确标记为 failed。"""
    now = time.time()
    with db.immediate_session() as session:
        ref = session.get(ProjectReference, pref_id)
        if ref is None or ref.project_id != project_id:
            return
        doc = ref.pdf_document
        if doc is None:
            ref.pdf_document = ReferenceDocument(
                doc_id=_new_id("doc"),
                project_id=project_id,
                pref_id=pref_id,
                filename=filename,
                pdf_rel_path="",
                file_size=file_size,
                sha256=sha256,
                page_count=0,
                chunk_count=0,
                has_page_labels=0,
                parse_status="failed",
                parse_error=error_text[:500],
                created_at=now,
                updated_at=now,
            )
        elif doc.parse_status != "parsed":
            session.execute(
                text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
                {"pid": project_id, "pref": pref_id},
            )
            session.execute(delete(ReferencePage).where(ReferencePage.doc_id == doc.doc_id))
            session.execute(delete(PdfChunk).where(PdfChunk.doc_id == doc.doc_id))
            doc.filename = filename
            doc.pdf_rel_path = ""
            doc.file_size = file_size
            doc.sha256 = sha256
            doc.page_count = 0
            doc.chunk_count = 0
            doc.parse_status = "failed"
            doc.parse_error = error_text[:500]
            doc.updated_at = now
        session.flush()


def _cleanup_aborted_import_ref(
    *,
    db: DatabaseManager,
    project_id: str,
    pref_id: str,
) -> None:
    """当一键 import-pdf 在解析期失败或超时后，即时回滚清理预登记的半成品文献记录。"""
    with db.immediate_session() as session:
        session.execute(
            text("DELETE FROM pdf_chunks_fts WHERE project_id = :pid AND pref_id = :pref;"),
            {"pid": project_id, "pref": pref_id},
        )
        ref = session.get(ProjectReference, pref_id)
        if ref is not None and ref.project_id == project_id:
            session.delete(ref)
        session.flush()


async def _receive_pdf_to_temp_outside_tx(
    *,
    paths: AppPaths,
    project_id: str,
    upload: UploadFile,
    max_file_bytes: int,
) -> tuple[str, Path, int, str]:
    """
    在任何 SQLite 事务外接收上传流至 `.tmp_*.part` 临时文件：
    - 实时拦截超过 max_file_bytes 的大文件；
    - 计算完整 SHA-256 并执行 flush + os.fsync；
    - 校验 %PDF- 文件头，校验失败自动清理临时文件。
    """
    raw_name = Path(upload.filename or "document.pdf").name

    proj_pdf_dir = (paths.pdfs_dir / project_id).resolve()
    if not str(proj_pdf_dir).startswith(str(paths.pdfs_dir.resolve())):
        raise HTTPException(status_code=400, detail={"code": "INVALID_PROJECT_ID"})
    proj_pdf_dir.mkdir(parents=True, exist_ok=True)

    tmp_path = (proj_pdf_dir / f".tmp_{uuid.uuid4().hex}.pdf.part").resolve()
    if not str(tmp_path).startswith(str(proj_pdf_dir)):
        raise HTTPException(status_code=400, detail={"code": "INVALID_PDF_PATH"})

    hasher = hashlib.sha256()
    total_bytes = 0
    header_buf = bytearray()
    limit_mb = round(max_file_bytes / (1024 * 1024), 2)

    try:
        with tmp_path.open("wb") as out_f:
            while True:
                chunk = await upload.read(256 * 1024)
                if not chunk:
                    break
                if len(header_buf) < 16:
                    need = 16 - len(header_buf)
                    header_buf.extend(chunk[:need])
                total_bytes += len(chunk)
                if max_file_bytes > 0 and total_bytes > max_file_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "PDF_TOO_LARGE",
                            "max_bytes": max_file_bytes,
                            "message": f"PDF 文件体积超过 {limit_mb} MB 保护限制",
                        },
                    )
                hasher.update(chunk)
                out_f.write(chunk)
            out_f.flush()
            os.fsync(out_f.fileno())
    except HTTPException:
        _safe_unlink_single_pdf(paths, tmp_path)
        raise
    except Exception as exc:
        _safe_unlink_single_pdf(paths, tmp_path)
        raise HTTPException(
            status_code=500,
            detail={"code": "PDF_WRITE_ERROR", "message": f"写入临时 PDF 失败: {exc}"},
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            await upload.close()

    if total_bytes < 8 or b"%PDF-" not in bytes(header_buf):
        _safe_unlink_single_pdf(paths, tmp_path)
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_PDF_HEADER", "message": "上传文件不是合法的 PDF 文档（缺少 %PDF- 头部）"},
        )

    return raw_name, tmp_path, total_bytes, hasher.hexdigest()


def _promote_temp_pdf_atomically(
    *,
    paths: AppPaths,
    project_id: str,
    tmp_pdf_path: Path,
    file_sha256: str,
) -> tuple[Path, str]:
    """将校验通过的 `.tmp_*.part` 临时文件原子重命名为按 SHA-256 寻址的正式 `.pdf` 文件。"""
    proj_pdf_dir = (paths.pdfs_dir / project_id).resolve()
    final_path = (proj_pdf_dir / f"{file_sha256}.pdf").resolve()
    if not str(final_path).startswith(str(proj_pdf_dir)):
        _safe_unlink_single_pdf(paths, tmp_pdf_path)
        raise HTTPException(status_code=400, detail={"code": "INVALID_PDF_PATH"})

    try:
        if final_path.is_file():
            # 同项目已存在完全相同 SHA-256 的完整正式文件，直接复用并清理临时文件
            _safe_unlink_single_pdf(paths, tmp_pdf_path)
        else:
            os.replace(tmp_pdf_path, final_path)
    except Exception as exc:
        _safe_unlink_single_pdf(paths, tmp_pdf_path)
        raise HTTPException(
            status_code=500,
            detail={"code": "PDF_ATOMIC_PROMOTE_ERROR", "message": f"原子重命名 PDF 失败: {exc}"},
        ) from exc

    rel_posix = final_path.relative_to(paths.data_dir.resolve()).as_posix()
    return final_path, rel_posix


def _persist_parsed_pdf_in_tx(
    session,
    *,
    project_id: str,
    pref_id: str,
    page_offset: int | None,
    filename: str,
    pdf_rel_path: str,
    file_size: int,
    sha256: str,
    parsed: PdfParseOutput,
    now: float,
) -> tuple[ReferenceDocument, list[ReferencePage]]:
    """在毫秒级 BEGIN IMMEDIATE 短事务内一次性落库文档元数据、双页码映射与 FTS5 切片。"""
    doc_id = _new_id("doc")
    doc_obj = ReferenceDocument(
        doc_id=doc_id,
        project_id=project_id,
        pref_id=pref_id,
        filename=filename,
        pdf_rel_path=pdf_rel_path,
        file_size=file_size,
        sha256=sha256,
        page_count=parsed.page_count,
        chunk_count=len(parsed.chunks),
        has_page_labels=1 if parsed.has_page_labels else 0,
        parse_status="parsed",
        parse_error=None,
        created_at=now,
        updated_at=now,
    )
    session.add(doc_obj)
    session.flush()

    page_objs: list[ReferencePage] = []
    printed_by_phys: dict[int, str | None] = {}
    for p_info in parsed.pages:
        eff_printed, eff_src = resolve_effective_printed_page(
            physical_page=p_info.physical_page,
            extracted_printed_page=p_info.extracted_printed_page,
            extracted_source=p_info.extracted_source,
            page_offset=page_offset,
            has_manual_override=False,
            manual_printed_page=None,
        )
        printed_by_phys[p_info.physical_page] = eff_printed
        p_obj = ReferencePage(
            doc_id=doc_id,
            project_id=project_id,
            pref_id=pref_id,
            physical_page=p_info.physical_page,
            extracted_printed_page=p_info.extracted_printed_page,
            extracted_source=p_info.extracted_source,
            has_manual_override=0,
            manual_printed_page=None,
            printed_page=eff_printed,
            printed_page_source=eff_src,
            updated_at=now,
        )
        page_objs.append(p_obj)
    session.add_all(page_objs)

    chunk_objs: list[PdfChunk] = []
    fts_params: list[dict[str, Any]] = []
    for c_item in parsed.chunks:
        cid = _new_id("chk")
        eff_prt = printed_by_phys.get(c_item.physical_page)
        chunk_objs.append(
            PdfChunk(
                chunk_id=cid,
                doc_id=doc_id,
                project_id=project_id,
                pref_id=pref_id,
                physical_page=c_item.physical_page,
                printed_page=eff_prt,
                chunk_index=c_item.chunk_index,
                raw_text=c_item.raw_text,
                segmented_text=c_item.segmented_text,
                created_at=now,
            )
        )
        fts_params.append(
            {
                "chunk_id": cid,
                "project_id": project_id,
                "doc_id": doc_id,
                "pref_id": pref_id,
                "physical_page": c_item.physical_page,
                "printed_page": eff_prt,
                "chunk_index": c_item.chunk_index,
                "raw_text": c_item.raw_text,
                "segmented_text": c_item.segmented_text,
            }
        )

    session.add_all(chunk_objs)
    if fts_params:
        session.execute(
            text(
                """
                INSERT INTO pdf_chunks_fts (
                    chunk_id, project_id, doc_id, pref_id,
                    physical_page, printed_page, chunk_index, raw_text, segmented_text
                ) VALUES (
                    :chunk_id, :project_id, :doc_id, :pref_id,
                    :physical_page, :printed_page, :chunk_index, :raw_text, :segmented_text
                );
                """
            ),
            fts_params,
        )
    return doc_obj, page_objs


def _recompute_ref_pages_and_chunks_in_tx(
    session,
    *,
    doc_id: str,
    page_offset: int | None,
    now: float,
) -> list[ReferencePage]:
    """当全局 page_offset 或单页覆写变更时，在同一事务内重算每页 printed_page 并同步刷新切片表与 FTS5 虚表。"""
    page_rows = list(
        session.scalars(
            select(ReferencePage)
            .where(ReferencePage.doc_id == doc_id)
            .order_by(ReferencePage.physical_page.asc())
        ).all()
    )
    for p in page_rows:
        eff_printed, eff_src = resolve_effective_printed_page(
            physical_page=p.physical_page,
            extracted_printed_page=p.extracted_printed_page,
            extracted_source=p.extracted_source,
            page_offset=page_offset,
            has_manual_override=bool(p.has_manual_override),
            manual_printed_page=p.manual_printed_page,
        )
        if p.printed_page != eff_printed or p.printed_page_source != eff_src:
            p.printed_page = eff_printed
            p.printed_page_source = eff_src
            p.updated_at = now
            session.execute(
                update(PdfChunk)
                .where(PdfChunk.doc_id == doc_id, PdfChunk.physical_page == p.physical_page)
                .values(printed_page=eff_printed)
            )
            session.execute(
                text(
                    "UPDATE pdf_chunks_fts SET printed_page = :pp WHERE doc_id = :did AND physical_page = :phys;"
                ),
                {"pp": eff_printed, "did": doc_id, "phys": p.physical_page},
            )
    return page_rows


def _build_pages_detail_out(
    ref: ProjectReference,
    doc_obj: ReferenceDocument | None,
    page_rows: list[ReferencePage],
) -> ReferencePagesDetailOut:
    return ReferencePagesDetailOut(
        pref_id=ref.pref_id,
        project_id=ref.project_id,
        page_offset=ref.page_offset,
        pdf_doc=_serialize_pdf_doc(doc_obj),
        pages=[
            ReferencePageOut(
                physical_page=p.physical_page,
                extracted_printed_page=p.extracted_printed_page,
                extracted_source=p.extracted_source,
                has_manual_override=bool(p.has_manual_override),
                manual_printed_page=p.manual_printed_page,
                printed_page=p.printed_page,
                printed_page_source=p.printed_page_source,
            )
            for p in page_rows
        ],
    )
