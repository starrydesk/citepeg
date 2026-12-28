/**
 * 引用引擎黑盒核心实现（方案 D — 内部封装 citeproc-js + PoC #3b 4 项硬性收口规范）：
 * 1. 规范 1（GB/T 7714-2025 页码上标 & 连续折叠）：仅消费 printed_page（严禁静默回退至 physical_page），
 *    输出 [3]15 上标富文本，并修正 locator 补丁下连续无页码引用的 [1]-[3] -> [1-3] 合并形态；
 * 2. 规范 2（中英混排标点治理）：对英文条目（language 以 en 开头）执行确定性半角标点与 et al. 规范化；
 * 3. 规范 3（APA 中文姓名防拆名与外部拼音排序键）：中文姓名适配 literal / 复姓，并通过
 *    multi._key["zh-Latn-pinyin"] + setLangTagsForCslSort(["zh-Latn-pinyin"]) 注入可控拼音排序键（支持多音字覆写）；
 * 4. 规范 4（APA 同姓不同首字母消歧）：保留西文作者完整 given name 交由 APA 7th givenname-disambiguation 原生消歧。
 */

import { containsChinese, inferPinyinToken, splitChineseFullName } from './pinyin'
import type {
  CitationLocatorItem,
  CitationStyleId,
  ProjectReferenceItem,
  ReferenceAuthor,
  RenderedBibliographyItem,
  RenderedRun,
  RenderProjectCitationsInput,
  RenderProjectCitationsOutput,
} from './types'

export interface CiteprocLikeEngine {
  setOutputFormat(format: 'text' | 'html'): void
  setLangTagsForCslSort?: (tags: string[]) => void
  processCitationCluster(
    citation: {
      citationID: string
      citationItems: Array<{ id: string; locator?: string; label?: string }>
      properties: { noteIndex: number }
    },
    citationsPre: Array<[string, number]>,
    citationsPost: Array<[string, number]>,
  ): [Record<string, unknown>, Array<[number, string, string]>]
  makeBibliography(): [Record<string, unknown>, string[]] | false
}

export type CiteprocEngineConstructor = new (
  sys: {
    retrieveLocale: (lang: string) => string | undefined
    retrieveItem: (id: string) => Record<string, unknown> | undefined
  },
  styleXml: string,
) => CiteprocLikeEngine

const CLUSTER_SCAN_RE = /(?:\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\])+/g
const SINGLE_SCAN_RE = /\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]/g

interface ParsedOccurrence {
  pref_id: string
  occ_id: string
}

interface ParsedCluster {
  clusterKey: string
  items: ParsedOccurrence[]
}

export function extractClustersFromSections(sectionsMarkdown: string[]): ParsedCluster[] {
  const clusters: ParsedCluster[] = []
  for (const md of sectionsMarkdown) {
    for (const clusterMatch of md.matchAll(CLUSTER_SCAN_RE)) {
      const rawCluster = clusterMatch[0]
      const items: ParsedOccurrence[] = []
      for (const single of rawCluster.matchAll(SINGLE_SCAN_RE)) {
        items.push({ pref_id: single[1], occ_id: single[2] })
      }
      if (items.length > 0) {
        clusters.push({
          clusterKey: items.map((x) => x.occ_id).join('+'),
          items,
        })
      }
    }
  }
  return clusters
}

function adaptAuthorForCsl(author: ReferenceAuthor, style: CitationStyleId): Record<string, unknown> {
  if (author.literal && author.literal.trim()) {
    const lit = author.literal.trim()
    const py = author.pinyin_family?.trim() || (containsChinese(lit) ? inferPinyinToken(lit) : lit)
    return {
      literal: lit,
      multi: { _key: { 'zh-Latn-pinyin': { literal: py } } },
    }
  }

  let family = (author.family || '').trim()
  let given = (author.given || '').trim()

  if (family && !given && containsChinese(family) && family.length >= 2) {
    const split = splitChineseFullName(family)
    family = split.family
    given = split.given
  }

  const isZhName = containsChinese(family) || containsChinese(given)
  const pyFamily = author.pinyin_family?.trim() || (isZhName ? inferPinyinToken(family) : family)
  const pyGiven = author.pinyin_given?.trim() || (isZhName ? inferPinyinToken(given) : given)

  // APA 7th 下：单姓中文作者用 literal 呈现全名（如 "(王明, 2023)" / "(刘洋 & 陈明, 2021)"），避免单字姓歧义；
  // 复姓（如 "欧阳" + "修"）或西文姓名保留 family/given 结构。
  if (style === 'apa-7th' && isZhName && family.length === 1 && given.length > 0) {
    const fullName = `${family}${given}`
    return {
      literal: fullName,
      multi: {
        _key: {
          'zh-Latn-pinyin': {
            literal: `${pyFamily} ${pyGiven}`.trim(),
          },
        },
      },
    }
  }

  return {
    family,
    given,
    multi: {
      _key: {
        'zh-Latn-pinyin': {
          family: pyFamily,
          given: pyGiven,
        },
      },
    },
  }
}

