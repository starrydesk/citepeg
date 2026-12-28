import { useEffect, useRef } from 'react'
import { EditorView } from '@codemirror/view'
import {
  createPaperEditorState,
  setPillRenderMeta,
  type PillRenderMeta,
} from './extensions'

export interface CodeMirrorEditorProps {
  sectionKey: string
  value: string
  pillMeta: PillRenderMeta
  onChange: (nextValue: string) => void
  onSaveShortcut: () => void
  onPillClick: (occId: string, prefId: string) => void
  onLocatorClone: (oldOccId: string, newOccId: string, prefId: string) => void
  editorViewRef: React.MutableRefObject<EditorView | null>
}

export function CodeMirrorEditor({
  sectionKey,
  value,
  pillMeta,
  onChange,
  onSaveShortcut,
  onPillClick,
  onLocatorClone,
  editorViewRef,
}: CodeMirrorEditorProps) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const latestCallbacks = useRef({
    onChange,
    onSaveShortcut,
    onPillClick,
    onLocatorClone,
  })
  latestCallbacks.current = { onChange, onSaveShortcut, onPillClick, onLocatorClone }

  // 切换章节或项目时重建干净的 EditorState（重置该章节的撤销栈）
  useEffect(() => {
    const host = hostRef.current
    if (!host) return

    const state = createPaperEditorState({
      doc: value,
      initialMeta: pillMeta,
      onDocChange: (doc) => latestCallbacks.current.onChange(doc),
      onSaveShortcut: () => latestCallbacks.current.onSaveShortcut(),
      onPillClick: (occId, prefId) => latestCallbacks.current.onPillClick(occId, prefId),
      onLocatorClone: (oldId, newId, prefId) =>
        latestCallbacks.current.onLocatorClone(oldId, newId, prefId),
    })

    const view = new EditorView({
      state,
      parent: host,
    })
    editorViewRef.current = view

    return () => {
      editorViewRef.current = null
      view.destroy()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sectionKey])

  // 当引文样式切换、文献更新或页码变化时，向编辑器派发新的胶囊标签元数据
  useEffect(() => {
    const view = editorViewRef.current
    if (!view) return
    view.dispatch({
      effects: setPillRenderMeta.of(pillMeta),
    })
  }, [pillMeta, editorViewRef])

  return <div className="cm-host-container" ref={hostRef} />
}
