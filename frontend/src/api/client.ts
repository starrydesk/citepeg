import type {
  CitationLocatorItem,
  CitationStyleId,
  ProjectReferenceItem,
  ReferencePdfDocSummary,
  RenderedBibliographyItem,
  RenderedRun,
} from '../citation'

export interface SectionDto {
  section_id: string
  project_id: string
  title: string
  content: string
  sort_order: number
  version: number
  updated_at: number
}

export interface ProjectSummaryDto {
  project_id: string
  title: string
  csl_style: CitationStyleId
  project_revision: number
  created_at: number
  updated_at: number
}

export interface ProjectDetailDto extends ProjectSummaryDto {
  sections: SectionDto[]
  references: ProjectReferenceItem[]
  locators: CitationLocatorItem[]
  active_ai_draft?: AiTaskSnapshotDto | null
}

export interface ExportIssueItem {
  level: 'error' | 'warning' | 'info'
  section: string
  element: string
  line: number
  action: string
  detail: string
}

export interface ExportReportDto {
  project_title: string
  project_revision: number
  csl_style: string
  summary: {
    total_issues: number
    counts_by_level: Record<string, number>
    warnings_by_element: Record<string, number>
    citations_rendered_count: number
    citations_rendered: string[]
    bibliography_count: number
    latex_items: number
  }
  items: ExportIssueItem[]
  notes: Array<Record<string, unknown>>
}

export interface DocxExportResponseDto {
  export_id: string
  project_id: string
  project_revision: number
  docx_path: string
  report_path: string
  download_url: string
  export_report: ExportReportDto
}

export interface ReferencePageItemDto {
  physical_page: number
  extracted_printed_page: string | null
  extracted_source: 'page_label' | 'edge_candidate' | 'none' | string
  has_manual_override: boolean
  manual_printed_page: string | null
  printed_page: string | null
  printed_page_source: 'manual' | 'offset' | 'page_label' | 'edge_candidate' | 'none' | string
}

export interface ReferencePagesDetailDto {
  pref_id: string
  project_id: string
  page_offset: number | null
  pdf_doc: ReferencePdfDocSummary | null
  pages: ReferencePageItemDto[]
}

export interface PdfUploadOrMappingResponseDto {
  reference: ProjectReferenceItem
  pages_detail: ReferencePagesDetailDto
  project_revision: number
}

export interface HighlightSegmentDto {
  text: string
  highlighted: boolean
}

export type HitTierDto = 'STRONG' | 'WEAK'
export type RetrievalTierDto = 'NONE' | 'WEAK' | 'STRONG'

export interface SearchHitDto {
  chunk_id: string
  doc_id: string
  pref_id: string
  ref_title: string
  ref_year: number | null
  physical_page: number
  printed_page: string | null
  chunk_index: number
  score: number
  orig_coverage: number
  hit_tier: HitTierDto
  orig_rank: number | null
  exp_rank: number | null
  is_strict_anchor: boolean
  raw_text: string
  highlight_snippet: string
  highlight_segments: HighlightSegmentDto[]
}

export type SearchModeDto = 'basic' | 'expanded'
export type ExpanderProviderDto = 'local_academic' | 'byok' | 'custom_http'

export interface ProjectSearchResponseDto {
  project_id: string
  query: string
  retrieval_tier: RetrievalTierDto
  matched_doc_count: number
  top5_max_orig_coverage: number
  search_mode: SearchModeDto
  fallback_reason: string | null
  degraded: boolean
  degrade_reason: string | null
  fusion_mode: string
  max_orig_coverage: number
  expanded_terms: string[]
  cache_hit: boolean
  cache_key_fingerprint?: string | null
  cache_key_components?: Record<string, string> | null
  local_retrieval_ms: number
  expansion_ms: number
  total_ms: number
  hits: SearchHitDto[]
}

export type AiTaskStatusDto = 'running' | 'completed' | 'failed' | 'cancelled'
export type AiWriteModeDto = 'replace_selection' | 'append_draft'

export interface AiAnchorPayloadDto {
  selected_text: string
  prefix_context: string
  suffix_context: string
  at_start: boolean
  at_end: boolean
}

