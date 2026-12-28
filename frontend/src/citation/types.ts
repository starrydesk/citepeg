/**
 * 引用引擎黑盒接口契约（方案 D — 严禁向 UI 组件暴露任何 citeproc-js 内部对象）。
 */

export type CitationStyleId = 'gb7714-2025' | 'apa-7th'

export interface ReferenceAuthor {
  family: string
  given: string
  literal?: string
  /** 允许用户手动覆写多音字姓氏排序键（如单 Shan、仇 Chou、解 Xie） */
  pinyin_family?: string
  pinyin_given?: string
}

export interface ReferencePdfDocSummary {
  doc_id: string
  filename: string
  file_size: number
  page_count: number
  chunk_count: number
  has_page_labels?: boolean
  parse_status: string
  parse_error?: string | null
  updated_at: number
}

export interface ProjectReferenceItem {
  pref_id: string
  ref_type: string
  title: string
  authors: ReferenceAuthor[]
  editors?: ReferenceAuthor[]
  year?: number | null
  edition?: string
  container_title?: string
  volume?: string
  issue?: string
  pages?: string
  publisher?: string
  publisher_place?: string
  isbn?: string
  doi?: string
  url?: string
  language: 'zh-CN' | 'en-US' | string
  page_offset?: number | null
  pdf_doc?: ReferencePdfDocSummary | null
}

export interface CitationLocatorItem {
  occ_id: string
  pref_id: string
  section_id?: string | null
  /** PDF 1-based 物理页码：仅用于阅读器跳转，严禁静默写入引文 */
  physical_page?: number | null
  /** 实际印刷页码：仅此字段参与 CSL 引文 locator 渲染 */
  printed_page?: string | null
  is_orphaned?: boolean
}

export interface RenderedRun {
  text: string
  superscript: boolean
}

export interface RenderedBibliographyItem {
  pref_id?: string
  text: string
  lang: string
}

export interface RenderProjectCitationsInput {
  style: CitationStyleId
  sectionsMarkdown: string[]
  references: ProjectReferenceItem[]
  locators: CitationLocatorItem[]
}

export interface RenderProjectCitationsOutput {
  /** 单条 occ_id 对应的编辑器原子胶囊显示文本（如 "[1]"、"[3]15"、"(刘洋 & 陈明, 2021, p. 15)"） */
  pillLabelsByOcc: Record<string, string>
  /**
   * 导出 DOCX 用的引用簇富文本映射：
   * key 为紧邻引用簇内 occ_id 以 "+" 拼接（单条即 occ_id，连续多条如 "occ1+occ2"）
   */
  exportClusters: Record<string, RenderedRun[]>
  /** 按当前 CSL 样式排好序并完成中英标点治理的参考文献列表 */
  bibliography: RenderedBibliographyItem[]
  /** 当前正文中处于活跃状态的全部 occ_id 集合 */
  activeOccIds: string[]
}
