/**
 * CitePeg · 引锚 v1.0.0 — Milestone 3-B（检索分级接口定型 + AI 流式写作 + Draft Buffer 与事务转正）全自动端到端验收脚本
 *
 * 运行命令（严格遵守无 .ps1 红线）：
 *   node scripts/verify_m3_e2e.mjs
 *
 * 全链路验收矩阵（M3B-01 ~ M3B-10）：
 *  1. 检索分级接口定型（移除 0.030 阈值，锁死 NONE / WEAK / STRONG 三档输出）：
 *     - 无候选 -> NONE；
 *     - Top-5 任一片段原始查询词（去停用词，语料库缺词按最大 IDF 计入分母）IDF 覆盖率 >= 0.75 -> STRONG；
 *     - 其余（含高 IDF 语料库缺词拉低覆盖率、纯停用词、跨语种搭救及扩展超时单通道回退）-> WEAK（完整返回候选与命中篇数，绝不隐藏结果）；
 *  2. fetch 增量流式响应（禁用 EventSource）+ UTF-8 多字节跨 5-byte chunk 硬切零乱码 + 50–100 ms 合写短事务节流验证；
 *  3. 浏览器断连不杀后台任务 + 基于原子快照与单调 seq 的无 offset 断线续传；
 *  4. request_id 20 并发雷群幂等防重（Mock LLM 严格仅触发 1 次调用）+ 异体 Payload 409 拦截；
 *  5. 不可逆终态机（running -> completed / failed / cancelled）：活跃流取消、终态防回退、失败禁采纳；
 *  6. project_revision 精确边界：Draft Buffer 生成/节流落盘/取消/失败/丢弃/重启恢复均 +0；仅事务转正 +1；手动保存/元数据/页码/章节排序/样式切换正常 +1；
 *  7. 进程彻底重启后恢复未采纳 Draft Buffer（SQLite 冷恢复 active_ai_draft，含候选证据与锚点）；
 *  8. 选区上下文冲突保护（at_start/at_end 边界、前后文改动、选区改动、重复歧义全 409 拦截，绝不自动合并；首段无冲突插入精准重定位 rebased=true）
 *     + 引用防丢与非贪婪正则防吞噬校验（残缺未闭合标记不误吞后文合法引用、遗漏引用、重复 occ_id、幻觉引用全 422 拦截）；
 *  9. [@ev:E001] 单事务转正、双页码解耦（无印刷页绝不将物理页污染引文）、中途异常回滚零孤儿记录与 5 并发双击采纳幂等；
 * 10. 搜索与 AI 职责解耦之「证据不足」友好拒答引导：STRONG + WEAK 均传给 LLM，判定证据不足时剥离并拦截一切引用生成、返回补证方向建议且采纳 422 拦截。
 */

import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { createRequire, stripTypeScriptTypes } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')
const FRONTEND_DIR = path.join(ROOT_DIR, 'frontend')
const requireFromFrontend = createRequire(path.join(FRONTEND_DIR, 'package.json'))

function sha256(str) {
  return crypto.createHash('sha256').update(String(str), 'utf-8').digest('hex')
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

function snapshotPocDirectoryState() {
  const pocDir = path.join(ROOT_DIR, 'poc')
  const entries = []
  function walk(dir) {
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name)
      const rel = path.relative(pocDir, full)
      if (ent.isDirectory()) {
        entries.push(`D:${rel}`)
        walk(full)
      } else {
        const st = fs.statSync(full)
        entries.push(`F:${rel}:${st.size}:${Math.trunc(st.mtimeMs)}`)
      }
    }
  }
  walk(pocDir)
  entries.sort()
  return crypto.createHash('sha256').update(entries.join('\n')).digest('hex')
}

function buildAnchor(fullContent, selectedText, ctxLen = 36) {
  const idx = fullContent.indexOf(selectedText)
  assert.notEqual(idx, -1, `在正文中未找到目标选区: ${selectedText}`)
  const end = idx + selectedText.length
  return {
    selected_text: selectedText,
    prefix_context: fullContent.slice(Math.max(0, idx - ctxLen), idx),
    suffix_context: fullContent.slice(end, Math.min(fullContent.length, end + ctxLen)),
    at_start: idx === 0,
    at_end: end === fullContent.length,
  }
}

function buildCursorAnchor(fullContent, cursorOffset, ctxLen = 36) {
  assert.ok(cursorOffset >= 0 && cursorOffset <= fullContent.length)
  return {
    selected_text: '',
    prefix_context: fullContent.slice(Math.max(0, cursorOffset - ctxLen), cursorOffset),
    suffix_context: fullContent.slice(cursorOffset, Math.min(fullContent.length, cursorOffset + ctxLen)),
    at_start: cursorOffset === 0,
    at_end: cursorOffset === fullContent.length,
  }
}

function buildMultipartPdfBody(filename, pdfBuffer) {
  const boundary = '----m3bPdf_' + crypto.randomBytes(8).toString('hex')
  const body = Buffer.concat([
    Buffer.from(
      `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${filename}"\r\nContent-Type: application/pdf\r\n\r\n`,
      'utf-8',
    ),
    pdfBuffer,
    Buffer.from(`\r\n--${boundary}--\r\n`, 'utf-8'),
  ])
  return {
    contentType: `multipart/form-data; boundary=${boundary}`,
    body,
  }
}

function rawHttpRequest({ port, method = 'GET', path: reqPath, headers = {}, body = null }) {
  return new Promise((resolve, reject) => {
    let payload = null
    const finalHeaders = {
      Host: `127.0.0.1:${port}`,
      ...headers,
    }
    if (body !== null) {
      if (Buffer.isBuffer(body)) {
        payload = body
      } else if (typeof body === 'string') {
        payload = Buffer.from(body, 'utf-8')
      } else {
        payload = Buffer.from(JSON.stringify(body), 'utf-8')
        finalHeaders['Content-Type'] = finalHeaders['Content-Type'] || 'application/json'
      }
      finalHeaders['Content-Length'] = payload.length
    }

    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        method,
        path: reqPath,
        headers: finalHeaders,
      },
      (res) => {
        const chunks = []
        res.on('data', (c) => chunks.push(c))
        res.on('end', () => {
          const buf = Buffer.concat(chunks)
          const ct = String(res.headers['content-type'] || '')
          let json = null
          if (ct.includes('application/json')) {
            try {
              json = JSON.parse(buf.toString('utf-8'))
            } catch {
              json = null
            }
          }
          resolve({
            status: res.statusCode ?? 0,
            headers: res.headers,
            buffer: buf,
            text: buf.toString('utf-8'),
            json,
          })
        })
      },
    )
    req.on('error', reject)
    if (payload) req.write(payload)
    req.end()
  })
}

async function startBackendProcess(dataDir, sessionToken, extraEnv = {}) {
  const proc = spawn(PYTHON_EXE, ['-m', 'backend.main', '--data-dir', dataDir, '--no-browser'], {
    cwd: ROOT_DIR,
    env: {
      ...process.env,
      PAPERPILOT_SESSION_TOKEN: sessionToken,
      PAPERPILOT_ENABLE_FAULT_INJECTION: '1',
      ...extraEnv,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  let stdoutBuf = ''
  let stderrBuf = ''
  proc.stderr.on('data', (chunk) => {
    stderrBuf += chunk.toString('utf-8')
  })

  const readyInfo = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      proc.kill('SIGKILL')
      reject(new Error(`后端启动超时 (18s)。stderr:\n${stderrBuf}`))
    }, 18000)

    const rl = readline.createInterface({ input: proc.stdout })
    rl.on('line', (line) => {
      stdoutBuf += line + '\n'
      assert.equal(line.includes(sessionToken), false, '安全违规：stdout 泄露了 Session Token！')
      try {
        const parsed = JSON.parse(line.trim())
        if (parsed.event === 'ready') {
          clearTimeout(timer)
          resolve(parsed)
        }
      } catch {
        // ignore
      }
    })

    proc.once('exit', (code) => {
      clearTimeout(timer)
      reject(new Error(`后端就绪前意外退出 (code=${code})。stderr:\n${stderrBuf}`))
    })
  })

  async function stop() {
    if (proc.exitCode !== null) return
    await new Promise((resolve) => {
      proc.once('exit', () => resolve())
      proc.kill('SIGTERM')
      setTimeout(() => {
        if (proc.exitCode === null) {
          try {
            proc.kill('SIGKILL')
          } catch {
            // ignore
          }
        }
      }, 3000)
    })
  }

  return {
    proc,
    port: readyInfo.port,
    baseUrl: `http://127.0.0.1:${readyInfo.port}`,
    getAllLogs: () => `${stdoutBuf}\n${stderrBuf}`,
    stop,
  }
}

