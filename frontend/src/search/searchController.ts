import type { ExpanderProviderDto, ProjectSearchResponseDto } from '../api/client'

export interface SearchExecuteOptions {
  projectId: string
  query: string
  topK?: number
  prefId?: string | null
  enableQueryExpansion: boolean
  expanderProvider: ExpanderProviderDto
  timeoutMs?: number
  /**
   * 快速无闪烁窗口（毫秒）：
   * - 若扩展检索在此时间窗内迅速返回（例如命中版本化 LRU 缓存或内置本地词库），直接一次性渲染扩展结果；
   * - 若超出此时间窗扩展仍未返回，立即先呈现本地 FTS5 基础检索结果并锁定用户阅读态（`readingLocked = true`），
   *   此后晚到的扩展结果绝不自动重排当前列表，仅暂存至 `pendingExpandedResult` 供用户手动点击「应用扩展结果」按钮切换。
   */
  fastWindowMs?: number
}

export type SearchApiFn = (
  projectId: string,
  body: {
    query: string
    top_k?: number
    pref_id?: string | null
    enable_query_expansion: boolean
    expander_provider?: ExpanderProviderDto
    timeout_ms?: number
  },
  signal?: AbortSignal,
) => Promise<ProjectSearchResponseDto>

export interface StagedSearchState {
  searchingBasic: boolean
  expandingInBackground: boolean
  readingLocked: boolean
  displayedResult: ProjectSearchResponseDto | null
  pendingExpandedResult: ProjectSearchResponseDto | null
}

