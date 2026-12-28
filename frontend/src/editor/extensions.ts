/**
 * CodeMirror 6 编辑器扩展（沿用 PoC #1 实测通过的核心机制）：
 * - 底层纯文本保持 [@ref:pref_id#occ_id] 无损序列化；
 * - 原子胶囊（Atomic Pill）：整体光标跳转与整体删除，胶囊标签由外部 citeproc-js 黑盒渲染结果动态驱动；
 * - 中文输入法（IME）保护：compositionstart ~ compositionend 期间冻结装饰重建，仅做位置映射，防止打断拼音候选框；
 * - 复制粘贴自动克隆唯一新 occ_id 并复制双页码定位器（physical_page / printed_page），配合 Lazy GC 支持 Ctrl+Z 无损撤销；
 * - 实时表格与 KaTeX 行内/块级公式预览（光标进入时自动展开源码）。
 */

import { markdown } from '@codemirror/lang-markdown'
import {
  EditorSelection,
  EditorState,
  Facet,
  StateEffect,
  StateField,
  type Extension,
  type Range,
} from '@codemirror/state'
import { Decoration, EditorView, keymap, WidgetType, type DecorationSet } from '@codemirror/view'
import { minimalSetup } from 'codemirror'
import katex from 'katex'
import type { CitationLocatorItem } from '../citation'

export interface PillRenderMeta {
  pillLabelsByOcc: Record<string, string>
  locatorsByOcc: Record<string, CitationLocatorItem>
  signature: string
}

export const setPillRenderMeta = StateEffect.define<PillRenderMeta>()
const rebuildDecorationsEffect = StateEffect.define<null>()

export const pillClickFacet = Facet.define<(occId: string, prefId: string) => void>()
export const locatorCloneFacet = Facet.define<
  (oldOccId: string, newOccId: string, prefId: string) => void
>()

export const imeRuntimeStats = {
  composing: false,
  skippedRebuilds: 0,
}

export const citeMarkerRegex = (): RegExp => /\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]/g

export function generateOccId(avoid?: Set<string>): string {
  for (;;) {
    const candidate = 'o' + Math.random().toString(16).slice(2).padEnd(8, '0').slice(0, 8)
    if (!avoid?.has(candidate)) return candidate
  }
}

function buildPillElement(
  prefId: string,
  occId: string,
  label: string,
  locator?: CitationLocatorItem,
): HTMLElement {
  const el = document.createElement('span')
  el.className = 'cm-cite-pill'
  el.textContent = label
  el.dataset.occ = occId
  el.dataset.pref = prefId
  const phys = locator?.physical_page != null ? `PDF物理页:${locator.physical_page}` : '无物理页'
  const prt = locator?.printed_page ? `引文印刷页:${locator.printed_page}` : '无印刷页'
  el.title = `${prefId} #${occId}（${phys} | ${prt}）— 点击编辑定位页码`
  return el
}

function renderKatexSafe(tex: string, el: HTMLElement, displayMode: boolean) {
  katex.render(tex, el, { throwOnError: false, displayMode })
}

class CitationPillWidget extends WidgetType {
  prefId: string
  occId: string
  label: string
  physPage: number | null
  printedPage: string | null

  constructor(
    prefId: string,
    occId: string,
    label: string,
    locator?: CitationLocatorItem,
  ) {
    super()
    this.prefId = prefId
    this.occId = occId
    this.label = label
    this.physPage = locator?.physical_page ?? null
    this.printedPage = locator?.printed_page ?? null
  }

  eq(other: CitationPillWidget): boolean {
    return (
      other.prefId === this.prefId &&
      other.occId === this.occId &&
      other.label === this.label &&
      other.physPage === this.physPage &&
      other.printedPage === this.printedPage
    )
  }