function toCslJsonItem(ref: ProjectReferenceItem, style: CitationStyleId): Record<string, unknown> {
  const item: Record<string, unknown> = {
    id: ref.pref_id,
    type: ref.ref_type || 'article-journal',
    title: ref.title,
    language: ref.language || 'zh-CN',
    author: (ref.authors || []).map((a) => adaptAuthorForCsl(a, style)),
  }
  if (ref.editors && ref.editors.length > 0) {
    item.editor = ref.editors.map((e) => adaptAuthorForCsl(e, style))
  }
  if (ref.year) {
    item.issued = { 'date-parts': [[ref.year]] }
  }
  if (ref.edition) item.edition = ref.edition
  if (ref.container_title) item['container-title'] = ref.container_title
  if (ref.volume) item.volume = ref.volume
  if (ref.issue) item.issue = ref.issue
  if (ref.pages) item.page = ref.pages
  if (ref.publisher) item.publisher = ref.publisher
  if (ref.publisher_place) item['publisher-place'] = ref.publisher_place
  if (ref.isbn) item.ISBN = ref.isbn
  if (ref.doi) item.DOI = ref.doi
  if (ref.url) item.URL = ref.url
  return item
}

function decodeHtmlEntities(s: string): string {
  return s
    .replace(/&#38;|&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&#8195;|&emsp;/g, ' ')
    .replace(/&nbsp;/g, ' ')
}

function stripHtmlTags(html: string): string {
  return decodeHtmlEntities(
    html
      .replace(/<\/div>\s*<div[^>]*>/gi, ' ')
      .replace(/<[^>]+>/g, '')
      .replace(/\s+/g, ' ')
      .trim(),
  )
}

/**
 * 规范 1 后处理：修正 GB/T 7714-2025 locator group 补丁下连续无页码编号折叠产生的 "[1]-[3]" -> "[1-3]"，
 * 以及相邻无页码 "[1],[3]" -> "[1,3]"（若带有页码如 "[1],[3]15" 则保留各自清晰括号避免歧义）。
 */
function normalizeGbCitationText(raw: string): string {
  let s = raw.trim()
  // [1]-[3] -> [1-3]（仅当连字符两侧均为无后缀页码的纯编号）
  s = s.replace(/\[(\d+)\]-\[(\d+)\](?!\d)/g, '[$1-$2]')
  // 当整个引用簇全为纯括号数字或数字区间（不含括号外页码）时，合并外层方括号：[1],[3],[5] -> [1,3,5]
  if (/^\[[\d-]+\](?:,\[[\d-]+\])+$/.test(s)) {
    const inner = s
      .split(',')
      .map((part) => part.slice(1, -1))
      .join(',')
    s = `[${inner}]`
  }
  return s
}

/**
 * 规范 2 后处理：治理 GB/T 7714-2025 英文参考文献条目混入的全角标点与中文“等”。
 */
function normalizeBibliographyPunctuation(
  text: string,
  lang: string,
  style: CitationStyleId,
): string {
  if (style !== 'gb7714-2025') return text
  const isEnglish = lang.toLowerCase().startsWith('en')
  if (!isEnglish) return text

  return text
    .replace(/，等\./g, ', et al.')
    .replace(/，/g, ', ')
    .replace(/：/g, ': ')
    .replace(/（/g, '(')
    .replace(/）/g, ')')
    .replace(/；/g, '; ')
    .replace(/\s{2,}/g, ' ')
    .trim()
}

export function createCitationBlackbox(deps: {
  EngineCtor: CiteprocEngineConstructor
  styles: Record<CitationStyleId, string>
  locales: Record<string, string>
}) {
  const { EngineCtor, styles, locales } = deps

  return function renderProjectCitations(
    input: RenderProjectCitationsInput,
  ): RenderProjectCitationsOutput {
    const { style, sectionsMarkdown, references, locators } = input
    const styleXml = styles[style]
    if (!styleXml) {
      throw new Error(`Unsupported CSL style: ${style}`)
    }

    const refById = new Map<string, ProjectReferenceItem>()
    const cslItemById = new Map<string, Record<string, unknown>>()
    for (const ref of references) {
      refById.set(ref.pref_id, ref)
      cslItemById.set(ref.pref_id, toCslJsonItem(ref, style))
    }

    const locatorByOcc = new Map<string, CitationLocatorItem>()
    for (const loc of locators) {
      locatorByOcc.set(loc.occ_id, loc)
    }

    const sys = {
      retrieveLocale: (lang: string) => locales[lang] ?? locales['zh-CN'] ?? locales['en-US'],
      retrieveItem: (id: string) => cslItemById.get(id),
    }

    const parsedClusters = extractClustersFromSections(sectionsMarkdown)
    const activeOccIds: string[] = []
    for (const cl of parsedClusters) {
      for (const it of cl.items) activeOccIds.push(it.occ_id)
    }

    // 过滤掉指向不存在文献的损坏引用，避免 citeproc 抛异常
    const validClusters = parsedClusters
      .map((cl) => ({
        clusterKey: cl.clusterKey,
        validItems: cl.items.filter((it) => cslItemById.has(it.pref_id)),
        allItems: cl.items,
      }))
      .filter((cl) => cl.validItems.length > 0)

    if (validClusters.length === 0) {
      return {
        pillLabelsByOcc: {},
        exportClusters: {},
        bibliography: [],
        activeOccIds,
      }
    }

    const engine = new EngineCtor(sys, styleXml)
    engine.setOutputFormat('html')
    if (style === 'apa-7th' && typeof engine.setLangTagsForCslSort === 'function') {
      engine.setLangTagsForCslSort(['zh-Latn-pinyin'])
    }

    const pre: Array<[string, number]> = []
    const renderedClusterHtml: string[] = []

    validClusters.forEach((cl, idx) => {
      const cid = `cluster_${idx}`
      const citationItems = cl.validItems.map((it) => {
        const loc = locatorByOcc.get(it.occ_id)
        // 硬性红线：仅当 printed_page 明确存在非空值时才作为引文 locator 输出，严禁回退使用 physical_page
        const printed = loc?.printed_page?.trim()
        return printed
          ? { id: it.pref_id, locator: printed, label: 'page' }
          : { id: it.pref_id }
      })
      const res = engine.processCitationCluster(
        {
          citationID: cid,
          citationItems,
          properties: { noteIndex: 0 },
        },
        pre.slice(),
        [],
      )
      pre.push([cid, 0])
      for (const [updatedIdx, htmlStr] of res[1]) {
        renderedClusterHtml[updatedIdx] = htmlStr
      }
    })

    const exportClusters: Record<string, RenderedRun[]> = {}
    const pillLabelsByOcc: Record<string, string> = {}

    // 同时计算每个独立 occ_id 在编辑器原子胶囊上的可视化标签
    // 对于单引用簇直接取簇文本；对于多引用紧邻簇，为每个胶囊赋予独立可读标签
    const gbNumberByPref = new Map<string, number>()
    if (style === 'gb7714-2025') {
      for (const cl of validClusters) {
        for (const it of cl.validItems) {
          if (!gbNumberByPref.has(it.pref_id)) {
            gbNumberByPref.set(it.pref_id, gbNumberByPref.size + 1)
          }
        }
      }
    }

    validClusters.forEach((cl, idx) => {
      const rawHtml = renderedClusterHtml[idx] ?? ''
      const isSup = style === 'gb7714-2025' || /<sup\b/i.test(rawHtml)
      let plain = stripHtmlTags(rawHtml)
      if (style === 'gb7714-2025') {
        plain = normalizeGbCitationText(plain)
        const gbRuns: RenderedRun[] = []
        const parts = plain.match(/\[[^\]]+\]\d+(?:[-–]\d+)?|\[[^\]]+\]|[^\[\]]+/g) ?? [plain]
        for (const part of parts) {
          const m = part.match(/^(\[[^\]]+\])(\d+(?:[-–]\d+)?)$/)
          if (m) {
            gbRuns.push({ text: m[1], superscript: true })
            gbRuns.push({ text: m[2], superscript: true })
          } else {
            gbRuns.push({ text: part, superscript: true })
          }
        }
        exportClusters[cl.clusterKey] = gbRuns
      } else {
        exportClusters[cl.clusterKey] = [{ text: plain, superscript: isSup }]
      }

      if (cl.validItems.length === 1) {
        pillLabelsByOcc[cl.validItems[0].occ_id] = plain
      } else {
        for (const it of cl.validItems) {
          const loc = locatorByOcc.get(it.occ_id)
          const printed = loc?.printed_page?.trim()
          if (style === 'gb7714-2025') {
            const num = gbNumberByPref.get(it.pref_id) ?? '?'
            pillLabelsByOcc[it.occ_id] = printed ? `[${num}]${printed}` : `[${num}]`
          } else {
            const ref = refById.get(it.pref_id)
            const firstAuthor =
              ref?.authors?.[0]?.literal ||
              (ref?.authors?.[0]
                ? containsChinese(ref.authors[0].family)
                  ? `${ref.authors[0].family}${ref.authors[0].given}`
                  : ref.authors[0].family
                : it.pref_id)
            const yr = ref?.year ?? 'n.d.'
            pillLabelsByOcc[it.occ_id] = printed
              ? `(${firstAuthor}, ${yr}, p. ${printed})`
              : `(${firstAuthor}, ${yr})`
          }
        }
      }
    })

    const bibResult = engine.makeBibliography()
    const bibliography: RenderedBibliographyItem[] = []
    if (bibResult) {
      const [bibMeta, bibHtmlList] = bibResult
      const entryIds = (bibMeta.entry_ids as string[][] | undefined) ?? []
      bibHtmlList.forEach((rawBibHtml, i) => {
        const prefId = entryIds[i]?.[0]
        const ref = prefId ? refById.get(prefId) : undefined
        const lang = ref?.language ?? 'zh-CN'
        const stripped = stripHtmlTags(rawBibHtml)
        const cleaned = normalizeBibliographyPunctuation(stripped, lang, style)
        bibliography.push({
          pref_id: prefId,
          text: cleaned,
          lang,
        })
      })
    }

    return {
      pillLabelsByOcc,
      exportClusters,
      bibliography,
      activeOccIds,
    }
  }
}