export function createStagedSearchController(
  searchApi: SearchApiFn,
  onStateChange: (next: StagedSearchState) => void,
) {
  let activeRunId = 0
  let activeAbort: AbortController | null = null

  let state: StagedSearchState = {
    searchingBasic: false,
    expandingInBackground: false,
    readingLocked: false,
    displayedResult: null,
    pendingExpandedResult: null,
  }

  function emit(patch: Partial<StagedSearchState>) {
    state = { ...state, ...patch }
    onStateChange(state)
  }

  function cancelInflight() {
    activeRunId += 1
    if (activeAbort) {
      activeAbort.abort()
      activeAbort = null
    }
  }

  function reset() {
    cancelInflight()
    emit({
      searchingBasic: false,
      expandingInBackground: false,
      readingLocked: false,
      displayedResult: null,
      pendingExpandedResult: null,
    })
  }

  function applyPendingExpansion(): boolean {
    if (!state.pendingExpandedResult) return false
    const toApply = state.pendingExpandedResult
    emit({
      displayedResult: toApply,
      pendingExpandedResult: null,
      expandingInBackground: false,
      readingLocked: true,
    })
    return true
  }

  function dismissPendingExpansion() {
    if (!state.pendingExpandedResult) return
    emit({
      pendingExpandedResult: null,
      expandingInBackground: false,
    })
  }

  async function execute(opts: SearchExecuteOptions): Promise<void> {
    const cleanQuery = opts.query.trim()
    if (!cleanQuery) {
      reset()
      return
    }

    cancelInflight()
    const runId = activeRunId
    const abortCtrl = new AbortController()
    activeAbort = abortCtrl

    const topK = opts.topK ?? 12
    const prefId = opts.prefId || null
    const timeoutMs = opts.timeoutMs ?? 2000
    const fastWindowMs = opts.fastWindowMs ?? 160

    if (!opts.enableQueryExpansion) {
      emit({
        searchingBasic: true,
        expandingInBackground: false,
        readingLocked: false,
        pendingExpandedResult: null,
      })
      try {
        const res = await searchApi(
          opts.projectId,
          {
            query: cleanQuery,
            top_k: topK,
            pref_id: prefId,
            enable_query_expansion: false,
          },
          abortCtrl.signal,
        )
        if (runId !== activeRunId) return
        emit({
          searchingBasic: false,
          expandingInBackground: false,
          readingLocked: true,
          displayedResult: res,
          pendingExpandedResult: null,
        })
      } catch (err) {
        if (runId !== activeRunId || abortCtrl.signal.aborted) return
        emit({
          searchingBasic: false,
          expandingInBackground: false,
        })
        throw err
      }
      return
    }

    // 开启查询扩展时的双阶段防阅读中重排协议
    emit({
      searchingBasic: true,
      expandingInBackground: true,
      readingLocked: false,
      pendingExpandedResult: null,
    })

    let basicResult: ProjectSearchResponseDto | null = null
    let expandedSettled = false
    let lockTimer: ReturnType<typeof setTimeout> | null = null

    const clearLockTimer = () => {
      if (lockTimer !== null) {
        clearTimeout(lockTimer)
        lockTimer = null
      }
    }

    const revealBasicForReadingIfNeeded = () => {
      if (runId !== activeRunId || expandedSettled || !basicResult || state.readingLocked) return
      emit({
        searchingBasic: false,
        expandingInBackground: true,
        readingLocked: true,
        displayedResult: basicResult,
        pendingExpandedResult: null,
      })
    }

    lockTimer = setTimeout(() => {
      lockTimer = null
      revealBasicForReadingIfNeeded()
    }, fastWindowMs)

    const basicTask = searchApi(
      opts.projectId,
      {
        query: cleanQuery,
        top_k: topK,
        pref_id: prefId,
        enable_query_expansion: false,
      },
      abortCtrl.signal,
    ).then((bRes) => {
      if (runId !== activeRunId) return bRes
      basicResult = bRes
      // 若此时快速时间窗已过且扩展仍未完成，立即先呈现基础结果并开启阅读防重排锁
      if (lockTimer === null && !expandedSettled && !state.readingLocked) {
        revealBasicForReadingIfNeeded()
      }
      return bRes
    })

    const expandedTask = searchApi(
      opts.projectId,
      {
        query: cleanQuery,
        top_k: topK,
        pref_id: prefId,
        enable_query_expansion: true,
        expander_provider: opts.expanderProvider,
        timeout_ms: timeoutMs,
      },
      abortCtrl.signal,
    )

    try {
      const expRes = await expandedTask
      if (runId !== activeRunId) return
      expandedSettled = true
      clearLockTimer()

      if (!state.readingLocked) {
        // 扩展在快速时间窗内完成（用户尚未开始阅读基础列表）：直接一步呈现（含超时/失败时的显式基础检索角标）
        emit({
          searchingBasic: false,
          expandingInBackground: false,
          readingLocked: true,
          displayedResult: expRes,
          pendingExpandedResult: null,
        })
        return
      }

      // 已处于用户阅读锁定态：铁律——绝不自动重排正在阅读的 displayedResult.hits 列表！
      if (expRes.search_mode === 'expanded' && !expRes.degraded) {
        emit({
          searchingBasic: false,
          expandingInBackground: false,
          pendingExpandedResult: expRes,
        })
      } else {
        // 超时或错误回退：保持当前正在阅读的 hits 引用与顺序 100% 不变，仅更新顶部「基础检索」与降级原因提示
        const current = state.displayedResult ?? basicResult ?? expRes
        emit({
          searchingBasic: false,
          expandingInBackground: false,
          pendingExpandedResult: null,
          displayedResult: {
            ...current,
            search_mode: 'basic',
            degraded: true,
            fallback_reason: expRes.fallback_reason ?? expRes.degrade_reason ?? 'expansion_degraded',
            degrade_reason: expRes.degrade_reason ?? expRes.fallback_reason ?? 'expansion_degraded',
            expansion_ms: expRes.expansion_ms,
            hits: current.hits,
          },
        })
      }
    } catch (err) {
      if (runId !== activeRunId || abortCtrl.signal.aborted) return
      expandedSettled = true
      clearLockTimer()

      // 若扩展请求遇到网络/服务异常，尝试兜底等待本地基础检索结果并显式标示「基础检索」降级，零列表重排
      try {
        const fallbackBasic = state.displayedResult ?? (await basicTask)
        if (runId !== activeRunId) return
        const reason = err instanceof Error ? `request_error:${err.message}` : 'request_error'
        emit({
          searchingBasic: false,
          expandingInBackground: false,
          readingLocked: true,
          pendingExpandedResult: null,
          displayedResult: {
            ...fallbackBasic,
            search_mode: 'basic',
            degraded: true,
            fallback_reason: reason,
            degrade_reason: reason,
            hits: fallbackBasic.hits,
          },
        })
      } catch (basicErr) {
        if (runId !== activeRunId || abortCtrl.signal.aborted) return
        emit({
          searchingBasic: false,
          expandingInBackground: false,
        })
        throw basicErr
      }
    }
  }

  return {
    getState: () => state,
    execute,
    applyPendingExpansion,
    dismissPendingExpansion,
    cancelInflight,
    reset,
  }
}