  toDOM(view: EditorView): HTMLElement {
    const el = buildPillElement(this.prefId, this.occId, this.label, {
      occ_id: this.occId,
      pref_id: this.prefId,
      physical_page: this.physPage,
      printed_page: this.printedPage,
    })
    el.addEventListener('mousedown', (e) => {
      e.preventDefault()
      view.state.facet(pillClickFacet).forEach((fn) => fn(this.occId, this.prefId))
    })
    return el
  }

  ignoreEvent(): boolean {
    return true
  }
}

class InlineMathWidget extends WidgetType {
  tex: string
  constructor(tex: string) {
    super()
    this.tex = tex
  }
  eq(other: InlineMathWidget) {
    return other.tex === this.tex
  }
  toDOM(view: EditorView) {
    const el = document.createElement('span')
    el.className = 'cm-math-inline'
    renderKatexSafe(this.tex, el, false)
    el.addEventListener('mousedown', (e) => {
      e.preventDefault()
      view.dispatch({ selection: { anchor: view.posAtDOM(el) } })
      view.focus()
    })
    return el
  }
  ignoreEvent() {
    return true
  }
}

class BlockMathWidget extends WidgetType {
  tex: string
  from: number
  constructor(tex: string, from: number) {
    super()
    this.tex = tex
    this.from = from
  }
  eq(other: BlockMathWidget) {
    return other.tex === this.tex && other.from === this.from
  }
  toDOM(view: EditorView) {
    const el = document.createElement('div')
    el.className = 'cm-math-block'
    el.title = '点击展开 LaTeX 源码'
    renderKatexSafe(this.tex, el, true)
    el.addEventListener('mousedown', (e) => {
      e.preventDefault()
      const anchor = Math.max(0, Math.min(this.from, view.state.doc.length))
      view.dispatch({ selection: { anchor } })
      view.focus()
    })
    return el
  }
  ignoreEvent() {
    return true
  }
}

const INLINE_CELL_RE =
  /\[@ref:([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)\]|(?<!\$)\$(?!\$)([^$\n]+?)\$(?!\$)/g

function splitMarkdownRow(line: string): string[] {
  let s = line.trim()
  if (s.startsWith('|')) s = s.slice(1)
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1)
  return s.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'))
}

class TablePreviewWidget extends WidgetType {
  src: string
  from: number
  meta: PillRenderMeta

  constructor(src: string, from: number, meta: PillRenderMeta) {
    super()
    this.src = src
    this.from = from
    this.meta = meta
  }

  eq(other: TablePreviewWidget) {
    return (
      other.src === this.src &&
      other.from === this.from &&
      other.meta.signature === this.meta.signature
    )
  }

  toDOM(view: EditorView) {
    const lines = this.src.split('\n')
    const aligns = splitMarkdownRow(lines[1] ?? '').map((c) =>
      c.startsWith(':') && c.endsWith(':') ? 'center' : c.endsWith(':') ? 'right' : 'left',
    )
    const wrap = document.createElement('div')
    wrap.className = 'cm-table-preview'
    const table = document.createElement('table')

    const appendRow = (line: string, tag: 'th' | 'td', parent: HTMLElement) => {
      const tr = document.createElement('tr')
      splitMarkdownRow(line).forEach((cellText, idx) => {
        const cellEl = document.createElement(tag)
        cellEl.style.textAlign = aligns[idx] ?? 'center'
        const frag = document.createDocumentFragment()
        let last = 0
        for (const m of cellText.matchAll(INLINE_CELL_RE)) {
          const pos = m.index ?? 0
          if (pos > last) frag.append(cellText.slice(last, pos))
          if (m[1]) {
            const prefId = m[1]
            const occId = m[2]
            const lbl = this.meta.pillLabelsByOcc[occId] ?? `[${prefId}]`
            frag.append(buildPillElement(prefId, occId, lbl, this.meta.locatorsByOcc[occId]))
          } else if (m[3]) {
            const sp = document.createElement('span')
            renderKatexSafe(m[3], sp, false)
            frag.append(sp)
          }
          last = pos + m[0].length
        }
        if (last < cellText.length) frag.append(cellText.slice(last))
        cellEl.append(frag)
        tr.append(cellEl)
      })
      parent.append(tr)
    }

    const thead = document.createElement('thead')
    if (lines[0]) appendRow(lines[0], 'th', thead)
    const tbody = document.createElement('tbody')
    lines.slice(2).forEach((ln) => appendRow(ln, 'td', tbody))
    table.append(thead, tbody)
    wrap.append(table)

    wrap.addEventListener('mousedown', (e) => {
      e.preventDefault()
      const anchor = Math.max(0, Math.min(this.from, view.state.doc.length))
      view.dispatch({ selection: { anchor } })
      view.focus()
    })
    return wrap
  }