export interface AiEvidenceDto {
  ev_id: string
  chunk_id: string
  pref_id: string
  ref_title: string
  ref_year: number | null
  physical_page: number
  printed_page: string | null
  hit_tier: HitTierDto
  orig_coverage: number
  quote_snippet: string
}

export interface AiTaskSnapshotDto {
  task_id: string
  project_id: string
  section_id: string
  request_id: string
  mode: AiWriteModeDto
  base_version: number
  anchor?: AiAnchorPayloadDto
  prompt?: string
  retrieval_query: string
  retrieval_tier: RetrievalTierDto
  status: AiTaskStatusDto
  terminal_reason: string | null
  error_detail: string | null
  seq: number
  draft_text: string
  draft_text_sha256?: string
  insufficient_evidence: boolean
  missing_evidence_guidance: string | null
  max_overlap_ratio?: number
  max_contiguous_chars?: number
  overlap_warning?: string | null
  evidences: AiEvidenceDto[]
  adopted?: boolean
  dismissed?: boolean
  adopted_version?: number | null
  adopted_project_revision?: number | null
  reattached?: boolean
}

export interface AiGenerateRequestDto {
  request_id: string
  section_id: string
  mode?: AiWriteModeDto
  base_version: number
  anchor: AiAnchorPayloadDto
  prompt: string
  use_local_evidence?: boolean
  retrieval_query?: string | null
  pref_id?: string | null
  top_k_evidences?: number
  multi_section_outline?: string[]
  enable_query_expansion?: boolean
  expander_provider?: ExpanderProviderDto
  timeout_ms?: number
}

export interface PromotedEvidenceDto {
  ev_id: string
  occ_id: string
  pref_id: string
  physical_page: number
  printed_page: string | null
}

export interface AiAdoptResponseDto {
  ok: boolean
  task_id: string
  project_id: string
  section_id: string
  base_version: number
  previous_version: number
  new_version: number
  project_revision: number
  rebased: boolean
  promoted_evidences: PromotedEvidenceDto[]
  section: SectionDto
  locators: CitationLocatorItem[]
}

export interface AiStreamCallbacks {
  onSnapshot?: (snap: AiTaskSnapshotDto) => void
  onDelta?: (delta: { seq: number; text: string; fullDraftText: string }) => void
  onDone?: (done: {
    task_id: string
    request_id: string
    status: AiTaskStatusDto
    terminal_reason: string | null
    error_detail: string | null
    seq: number
    draft_text: string
    insufficient_evidence: boolean
    missing_evidence_guidance: string | null
  }) => void
}

export interface ByokConfigStatusDto {
  configured: boolean
  base_url: string
  model: string
  has_api_key: boolean
  is_loopback: boolean | null
  trust_env: boolean | null
  follow_redirects: boolean
  storage_backend: string
  updated_at: number | null
  api_key_cleared_on_url_change: boolean
  api_key_decrypt_failed?: boolean
  api_key_needs_reentry?: boolean
  api_key_status_message?: string | null
}

export interface ByokConnectivityTestResultDto {
  ok: boolean
  base_url: string
  model: string
  is_loopback: boolean
  trust_env: boolean
  follow_redirects: boolean
  used_saved_key: boolean
  latency_ms: number
  reply_preview: string
}

export class ApiError extends Error {
  status: number
  code: string
  detail: Record<string, unknown>

  constructor(status: number, code: string, message: string, detail: Record<string, unknown> = {}) {
    super(message)
    this.status = status
    this.code = code
    this.detail = detail
  }
}

function getRuntimeConfig() {
  const rt = window.__PAPERPILOT_RUNTIME__ ?? {}
  return {
    apiBase: rt.apiBase ?? '',
    sessionToken: rt.sessionToken ?? '',
  }
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const { apiBase, sessionToken } = getRuntimeConfig()
  const headers = new Headers(init.headers ?? {})
  if (sessionToken) {
    headers.set('X-Session-Token', sessionToken)
  }
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const res = await fetch(`${apiBase}${path}`, {
    ...init,
    headers,
  })

  if (!res.ok) {
    let payload: Record<string, unknown> = {}
    try {
      payload = (await res.json()) as Record<string, unknown>
    } catch {
      // ignore non-json body
    }
    const detailObj =
      typeof payload.detail === 'object' && payload.detail !== null
        ? (payload.detail as Record<string, unknown>)
        : { message: String(payload.detail ?? res.statusText) }
    const code = String(detailObj.code ?? `HTTP_${res.status}`)
    const msg = String(detailObj.message ?? `请求失败 (${res.status})`)
    throw new ApiError(res.status, code, msg, detailObj)
  }

  return (await res.json()) as T
}

