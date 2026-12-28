"""
CitePeg · 引锚 v1.0.0 — 项目 ZIP 安全导出与导入（Milestone 4-A 数据安全加固）

安全铁律：
1. 导出零密钥泄露：
   - 导出仅包含项目文稿（sections）、参考文献（references）、引用定位器（citation_locators，双页码解耦保留）、
     PDF 文档元数据（reference_documents）、双页码映射（reference_pages）、切片索引（pdf_chunks）及关联 PDF 文件；
   - 导出前强制校验 ZIP 内绝不含 `byok/`、`provider_config.json`、明文或 DPAPI 密文 API Key 以及相关凭据键；
   - 采用临时文件写入 + 校验通过后 `os.replace` 原子落盘，失败自动清理。
2. 导入安全防护与干净回滚：
   - 严格拦截 Zip Slip 路径穿越（`..`、绝对路径、盘符前缀、反斜杠绕过、空字节、符号链接）；
   - 执行 `zf.testzip()` CRC 完整性校验与解压体积/条目数上限检查，拦截损坏或恶意 ZIP；
   - 先解压至隔离临时目录（staging），校验通过后再生成全新 ID（重写正文 `[@ref:pref#occ]` 标记防冲突）写入目标目录与单事务 SQLite；
   - 任意步骤异常时立即删除本次新写入的目标 PDF 文件与临时目录，事务自动回滚，零污染现有数据目录。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Any, Optional
import uuid
import zipfile

from sqlalchemy import select, text

from backend.byok_adapter import ByokConfigManager
from backend.config import AppPaths
from backend.database import DatabaseManager
from backend.models import (
    CitationLocator,
    PdfChunk,
    Project,
    ProjectReference,
    ReferenceDocument,
    ReferencePage,
    Section,
)

PROJECT_ARCHIVE_SCHEMA = "paperpilot.project_archive.v1"
CITE_OCC_RE = re.compile(r"\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

MAX_ARCHIVE_ENTRIES = 5000
MAX_SINGLE_ENTRY_BYTES = 200 * 1024 * 1024  # 200 MB
MAX_TOTAL_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB

FORBIDDEN_ENTRY_BASENAMES = {"provider_config.json", ".env"}
FORBIDDEN_MANIFEST_KEYS = {"api_key", "encrypted_api_key", "has_encrypted_api_key", "x-api-key"}


class ProjectArchiveError(Exception):
    """项目 ZIP 导出/导入业务与安全异常。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_forbidden_secrets(
    *,
    byok_config_path: Path | None = None,
    byok_config: ByokConfigManager | None = None,
) -> list[str]:
    """收集当前进程与外置 BYOK 配置文件中可能存在的明文或 DPAPI 密文 API Key，供导出前泄露拦截。"""
    secrets_found: set[str] = set()

    if byok_config is not None:
        active_key = getattr(byok_config, "_api_key", None)
        if isinstance(active_key, str) and len(active_key.strip()) >= 6:
            secrets_found.add(active_key.strip())

    if byok_config_path is not None and byok_config_path.is_file():
        with contextlib.suppress(OSError, ValueError, TypeError):
            raw = json.loads(byok_config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                enc_val = raw.get("encrypted_api_key")
                if isinstance(enc_val, str) and len(enc_val.strip()) >= 8:
                    secrets_found.add(enc_val.strip())
                plain_val = raw.get("api_key")
                if isinstance(plain_val, str) and len(plain_val.strip()) >= 6:
                    secrets_found.add(plain_val.strip())

    return sorted(secrets_found, key=len, reverse=True)


def _assert_no_forbidden_keys_in_obj(obj: Any, path_prefix: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_MANIFEST_KEYS:
                raise ProjectArchiveError(
                    code="ARCHIVE_SECRET_LEAK_BLOCKED",
                    message=f"导出安全校验失败：检测到敏感字段 {path_prefix}{k}",
                    status_code=500,
                )
            _assert_no_forbidden_keys_in_obj(v, f"{path_prefix}{k}.")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys_in_obj(item, f"{path_prefix}[{idx}].")


def assert_zip_has_no_secrets(zip_path: Path, forbidden_secrets: list[str]) -> None:
    """导出后显式扫描 ZIP 内容，确保绝不包含 BYOK 配置文件或任何明文/密文 API Key。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            norm_name = info.filename.replace("\\", "/")
            lower_name = norm_name.lower()
            basename = Path(norm_name).name.lower()
            if basename in FORBIDDEN_ENTRY_BASENAMES or lower_name.startswith("byok/") or "/byok/" in lower_name:
                raise ProjectArchiveError(
                    code="ARCHIVE_SECRET_LEAK_BLOCKED",
                    message=f"导出安全校验失败：检测到禁止打包的凭据文件 {info.filename}",
                    status_code=500,
                )
            if norm_name == "manifest.json":
                raw_text = zf.read(info.filename).decode("utf-8")
                parsed = json.loads(raw_text)
                _assert_no_forbidden_keys_in_obj(parsed)
                for secret in forbidden_secrets:
                    if secret and secret in raw_text:
                        raise ProjectArchiveError(
                            code="ARCHIVE_SECRET_LEAK_BLOCKED",
                            message="导出安全校验失败：manifest.json 检测到疑似 API Key 泄露，已中止导出",
                            status_code=500,
                        )


def _validate_zip_entry_name(raw_name: str) -> str:
    """严格拦截 Zip Slip 路径穿越、盘符路径、绝对路径与空字节。"""
    if not raw_name or "\x00" in raw_name:
        raise ProjectArchiveError(
            code="ZIP_SLIP_DETECTED",
            message="ZIP 包含非法空文件名或空字节，已拒绝导入",
            status_code=400,
        )
    norm = raw_name.replace("\\", "/")
    if norm.startswith("/") or WINDOWS_DRIVE_RE.match(norm):
        raise ProjectArchiveError(
            code="ZIP_SLIP_DETECTED",
            message=f"安全拦截：检测到绝对路径条目 '{raw_name}'",
            status_code=400,
        )
    parts = [p for p in norm.split("/") if p != ""]
    if any(p == ".." for p in parts):
        raise ProjectArchiveError(
            code="ZIP_SLIP_DETECTED",
            message=f"安全拦截：检测到路径穿越条目 '{raw_name}'",
            status_code=400,
        )
    if not parts:
        raise ProjectArchiveError(
            code="INVALID_ZIP_ENTRY",
            message=f"ZIP 包含无效条目 '{raw_name}'",
            status_code=400,
        )
    return "/".join(parts)


def export_project_to_zip(
    *,
    db: DatabaseManager,
    paths: AppPaths,
    project_id: str,
    output_zip_path: Path,
    byok_config: ByokConfigManager | None = None,
) -> dict[str, Any]:
    """将指定项目完整导出为单一 ZIP 包（不含任何 BYOK 明文/密文 API Key）。"""
    data_root = paths.data_dir.resolve()
    pdfs_root = paths.pdfs_dir.resolve()

    with db.immediate_session() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ProjectArchiveError(
                code="PROJECT_NOT_FOUND",
                message=f"项目不存在: {project_id}",
                status_code=404,
            )

        sections = session.scalars(
            select(Section).where(Section.project_id == project_id).order_by(Section.sort_order.asc())
        ).all()
        refs = session.scalars(
            select(ProjectReference)
            .where(ProjectReference.project_id == project_id)
            .order_by(ProjectReference.created_at.asc())
        ).all()
        locators = session.scalars(
            select(CitationLocator).where(CitationLocator.project_id == project_id)
        ).all()
        docs = session.scalars(
            select(ReferenceDocument).where(ReferenceDocument.project_id == project_id)
        ).all()
        pages = session.scalars(
            select(ReferencePage).where(ReferencePage.project_id == project_id)
        ).all()
        chunks = session.scalars(
            select(PdfChunk).where(PdfChunk.project_id == project_id)
        ).all()

        pdf_files_to_pack: list[tuple[str, Path]] = []
        serialized_docs: list[dict[str, Any]] = []
        for doc in docs:
            archive_pdf_path = ""
            if doc.pdf_rel_path:
                cand = (data_root / doc.pdf_rel_path).resolve()
                if str(cand).startswith(str(pdfs_root)) and cand.is_file():
                    safe_doc_id = re.sub(r"[^A-Za-z0-9_-]", "_", doc.doc_id)
                    archive_pdf_path = f"pdfs/{safe_doc_id}.pdf"
                    pdf_files_to_pack.append((archive_pdf_path, cand))
            serialized_docs.append(
                {
                    "doc_id": doc.doc_id,
                    "pref_id": doc.pref_id,
                    "filename": doc.filename,
                    "archive_pdf_path": archive_pdf_path,
                    "file_size": doc.file_size,
                    "sha256": doc.sha256,
                    "page_count": doc.page_count,
                    "chunk_count": doc.chunk_count,
                    "has_page_labels": int(doc.has_page_labels),
                    "parse_status": doc.parse_status,
                    "parse_error": doc.parse_error,
                    "created_at": doc.created_at,
                    "updated_at": doc.updated_at,
                }
            )

        manifest: dict[str, Any] = {
            "schema": PROJECT_ARCHIVE_SCHEMA,
            "exported_at": time.time(),
            "project": {
                "project_id": project.project_id,
                "title": project.title,
                "csl_style": project.csl_style,
                "project_revision": project.project_revision,
                "created_at": project.created_at,
                "updated_at": project.updated_at,
            },
            "sections": [
                {
                    "section_id": s.section_id,
                    "title": s.title,
                    "content": s.content,
                    "sort_order": s.sort_order,
                    "version": s.version,
                    "created_at": s.created_at,
                    "updated_at": s.updated_at,
                }
                for s in sections
            ],
            "references": [
                {
                    "pref_id": r.pref_id,
                    "ref_type": r.ref_type,
                    "title": r.title,
                    "authors_json": r.authors_json,
                    "editors_json": getattr(r, "editors_json", "[]") or "[]",
                    "year": r.year,
                    "edition": getattr(r, "edition", "") or "",
                    "container_title": r.container_title,
                    "volume": r.volume,
                    "issue": r.issue,
                    "pages": r.pages,
                    "publisher": r.publisher,
                    "publisher_place": r.publisher_place,
                    "isbn": getattr(r, "isbn", "") or "",
                    "doi": r.doi,
                    "url": r.url,
                    "language": r.language,
                    "page_offset": r.page_offset,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                }
                for r in refs
            ],
            "locators": [
                {
                    "occ_id": loc.occ_id,
                    "pref_id": loc.pref_id,
                    "section_id": loc.section_id,
                    "physical_page": loc.physical_page,
                    "printed_page": loc.printed_page,
                    "is_orphaned": int(loc.is_orphaned),
                    "created_at": loc.created_at,
                    "updated_at": loc.updated_at,
                }
                for loc in locators
            ],
            "reference_documents": serialized_docs,
            "reference_pages": [
                {
                    "doc_id": p.doc_id,
                    "pref_id": p.pref_id,
                    "physical_page": p.physical_page,
                    "extracted_printed_page": p.extracted_printed_page,
                    "extracted_source": p.extracted_source,
                    "has_manual_override": int(p.has_manual_override),
                    "manual_printed_page": p.manual_printed_page,
                    "printed_page": p.printed_page,
                    "printed_page_source": p.printed_page_source,
                    "updated_at": p.updated_at,
                }
                for p in pages
            ],
            "pdf_chunks": [
                {
                    "chunk_id": c.chunk_id,
                    "doc_id": c.doc_id,
                    "pref_id": c.pref_id,
                    "physical_page": c.physical_page,
                    "printed_page": c.printed_page,
                    "chunk_index": c.chunk_index,
                    "raw_text": c.raw_text,
                    "segmented_text": c.segmented_text,
                    "created_at": c.created_at,
                }
                for c in chunks
            ],
        }

    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2)
    forbidden_secrets = collect_forbidden_secrets(
        byok_config_path=paths.byok_config_path,
        byok_config=byok_config,
    )
    _assert_no_forbidden_keys_in_obj(manifest)
    for secret in forbidden_secrets:
        if secret and secret in manifest_text:
            raise ProjectArchiveError(
                code="ARCHIVE_SECRET_LEAK_BLOCKED",
                message="导出安全校验失败：检测到疑似 API Key 出现在项目导出数据中，已中止导出",
                status_code=500,
            )

    output_zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = output_zip_path.parent / f".{output_zip_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest_text.encode("utf-8"))
            for arc_name, src_pdf in pdf_files_to_pack:
                zf.write(src_pdf, arcname=arc_name)

        # 二次复检生成的 ZIP 文件本身
        assert_zip_has_no_secrets(tmp_zip, forbidden_secrets)
        os.replace(tmp_zip, output_zip_path)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_zip.exists():
                tmp_zip.unlink()
        raise

    return {
        "zip_path": str(output_zip_path),
        "size_bytes": output_zip_path.stat().st_size,
        "section_count": len(manifest["sections"]),
        "reference_count": len(manifest["references"]),
        "locator_count": len(manifest["locators"]),
        "pdf_count": len(pdf_files_to_pack),
        "secret_scan_passed": True,
    }


def import_project_from_zip(
    *,
    db: DatabaseManager,
    paths: AppPaths,
    zip_path: Path,
) -> dict[str, Any]:
    """
    安全导入项目 ZIP 并执行完整还原：
    - 拦截 Zip Slip、符号链接、绝对路径、超大/超多条目、损坏 CRC 与非法 manifest；
    - 全程使用临时 staging 目录，导入失败时自动清理所有已落盘目标 PDF 并回滚事务，不污染数据目录。
    """
    if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
        raise ProjectArchiveError(
            code="INVALID_ZIP_FILE",
            message="上传的文件不是合法的 ZIP 压缩包或已损坏",
            status_code=400,
        )

    staging_dir = Path(tempfile.mkdtemp(prefix="pp_zip_import_"))
    written_pdf_paths: list[Path] = []
    project_pdf_dir: Optional[Path] = None

    try:
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) == 0:
                    raise ProjectArchiveError(
                        code="EMPTY_ZIP_ARCHIVE",
                        message="ZIP 压缩包为空",
                        status_code=400,
                    )
                if len(infos) > MAX_ARCHIVE_ENTRIES:
                    raise ProjectArchiveError(
                        code="ZIP_TOO_MANY_ENTRIES",
                        message=f"ZIP 条目数超出安全上限 ({MAX_ARCHIVE_ENTRIES})",
                        status_code=400,
                    )

                total_uncompressed = 0
                safe_entries: list[tuple[zipfile.ZipInfo, str]] = []
                for info in infos:
                    if info.file_size < 0 or info.file_size > MAX_SINGLE_ENTRY_BYTES:
                        raise ProjectArchiveError(
                            code="ZIP_ENTRY_TOO_LARGE",
                            message=f"ZIP 单文件体积超出安全上限: {info.filename}",
                            status_code=400,
                        )
                    total_uncompressed += info.file_size
                    if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                        raise ProjectArchiveError(
                            code="ZIP_TOTAL_SIZE_TOO_LARGE",
                            message="ZIP 解压总体积超出安全上限",
                            status_code=400,
                        )

                    # 拒绝符号链接
                    unix_mode = (info.external_attr >> 16) & 0o170000
                    if stat.S_ISLNK(unix_mode):
                        raise ProjectArchiveError(
                            code="ZIP_SYMLINK_FORBIDDEN",
                            message=f"安全拦截：ZIP 不允许包含符号链接条目 '{info.filename}'",
                            status_code=400,
                        )

                    safe_rel = _validate_zip_entry_name(info.filename)
                    if not info.is_dir():
                        safe_entries.append((info, safe_rel))

                # CRC 完整性校验，拦截损坏 ZIP
                bad_entry = zf.testzip()
                if bad_entry is not None:
                    raise ProjectArchiveError(
                        code="CORRUPTED_ZIP_CRC",
                        message=f"ZIP 文件已损坏（CRC 校验失败）: {bad_entry}",
                        status_code=400,
                    )

                staging_root = staging_dir.resolve()
                for info, safe_rel in safe_entries:
                    target = (staging_root / safe_rel).resolve()
                    try:
                        target.relative_to(staging_root)
                    except ValueError:
                        raise ProjectArchiveError(
                            code="ZIP_SLIP_DETECTED",
                            message=f"安全拦截：条目解压路径越界 '{info.filename}'",
                            status_code=400,
                        ) from None
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_f, target.open("wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError) as exc:
            if isinstance(exc, ProjectArchiveError):
                raise
            raise ProjectArchiveError(
                code="INVALID_ZIP_FILE",
                message=f"ZIP 压缩包结构非法或已损坏: {exc}",
                status_code=400,
            ) from None

        manifest_path = staging_dir / "manifest.json"
        if not manifest_path.is_file():
            raise ProjectArchiveError(
                code="MISSING_MANIFEST",
                message="ZIP 缺少必需的 manifest.json 文件",
                status_code=400,
            )

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ProjectArchiveError(
                code="INVALID_MANIFEST_JSON",
                message=f"manifest.json 解析失败: {exc}",
                status_code=400,
            ) from None

        if not isinstance(manifest, dict) or manifest.get("schema") != PROJECT_ARCHIVE_SCHEMA:
            raise ProjectArchiveError(
                code="UNSUPPORTED_ARCHIVE_SCHEMA",
                message=f"不支持的项目归档格式版本: {manifest.get('schema') if isinstance(manifest, dict) else type(manifest).__name__}",
                status_code=400,
            )

        proj_data = manifest.get("project")
        sections_data = manifest.get("sections")
        refs_data = manifest.get("references")
        locators_data = manifest.get("locators")
        docs_data = manifest.get("reference_documents") or []
        pages_data = manifest.get("reference_pages") or []
        chunks_data = manifest.get("pdf_chunks") or []

        if (
            not isinstance(proj_data, dict)
            or not isinstance(sections_data, list)
            or not isinstance(refs_data, list)
            or not isinstance(locators_data, list)
        ):
            raise ProjectArchiveError(
                code="INVALID_MANIFEST_STRUCTURE",
                message="manifest.json 缺少有效的 project/sections/references/locators 结构",
                status_code=400,
            )

        now = time.time()
        new_project_id = _new_id("proj")
        sec_id_map: dict[str, str] = {}
        pref_id_map: dict[str, str] = {}
        occ_id_map: dict[str, str] = {}
        doc_id_map: dict[str, str] = {}

        for s in sections_data:
            if not isinstance(s, dict) or not s.get("section_id"):
                raise ProjectArchiveError("INVALID_MANIFEST_STRUCTURE", "章节记录缺少 section_id", 400)
            sec_id_map[str(s["section_id"])] = _new_id("sec")

        for r in refs_data:
            if not isinstance(r, dict) or not r.get("pref_id"):
                raise ProjectArchiveError("INVALID_MANIFEST_STRUCTURE", "文献记录缺少 pref_id", 400)
            pref_id_map[str(r["pref_id"])] = _new_id("pref")

        for loc in locators_data:
            if not isinstance(loc, dict) or not loc.get("occ_id"):
                raise ProjectArchiveError("INVALID_MANIFEST_STRUCTURE", "Locator 记录缺少 occ_id", 400)
            occ_id_map[str(loc["occ_id"])] = _new_id("occ")

        for d in docs_data:
            if not isinstance(d, dict) or not d.get("doc_id"):
                raise ProjectArchiveError("INVALID_MANIFEST_STRUCTURE", "PDF 文档记录缺少 doc_id", 400)
            doc_id_map[str(d["doc_id"])] = _new_id("doc")

        def _rewrite_cite_markers(content: str) -> str:
            def _repl(match: re.Match[str]) -> str:
                old_p, old_o = match.group(1), match.group(2)
                new_p = pref_id_map.get(old_p, old_p)
                new_o = occ_id_map.get(old_o, old_o)
                return f"[@ref:{new_p}#{new_o}]"

            return CITE_OCC_RE.sub(_repl, content)

        # 复制并校验 PDF 到目标项目目录
        data_root = paths.data_dir.resolve()
        staging_root = staging_dir.resolve()
        project_pdf_dir = (paths.pdfs_dir / new_project_id).resolve()
        doc_rel_paths: dict[str, tuple[str, str, int]] = {}  # old_doc_id -> (pdf_rel_path, sha256, size)

        for d in docs_data:
            old_doc_id = str(d["doc_id"])
            arc_pdf = str(d.get("archive_pdf_path") or "").strip()
            if not arc_pdf:
                doc_rel_paths[old_doc_id] = ("", str(d.get("sha256") or ""), int(d.get("file_size") or 0))
                continue
            safe_arc = _validate_zip_entry_name(arc_pdf)
            src_pdf = (staging_root / safe_arc).resolve()
            try:
                src_pdf.relative_to(staging_root)
            except ValueError:
                raise ProjectArchiveError("ZIP_SLIP_DETECTED", f"PDF 引用路径越界: {arc_pdf}", 400) from None
            if not src_pdf.is_file():
                raise ProjectArchiveError(
                    code="MISSING_ARCHIVE_PDF",
                    message=f"ZIP 中缺少 manifest 引用的 PDF 文件: {arc_pdf}",
                    status_code=400,
                )
            actual_sha = _sha256_file(src_pdf)
            expected_sha = str(d.get("sha256") or "").strip().lower()
            if expected_sha and actual_sha.lower() != expected_sha:
                raise ProjectArchiveError(
                    code="ARCHIVE_PDF_HASH_MISMATCH",
                    message=f"PDF 文件 SHA-256 校验失败: {d.get('filename', arc_pdf)}",
                    status_code=400,
                )
            project_pdf_dir.mkdir(parents=True, exist_ok=True)
            new_doc_id = doc_id_map[old_doc_id]
            dst_pdf = (project_pdf_dir / f"{new_doc_id}.pdf").resolve()
            shutil.copy2(src_pdf, dst_pdf)
            written_pdf_paths.append(dst_pdf)
            rel_path = dst_pdf.relative_to(data_root).as_posix()
            doc_rel_paths[old_doc_id] = (rel_path, actual_sha, dst_pdf.stat().st_size)

        # 单事务写入 SQLite
        with db.immediate_session() as session:
            session.add(
                Project(
                    project_id=new_project_id,
                    title=str(proj_data.get("title") or "导入的项目").strip() or "导入的项目",
                    csl_style=str(proj_data.get("csl_style") or "gb7714-2025"),
                    project_revision=int(proj_data.get("project_revision") or 1),
                    created_at=float(proj_data.get("created_at") or now),
                    updated_at=now,
                )
            )
            session.flush()

            for idx, s in enumerate(sections_data):
                new_sec_id = sec_id_map[str(s["section_id"])]
                raw_content = str(s.get("content") or "")
                session.add(
                    Section(
                        section_id=new_sec_id,
                        project_id=new_project_id,
                        title=str(s.get("title") or f"章节 {idx + 1}"),
                        content=_rewrite_cite_markers(raw_content),
                        sort_order=int(s.get("sort_order", idx)),
                        version=int(s.get("version") or 1),
                        created_at=float(s.get("created_at") or now),
                        updated_at=float(s.get("updated_at") or now),
                    )
                )

            for r in refs_data:
                new_pref_id = pref_id_map[str(r["pref_id"])]
                session.add(
                    ProjectReference(
                        pref_id=new_pref_id,
                        project_id=new_project_id,
                        global_ref_id=None,
                        ref_type=str(r.get("ref_type") or "article-journal"),
                        title=str(r.get("title") or "未命名文献"),
                        authors_json=str(r.get("authors_json") or "[]"),
                        editors_json=str(r.get("editors_json") or "[]"),
                        year=int(r["year"]) if r.get("year") is not None else None,
                        edition=str(r.get("edition") or ""),
                        container_title=str(r.get("container_title") or ""),
                        volume=str(r.get("volume") or ""),
                        issue=str(r.get("issue") or ""),
                        pages=str(r.get("pages") or ""),
                        publisher=str(r.get("publisher") or ""),
                        publisher_place=str(r.get("publisher_place") or ""),
                        isbn=str(r.get("isbn") or ""),
                        doi=str(r.get("doi") or ""),
                        url=str(r.get("url") or ""),
                        language=str(r.get("language") or "zh-CN"),
                        page_offset=int(r["page_offset"]) if r.get("page_offset") is not None else None,
                        created_at=float(r.get("created_at") or now),
                        updated_at=float(r.get("updated_at") or now),
                    )
                )
            session.flush()

            for loc in locators_data:
                old_pref = str(loc.get("pref_id") or "")
                if old_pref not in pref_id_map:
                    continue
                old_sec = loc.get("section_id")
                mapped_sec = sec_id_map.get(str(old_sec)) if old_sec else None
                session.add(
                    CitationLocator(
                        occ_id=occ_id_map[str(loc["occ_id"])],
                        project_id=new_project_id,
                        pref_id=pref_id_map[old_pref],
                        section_id=mapped_sec,
                        physical_page=int(loc["physical_page"]) if loc.get("physical_page") is not None else None,
                        printed_page=str(loc["printed_page"]) if loc.get("printed_page") is not None else None,
                        is_orphaned=int(loc.get("is_orphaned") or 0),
                        created_at=float(loc.get("created_at") or now),
                        updated_at=float(loc.get("updated_at") or now),
                    )
                )

            for d in docs_data:
                old_doc_id = str(d["doc_id"])
                old_pref = str(d.get("pref_id") or "")
                if old_pref not in pref_id_map:
                    continue
                rel_path, sha_val, fsize = doc_rel_paths[old_doc_id]
                session.add(
                    ReferenceDocument(
                        doc_id=doc_id_map[old_doc_id],
                        project_id=new_project_id,
                        pref_id=pref_id_map[old_pref],
                        filename=str(d.get("filename") or "document.pdf"),
                        pdf_rel_path=rel_path,
                        file_size=fsize,
                        sha256=sha_val,
                        page_count=int(d.get("page_count") or 0),
                        chunk_count=int(d.get("chunk_count") or 0),
                        has_page_labels=int(d.get("has_page_labels") or 0),
                        parse_status=str(d.get("parse_status") or "parsed"),
                        parse_error=d.get("parse_error"),
                        created_at=float(d.get("created_at") or now),
                        updated_at=float(d.get("updated_at") or now),
                    )
                )
            session.flush()

            for p in pages_data:
                old_doc_id = str(p.get("doc_id") or "")
                old_pref = str(p.get("pref_id") or "")
                if old_doc_id not in doc_id_map or old_pref not in pref_id_map:
                    continue
                session.add(
                    ReferencePage(
                        doc_id=doc_id_map[old_doc_id],
                        project_id=new_project_id,
                        pref_id=pref_id_map[old_pref],
                        physical_page=int(p["physical_page"]),
                        extracted_printed_page=(
                            str(p["extracted_printed_page"])
                            if p.get("extracted_printed_page") is not None
                            else None
                        ),
                        extracted_source=str(p.get("extracted_source") or "none"),
                        has_manual_override=int(p.get("has_manual_override") or 0),
                        manual_printed_page=(
                            str(p["manual_printed_page"])
                            if p.get("manual_printed_page") is not None
                            else None
                        ),
                        printed_page=(
                            str(p["printed_page"]) if p.get("printed_page") is not None else None
                        ),
                        printed_page_source=str(p.get("printed_page_source") or "none"),
                        updated_at=float(p.get("updated_at") or now),
                    )
                )

            for c in chunks_data:
                old_doc_id = str(c.get("doc_id") or "")
                old_pref = str(c.get("pref_id") or "")
                if old_doc_id not in doc_id_map or old_pref not in pref_id_map:
                    continue
                new_chunk_id = _new_id("chk")
                new_doc_id = doc_id_map[old_doc_id]
                new_pref_id = pref_id_map[old_pref]
                phys = int(c["physical_page"])
                prnt = str(c["printed_page"]) if c.get("printed_page") is not None else None
                c_idx = int(c.get("chunk_index") or 0)
                raw_text = str(c.get("raw_text") or "")
                seg_text = str(c.get("segmented_text") or "")

                session.add(
                    PdfChunk(
                        chunk_id=new_chunk_id,
                        doc_id=new_doc_id,
                        project_id=new_project_id,
                        pref_id=new_pref_id,
                        physical_page=phys,
                        printed_page=prnt,
                        chunk_index=c_idx,
                        raw_text=raw_text,
                        segmented_text=seg_text,
                        created_at=float(c.get("created_at") or now),
                    )
                )
                session.execute(
                    text(
                        """
                        INSERT INTO pdf_chunks_fts (
                            chunk_id, project_id, doc_id, pref_id,
                            physical_page, printed_page, chunk_index,
                            raw_text, segmented_text
                        ) VALUES (
                            :chunk_id, :project_id, :doc_id, :pref_id,
                            :physical_page, :printed_page, :chunk_index,
                            :raw_text, :segmented_text
                        );
                        """
                    ),
                    {
                        "chunk_id": new_chunk_id,
                        "project_id": new_project_id,
                        "doc_id": new_doc_id,
                        "pref_id": new_pref_id,
                        "physical_page": phys,
                        "printed_page": prnt,
                        "chunk_index": c_idx,
                        "raw_text": raw_text,
                        "segmented_text": seg_text,
                    },
                )

        return {
            "project_id": new_project_id,
            "section_count": len(sections_data),
            "reference_count": len(refs_data),
            "locator_count": len(locators_data),
            "pdf_count": sum(1 for v in doc_rel_paths.values() if v[0]),
            "pref_id_map": pref_id_map,
            "occ_id_map": occ_id_map,
        }
    except Exception:
        # 干净回滚：清理本次新写入的所有目标 PDF 文件与新建项目 PDF 目录
        for p in written_pdf_paths:
            with contextlib.suppress(OSError):
                if p.exists():
                    p.unlink()
        if project_pdf_dir is not None and project_pdf_dir.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(project_pdf_dir, ignore_errors=True)
        raise
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(staging_dir, ignore_errors=True)
