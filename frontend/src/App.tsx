import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { EditorView } from '@codemirror/view'
import 'katex/dist/katex.min.css'
import './App.css'
import {
  apiClient,
  ApiError,
  type AiAnchorPayloadDto,
  type AiTaskSnapshotDto,
  type ByokConfigStatusDto,
  type ByokConnectivityTestResultDto,
  type DocxExportResponseDto,
  type ExpanderProviderDto,
  type ProjectDetailDto,
  type ProjectSummaryDto,
  type ReferencePagesDetailDto,
  type SearchHitDto,
} from './api/client'
import {
  renderProjectCitations,
  type CitationLocatorItem,
  type CitationStyleId,
} from './citation'
import { CodeMirrorEditor } from './editor/CodeMirrorEditor'
import {
  citeMarkerRegex,
  generateOccId,
  insertBlockFormulaAtCursor,
  insertCitationAtCursor,
  insertMarkdownTableAtCursor,
  type PillRenderMeta,
} from './editor/extensions'
import {
  createStagedSearchController,
  type StagedSearchState,
} from './search/searchController'

export function App() {
  const [projects, setProjects] = useState<ProjectSummaryDto[]>([])
  const [project, setProject] = useState<ProjectDetailDto | null>(null)
  const [activeSectionId, setActiveSectionId] = useState<string>('')
  const [draftTitle, setDraftTitle] = useState<string>('')
  const [draftContent, setDraftContent] = useState<string>('')
  const [isDirty, setIsDirty] = useState<boolean>(false)
  const [backendStatus, setBackendStatus] = useState<'loading' | 'connected' | 'error'>('loading')
  const [pendingLocators, setPendingLocators] = useState<Record<string, CitationLocatorItem>>({})

  // 右栏面板 Tab：支持 M2 本地检索、M3-B AI 写作（独立 Draft Buffer）与 M1 引用导出三模式切换
  const [rightTab, setRightTab] = useState<'search' | 'ai_write' | 'cite_export'>('search')

  // 引用插入与定位器编辑状态
  const [selectedPrefId, setSelectedPrefId] = useState<string>('')
  const [insertPhysPage, setInsertPhysPage] = useState<string>('')
  const [insertPrintedPage, setInsertPrintedPage] = useState<string>('')
  const [focusedOccId, setFocusedOccId] = useState<string>('')
  const [editPhysPage, setEditPhysPage] = useState<string>('')
  const [editPrintedPage, setEditPrintedPage] = useState<string>('')

  // 新增文献折叠面板状态
  const [showAddRef, setShowAddRef] = useState<boolean>(false)
  const [newRefType, setNewRefType] = useState<string>('article-journal')
  const [newRefTitle, setNewRefTitle] = useState<string>('')
  const [newRefAuthorFamily, setNewRefAuthorFamily] = useState<string>('')
  const [newRefAuthorGiven, setNewRefAuthorGiven] = useState<string>('')
  const [newRefPinyinFamily, setNewRefPinyinFamily] = useState<string>('')
  const [newRefEditorsText, setNewRefEditorsText] = useState<string>('')
  const [newRefYear, setNewRefYear] = useState<string>('2025')
  const [newRefEdition, setNewRefEdition] = useState<string>('')
  const [newRefJournal, setNewRefJournal] = useState<string>('')
  const [newRefPublisher, setNewRefPublisher] = useState<string>('')
  const [newRefPublisherPlace, setNewRefPublisherPlace] = useState<string>('')
  const [newRefIsbn, setNewRefIsbn] = useState<string>('')
  const [newRefLang, setNewRefLang] = useState<'zh-CN' | 'en-US'>('zh-CN')

  // v1.1.0 可编辑文献元数据弹窗状态
  const [editingRefId, setEditingRefId] = useState<string>('')
  const [editRefType, setEditRefType] = useState<string>('article-journal')
  const [editRefTitle, setEditRefTitle] = useState<string>('')
  const [editRefAuthorsText, setEditRefAuthorsText] = useState<string>('')
  const [editRefEditorsText, setEditRefEditorsText] = useState<string>('')
  const [editRefYear, setEditRefYear] = useState<string>('')
  const [editRefEdition, setEditRefEdition] = useState<string>('')
  const [editRefJournal, setEditRefJournal] = useState<string>('')
  const [editRefVolume, setEditRefVolume] = useState<string>('')
  const [editRefIssue, setEditRefIssue] = useState<string>('')
  const [editRefPages, setEditRefPages] = useState<string>('')
  const [editRefPublisher, setEditRefPublisher] = useState<string>('')
  const [editRefPublisherPlace, setEditRefPublisherPlace] = useState<string>('')
  const [editRefIsbn, setEditRefIsbn] = useState<string>('')
  const [editRefDoi, setEditRefDoi] = useState<string>('')
  const [editRefLang, setEditRefLang] = useState<'zh-CN' | 'en-US'>('zh-CN')

  // v1.1.0 DOCX 导出范围隔离（整项目 / 仅当前章节）
  const [exportScope, setExportScope] = useState<'project' | 'section'>('project')

  // Milestone 2: PDF 上传/导入与双页码校正弹窗状态
  const [uploadTargetPrefId, setUploadTargetPrefId] = useState<string>('')
  const [mappingModal, setMappingModal] = useState<ReferencePagesDetailDto | null>(null)
  const [mappingRefTitle, setMappingRefTitle] = useState<string>('')
  const [mappingOffsetInput, setMappingOffsetInput] = useState<string>('')
  const [manualPageDrafts, setManualPageDrafts] = useState<Record<number, string>>({})

  // Milestone 2 & 3-A: 本地 FTS5 / Guarded RRF 检索、隐私开关与防阅读中重排状态机
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [searchScopePrefId, setSearchScopePrefId] = useState<string>('')
  const [enableQueryExpansion, setEnableQueryExpansion] = useState<boolean>(false)
  const [expanderProvider, setExpanderProvider] = useState<ExpanderProviderDto>('byok')
  const [stagedSearch, setStagedSearch] = useState<StagedSearchState>({
    searchingBasic: false,
    expandingInBackground: false,
    readingLocked: false,
    displayedResult: null,
    pendingExpandedResult: null,
  })

  // Milestone 3-A: 轻量 BYOK 模型服务安全配置弹窗状态
  const [byokStatus, setByokStatus] = useState<ByokConfigStatusDto | null>(null)
  const [showByokModal, setShowByokModal] = useState<boolean>(false)
  const [showAboutModal, setShowAboutModal] = useState<boolean>(false)
  const [byokBaseUrlInput, setByokBaseUrlInput] = useState<string>('')
  const [byokModelInput, setByokModelInput] = useState<string>('')
  const [byokApiKeyInput, setByokApiKeyInput] = useState<string>('')
  const [byokBusy, setByokBusy] = useState<boolean>(false)
  const [byokFeedback, setByokFeedback] = useState<{
    type: 'ok' | 'error' | 'info'
    text: string
    testDetail?: ByokConnectivityTestResultDto
  } | null>(null)

  // Milestone 3-B: AI 流式写作、选区锚点捕获与独立 Draft Buffer 状态
  const [aiAnchor, setAiAnchor] = useState<AiAnchorPayloadDto | null>(null)
  const [aiPrompt, setAiPrompt] = useState<string>(
    '请结合项目文献证据撰写或润色当前学术段落；若证据支持请标注对应证据引用，若证据不足请说明需补充哪类文献。',
  )
  const [aiUseLocalEvidence, setAiUseLocalEvidence] = useState<boolean>(true)
  const [aiRetrievalQuery, setAiRetrievalQuery] = useState<string>('')
  const [aiTopKEvidences, setAiTopKEvidences] = useState<number>(8)
  const [aiOutlineText, setAiOutlineText] = useState<string>('')
  const [aiEnableExpansion, setAiEnableExpansion] = useState<boolean>(false)
  const [aiDraft, setAiDraft] = useState<AiTaskSnapshotDto | null>(null)
  const [aiStreaming, setAiStreaming] = useState<boolean>(false)
  const [aiActionBusy, setAiActionBusy] = useState<boolean>(false)
  const aiStreamAbortRef = useRef<AbortController | null>(null)

  const searchControllerRef = useRef<ReturnType<typeof createStagedSearchController> | null>(null)
  if (!searchControllerRef.current) {
    searchControllerRef.current = createStagedSearchController(
      (projectId, body, signal) => apiClient.searchProject(projectId, body, signal),
      (nextState) => setStagedSearch(nextState),
    )
  }
  const searchResult = stagedSearch.displayedResult
  const pendingExpandedResult = stagedSearch.pendingExpandedResult
  const searching = stagedSearch.searchingBasic

  // 导出报告与全局通知
  const [exportResult, setExportResult] = useState<DocxExportResponseDto | null>(null)
  const [statusMsg, setStatusMsg] = useState<{ type: 'info' | 'error' | 'ok'; text: string } | null>(
    null,
  )
  const [busy, setBusy] = useState<boolean>(false)

  const editorViewRef = useRef<EditorView | null>(null)
  const bindPdfInputRef = useRef<HTMLInputElement | null>(null)
  const importPdfInputRef = useRef<HTMLInputElement | null>(null)

  const attachResumeAiStream = useCallback((projectId: string, taskId: string) => {
    if (aiStreamAbortRef.current) {
      aiStreamAbortRef.current.abort()
    }
    const ctrl = new AbortController()
    aiStreamAbortRef.current = ctrl
    setAiStreaming(true)

    void apiClient
      .streamAiTaskResume(
        projectId,
        taskId,
        {
          onSnapshot: (snap) => {
            setAiDraft((prev) => ({
              ...(prev ?? snap),
              ...snap,
            }))
          },
          onDelta: ({ seq, fullDraftText }) => {
            setAiDraft((prev) =>
              prev
                ? {
                    ...prev,
                    seq,
                    draft_text: fullDraftText,
                  }
                : prev,
            )
          },
          onDone: (done) => {
            setAiDraft((prev) =>
              prev
                ? {
                    ...prev,
                    status: done.status,
                    terminal_reason: done.terminal_reason,
                    error_detail: done.error_detail,
                    seq: done.seq,
                    draft_text: done.draft_text,
                    insufficient_evidence: done.insufficient_evidence,
                    missing_evidence_guidance: done.missing_evidence_guidance,
                  }
                : prev,
            )
          },
        },
        ctrl.signal,
      )
      .catch((err) => {
        if (ctrl.signal.aborted) return
        setStatusMsg({
          type: 'error',
          text: err instanceof Error ? err.message : '续传 AI 流式输出失败',
        })
      })
      .finally(() => {
        if (aiStreamAbortRef.current === ctrl) {
          aiStreamAbortRef.current = null
          setAiStreaming(false)
        }
      })
  }, [])

  const applyOpenedProject = useCallback(
    (detail: ProjectDetailDto, keepSectionId?: string) => {
      setProject(detail)
      setPendingLocators({})
      const targetSec =
        detail.sections.find((s) => s.section_id === keepSectionId) ?? detail.sections[0]
      if (targetSec) {
        setActiveSectionId(targetSec.section_id)
        setDraftTitle(targetSec.title)
        setDraftContent(targetSec.content)
      } else {
        setActiveSectionId('')
        setDraftTitle('')
        setDraftContent('')
      }
      if (detail.references.length > 0) {
        setSelectedPrefId((prev) =>
          detail.references.some((r) => r.pref_id === prev) ? prev : detail.references[0].pref_id,
        )
      } else {
        setSelectedPrefId('')
      }
      setIsDirty(false)

      // M3-B 重开项目/重启软件自动恢复 SQLite 中未采纳的 Draft Buffer
      const restoredDraft = detail.active_ai_draft ?? null
      setAiDraft(restoredDraft)
      if (restoredDraft && !restoredDraft.adopted && !restoredDraft.dismissed) {
        if (restoredDraft.anchor) {
          setAiAnchor(restoredDraft.anchor)
        }
        if (restoredDraft.status === 'running') {
          attachResumeAiStream(detail.project_id, restoredDraft.task_id)
        }
      }
    },
    [attachResumeAiStream],
  )

  const refreshProjectListAndOpen = useCallback(
    async (targetProjectId?: string) => {
      try {
        setBusy(true)
        const list = await apiClient.listProjects()
        setProjects(list)
        const idToOpen = targetProjectId ?? list[0]?.project_id
        if (idToOpen) {
          const detail = await apiClient.getProject(idToOpen)
          applyOpenedProject(detail)
          searchControllerRef.current?.reset()
          setBackendStatus('connected')
        } else {
          const created = await apiClient.createProject({
            title: '基于本地优先架构的学术论文写作研究',
            csl_style: 'gb7714-2025',
            seed_demo: true,
          })
          const updatedList = await apiClient.listProjects()
          setProjects(updatedList)
          applyOpenedProject(created)
          searchControllerRef.current?.reset()
          setBackendStatus('connected')
          setStatusMsg({ type: 'ok', text: '已初始化默认演示项目（含中英双语文献与三线表样例）' })
        }
      } catch (err) {
        setBackendStatus('error')
        const rawMsg = err instanceof Error ? err.message : '加载项目失败'
        const friendlyMsg = /failed to fetch/i.test(rawMsg)
          ? '无法连接本地后端服务（Failed to fetch）：请确认 CitePeg 后端仍在运行，或检查代理/VPN 是否拦截了 127.0.0.1。'
          : rawMsg
        setStatusMsg({
          type: 'error',
          text: friendlyMsg,
        })
      } finally {
        setBusy(false)
      }
    },
    [applyOpenedProject],
  )

  const refreshByokStatus = useCallback(async () => {
    try {
      const st = await apiClient.getByokSettings()
      setByokStatus(st)
      return st
    } catch {
      return null
    }
  }, [])

  useEffect(() => {
    void refreshProjectListAndOpen()
    void refreshByokStatus()
    return () => {
      searchControllerRef.current?.cancelInflight()
      aiStreamAbortRef.current?.abort()
    }
  }, [refreshProjectListAndOpen, refreshByokStatus])

  const handleOpenByokModal = async () => {
    setByokFeedback(null)
    const latest = (await refreshByokStatus()) ?? byokStatus
    setByokBaseUrlInput(latest?.base_url || 'http://127.0.0.1:11434/v1')
    setByokModelInput(latest?.model || 'qwen2.5:7b')
    setByokApiKeyInput('')
    setShowByokModal(true)
  }

  const byokUrlChangedFromSaved = useMemo(() => {
    if (!byokStatus?.configured || !byokStatus.base_url) return false
    const cleanInput = byokBaseUrlInput.trim().replace(/\/+$/, '').toLowerCase()
    const cleanSaved = byokStatus.base_url.trim().replace(/\/+$/, '').toLowerCase()
    return cleanInput !== cleanSaved
  }, [byokStatus, byokBaseUrlInput])

  const handleSaveByokConfig = async (e: React.FormEvent) => {
    e.preventDefault()
    try {
      setByokBusy(true)
      setByokFeedback(null)
      const trimmedKey = byokApiKeyInput.trim()
      const saved = await apiClient.saveByokSettings({
        base_url: byokBaseUrlInput.trim(),
        model: byokModelInput.trim(),
        // 若输入了新 Key 则更新；若未填新 Key 则传 undefined 交由后端按 URL 强绑定规则判定（同 URL 保留、换 URL 自动清空旧 Key）
        api_key: trimmedKey ? trimmedKey : undefined,
      })
      setByokStatus(saved)
      setByokBaseUrlInput(saved.base_url)
      setByokModelInput(saved.model)
      setByokApiKeyInput('')
      const clearedHint = saved.api_key_cleared_on_url_change
        ? '（因 Base URL 变更，已自动清空旧域名绑定的 API Key 以防泄露）'
        : ''
      setByokFeedback({
        type: 'ok',
        text: `BYOK 配置已独立加密保存至外置目录${clearedHint}`,
      })
    } catch (err) {
      setByokFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : '保存 BYOK 配置失败',
      })
    } finally {
      setByokBusy(false)
    }
  }

  const handleTestByokConnectivity = async () => {
    try {
      setByokBusy(true)
      setByokFeedback({ type: 'info', text: '正在发送连通性探针请求...' })
      const trimmedKey = byokApiKeyInput.trim()
      const res = await apiClient.testByokConnectivity({
        base_url: byokBaseUrlInput.trim(),
        model: byokModelInput.trim(),
        api_key: trimmedKey ? trimmedKey : undefined,
        timeout_ms: 4500,
      })
      const proxyLabel = res.is_loopback
        ? '本机回环直连 (trust_env=False 绕过系统代理)'
        : '远程 HTTPS (trust_env=True 遵循系统代理)'
      setByokFeedback({
        type: 'ok',
        text: `连通性测试通过（耗时 ${res.latency_ms.toFixed(1)} ms · ${proxyLabel}）`,
        testDetail: res,
      })
    } catch (err) {
      setByokFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : '连通性测试失败',
      })
    } finally {
      setByokBusy(false)
    }
  }

  const handleClearByokConfig = async () => {
    try {
      setByokBusy(true)
      const cleared = await apiClient.clearByokSettings()
      setByokStatus(cleared)
      setByokApiKeyInput('')
      setByokFeedback({
        type: 'info',
        text: '已清空外置 BYOK 配置与加密密钥',
      })
    } catch (err) {
      setByokFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : '清空 BYOK 配置失败',
      })
    } finally {
      setByokBusy(false)
    }
  }

  // 合并已持久化的 locators 与当前编辑态尚未保存的 pendingLocators
  const mergedLocatorsMap = useMemo(() => {
    const map: Record<string, CitationLocatorItem> = {}
    for (const loc of project?.locators ?? []) {
      map[loc.occ_id] = loc
    }
    for (const [occId, loc] of Object.entries(pendingLocators)) {
      map[occId] = loc
    }
    return map
  }, [project?.locators, pendingLocators])

  const mergedLocatorsList = useMemo(() => Object.values(mergedLocatorsMap), [mergedLocatorsMap])

  const sectionsMarkdownForCitation = useMemo(() => {
    if (!project) return []
    return project.sections.map((s) => (s.section_id === activeSectionId ? draftContent : s.content))
  }, [project, activeSectionId, draftContent])

  const citationRenderOutput = useMemo(() => {
    if (!project) {
      return {
        pillLabelsByOcc: {},
        exportClusters: {},
        bibliography: [],
        activeOccIds: [],
      }
    }
    return renderProjectCitations({
      style: (project.csl_style as CitationStyleId) || 'gb7714-2025',
      sectionsMarkdown: sectionsMarkdownForCitation,
      references: project.references,
      locators: mergedLocatorsList,
    })
  }, [project, sectionsMarkdownForCitation, mergedLocatorsList])

  const pillMeta: PillRenderMeta = useMemo(() => {
    const sigParts = Object.entries(citationRenderOutput.pillLabelsByOcc).map(
      ([k, v]) =>
        `${k}:${v}:${mergedLocatorsMap[k]?.physical_page ?? ''}:${mergedLocatorsMap[k]?.printed_page ?? ''}`,
    )
    return {
      pillLabelsByOcc: citationRenderOutput.pillLabelsByOcc,
      locatorsByOcc: mergedLocatorsMap,
      signature: `${project?.csl_style ?? 'gb'}|${sigParts.join('|')}`,
    }
  }, [citationRenderOutput.pillLabelsByOcc, mergedLocatorsMap, project?.csl_style])

  const activeSection = useMemo(
    () => project?.sections.find((s) => s.section_id === activeSectionId) ?? null,
    [project, activeSectionId],
  )

  const handleSaveSection = useCallback(async (): Promise<ProjectDetailDto | null> => {
    if (!project || !activeSection) return null
    try {
      setBusy(true)
      const upsertList = Object.values(pendingLocators).map((l) => ({
        occ_id: l.occ_id,
        pref_id: l.pref_id,
        physical_page: l.physical_page ?? null,
        printed_page: l.printed_page ?? null,
      }))
      await apiClient.updateSection(project.project_id, activeSection.section_id, {
        title: draftTitle.trim() || activeSection.title,
        content: draftContent,
        expected_version: activeSection.version,
        locators_upsert: upsertList,
      })
      const refreshed = await apiClient.getProject(project.project_id)
      const list = await apiClient.listProjects()
      setProjects(list)
      applyOpenedProject(refreshed, activeSection.section_id)
      setStatusMsg({
        type: 'ok',
        text: `已保存至 SQLite（project_revision = v${refreshed.project_revision}）`,
      })
      return refreshed
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '保存失败',
      })
      return null
    } finally {
      setBusy(false)
    }
  }, [project, activeSection, pendingLocators, draftTitle, draftContent, applyOpenedProject])

  const refreshProjectKeepEditorDraft = useCallback(
    async (projectId: string) => {
      const refreshed = await apiClient.getProject(projectId)
      const list = await apiClient.listProjects()
      setProjects(list)
      setProject(refreshed)
      return refreshed
    },
    [],
  )

  const handleCreateProject = async (seedDemo: boolean) => {
    const defaultTitle = seedDemo ? '学术论文示例项目' : '新建学术论文项目'
    const input = window.prompt('请输入新项目标题：', defaultTitle)
    if (!input || !input.trim()) return
    try {
      setBusy(true)
      const created = await apiClient.createProject({
        title: input.trim(),
        csl_style: 'gb7714-2025',
        seed_demo: seedDemo,
      })
      const list = await apiClient.listProjects()
      setProjects(list)
      applyOpenedProject(created)
      setExportResult(null)
      searchControllerRef.current?.reset()
      setStatusMsg({ type: 'ok', text: `已创建项目《${created.title}》` })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '创建项目失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleSwitchSection = async (nextSecId: string) => {
    if (!project || nextSecId === activeSectionId) return
    let currentProj = project
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
      currentProj = saved
    }
    const target = currentProj.sections.find((s) => s.section_id === nextSecId)
    if (target) {
      setActiveSectionId(target.section_id)
      setDraftTitle(target.title)
      setDraftContent(target.content)
      setIsDirty(false)
    }
  }

  const handleAddSection = async () => {
    if (!project) return
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
    }
    const title = window.prompt('请输入新章节标题：', `第 ${project.sections.length + 1} 节 新章节`)
    if (!title || !title.trim()) return
    try {
      setBusy(true)
      const createdSec = await apiClient.createSection(project.project_id, {
        title: title.trim(),
        content: `## ${title.trim()}\n\n`,
      })
      const refreshed = await apiClient.getProject(project.project_id)
      applyOpenedProject(refreshed, createdSec.section_id)
      setStatusMsg({
        type: 'ok',
        text: `已新增章节（project_revision = v${refreshed.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '新增章节失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleMoveSection = async (index: number, direction: -1 | 1) => {
    if (!project) return
    const nextIdx = index + direction
    if (nextIdx < 0 || nextIdx >= project.sections.length) return
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
    }
    const ids = project.sections.map((s) => s.section_id)
    const [moved] = ids.splice(index, 1)
    ids.splice(nextIdx, 0, moved)
    try {
      setBusy(true)
      await apiClient.reorderSections(project.project_id, ids)
      const refreshed = await apiClient.getProject(project.project_id)
      applyOpenedProject(refreshed, activeSectionId)
      setStatusMsg({
        type: 'ok',
        text: `章节顺序已更新（project_revision = v${refreshed.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '章节排序失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleSwitchCslStyle = async (nextStyle: CitationStyleId) => {
    if (!project || project.csl_style === nextStyle) return
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
    }
    try {
      setBusy(true)
      const updated = await apiClient.patchProject(project.project_id, { csl_style: nextStyle })
      applyOpenedProject(updated, activeSectionId)
      setStatusMsg({
        type: 'ok',
        text: `已切换引用样式至 ${nextStyle === 'gb7714-2025' ? 'GB/T 7714-2025' : 'APA 7th'}（project_revision = v${updated.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '切换样式失败' })
    } finally {
      setBusy(false)
    }
  }

  // 通用带双页码插入原子胶囊（供手动插入与本地检索命中一键引用共用）
  const insertCitationWithDualPages = useCallback(
    (prefId: string, physicalPage: number | null, printedPage: string | null) => {
      const view = editorViewRef.current
      if (!view || !project || !prefId) return null

      const existingOccs = new Set<string>(Object.keys(mergedLocatorsMap))
      for (const m of view.state.doc.toString().matchAll(citeMarkerRegex())) {
        existingOccs.add(m[2])
      }
      const occId = generateOccId(existingOccs)

      // 严格红线：绝不把 physical_page 静默充当 printed_page
      const safePhys =
        physicalPage != null && Number.isFinite(physicalPage) && physicalPage >= 1
          ? Math.trunc(physicalPage)
          : null
      const safePrinted = printedPage != null && printedPage.trim() ? printedPage.trim() : null

      setPendingLocators((prev) => ({
        ...prev,
        [occId]: {
          occ_id: occId,
          pref_id: prefId,
          section_id: activeSectionId,
          physical_page: safePhys,
          printed_page: safePrinted,
        },
      }))

      insertCitationAtCursor(view, prefId, occId)
      setFocusedOccId(occId)
      setEditPhysPage(safePhys != null ? String(safePhys) : '')
      setEditPrintedPage(safePrinted ?? '')
      setIsDirty(true)
      return occId
    },
    [project, mergedLocatorsMap, activeSectionId],
  )

  const handleInsertCitation = () => {
    if (!selectedPrefId) return
    const physVal = insertPhysPage.trim() ? Number.parseInt(insertPhysPage.trim(), 10) : null
    const printedVal = insertPrintedPage.trim() ? insertPrintedPage.trim() : null
    insertCitationWithDualPages(selectedPrefId, physVal, printedVal)
  }

  const handleInsertCitationFromSearchHit = (hit: SearchHitDto) => {
    const occId = insertCitationWithDualPages(hit.pref_id, hit.physical_page, hit.printed_page)
    if (occId) {
      const pageDesc = hit.printed_page
        ? `PDF p.${hit.physical_page} / 印刷页 p.${hit.printed_page}`
        : `PDF p.${hit.physical_page} / 印刷页未确认（不污染引文）`
      setStatusMsg({
        type: 'ok',
        text: `已插入引用胶囊 #${occId}（${pageDesc}），请按 Ctrl+S 保存章节`,
      })
    }
  }

  const handlePillClick = useCallback(
    (occId: string, _prefId: string) => {
      setFocusedOccId(occId)
      const loc = mergedLocatorsMap[occId]
      setEditPhysPage(loc?.physical_page != null ? String(loc.physical_page) : '')
      setEditPrintedPage(loc?.printed_page ?? '')
    },
    [mergedLocatorsMap],
  )

  const handleLocatorClone = useCallback(
    (oldOccId: string, newOccId: string, prefId: string) => {
      const src = mergedLocatorsMap[oldOccId]
      setPendingLocators((prev) => ({
        ...prev,
        [newOccId]: {
          occ_id: newOccId,
          pref_id: prefId,
          section_id: activeSectionId,
          physical_page: src?.physical_page ?? null,
          printed_page: src?.printed_page ?? null,
        },
      }))
      setIsDirty(true)
    },
    [mergedLocatorsMap, activeSectionId],
  )

  const handleSaveFocusedLocator = async () => {
    if (!project || !focusedOccId) return
    const existing = mergedLocatorsMap[focusedOccId]
    if (!existing) return

    const physVal = editPhysPage.trim() ? Number.parseInt(editPhysPage.trim(), 10) : null
    const printedVal = editPrintedPage.trim() ? editPrintedPage.trim() : null

    if (isDirty) {
      setPendingLocators((prev) => ({
        ...prev,
        [focusedOccId]: {
          ...existing,
          physical_page: Number.isFinite(physVal) && (physVal as number) >= 1 ? physVal : null,
          printed_page: printedVal,
        },
      }))
      setStatusMsg({
        type: 'info',
        text: `已暂存胶囊 #${focusedOccId} 双页码修改，点击“保存至 SQLite”一并落盘`,
      })
      return
    }

    try {
      setBusy(true)
      await apiClient.upsertLocator(project.project_id, focusedOccId, {
        occ_id: focusedOccId,
        pref_id: existing.pref_id,
        physical_page: Number.isFinite(physVal) && (physVal as number) >= 1 ? physVal : null,
        printed_page: printedVal,
      })
      const refreshed = await apiClient.getProject(project.project_id)
      applyOpenedProject(refreshed, activeSectionId)
      setStatusMsg({
        type: 'ok',
        text: `已更新定位器 #${focusedOccId}（project_revision = v${refreshed.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '更新定位器失败' })
    } finally {
      setBusy(false)
    }
  }

  const parsePeopleText = (raw: string, lang: 'zh-CN' | 'en-US') =>
    raw
      .split(/[,，;；、]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .map((name) => {
        if (lang === 'zh-CN' && /^[\u4e00-\u9fa5]{2,4}$/.test(name)) {
          return { family: name.slice(0, 1), given: name.slice(1), literal: '' }
        }
        const parts = name.split(/\s+/)
        if (parts.length >= 2) {
          return { family: parts[parts.length - 1], given: parts.slice(0, -1).join(' '), literal: '' }
        }
        return { family: '', given: '', literal: name }
      })

  const formatRefTypeBadge = (refType?: string) => {
    const t = (refType || 'article-journal').toLowerCase()
    if (t === 'book' || t === 'chapter') return '[M]'
    if (t === 'thesis') return '[D]'
    if (t === 'paper-conference') return '[C]'
    if (t === 'report') return '[R]'
    if (t === 'standard') return '[S]'
    return '[J]'
  }

  const handleOpenEditRefModal = (prefId: string, e: React.MouseEvent) => {
    e.stopPropagation()
    const target = project?.references.find((r) => r.pref_id === prefId)
    if (!target) return
    const formatPeople = (list?: Array<{ family: string; given: string; literal?: string }>) =>
      (list ?? [])
        .map((p) => (p.literal ? p.literal : target.language.startsWith('zh') ? `${p.family}${p.given}` : `${p.given} ${p.family}`.trim()))
        .filter(Boolean)
        .join('，')
    setEditingRefId(target.pref_id)
    setEditRefType(target.ref_type || 'article-journal')
    setEditRefTitle(target.title)
    setEditRefAuthorsText(formatPeople(target.authors))
    setEditRefEditorsText(formatPeople(target.editors))
    setEditRefYear(target.year != null ? String(target.year) : '')
    setEditRefEdition(target.edition ?? '')
    setEditRefJournal(target.container_title ?? '')
    setEditRefVolume(target.volume ?? '')
    setEditRefIssue(target.issue ?? '')
    setEditRefPages(target.pages ?? '')
    setEditRefPublisher(target.publisher ?? '')
    setEditRefPublisherPlace(target.publisher_place ?? '')
    setEditRefIsbn(target.isbn ?? '')
    setEditRefDoi(target.doi ?? '')
    setEditRefLang(target.language === 'en-US' ? 'en-US' : 'zh-CN')
  }

  const handleSaveEditedReference = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!project || !editingRefId || !editRefTitle.trim()) return
    const origRef = project.references.find((r) => r.pref_id === editingRefId)
    try {
      setBusy(true)
      const parsedYear = editRefYear.trim() ? Number.parseInt(editRefYear.trim(), 10) : null
      const res = await apiClient.updateReference(project.project_id, editingRefId, {
        ref_type: editRefType,
        title: editRefTitle.trim(),
        authors: parsePeopleText(editRefAuthorsText, editRefLang),
        editors: parsePeopleText(editRefEditorsText, editRefLang),
        year: parsedYear != null && Number.isFinite(parsedYear) ? parsedYear : null,
        edition: editRefEdition.trim(),
        container_title: editRefJournal.trim(),
        volume: editRefVolume.trim(),
        issue: editRefIssue.trim(),
        pages: editRefPages.trim(),
        publisher: editRefPublisher.trim(),
        publisher_place: editRefPublisherPlace.trim(),
        isbn: editRefIsbn.trim(),
        doi: editRefDoi.trim(),
        url: origRef?.url ?? '',
        language: editRefLang,
        page_offset: origRef?.page_offset ?? null,
      })
      await refreshProjectKeepEditorDraft(project.project_id)
      setEditingRefId('')
      setStatusMsg({
        type: 'ok',
        text: `已更新文献元数据 ${formatRefTypeBadge(res.reference.ref_type)}（project_revision = v${res.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '更新文献元数据失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleAddReference = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!project || !newRefTitle.trim()) return
    try {
      setBusy(true)
      const isBook = newRefType === 'book' || newRefType === 'chapter'
      const created = await apiClient.createReference(project.project_id, {
        ref_type: newRefType,
        title: newRefTitle.trim(),
        authors: newRefAuthorFamily.trim()
          ? [
              {
                family: newRefAuthorFamily.trim(),
                given: newRefAuthorGiven.trim(),
                pinyin_family: newRefPinyinFamily.trim(),
              },
            ]
          : [],
        editors: newRefEditorsText.trim() ? parsePeopleText(newRefEditorsText, newRefLang) : [],
        year: Number.parseInt(newRefYear, 10) || 2025,
        edition: newRefEdition.trim(),
        container_title: isBook ? '' : newRefJournal.trim(),
        publisher: isBook ? newRefPublisher.trim() || newRefJournal.trim() : newRefPublisher.trim(),
        publisher_place: newRefPublisherPlace.trim(),
        isbn: newRefIsbn.trim(),
        language: newRefLang,
      })
      const refreshed = await refreshProjectKeepEditorDraft(project.project_id)
      setSelectedPrefId(created.reference.pref_id)
      setNewRefTitle('')
      setNewRefAuthorFamily('')
      setNewRefAuthorGiven('')
      setNewRefPinyinFamily('')
      setNewRefEditorsText('')
      setNewRefEdition('')
      setNewRefJournal('')
      setNewRefPublisher('')
      setNewRefPublisherPlace('')
      setNewRefIsbn('')
      setShowAddRef(false)
      setStatusMsg({
        type: 'ok',
        text: `已添加文献 ${formatRefTypeBadge(created.reference.ref_type)}（project_revision = v${refreshed.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '添加文献失败' })
    } finally {
      setBusy(false)
    }
  }

  // ==================== Milestone 2: PDF 上传/导入与双页码校正逻辑 ====================

  const applyMappingModalData = (detail: ReferencePagesDetailDto, refTitle: string) => {
    setMappingModal(detail)
    setMappingRefTitle(refTitle)
    setMappingOffsetInput(detail.page_offset != null ? String(detail.page_offset) : '')
    const drafts: Record<number, string> = {}
    for (const p of detail.pages) {
      drafts[p.physical_page] = p.has_manual_override
        ? (p.manual_printed_page ?? '')
        : (p.printed_page ?? '')
    }
    setManualPageDrafts(drafts)
  }

  const handleTriggerBindPdf = (prefId: string, e: React.MouseEvent) => {
    e.stopPropagation()
    setUploadTargetPrefId(prefId)
    if (bindPdfInputRef.current) {
      bindPdfInputRef.current.value = ''
      bindPdfInputRef.current.click()
    }
  }

  const handleBindPdfFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file || !project || !uploadTargetPrefId) return
    try {
      setBusy(true)
      setStatusMsg({ type: 'info', text: `正在子进程解析 PDF《${file.name}》（双栏还原 + 双页码提取）...` })
      const res = await apiClient.uploadReferencePdf(project.project_id, uploadTargetPrefId, file)
      await refreshProjectKeepEditorDraft(project.project_id)
      setStatusMsg({
        type: 'ok',
        text: `PDF 解析入库完成：共 ${res.reference.pdf_doc?.page_count ?? 0} 页 / ${res.reference.pdf_doc?.chunk_count ?? 0} 条 FTS5 切片（v${res.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : 'PDF 上传解析失败',
      })
    } finally {
      setBusy(false)
    }
  }

  const handleImportNewPdfChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file || !project) return
    try {
      setBusy(true)
      setStatusMsg({ type: 'info', text: `正在一键导入并解析本地 PDF《${file.name}》...` })
      const res = await apiClient.importPdfAsReference(project.project_id, file)
      await refreshProjectKeepEditorDraft(project.project_id)
      setSelectedPrefId(res.reference.pref_id)
      setStatusMsg({
        type: 'ok',
        text: `已导入文献《${res.reference.title}》：${res.reference.pdf_doc?.page_count ?? 0} 页 / ${res.reference.pdf_doc?.chunk_count ?? 0} 条切片（v${res.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '导入 PDF 文献失败',
      })
    } finally {
      setBusy(false)
    }
  }

  const handleOpenPageMappingModal = async (prefId: string, refTitle: string, e: React.MouseEvent) => {
    e.stopPropagation()
    if (!project) return
    try {
      setBusy(true)
      const detail = await apiClient.getReferencePages(project.project_id, prefId)
      applyMappingModalData(detail, refTitle)
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '加载页码映射详情失败',
      })
    } finally {
      setBusy(false)
    }
  }

  const executeSearch = useCallback(
    async (explicitQuery?: string) => {
      if (!project || !searchControllerRef.current) return
      const q = (explicitQuery ?? searchQuery).trim()
      if (!q) {
        searchControllerRef.current.reset()
        return
      }
      try {
        await searchControllerRef.current.execute({
          projectId: project.project_id,
          query: q,
          topK: 12,
          prefId: searchScopePrefId || null,
          enableQueryExpansion,
          expanderProvider,
          timeoutMs: 2000,
          fastWindowMs: 160,
        })
      } catch (err) {
        setStatusMsg({
          type: 'error',
          text: err instanceof Error ? err.message : '本地检索请求失败',
        })
      }
    },
    [project, searchQuery, searchScopePrefId, enableQueryExpansion, expanderProvider],
  )

  const handleApplyGlobalOffset = async (clearOffset: boolean) => {
    if (!project || !mappingModal) return
    let parsedOffset: number | null = null
    if (!clearOffset && mappingOffsetInput.trim() !== '') {
      const n = Number.parseInt(mappingOffsetInput.trim(), 10)
      if (!Number.isFinite(n)) {
        setStatusMsg({ type: 'error', text: '页码偏移量必须为整数（如 141 或 -12）' })
        return
      }
      parsedOffset = n
    }
    try {
      setBusy(true)
      const res = await apiClient.patchReferencePageMapping(
        project.project_id,
        mappingModal.pref_id,
        {
          update_page_offset: true,
          page_offset: parsedOffset,
        },
      )
      await refreshProjectKeepEditorDraft(project.project_id)
      applyMappingModalData(res.pages_detail, mappingRefTitle)
      if (searchResult?.query) {
        await executeSearch(searchResult.query)
      }
      setStatusMsg({
        type: 'ok',
        text: `已更新全局页码偏移量并同步 FTS5 切片印刷页码（v${res.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '更新页码偏移失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleSinglePageOverride = async (physicalPage: number, mode: 'set' | 'reset') => {
    if (!project || !mappingModal) return
    const rawVal = manualPageDrafts[physicalPage] ?? ''
    try {
      setBusy(true)
      const res = await apiClient.patchReferencePageMapping(
        project.project_id,
        mappingModal.pref_id,
        {
          page_overrides: [
            {
              physical_page: physicalPage,
              mode,
              printed_page: mode === 'set' ? (rawVal.trim() || null) : null,
            },
          ],
        },
      )
      await refreshProjectKeepEditorDraft(project.project_id)
      applyMappingModalData(res.pages_detail, mappingRefTitle)
      if (searchResult?.query) {
        await executeSearch(searchResult.query)
      }
      setStatusMsg({
        type: 'ok',
        text:
          mode === 'reset'
            ? `已恢复 PDF p.${physicalPage} 自动/偏移印刷页码（v${res.project_revision}）`
            : `已手动覆写 PDF p.${physicalPage} 印刷页码（v${res.project_revision}）`,
      })
    } catch (err) {
      setStatusMsg({ type: 'error', text: err instanceof Error ? err.message : '单页页码覆写失败' })
    } finally {
      setBusy(false)
    }
  }

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    void executeSearch()
  }

  // ==================== Milestone 3-B: 划词/光标捕获、fetch 流式生成、断线续传与事务转正 ====================

  const captureEditorAnchor = useCallback((): AiAnchorPayloadDto => {
    const view = editorViewRef.current
    const fullDoc = view ? view.state.doc.toString() : draftContent
    const from = view ? view.state.selection.main.from : fullDoc.length
    const to = view ? view.state.selection.main.to : fullDoc.length
    const ctxLen = 40
    const anchor: AiAnchorPayloadDto = {
      selected_text: fullDoc.slice(from, to),
      prefix_context: fullDoc.slice(Math.max(0, from - ctxLen), from),
      suffix_context: fullDoc.slice(to, Math.min(fullDoc.length, to + ctxLen)),
      at_start: from === 0,
      at_end: to === fullDoc.length,
    }
    setAiAnchor(anchor)
    return anchor
  }, [draftContent])

  const handleTriggerAiFromToolbar = () => {
    const captured = captureEditorAnchor()
    if (!aiRetrievalQuery.trim() && searchQuery.trim()) {
      setAiRetrievalQuery(searchQuery.trim())
    } else if (!aiRetrievalQuery.trim() && captured.selected_text.trim()) {
      setAiRetrievalQuery(captured.selected_text.trim().slice(0, 80))
    }
    setRightTab('ai_write')
  }

  const handleSendSearchContextToAi = () => {
    captureEditorAnchor()
    if (searchResult?.query) {
      setAiRetrievalQuery(searchResult.query)
      setAiUseLocalEvidence(true)
      setAiEnableExpansion(enableQueryExpansion)
    }
    setRightTab('ai_write')
  }

  const handleStartAiGenerate = async (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    if (!project || !activeSection) return
    if (!byokStatus?.configured) {
      setStatusMsg({
        type: 'error',
        text: '尚未配置 AI 模型服务（BYOK），请先点击右上角「AI 模型设置 (BYOK)」完成配置。',
      })
      void handleOpenByokModal()
      return
    }

    let currentProj = project
    let targetSec = activeSection
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
      currentProj = saved
      targetSec =
        saved.sections.find((s) => s.section_id === activeSection.section_id) ?? activeSection
    }

    const effectiveAnchor = aiAnchor ?? captureEditorAnchor()
    const requestId = `req_${crypto.randomUUID().replace(/-/g, '')}`

    if (aiStreamAbortRef.current) {
      aiStreamAbortRef.current.abort()
    }
    const ctrl = new AbortController()
    aiStreamAbortRef.current = ctrl
    setAiStreaming(true)

    try {
      await apiClient.streamAiGenerate(
        currentProj.project_id,
        {
          request_id: requestId,
          section_id: targetSec.section_id,
          mode: 'replace_selection',
          base_version: targetSec.version,
          anchor: effectiveAnchor,
          prompt: aiPrompt.trim(),
          use_local_evidence: aiUseLocalEvidence,
          retrieval_query: aiRetrievalQuery.trim() || null,
          pref_id: searchScopePrefId || null,
          top_k_evidences: aiTopKEvidences,
          multi_section_outline: aiOutlineText
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter(Boolean)
            .slice(0, 8),
          enable_query_expansion: aiEnableExpansion,
          expander_provider: expanderProvider,
          timeout_ms: 45000,
        },
        {
          onSnapshot: (snap) => {
            setAiDraft({
              ...snap,
              anchor: snap.anchor ?? effectiveAnchor,
              prompt: snap.prompt ?? aiPrompt.trim(),
            })
          },
          onDelta: ({ seq, fullDraftText }) => {
            setAiDraft((prev) =>
              prev
                ? {
                    ...prev,
                    seq,
                    draft_text: fullDraftText,
                  }
                : prev,
            )
          },
          onDone: (done) => {
            setAiDraft((prev) =>
              prev
                ? {
                    ...prev,
                    status: done.status,
                    terminal_reason: done.terminal_reason,
                    error_detail: done.error_detail,
                    seq: done.seq,
                    draft_text: done.draft_text,
                    insufficient_evidence: done.insufficient_evidence,
                    missing_evidence_guidance: done.missing_evidence_guidance,
                  }
                : prev,
            )
          },
        },
        ctrl.signal,
      )
    } catch (err) {
      if (ctrl.signal.aborted) return
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '启动 AI 流式写作失败',
      })
    } finally {
      if (aiStreamAbortRef.current === ctrl) {
        aiStreamAbortRef.current = null
        setAiStreaming(false)
      }
    }
  }

  const handleDisconnectAiStreamOnly = () => {
    if (aiStreamAbortRef.current) {
      aiStreamAbortRef.current.abort()
      aiStreamAbortRef.current = null
      setAiStreaming(false)
      setStatusMsg({
        type: 'info',
        text: '已断开前端流式连接（后台生成任务继续运行，可随时点击「断线续传」基于 seq 原子快照恢复）',
      })
    }
  }

  const handleResumeAiStream = () => {
    if (!project || !aiDraft) return
    attachResumeAiStream(project.project_id, aiDraft.task_id)
  }

  const handleCancelAiTask = async () => {
    if (!project || !aiDraft) return
    try {
      setAiActionBusy(true)
      const snap = await apiClient.cancelAiTask(project.project_id, aiDraft.task_id)
      aiStreamAbortRef.current?.abort()
      aiStreamAbortRef.current = null
      setAiStreaming(false)
      setAiDraft(snap)
      setStatusMsg({
        type: 'info',
        text: `已取消后台生成任务（终态: ${snap.status}，project_revision 保持 v${project.project_revision} 不变）`,
      })
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '取消生成任务失败',
      })
    } finally {
      setAiActionBusy(false)
    }
  }

  const handleDismissAiDraft = async () => {
    if (!project || !aiDraft) return
    try {
      setAiActionBusy(true)
      await apiClient.dismissAiTask(project.project_id, aiDraft.task_id)
      setAiDraft(null)
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '丢弃草稿失败',
      })
    } finally {
      setAiActionBusy(false)
    }
  }

  const handleAdoptAiDraft = async (allowCancelledOrTruncated = false) => {
    if (!project || !aiDraft) return
    if (isDirty) {
      setStatusMsg({
        type: 'error',
        text: '检测到编辑器存在尚未保存的本地改动：为防止覆盖未保存编辑，请先按 Ctrl+S 保存至 SQLite（若改动触及原选区将被冲突保护安全拦截）。',
      })
      return
    }
    try {
      setAiActionBusy(true)
      const res = await apiClient.adoptAiTask(project.project_id, aiDraft.task_id, {
        allow_cancelled_or_truncated: allowCancelledOrTruncated,
      })
      const refreshed = await apiClient.getProject(project.project_id)
      const list = await apiClient.listProjects()
      setProjects(list)
      applyOpenedProject(refreshed, res.section_id)
      const promotedHint =
        res.promoted_evidences.length > 0
          ? `，已将 ${res.promoted_evidences.length} 处 [@ev:...] 证据转正为双页码引用胶囊`
          : ''
      setStatusMsg({
        type: 'ok',
        text: `草稿已事务采纳至正文（章节 v${res.previous_version}->v${res.new_version}，project_revision 递增至 v${res.project_revision}${promotedHint}）`,
      })
    } catch (err) {
      setStatusMsg({
        type: 'error',
        text: err instanceof Error ? err.message : '采纳草稿被冲突或引用完整性校验拦截',
      })
    } finally {
      setAiActionBusy(false)
    }
  }

  const handleExportDocx = async () => {
    if (!project) return
    let targetProject = project
    if (isDirty) {
      const saved = await handleSaveSection()
      if (!saved) return
      targetProject = saved
    }

    try {
      setBusy(true)
      const style = (targetProject.csl_style as CitationStyleId) || 'gb7714-2025'
      const scopedSections =
        exportScope === 'section' && activeSectionId
          ? targetProject.sections.filter((s) => s.section_id === activeSectionId)
          : targetProject.sections
      const scopedMarkdown = scopedSections.map((s) => s.content)
      const freshCitations = renderProjectCitations({
        style,
        sectionsMarkdown: scopedMarkdown,
        references: targetProject.references,
        locators: targetProject.locators,
      })

      // 严格按导出范围内实际引用的 pref_id 过滤参考文献
      const projectPrefSet = new Set(targetProject.references.map((r) => r.pref_id))
      const citedPrefSet = new Set<string>()
      for (const md of scopedMarkdown) {
        for (const m of md.matchAll(citeMarkerRegex())) {
          if (projectPrefSet.has(m[1])) citedPrefSet.add(m[1])
        }
      }
      const strictBibliography = freshCitations.bibliography.filter(
        (b) => b.pref_id && citedPrefSet.has(b.pref_id),
      )

      const res = await apiClient.exportDocx(targetProject.project_id, {
        expected_project_revision: targetProject.project_revision,
        csl_style: style,
        section_ids: exportScope === 'section' && activeSectionId ? [activeSectionId] : undefined,
        citation_clusters: freshCitations.exportClusters,
        bibliography: strictBibliography,
      })

      setExportResult(res)
      const scopeTag = exportScope === 'section' ? '_section' : ''
      await apiClient.downloadExportBlob(
        res.download_url,
        `${targetProject.title}${scopeTag}_rev${res.project_revision}.docx`,
      )
      setStatusMsg({
        type: 'ok',
        text: `DOCX 导出成功（${exportScope === 'section' ? '仅当前章节' : '整项目'} · 引用 ${strictBibliography.length} 篇 · project_revision = v${res.project_revision}）`,
      })
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setStatusMsg({
          type: 'error',
          text: `导出被后端防过期机制拦截 (409)：${err.message}，正在为您刷新最新状态...`,
        })
        const latest = await apiClient.getProject(targetProject.project_id)
        applyOpenedProject(latest, activeSectionId)
      } else {
        setStatusMsg({
          type: 'error',
          text: err instanceof Error ? err.message : '导出 DOCX 失败',
        })
      }
    } finally {
      setBusy(false)
    }
  }

  const parsedPdfCount = useMemo(
    () => (project?.references ?? []).filter((r) => r.pdf_doc?.parse_status === 'parsed').length,
    [project?.references],
  )

  return (
    <div className="pp-shell">
      {/* 隐藏本地 PDF 文件选择器 */}
      <input
        ref={bindPdfInputRef}
        type="file"
        accept=".pdf,application/pdf"
        style={{ display: 'none' }}
        onChange={(e) => void handleBindPdfFileChange(e)}
      />
      <input
        ref={importPdfInputRef}
        type="file"
        accept=".pdf,application/pdf"
        style={{ display: 'none' }}
        onChange={(e) => void handleImportNewPdfChange(e)}
      />

      {/* 顶部全局状态栏 */}
      <header className="pp-topbar">
        <div className="pp-brand">
          <span className="pp-logo">CitePeg · 引锚</span>
          <span className="pp-badge-version">v1.1.1</span>
        </div>

        <div className="pp-project-bar">
          <label htmlFor="project-select">当前项目：</label>
          <select
            id="project-select"
            value={project?.project_id ?? ''}
            onChange={(e) => void refreshProjectListAndOpen(e.target.value)}
            disabled={busy}
          >
            {projects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.title} (rev #{p.project_revision})
              </option>
            ))}
          </select>
          <button
            type="button"
            className="pp-btn pp-btn-secondary"
            onClick={() => void handleCreateProject(false)}
            disabled={busy}
          >
            + 新建空白项目
          </button>
          <button
            type="button"
            className="pp-btn pp-btn-secondary"
            onClick={() => void handleCreateProject(true)}
            disabled={busy}
          >
            + 新建示例项目
          </button>
        </div>

        <div className="pp-revision-area">
          <button
            type="button"
            className={`pp-byok-trigger-btn ${byokStatus?.configured ? 'configured' : 'unconfigured'}`}
            onClick={() => void handleOpenByokModal()}
            title="配置独立外置存储的 OpenAI 兼容模型接口（严禁落入项目 SQLite 库）"
          >
            <span className="pp-byok-dot" />
            AI 模型设置 (BYOK)
          </button>
          {project && (
            <span className="pp-rev-pill" title="项目级全局修订号（正文/文献/PDF/页码/排序/样式改动均递增）">
              project_revision: <strong>v{project.project_revision}</strong>
            </span>
          )}
          <button
            type="button"
            className="pp-about-trigger-btn"
            onClick={() => setShowAboutModal(true)}
            title="查看 CitePeg · 引锚 版本信息与开源许可声明"
          >
            关于 / 开源许可
          </button>
          <span
            className={`pp-dirty-indicator ${
              backendStatus === 'error'
                ? 'disconnected'
                : backendStatus === 'loading'
                  ? 'loading'
                  : isDirty
                    ? 'dirty'
                    : 'clean'
            }`}
          >
            {backendStatus === 'error'
              ? '✕ 未连接后端 / 未同步'
              : backendStatus === 'loading'
                ? '… 正在连接 SQLite'
                : isDirty
                  ? '● 未保存修改'
                  : '✓ 已同步 SQLite'}
          </span>
        </div>
      </header>

      {statusMsg && (
        <div className={`pp-banner pp-banner-${statusMsg.type}`}>
          <span>{statusMsg.text}</span>
          <button type="button" onClick={() => setStatusMsg(null)}>
            ×
          </button>
        </div>
      )}

      {/* 三栏主工作台 */}
      <main className="pp-workspace">
        {/* 左栏：章节列表与项目文献列表（含 PDF 导入绑定与双页码校正入口） */}
        <aside className="pp-sidebar-left">
          <section className="pp-panel">
            <div className="pp-panel-header">
              <h3>论文大纲章节</h3>
              <button
                type="button"
                className="pp-btn pp-btn-xs"
                onClick={() => void handleAddSection()}
                disabled={busy || !project}
              >
                + 新增章节
              </button>
            </div>
            <ul className="pp-section-list">
              {project?.sections.map((sec, idx) => (
                <li
                  key={sec.section_id}
                  className={sec.section_id === activeSectionId ? 'active' : ''}
                >
                  <button
                    type="button"
                    className="pp-sec-item-btn"
                    onClick={() => void handleSwitchSection(sec.section_id)}
                  >
                    <span className="pp-sec-title">{sec.title}</span>
                    <span className="pp-sec-ver">v{sec.version}</span>
                  </button>
                  <div className="pp-sec-order-btns">
                    <button
                      type="button"
                      title="上移章节"
                      disabled={idx === 0 || busy}
                      onClick={() => void handleMoveSection(idx, -1)}
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      title="下移章节"
                      disabled={idx === project.sections.length - 1 || busy}
                      onClick={() => void handleMoveSection(idx, 1)}
                    >
                      ↓
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </section>

          <section className="pp-panel pp-panel-grow">
            <div className="pp-panel-header">
              <h3>
                项目文献库 ({project?.references.length ?? 0} · 已解析 {parsedPdfCount})
              </h3>
              <div className="pp-inline-actions">
                <button
                  type="button"
                  className="pp-btn pp-btn-xs pp-btn-xs-primary"
                  onClick={() => {
                    if (importPdfInputRef.current) {
                      importPdfInputRef.current.value = ''
                      importPdfInputRef.current.click()
                    }
                  }}
                  disabled={busy || !project}
                  title="选择本地 PDF 自动创建文献条目并执行双栏解析"
                >
                  + 导入 PDF
                </button>
                <button
                  type="button"
                  className="pp-btn pp-btn-xs"
                  onClick={() => setShowAddRef((v) => !v)}
                  disabled={!project}
                >
                  {showAddRef ? '收起' : '+ 手动录入'}
                </button>
              </div>
            </div>

            {showAddRef && (
              <form className="pp-add-ref-form" onSubmit={(e) => void handleAddReference(e)}>
                <div className="pp-form-row">
                  <select
                    value={newRefType}
                    onChange={(e) => setNewRefType(e.target.value)}
                    aria-label="文献类型"
                  >
                    <option value="article-journal">期刊论文 [J]</option>
                    <option value="book">图书/教材 [M]</option>
                    <option value="thesis">学位论文 [D]</option>
                    <option value="paper-conference">会议论文 [C]</option>
                    <option value="report">报告 [R]</option>
                    <option value="standard">标准 [S]</option>
                  </select>
                  <select
                    value={newRefLang}
                    onChange={(e) => setNewRefLang(e.target.value as 'zh-CN' | 'en-US')}
                  >
                    <option value="zh-CN">中文 (zh-CN)</option>
                    <option value="en-US">英文 (en-US)</option>
                  </select>
                </div>
                <input
                  type="text"
                  placeholder="文献题名 / 书名（必填）"
                  value={newRefTitle}
                  onChange={(e) => setNewRefTitle(e.target.value)}
                  required
                />
                <div className="pp-form-row">
                  <input
                    type="text"
                    placeholder="第一作者姓 (如: 单 / Smith)"
                    value={newRefAuthorFamily}
                    onChange={(e) => setNewRefAuthorFamily(e.target.value)}
                  />
                  <input
                    type="text"
                    placeholder="名 (如: 一 / John)"
                    value={newRefAuthorGiven}
                    onChange={(e) => setNewRefAuthorGiven(e.target.value)}
                  />
                </div>
                <div className="pp-form-row">
                  <input
                    type="text"
                    placeholder="多音字拼音姓覆写 (可选)"
                    value={newRefPinyinFamily}
                    onChange={(e) => setNewRefPinyinFamily(e.target.value)}
                  />
                  <input
                    type="number"
                    placeholder="年份"
                    value={newRefYear}
                    onChange={(e) => setNewRefYear(e.target.value)}
                  />
                </div>
                {newRefType === 'book' ? (
                  <>
                    <div className="pp-form-row">
                      <input
                        type="text"
                        placeholder="主编（多人用逗号分隔）"
                        value={newRefEditorsText}
                        onChange={(e) => setNewRefEditorsText(e.target.value)}
                      />
                      <input
                        type="text"
                        placeholder="版次 (如: 9版)"
                        value={newRefEdition}
                        onChange={(e) => setNewRefEdition(e.target.value)}
                      />
                    </div>
                    <div className="pp-form-row">
                      <input
                        type="text"
                        placeholder="出版地 (如: 北京)"
                        value={newRefPublisherPlace}
                        onChange={(e) => setNewRefPublisherPlace(e.target.value)}
                      />
                      <input
                        type="text"
                        placeholder="出版社"
                        value={newRefPublisher}
                        onChange={(e) => setNewRefPublisher(e.target.value)}
                      />
                    </div>
                    <input
                      type="text"
                      placeholder="ISBN (可选)"
                      value={newRefIsbn}
                      onChange={(e) => setNewRefIsbn(e.target.value)}
                    />
                  </>
                ) : (
                  <input
                    type="text"
                    placeholder="期刊名称 / 会议 / 出版社"
                    value={newRefJournal}
                    onChange={(e) => setNewRefJournal(e.target.value)}
                  />
                )}
                <button type="submit" className="pp-btn pp-btn-primary" disabled={busy}>
                  确认入库
                </button>
              </form>
            )}

            <ul className="pp-ref-list">
              {project?.references.map((ref) => {
                const authorStr =
                  ref.authors
                    .map((a) =>
                      a.literal
                        ? a.literal
                        : ref.language.startsWith('zh')
                          ? `${a.family}${a.given}`
                          : `${a.family} ${a.given}`,
                    )
                    .join(', ') || '佚名'
                const pdfDoc = ref.pdf_doc
                return (
                  <li
                    key={ref.pref_id}
                    className={ref.pref_id === selectedPrefId ? 'selected' : ''}
                    onClick={() => setSelectedPrefId(ref.pref_id)}
                  >
                    <div className="pp-ref-title">
                      <span className="pp-ref-id-tag" style={{ marginRight: 4 }}>
                        {formatRefTypeBadge(ref.ref_type)}
                      </span>
                      {ref.title}
                    </div>
                    <div className="pp-ref-meta">
                      <span>{authorStr}</span>
                      <span>· {ref.year ?? 'n.d.'}</span>
                      {ref.edition && <span>· {ref.edition}</span>}
                      <span className="pp-ref-id-tag">{ref.pref_id}</span>
                    </div>

                    <div className="pp-ref-pdf-bar">
                      {pdfDoc && pdfDoc.parse_status === 'parsed' ? (
                        <span className="pp-pdf-status parsed" title={pdfDoc.filename}>
                          ✓ PDF {pdfDoc.page_count}页 · {pdfDoc.chunk_count}切片
                          {ref.page_offset != null && (
                            <em>
                              {' '}
                              (偏移 {ref.page_offset >= 0 ? `+${ref.page_offset}` : ref.page_offset})
                            </em>
                          )}
                        </span>
                      ) : (
                        <span className="pp-pdf-status unbound">
                          未绑定 PDF
                          {ref.page_offset != null && (
                            <em>
                              {' '}
                              (偏移 {ref.page_offset >= 0 ? `+${ref.page_offset}` : ref.page_offset})
                            </em>
                          )}
                        </span>
                      )}

                      <div className="pp-ref-pdf-actions">
                        <button
                          type="button"
                          className="pp-btn pp-btn-tiny"
                          disabled={busy}
                          onClick={(e) => handleTriggerBindPdf(ref.pref_id, e)}
                        >
                          {pdfDoc ? '重传 PDF' : '绑定 PDF'}
                        </button>
                        <button
                          type="button"
                          className="pp-btn pp-btn-tiny pp-btn-tiny-outline"
                          disabled={busy}
                          onClick={(e) => handleOpenEditRefModal(ref.pref_id, e)}
                        >
                          编辑元数据
                        </button>
                        <button
                          type="button"
                          className="pp-btn pp-btn-tiny pp-btn-tiny-outline"
                          disabled={busy}
                          onClick={(e) => void handleOpenPageMappingModal(ref.pref_id, ref.title, e)}
                        >
                          页码校正
                        </button>
                      </div>
                    </div>
                  </li>
                )
              })}
            </ul>
          </section>
        </aside>

        {/* 中栏：CodeMirror 6 编辑器 + 实时参考文献预览 */}
        <section className="pp-editor-column">
          <div className="pp-editor-toolbar">
            <input
              type="text"
              className="pp-section-title-input"
              value={draftTitle}
              onChange={(e) => {
                setDraftTitle(e.target.value)
                setIsDirty(true)
              }}
              placeholder="章节标题"
            />
            <div className="pp-toolbar-actions">
              <button
                type="button"
                className="pp-btn pp-btn-accent pp-btn-sm"
                onClick={handleTriggerAiFromToolbar}
                disabled={!project || !activeSection}
                title="捕获当前划词选区或光标位置上下文，在右侧独立 Draft Buffer 触发本地证据溯源 AI 流式写作"
              >
                ✨ AI 写作（划词/光标）
              </button>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => {
                  if (editorViewRef.current) {
                    insertMarkdownTableAtCursor(editorViewRef.current)
                    setIsDirty(true)
                  }
                }}
              >
                + 插入三线表
              </button>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => {
                  if (editorViewRef.current) {
                    insertBlockFormulaAtCursor(editorViewRef.current)
                    setIsDirty(true)
                  }
                }}
              >
                + 插入公式
              </button>
              <button
                type="button"
                className="pp-btn pp-btn-primary pp-btn-sm"
                onClick={() => void handleSaveSection()}
                disabled={busy || !project || !activeSection}
              >
                保存至 SQLite (Ctrl+S)
              </button>
            </div>
          </div>

          <div className="pp-editor-body">
            {project && activeSection ? (
              <CodeMirrorEditor
                sectionKey={`${project.project_id}::${activeSection.section_id}`}
                value={draftContent}
                pillMeta={pillMeta}
                onChange={(nextVal) => {
                  setDraftContent(nextVal)
                  setIsDirty(true)
                }}
                onSaveShortcut={() => void handleSaveSection()}
                onPillClick={handlePillClick}
                onLocatorClone={handleLocatorClone}
                editorViewRef={editorViewRef}
              />
            ) : (
              <div className="pp-empty-placeholder">正在加载编辑器...</div>
            )}
          </div>

          <div className="pp-bib-preview">
            <div className="pp-bib-header">
              <strong>
                实时参考文献列表预览（前端 citeproc-js 黑盒渲染 ·{' '}
                {project?.csl_style === 'apa-7th' ? 'APA 7th' : 'GB/T 7714-2025'}）
              </strong>
              <span>共 {citationRenderOutput.bibliography.length} 条被引用文献</span>
            </div>
            {citationRenderOutput.bibliography.length === 0 ? (
              <p className="pp-muted">正文中尚未插入任何动态引用胶囊。</p>
            ) : (
              <ol
                className={`pp-bib-items ${project?.csl_style === 'apa-7th' ? 'apa' : 'gb'}`}
              >
                {citationRenderOutput.bibliography.map((item, idx) => (
                  <li key={item.pref_id ?? idx}>{item.text}</li>
                ))}
              </ol>
            )}
          </div>
        </section>

        {/* 右栏：CSL 样式常驻切换 + 「本地检索 (M2)」与「手动引用 & DOCX 导出 (M1)」双模式面板 */}
        <aside className="pp-sidebar-right">
          <section className="pp-panel">
            <div className="pp-panel-header">
              <h3>引用国标 / 国际样式</h3>
            </div>
            <div className="pp-style-toggle">
              <button
                type="button"
                className={`pp-btn pp-btn-sm ${project?.csl_style === 'gb7714-2025' ? 'pp-btn-primary' : 'pp-btn-secondary'}`}
                onClick={() => void handleSwitchCslStyle('gb7714-2025')}
                disabled={busy || !project}
              >
                GB/T 7714-2025
              </button>
              <button
                type="button"
                className={`pp-btn pp-btn-sm ${project?.csl_style === 'apa-7th' ? 'pp-btn-primary' : 'pp-btn-secondary'}`}
                onClick={() => void handleSwitchCslStyle('apa-7th')}
                disabled={busy || !project}
              >
                APA 7th
              </button>
            </div>

            <div className="pp-right-tabs pp-right-tabs-3" role="tablist">
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === 'search'}
                className={`pp-tab-btn ${rightTab === 'search' ? 'active' : ''}`}
                onClick={() => setRightTab('search')}
              >
                本地检索 ({parsedPdfCount})
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === 'ai_write'}
                className={`pp-tab-btn ${rightTab === 'ai_write' ? 'active' : ''}`}
                onClick={() => {
                  if (!aiAnchor) captureEditorAnchor()
                  setRightTab('ai_write')
                }}
              >
                AI 写作{aiDraft && !aiDraft.adopted && !aiDraft.dismissed ? ' ●' : ''}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === 'cite_export'}
                className={`pp-tab-btn ${rightTab === 'cite_export' ? 'active' : ''}`}
                onClick={() => setRightTab('cite_export')}
              >
                引用与导出
              </button>
            </div>
          </section>

          {focusedOccId && mergedLocatorsMap[focusedOccId] && (
            <section className="pp-panel pp-locator-card">
              <div className="pp-panel-header">
                <h3>编辑胶囊定位器 #{focusedOccId}</h3>
                <button
                  type="button"
                  className="pp-btn pp-btn-tiny"
                  onClick={() => setFocusedOccId('')}
                >
                  收起
                </button>
              </div>
              <div className="pp-dual-page-grid">
                <div className="pp-field">
                  <label>PDF 物理页码</label>
                  <input
                    type="number"
                    min={1}
                    value={editPhysPage}
                    onChange={(e) => setEditPhysPage(e.target.value)}
                    placeholder="仅跳转用"
                  />
                </div>
                <div className="pp-field">
                  <label>实际印刷页码</label>
                  <input
                    type="text"
                    value={editPrintedPage}
                    onChange={(e) => setEditPrintedPage(e.target.value)}
                    placeholder="引文渲染用"
                  />
                </div>
              </div>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-block pp-btn-sm"
                onClick={() => void handleSaveFocusedLocator()}
                disabled={busy}
              >
                更新该胶囊双页码
              </button>
            </section>
          )}

          {rightTab === 'search' ? (
            <section className="pp-panel pp-panel-grow pp-search-panel">
              <div className="pp-panel-header">
                <h3>本地全文检索 (FTS5 + Guarded RRF)</h3>
              </div>

              <form className="pp-search-form" onSubmit={handleSearchSubmit}>
                <div className="pp-search-input-row">
                  <input
                    type="text"
                    placeholder="输入关键词、标准号 (如 GB/T 7714-2025) 或学术概念..."
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                  />
                  <button
                    type="submit"
                    className="pp-btn pp-btn-primary pp-btn-sm"
                    disabled={searching || !project}
                  >
                    {searching ? '检索中...' : '检索'}
                  </button>
                </div>

                <div className="pp-field">
                  <select
                    value={searchScopePrefId}
                    onChange={(e) => setSearchScopePrefId(e.target.value)}
                    aria-label="检索文献范围"
                  >
                    <option value="">范围：当前项目全部已解析 PDF ({parsedPdfCount} 篇)</option>
                    {project?.references
                      .filter((r) => r.pdf_doc?.parse_status === 'parsed')
                      .map((r) => (
                        <option key={r.pref_id} value={r.pref_id}>
                          限定：{r.title}
                        </option>
                      ))}
                  </select>
                </div>

                {parsedPdfCount === 0 && (
                  <div className="pp-zero-pdf-hint" role="note">
                    当前项目尚无已解析 PDF：示例文献仅含书目元数据，请点击左侧「+ 导入 PDF」或为已有文献绑定原生文本 PDF 后再执行本地证据检索。
                  </div>
                )}

                {/* 隐私提示与独立查询扩展开关（默认关闭，绝不静默外发搜索词） */}
                <div className="pp-privacy-box">
                  <label className="pp-switch-row">
                    <input
                      type="checkbox"
                      checked={enableQueryExpansion}
                      onChange={(e) => setEnableQueryExpansion(e.target.checked)}
                    />
                    <span>启用查询扩展（覆盖率自适应 Guarded RRF）</span>
                  </label>

                  {enableQueryExpansion && (
                    <div className="pp-expander-select-row">
                      <label htmlFor="expander-provider-sel">扩展源：</label>
                      <select
                        id="expander-provider-sel"
                        value={expanderProvider}
                        onChange={(e) => setExpanderProvider(e.target.value as ExpanderProviderDto)}
                      >
                        <option value="byok">AI 模型扩展（BYOK 统一安全适配层）</option>
                        <option value="local_academic">本地学术同义词库（离线零外发）</option>
                        <option value="custom_http">自定义异步 HTTP 扩展服务</option>
                      </select>
                    </div>
                  )}

                  {enableQueryExpansion && expanderProvider === 'byok' && (
                    <div className="pp-byok-inline-hint">
                      <span>
                        {byokStatus?.configured
                          ? `当前模型：${byokStatus.model} (${byokStatus.is_loopback ? '本机直连' : '远程 HTTPS'})`
                          : '尚未配置 BYOK 模型服务（检索将自动回退本地基础检索）'}
                      </span>
                      <button
                        type="button"
                        className="pp-btn pp-btn-tiny pp-btn-tiny-outline"
                        onClick={() => void handleOpenByokModal()}
                      >
                        {byokStatus?.configured ? '修改配置' : '立即配置'}
                      </button>
                    </div>
                  )}

                  <p className="pp-privacy-note">
                    {!enableQueryExpansion
                      ? '隐私保护已开启：默认关闭查询扩展，纯本地 SQLite FTS5 离线运行，不外发任何搜索词。'
                      : expanderProvider === 'local_academic'
                        ? '当前使用内置本地学术词库进行双通道 RRF 融合，零网络请求、不上传任何内容。'
                        : '隐私提示：开启 AI 查询扩展仅将当前检索提问词发送至所选模型服务（绝不上传本地 PDF 原文），耗时较长时先展示基础结果且绝不在阅读中自动重排。'}
                  </p>
                </div>
              </form>

              {searchResult ? (
                <div className="pp-search-results-wrap">
                  <div className="pp-search-status-bar">
                    <div className="pp-search-badges">
                      <span
                        className={`pp-tier-badge tier-${searchResult.retrieval_tier.toLowerCase()}`}
                        title="M3-B 检索分级状态（Top-5 原始词单切片 IDF 覆盖率 >= 0.75 为 STRONG，有候选但 < 0.75 为 WEAK，无候选为 NONE）"
                      >
                        {searchResult.retrieval_tier === 'STRONG'
                          ? '强匹配 (STRONG)'
                          : searchResult.retrieval_tier === 'WEAK'
                            ? '可能匹配 (WEAK)'
                            : '无匹配 (NONE)'}
                      </span>
                      {searchResult.search_mode === 'basic' ? (
                        <span className="pp-mode-badge basic" title={searchResult.fallback_reason ?? ''}>
                          基础检索
                        </span>
                      ) : (
                        <span className="pp-mode-badge expanded">
                          扩展检索 ·{' '}
                          {searchResult.fusion_mode === 'precision_guard_rrf'
                            ? '精确护栏'
                            : '语义搭救'}
                        </span>
                      )}
                      {stagedSearch.expandingInBackground && (
                        <span className="pp-expanding-pill">AI 扩展计算中…</span>
                      )}
                      {searchResult.degraded && searchResult.fallback_reason && (
                        <span className="pp-fallback-tag">
                          已回退本地 FTS5 ({searchResult.fallback_reason})
                        </span>
                      )}
                      {searchResult.cache_hit && <span className="pp-cache-tag">缓存命中</span>}
                    </div>
                    <span className="pp-search-timing">
                      命中 {searchResult.matched_doc_count} 篇文献 · {searchResult.hits.length} 条段落 ·{' '}
                      {searchResult.total_ms.toFixed(1)} ms
                    </span>
                  </div>

                  {searchResult.hits.length > 0 && (
                    <div className="pp-search-to-ai-bar">
                      <span>
                        {searchResult.retrieval_tier === 'WEAK'
                          ? '提示：当前为「可能匹配」候选结果，未隐藏任何切片；可交由 AI 写作核验论点支撑度。'
                          : '可将当前检索到的本地文献证据一并带入 AI 流式写作。'}
                      </span>
                      <button
                        type="button"
                        className="pp-btn pp-btn-tiny pp-btn-xs-primary"
                        onClick={handleSendSearchContextToAi}
                      >
                        带证据去 AI 写作 →
                      </button>
                    </div>
                  )}

                  {/* 防阅读中重排手动确认条：慢扩展返回后绝不自动跳变当前列表，仅由用户手动点击应用 */}
                  {pendingExpandedResult && (
                    <div className="pp-pending-expansion-bar" role="status">
                      <div className="pp-pending-exp-info">
                        <strong>AI 扩展结果已就绪</strong>
                        <span>
                          （共 {pendingExpandedResult.hits.length} 条 ·{' '}
                          {pendingExpandedResult.fusion_mode === 'precision_guard_rrf'
                            ? '精确护栏'
                            : '语义搭救'}
                          {pendingExpandedResult.expanded_terms.length > 0
                            ? ` · 扩展词: ${pendingExpandedResult.expanded_terms.slice(0, 3).join(' / ')}`
                            : ''}
                          ）为防止阅读跳变未自动重排
                        </span>
                      </div>
                      <div className="pp-pending-exp-actions">
                        <button
                          type="button"
                          className="pp-btn pp-btn-xs pp-btn-xs-primary"
                          onClick={() => searchControllerRef.current?.applyPendingExpansion()}
                        >
                          应用扩展结果
                        </button>
                        <button
                          type="button"
                          className="pp-btn pp-btn-tiny"
                          onClick={() => searchControllerRef.current?.dismissPendingExpansion()}
                        >
                          忽略
                        </button>
                      </div>
                    </div>
                  )}

                  {searchResult.expanded_terms.length > 0 && (
                    <div className="pp-exp-terms">
                      <span>扩展词：</span>
                      {searchResult.expanded_terms.map((t, i) => (
                        <code key={i}>{t}</code>
                      ))}
                    </div>
                  )}

                  {searchResult.hits.length === 0 ? (
                    <p className="pp-muted">
                      未命中相关切片。{parsedPdfCount === 0 ? '请先在左侧为文献上传或导入本地 PDF。' : ''}
                    </p>
                  ) : (
                    <ul className="pp-hit-list">
                      {searchResult.hits.map((hit) => (
                        <li key={hit.chunk_id} className={`pp-hit-card hit-tier-${hit.hit_tier.toLowerCase()}`}>
                          <div className="pp-hit-top">
                            <span className="pp-hit-ref-title" title={hit.ref_title}>
                              {hit.ref_title} {hit.ref_year ? `(${hit.ref_year})` : ''}
                            </span>
                            {hit.hit_tier === 'WEAK' ? (
                              <span className="pp-hit-tier-tag weak" title={`原始查询词覆盖率 ${(hit.orig_coverage * 100).toFixed(0)}% (< 75%)`}>
                                可能匹配
                              </span>
                            ) : (
                              <span className="pp-hit-tier-tag strong" title={`原始查询词覆盖率 ${(hit.orig_coverage * 100).toFixed(0)}% (>= 75%)`}>
                                强匹配
                              </span>
                            )}
                          </div>
                          <div className="pp-hit-pages-row">
                            <span className="pp-dual-page-badge">
                              PDF p.{hit.physical_page} /{' '}
                              {hit.printed_page ? (
                                <strong>印刷页 p.{hit.printed_page}</strong>
                              ) : (
                                <em>印刷页未确认</em>
                              )}
                            </span>
                            <button
                              type="button"
                              className="pp-btn pp-btn-xs pp-btn-xs-primary"
                              onClick={() => handleInsertCitationFromSearchHit(hit)}
                              title={
                                hit.printed_page
                                  ? `插入引用并绑定物理页 p.${hit.physical_page} 与印刷页 p.${hit.printed_page}`
                                  : `插入引用并仅记录物理跳转页 p.${hit.physical_page}（印刷页为空，绝不污染引文）`
                              }
                            >
                              + 引用此页
                            </button>
                          </div>
                          <p className="pp-hit-snippet">
                            {hit.highlight_segments.map((seg, sIdx) =>
                              seg.highlighted ? (
                                <mark key={sIdx} className="pp-hl">
                                  {seg.text}
                                </mark>
                              ) : (
                                <span key={sIdx}>{seg.text}</span>
                              ),
                            )}
                          </p>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              ) : (
                <p className="pp-hint">
                  在上方输入关键词检索已导入的学术 PDF 切片，点击命中结果即可一键带双页码插入 CodeMirror 编辑器。
                </p>
              )}
            </section>
          ) : rightTab === 'ai_write' ? (
            <section className="pp-panel pp-panel-grow pp-ai-panel">
              <div className="pp-panel-header">
                <h3>AI 流式写作 & 独立 Draft Buffer</h3>
                <button
                  type="button"
                  className="pp-btn pp-btn-tiny pp-btn-tiny-outline"
                  onClick={() => captureEditorAnchor()}
                  disabled={!project || !activeSection}
                >
                  捕获当前选区/光标
                </button>
              </div>

              <div className="pp-ai-anchor-card">
                <div className="pp-ai-anchor-head">
                  <strong>
                    {aiAnchor && aiAnchor.selected_text.length > 0
                      ? `划词替换锚点（已选 ${aiAnchor.selected_text.length} 字）`
                      : '光标插入锚点（在当前光标处插入）'}
                  </strong>
                  <span>
                    {aiAnchor?.at_start ? '[章节起始] ' : ''}
                    {aiAnchor?.at_end ? '[章节末尾]' : ''}
                  </span>
                </div>
                <div className="pp-ai-anchor-preview">
                  {aiAnchor ? (
                    aiAnchor.selected_text ? (
                      <span>
                        “{aiAnchor.selected_text.slice(0, 96)}
                        {aiAnchor.selected_text.length > 96 ? '…' : ''}”
                      </span>
                    ) : (
                      <span className="pp-muted">
                        …{aiAnchor.prefix_context.slice(-22)}
                        <strong className="pp-cursor-mark">│光标│</strong>
                        {aiAnchor.suffix_context.slice(0, 22)}…
                      </span>
                    )
                  ) : (
                    <span className="pp-muted">点击上方「捕获当前选区/光标」或工具栏「✨ AI 写作」锁定写入位置</span>
                  )}
                </div>
              </div>

              <form className="pp-ai-form" onSubmit={(e) => void handleStartAiGenerate(e)}>
                <div className="pp-field">
                  <label htmlFor="ai-prompt-input">写作/润色指令：</label>
                  <textarea
                    id="ai-prompt-input"
                    rows={3}
                    value={aiPrompt}
                    onChange={(e) => setAiPrompt(e.target.value)}
                    placeholder="输入论点撰写、文献综述或段落学术化改写要求..."
                    required
                  />
                </div>

                <div className="pp-privacy-box">
                  <label className="pp-switch-row">
                    <input
                      type="checkbox"
                      checked={aiUseLocalEvidence}
                      onChange={(e) => setAiUseLocalEvidence(e.target.checked)}
                    />
                    <span>附带本地检索证据（STRONG + WEAK 均交由 LLM 判别）</span>
                  </label>

                  {aiUseLocalEvidence && (
                    <>
                      <input
                        type="text"
                        className="pp-ai-query-input"
                        value={aiRetrievalQuery}
                        onChange={(e) => setAiRetrievalQuery(e.target.value)}
                        placeholder="可选：指定检索证据关键词（留空自动提取核心词）"
                      />
                      <div className="pp-form-row" style={{ marginTop: 4 }}>
                        <select
                          value={aiTopKEvidences}
                          onChange={(e) => setAiTopKEvidences(Number.parseInt(e.target.value, 10) || 8)}
                          aria-label="证据切片上限"
                        >
                          <option value={5}>最多 5 条切片</option>
                          <option value={8}>最多 8 条切片</option>
                          <option value={12}>最多 12 条切片</option>
                          <option value={16}>最多 16 条切片（综述）</option>
                        </select>
                      </div>
                      <textarea
                        rows={2}
                        className="pp-ai-query-input"
                        style={{ marginTop: 4 }}
                        value={aiOutlineText}
                        onChange={(e) => setAiOutlineText(e.target.value)}
                        placeholder="可选：综述多小节分轮检索（每行一个小节标题，最多 8 个）"
                      />
                      <label className="pp-switch-row pp-switch-sub">
                        <input
                          type="checkbox"
                          checked={aiEnableExpansion}
                          onChange={(e) => setAiEnableExpansion(e.target.checked)}
                        />
                        <span>同时启用 Guarded RRF 查询扩展</span>
                      </label>
                    </>
                  )}
                </div>

                <button
                  type="submit"
                  className="pp-btn pp-btn-primary pp-btn-block"
                  disabled={
                    !project ||
                    !activeSection ||
                    !aiPrompt.trim() ||
                    aiStreaming ||
                    aiDraft?.status === 'running'
                  }
                >
                  {aiStreaming || aiDraft?.status === 'running'
                    ? '后台正在流式生成中...'
                    : '开始流式生成至 Draft Buffer'}
                </button>
              </form>

              {aiDraft && !aiDraft.adopted && !aiDraft.dismissed ? (
                <div className="pp-draft-buffer-card">
                  <div className="pp-draft-header">
                    <div className="pp-search-badges">
                      <span className={`pp-draft-status status-${aiDraft.status}`}>
                        {aiDraft.status === 'running'
                          ? aiStreaming
                            ? `流式输出中 (seq #${aiDraft.seq})`
                            : `前端已断连 · 后台运行中 (seq #${aiDraft.seq})`
                          : aiDraft.status === 'completed'
                            ? aiDraft.insufficient_evidence
                              ? '已完成 · 证据不足'
                              : `生成完成 (seq #${aiDraft.seq})`
                            : aiDraft.status === 'cancelled'
                              ? `已取消 (seq #${aiDraft.seq})`
                              : '生成失败'}
                      </span>
                      <span className={`pp-tier-badge tier-${aiDraft.retrieval_tier.toLowerCase()}`}>
                        证据分级: {aiDraft.retrieval_tier}
                      </span>
                    </div>
                  </div>

                  {aiDraft.evidences.length > 0 && (
                    <div className="pp-draft-evidences">
                      {aiDraft.evidences.map((ev) => (
                        <span
                          key={ev.ev_id}
                          className={`pp-ev-chip tier-${ev.hit_tier.toLowerCase()}`}
                          title={`${ev.ref_title} | PDF p.${ev.physical_page} / ${ev.printed_page ? `印刷页 p.${ev.printed_page}` : '印刷页未确认'}`}
                        >
                          <strong>[{ev.ev_id}]</strong>{' '}
                          {ev.hit_tier === 'WEAK' ? '可能匹配 · ' : ''}
                          {ev.ref_title.slice(0, 14)}
                          {ev.ref_title.length > 14 ? '…' : ''} (PDF p.{ev.physical_page}
                          {ev.printed_page ? `/印p.${ev.printed_page}` : ''})
                        </span>
                      ))}
                    </div>
                  )}

                  {aiDraft.overlap_warning && !aiDraft.insufficient_evidence && (
                    <div className="pp-insufficient-guidance" role="status">
                      <strong>局部重合度 / 查重风险提示</strong>
                      <p>{aiDraft.overlap_warning}</p>
                    </div>
                  )}

                  {aiDraft.insufficient_evidence && (
                    <div className="pp-insufficient-guidance" role="status">
                      <strong>本地文献证据不足（非 API Key / 网络故障）· 已拦截引用生成</strong>
                      <p>
                        {aiDraft.missing_evidence_guidance ||
                          '当前项目文献库缺少支撑该论点的实证文献。建议导入相关论文/教材 PDF，或在上方「检索证据关键词」手动填入 2～4 个核心术语后重试。'}
                      </p>
                    </div>
                  )}

                  {aiDraft.status === 'failed' && aiDraft.error_detail && (
                    <div className="pp-draft-error-box" role="alert">
                      <strong>模型配置 / API Key / 网络请求失败（非证据不足）：</strong>
                      <span>{aiDraft.error_detail}</span>
                      <div style={{ marginTop: 4, fontSize: 11, opacity: 0.9 }}>
                        请点击右上角「AI 模型设置 (BYOK)」检查 Base URL、模型 ID/Endpoint 是否已开通、API Key 是否正确以及网络连接/代理设置。
                      </div>
                    </div>
                  )}

                  <div className="pp-draft-content-box" aria-label="独立 Draft Buffer 预览">
                    {aiDraft.draft_text ? (
                      <pre className="pp-draft-pre">{aiDraft.draft_text}</pre>
                    ) : (
                      <span className="pp-muted">正在等待模型首包流式响应…</span>
                    )}
                  </div>

                  <div className="pp-draft-actions">
                    {aiDraft.status === 'running' ? (
                      <>
                        {aiStreaming ? (
                          <button
                            type="button"
                            className="pp-btn pp-btn-secondary pp-btn-sm"
                            onClick={handleDisconnectAiStreamOnly}
                            title="仅断开浏览器 fetch 流（后台任务继续运行，可测试 seq 原子快照无 offset 续传）"
                          >
                            断开流
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="pp-btn pp-btn-primary pp-btn-sm"
                            onClick={handleResumeAiStream}
                          >
                            断线续传 (seq)
                          </button>
                        )}
                        <button
                          type="button"
                          className="pp-btn pp-btn-danger pp-btn-sm"
                          disabled={aiActionBusy}
                          onClick={() => void handleCancelAiTask()}
                        >
                          取消生成
                        </button>
                      </>
                    ) : (
                      <>
                        {aiDraft.status === 'completed' && !aiDraft.insufficient_evidence && (
                          <button
                            type="button"
                            className="pp-btn pp-btn-accent pp-btn-sm"
                            disabled={aiActionBusy || !aiDraft.draft_text.trim()}
                            onClick={() => void handleAdoptAiDraft(false)}
                          >
                            ✓ 采纳到正文
                          </button>
                        )}
                        {aiDraft.status === 'cancelled' &&
                          !aiDraft.insufficient_evidence &&
                          aiDraft.draft_text.trim().length > 0 && (
                            <button
                              type="button"
                              className="pp-btn pp-btn-secondary pp-btn-sm"
                              disabled={aiActionBusy}
                              onClick={() => void handleAdoptAiDraft(true)}
                            >
                              确认采纳半截草稿
                            </button>
                          )}
                        <button
                          type="button"
                          className="pp-btn pp-btn-secondary pp-btn-sm"
                          disabled={aiActionBusy}
                          onClick={() => void handleDismissAiDraft()}
                        >
                          丢弃草稿
                        </button>
                      </>
                    )}
                  </div>
                </div>
              ) : (
                <p className="pp-hint">
                  隔离保护：流式生成全程仅写入此处的独立 Draft Buffer，<strong>绝不直接覆盖编辑器正文，且绝不递增 project_revision</strong>；仅在点击「采纳到正文」通过选区冲突与引用完整性校验后，在单个短事务内转正 <code>[@ev:E001]</code> 并递增一次修订号。
                </p>
              )}
            </section>
          ) : (
            <>
              <section className="pp-panel">
                <h3>在光标处手动插入动态引用</h3>
                <div className="pp-field">
                  <label htmlFor="cite-ref-select">选择项目文献：</label>
                  <select
                    id="cite-ref-select"
                    value={selectedPrefId}
                    onChange={(e) => setSelectedPrefId(e.target.value)}
                  >
                    {project?.references.map((r) => (
                      <option key={r.pref_id} value={r.pref_id}>
                        {r.title} ({r.year ?? 'n.d.'})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="pp-dual-page-grid">
                  <div className="pp-field">
                    <label htmlFor="ins-phys-page">PDF 物理页码（跳转用）</label>
                    <input
                      id="ins-phys-page"
                      type="number"
                      min={1}
                      placeholder="如: 27（不进引文）"
                      value={insertPhysPage}
                      onChange={(e) => setInsertPhysPage(e.target.value)}
                    />
                  </div>
                  <div className="pp-field">
                    <label htmlFor="ins-printed-page">印刷页码（引文输出用）</label>
                    <input
                      id="ins-printed-page"
                      type="text"
                      placeholder="如: 15 或 102-105"
                      value={insertPrintedPage}
                      onChange={(e) => setInsertPrintedPage(e.target.value)}
                    />
                  </div>
                </div>
                <p className="pp-hint">
                  架构红线保护：物理页码与印刷页码严格解耦，留空印刷页码时绝不静默将物理页码写入引文。
                </p>
                <button
                  type="button"
                  className="pp-btn pp-btn-primary pp-btn-block"
                  onClick={handleInsertCitation}
                  disabled={!project || !selectedPrefId}
                >
                  + 插入动态引用胶囊
                </button>
              </section>

              <section className="pp-panel pp-panel-grow">
                <h3>导出学术 DOCX（含 WPS 修复）</h3>
                <div className="pp-field">
                  <label htmlFor="export-scope-select">导出范围（严格隔离参考文献）：</label>
                  <select
                    id="export-scope-select"
                    value={exportScope}
                    onChange={(e) => setExportScope(e.target.value as 'project' | 'section')}
                  >
                    <option value="project">整项目（仅含项目内实际被引用的文献）</option>
                    <option value="section">仅当前章节（仅含本章节实际被引用的文献）</option>
                  </select>
                </div>
                <p className="pp-hint">
                  前端提交预渲染引文片段 + 严格过滤后的参考文献 + <code>project_revision</code>，后端强校验版本与引用范围后生成含显式三线表边框的 Word 文档与结构化报告。
                </p>
                <button
                  type="button"
                  className="pp-btn pp-btn-accent pp-btn-block"
                  onClick={() => void handleExportDocx()}
                  disabled={busy || !project}
                >
                  导出 DOCX 并校验版本
                </button>

                {exportResult && (
                  <div className="pp-export-report">
                    <div className="pp-report-title">
                      <strong>export_report.json 摘要</strong>
                      <span>rev v{exportResult.project_revision}</span>
                    </div>
                    <div className="pp-report-stats">
                      <span>渲染引文簇：{exportResult.export_report.summary.citations_rendered_count}</span>
                      <span>参考文献：{exportResult.export_report.summary.bibliography_count}</span>
                      <span>LaTeX 源码保留：{exportResult.export_report.summary.latex_items}</span>
                      <span>提示/降级项：{exportResult.export_report.summary.total_issues}</span>
                    </div>
                    <div className="pp-report-path" title={exportResult.docx_path}>
                      输出文件：{exportResult.docx_path}
                    </div>
                    {exportResult.export_report.items.length > 0 && (
                      <ul className="pp-report-issues">
                        {exportResult.export_report.items.map((it, idx) => (
                          <li key={idx} className={`lvl-${it.level}`}>
                            <strong>[{it.level.toUpperCase()}]</strong> 第 {it.line} 行 ({it.element}):{' '}
                            {it.detail}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </section>
            </>
          )}
        </aside>
      </main>

      {/* Milestone 3-A: 轻量 BYOK 安全配置与连通性测试弹窗 */}
      {showByokModal && (
        <div className="pp-modal-backdrop" onClick={() => setShowByokModal(false)}>
          <div className="pp-modal-card pp-byok-modal" onClick={(e) => e.stopPropagation()}>
            <div className="pp-modal-header">
              <div>
                <h3>AI 模型服务配置（BYOK 安全适配层）</h3>
                <p className="pp-hint">
                  安全边界：凭据独立加密保存在外置数据目录（<code>byok/provider_config.json</code>），
                  <strong>严禁写入项目 SQLite 数据库</strong>，确保未来项目 ZIP 导出零密钥泄露。本机{' '}
                  <code>localhost / 127.0.0.1 / ::1</code> 允许 <code>HTTP</code> 并自动绕过系统代理；远程服务强制{' '}
                  <code>HTTPS</code> 且禁用重定向。
                </p>
              </div>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => setShowByokModal(false)}
              >
                关闭
              </button>
            </div>

            <form className="pp-byok-form" onSubmit={(e) => void handleSaveByokConfig(e)}>
              <div className="pp-field">
                <label htmlFor="byok-base-url">
                  OpenAI 兼容 Base URL（如本机 Ollama <code>http://127.0.0.1:11434/v1</code> 或云端{' '}
                  <code>https://api.openai.com/v1</code>）：
                </label>
                <input
                  id="byok-base-url"
                  type="text"
                  value={byokBaseUrlInput}
                  onChange={(e) => setByokBaseUrlInput(e.target.value)}
                  placeholder="https://api.example.com/v1 或 http://127.0.0.1:11434/v1"
                  required
                />
              </div>

              {byokStatus?.api_key_needs_reentry && (
                <div className="pp-byok-url-warn" role="alert">
                  <strong>密钥待重新填写：</strong>
                  {byokStatus.api_key_status_message ||
                    '本地保存的 API Key 解密失败，请重新填写并保存；现有项目与 PDF 数据不受影响。'}
                </div>
              )}

              {byokUrlChangedFromSaved && byokStatus?.has_api_key && (
                <div className="pp-byok-url-warn" role="alert">
                  <strong>密钥与 URL 强绑定保护：</strong>检测到 Base URL 已变更。原地址已保存的 API Key
                  绝不会发送给新域名——请在下方输入新服务的 API Key（若切换至本机免密服务，留空保存将自动清除旧密钥）。
                </div>
              )}

              <div className="pp-form-row">
                <div className="pp-field">
                  <label htmlFor="byok-model">模型名称 (Model ID)：</label>
                  <input
                    id="byok-model"
                    type="text"
                    value={byokModelInput}
                    onChange={(e) => setByokModelInput(e.target.value)}
                    placeholder="如 gpt-4o-mini / qwen2.5:7b / deepseek-chat"
                    required
                  />
                </div>

                <div className="pp-field">
                  <label htmlFor="byok-api-key">
                    API Key{' '}
                    {byokStatus?.has_api_key && !byokUrlChangedFromSaved ? (
                      <span className="pp-key-bound-tag">✓ 已加密绑定当前 URL（留空保持不变）</span>
                    ) : (
                      <span className="pp-muted">（本机免密服务可留空）</span>
                    )}
                  </label>
                  <input
                    id="byok-api-key"
                    type="password"
                    autoComplete="off"
                    value={byokApiKeyInput}
                    onChange={(e) => setByokApiKeyInput(e.target.value)}
                    placeholder={
                      byokStatus?.has_api_key && !byokUrlChangedFromSaved
                        ? '已绑定密钥（不回显明文，输入新值可覆盖）'
                        : '输入 sk-...（本机免密可留空）'
                    }
                  />
                </div>
              </div>

              {byokFeedback && (
                <div className={`pp-byok-feedback pp-byok-feedback-${byokFeedback.type}`}>
                  <div>{byokFeedback.text}</div>
                  {byokFeedback.testDetail && (
                    <div className="pp-byok-test-meta">
                      <span>规范化端点：{byokFeedback.testDetail.base_url}</span>
                      <span>
                        重定向跟随：{byokFeedback.testDetail.follow_redirects ? '开启' : '已禁用 (防泄露)'}
                      </span>
                      <span>模型响应：{byokFeedback.testDetail.reply_preview}</span>
                    </div>
                  )}
                </div>
              )}

              <div className="pp-byok-actions">
                <button
                  type="button"
                  className="pp-btn pp-btn-secondary"
                  disabled={byokBusy || !byokBaseUrlInput.trim() || !byokModelInput.trim()}
                  onClick={() => void handleTestByokConnectivity()}
                >
                  {byokBusy ? '测试中...' : '测试连通性'}
                </button>
                <div className="pp-inline-actions">
                  {byokStatus?.configured && (
                    <button
                      type="button"
                      className="pp-btn pp-btn-secondary"
                      disabled={byokBusy}
                      onClick={() => void handleClearByokConfig()}
                    >
                      清空配置
                    </button>
                  )}
                  <button
                    type="submit"
                    className="pp-btn pp-btn-primary"
                    disabled={byokBusy || !byokBaseUrlInput.trim() || !byokModelInput.trim()}
                  >
                    保存 BYOK 配置
                  </button>
                </div>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 双页码偏移与单页印刷页码校正弹窗 */}
      {mappingModal && (
        <div className="pp-modal-backdrop" onClick={() => setMappingModal(null)}>
          <div className="pp-modal-card" onClick={(e) => e.stopPropagation()}>
            <div className="pp-modal-header">
              <div>
                <h3>物理页码 / 印刷页码解耦校正 —《{mappingRefTitle}》</h3>
                <p className="pp-hint">
                  红线保护：物理页码仅用于 PDF 跳转与溯源；印刷页码（<code>printed_page</code>）仅用于引文渲染。未确认页保持为空（<code>null</code>），绝不静默把物理页码写入引文。
                </p>
              </div>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => setMappingModal(null)}
              >
                关闭
              </button>
            </div>

            <div className="pp-offset-bar">
              <label htmlFor="modal-page-offset">
                文献级全局页码偏移量 (<code>printed = physical + page_offset</code>)：
              </label>
              <div className="pp-offset-controls">
                <input
                  id="modal-page-offset"
                  type="number"
                  placeholder="如: 141 或 -12（留空无偏移）"
                  value={mappingOffsetInput}
                  onChange={(e) => setMappingOffsetInput(e.target.value)}
                />
                <button
                  type="button"
                  className="pp-btn pp-btn-primary pp-btn-sm"
                  disabled={busy}
                  onClick={() => void handleApplyGlobalOffset(false)}
                >
                  应用全局偏移
                </button>
                <button
                  type="button"
                  className="pp-btn pp-btn-secondary pp-btn-sm"
                  disabled={busy || mappingModal.page_offset == null}
                  onClick={() => void handleApplyGlobalOffset(true)}
                >
                  清除偏移
                </button>
              </div>
            </div>

            {!mappingModal.pdf_doc ? (
              <p className="pp-muted">
                当前文献尚未绑定本地 PDF 文件（已可预先配置全局 <code>page_offset</code>，绑定 PDF 后将自动按此偏移计算各页印刷页码）。
              </p>
            ) : (
              <div className="pp-mapping-table-wrap">
                <table className="pp-mapping-table">
                  <thead>
                    <tr>
                      <th>PDF 物理页</th>
                      <th>解析提取候选</th>
                      <th>当前生效印刷页</th>
                      <th>单页手动覆写</th>
                    </tr>
                  </thead>
                  <tbody>
                    {mappingModal.pages.map((pg) => (
                      <tr key={pg.physical_page}>
                        <td>
                          <strong>PDF p.{pg.physical_page}</strong>
                        </td>
                        <td>
                          {pg.extracted_printed_page ? (
                            <span className="pp-src-tag">
                              {pg.extracted_source === 'page_label' ? 'PageLabel' : '边缘页码'}:{' '}
                              <code>{pg.extracted_printed_page}</code>
                            </span>
                          ) : (
                            <span className="pp-muted">null (未提取)</span>
                          )}
                        </td>
                        <td>
                          {pg.printed_page ? (
                            <span className="pp-eff-page confirmed">
                              p.{pg.printed_page} <small>({pg.printed_page_source})</small>
                            </span>
                          ) : (
                            <span className="pp-eff-page empty">null（不入引文）</span>
                          )}
                        </td>
                        <td>
                          <div className="pp-override-cell">
                            <input
                              type="text"
                              placeholder="如 iv 或 146"
                              value={manualPageDrafts[pg.physical_page] ?? ''}
                              onChange={(e) =>
                                setManualPageDrafts((prev) => ({
                                  ...prev,
                                  [pg.physical_page]: e.target.value,
                                }))
                              }
                            />
                            <button
                              type="button"
                              className="pp-btn pp-btn-tiny"
                              disabled={busy}
                              onClick={() => void handleSinglePageOverride(pg.physical_page, 'set')}
                            >
                              覆写
                            </button>
                            {pg.has_manual_override && (
                              <button
                                type="button"
                                className="pp-btn pp-btn-tiny pp-btn-tiny-outline"
                                disabled={busy}
                                onClick={() =>
                                  void handleSinglePageOverride(pg.physical_page, 'reset')
                                }
                              >
                                重置
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}

      {/* v1.1.0 可编辑文献元数据卡弹窗 */}
      {editingRefId && (
        <div className="pp-modal-backdrop" onClick={() => setEditingRefId('')}>
          <div className="pp-modal-card" onClick={(e) => e.stopPropagation()}>
            <div className="pp-modal-header">
              <div>
                <h3>编辑文献元数据卡</h3>
                <p className="pp-hint">
                  可修正文献类型（如将误判为 <code>[J]</code> 的教材改为图书 <code>[M]</code>），并补全主编、版次、出版地、出版社、ISBN 等字段。
                </p>
              </div>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => setEditingRefId('')}
              >
                关闭
              </button>
            </div>
            <form className="pp-byok-form" onSubmit={(e) => void handleSaveEditedReference(e)}>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>文献类型</label>
                  <select value={editRefType} onChange={(e) => setEditRefType(e.target.value)}>
                    <option value="article-journal">期刊论文 [J]</option>
                    <option value="book">图书/教材 [M]</option>
                    <option value="chapter">图书析出文献 [M]</option>
                    <option value="thesis">学位论文 [D]</option>
                    <option value="paper-conference">会议论文 [C]</option>
                    <option value="report">报告 [R]</option>
                    <option value="standard">标准 [S]</option>
                    <option value="webpage">电子文献 [EB/OL]</option>
                  </select>
                </div>
                <div className="pp-field">
                  <label>语言</label>
                  <select
                    value={editRefLang}
                    onChange={(e) => setEditRefLang(e.target.value as 'zh-CN' | 'en-US')}
                  >
                    <option value="zh-CN">中文 (zh-CN)</option>
                    <option value="en-US">英文 (en-US)</option>
                  </select>
                </div>
              </div>
              <div className="pp-field">
                <label>题名 / 书名</label>
                <input
                  type="text"
                  value={editRefTitle}
                  onChange={(e) => setEditRefTitle(e.target.value)}
                  required
                />
              </div>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>作者（多人逗号分隔）</label>
                  <input
                    type="text"
                    value={editRefAuthorsText}
                    onChange={(e) => setEditRefAuthorsText(e.target.value)}
                    placeholder="如：张三，李四"
                  />
                </div>
                <div className="pp-field">
                  <label>主编 / 编者（多人逗号分隔）</label>
                  <input
                    type="text"
                    value={editRefEditorsText}
                    onChange={(e) => setEditRefEditorsText(e.target.value)}
                    placeholder="教材/编著主编"
                  />
                </div>
              </div>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>出版年份</label>
                  <input
                    type="number"
                    value={editRefYear}
                    onChange={(e) => setEditRefYear(e.target.value)}
                    placeholder="如：2023"
                  />
                </div>
                <div className="pp-field">
                  <label>版次</label>
                  <input
                    type="text"
                    value={editRefEdition}
                    onChange={(e) => setEditRefEdition(e.target.value)}
                    placeholder="如：9版 / 2nd ed."
                  />
                </div>
              </div>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>出版地</label>
                  <input
                    type="text"
                    value={editRefPublisherPlace}
                    onChange={(e) => setEditRefPublisherPlace(e.target.value)}
                    placeholder="如：北京"
                  />
                </div>
                <div className="pp-field">
                  <label>出版社</label>
                  <input
                    type="text"
                    value={editRefPublisher}
                    onChange={(e) => setEditRefPublisher(e.target.value)}
                    placeholder="如：人民卫生出版社"
                  />
                </div>
              </div>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>期刊/会议名</label>
                  <input
                    type="text"
                    value={editRefJournal}
                    onChange={(e) => setEditRefJournal(e.target.value)}
                  />
                </div>
                <div className="pp-field">
                  <label>卷 / 期 / 页码</label>
                  <div style={{ display: 'flex', gap: 4 }}>
                    <input
                      type="text"
                      value={editRefVolume}
                      onChange={(e) => setEditRefVolume(e.target.value)}
                      placeholder="卷"
                    />
                    <input
                      type="text"
                      value={editRefIssue}
                      onChange={(e) => setEditRefIssue(e.target.value)}
                      placeholder="期"
                    />
                    <input
                      type="text"
                      value={editRefPages}
                      onChange={(e) => setEditRefPages(e.target.value)}
                      placeholder="页码"
                    />
                  </div>
                </div>
              </div>
              <div className="pp-form-row">
                <div className="pp-field">
                  <label>ISBN</label>
                  <input
                    type="text"
                    value={editRefIsbn}
                    onChange={(e) => setEditRefIsbn(e.target.value)}
                    placeholder="978-7-..."
                  />
                </div>
                <div className="pp-field">
                  <label>DOI</label>
                  <input
                    type="text"
                    value={editRefDoi}
                    onChange={(e) => setEditRefDoi(e.target.value)}
                    placeholder="10.xxxx/..."
                  />
                </div>
              </div>
              <div className="pp-byok-actions">
                <span className="pp-muted" style={{ fontSize: 12 }}>
                  文献 ID: <code>{editingRefId}</code>
                </span>
                <div className="pp-inline-actions">
                  <button
                    type="button"
                    className="pp-btn pp-btn-secondary"
                    onClick={() => setEditingRefId('')}
                  >
                    取消
                  </button>
                  <button type="submit" className="pp-btn pp-btn-primary" disabled={busy}>
                    保存元数据
                  </button>
                </div>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 关于 / 开源许可弹窗 */}
      {showAboutModal && (
        <div
          className="pp-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="about-modal-title"
          onClick={() => setShowAboutModal(false)}
        >
          <div
            className="pp-modal-card pp-about-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="pp-modal-header">
              <div>
                <h3 id="about-modal-title">关于 / 开源许可</h3>
                <p className="pp-hint">
                  <strong>CitePeg · 引锚</strong> · <code>v1.1.1</code>
                </p>
              </div>
              <button
                type="button"
                className="pp-btn pp-btn-secondary pp-btn-sm"
                onClick={() => setShowAboutModal(false)}
              >
                关闭
              </button>
            </div>

            <div className="pp-about-body">
              <div className="pp-about-kv">
                <span className="pp-about-label">软件名称</span>
                <span>CitePeg · 引锚 · v1.1.1</span>
              </div>
              <div className="pp-about-kv">
                <span className="pp-about-label">版权与协议</span>
                <span>© 2026 starrydesk · GNU AGPL-3.0</span>
              </div>
              <div className="pp-about-kv">
                <span className="pp-about-label">官方仓库</span>
                <a
                  href="https://github.com/starrydesk/citepeg"
                  target="_blank"
                  rel="noreferrer"
                >
                  https://github.com/starrydesk/citepeg
                </a>
              </div>
              <div className="pp-about-kv">
                <span className="pp-about-label">官方网站</span>
                <a
                  href="https://starrydesk.github.io/citepeg/"
                  target="_blank"
                  rel="noreferrer"
                >
                  https://starrydesk.github.io/citepeg/
                </a>
              </div>
              <p className="pp-about-notice">
                完整许可文本、对应源码获取方式与第三方组件声明见随包附带的{' '}
                <code>LICENSE</code>、<code>NOTICE</code>、<code>SOURCE_CODE.txt</code>、
                <code>THIRD_PARTY_NOTICES.md</code>、<code>TRADEMARKS.md</code> 与{' '}
                <code>licenses/</code>。
              </p>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
