/**
 * 前端引用引擎统一黑盒出口（UI 层与导出层仅允许导入此文件，彻底解耦 citeproc-js）。
 */

import CSL from 'citeproc'
import apaCsl from './csl/apa.csl?raw'
import gb2025Csl from './csl/gb7714-2025-numeric.csl?raw'
import localeEnUs from './locales/locales-en-US.xml?raw'
import localeZhCn from './locales/locales-zh-CN.xml?raw'
import { createCitationBlackbox, extractClustersFromSections } from './engine'

export type {
  CitationLocatorItem,
  CitationStyleId,
  ProjectReferenceItem,
  ReferenceAuthor,
  ReferencePdfDocSummary,
  RenderedBibliographyItem,
  RenderedRun,
  RenderProjectCitationsInput,
  RenderProjectCitationsOutput,
} from './types'

export { extractClustersFromSections }

export const renderProjectCitations = createCitationBlackbox({
  EngineCtor: CSL.Engine,
  styles: {
    'gb7714-2025': gb2025Csl,
    'apa-7th': apaCsl,
  },
  locales: {
    'zh-CN': localeZhCn,
    zh: localeZhCn,
    'en-US': localeEnUs,
    en: localeEnUs,
  },
})
