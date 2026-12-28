/// <reference types="vite/client" />

declare module '*.csl?raw' {
  const content: string
  export default content
}

declare module '*.xml?raw' {
  const content: string
  export default content
}

declare module 'citeproc' {
  export interface CslSys {
    retrieveLocale: (lang: string) => string | undefined
    retrieveItem: (id: string) => Record<string, unknown> | undefined
  }

  export class Engine {
    constructor(sys: CslSys, styleXml: string, lang?: string, forceLang?: boolean)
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

  const CSL: {
    Engine: typeof Engine
    PROCESSOR_VERSION?: string
  }
  export default CSL
}

interface Window {
  __PAPERPILOT_RUNTIME__?: {
    sessionToken?: string
    apiBase?: string
  }
}