/**
 * 原生 fetch + ReadableStream + TextDecoder('utf-8', { fatal: true }) 流式客户端（严禁 EventSource）
 */
async function consumeAiSseWithFetch(url, { method = 'GET', token, body, headers = {}, stopAfterDeltas = null, onDelta = null } = {}) {
  const controller = new AbortController()
  const reqHeaders = { ...headers }
  if (token) reqHeaders['X-Session-Token'] = token
  if (body !== undefined) reqHeaders['Content-Type'] = 'application/json'

  const res = await fetch(url, {
    method,
    headers: reqHeaders,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    signal: controller.signal,
  })

  const status = res.status
  const taskId = res.headers.get('x-task-id') || ''
  const reattached = res.headers.get('x-idempotent-reattached')
  if (!res.ok) {
    const errJson = await res.json().catch(() => null)
    return { ok: false, status, error: errJson, taskId }
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let buffer = ''
  let draftText = ''
  let lastSeq = 0
  let snapshotEvent = null
  let doneEvent = null
  let deltaCount = 0
  let rawChunkCount = 0
  let abortedByClient = false
  const deltaSeqs = []

  function processFrame(rawFrame) {
    if (!rawFrame.trim()) return
    let eventName = 'message'
    const dataLines = []
    for (const line of rawFrame.split(/\r?\n/)) {
      if (line.startsWith('event:')) eventName = line.slice(6).trim()
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
    }
    if (dataLines.length === 0) return
    const payload = JSON.parse(dataLines.join('\n'))

    if (eventName === 'snapshot') {
      snapshotEvent = payload
      draftText = payload.draft_text ?? ''
      lastSeq = payload.seq ?? 0
    } else if (eventName === 'delta') {
      if (payload.seq > lastSeq) {
        draftText += payload.text
        lastSeq = payload.seq
        deltaCount += 1
        deltaSeqs.push(payload.seq)
        if (onDelta) {
          onDelta({ taskId: taskId || snapshotEvent?.task_id, seq: payload.seq, deltaCount })
        }
      }
    } else if (eventName === 'done') {
      doneEvent = payload
      if (typeof payload.draft_text === 'string') {
        draftText = payload.draft_text
      }
    }
  }

  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) {
        buffer += decoder.decode()
        break
      }
      rawChunkCount += 1
      buffer += decoder.decode(value, { stream: true })
      let sepIdx
      while ((sepIdx = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, sepIdx)
        buffer = buffer.slice(sepIdx + 2)
        processFrame(frame)
        if (stopAfterDeltas !== null && deltaCount >= stopAfterDeltas) {
          abortedByClient = true
          controller.abort()
          break
        }
      }
      if (abortedByClient) break
    }
    if (buffer.trim() && !abortedByClient) {
      processFrame(buffer)
    }
  } catch (err) {
    if (!(abortedByClient && (err.name === 'AbortError' || err.code === 'ABORT_ERR'))) {
      throw err
    }
  } finally {
    try {
      await reader.cancel()
    } catch {
      // ignore
    }
  }

  return {
    ok: true,
    status,
    taskId: taskId || snapshotEvent?.task_id || doneEvent?.task_id || '',
    reattached,
    snapshotEvent,
    doneEvent,
    draftText,
    draftSha256: sha256(draftText),
    lastSeq,
    deltaCount,
    deltaSeqs,
    rawChunkCount,
    abortedByClient,
  }
}

/**
 * 启动本地可控 OpenAI-compatible Mock LLM 服务（同时支持查询扩展 JSON 响应与 AI 写作 SSE 增量流式响应）
 */
async function startControllableM3MockLlmServer() {
  const state = {
    streamRequests: 0,
    nonStreamRequests: 0,
    lastReceivedMessages: [],
    expansionDelayMs: 6,
  }

  function resolveStreamScenario(userContent) {
    if (userContent.includes('[SCENARIO:UTF8_SPLIT]')) {
      return {
        kind: 'sse',
        splitRawBytes: 5, // 故意按 5 字节硬切上游 SSE 帧，制造跨 TCP 分片截断汉字/Emoji 场景
        delayMs: 6,
        chunks: [
          '【多字节流式韧性测试🧪】',
          '收敛不等式 α + β ≤ γ（∑ᵢ xᵢ ≠ 0），',
          '生僻学术字“饕餮麤龘”📄 与既有引用 [@ref:PLACEHOLDER_KEEP] 保持无损，',
          '新增证据标注 [@ev:E001] 完整闭合。',
        ],
      }
    }
    if (userContent.includes('[SCENARIO:THROTTLE_BURST]')) {
      // 40 个高频微 token（每 3ms 一帧，总时长 ~130ms），验证 75ms 批量合写短事务节流显著减少 SQLite 写事务次数
      return {
        kind: 'sse',
        delayMs: 3,
        chunks: Array.from({ length: 40 }, (_, i) => `段${i + 1}、`),
      }
    }
    if (userContent.includes('[SCENARIO:SLOW_RESUME]')) {
      return {
        kind: 'sse',
        delayMs: 22,
        chunks: Array.from({ length: 24 }, (_, i) => `[续传分片#${String(i + 1).padStart(2, '0')}]`),
      }
    }
    if (userContent.includes('[SCENARIO:UPSTREAM_503]')) {
      return { kind: 'http_503' }
    }
    if (userContent.includes('[SCENARIO:INSUFFICIENT_EVIDENCE]')) {
      // 故意在拒答解释中夹带 [@ev:E001] 诱捕标记，验证后端强制剥离并确保零非法引用写入
      return {
        kind: 'sse',
        delayMs: 8,
        chunks: [
          '【证据不足】当前项目文献库仅包含计算机检索与双栏 PDF 解析文献（如候选 [@ev:E001]），',
          '缺失 CRISPR-Cas9 基因编辑脱靶效应的实证数据；建议补充分子生物学与 GUIDE-seq 全基因组测序方向的文献。',
        ],
      }
    }
    if (userContent.includes('[SCENARIO:MALFORMED_NON_GREEDY]')) {
      const m = userContent.match(/\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\]/)
      const origRef = m ? m[0] : '[@ref:pref_x#occ_x]'
      return {
        kind: 'sse',
        delayMs: 5,
        chunks: [
          '改写句子前半段写出了未闭合的损坏标记 [@ref:broken_half# ',
          `紧接着后半句仍然完整保留了原合法引用 ${origRef}。`,
        ],
      }
    }
    if (userContent.includes('[SCENARIO:MISSING_ORIG_REF]')) {
      return {
        kind: 'sse',
        delayMs: 5,
        chunks: ['改写后的学术句子不慎遗漏了原选区中的正式引用标记。'],
      }
    }
    if (userContent.includes('[SCENARIO:DUPLICATE_OCC_ID]')) {
      const m = userContent.match(/\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\]/)
      const origRef = m ? m[0] : '[@ref:pref_x#occ_x]'
      return {
        kind: 'sse',
        delayMs: 5,
        chunks: [`前句保留了 ${origRef}，后句又违规复制了同一个胶囊 ${origRef}。`],
      }
    }
    if (userContent.includes('[SCENARIO:MIXED_VALID_AND_HALLUCINATED_EV]')) {
      return {
        kind: 'sse',
        delayMs: 5,
        chunks: ['前半句引用真实证据 [@ev:E001]，后半句捏造不存在的证据 [@ev:E999]。'],
      }
    }
    if (userContent.includes('[SCENARIO:PROMOTE_DUAL_EVIDENCES]')) {
      return {
        kind: 'sse',
        delayMs: 8,
        chunks: [
          '实证研究表明，片上分块重算策略显著降低了高带宽显存读写开销 [@ev:E001]，',
          '同时无页码标签扫描件的物理页定位必须与引文印刷页严格解耦 [@ev:E002]。',
        ],
      }
    }
    if (userContent.includes('[SCENARIO:PROMOTE_E001_ONLY]')) {
      return {
        kind: 'sse',
        delayMs: 8,
        chunks: [
          '基于本地优先架构的检索分级机制能够稳定支撑学术溯源写作 [@ev:E001]。',
        ],
      }
    }
    // 默认正常改写（自动保留选区中已有的全部 [@ref:...]）
    const existingRefs = [...userContent.matchAll(/\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\]/g)].map((m) => m[0])
    const uniqueRefs = [...new Set(existingRefs)]
    const refTail = uniqueRefs.length > 0 ? ` ${uniqueRefs.join('')}` : ''
    return {
      kind: 'sse',
      delayMs: 10,
      chunks: [
        '经学术化精炼改写：本地优先工作流通过严格的事务隔离保障了稿件安全',
        `${refTail}。`,
      ],
    }
  }

  const srv = http.createServer((req, res) => {
    const bodyChunks = []
    req.on('data', (c) => bodyChunks.push(c))
    req.on('end', async () => {
      let body = {}
      try {
        body = JSON.parse(Buffer.concat(bodyChunks).toString('utf-8'))
      } catch {
        body = {}
      }

      const messages = Array.isArray(body.messages) ? body.messages : []
      state.lastReceivedMessages = messages
      const userMsg = [...messages].reverse().find((m) => m?.role === 'user')?.content || ''

      if (!body.stream) {
        state.nonStreamRequests += 1
        if (userMsg.includes('[EXP_TIMEOUT_PROBE]')) {
          await sleep(800)
        } else {
          await sleep(state.expansionDelayMs)
        }
        if (userMsg.trim() === 'Reply with OK.') {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [{ index: 0, message: { role: 'assistant', content: 'OK' }, finish_reason: 'stop' }],
            }),
          )
          return
        }
        // 查询扩展 JSON 响应：支持跨语种语义搭救词映射
        let terms = ['SRAM tiling recomputation', 'FlashAttention HBM']
        if (userMsg.includes('双页码解耦无标签扫描')) {
          terms = ['UnlabeledScanAnchorM3B', 'dual page decoupling']
        }
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
        res.end(
          JSON.stringify({
            choices: [
              {
                index: 0,
                message: { role: 'assistant', content: JSON.stringify({ terms }) },
                finish_reason: 'stop',
              },
            ],
          }),
        )
        return
      }

      // 流式 AI 写作响应 (stream === true)
      state.streamRequests += 1
      const scenario = resolveStreamScenario(userMsg)
      if (scenario.kind === 'http_503') {
        res.writeHead(503, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ error: 'Simulated upstream 503 failure' }))
        return
      }

      // 若是 UTF8_SPLIT 场景，将 PLACEHOLDER_KEEP 替换为真实选区引用
      const realRefMatch = userMsg.match(/\[@ref:[A-Za-z0-9_-]+#[A-Za-z0-9_-]+\]/)
      const chunksToSend = scenario.chunks.map((c) =>
        realRefMatch ? c.replace('[@ref:PLACEHOLDER_KEEP]', realRefMatch[0]) : c.replace(' [@ref:PLACEHOLDER_KEEP]', ''),
      )

      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      })

      let closed = false
      res.on('close', () => {
        closed = true
      })

      for (let i = 0; i < chunksToSend.length; i += 1) {
        if (closed) return
        await sleep(scenario.delayMs)
        if (closed) return
        const isLast = i === chunksToSend.length - 1
        const sseFrame =
          'data: ' +
          JSON.stringify({
            id: `chatcmpl-m3b-${i}`,
            choices: [
              {
                index: 0,
                delta: { content: chunksToSend[i] },
                finish_reason: isLast ? 'stop' : null,
              },
            ],
          }) +
          '\n\n'
        const rawBytes = Buffer.from(sseFrame, 'utf-8')
        if (scenario.splitRawBytes) {
          for (let offset = 0; offset < rawBytes.length; offset += scenario.splitRawBytes) {
            if (closed) return
            res.write(rawBytes.subarray(offset, offset + scenario.splitRawBytes))
            await sleep(1)
          }
        } else {
          res.write(rawBytes)
        }
      }

      if (!closed) {
        res.write('data: [DONE]\n\n')
        res.end()
      }
    })
  })

  await new Promise((resolve) => srv.listen(0, '127.0.0.1', resolve))
  const port = srv.address().port
  return {
    port,
    baseUrl: `http://127.0.0.1:${port}/v1`,
    state,
    close: () => new Promise((resolve) => srv.close(() => resolve())),
  }
}

