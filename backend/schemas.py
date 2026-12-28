"""Pydantic 数据契约模型（Milestone 1 REST API）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

CslStyleId = Literal["gb7714-2025", "apa-7th"]


class AuthorItem(BaseModel):
    family: str = ""
    given: str = ""
    literal: str = ""
    # 允许用户手动覆写多音字姓氏排序键（如单 Shan、仇 Chou、解 Xie）
    pinyin_family: str = ""
    pinyin_given: str = ""


class LocatorUpsertItem(BaseModel):
    occ_id: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    pref_id: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    physical_page: Optional[int] = Field(default=None, ge=1)
    printed_page: Optional[str] = Field(default=None, max_length=64)


class LocatorOut(BaseModel):
    occ_id: str
    project_id: str
    pref_id: str
    section_id: Optional[str] = None
    physical_page: Optional[int] = None
    printed_page: Optional[str] = None
    is_orphaned: bool = False
    updated_at: float


class ReferenceCreateOrUpdate(BaseModel):
    ref_type: str = "article-journal"
    title: str = Field(..., min_length=1)
    authors: list[AuthorItem] = Field(default_factory=list)
    editors: list[AuthorItem] = Field(default_factory=list)
    year: Optional[int] = Field(default=None, ge=1000, le=9999)
    edition: str = ""
    container_title: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    publisher: str = ""
    publisher_place: str = ""
    isbn: str = ""
    doi: str = ""
    url: str = ""
    language: Literal["zh-CN", "en-US"] = "zh-CN"
    page_offset: Optional[int] = None


class ReferencePdfSummaryOut(BaseModel):
    doc_id: str
    filename: str
    file_size: int
    page_count: int
    chunk_count: int
    has_page_labels: bool = False
    parse_status: str = "parsed"
    parse_error: Optional[str] = None
    updated_at: float


class ReferenceOut(BaseModel):
    pref_id: str
    project_id: str
    global_ref_id: Optional[str] = None
    ref_type: str
    title: str
    authors: list[AuthorItem]
    editors: list[AuthorItem] = Field(default_factory=list)
    year: Optional[int] = None
    edition: str = ""
    container_title: str
    volume: str
    issue: str
    pages: str
    publisher: str
    publisher_place: str
    isbn: str = ""
    doi: str
    url: str
    language: str
    page_offset: Optional[int] = None
    pdf_doc: Optional[ReferencePdfSummaryOut] = None
    updated_at: float


class ReferencePageOut(BaseModel):
    physical_page: int
    extracted_printed_page: Optional[str] = None
    extracted_source: str = "none"
    has_manual_override: bool = False
    manual_printed_page: Optional[str] = None
    printed_page: Optional[str] = None
    printed_page_source: str = "none"


class ReferencePagesDetailOut(BaseModel):
    pref_id: str
    project_id: str
    page_offset: Optional[int] = None
    pdf_doc: Optional[ReferencePdfSummaryOut] = None
    pages: list[ReferencePageOut] = Field(default_factory=list)


class PageOverrideItem(BaseModel):
    physical_page: int = Field(..., ge=1)
    mode: Literal["set", "reset"] = "set"
    printed_page: Optional[str] = Field(default=None, max_length=64)


class PageMappingPatchRequest(BaseModel):
    update_page_offset: bool = False
    page_offset: Optional[int] = Field(default=None, ge=-10000, le=100000)
    page_overrides: list[PageOverrideItem] = Field(default_factory=list)


class HighlightSegmentOut(BaseModel):
    text: str
    highlighted: bool = False


HitTierId = Literal["STRONG", "WEAK"]
RetrievalTierId = Literal["NONE", "WEAK", "STRONG"]


class SearchHitOut(BaseModel):
    chunk_id: str
    doc_id: str
    pref_id: str
    ref_title: str
    ref_year: Optional[int] = None
    physical_page: int
    printed_page: Optional[str] = None
    chunk_index: int
    score: float
    orig_coverage: float = 0.0
    hit_tier: HitTierId = "WEAK"
    orig_rank: Optional[int] = None
    exp_rank: Optional[int] = None
    is_strict_anchor: bool = False
    raw_text: str
    highlight_snippet: str
    highlight_segments: list[HighlightSegmentOut] = Field(default_factory=list)


SearchModeId = Literal["basic", "expanded"]
ExpanderProviderId = Literal["local_academic", "byok", "custom_http"]


class ProjectSearchRequest(BaseModel):
    query: str = Field(..., max_length=512)
    top_k: int = Field(default=10, ge=1, le=50)
    pref_id: Optional[str] = None
    enable_query_expansion: bool = False
    expander_provider: ExpanderProviderId = "local_academic"
    timeout_ms: float = Field(default=2000.0, ge=50.0, le=5000.0)
    language: Optional[str] = Field(default=None, max_length=32)
    prompt_version_override: Optional[str] = Field(default=None, max_length=64)
    expansion_config_version_override: Optional[str] = Field(default=None, max_length=64)


class ProjectSearchResponse(BaseModel):
    project_id: str
    query: str
    retrieval_tier: RetrievalTierId = "NONE"
    matched_doc_count: int = 0
    top5_max_orig_coverage: float = 0.0
    search_mode: SearchModeId
    fallback_reason: Optional[str] = None
    degraded: bool = False
    degrade_reason: Optional[str] = None
    fusion_mode: str = "fts5_bm25_only"
    max_orig_coverage: float = 0.0
    expanded_terms: list[str] = Field(default_factory=list)
    cache_hit: bool = False
    cache_key_fingerprint: Optional[str] = None
    cache_key_components: Optional[dict[str, str]] = None
    local_retrieval_ms: float = 0.0
    expansion_ms: float = 0.0
    total_ms: float = 0.0
    hits: list[SearchHitOut] = Field(default_factory=list)


class ByokConfigUpdateRequest(BaseModel):
    base_url: str = Field(..., min_length=1, max_length=512)
    model: str = Field(..., min_length=1, max_length=128)
    api_key: Optional[str] = Field(default=None, max_length=512)
    clear_api_key: bool = False
    require_reconfirm_on_url_change: bool = False


class ByokConfigStatusOut(BaseModel):
    configured: bool
    base_url: str = ""
    model: str = ""
    has_api_key: bool = False
    is_loopback: Optional[bool] = None
    trust_env: Optional[bool] = None
    follow_redirects: bool = False
    storage_backend: str = ""
    updated_at: Optional[float] = None
    api_key_cleared_on_url_change: bool = False
    api_key_decrypt_failed: bool = False
    api_key_needs_reentry: bool = False
    api_key_status_message: Optional[str] = None


class ByokConnectivityTestRequest(BaseModel):
    base_url: Optional[str] = Field(default=None, max_length=512)
    model: Optional[str] = Field(default=None, max_length=128)
    api_key: Optional[str] = Field(default=None, max_length=512)
    timeout_ms: float = Field(default=4000.0, ge=100.0, le=10000.0)


class ByokConnectivityTestResponse(BaseModel):
    ok: bool
    base_url: str
    model: str
    is_loopback: bool
    trust_env: bool
    follow_redirects: bool = False
    used_saved_key: bool = False
    latency_ms: float
    reply_preview: str = ""


class CustomHttpExpanderConfigRequest(BaseModel):
    endpoint_url: str = Field(default="", max_length=512)
    model: str = Field(default="lightweight-expander", max_length=128)
    api_key: Optional[str] = Field(default=None, max_length=512)
    timeout_ms: float = Field(default=2000.0, ge=50.0, le=5000.0)


class ExpanderConfigStatusOut(BaseModel):
    custom_http_configured: bool
    endpoint_url: str = ""
    model: str = ""
    has_api_key_in_memory: bool = False
    default_timeout_ms: float = 2000.0
    cache_size: int = 0
    prompt_version: str = "v1.0-m3a"
    expansion_config_version: str = "v1.0-m3a-t5-c48-w6"


class SectionCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    content: str = ""


class SectionUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=256)
    content: str
    expected_version: Optional[int] = Field(default=None, ge=1)
    locators_upsert: list[LocatorUpsertItem] = Field(default_factory=list)


class SectionReorderRequest(BaseModel):
    section_ids: list[str] = Field(..., min_length=1)


class SectionOut(BaseModel):
    section_id: str
    project_id: str
    title: str
    content: str
    sort_order: int
    version: int
    updated_at: float


class ProjectCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    csl_style: CslStyleId = "gb7714-2025"
    seed_demo: bool = False


class ProjectPatchRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=256)
    csl_style: Optional[CslStyleId] = None


class ProjectSummaryOut(BaseModel):
    project_id: str
    title: str
    csl_style: str
    project_revision: int
    created_at: float
    updated_at: float


AiTaskStatusId = Literal["running", "completed", "failed", "cancelled"]
AiWriteModeId = Literal["replace_selection", "append_draft"]


class AiAnchorPayload(BaseModel):
    selected_text: str = ""
    prefix_context: str = ""
    suffix_context: str = ""
    at_start: bool = False
    at_end: bool = False


class AiEvidenceOut(BaseModel):
    ev_id: str
    chunk_id: str
    pref_id: str
    ref_title: str
    ref_year: Optional[int] = None
    physical_page: int
    printed_page: Optional[str] = None
    hit_tier: HitTierId = "WEAK"
    orig_coverage: float = 0.0
    quote_snippet: str = ""


class AiGenerateRequest(BaseModel):
    request_id: str = Field(..., min_length=4, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    section_id: str = Field(..., min_length=1, max_length=64)
    mode: AiWriteModeId = "replace_selection"
    base_version: int = Field(..., ge=1)
    anchor: AiAnchorPayload
    prompt: str = Field(..., min_length=1, max_length=4000)
    use_local_evidence: bool = True
    retrieval_query: Optional[str] = Field(default=None, max_length=512)
    pref_id: Optional[str] = Field(default=None, max_length=64)
    top_k_evidences: int = Field(default=8, ge=1, le=24)
    multi_section_outline: list[str] = Field(default_factory=list, max_length=8)
    enable_query_expansion: bool = False
    expander_provider: ExpanderProviderId = "byok"
    timeout_ms: float = Field(default=30000.0, ge=200.0, le=120000.0)


class AiTaskSnapshotOut(BaseModel):
    task_id: str
    project_id: str
    section_id: str
    request_id: str
    mode: AiWriteModeId = "replace_selection"
    base_version: int
    anchor: AiAnchorPayload
    prompt: str
    retrieval_query: str = ""
    retrieval_tier: RetrievalTierId = "NONE"
    status: AiTaskStatusId
    terminal_reason: Optional[str] = None
    error_detail: Optional[str] = None
    seq: int = 0
    draft_text: str = ""
    draft_text_sha256: str = ""
    insufficient_evidence: bool = False
    missing_evidence_guidance: Optional[str] = None
    max_overlap_ratio: float = 0.0
    max_contiguous_chars: int = 0
    overlap_warning: Optional[str] = None
    evidences: list[AiEvidenceOut] = Field(default_factory=list)
    adopted: bool = False
    dismissed: bool = False
    adopted_version: Optional[int] = None
    adopted_project_revision: Optional[int] = None
    reattached: bool = False
    subscribers_count: int = 0
    in_memory: bool = False
    created_at: float
    updated_at: float


class AiAdoptRequest(BaseModel):
    allow_cancelled_or_truncated: bool = False
    force_ignore_missing_refs: bool = False
    strict_version: bool = False


class PromotedEvidenceOut(BaseModel):
    ev_id: str
    occ_id: str
    pref_id: str
    physical_page: int
    printed_page: Optional[str] = None


class AiAdoptResponse(BaseModel):
    ok: bool = True
    task_id: str
    project_id: str
    section_id: str
    base_version: int
    previous_version: int
    new_version: int
    project_revision: int
    rebased: bool = False
    promoted_evidences: list[PromotedEvidenceOut] = Field(default_factory=list)
    section: SectionOut
    locators: list[LocatorOut] = Field(default_factory=list)


class ProjectDetailOut(ProjectSummaryOut):
    sections: list[SectionOut]
    references: list[ReferenceOut]
    locators: list[LocatorOut]
    active_ai_draft: Optional[AiTaskSnapshotOut] = None


class RenderedRunInput(BaseModel):
    text: str
    superscript: bool = False


class BibliographyEntryInput(BaseModel):
    pref_id: Optional[str] = None
    text: str
    lang: str = "zh-CN"


class DocxExportRequest(BaseModel):
    expected_project_revision: int = Field(..., ge=1)
    csl_style: CslStyleId = "gb7714-2025"
    # 可选：仅导出指定章节 ID 列表；留空则导出当前项目全部章节
    section_ids: Optional[list[str]] = None
    # key 为引用簇内 occ_id 以 "+" 连接（单条引用即 occ_id 本身，连续紧邻多条为 "occ1+occ2"）
    citation_clusters: dict[str, list[RenderedRunInput]] = Field(default_factory=dict)
    bibliography: list[BibliographyEntryInput] = Field(default_factory=list)