/**
 * 原生 fetch + ReadableStream + TextDecoder({ stream: true }) 增量流式解析器（严禁使用 EventSource）：
 * - 保障多字节 UTF-8（中文/生僻字/数学符号/Emoji）跨 TCP chunk 边界零乱码；
 * - 首帧消费 `event: snapshot` 全量覆盖本地 Draft Buffer，后续仅接收 `seq > lastSeq` 的增量 delta，零客户端 offset。
 */
async function consumeAiFetchStream(
  path: string,
  init: RequestInit,
  callbacks: AiStreamCallbacks,
): Promise<{ taskId: string; reattached: boolean }> {
  const { apiBase, sessionToken } = getRuntimeConfig()
  const headers = new Headers(init.headers ?? {})
  if (sessionToken) {
    headers.set('X-Session-Token', sessionToken)
  }
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const res = await fetch(`${apiBase}${path}`, {
    ...init,
    headers,
  })

  if (!res.ok) {
    let payload: Record<string, unknown> = {}
    try {
      payload = (await res.json()) as Record<string, unknown>
    } catch {
      // ignore
    }
    const detailObj =
      typeof payload.detail === 'object' && payload.detail !== null
        ? (payload.detail as Record<string, unknown>)
        : { message: String(payload.detail ?? res.statusText) }
    const code = String(detailObj.code ?? `HTTP_${res.status}`)
    const msg = String(detailObj.message ?? `流式请求失败 (${res.status})`)
    throw new ApiError(res.status, code, msg, detailObj)
  }

  const taskId = res.headers.get('X-Task-Id') ?? ''
  const reattached = res.headers.get('X-Idempotent-Reattached') === 'true'

  if (!res.body) {
    return { taskId, reattached }
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let draftText = ''
  let lastSeq = 0

  const handleFrame = (rawFrame: string) => {
    if (!rawFrame.trim()) return
    let eventName = 'message'
    const dataLines: string[] = []
    for (const line of rawFrame.split(/\r?\n/)) {
      if (line.startsWith('event:')) {
        eventName = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart())
      }
    }
    if (dataLines.length === 0) return
    const parsed = JSON.parse(dataLines.join('\n'))

    if (eventName === 'snapshot') {
      const snap = parsed as AiTaskSnapshotDto
      draftText = snap.draft_text ?? ''
      lastSeq = snap.seq ?? 0
      callbacks.onSnapshot?.(snap)
    } else if (eventName === 'delta') {
      const dSeq = Number(parsed.seq ?? 0)
      const dText = String(parsed.text ?? '')
      if (dSeq > lastSeq) {
        draftText += dText
        lastSeq = dSeq
        callbacks.onDelta?.({ seq: dSeq, text: dText, fullDraftText: draftText })
      }
    } else if (eventName === 'done') {
      if (typeof parsed.draft_text === 'string') {
        draftText = parsed.draft_text
      }
      callbacks.onDone?.({
        task_id: String(parsed.task_id ?? taskId),
        request_id: String(parsed.request_id ?? ''),
        status: parsed.status as AiTaskStatusDto,
        terminal_reason: parsed.terminal_reason ?? null,
        error_detail: parsed.error_detail ?? null,
        seq: Number(parsed.seq ?? lastSeq),
        draft_text: draftText,
        insufficient_evidence: Boolean(parsed.insufficient_evidence),
        missing_evidence_guidance: parsed.missing_evidence_guidance ?? null,
      })
    }
  }

  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) {
        buffer += decoder.decode()
        break
      }
      buffer += decoder.decode(value, { stream: true })
      let sepIdx: number
      while ((sepIdx = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, sepIdx)
        buffer = buffer.slice(sepIdx + 2)
        handleFrame(frame)
      }
    }
    if (buffer.trim()) {
      handleFrame(buffer)
    }
  } finally {
    try {
      await reader.cancel()
    } catch {
      // ignore cancel errors after abort
    }
  }

  return { taskId, reattached }
}