function generateM3TestPdfs(outDir) {
  const pyScript = `
import json, sys, pymupdf
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)

# PDF 1：带明确 Page Labels 印刷页码 (p.88, p.89)，测试 STRONG 检索命中与有印刷页 [@ev:E001] 转正
d1 = pymupdf.open()
p1 = d1.new_page(width=595, height=842)
p1.insert_text(
    (60, 120),
    "FlashAttention SRAM tiling selective gradient recomputation reduces HBM memory traffic in backward pass.",
    fontsize=11,
)
p2 = d1.new_page(width=595, height=842)
p2.insert_text(
    (60, 120),
    "Guarded RRF coverage gate 0.75 preserves exact standard identifiers such as GB/T 7714-2025.",
    fontsize=11,
)
d1.set_page_labels([{"startpage": 0, "prefix": "", "style": "D", "firstpagenum": 88}])
pdf1_path = out / "flash_attention_labeled.pdf"
d1.save(str(pdf1_path))
d1.close()

# PDF 2：完全无 Page Labels 且无页眉页脚页码（printed_page 严格为 None），测试无印刷页 [@ev:E002] 转正绝不污染引文
d2 = pymupdf.open()
q1 = d2.new_page(width=595, height=842)
q1.insert_text(
    (60, 140),
    "Cover overview of local-first academic document provenance workflow.",
    fontsize=11,
)
q2 = d2.new_page(width=595, height=842)
q2.insert_text(
    (60, 140),
    "UnlabeledScanAnchorM3B physical page two without printed page number prevents citation pollution in SRAM workflows.",
    fontsize=11,
)
pdf2_path = out / "unlabeled_scan_provenance.pdf"
d2.save(str(pdf2_path))
d2.close()

print(json.dumps({"labeledPdf": str(pdf1_path), "unlabeledPdf": str(pdf2_path)}, ensure_ascii=False))
`
  const out = execFileSync(PYTHON_EXE, ['-c', pyScript, outDir], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

function queryLocatorCountInSqlite(dbPath, projectId) {
  const pyCode = `
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=10.0)
try:
    cnt = conn.execute("SELECT COUNT(*) FROM citation_locators WHERE project_id = ?;", (sys.argv[2],)).fetchone()[0]
    occs = [r[0] for r in conn.execute("SELECT occ_id FROM citation_locators WHERE project_id = ? ORDER BY created_at ASC;", (sys.argv[2],)).fetchall()]
finally:
    conn.close()
print(json.dumps({"count": cnt, "occ_ids": occs}))
`
  const out = execFileSync(PYTHON_EXE, ['-c', pyCode, dbPath, projectId], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

async function loadFrontendCitationBlackbox(tempDir) {
  const CSL = requireFromFrontend('citeproc')
  const srcDir = path.join(FRONTEND_DIR, 'src', 'citation')
  const outDir = path.join(tempDir, '_compiled_citation_m3b')
  fs.mkdirSync(outDir, { recursive: true })

  for (const file of ['pinyin.ts', 'engine.ts']) {
    const rawTs = fs.readFileSync(path.join(srcDir, file), 'utf-8')
    const patchedTs = rawTs
      .replace(/from '\.\/pinyin'/g, "from './pinyin.mjs'")
      .replace(/import type \{[\s\S]*?\} from '\.\/types'\s*/g, '')
    const strippedJs = stripTypeScriptTypes(patchedTs)
    const outFile = path.join(outDir, file.replace(/\.ts$/, '.mjs'))
    fs.writeFileSync(outFile, strippedJs, 'utf-8')
  }

  const engineMod = await import(pathToFileURL(path.join(outDir, 'engine.mjs')).href)
  const gb2025Xml = fs.readFileSync(path.join(srcDir, 'csl', 'gb7714-2025-numeric.csl'), 'utf-8')
  const apaXml = fs.readFileSync(path.join(srcDir, 'csl', 'apa.csl'), 'utf-8')
  const zhLocale = fs.readFileSync(path.join(srcDir, 'locales', 'locales-zh-CN.xml'), 'utf-8')
  const enLocale = fs.readFileSync(path.join(srcDir, 'locales', 'locales-en-US.xml'), 'utf-8')

  return engineMod.createCitationBlackbox({
    EngineCtor: CSL.Engine,
    styles: {
      'gb7714-2025': gb2025Xml,
      'apa-7th': apaXml,
    },
    locales: {
      'zh-CN': zhLocale,
      zh: zhLocale,
      'en-US': enLocale,
      en: enLocale,
    },
  })
}

async function runMilestone3BE2E() {
  const pocHashBefore = snapshotPocDirectoryState()
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'CitePeg M3B验收_'))
  const dataDir = path.join(tempRoot, '外置 数据目录_M3B')
  const pdfDir = path.join(tempRoot, 'pdfs_fixture')

  let server1 = null
  let server2 = null
  let mockLlm = null
  const passed = []
  const logPass = (code, desc) => {
    console.log(`  [PASS] ${code} — ${desc}`)
    passed.push({ code, desc })
  }

  const mockApiKey = 'sk-mock-m3b-secret-' + crypto.randomBytes(8).toString('hex')

  try {
    console.log('======================================================================')
    console.log('CitePeg · 引锚 v1.0.0 — Milestone 3-B（检索分级定型 + AI 流式写作 + Draft Buffer 事务转正）验收')
    console.log(`测试外置数据目录（含中文与空格）: ${dataDir}`)
    console.log('======================================================================')

    const pdfs = generateM3TestPdfs(pdfDir)
    const renderProjectCitations = await loadFrontendCitationBlackbox(tempRoot)
    mockLlm = await startControllableM3MockLlmServer()

    const token1 = crypto.randomBytes(32).toString('base64url')
    server1 = await startBackendProcess(dataDir, token1)
    const auth1 = { 'X-Session-Token': token1 }
    const dbPath = path.join(dataDir, 'paperpilot.db')

    // 配置本地可控 Mock LLM 服务至外置 BYOK
    const byokSave = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: auth1,
      body: {
        base_url: mockLlm.baseUrl,
        model: 'mock-m3b-writer-v1',
        api_key: mockApiKey,
      },
    })
    assert.equal(byokSave.status, 200)

    // 创建测试项目并导入两篇测试文献 PDF（一篇有印刷页 88/89，一篇无印刷页 null）
    const projRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/projects',
      headers: auth1,
      body: { title: 'M3-B 流式写作与事务转正全链路验收论文', csl_style: 'gb7714-2025', seed_demo: false },
    })
    assert.equal(projRes.status, 201)
    const projectId = projRes.json.project_id
    const section1Id = projRes.json.sections[0].section_id

    const mp1 = buildMultipartPdfBody('flash_attention_labeled.pdf', fs.readFileSync(pdfs.labeledPdf))
    const imp1 = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth1, 'Content-Type': mp1.contentType },
      body: mp1.body,
    })
    assert.equal(imp1.status, 201)
    const prefLabeled = imp1.json.reference.pref_id
    assert.equal(imp1.json.pages_detail.pages[0].printed_page, '88')

    const mp2 = buildMultipartPdfBody('unlabeled_scan_provenance.pdf', fs.readFileSync(pdfs.unlabeledPdf))
    const imp2 = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth1, 'Content-Type': mp2.contentType },
      body: mp2.body,
    })
    assert.equal(imp2.status, 201)
    const prefUnlabeled = imp2.json.reference.pref_id
    assert.equal(imp2.json.pages_detail.pages[1].printed_page, null, '无标签扫描件第2页印刷页必须严格为 null')

    // ==================== M3B-01: NONE / WEAK / STRONG 三档检索接口契约校验 ====================
    // 1) 无候选片段 -> NONE
    const searchNone = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth1,
      body: { query: 'CompletelyNonExistentQuantumBiologyToken999', enable_query_expansion: false },
    })
    assert.equal(searchNone.status, 200)
    assert.equal(searchNone.json.retrieval_tier, 'NONE')
    assert.equal(searchNone.json.matched_doc_count, 0)
    assert.equal(searchNone.json.hits.length, 0)

    // 2) Top-5 存在单切片原始查询词（去停用词）IDF 覆盖率 >= 0.75 -> STRONG
    const searchStrong = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth1,
      body: { query: 'FlashAttention SRAM tiling recomputation', enable_query_expansion: false },
    })
    assert.equal(searchStrong.status, 200)
    assert.equal(searchStrong.json.retrieval_tier, 'STRONG')
    assert.ok(searchStrong.json.top5_max_orig_coverage >= 0.75)
    assert.ok(searchStrong.json.matched_doc_count >= 1)
    assert.equal(searchStrong.json.hits[0].hit_tier, 'STRONG')

    // 3) 语料库缺词按最大 IDF 计入分母，拉低单切片覆盖率 < 0.75 -> WEAK（绝不因分数隐藏结果！）
    const searchWeakUnknownIdf = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth1,
      body: {
        query: 'SRAM UnknownCorpusTermAlpha UnknownCorpusTermBeta',
        enable_query_expansion: false,
      },
    })
    assert.equal(searchWeakUnknownIdf.status, 200)
    assert.equal(
      searchWeakUnknownIdf.json.retrieval_tier,
      'WEAK',
      '语料库缺词按最大 IDF 计入分母后覆盖率 < 0.75 必须归为 WEAK',
    )
    assert.equal(
      searchWeakUnknownIdf.json.matched_doc_count,
      2,
      '两篇含 SRAM 的文献均应被返回并准确统计 matched_doc_count=2，绝不因低分隐藏结果',
    )
    assert.ok(searchWeakUnknownIdf.json.hits.every((h) => h.hit_tier === 'WEAK'))

    // 4) 跨语种语义搭救（0 原始词重合 -> WEAK）及扩展超时降级为单通道时真题不被误杀校验
    const searchSemanticWeak = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth1,
      body: {
        query: '双页码解耦无标签扫描',
        enable_query_expansion: true,
        expander_provider: 'byok',
        timeout_ms: 2000,
      },
    })
    assert.equal(searchSemanticWeak.status, 200)
    assert.equal(searchSemanticWeak.json.retrieval_tier, 'WEAK')
    assert.ok(searchSemanticWeak.json.hits.length >= 1, 'WEAK 语义搭救结果绝不可被隐藏')
    assert.equal(searchSemanticWeak.json.hits[0].pref_id, prefUnlabeled)

    // 扩展超时降级为单通道（basic）时，真题同样正常返回，无任何 0.030 阈值误杀
    const searchTimeoutFallback = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth1,
      body: {
        query: 'SRAM [EXP_TIMEOUT_PROBE]',
        enable_query_expansion: true,
        expander_provider: 'byok',
        timeout_ms: 150,
      },
    })
    assert.equal(searchTimeoutFallback.status, 200)
    assert.equal(searchTimeoutFallback.json.search_mode, 'basic')
    assert.equal(searchTimeoutFallback.json.degraded, true)
    assert.equal(searchTimeoutFallback.json.retrieval_tier, 'WEAK')
    assert.ok(searchTimeoutFallback.json.hits.length >= 2, '扩展超时降级单通道时绝不可误杀本地命中结果')

    logPass(
      'M3B-01 检索分级接口定型 (NONE / WEAK / STRONG)',
      '彻底移除 0.030 阈值：空结果->NONE、Top-5 覆盖率>=0.75->STRONG、缺词最大IDF分母/语义搭救/扩展超时单通道->WEAK 且命中篇数与候选完整保留',
    )

    // 写入带既有正式引用 [@ref:prefLabeled#oinit001] 的基础多段学术章节
    const PARA_1 = '## 一、引言\n\n本地优先学术写作软件需要兼顾隐私保护与排版严谨性。'
    const PARA_2 = `既有文献指出注意力分块策略可优化显存带宽 [@ref:${prefLabeled}#oinit001]，但缺乏本地事务级引文转正机制。`
    const PARA_3 = '下文将进一步探讨流式草稿隔离与并发冲突保护模型。'
    const BASE_SECTION_MD = `${PARA_1}\n\n${PARA_2}\n\n${PARA_3}`

    const initSecRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${section1Id}`,
      headers: auth1,
      body: {
        title: '一、引言',
        content: BASE_SECTION_MD,
        expected_version: 1,
        locators_upsert: [
          { occ_id: 'oinit001', pref_id: prefLabeled, physical_page: 1, printed_page: '88' },
        ],
      },
    })
    assert.equal(initSecRes.status, 200)
    const revBeforeAi = initSecRes.json.project_revision
    let currentSecVersion = initSecRes.json.section.version

    // ==================== M3B-02: fetch 流式（禁用 EventSource）+ 5-byte UTF-8 多字节跨 chunk 硬切 + 50-100ms 节流 ====================
    // 验证不带自定义头 X-Session-Token（模拟原生 EventSource 行为）直接 401 拒绝
    const noTokenStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: null,
        body: {
          request_id: 'req_unauth_probe',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '未鉴权探针',
        },
      },
    )
    assert.equal(noTokenStream.ok, false)
    assert.equal(noTokenStream.status, 401, '缺少 X-Session-Token 必须 401 拦截，强制使用 fetch 自定义头流式')

    // 双重 5 字节硬切 UTF-8 测试：上游 Mock LLM 5 字节切分 SSE + 后端下行 X-PaperPilot-Stream-Chunk-Bytes: 5 切分字节流
    const utf8Stream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        headers: { 'X-PaperPilot-Stream-Chunk-Bytes': '5' },
        body: {
          request_id: 'req_m3b_utf8_split',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '多字节边界压测 [SCENARIO:UTF8_SPLIT]',
          retrieval_query: 'FlashAttention SRAM tiling recomputation',
        },
      },
    )
    assert.equal(utf8Stream.ok, true)
    assert.equal(
      utf8Stream.doneEvent.status,
      'completed',
      `UTF-8 流式任务意外失败: ${JSON.stringify(utf8Stream.doneEvent)}`,
    )
    assert.equal(utf8Stream.draftText.includes('\uFFFD'), false, '严禁出现任何 UTF-8 截断乱码符')
    assert.ok(utf8Stream.draftText.includes('饕餮麤龘'))
    assert.ok(utf8Stream.draftText.includes('🧪'))
    assert.ok(utf8Stream.draftText.includes('📄'))
    assert.ok(utf8Stream.draftText.includes(`[@ref:${prefLabeled}#oinit001]`))
    assert.ok(utf8Stream.draftText.includes('[@ev:E001]'))
    assert.equal(utf8Stream.draftSha256, utf8Stream.doneEvent.draft_text_sha256)
    assert.ok(utf8Stream.rawChunkCount > 60, `应收到碎字节 chunk 流，实际 rawChunkCount=${utf8Stream.rawChunkCount}`)

    // 验证 50-100ms 批量合写短事务节流：连续 40 个高频 token（间隔 3ms），SQLite 写盘批次远小于 40 次
    const metricsBeforeBurst = (
      await rawHttpRequest({ port: server1.port, path: '/api/ai/metrics', headers: auth1 })
    ).json
    assert.ok(
      metricsBeforeBurst.flush_interval_ms >= 50 && metricsBeforeBurst.flush_interval_ms <= 100,
      `流式合写节流窗口必须位于 50-100ms 之间，实际 ${metricsBeforeBurst.flush_interval_ms}ms`,
    )
    const burstStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: {
          request_id: 'req_m3b_throttle_burst',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '高频流式节流测试 [SCENARIO:THROTTLE_BURST]',
          use_local_evidence: false,
        },
      },
    )
    assert.equal(burstStream.ok, true)
    assert.equal(burstStream.deltaCount, 40)
    const metricsAfterBurst = (
      await rawHttpRequest({ port: server1.port, path: '/api/ai/metrics', headers: auth1 })
    ).json
    const burstFlushes = metricsAfterBurst.db_flush_batches_total - metricsBeforeBurst.db_flush_batches_total
    assert.ok(
      burstFlushes >= 1 && burstFlushes <= 8,
      `40 个 3ms 高频 delta 经 75ms 批量合写节流后写库次数应显著压缩 (1..8)，实际 ${burstFlushes}`,
    )

    logPass(
      'M3B-02 fetch 增量流式、UTF-8 跨 chunk 韧性与 50-100ms 合写节流',
      `双端 5-byte 碎块切分 (${utf8Stream.rawChunkCount} chunks) 零乱码且 SHA-256 一致；40 帧高频 token 节流合写仅触发 ${burstFlushes} 次短写事务`,
    )

    // ==================== M3B-03: 浏览器断连不杀后台任务 + 无 offset 基于原子快照与 seq 断线续传 ====================
    const partialStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: {
          request_id: 'req_m3b_disconnect_resume',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '断线无 offset 续传测试 [SCENARIO:SLOW_RESUME]',
          use_local_evidence: false,
        },
        stopAfterDeltas: 4,
      },
    )
    assert.equal(partialStream.abortedByClient, true)
    const resumeTaskId = partialStream.taskId
    const seqAtAbort = partialStream.lastSeq
    assert.equal(seqAtAbort, 4)

    await sleep(110)
    const midSnapRes = await rawHttpRequest({
      port: server1.port,
      path: `/api/projects/${projectId}/ai/tasks/${resumeTaskId}`,
      headers: auth1,
    })
    assert.equal(midSnapRes.status, 200)
    assert.equal(midSnapRes.json.subscribers_count, 0, '客户端断连后必须立即清理订阅队列防泄漏')
    assert.ok(
      midSnapRes.json.seq > seqAtAbort,
      `客户端断连绝不可杀死后台任务：midSeq=${midSnapRes.json.seq} 应大于断连时 seq=${seqAtAbort}`,
    )

    // 不携带任何客户端 offset 重连 GET .../stream
    const resumedStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/tasks/${resumeTaskId}/stream`,
      {
        method: 'GET',
        token: token1,
      },
    )
    assert.equal(resumedStream.ok, true)
    assert.ok(resumedStream.snapshotEvent.seq >= midSnapRes.json.seq, '首帧 snapshot 必须携带最新已生成全量快照')
    for (let i = 0; i < resumedStream.deltaSeqs.length; i += 1) {
      assert.ok(resumedStream.deltaSeqs[i] > resumedStream.snapshotEvent.seq, '续传 delta.seq 必须严格大于 snapshot.seq')
      if (i > 0) assert.equal(resumedStream.deltaSeqs[i], resumedStream.deltaSeqs[i - 1] + 1)
    }
    assert.equal(resumedStream.doneEvent.status, 'completed')
    const expectedFullResumeText = Array.from(
      { length: 24 },
      (_, i) => `[续传分片#${String(i + 1).padStart(2, '0')}]`,
    ).join('')
    assert.equal(resumedStream.draftText, expectedFullResumeText, '断线续传拼接草稿必须零重字、零漏字')

    logPass(
      'M3B-03 断连后台存活与无 offset 原子快照 + seq 续传',
      `seq=4 断连后后台推进至 seq=${midSnapRes.json.seq}（订阅归零），无 offset 续传首帧 snapshot(seq=${resumedStream.snapshotEvent.seq}) + ${resumedStream.deltaCount} 条增量 delta 100% 字节一致`,
    )

    // ==================== M3B-04: request_id 20 并发雷群幂等防重 + 不可逆终态机 ====================
    const herdReqId = 'req_m3b_herd_20x'
    const herdPayload = {
      request_id: herdReqId,
      section_id: section1Id,
      base_version: currentSecVersion,
      anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
      prompt: '雷群幂等压测指令',
      use_local_evidence: false,
    }
    const streamCallsBeforeHerd = mockLlm.state.streamRequests
    const herdResults = await Promise.all(
      Array.from({ length: 20 }, () =>
        consumeAiSseWithFetch(`${server1.baseUrl}/api/projects/${projectId}/ai/generate`, {
          method: 'POST',
          token: token1,
          body: herdPayload,
        }),
      ),
    )
    assert.equal(herdResults.every((r) => r.ok && r.doneEvent?.status === 'completed'), true)
    assert.equal(new Set(herdResults.map((r) => r.taskId)).size, 1, '20 并发必须收敛到唯一 task_id')
    assert.equal(new Set(herdResults.map((r) => r.draftSha256)).size, 1, '20 并发草稿 SHA-256 必须一致')
    assert.equal(herdResults.filter((r) => r.reattached === 'false').length, 1, '仅允许 1 个新建，其余 19 个附着')
    assert.equal(
      mockLlm.state.streamRequests - streamCallsBeforeHerd,
      1,
      '20 并发相同 request_id 必须严格仅调用上游 LLM 1 次！',
    )

    // 相同 request_id 篡改 prompt -> 409 IDEMPOTENCY_PAYLOAD_MISMATCH
    const mismatchRes = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: { ...herdPayload, prompt: '被篡改的不同指令' },
      },
    )
    assert.equal(mismatchRes.ok, false)
    assert.equal(mismatchRes.status, 409)
    assert.equal(mismatchRes.error.detail.code, 'IDEMPOTENCY_PAYLOAD_MISMATCH')

    // 不可逆终态机校验：1) 对已 completed 任务发送 cancel -> 严格保持 completed；2) 活跃 running 任务 cancel -> cancelled；3) 上游 503 -> failed
    const herdTaskId = herdResults[0].taskId
    const lateCancelRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${herdTaskId}/cancel`,
      headers: auth1,
    })
    assert.equal(lateCancelRes.status, 200)
    assert.equal(lateCancelRes.json.status, 'completed', '终态不可逆：已 completed 任务绝不可回退为 cancelled')

    let liveCancelSent = false
    const liveCancelStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: {
          request_id: 'req_m3b_live_cancel',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '活跃取消测试 [SCENARIO:SLOW_RESUME]',
          use_local_evidence: false,
        },
        onDelta: ({ taskId, deltaCount }) => {
          if (!liveCancelSent && deltaCount === 3 && taskId) {
            liveCancelSent = true
            void rawHttpRequest({
              port: server1.port,
              method: 'POST',
              path: `/api/projects/${projectId}/ai/tasks/${taskId}/cancel`,
              headers: auth1,
            })
          }
        },
      },
    )
    assert.equal(liveCancelStream.doneEvent.status, 'cancelled')
    assert.equal(liveCancelStream.doneEvent.terminal_reason, 'user_cancelled')
    assert.ok(liveCancelStream.lastSeq >= 3 && liveCancelStream.lastSeq < 24)

    const failedStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: {
          request_id: 'req_m3b_upstream_fail',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildAnchor(BASE_SECTION_MD, PARA_2),
          prompt: '上游故障终态测试 [SCENARIO:UPSTREAM_503]',
          use_local_evidence: false,
        },
      },
    )
    assert.equal(failedStream.doneEvent.status, 'failed')
    const adoptFailedRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${failedStream.taskId}/adopt`,
      headers: auth1,
      body: {},
    })
    assert.equal(adoptFailedRes.status, 409)
    assert.equal(adoptFailedRes.json.detail.code, 'TASK_FAILED')

    logPass(
      'M3B-04 request_id 20 并发雷群幂等与不可逆终态机',
      '20 并发仅调用 LLM 1 次 (异体 409)；running->completed/cancelled/failed 终态严格不可逆，失败任务禁采纳',
    )

    // ==================== M3B-05: Draft Buffer 严格隔离与 project_revision 零递增边界 + 进程彻底重启恢复 ====================
    // 经过前面多轮生成、节流落盘、续传、取消、失败后，核验章节正文与 project_revision 纹丝未动！
    const projCheckAfterDrafts = (
      await rawHttpRequest({ port: server1.port, path: `/api/projects/${projectId}`, headers: auth1 })
    ).json
    assert.equal(
      projCheckAfterDrafts.project_revision,
      revBeforeAi,
      `严重违规：流式更新/取消/失败 Draft Buffer 期间不得递增 project_revision（期望 ${revBeforeAi}，实际 ${projCheckAfterDrafts.project_revision}）！`,
    )
    assert.equal(
      projCheckAfterDrafts.sections[0].content,
      BASE_SECTION_MD,
      '独立 Draft Buffer 隔离违规：采纳前绝不可修改编辑器章节正文！',
    )
    assert.equal(projCheckAfterDrafts.sections[0].version, currentSecVersion)

    // 生成一条待重启恢复的带双证据（E001 有印刷页 88 + E002 无印刷页 null）的未采纳 Draft Buffer
    const cursorAtEndOfPara2 = BASE_SECTION_MD.indexOf(PARA_2) + PARA_2.length
    const persistDraftStream = await consumeAiSseWithFetch(
      `${server1.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token1,
        body: {
          request_id: 'req_m3b_restart_recovery_draft',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildCursorAnchor(BASE_SECTION_MD, cursorAtEndOfPara2),
          prompt: '在光标处补充双文献溯源论断 [SCENARIO:PROMOTE_DUAL_EVIDENCES]',
          retrieval_query: 'SRAM',
          top_k_evidences: 5,
        },
      },
    )
    assert.equal(persistDraftStream.ok, true)
    assert.equal(persistDraftStream.doneEvent.status, 'completed')
    const persistedTaskId = persistDraftStream.taskId
    const persistedSha = persistDraftStream.draftSha256

    // 生成完成后再次确认尚未采纳前 project_revision 依然 +0！
    const projBeforeRestart = (
      await rawHttpRequest({ port: server1.port, path: `/api/projects/${projectId}`, headers: auth1 })
    ).json
    assert.equal(projBeforeRestart.project_revision, revBeforeAi)

    // 彻底关闭后端进程 server1，模拟用户关闭软件并重新启动全新后端进程 server2！
    assert.equal(server1.getAllLogs().includes(mockApiKey), false, '进程 1 日志严禁泄露 BYOK API Key')
    await server1.stop()
    server1 = null

    const token2 = crypto.randomBytes(32).toString('base64url')
    server2 = await startBackendProcess(dataDir, token2)
    const auth2 = { 'X-Session-Token': token2 }

    const reopenedProj = (
      await rawHttpRequest({ port: server2.port, path: `/api/projects/${projectId}`, headers: auth2 })
    ).json
    assert.equal(
      reopenedProj.project_revision,
      revBeforeAi,
      '重启软件并恢复未采纳 Draft Buffer 绝不可递增 project_revision',
    )
    assert.ok(reopenedProj.active_ai_draft, '重开项目必须直接从 SQLite 恢复未采纳的 active_ai_draft')
    assert.equal(reopenedProj.active_ai_draft.task_id, persistedTaskId)
    assert.equal(reopenedProj.active_ai_draft.status, 'completed')
    assert.equal(sha256(reopenedProj.active_ai_draft.draft_text), persistedSha)
    assert.equal(reopenedProj.active_ai_draft.evidences.length, 2, '候选证据列表必须随 Draft Buffer 一并持久化恢复')

    logPass(
      'M3B-05 Draft Buffer 严格隔离、零递增 project_revision 与进程重启恢复',
      `多轮流式草稿操作期间 project_revision 恒为 v${revBeforeAi}、正文零侵入；后端彻底重启后重开项目 100% 无损恢复未采纳 Draft Buffer`,
    )

    // ==================== M3B-06: [@ev:E001] 事务回滚零孤儿 + 单事务转正 (+1 rev) + 双页码无污染校验 ====================
    const locAuditBeforeAdopt = queryLocatorCountInSqlite(dbPath, projectId)
    assert.equal(locAuditBeforeAdopt.count, 1) // 仅有初始 oinit001

    // 1) 注入受控中途故障 adopt_fail_after_locator_flush（在 CitationLocator 已 flush 入事务后抛错），验证整事务原子回滚零孤儿！
    const rollbackFaultRes = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${persistedTaskId}/adopt`,
      headers: {
        ...auth2,
        'X-PaperPilot-Fault-Inject': 'adopt_fail_after_locator_flush',
      },
      body: {},
    })
    assert.equal(rollbackFaultRes.status, 500)
    const locAuditAfterRollback = queryLocatorCountInSqlite(dbPath, projectId)
    assert.equal(
      locAuditAfterRollback.count,
      1,
      `严重事务漏洞：采纳中途失败后残留了孤儿 CitationLocator 记录: ${JSON.stringify(locAuditAfterRollback)}`,
    )
    const projAfterRollback = (
      await rawHttpRequest({ port: server2.port, path: `/api/projects/${projectId}`, headers: auth2 })
    ).json
    assert.equal(projAfterRollback.project_revision, revBeforeAi, '回滚后 project_revision 必须保持不变')
    assert.equal(projAfterRollback.sections[0].content, BASE_SECTION_MD, '回滚后章节正文必须保持原样')

    // 2) 首段新增无关文字（不触碰光标前后 36 字上下文），再并发 5 路双击采纳该重启恢复的草稿！
    const prependedContent = `> 导读提示：本节新增一句无冲突导语。\n\n${BASE_SECTION_MD}`
    const manualSaveBeforeAdopt = await rawHttpRequest({
      port: server2.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${section1Id}`,
      headers: auth2,
      body: {
        title: '一、引言',
        content: prependedContent,
        expected_version: currentSecVersion,
        locators_upsert: [],
      },
    })
    assert.equal(manualSaveBeforeAdopt.status, 200)
    currentSecVersion = manualSaveBeforeAdopt.json.section.version
    const revAfterManualSave = manualSaveBeforeAdopt.json.project_revision
    assert.equal(revAfterManualSave, revBeforeAi + 1, '手动保存正文必须正常递增 project_revision (+1)')

    // 5 并发同时采纳同一 task_id：严格 1 个 200 OK（rebased=true, project_revision +1），4 个 409 ALREADY_ADOPTED！
    const concurrentAdopts = await Promise.all(
      Array.from({ length: 5 }, () =>
        rawHttpRequest({
          port: server2.port,
          method: 'POST',
          path: `/api/projects/${projectId}/ai/tasks/${persistedTaskId}/adopt`,
          headers: auth2,
          body: {},
        }),
      ),
    )
    const okAdopts = concurrentAdopts.filter((r) => r.status === 200)
    const dupAdopts = concurrentAdopts.filter((r) => r.status === 409 && r.json?.detail?.code === 'ALREADY_ADOPTED')
    assert.equal(okAdopts.length, 1, '并发双击采纳必须严格仅成功 1 次')
    assert.equal(dupAdopts.length, 4, '其余 4 次并发采纳必须被 ALREADY_ADOPTED 拦截')

    const adoptData = okAdopts[0].json
    assert.equal(adoptData.rebased, true, '首段新增无关文字后应通过上下文锚点精准重定位 (rebased=true)')
    assert.equal(adoptData.project_revision, revAfterManualSave + 1, '草稿事务转正必须精确递增 project_revision 一次 (+1)')
    assert.equal(adoptData.promoted_evidences.length, 2)
    assert.equal(adoptData.section.content.includes('[@ev:'), false, '转正后正文不得残留任何临时 [@ev:...] 标记')

    // 核验双页码解耦：有印刷页的文献记录 printed_page='88'，无印刷页的文献严格 printed_page=null，前端 citeproc-js 渲染零物理页污染！
    const promLabeled = adoptData.promoted_evidences.find((p) => p.pref_id === prefLabeled)
    const promUnlabeled = adoptData.promoted_evidences.find((p) => p.pref_id === prefUnlabeled)
    assert.ok(promLabeled && promUnlabeled, '两篇证据均应完成转正')
    assert.equal(promLabeled.physical_page, 1)
    assert.equal(promLabeled.printed_page, '88')
    assert.equal(promUnlabeled.physical_page, 2)
    assert.equal(promUnlabeled.printed_page, null, '无印刷页证据转正后 printed_page 必须严格为 null')

    const projAfterAdopt = (
      await rawHttpRequest({ port: server2.port, path: `/api/projects/${projectId}`, headers: auth2 })
    ).json
    assert.equal(projAfterAdopt.active_ai_draft, null, '已采纳草稿不应再作为未采纳 active_ai_draft 弹出')
    const cslRendered = renderProjectCitations({
      style: 'gb7714-2025',
      sectionsMarkdown: projAfterAdopt.sections.map((s) => s.content),
      references: projAfterAdopt.references,
      locators: projAfterAdopt.locators,
    })
    assert.equal(cslRendered.pillLabelsByOcc[promLabeled.occ_id], '[1]88', '有印刷页文献应渲染出印刷页码 88')
    assert.equal(
      cslRendered.pillLabelsByOcc[promUnlabeled.occ_id],
      '[2]',
      '无印刷页文献（物理页 2）渲染引文必须为纯 [2]，绝不可把物理页码 2 混入引文！',
    )

    currentSecVersion = adoptData.new_version

    logPass(
      'M3B-06 [@ev:E001] 单事务转正、中途异常回滚零孤儿与双页码防污染',
      '中途异常回滚 SQLite 零孤儿记录；5 并发采纳 1 胜 4 拒且 project_revision 精确 +1；有印刷页渲染 [1]88、无印刷页物理页 2 严格渲染 [2] 零污染',
    )

    // ==================== M3B-07: 选区上下文冲突拦截（绝不自动合并）与引用防丢/非贪婪防吞噬校验 ====================
    const latestContent = projAfterAdopt.sections[0].content

    // 1) 文首 at_start 边界破坏冲突 + 选区被改冲突 + 多处重复片段歧义冲突
    const startLine = '> 导读提示：本节新增一句无冲突导语。'
    const startAnchor = buildAnchor(latestContent, startLine)
    assert.equal(startAnchor.at_start, true)
    const startStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_conflict_at_start',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: startAnchor,
          prompt: '改写导语',
          use_local_evidence: false,
        },
      },
    )
    assert.equal(startStream.doneEvent.status, 'completed')

    // 生成期间在文档最开头插入了新字符，且末尾追加两处重复句子制造歧义样本
    const DUP_SENTENCE = '重复片段歧义测试锚点句子。'
    const modifiedAtVeryTop = `【顶部新插文字】${latestContent}\n\n${DUP_SENTENCE}\n\n${DUP_SENTENCE}`
    const topEditRes = await rawHttpRequest({
      port: server2.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${section1Id}`,
      headers: auth2,
      body: {
        title: '一、引言',
        content: modifiedAtVeryTop,
        expected_version: currentSecVersion,
        locators_upsert: [],
      },
    })
    assert.equal(topEditRes.status, 200)
    currentSecVersion = topEditRes.json.section.version

    const adoptAtStartConflict = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${startStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptAtStartConflict.status, 409, '破坏 at_start 边界必须 409 拦截，绝不自动合并')
    assert.equal(adoptAtStartConflict.json.detail.code, 'CONFLICT_CONTEXT_MODIFIED')

    // 2) 多处相同文本歧义 -> 409 CONFLICT_AMBIGUOUS_MATCH
    const ambigStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_conflict_ambig',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: {
            selected_text: DUP_SENTENCE,
            prefix_context: '',
            suffix_context: '',
            at_start: false,
            at_end: false,
          },
          prompt: '改写重复句子',
          use_local_evidence: false,
        },
      },
    )
    const adoptAmbig = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${ambigStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptAmbig.status, 409)
    assert.equal(adoptAmbig.json.detail.code, 'CONFLICT_AMBIGUOUS_MATCH')

    // 3) 引用完整性与非贪婪正则防吞噬校验：
    //    - 未闭合残缺标记后紧跟合法引用 [@ref:prefLabeled#oinit001] -> 必须报 malformed_refs 且 missing_refs 为空（证明未吞噬后文合法引用！）
    const sentWithRef = `既有文献指出注意力分块策略可优化显存带宽 [@ref:${prefLabeled}#oinit001]`
    const refAnchor = buildAnchor(modifiedAtVeryTop, sentWithRef)

    const malformedStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_malformed_nongreedy',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: refAnchor,
          prompt: '测试非贪婪引用正则 [SCENARIO:MALFORMED_NON_GREEDY]',
          use_local_evidence: false,
        },
      },
    )
    const adoptMalformed = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${malformedStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptMalformed.status, 422)
    assert.equal(adoptMalformed.json.detail.code, 'CITATION_INTEGRITY_FAILED')
    assert.deepEqual(
      adoptMalformed.json.detail.report.missing_refs,
      [],
      '非贪婪引用正则绝不可将未闭合标记后方的合法 [@ref:...] 吞噬误判为 missing_refs！',
    )
    assert.ok(adoptMalformed.json.detail.report.malformed_refs.length >= 1)

    //    - 遗漏原选区既有引用 -> 422 CITATION_MISSING
    const missingRefStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_missing_orig_ref',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: refAnchor,
          prompt: '测试遗漏原引用 [SCENARIO:MISSING_ORIG_REF]',
          use_local_evidence: false,
        },
      },
    )
    const adoptMissing = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${missingRefStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptMissing.status, 422)
    assert.equal(adoptMissing.json.detail.code, 'CITATION_MISSING')

    //    - 重复复制同一个 #occ_id -> 422 CITATION_INTEGRITY_FAILED
    const dupOccStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_dup_occ',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: refAnchor,
          prompt: '测试重复 occ_id [SCENARIO:DUPLICATE_OCC_ID]',
          use_local_evidence: false,
        },
      },
    )
    const adoptDupOcc = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${dupOccStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptDupOcc.status, 422)
    assert.equal(adoptDupOcc.json.detail.code, 'CITATION_INTEGRITY_FAILED')
    assert.equal(adoptDupOcc.json.detail.report.duplicate_occ_refs.length, 1)

    //    - 合法 [@ev:E001] 混搭幻觉 [@ev:E999] -> 422 拦截且 0 孤儿记录写入
    const locCountBeforeHalluc = queryLocatorCountInSqlite(dbPath, projectId).count
    const mixedEvStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_mixed_halluc_ev',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildCursorAnchor(modifiedAtVeryTop, modifiedAtVeryTop.length),
          prompt: '测试混合幻觉证据拦截 [SCENARIO:MIXED_VALID_AND_HALLUCINATED_EV]',
          retrieval_query: 'SRAM',
        },
      },
    )
    const adoptMixedEv = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${mixedEvStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptMixedEv.status, 422)
    assert.equal(adoptMixedEv.json.detail.code, 'CITATION_INTEGRITY_FAILED')
    assert.equal(queryLocatorCountInSqlite(dbPath, projectId).count, locCountBeforeHalluc, '混合幻觉拦截后必须零孤儿记录')

    logPass(
      'M3B-07 选区冲突拦截与非贪婪引用完整性校验',
      'at_start 边界冲突/多处重复歧义 409 拒自动合并；非贪婪正则精准识别残缺标记且不吞噬后文引用，遗漏引用/重复 occ_id/混合幻觉证据全 422 零孤儿拦截',
    )

    // ==================== M3B-08: 搜索与 AI 职责解耦 — WEAK/STRONG 全送 LLM &「证据不足」不插引用且返回补证建议 ====================
    const locCountBeforeInsuff = queryLocatorCountInSqlite(dbPath, projectId).count
    const revBeforeInsuff = (
      await rawHttpRequest({ port: server2.port, path: `/api/projects/${projectId}`, headers: auth2 })
    ).json.project_revision

    // 传入一条 WEAK 检索查询（SRAM + 缺词），验证 WEAK 候选确实被完整传给上游 LLM messages，且当 LLM 判定【证据不足】时：
    // 1) 剥离所有 [@ev:...] 标记（零引用生成）；2) 提取友好补证方向建议；3) adopt 接口 422 INSUFFICIENT_EVIDENCE 拦截
    const insuffStream = await consumeAiSseWithFetch(
      `${server2.baseUrl}/api/projects/${projectId}/ai/generate`,
      {
        method: 'POST',
        token: token2,
        body: {
          request_id: 'req_m3b_insufficient_evidence',
          section_id: section1Id,
          base_version: currentSecVersion,
          anchor: buildCursorAnchor(modifiedAtVeryTop, modifiedAtVeryTop.length),
          prompt: '请论述 CRISPR-Cas9 基因编辑脱靶测序机制 [SCENARIO:INSUFFICIENT_EVIDENCE]',
          retrieval_query: 'SRAM UnknownBiotechCrisprToken',
        },
      },
    )
    assert.equal(insuffStream.ok, true)
    assert.equal(insuffStream.doneEvent.status, 'completed')
    assert.equal(insuffStream.doneEvent.terminal_reason, 'insufficient_evidence')
    assert.equal(insuffStream.doneEvent.insufficient_evidence, true)
    assert.ok(
      String(insuffStream.doneEvent.missing_evidence_guidance || '').includes('建议补充'),
      `应返回友好补证方向建议，实际: ${insuffStream.doneEvent.missing_evidence_guidance}`,
    )
    assert.equal(
      insuffStream.draftText.includes('[@ev:') || insuffStream.draftText.includes('[@ref:'),
      false,
      '判定证据不足时必须彻底剥离任何引用标记，绝不生成非法引用！',
    )

    // 验证上游 LLM 收到的 prompt 中确实包含了 WEAK（可能匹配）候选证据上下文（证明检索层未拦截 WEAK，拒答职责确实下沉至 AI 层）
    const lastPromptToLlm = JSON.stringify(mockLlm.state.lastReceivedMessages)
    assert.ok(
      lastPromptToLlm.includes('WEAK/可能匹配') && lastPromptToLlm.includes('[E001]'),
      'WEAK 候选片段必须完整传递给 LLM 供其判断证据是否支持论点',
    )

    // 尝试强行采纳「证据不足」任务 -> 422 INSUFFICIENT_EVIDENCE 拦截，零引用写入，project_revision 不变
    const adoptInsuffRes = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/ai/tasks/${insuffStream.taskId}/adopt`,
      headers: auth2,
      body: {},
    })
    assert.equal(adoptInsuffRes.status, 422)
    assert.equal(adoptInsuffRes.json.detail.code, 'INSUFFICIENT_EVIDENCE')
    assert.equal(adoptInsuffRes.json.detail.insufficient_evidence, true)
    assert.ok(String(adoptInsuffRes.json.detail.missing_evidence_guidance || '').includes('建议补充'))
    assert.equal(queryLocatorCountInSqlite(dbPath, projectId).count, locCountBeforeInsuff)

    const revAfterInsuff = (
      await rawHttpRequest({ port: server2.port, path: `/api/projects/${projectId}`, headers: auth2 })
    ).json.project_revision
    assert.equal(revAfterInsuff, revBeforeInsuff, '证据不足拒答与采纳拦截绝不可递增 project_revision')

    logPass(
      'M3B-08 搜索与 AI 职责解耦 &「证据不足」友好补证建议',
      'WEAK 候选完整送达 LLM；判定【证据不足】时剥离诱捕引用标记、返回友好补证建议且 422 拦截写入（零非法引用、project_revision 不变）',
    )

    // ==================== M3B-09: 非 AI 常规编辑操作 project_revision 正常递增回归校验 ====================
    let expectedRev = revAfterInsuff

    // 1) 修改文献元数据 -> +1
    const updRefRes = await rawHttpRequest({
      port: server2.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/references/${prefLabeled}`,
      headers: auth2,
      body: {
        ref_type: 'article-journal',
        title: 'FlashAttention: Fast and Memory-Efficient Exact Attention (Updated Metadata)',
        authors: [{ family: 'Dao', given: 'Tri' }],
        year: 2024,
        container_title: 'NeurIPS',
        language: 'en-US',
      },
    })
    assert.equal(updRefRes.status, 200)
    expectedRev += 1
    assert.equal(updRefRes.json.project_revision, expectedRev, '修改文献元数据必须递增 project_revision')

    // 2) 修改文献印刷页码映射 -> +1
    const patchPageRes = await rawHttpRequest({
      port: server2.port,
      method: 'PATCH',
      path: `/api/projects/${projectId}/references/${prefUnlabeled}/page-mapping`,
      headers: auth2,
      body: {
        page_overrides: [{ physical_page: 1, mode: 'set', printed_page: 'i' }],
      },
    })
    assert.equal(patchPageRes.status, 200)
    expectedRev += 1
    assert.equal(patchPageRes.json.project_revision, expectedRev, '修改印刷页码必须递增 project_revision')

    // 3) 新增第二章并调整章节顺序 -> +1 +1
    const addSec2Res = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/sections`,
      headers: auth2,
      body: { title: '二、实验与评估', content: '## 二、实验与评估\n\n实验内容。' },
    })
    assert.equal(addSec2Res.status, 201)
    expectedRev += 1
    const reorderRes = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/sections/reorder`,
      headers: auth2,
      body: { section_ids: [addSec2Res.json.section_id, section1Id] },
    })
    assert.equal(reorderRes.status, 200)
    expectedRev += 1
    assert.equal(reorderRes.json.project_revision, expectedRev, '调整章节顺序必须递增 project_revision')

    // 4) 切换引文样式 -> +1
    const switchStyleRes = await rawHttpRequest({
      port: server2.port,
      method: 'PATCH',
      path: `/api/projects/${projectId}`,
      headers: auth2,
      body: { csl_style: 'apa-7th' },
    })
    assert.equal(switchStyleRes.status, 200)
    expectedRev += 1
    assert.equal(switchStyleRes.json.project_revision, expectedRev, '切换引文样式必须递增 project_revision')

    // ==================== M3B-10: 安全红线审计（零密钥落库/日志泄露 + poc/ 目录零触碰） ====================
    assert.equal(server2.getAllLogs().includes(mockApiKey), false, '进程 2 日志严禁出现 BYOK API Key 明文')
    const sqliteBytes = fs.readFileSync(dbPath)
    assert.equal(sqliteBytes.includes(Buffer.from(mockApiKey, 'utf-8')), false, 'paperpilot.db 严禁包含任何 API Key')

    const pocHashAfter = snapshotPocDirectoryState()
    assert.equal(pocHashAfter, pocHashBefore, '严重红线违规：poc/ 目录发生了修改或生成了临时文件！')

    logPass(
      'M3B-09 & M3B-10 project_revision 全场景精确边界与安全红线审计',
      `文献元数据/印刷页码/新增章节/章节排序/切换样式均精确 +1 (最终 v${expectedRev})；日志与 SQLite 零密钥，poc/ 目录哈希 100% 未变`,
    )

    console.log('----------------------------------------------------------------------')
    console.log(`ALL PASSED (${passed.length}/${passed.length} 项 Milestone 3-B 端到端检查全部通过)`)
    console.log('======================================================================')
  } finally {
    if (server1) await server1.stop()
    if (server2) await server2.stop()
    if (mockLlm) await mockLlm.close()
  }
}

runMilestone3BE2E().catch((err) => {
  console.error('\n[FAIL] Milestone 3-B 端到端验收失败:', err)
  process.exit(1)
})