  ignoreEvent() {
    return true
  }
}

interface PreviewBlock {
  from: number
  to: number
  kind: 'table' | 'math'
  src: string
}

const TABLE_DELIM_RE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/

function findPreviewBlocks(state: EditorState): PreviewBlock[] {
  const doc = state.doc
  const n = doc.lines
  const blocks: PreviewBlock[] = []
  let i = 1
  while (i <= n) {
    const line = doc.line(i)
    const trimmed = line.text.trim()
    if (trimmed.startsWith('$$')) {
      let end = -1
      if (trimmed.length >= 4 && trimmed.endsWith('$$')) {
        end = i
      } else {
        for (let j = i + 1; j <= n; j++) {
          if (doc.line(j).text.trim().endsWith('$$')) {
            end = j
            break
          }
        }
      }
      if (end > 0) {
        const to = doc.line(end).to
        blocks.push({ from: line.from, to, kind: 'math', src: doc.sliceString(line.from, to) })
        i = end + 1
        continue
      }
    }
    if (trimmed.includes('|') && i < n) {
      const nextText = doc.line(i + 1).text
      if (nextText.includes('|') && nextText.includes('-') && TABLE_DELIM_RE.test(nextText)) {
        let j = i + 1
        while (j < n) {
          const nt = doc.line(j + 1).text.trim()
          if (nt === '' || !nt.includes('|')) break
          j++
        }
        const to = doc.line(j).to
        blocks.push({ from: line.from, to, kind: 'table', src: doc.sliceString(line.from, to) })
        i = j + 1
        continue
      }
    }
    i++
  }
  return blocks
}

interface DecorationStateValue {
  meta: PillRenderMeta
  all: DecorationSet
  pills: DecorationSet
}

function buildDecorations(
  state: EditorState,
  meta: PillRenderMeta,
): { all: DecorationSet; pills: DecorationSet } {
  const doc = state.doc
  const fullText = doc.toString()
  const selRanges = state.selection.ranges
  const cursorTouches = (from: number, to: number) =>
    selRanges.some((r) => r.from <= to && r.to >= from)

  const all: Range<Decoration>[] = []
  const pills: Range<Decoration>[] = []

  const blocks = findPreviewBlocks(state)
  const hiddenBlocks: PreviewBlock[] = []
  for (const b of blocks) {
    if (cursorTouches(b.from, b.to)) continue
    hiddenBlocks.push(b)
    const widget =
      b.kind === 'table'
        ? new TablePreviewWidget(b.src, b.from, meta)
        : new BlockMathWidget(b.src.replace(/^\s*\$\$/, '').replace(/\$\$\s*$/, '').trim(), b.from)
    all.push(Decoration.replace({ widget, block: true }).range(b.from, b.to))
  }

  const isInHiddenBlock = (pos: number) => hiddenBlocks.some((b) => pos >= b.from && pos <= b.to)
  const isInAnyBlock = (pos: number) => blocks.some((b) => pos >= b.from && pos <= b.to)

  for (const m of fullText.matchAll(citeMarkerRegex())) {
    const from = m.index ?? 0
    if (isInHiddenBlock(from)) continue
    const prefId = m[1]
    const occId = m[2]
    const label = meta.pillLabelsByOcc[occId] ?? `[${prefId}]`
    const deco = Decoration.replace({
      widget: new CitationPillWidget(prefId, occId, label, meta.locatorsByOcc[occId]),
    }).range(from, from + m[0].length)
    all.push(deco)
    pills.push(deco)
  }

  for (let ln = 1; ln <= doc.lines; ln++) {
    const lineObj = doc.line(ln)
    if (!lineObj.text.includes('$') || isInAnyBlock(lineObj.from)) continue
    for (const m of lineObj.text.matchAll(/(?<!\$)\$(?!\$)([^$\n]+?)\$(?!\$)/g)) {
      const from = lineObj.from + (m.index ?? 0)
      const to = from + m[0].length
      if (cursorTouches(from, to)) continue
      all.push(Decoration.replace({ widget: new InlineMathWidget(m[1]) }).range(from, to))
    }
  }

  return {
    all: Decoration.set(all, true),
    pills: Decoration.set(pills, true),
  }
}

