"""
CitePeg · 引锚 v1.0.0 核心 ORM 表结构（Milestone 1 一次性设计到位）：
- schema_meta: 显式 Schema 版本控制
- global_references: 全局文献库主表（跨项目复用预留）
- projects: 项目主表（含单一单调递增 project_revision 防导出过期）
- sections: 章节表（含章节级乐观锁 version 与 sort_order）
- references: 项目级文献引用表（pref_id 主键，含 page_offset 全局偏移预留）
- citation_locators: 引用定位器表（严格区分 physical_page 物理跳转页码与 printed_page 引文印刷页码，支持 Lazy GC）
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database import Base


class SchemaMeta(Base):
    __tablename__ = "schema_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class GlobalReference(Base):
    __tablename__ = "global_references"

    global_ref_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ref_type: Mapped[str] = mapped_column(String(64), nullable=False, default="article-journal")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    authors_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    editors_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    edition: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    container_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    volume: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    issue: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pages: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    publisher: Mapped[str] = mapped_column(Text, nullable=False, default="")
    publisher_place: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    isbn: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    doi: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="zh-CN")
    pdf_rel_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    page_offset: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class Project(Base):
    __tablename__ = "projects"

    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    csl_style: Mapped[str] = mapped_column(String(64), nullable=False, default="gb7714-2025")
    project_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    sections: Mapped[list["Section"]] = relationship(
        "Section", back_populates="project", cascade="all, delete-orphan"
    )
    references: Mapped[list["ProjectReference"]] = relationship(
        "ProjectReference", back_populates="project", cascade="all, delete-orphan"
    )
    locators: Mapped[list["CitationLocator"]] = relationship(
        "CitationLocator", back_populates="project", cascade="all, delete-orphan"
    )


class Section(Base):
    __tablename__ = "sections"
    __table_args__ = (Index("ix_sections_project_sort", "project_id", "sort_order"),)

    section_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    project: Mapped["Project"] = relationship("Project", back_populates="sections")


class ProjectReference(Base):
    __tablename__ = "references"
    __table_args__ = (Index("ix_references_project", "project_id"),)

    pref_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    global_ref_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("global_references.global_ref_id", ondelete="SET NULL"), nullable=True
    )
    ref_type: Mapped[str] = mapped_column(String(64), nullable=False, default="article-journal")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    authors_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    editors_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    edition: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    container_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    volume: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    issue: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pages: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    publisher: Mapped[str] = mapped_column(Text, nullable=False, default="")
    publisher_place: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    isbn: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    doi: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="zh-CN")
    page_offset: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    project: Mapped["Project"] = relationship("Project", back_populates="references")
    pdf_document: Mapped[Optional["ReferenceDocument"]] = relationship(
        "ReferenceDocument",
        back_populates="reference",
        uselist=False,
        cascade="all, delete-orphan",
    )


class ReferenceDocument(Base):
    """文献关联的本地 PDF 解析元数据主表（一对一绑定 ProjectReference）。"""

    __tablename__ = "reference_documents"
    __table_args__ = (
        Index("ix_ref_docs_project", "project_id"),
        UniqueConstraint("pref_id", name="uq_ref_docs_pref"),
    )

    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    pref_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("references.pref_id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    has_page_labels: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    parse_status: Mapped[str] = mapped_column(String(32), nullable=False, default="parsed")
    parse_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    reference: Mapped["ProjectReference"] = relationship("ProjectReference", back_populates="pdf_document")
    pages: Mapped[list["ReferencePage"]] = relationship(
        "ReferencePage", back_populates="document", cascade="all, delete-orphan"
    )
    chunks: Mapped[list["PdfChunk"]] = relationship(
        "PdfChunk", back_populates="document", cascade="all, delete-orphan"
    )


class ReferencePage(Base):
    """
    每页物理页码（physical_page）与印刷页码（printed_page）解耦映射表：
    - extracted_printed_page: 解析阶段从 Page Labels 或页眉页脚提取的候选印刷页码（无则为 None）
    - manual_printed_page / has_manual_override: 用户单页手动覆写值
    - printed_page: 当前生效的印刷页码（未提取到且未配置偏移/覆写时严格为 None，绝不静默混入 physical_page）
    """

    __tablename__ = "reference_pages"
    __table_args__ = (
        Index("ix_ref_pages_project", "project_id"),
        Index("ix_ref_pages_pref", "pref_id"),
        UniqueConstraint("doc_id", "physical_page", name="uq_ref_pages_doc_phys"),
    )

    page_row_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("reference_documents.doc_id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    pref_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("references.pref_id", ondelete="CASCADE"), nullable=False
    )
    physical_page: Mapped[int] = mapped_column(Integer, nullable=False)
    extracted_printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    extracted_source: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    has_manual_override: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    manual_printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    printed_page_source: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    document: Mapped["ReferenceDocument"] = relationship("ReferenceDocument", back_populates="pages")


class PdfChunk(Base):
    """页内边界切块元数据表（与 pdf_chunks_fts 虚表同步维护，供项目级 IDF 统计与双页码溯源）。"""

    __tablename__ = "pdf_chunks"
    __table_args__ = (
        Index("ix_pdf_chunks_project", "project_id"),
        Index("ix_pdf_chunks_doc_page", "doc_id", "physical_page"),
        Index("ix_pdf_chunks_pref", "pref_id"),
    )

    chunk_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("reference_documents.doc_id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    pref_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("references.pref_id", ondelete="CASCADE"), nullable=False
    )
    physical_page: Mapped[int] = mapped_column(Integer, nullable=False)
    printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    segmented_text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    document: Mapped["ReferenceDocument"] = relationship("ReferenceDocument", back_populates="chunks")


class CitationLocator(Base):
    """
    引用定位器表：
    - physical_page: PDF 1-based 物理页码（专供阅读器跳转与切片溯源）
    - printed_page: 文献实际印刷页码文本（专供 CSL 引文渲染与 DOCX 导出）
    绝不静默将 physical_page 当作 printed_page 写入。
    """

    __tablename__ = "citation_locators"
    __table_args__ = (
        Index("ix_locators_project", "project_id"),
        Index("ix_locators_pref", "pref_id"),
    )

    occ_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    pref_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("references.pref_id", ondelete="CASCADE"), nullable=False
    )
    section_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("sections.section_id", ondelete="SET NULL"), nullable=True
    )
    physical_page: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    is_orphaned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    project: Mapped["Project"] = relationship("Project", back_populates="locators")


class AiWritingTask(Base):
    """
    M3-B AI 流式写作后台托管任务与独立 Draft Buffer 持久化表：
    - 严格隔离于 sections 正文表，流式生成、合写节流落盘、取消、失败均绝不递增 project_revision；
    - 支持 request_id 唯一幂等防重与 running -> completed / failed / cancelled 不可逆终态机；
    - 未采纳的草稿持久化于此表，软件重启后重开项目可直接无损恢复显示。
    """

    __tablename__ = "ai_writing_tasks"
    __table_args__ = (
        Index("ix_ai_tasks_project_created", "project_id", "created_at"),
        Index("ix_ai_tasks_section", "section_id"),
        UniqueConstraint("request_id", name="uq_ai_tasks_request_id"),
    )

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    section_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sections.section_id", ondelete="CASCADE"), nullable=False
    )
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="replace_selection")
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    anchor_json: Mapped[str] = mapped_column(Text, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    retrieval_query: Mapped[str] = mapped_column(Text, nullable=False, default="")
    retrieval_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    terminal_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    draft_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    insufficient_evidence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_evidence_guidance: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    adopted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dismissed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    adopted_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    adopted_project_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    evidences: Mapped[list["AiTaskEvidence"]] = relationship(
        "AiTaskEvidence",
        back_populates="task",
        cascade="all, delete-orphan",
    )


class AiTaskEvidence(Base):
    """
    M3-B AI 写作任务候选证据快照表（绑定 [@ev:E001] 临时标记）：
    - 同时保存 STRONG 与 WEAK 检索候选及双页码（physical_page / printed_page）；
    - 印刷页未确认时 printed_page 严格为 None，采纳转正时绝不污染引文。
    """

    __tablename__ = "ai_task_evidences"
    __table_args__ = (Index("ix_ai_task_evidences_task", "task_id"),)

    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ai_writing_tasks.task_id", ondelete="CASCADE"), primary_key=True
    )
    ev_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ref_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ref_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    physical_page: Mapped[int] = mapped_column(Integer, nullable=False)
    printed_page: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    hit_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="WEAK")
    orig_coverage: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    quote_snippet: Mapped[str] = mapped_column(Text, nullable=False, default="")

    task: Mapped["AiWritingTask"] = relationship("AiWritingTask", back_populates="evidences")