export const apiClient = {
  listProjects: () => apiFetch<ProjectSummaryDto[]>('/api/projects'),

  createProject: (body: { title: string; csl_style: CitationStyleId; seed_demo: boolean }) =>
    apiFetch<ProjectDetailDto>('/api/projects', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  getProject: (projectId: string) => apiFetch<ProjectDetailDto>(`/api/projects/${projectId}`),

  patchProject: (
    projectId: string,
    body: { title?: string; csl_style?: CitationStyleId },
  ) =>
    apiFetch<ProjectDetailDto>(`/api/projects/${projectId}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),

  createSection: (projectId: string, body: { title: string; content: string }) =>
    apiFetch<SectionDto>(`/api/projects/${projectId}/sections`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  updateSection: (
    projectId: string,
    sectionId: string,
    body: {
      title?: string
      content: string
      expected_version?: number
      locators_upsert?: Array<{
        occ_id: string
        pref_id: string
        physical_page?: number | null
        printed_page?: string | null
      }>
    },
  ) =>
    apiFetch<{
      section: SectionDto
      project_revision: number
      locators: CitationLocatorItem[]
    }>(`/api/projects/${projectId}/sections/${sectionId}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  reorderSections: (projectId: string, sectionIds: string[]) =>
    apiFetch<{ project_revision: number }>(`/api/projects/${projectId}/sections/reorder`, {
      method: 'POST',
      body: JSON.stringify({ section_ids: sectionIds }),
    }),

  createReference: (
    projectId: string,
    body: Omit<ProjectReferenceItem, 'pref_id' | 'pdf_doc'>,
  ) =>
    apiFetch<{ reference: ProjectReferenceItem; project_revision: number }>(
      `/api/projects/${projectId}/references`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    ),

  updateReference: (
    projectId: string,
    prefId: string,
    body: Omit<ProjectReferenceItem, 'pref_id' | 'pdf_doc'>,
  ) =>
    apiFetch<{ reference: ProjectReferenceItem; project_revision: number }>(
      `/api/projects/${projectId}/references/${prefId}`,
      {
        method: 'PUT',
        body: JSON.stringify(body),
      },
    ),

  uploadReferencePdf: (projectId: string, prefId: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return apiFetch<PdfUploadOrMappingResponseDto>(
      `/api/projects/${projectId}/references/${prefId}/pdf`,
      {
        method: 'POST',
        body: form,
      },
    )
  },

  importPdfAsReference: (projectId: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return apiFetch<PdfUploadOrMappingResponseDto>(
      `/api/projects/${projectId}/references/import-pdf`,
      {
        method: 'POST',
        body: form,
      },
    )
  },

  getReferencePages: (projectId: string, prefId: string) =>
    apiFetch<ReferencePagesDetailDto>(
      `/api/projects/${projectId}/references/${prefId}/pages`,
    ),

  patchReferencePageMapping: (
    projectId: string,
    prefId: string,
    body: {
      update_page_offset?: boolean
      page_offset?: number | null
      page_overrides?: Array<{
        physical_page: number
        mode: 'set' | 'reset'
        printed_page?: string | null
      }>
    },
  ) =>
    apiFetch<PdfUploadOrMappingResponseDto>(
      `/api/projects/${projectId}/references/${prefId}/page-mapping`,
      {
        method: 'PATCH',
        body: JSON.stringify(body),
      },
    ),

  searchProject: (
    projectId: string,
    body: {
      query: string
      top_k?: number
      pref_id?: string | null
      enable_query_expansion: boolean
      expander_provider?: ExpanderProviderDto
      timeout_ms?: number
      language?: string | null
    },
    signal?: AbortSignal,
  ) =>
    apiFetch<ProjectSearchResponseDto>(`/api/projects/${projectId}/search`, {
      method: 'POST',
      body: JSON.stringify(body),
      signal,
    }),

  getByokSettings: () => apiFetch<ByokConfigStatusDto>('/api/settings/byok'),

  saveByokSettings: (body: {
    base_url: string
    model: string
    api_key?: string | null
    clear_api_key?: boolean
    require_reconfirm_on_url_change?: boolean
  }) =>
    apiFetch<ByokConfigStatusDto>('/api/settings/byok', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  clearByokSettings: () =>
    apiFetch<ByokConfigStatusDto>('/api/settings/byok', {
      method: 'DELETE',
    }),

  testByokConnectivity: (body: {
    base_url?: string | null
    model?: string | null
    api_key?: string | null
    timeout_ms?: number
  }) =>
    apiFetch<ByokConnectivityTestResultDto>('/api/settings/byok/test', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  streamAiGenerate: (
    projectId: string,
    body: AiGenerateRequestDto,
    callbacks: AiStreamCallbacks,
    signal?: AbortSignal,
  ) =>
    consumeAiFetchStream(
      `/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        body: JSON.stringify(body),
        signal,
      },
      callbacks,
    ),

  streamAiTaskResume: (
    projectId: string,
    taskId: string,
    callbacks: AiStreamCallbacks,
    signal?: AbortSignal,
  ) =>
    consumeAiFetchStream(
      `/api/projects/${projectId}/ai/tasks/${taskId}/stream`,
      {
        method: 'GET',
        signal,
      },
      callbacks,
    ),

  getAiTaskSnapshot: (projectId: string, taskId: string) =>
    apiFetch<AiTaskSnapshotDto>(`/api/projects/${projectId}/ai/tasks/${taskId}`),

  getLatestAiDraft: (projectId: string, sectionId?: string) => {
    const qs = sectionId ? `?section_id=${encodeURIComponent(sectionId)}` : ''
    return apiFetch<{ active_ai_draft: AiTaskSnapshotDto | null }>(
      `/api/projects/${projectId}/ai/drafts/latest${qs}`,
    )
  },

  cancelAiTask: (projectId: string, taskId: string) =>
    apiFetch<AiTaskSnapshotDto>(`/api/projects/${projectId}/ai/tasks/${taskId}/cancel`, {
      method: 'POST',
    }),

  dismissAiTask: (projectId: string, taskId: string) =>
    apiFetch<AiTaskSnapshotDto>(`/api/projects/${projectId}/ai/tasks/${taskId}/dismiss`, {
      method: 'POST',
    }),

  adoptAiTask: (
    projectId: string,
    taskId: string,
    body: {
      allow_cancelled_or_truncated?: boolean
      force_ignore_missing_refs?: boolean
      strict_version?: boolean
    } = {},
  ) =>
    apiFetch<AiAdoptResponseDto>(`/api/projects/${projectId}/ai/tasks/${taskId}/adopt`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  upsertLocator: (
    projectId: string,
    occId: string,
    body: {
      occ_id: string
      pref_id: string
      physical_page?: number | null
      printed_page?: string | null
    },
  ) =>
    apiFetch<{ locator: CitationLocatorItem; project_revision: number }>(
      `/api/projects/${projectId}/locators/${occId}`,
      {
        method: 'PUT',
        body: JSON.stringify(body),
      },
    ),

  exportDocx: (
    projectId: string,
    body: {
      expected_project_revision: number
      csl_style: CitationStyleId
      section_ids?: string[]
      citation_clusters: Record<string, RenderedRun[]>
      bibliography: RenderedBibliographyItem[]
    },
  ) =>
    apiFetch<DocxExportResponseDto>(`/api/projects/${projectId}/export/docx`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  downloadExportBlob: async (downloadUrl: string, filename: string) => {
    const { apiBase, sessionToken } = getRuntimeConfig()
    const headers = new Headers()
    if (sessionToken) headers.set('X-Session-Token', sessionToken)
    const res = await fetch(`${apiBase}${downloadUrl}`, { headers })
    if (!res.ok) {
      throw new Error(`下载 DOCX 失败 (${res.status})`)
    }
    const blob = await res.blob()
    const objUrl = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = objUrl
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(objUrl), 5000)
  },
}