function createLivePreviewWithImeGuard(initialMeta: PillRenderMeta): Extension {
  let composing = false

  const field = StateField.define<DecorationStateValue>({
    create(state) {
      return {
        meta: initialMeta,
        ...buildDecorations(state, initialMeta),
      }
    },
    update(val, tr) {
      let meta = val.meta
      let forceRebuild = false
      for (const eff of tr.effects) {
        if (eff.is(setPillRenderMeta)) {
          meta = eff.value
          forceRebuild = true
        } else if (eff.is(rebuildDecorationsEffect)) {
          forceRebuild = true
        }
      }

      // 中文输入法（IME）保护：组合态下绝不销毁重建装饰 DOM，仅映射偏移
      if (composing && !forceRebuild) {
        if (tr.docChanged || tr.selection) {
          imeRuntimeStats.skippedRebuilds += 1
        }
        return tr.docChanged
          ? { meta, all: val.all.map(tr.changes), pills: val.pills.map(tr.changes) }
          : val
      }

      if (!forceRebuild && !tr.docChanged && !tr.selection) {
        return val
      }
      return {
        meta,
        ...buildDecorations(tr.state, meta),
      }
    },
    provide: (f) => [
      EditorView.decorations.from(f, (v) => v.all),
      EditorView.atomicRanges.of((view) => view.state.field(f).pills),
    ],
  })

  const imeDomHandlers = EditorView.domEventHandlers({
    compositionstart() {
      composing = true
      imeRuntimeStats.composing = true
      return false
    },
    compositionend(_e, view) {
      composing = false
      imeRuntimeStats.composing = false
      setTimeout(() => {
        if (!view.dom.isConnected || view.composing) return
        view.dispatch({ effects: rebuildDecorationsEffect.of(null) })
      }, 80)
      return false
    },
  })

  return [field, imeDomHandlers]
}

const clipboardTrack: { text: string | null; kind: 'copy' | 'cut' | null } = {
  text: null,
  kind: null,
}

function getSelectedSlice(state: EditorState): string {
  const nonEmpty = state.selection.ranges.filter((r) => !r.empty)
  if (nonEmpty.length > 0) {
    return nonEmpty.map((r) => state.sliceDoc(r.from, r.to)).join('\n')
  }
  return state.selection.ranges.map((r) => state.doc.lineAt(r.head).text).join('\n') + '\n'
}

function createCitationClipboardGuard(): Extension {
  return EditorView.domEventHandlers({
    copy(_e, view) {
      clipboardTrack.text = getSelectedSlice(view.state)
      clipboardTrack.kind = 'copy'
      return false
    },
    cut(_e, view) {
      clipboardTrack.text = getSelectedSlice(view.state)
      clipboardTrack.kind = 'cut'
      return false
    },
    paste(e, view) {
      const raw = e.clipboardData?.getData('text/plain')
      if (!raw) return false
      const normalized = raw.replace(/\r\n?/g, '\n')
      if (!citeMarkerRegex().test(normalized)) return false

      const usedOccIds = new Set<string>()
      for (const m of view.state.doc.toString().matchAll(citeMarkerRegex())) {
        usedOccIds.add(m[2])
      }
      const actionKind = clipboardTrack.text === normalized ? clipboardTrack.kind : null
      const cloneCallbacks = view.state.facet(locatorCloneFacet)

      const rewritten = normalized.replace(
        citeMarkerRegex(),
        (whole, prefId: string, occId: string) => {
          const canKeepSameOcc = actionKind === 'cut' && !usedOccIds.has(occId)
          if (canKeepSameOcc) {
            usedOccIds.add(occId)
            return whole
          }
          const newOcc = generateOccId(usedOccIds)
          usedOccIds.add(newOcc)
          cloneCallbacks.forEach((cb) => cb(occId, newOcc, prefId))
          return `[@ref:${prefId}#${newOcc}]`
        },
      )

      const sel = view.state.selection.main
      view.dispatch({
        changes: { from: sel.from, to: sel.to, insert: rewritten },
        selection: { anchor: sel.from + rewritten.length },
        scrollIntoView: true,
        userEvent: 'input.paste',
      })
      e.preventDefault()
      return true
    },
  })
}

export function insertCitationAtCursor(
  view: EditorView,
  prefId: string,
  occId: string,
): void {
  const token = `[@ref:${prefId}#${occId}]`
  const r = view.state.selection.main
  view.dispatch({
    changes: { from: r.from, to: r.to, insert: token },
    selection: EditorSelection.cursor(r.from + token.length),
    scrollIntoView: true,
    userEvent: 'input',
  })
  view.focus()
}

export function insertMarkdownTableAtCursor(view: EditorView): void {
  const snippet = '\n\n| 实验组 | 准确率 | 延迟 (ms) |\n| --- | --- | --- |\n| Baseline | 0.82 | 12.4 |\n| CitePeg | 0.96 | 1.1 |\n\n'
  const pos = view.state.selection.main.to
  view.dispatch({
    changes: { from: pos, to: pos, insert: snippet },
    selection: EditorSelection.cursor(pos + snippet.length),
    scrollIntoView: true,
    userEvent: 'input',
  })
  view.focus()
}

export function insertBlockFormulaAtCursor(view: EditorView): void {
  const snippet = '\n\n$$\n\\mathrm{RRF}(d) = \\sum_{i} \\frac{w_i}{k + r_i(d)}\n$$\n\n'
  const pos = view.state.selection.main.to
  view.dispatch({
    changes: { from: pos, to: pos, insert: snippet },
    selection: EditorSelection.cursor(pos + snippet.length),
    scrollIntoView: true,
    userEvent: 'input',
  })
  view.focus()
}

export function createPaperEditorState(options: {
  doc: string
  initialMeta: PillRenderMeta
  onDocChange: (nextDoc: string) => void
  onSaveShortcut: () => void
  onPillClick: (occId: string, prefId: string) => void
  onLocatorClone: (oldOccId: string, newOccId: string, prefId: string) => void
}): EditorState {
  return EditorState.create({
    doc: options.doc,
    extensions: [
      minimalSetup,
      markdown(),
      EditorView.lineWrapping,
      pillClickFacet.of(options.onPillClick),
      locatorCloneFacet.of(options.onLocatorClone),
      createLivePreviewWithImeGuard(options.initialMeta),
      createCitationClipboardGuard(),
      keymap.of([
        {
          key: 'Mod-s',
          run: () => {
            options.onSaveShortcut()
            return true
          },
        },
      ]),
      EditorView.updateListener.of((update) => {
        if (update.docChanged) {
          options.onDocChange(update.state.doc.toString())
        }
      }),
    ],
  })
}
