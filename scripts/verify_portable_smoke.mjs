/**
 * PaperPilot V1.0 — Milestone 1 + 2 + 2.1 正式便携包（中文空格路径 + 全链路 E2E + 稳定性加固）冒烟验收脚本
 *
 * 运行命令（严格遵守无 .ps1 红线）：
 *   node scripts/verify_portable_smoke.mjs
 *
 * 验收覆盖范围（S01 ~ S10）：
 *  1. 中文与空格路径部署：将 `dist/PaperPilot` 完整复制至 `%TEMP%\PaperPilot 便携验收\run_<ts>\学术 工具\PaperPilot`，
 *     并在独立中文空格路径 `%TEMP%\PaperPilot 便携验收\run_<ts>\外置 数据目录\用户 空间` 下配置外置数据目录；
 *  2. 真实无预设 Token 启动与冷启动/热重启分段计时：运行 `PaperPilot.exe --no-browser --data-dir <中文空格数据目录>`，
 *     实测冷启动/热重启耗时及进程内 5 段启动耗时拆解（Python bootstrap、SQLite 初始化、jieba 预热提交、FastAPI lifespan、HTTP 监听就绪）；
 *  3. 同源静态前端托管与会话内存引导：校验 `window.__PAPERPILOT_RUNTIME__`（零磁盘/日志泄露）、静态资源 200 OK、401/403 门禁；
 *  4. M1 完整业务闭环 + 重启无损还原；
 *  5. M2 frozen exe PDF 子进程池解析、双页码提取与本地 FTS5 检索；
 *  6. M2.1 连续导入多个 PDF（含异名同内容 SHA-256 去重 & 跨文献重复绑定 409 拦截）+ 页数/超时资源保护上限优雅拒绝；
 *  7. M2.1 Worker 轻量导入边界审计（零 FastAPI/SQLAlchemy/jieba）、解析超时真杀进程（标记 failed）与 BrokenProcessPool 自动自愈；
 *  8. M2.1 同数据目录单实例防双开校验（CreateMutexW + 运行时端口记录识别，干净退出不碰 SQLite）；
 *  9. M2.1 PDF 解析中途强杀 `PaperPilot.exe`（`taskkill /F /PID`，不带 `/T`）后重启：
 *     验证 Windows Job Object 零孤儿 worker 进程残留、SQLite WAL 正常恢复、半成品记录与孤儿文件被启动自检自动清理、重导无重复文献。
 */

import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { performance } from 'node:perf_hooks'
import readline from 'node:readline'
import { createRequire, stripTypeScriptTypes } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')
const FRONTEND_DIR = path.join(ROOT_DIR, 'frontend')
const SOURCE_PORTABLE_DIR = path.join(ROOT_DIR, 'dist', 'CitePeg')

const requireFromFrontend = createRequire(path.join(FRONTEND_DIR, 'package.json'))

function sha256(text) {
  return crypto.createHash('sha256').update(text, 'utf-8').digest('hex')
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function collectFolderMetrics(dirPath) {
  let totalBytes = 0
  let fileCount = 0
  function walk(curr) {
    for (const entry of fs.readdirSync(curr, { withFileTypes: true })) {
      const full = path.join(curr, entry.name)
      if (entry.isDirectory()) walk(full)
      else if (entry.isFile()) {
        fileCount += 1
        totalBytes += fs.statSync(full).size
      }
    }
  }
  walk(dirPath)
  return {
    totalBytes,
    totalMb: Number((totalBytes / (1024 * 1024)).toFixed(2)),
    fileCount,
  }
}

function buildMultipartPdfBody(filename, pdfBuffer) {
  const boundary = '----smokeM21_' + crypto.randomBytes(8).toString('hex')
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

function checkPidsAlive(pids) {
  if (!pids || pids.length === 0) return {}
  const pyCode = `
import json, sys
from backend.win32_primitives import is_pid_alive
pids = [int(x) for x in json.loads(sys.argv[1])]
print(json.dumps({str(p): is_pid_alive(p) for p in pids}))
`
  const out = execFileSync(PYTHON_EXE, ['-c', pyCode, JSON.stringify(pids)], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

function inspectSqliteState(dbPath) {
  const pyCode = `
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=10.0)
try:
    integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
    docs = conn.execute("SELECT doc_id, pref_id, parse_status, parse_error, sha256 FROM reference_documents;").fetchall()
    ref_count = conn.execute('SELECT COUNT(*) FROM "references";').fetchone()[0]
finally:
    conn.close()
print(json.dumps({
    "integrity": integrity,
    "ref_count": ref_count,
    "docs": [
        {"doc_id": r[0], "pref_id": r[1], "parse_status": r[2], "parse_error": r[3], "sha256": r[4]}
        for r in docs
    ]
}, ensure_ascii=False))
`
  const out = execFileSync(PYTHON_EXE, ['-c', pyCode, dbPath], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

function rawHttpRequest({ port, method = 'GET', path: reqPath, headers = {}, body = null }) {
  return new Promise((resolve, reject) => {
    const payload =
      body === null
        ? null
        : Buffer.isBuffer(body)
          ? body
          : typeof body === 'string'
            ? Buffer.from(body)
            : Buffer.from(JSON.stringify(body))
    const finalHeaders = {
      Host: `127.0.0.1:${port}`,
      ...headers,
    }
    if (payload) {
      finalHeaders['Content-Type'] = finalHeaders['Content-Type'] || 'application/json'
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
          const contentType = String(res.headers['content-type'] || '')
          let json = null
          if (contentType.includes('application/json')) {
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

/**
 * 启动中文空格目录中的 frozen PaperPilot.exe（不预设环境变量 Token，完全走真实便携包自举链路），
 * 精确测量从进程 spawn 到 stdout ready、首页引导及 `/api/health` 200 OK 的耗时与分段时间戳。
 */
async function startPortableExe({ exePath, exeCwd, dataDir, enableFaultInjection = false }) {
  const cleanEnv = { ...process.env }
  delete cleanEnv.PAPERPILOT_SESSION_TOKEN
  delete cleanEnv.PAPERPILOT_DATA_DIR
  if (enableFaultInjection) {
    cleanEnv.PAPERPILOT_ENABLE_FAULT_INJECTION = '1'
  } else {
    delete cleanEnv.PAPERPILOT_ENABLE_FAULT_INJECTION
  }

  const t0 = performance.now()
  const proc = spawn(exePath, ['--no-browser', '--data-dir', dataDir], {
    cwd: exeCwd,
    env: cleanEnv,
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  const stdoutLines = []
  let startupTimingsEvent = null
  let stderrBuf = ''
  proc.stderr.on('data', (chunk) => {
    stderrBuf += chunk.toString('utf-8')
  })

  const readyInfo = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      proc.kill()
      reject(new Error(`PaperPilot.exe 启动超时 (20s)。stderr:\n${stderrBuf}`))
    }, 20000)

    const rl = readline.createInterface({ input: proc.stdout })
    rl.on('line', (line) => {
      stdoutLines.push(line)
      try {
        const parsed = JSON.parse(line.trim())
        if (parsed.event === 'startup_timings') {
          startupTimingsEvent = parsed.timings_ms
        } else if (parsed.event === 'ready') {
          clearTimeout(timer)
          resolve({
            payload: parsed,
            stdoutReadyMs: Number((performance.now() - t0).toFixed(2)),
          })
        }
      } catch {
        // 忽略非 JSON 行
      }
    })

    proc.once('exit', (code) => {
      clearTimeout(timer)
      reject(new Error(`PaperPilot.exe 在就绪前意外退出 (code=${code})。stderr:\n${stderrBuf}`))
    })
  })

  const port = readyInfo.payload.port

  // 1. 请求静态首页 `/` 并提取内存注入的 window.__PAPERPILOT_RUNTIME__.sessionToken
  const indexRes = await rawHttpRequest({ port, path: '/' })
  assert.equal(indexRes.status, 200, `静态首页 GET / 应返回 200，实际返回 ${indexRes.status}`)
  assert.equal(indexRes.headers['cache-control'], 'no-store', '首页必须设置 Cache-Control: no-store')

  const bootstrapMatch = indexRes.text.match(/window\.__PAPERPILOT_RUNTIME__\s*=\s*(\{[^<]+\});/)
  assert.ok(bootstrapMatch, '静态首页 HTML 未检测到注入的 window.__PAPERPILOT_RUNTIME__ 会话引导脚本')
  const runtimeObj = JSON.parse(bootstrapMatch[1])
  const sessionToken = runtimeObj.sessionToken
  assert.ok(typeof sessionToken === 'string' && sessionToken.length >= 32, '注入的会话凭证长度异常')

  // 安全红线断言：stdout、stderr 及 runtime_instance.json 中严禁出现任何 sessionToken 明文！
  for (const line of stdoutLines) {
    assert.equal(line.includes(sessionToken), false, '安全违规：PaperPilot.exe stdout 泄露了 Session Token！')
  }
  assert.equal(stderrBuf.includes(sessionToken), false, '安全违规：PaperPilot.exe stderr 泄露了 Session Token！')
  const runtimeFile = path.join(dataDir, 'runtime_instance.json')
  if (fs.existsSync(runtimeFile)) {
    const rtContent = fs.readFileSync(runtimeFile, 'utf-8')
    assert.equal(rtContent.includes(sessionToken), false, '安全违规：runtime_instance.json 落盘泄露了 Session Token！')
  }

  // 2. 携带会话 Token 请求 `/api/health` 测量完整 HTTP 健康就绪耗时
  const healthRes = await rawHttpRequest({
    port,
    path: '/api/health',
    headers: { 'X-Session-Token': sessionToken },
  })
  const healthReadyMs = Number((performance.now() - t0).toFixed(2))
  assert.equal(healthRes.status, 200, `GET /api/health 应返回 200，实际返回 ${healthRes.status}`)
  assert.equal(healthRes.json.status, 'ok')
  assert.equal(healthRes.json.schema_version, 1)

  async function stop() {
    if (proc.exitCode !== null) return
    await new Promise((resolve) => {
      proc.once('exit', () => resolve())
      proc.kill()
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
    port,
    sessionToken,
    indexHtml: indexRes.text,
    readyPayload: readyInfo.payload,
    startupTimings: readyInfo.payload.startup_timings_ms || startupTimingsEvent || null,
    stdoutReadyMs: readyInfo.stdoutReadyMs,
    healthReadyMs,
    healthJson: healthRes.json,
    getStderr: () => stderrBuf,
    stop,
  }
}

async function loadFrontendCitationBlackbox(tempDir) {
  const CSL = requireFromFrontend('citeproc')
  const srcDir = path.join(FRONTEND_DIR, 'src', 'citation')
  const outDir = path.join(tempDir, '_compiled_citation')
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

function inspectDocxWithPython(docxPath) {
  const pyScript = `
import json, sys, zipfile, xml.etree.ElementTree as ET
from docx import Document

docx_path = sys.argv[1]
doc = Document(docx_path)

superscript_runs = []
for p in doc.paragraphs:
    for r in p.runs:
        if r.font.superscript and r.text.strip():
            superscript_runs.append({
                "text": r.text,
                "has_vertAlign_xml": 'w:vertAlign w:val="superscript"' in r._r.xml,
            })

header_cells_bottom_ok = []
if doc.tables:
    tb = doc.tables[0]
    for cell in tb.rows[0].cells:
        xml = cell._tc.xml
        has_bottom = ('w:tcBorders' in xml) and ('<w:bottom ' in xml) and ('w:val="single"' in xml)
        header_cells_bottom_ok.append(has_bottom)

with zipfile.ZipFile(docx_path, 'r') as zf:
    styles_xml = zf.read('word/styles.xml').decode('utf-8')
    doc_xml = zf.read('word/document.xml').decode('utf-8')

root = ET.fromstring(styles_xml)
ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
rfonts = root.find('.//w:docDefaults/w:rPrDefault/w:rPr/w:rFonts', ns)
theme_attrs_left = []
has_explicit_east_asia = False
if rfonts is not None:
    for k, v in rfonts.attrib.items():
        if 'Theme' in k or 'theme' in k:
            theme_attrs_left.append(k)
        if k.endswith('eastAsia') and v == '宋体':
            has_explicit_east_asia = True

bib_paragraphs = [p.text for p in doc.paragraphs if p.style and p.style.name == '参考文献']

print(json.dumps({
    "paragraph_count": len(doc.paragraphs),
    "table_count": len(doc.tables),
    "superscript_runs": superscript_runs,
    "header_cells_bottom_ok": header_cells_bottom_ok,
    "theme_attrs_left": theme_attrs_left,
    "has_explicit_east_asia": has_explicit_east_asia,
    "bib_paragraphs": bib_paragraphs,
    "has_hanging_indent_in_doc": 'w:hanging=' in doc_xml,
}, ensure_ascii=False))
`
  const stdout = execFileSync(PYTHON_EXE, ['-c', pyScript, docxPath], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(stdout.trim())
}

function generateM21SmokePdfs(outDir) {
  const pyScript = `
import json, sys, pymupdf
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)

def make_pdf(filename, text, first_page_num=None, page_count=1):
    d = pymupdf.open()
    for i in range(page_count):
        p = d.new_page(width=595, height=842)
        if i == 0 or page_count <= 5:
            p.insert_text((60, 120), f"{text} (page {i+1})", fontsize=11)
    if first_page_num is not None:
        d.set_page_labels([{"startpage": 0, "prefix": "", "style": "D", "firstpagenum": int(first_page_num)}])
    dst = out / filename
    d.save(str(dst))
    d.close()
    return str(dst)

p_smoke1 = make_pdf("便携 测试文献1.pdf", "Portable smoke retrieval anchor QuantumLatticeZ9 and GB/T 7714-2025 page provenance.", 77, 1)
p_smoke2 = make_pdf("便携 连续文献2.pdf", "Second batch paper anchor TopologicalQubitM21BatchA with dual page isolation.", 120, 2)
p_smoke3 = make_pdf("便携 连续文献3.pdf", "Third batch paper anchor CryogenicControlM21BatchB for sequential import test.", 215, 2)
p_heal   = make_pdf("自愈 验证文献4.pdf", "Worker pool self healing anchor SelfHealPhoenixM21 after timeout and crash.", 310, 1)
p_kill   = make_pdf("强杀 中断重导文献5.pdf", "Mid parse force kill recovery anchor KillRecoveryWalM21 zero orphan verification.", 405, 2)
p_over   = make_pdf("超页数上限_605页.pdf", "Oversized page count guard probe.", None, 605)

print(json.dumps({
    "smoke1": p_smoke1,
    "smoke2": p_smoke2,
    "smoke3": p_smoke3,
    "heal": p_heal,
    "kill": p_kill,
    "overPages": p_over,
}, ensure_ascii=False))
`
  const out = execFileSync(PYTHON_EXE, ['-c', pyScript, outDir], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

async function runPortableSmoke() {
  if (!fs.existsSync(path.join(SOURCE_PORTABLE_DIR, 'CitePeg.exe'))) {
    throw new Error(
      `未找到构建产物 ${path.join(SOURCE_PORTABLE_DIR, 'CitePeg.exe')}，请先运行 \`node scripts/build_portable.mjs\``,
    )
  }

  const runStamp = new Date().toISOString().replace(/[-:TZ.]/g, '').slice(0, 14)
  const smokeBase = path.join(os.tmpdir(), 'CitePeg 便携验收', `run_${runStamp}`)
  const targetAppContainer = path.join(smokeBase, '学术 工具')
  const targetPortableDir = path.join(targetAppContainer, 'CitePeg')
  const targetExePath = path.join(targetPortableDir, 'CitePeg.exe')
  const externalDataDir = path.join(smokeBase, '外置 数据目录', '用户 空间')
  const pdfFixtureDir = path.join(smokeBase, '测试 PDF 样本')

  console.log('======================================================================')
  console.log('CitePeg · 引锚 v1.1.1 — 正式便携包中文空格路径全链路加固冒烟验收')
  console.log('======================================================================')

  const pkgMetrics = collectFolderMetrics(SOURCE_PORTABLE_DIR)
  console.log(`源便携包指标: ${pkgMetrics.totalMb} MB / ${pkgMetrics.fileCount} 个文件`)

  fs.mkdirSync(targetAppContainer, { recursive: true })
  const tCopy0 = performance.now()
  fs.cpSync(SOURCE_PORTABLE_DIR, targetPortableDir, { recursive: true })
  const copyMs = Math.round(performance.now() - tCopy0)
  console.log(`便携包部署路径 (含中文与空格): ${targetPortableDir} (复制耗时 ${copyMs} ms)`)
  console.log(`外置数据目录   (含中文与空格): ${externalDataDir}`)
  console.log('----------------------------------------------------------------------')

  const passSteps = []
  const logPass = (id, desc) => {
    console.log(`  [PASS] ${id} — ${desc}`)
    passSteps.push({ id, desc })
  }

  let instance1 = null
  let instance2 = null
  let instance3 = null

  try {
    const renderProjectCitations = await loadFrontendCitationBlackbox(smokeBase)
    const pdfFixtures = generateM21SmokePdfs(pdfFixtureDir)

    // 1. 首次冷启动 PaperPilot.exe --no-browser 并验证静态首页、健康检查与分段计时埋点
    instance1 = await startPortableExe({
      exePath: targetExePath,
      exeCwd: targetPortableDir,
      dataDir: externalDataDir,
    })

    assert.equal(instance1.readyPayload.frozen, true, 'PaperPilot.exe 必须运行于 sys.frozen=True 状态')
    assert.equal(instance1.readyPayload.static_hosted, true, 'PaperPilot.exe 必须成功挂载内置 frontend/dist')
    assert.ok(instance1.startupTimings, 'PaperPilot.exe 必须输出 M2.1 轻量启动耗时埋点 startup_timings_ms')
    for (const key of [
      'python_bootstrap_ms',
      'sqlite_init_ms',
      'jieba_warmup_submit_ms',
      'fastapi_lifespan_ms',
      'http_listen_ready_ms',
      'total_internal_ready_ms',
    ]) {
      assert.equal(typeof instance1.startupTimings[key], 'number', `启动埋点缺失字段: ${key}`)
    }
    assert.equal(
      path.resolve(instance1.readyPayload.data_dir),
      path.resolve(externalDataDir),
      `stdout JSON 中的中文空格 data_dir 编码不一致: ${instance1.readyPayload.data_dir}`,
    )
    assert.equal(
      path.resolve(instance1.healthJson.data_dir),
      path.resolve(externalDataDir),
      `/api/health 返回的中文空格 data_dir 编码不一致: ${instance1.healthJson.data_dir}`,
    )
    assert.ok(
      instance1.indexHtml.includes('CitePeg · 引锚 v1.1.1 — 本地优先学术论文工作台'),
      '静态首页 HTML 中文标题解析异常',
    )

    const assetPaths = [...instance1.indexHtml.matchAll(/(?:src|href)="(\/assets\/[^"]+)"/g)].map((m) => m[1])
    assert.ok(assetPaths.length >= 2, `首页应至少包含 JS 与 CSS 静态资源引用，实际提取: ${JSON.stringify(assetPaths)}`)
    for (const assetUrl of assetPaths) {
      const assetRes = await rawHttpRequest({ port: instance1.port, path: assetUrl })
      assert.equal(assetRes.status, 200, `静态资源 ${assetUrl} 加载失败 (${assetRes.status})`)
      assert.ok(assetRes.buffer.length > 500, `静态资源 ${assetUrl} 体积异常偏小 (${assetRes.buffer.length} B)`)
    }

    const unauthRes = await rawHttpRequest({ port: instance1.port, path: '/api/health' })
    assert.equal(unauthRes.status, 401, '缺少 X-Session-Token 访问 /api/health 必须返回 401')
    const rebindIndexRes = await rawHttpRequest({
      port: instance1.port,
      path: '/',
      headers: { Host: '127.0.0.1.evil.com' },
    })
    assert.equal(rebindIndexRes.status, 403, '伪造 Host 访问首页 / 必须被 403 阻断，防止跨站窃取注入 Token')

    logPass(
      'S01 冷启动、静态托管、安全门禁与耗时埋点',
      `冷启动 stdout ready=${instance1.stdoutReadyMs} ms, /api/health 就绪=${instance1.healthReadyMs} ms；埋点拆解=${JSON.stringify(instance1.startupTimings)}`,
    )

    const authHeaders1 = { 'X-Session-Token': instance1.sessionToken }

    // 2. 创建项目
    const createProjRes = await rawHttpRequest({
      port: instance1.port,
      method: 'POST',
      path: '/api/projects',
      headers: authHeaders1,
      body: {
        title: '中文空格路径下 CitePeg 正式便携包端到端验收论文',
        csl_style: 'gb7714-2025',
        seed_demo: false,
      },
    })
    assert.equal(createProjRes.status, 201)
    const projectId = createProjRes.json.project_id
    const sectionId = createProjRes.json.sections[0].section_id
    assert.equal(createProjRes.json.project_revision, 1)
    assert.ok(fs.existsSync(path.join(externalDataDir, 'paperpilot.db')), '外置中文空格目录下应生成 paperpilot.db')
    logPass('S02 创建项目与外置库落盘', `project_id=${projectId}, project_revision=1, SQLite WAL 外置落盘正常`)

    // 3. 录入中英文文献（含多音字单 Shan 及 John/Mary Smith 消歧）
    const refsPayload = [
      {
        ref_type: 'article-journal',
        title: '基于大语言模型的学术文献检索与引文溯源研究',
        authors: [
          { family: '单', given: '一', pinyin_family: 'Shan', pinyin_given: 'Yi' },
          { family: '张', given: '三', pinyin_family: 'Zhang', pinyin_given: 'San' },
        ],
        year: 2023,
        container_title: '计算机学报',
        volume: '46',
        issue: '5',
        pages: '1023-1035',
        language: 'zh-CN',
      },
      {
        ref_type: 'article-journal',
        title: 'Retrieval-augmented generation for scholarly question answering',
        authors: [
          { family: 'Smith', given: 'John' },
          { family: 'Brown', given: 'Alice B.' },
        ],
        year: 2024,
        container_title: 'Journal of Informetrics',
        volume: '18',
        issue: '2',
        pages: '101-120',
        language: 'en-US',
      },
      {
        ref_type: 'book',
        title: '现代信息检索导论',
        authors: [
          { family: '刘', given: '洋', pinyin_family: 'Liu', pinyin_given: 'Yang' },
          { family: '陈', given: '明', pinyin_family: 'Chen', pinyin_given: 'Ming' },
        ],
        year: 2021,
        publisher: '清华大学出版社',
        publisher_place: '北京',
        language: 'zh-CN',
        page_offset: -12,
      },
      {
        ref_type: 'article-journal',
        title: 'Disambiguating author citations in academic corpora',
        authors: [{ family: 'Smith', given: 'Mary' }],
        year: 2022,
        container_title: 'Computational Linguistics',
        volume: '48',
        issue: '4',
        pages: '501-520',
        language: 'en-US',
      },
    ]

    const createdRefs = []
    for (const item of refsPayload) {
      const r = await rawHttpRequest({
        port: instance1.port,
        method: 'POST',
        path: `/api/projects/${projectId}/references`,
        headers: authHeaders1,
        body: item,
      })
      assert.equal(r.status, 201)
      createdRefs.push(r.json.reference)
    }
    const [refZhJournal, refJohnSmith, refZhBook, refMarySmith] = createdRefs

    // 4. 编写正文 + 双页码引用 + 三线表 + LaTeX 公式 + 嵌套列表并保存
    const targetMarkdown = [
      '## 一、便携包架构与双页码引文验证',
      '',
      `便携式本地优先学术工作台支持免安装即开即用 [@ref:${refZhJournal.pref_id}#op001][@ref:${refJohnSmith.pref_id}#op002][@ref:${refZhBook.pref_id}#op003]。`,
      `引文页码严格解耦 PDF 物理页与实际印刷页 [@ref:${refZhBook.pref_id}#op004]，并支持作者-年份同姓消歧 [@ref:${refJohnSmith.pref_id}#op005] 与 [@ref:${refMarySmith.pref_id}#op006]。`,
      '',
      '| 验收维度 | 目标路径特征 | 预期结果 |',
      '| --- | --- | --- |',
      '| 运行目录 | 含中文与空格 | 静态托管与子进程正常 |',
      '| 数据目录 | 外置独立隔离 | WAL 事务与导出无乱码 |',
      '',
      '门控公式 $C_{\\max} \\ge 0.75$ 与块级公式如下：',
      '',
      '$$',
      'S(d) = \\sum_{c} \\frac{w_c}{k + r_c(d)}',
      '$$',
      '',
      '- 打包基线核查项：',
      '  - 内置 docx 默认模板资源无缺失',
      '  - 控制台 UTF-8 显式重配置零乱码',
      '',
    ].join('\n')

    const locatorsUpsert = [
      { occ_id: 'op001', pref_id: refZhJournal.pref_id, physical_page: 4, printed_page: null },
      { occ_id: 'op002', pref_id: refJohnSmith.pref_id, physical_page: 6, printed_page: null },
      { occ_id: 'op003', pref_id: refZhBook.pref_id, physical_page: 18, printed_page: null },
      { occ_id: 'op004', pref_id: refZhBook.pref_id, physical_page: 27, printed_page: '15' },
      { occ_id: 'op005', pref_id: refJohnSmith.pref_id, physical_page: 9, printed_page: null },
      { occ_id: 'op006', pref_id: refMarySmith.pref_id, physical_page: 11, printed_page: null },
    ]

    const saveSecRes = await rawHttpRequest({
      port: instance1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${sectionId}`,
      headers: authHeaders1,
      body: {
        title: '一、便携包架构与双页码引文验证',
        content: targetMarkdown,
        expected_version: 1,
        locators_upsert: locatorsUpsert,
      },
    })
    assert.equal(saveSecRes.status, 200)
    assert.equal(saveSecRes.json.project_revision, 6)
    logPass('S03 文献录入与双页码正文保存', '4 篇文献 + 含双页码引用簇/三线表/公式/嵌套列表正文保存成功 (revision=6)')

    // 5. 前端 citeproc-js 黑盒渲染 + 导出 DOCX + 校验 export_report.json 与 OpenXML
    const projSnapshot = (
      await rawHttpRequest({
        port: instance1.port,
        path: `/api/projects/${projectId}`,
        headers: authHeaders1,
      })
    ).json

    const gbRendered = renderProjectCitations({
      style: 'gb7714-2025',
      sectionsMarkdown: projSnapshot.sections.map((s) => s.content),
      references: projSnapshot.references,
      locators: projSnapshot.locators,
    })
    assert.deepEqual(gbRendered.exportClusters['op001+op002+op003'], [{ text: '[1-3]', superscript: true }])
    assert.deepEqual(gbRendered.exportClusters['op004'], [
      { text: '[3]', superscript: true },
      { text: '15', superscript: true },
    ])

    const exportRes = await rawHttpRequest({
      port: instance1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/export/docx`,
      headers: authHeaders1,
      body: {
        expected_project_revision: 6,
        csl_style: 'gb7714-2025',
        citation_clusters: gbRendered.exportClusters,
        bibliography: gbRendered.bibliography,
      },
    })
    assert.equal(exportRes.status, 200, `DOCX 导出失败: ${exportRes.text}`)

    const reportDiskPath = exportRes.json.report_path
    const docxDiskPath = exportRes.json.docx_path
    assert.ok(fs.existsSync(reportDiskPath), `export_report.json 未在中文空格路径落盘: ${reportDiskPath}`)
    assert.ok(fs.existsSync(docxDiskPath), `paper.docx 未在中文空格路径落盘: ${docxDiskPath}`)
    assert.ok(
      fs.existsSync(path.join(externalDataDir, 'templates', 'academic_zh.docx')),
      'frozen exe 必须在中文空格数据目录成功构建 academic_zh.docx 母版',
    )

    const diskReport = JSON.parse(fs.readFileSync(reportDiskPath, 'utf-8'))
    assert.equal(diskReport.project_title, '中文空格路径下 CitePeg 正式便携包端到端验收论文')
    assert.equal(diskReport.project_revision, 6)
    assert.equal(diskReport.summary.bibliography_count, 4)
    assert.equal(diskReport.summary.latex_items, 2)
    assert.equal(diskReport.summary.counts_by_level.error, 0)
    assert.ok(diskReport.summary.warnings_by_element.nested_list >= 1, 'export_report.json 应如实记录嵌套列表降级告警')

    const dlRes = await rawHttpRequest({
      port: instance1.port,
      path: exportRes.json.download_url,
      headers: authHeaders1,
    })
    assert.equal(dlRes.status, 200)
    const verifyDocxCopy = path.join(smokeBase, '下载校验_便携包导出.docx')
    fs.writeFileSync(verifyDocxCopy, dlRes.buffer)

    const xmlAudit = inspectDocxWithPython(verifyDocxCopy)
    const supTexts = xmlAudit.superscript_runs.map((r) => r.text)
    assert.ok(supTexts.includes('[1-3]'), `DOCX 缺少上标 [1-3]: ${JSON.stringify(supTexts)}`)
    assert.ok(
      supTexts.includes('[3]15') || (supTexts.includes('[3]') && supTexts.includes('15')),
      `DOCX 缺少上标 [3]15: ${JSON.stringify(supTexts)}`,
    )
    assert.equal(supTexts.some((t) => t.includes('27')), false, '物理页码 27 绝不可混入引文上标')
    assert.deepEqual(xmlAudit.header_cells_bottom_ok, [true, true, true], 'WPS 三线表显式表头底边框校验失败')
    assert.deepEqual(xmlAudit.theme_attrs_left, [], '母版不得残留悬空 Theme 字体')
    assert.equal(xmlAudit.has_explicit_east_asia, true)
    assert.equal(xmlAudit.has_hanging_indent_in_doc, true)
    assert.equal(xmlAudit.bib_paragraphs.length, 4)

    const patchStyleRes = await rawHttpRequest({
      port: instance1.port,
      method: 'PATCH',
      path: `/api/projects/${projectId}`,
      headers: authHeaders1,
      body: { csl_style: 'apa-7th' },
    })
    assert.equal(patchStyleRes.status, 200)
    assert.equal(patchStyleRes.json.project_revision, 7)

    const staleExportRes = await rawHttpRequest({
      port: instance1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/export/docx`,
      headers: authHeaders1,
      body: {
        expected_project_revision: 6,
        csl_style: 'gb7714-2025',
        citation_clusters: gbRendered.exportClusters,
        bibliography: gbRendered.bibliography,
      },
    })
    assert.equal(staleExportRes.status, 409)
    assert.equal(staleExportRes.json.detail.code, 'STALE_PROJECT_REVISION')

    logPass(
      'S04 DOCX 导出、export_report.json 与 409 防过期校验',
      'frozen exe 成功生成母版并导出 DOCX + export_report.json，WPS 三线表/字体/上标 XML 全通过，旧 revision 409 精准拦截',
    )

    // 6. 彻底停止 PaperPilot.exe 并在同一中文空格数据目录热重启全新 .exe 实例
    const coldStdoutReadyMs = instance1.stdoutReadyMs
    const coldHealthReadyMs = instance1.healthReadyMs
    const coldTimings = instance1.startupTimings
    const expectedMdHash = sha256(targetMarkdown)
    const stderr1 = instance1.getStderr()
    assert.equal(stderr1.includes('UnicodeEncodeError'), false, `进程 1 出现编码异常: ${stderr1}`)
    await instance1.stop()
    instance1 = null

    instance2 = await startPortableExe({
      exePath: targetExePath,
      exeCwd: targetPortableDir,
      dataDir: externalDataDir,
      enableFaultInjection: true,
    })

    const warmStdoutReadyMs = instance2.stdoutReadyMs
    const warmHealthReadyMs = instance2.healthReadyMs
    const warmTimings = instance2.startupTimings

    const reopenedRes = await rawHttpRequest({
      port: instance2.port,
      path: `/api/projects/${projectId}`,
      headers: { 'X-Session-Token': instance2.sessionToken },
    })
    assert.equal(reopenedRes.status, 200)
    const reopened = reopenedRes.json
    assert.equal(reopened.project_revision, 7)
    assert.equal(reopened.csl_style, 'apa-7th')
    assert.equal(reopened.sections.length, 1)
    assert.equal(
      sha256(reopened.sections[0].content),
      expectedMdHash,
      '重启 PaperPilot.exe 后正文 Markdown SHA-256 必须 100% 字节级一致',
    )
    assert.equal(reopened.references.length, 4)
    assert.equal(
      reopened.references.find((r) => r.pref_id === refZhJournal.pref_id).authors[0].pinyin_family,
      'Shan',
    )
    assert.equal(reopened.locators.length, 6)
    const locOp004 = reopened.locators.find((l) => l.occ_id === 'op004')
    assert.equal(locOp004.physical_page, 27)
    assert.equal(locOp004.printed_page, '15')
    const locOp001 = reopened.locators.find((l) => l.occ_id === 'op001')
    assert.equal(locOp001.physical_page, 4)
    assert.equal(locOp001.printed_page, null)

    const stderr2 = instance2.getStderr()
    assert.equal(stderr2.includes('UnicodeEncodeError'), false, `进程 2 出现编码异常: ${stderr2}`)

    logPass(
      'S05 热重启 .exe 无损还原与分段耗时记录',
      `热重启 /api/health 就绪=${warmHealthReadyMs} ms (stdout ready=${warmStdoutReadyMs} ms)；埋点拆解=${JSON.stringify(warmTimings)}`,
    )

    // S06 (M2)：frozen exe 内 PDF 子进程池解析 + Page Labels 双页码 + FTS5/jieba 检索
    const auth2 = { 'X-Session-Token': instance2.sessionToken }
    const mp1 = buildMultipartPdfBody('smoke1.pdf', fs.readFileSync(pdfFixtures.smoke1))
    const tPdf0 = performance.now()
    const impRes1 = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mp1.contentType },
      body: mp1.body,
    })
    const pdfParseMs = Number((performance.now() - tPdf0).toFixed(1))
    assert.equal(impRes1.status, 201, `frozen exe 导入 PDF 1 失败: ${impRes1.text}`)
    assert.equal(impRes1.json.deduplicated, false)
    assert.equal(impRes1.json.pages_detail.pages[0].printed_page, '77')
    const importedPref1 = impRes1.json.reference.pref_id

    const srchRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth2,
      body: { query: 'QuantumLatticeZ9', enable_query_expansion: false },
    })
    assert.equal(srchRes.status, 200)
    assert.equal(srchRes.json.search_mode, 'basic')
    assert.equal(srchRes.json.hits[0].physical_page, 1)
    assert.equal(srchRes.json.hits[0].printed_page, '77')
    logPass(
      'S06 frozen exe PDF 解析与本地检索 (M2)',
      `子进程池解析+入库 ${pdfParseMs} ms；Page Label 印刷页 77 / 物理页 1；FTS5 检索命中且 search_mode=basic`,
    )

    // =========================================================================
    // S07 (M2.1)：连续导入多个 PDF（含 SHA-256 原子落盘去重）+ 资源保护上限校验
    // =========================================================================
    const mp2 = buildMultipartPdfBody('batch2.pdf', fs.readFileSync(pdfFixtures.smoke2))
    const impRes2 = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mp2.contentType },
      body: mp2.body,
    })
    assert.equal(impRes2.status, 201, `连续导入 PDF 2 失败: ${impRes2.text}`)
    assert.equal(impRes2.json.deduplicated, false)
    assert.equal(impRes2.json.pages_detail.pages[0].printed_page, '120')

    const mp3 = buildMultipartPdfBody('batch3.pdf', fs.readFileSync(pdfFixtures.smoke3))
    const impRes3 = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mp3.contentType },
      body: mp3.body,
    })
    assert.equal(impRes3.status, 201, `连续导入 PDF 3 失败: ${impRes3.text}`)
    assert.equal(impRes3.json.deduplicated, false)
    assert.equal(impRes3.json.pages_detail.pages[0].printed_page, '215')

    const projPdfDir = path.join(externalDataDir, 'pdfs', projectId)
    const filesAfter3Imports = fs.readdirSync(projPdfDir)
    assert.equal(filesAfter3Imports.length, 3, `连续导入 3 份不同 PDF 后应落盘 3 个正式文件: ${filesAfter3Imports}`)
    assert.equal(
      filesAfter3Imports.some((f) => f.startsWith('.tmp_') || f.endsWith('.part')),
      false,
      '原子重命名完成后不得残留任何 .tmp_*.part 临时文件',
    )

    // 异名同内容 SHA-256 去重校验：用完全不同的文件名再次导入 smoke1
    const mpDup = buildMultipartPdfBody('异名重复副本_copy_of_smoke1.pdf', fs.readFileSync(pdfFixtures.smoke1))
    const dupImportRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mpDup.contentType },
      body: mpDup.body,
    })
    assert.equal(dupImportRes.status, 200, `重复 SHA-256 导入应返回 200 幂等复用: ${dupImportRes.text}`)
    assert.equal(dupImportRes.json.deduplicated, true, '重复 SHA-256 导入必须标记 deduplicated=true')
    assert.equal(dupImportRes.json.reference.pref_id, importedPref1, '去重返回文献必须指向原文献 pref_id')
    assert.equal(fs.readdirSync(projPdfDir).length, 3, 'SHA-256 去重后磁盘不得多出重复 PDF 文件')

    // 跨文献绑定相同 SHA-256 PDF 冲突拦截校验 (409 DUPLICATE_PDF_SHA256)
    const dupBindRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/${refJohnSmith.pref_id}/pdf`,
      headers: { ...auth2, 'Content-Type': mpDup.contentType },
      body: mpDup.body,
    })
    assert.equal(dupBindRes.status, 409)
    assert.equal(dupBindRes.json.detail.code, 'DUPLICATE_PDF_SHA256')

    // 资源保护上限校验：605 页超上限 PDF (422 PDF_TOO_MANY_PAGES) & 非法超时上限 (422 INVALID_PARSE_TIMEOUT)
    const mpOverPages = buildMultipartPdfBody('oversized_605p.pdf', fs.readFileSync(pdfFixtures.overPages))
    const overPagesRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mpOverPages.contentType },
      body: mpOverPages.body,
    })
    assert.equal(overPagesRes.status, 422)
    assert.equal(overPagesRes.json.detail.code, 'PDF_TOO_MANY_PAGES')

    const badTimeoutRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf?parse_timeout_sec=180`,
      headers: { ...auth2, 'Content-Type': mp1.contentType },
      body: mp1.body,
    })
    assert.equal(badTimeoutRes.status, 422)
    assert.equal(badTimeoutRes.json.detail.code, 'INVALID_PARSE_TIMEOUT')
    assert.equal(fs.readdirSync(projPdfDir).length, 3, '超限拒绝后磁盘不得残留临时/孤儿 PDF 文件')

    logPass(
      'S07 连续多 PDF 原子导入、SHA-256 去重与资源保护上限 (M2.1)',
      '连续导入 3 篇 PDF 无损可查；异名同内容 SHA-256 精准去重 (200 deduplicated=true & 跨文献 409)；605 页超限与超时越界均 422 优雅拦截且零文件残留',
    )

    // =========================================================================
    // S08 (M2.1)：Worker 轻量导入边界审计、解析超时真杀进程（标记失败）与 BrokenProcessPool 自愈
    // =========================================================================
    const healthBeforeFault = (
      await rawHttpRequest({ port: instance2.port, path: '/api/health', headers: auth2 })
    ).json
    assert.equal(healthBeforeFault.jieba_warmup.ready, true)
    assert.equal(healthBeforeFault.jieba_warmup.succeeded, true)
    assert.equal(healthBeforeFault.pdf_pool.job_object_active, true, 'Windows Job Object 必须处于激活态')
    const activeSlotBefore = healthBeforeFault.pdf_pool.slots.find((s) => s.worker_pid !== null)
    assert.ok(activeSlotBefore, '应至少存在 1 个已启动的 PDF worker 槽位')
    assert.equal(activeSlotBefore.job_assigned, true, 'PDF worker 子进程必须成功绑定进 Windows Job Object')
    assert.deepEqual(
      activeSlotBefore.forbidden_modules,
      [],
      `PDF worker 子进程违反轻量导入边界，误导入了重型模块: ${JSON.stringify(activeSlotBefore.forbidden_modules)}`,
    )

    const preTimeoutWorkerPids = healthBeforeFault.pdf_pool.slots
      .map((s) => s.worker_pid)
      .filter((p) => typeof p === 'number' && p > 0)
    assert.equal(checkPidsAlive(preTimeoutWorkerPids)[String(activeSlotBefore.worker_pid)], true)

    // 1) 触发单次解析超时 (parse_timeout_sec=0.8 vs worker_hang_15s)，验证真杀进程并将该文献绑定标记为 failed
    const mpHang = buildMultipartPdfBody('hang_timeout.pdf', fs.readFileSync(pdfFixtures.heal))
    const tHang0 = performance.now()
    const hangRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/${refMarySmith.pref_id}/pdf?parse_timeout_sec=0.8`,
      headers: {
        ...auth2,
        'Content-Type': mpHang.contentType,
        'X-PaperPilot-Fault-Inject': 'worker_hang_15s',
      },
      body: mpHang.body,
    })
    const hangElapsedMs = Math.round(performance.now() - tHang0)
    assert.equal(hangRes.status, 504, `解析超时应返回 504: ${hangRes.text}`)
    assert.equal(hangRes.json.detail.code, 'PDF_PARSE_TIMEOUT')
    assert.ok(hangElapsedMs < 6000, `超时强杀重建耗时过长: ${hangElapsedMs} ms`)

    // 验证卡死 15s 的旧 worker PID 已经被真正强杀销毁（绝非仅放弃 Future 而让旧进程继续在后台空跑）
    const aliveAfterTimeout = checkPidsAlive(preTimeoutWorkerPids)
    assert.ok(
      Object.values(aliveAfterTimeout).some((isAlive) => isAlive === false),
      `超时后卡死的旧 worker 进程必须被真正强杀终止: ${JSON.stringify(aliveAfterTimeout)}`,
    )

    // 验证该次绑定导入已被明确标记为 parse_status="failed"
    const maryPagesRes = await rawHttpRequest({
      port: instance2.port,
      path: `/api/projects/${projectId}/references/${refMarySmith.pref_id}/pages`,
      headers: auth2,
    })
    assert.equal(maryPagesRes.status, 200)
    assert.equal(maryPagesRes.json.pdf_doc.parse_status, 'failed')
    assert.ok(String(maryPagesRes.json.pdf_doc.parse_error || '').includes('超时'))

    // 2) 触发 worker 进程底层崩溃 (worker_crash -> os._exit(99) -> BrokenProcessPool)，验证自动重建自愈
    const crashRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: {
        ...auth2,
        'Content-Type': mpHang.contentType,
        'X-PaperPilot-Fault-Inject': 'worker_crash',
      },
      body: mpHang.body,
    })
    assert.equal(crashRes.status, 422, `worker 崩溃应被隔离并优雅返回 422: ${crashRes.text}`)
    assert.equal(crashRes.json.detail.code, 'PDF_PARSE_FAILED')

    // 3) 紧接着导入正常新文献 pdfFixtures.heal，验证进程池 100% 自愈且不阻塞后续导入
    const healImportRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth2, 'Content-Type': mpHang.contentType },
      body: mpHang.body,
    })
    assert.equal(healImportRes.status, 201, `超时与 BrokenProcessPool 后进程池自愈导入失败: ${healImportRes.text}`)
    const healSearchRes = await rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth2,
      body: { query: 'SelfHealPhoenixM21', enable_query_expansion: false },
    })
    assert.equal(healSearchRes.status, 200)
    assert.equal(healSearchRes.json.hits.length, 1)
    assert.equal(healSearchRes.json.hits[0].printed_page, '310')

    const healthAfterHeal = (
      await rawHttpRequest({ port: instance2.port, path: '/api/health', headers: auth2 })
    ).json
    const totalTimeoutKills = healthAfterHeal.pdf_pool.slots.reduce((acc, s) => acc + s.timeout_kills, 0)
    const totalBrokenRebuilds = healthAfterHeal.pdf_pool.slots.reduce((acc, s) => acc + s.broken_rebuilds, 0)
    assert.ok(totalTimeoutKills >= 1, '进程池应记录至少 1 次超时强杀')
    assert.ok(totalBrokenRebuilds >= 1, '进程池应记录至少 1 次 BrokenProcessPool 重建')

    logPass(
      'S08 Worker 轻量边界、超时真杀进程与 BrokenProcessPool 自愈 (M2.1)',
      `worker 零重型导入 (forbidden=[]); 0.8s 超时真杀旧 worker (${hangElapsedMs} ms) 并标记 failed; BrokenProcessPool 自动重建后新 PDF 导入检索 100% 正常`,
    )

    // =========================================================================
    // S09 (M2.1)：同数据目录单实例防双开校验（CreateMutexW + 运行时端口发现）
    // =========================================================================
    const tDup0 = performance.now()
    const dupRun = await new Promise((resolve, reject) => {
      const dupEnv = { ...process.env }
      delete dupEnv.PAPERPILOT_SESSION_TOKEN
      delete dupEnv.PAPERPILOT_DATA_DIR
      const dupProc = spawn(targetExePath, ['--no-browser', '--data-dir', externalDataDir], {
        cwd: targetPortableDir,
        env: dupEnv,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      let out = ''
      let err = ''
      const timer = setTimeout(() => {
        dupProc.kill('SIGKILL')
        reject(new Error(`二次双开实例未在预期时间内干净退出。stdout=${out}\nstderr=${err}`))
      }, 10000)
      dupProc.stdout.on('data', (c) => {
        out += c.toString('utf-8')
      })
      dupProc.stderr.on('data', (c) => {
        err += c.toString('utf-8')
      })
      dupProc.once('exit', (code) => {
        clearTimeout(timer)
        resolve({ code, stdout: out, stderr: err, elapsedMs: Math.round(performance.now() - tDup0) })
      })
    })

    assert.equal(dupRun.code, 0, `二次双开实例应以 exitCode=0 干净退出，实际 code=${dupRun.code}, stderr=${dupRun.stderr}`)
    const dupEventLine = dupRun.stdout
      .split(/\r?\n/)
      .map((l) => l.trim())
      .find((l) => l.startsWith('{') && l.includes('"already_running"'))
    assert.ok(dupEventLine, `二次双开实例未输出 already_running 事件: ${dupRun.stdout}`)
    const dupEvent = JSON.parse(dupEventLine)
    assert.equal(dupEvent.event, 'already_running')
    assert.equal(dupEvent.existing_port, instance2.port, '二次双开实例必须精准识别已有实例监听端口')
    assert.equal(dupEvent.url, `http://127.0.0.1:${instance2.port}/`)

    // 确认原实例 SQLite 与 HTTP 服务零受扰
    const checkPrimaryAlive = await rawHttpRequest({
      port: instance2.port,
      path: `/api/projects/${projectId}`,
      headers: auth2,
    })
    assert.equal(checkPrimaryAlive.status, 200)
    const refCountBeforeKill = checkPrimaryAlive.json.references.length

    logPass(
      'S09 同数据目录单实例防双开校验 (M2.1)',
      `二次启动在 ${dupRun.elapsedMs} ms 内命中 CreateMutexW 互斥锁，识别已有实例 127.0.0.1:${dupEvent.existing_port} 并以 code=0 干净退出，原实例零受扰`,
    )

    // =========================================================================
    // S10 (M2.1)：PDF 解析中途强杀 PaperPilot.exe (taskkill /F /PID，不走 lifespan) 后重启恢复
    // =========================================================================
    const mpMidKill = buildMultipartPdfBody('mid_parse_kill.pdf', fs.readFileSync(pdfFixtures.kill))
    // 发起一个将在 worker 中停留 15s 的一键导入请求（不 await 完成，模拟正在解析中途）
    const inflightImportPromise = rawHttpRequest({
      port: instance2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: {
        ...auth2,
        'Content-Type': mpMidKill.contentType,
        'X-PaperPilot-Fault-Inject': 'worker_hang_15s',
      },
      body: mpMidKill.body,
    }).catch((err) => ({ abortedByKill: true, message: String(err.message || err) }))

    // 轮询等待直到 SQLite 中出现 parse_status='importing' 半成品记录且 worker 子进程正在活跃执行
    const dbFilePath = path.join(externalDataDir, 'paperpilot.db')
    let midParseWorkerPids = []
    let sawImportingRecord = false
    for (let attempt = 0; attempt < 30; attempt += 1) {
      await sleep(120)
      const hSnap = await rawHttpRequest({ port: instance2.port, path: '/api/health', headers: auth2 }).catch(
        () => null,
      )
      if (hSnap && hSnap.status === 200) {
        midParseWorkerPids = hSnap.json.pdf_pool.slots
          .map((s) => s.worker_pid)
          .filter((p) => typeof p === 'number' && p > 0)
      }
      const dbSnap = inspectSqliteState(dbFilePath)
      if (dbSnap.docs.some((d) => d.parse_status === 'importing') && midParseWorkerPids.length > 0) {
        sawImportingRecord = true
        break
      }
    }
    assert.equal(sawImportingRecord, true, '强杀前应观察到正在解析中的 importing 半成品记录与活跃 worker 子进程')
    const aliveBeforeTaskkill = checkPidsAlive(midParseWorkerPids)
    assert.ok(
      Object.values(aliveBeforeTaskkill).every((v) => v === true),
      `强杀前 worker 子进程应处于存活态: ${JSON.stringify(aliveBeforeTaskkill)}`,
    )

    // 使用 taskkill /F /PID <mainPid>（严禁带 /T，专门检验 Windows Job Object KILL_ON_JOB_CLOSE 内核级自动清理！）
    const mainPidToKill = instance2.proc.pid
    execFileSync('taskkill.exe', ['/F', '/PID', String(mainPidToKill)], { stdio: 'ignore' })
    await inflightImportPromise
    instance2 = null

    // 等待最多 2.5s 让内核回收句柄并校验所有 PDF worker 子进程 100% 已被 Job Object 自动消灭（零孤儿残留）
    let allWorkersCleaned = false
    let finalWorkerAliveMap = {}
    for (let i = 0; i < 20; i += 1) {
      finalWorkerAliveMap = checkPidsAlive(midParseWorkerPids)
      if (Object.values(finalWorkerAliveMap).every((v) => v === false)) {
        allWorkersCleaned = true
        break
      }
      await sleep(125)
    }
    assert.equal(
      allWorkersCleaned,
      true,
      `严重故障：强杀 PaperPilot.exe (PID=${mainPidToKill}) 后残留了孤儿 worker 子进程: ${JSON.stringify(finalWorkerAliveMap)}`,
    )

    // 在同一外置数据目录重启全新 frozen PaperPilot.exe (instance3)，验证 WAL 恢复与启动自检清理
    instance3 = await startPortableExe({
      exePath: targetExePath,
      exeCwd: targetPortableDir,
      dataDir: externalDataDir,
      enableFaultInjection: false,
    })
    const auth3 = { 'X-Session-Token': instance3.sessionToken }

    assert.ok(
      instance3.healthJson.startup_recovery.cleaned_interrupted_imports >= 1,
      `重启自检必须清理中断的 importing 半成品记录，实际: ${JSON.stringify(instance3.healthJson.startup_recovery)}`,
    )
    assert.ok(
      instance3.healthJson.startup_recovery.cleaned_orphan_pdfs >= 1,
      `重启自检必须清理中断遗留的孤儿 PDF 文件，实际: ${JSON.stringify(instance3.healthJson.startup_recovery)}`,
    )

    const postKillDbAudit = inspectSqliteState(dbFilePath)
    assert.equal(postKillDbAudit.integrity, 'ok', '强杀重启后 SQLite WAL integrity_check 必须为 ok')
    assert.equal(
      postKillDbAudit.docs.some((d) => d.parse_status === 'importing' || d.parse_status === 'parsing'),
      false,
      `重启自检后不得残留任何 importing/parsing 未完成记录: ${JSON.stringify(postKillDbAudit.docs)}`,
    )

    const projAfterKillRes = await rawHttpRequest({
      port: instance3.port,
      path: `/api/projects/${projectId}`,
      headers: auth3,
    })
    assert.equal(projAfterKillRes.status, 200)
    assert.equal(
      sha256(projAfterKillRes.json.sections[0].content),
      expectedMdHash,
      '强杀重启后已保存正文 SHA-256 必须 100% 无损',
    )
    assert.equal(
      projAfterKillRes.json.references.length,
      refCountBeforeKill,
      '中断的半成品文献必须被干净清理，不得产生幽灵残缺文献',
    )
    assert.equal(fs.readdirSync(projPdfDir).length, 4, '外置 pdfs/ 目录文件数必须与 4 篇已成功解析文献严格一致')

    // 重新正常导入刚才中断的 pdfFixtures.kill，验证顺利 201 入库、可检索且无重复文献
    const retryKillPdfRes = await rawHttpRequest({
      port: instance3.port,
      method: 'POST',
      path: `/api/projects/${projectId}/references/import-pdf`,
      headers: { ...auth3, 'Content-Type': mpMidKill.contentType },
      body: mpMidKill.body,
    })
    assert.equal(retryKillPdfRes.status, 201, `强杀恢复后重新导入 PDF 失败: ${retryKillPdfRes.text}`)
    assert.equal(retryKillPdfRes.json.deduplicated, false)

    const verifyKillSearch = await rawHttpRequest({
      port: instance3.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: auth3,
      body: { query: 'KillRecoveryWalM21', enable_query_expansion: false },
    })
    assert.equal(verifyKillSearch.status, 200)
    assert.equal(verifyKillSearch.json.hits.length, 2, '2 页测试 PDF 重导后应精确命中 2 条页内切片')
    assert.ok(
      verifyKillSearch.json.hits.every((h) => h.pref_id === retryKillPdfRes.json.reference.pref_id),
      '命中切片必须全部归属重导后的唯一文献记录',
    )
    const hitPages = verifyKillSearch.json.hits.map((h) => h.printed_page).sort()
    assert.deepEqual(hitPages, ['405', '406'])

    const finalProjCheck = (
      await rawHttpRequest({ port: instance3.port, path: `/api/projects/${projectId}`, headers: auth3 })
    ).json
    assert.equal(finalProjCheck.references.length, refCountBeforeKill + 1, '重导后文献总数应精确 +1，零重复文献')

    logPass(
      'S10 PDF 解析中途强杀主进程恢复、零孤儿残留与半成品自检清理 (M2.1)',
      `taskkill /F /PID ${mainPidToKill} 后 ${midParseWorkerPids.length} 个 worker 由 Job Object 自动销毁 (零孤儿)；重启 WAL integrity=ok，自动清理半成品文献与孤儿 PDF，重导检索零重复`,
    )

    // =========================================================================
    // S11 (M3 Frozen E2E)：frozen PaperPilot.exe 检索三档接口 (NONE/WEAK/STRONG)、
    //                      外置 BYOK + fetch 流式写作、断线 seq 续传、[@ev:E001] 事务转正与「证据不足」补证引导
    // =========================================================================
    const mockFrozenLlm = http.createServer((req, res) => {
      const chunks = []
      req.on('data', (c) => chunks.push(c))
      req.on('end', async () => {
        let body = {}
        try {
          body = JSON.parse(Buffer.concat(chunks).toString('utf-8'))
        } catch {
          body = {}
        }
        const msgs = Array.isArray(body.messages) ? body.messages : []
        const userText = [...msgs].reverse().find((m) => m?.role === 'user')?.content || ''

        if (!body.stream) {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [{ index: 0, message: { role: 'assistant', content: 'OK' }, finish_reason: 'stop' }],
            }),
          )
          return
        }

        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-cache',
        })
        let closed = false
        res.on('close', () => {
          closed = true
        })

        const outChunks = userText.includes('[FROZEN_INSUFFICIENT]')
          ? [
              '【证据不足】当前项目文献库缺乏托卡马克磁流体撕裂模实验数据（如 [@ev:E001] 仅为便携包检索测试文献），',
              '建议补充核聚变等离子体物理与电子回旋电流驱动方向的学术文献。',
            ]
          : [
              '在冻结便携包实测中，',
              '本地检索证据与流式写作草稿实现了严格事务级隔离 ',
              '[@ev:E001]，',
              '且断线续传零丢字。',
            ]

        for (let i = 0; i < outChunks.length; i += 1) {
          if (closed) return
          await sleep(25)
          if (closed) return
          res.write(
            'data: ' +
              JSON.stringify({
                choices: [
                  {
                    index: 0,
                    delta: { content: outChunks[i] },
                    finish_reason: i === outChunks.length - 1 ? 'stop' : null,
                  },
                ],
              }) +
              '\n\n',
          )
        }
        if (!closed) {
          res.write('data: [DONE]\n\n')
          res.end()
        }
      })
    })
    await new Promise((resolve) => mockFrozenLlm.listen(0, '127.0.0.1', resolve))
    const mockFrozenPort = mockFrozenLlm.address().port
    const frozenProbeKey = 'sk-frozen-smoke-m3-' + crypto.randomBytes(6).toString('hex')

    try {
      // 1) 在中文空格外置数据目录下配置 BYOK
      const putByokFrozen = await rawHttpRequest({
        port: instance3.port,
        method: 'PUT',
        path: '/api/settings/byok',
        headers: auth3,
        body: {
          base_url: `http://127.0.0.1:${mockFrozenPort}/v1`,
          model: 'frozen-mock-writer',
          api_key: frozenProbeKey,
        },
      })
      assert.equal(putByokFrozen.status, 200)
      assert.equal(putByokFrozen.json.has_api_key, true)

      // 2) 验证 frozen exe 下 NONE / WEAK / STRONG 检索分级接口契约
      const fNone = await rawHttpRequest({
        port: instance3.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: auth3,
        body: { query: 'NonExistentFrozenToken99999', enable_query_expansion: false },
      })
      assert.equal(fNone.json.retrieval_tier, 'NONE')

      const fStrong = await rawHttpRequest({
        port: instance3.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: auth3,
        body: { query: 'QuantumLatticeZ9', enable_query_expansion: false },
      })
      assert.equal(fStrong.json.retrieval_tier, 'STRONG')
      assert.equal(fStrong.json.hits[0].hit_tier, 'STRONG')

      const fWeak = await rawHttpRequest({
        port: instance3.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: auth3,
        body: { query: 'QuantumLatticeZ9 MissingHighIdfAlpha MissingHighIdfBeta', enable_query_expansion: false },
      })
      assert.equal(fWeak.json.retrieval_tier, 'WEAK')
      assert.ok(fWeak.json.hits.length >= 1, 'WEAK 结果绝不可隐藏')

      // 3) 验证 frozen exe 下 fetch 流式生成 + 断线 seq 续传 + Draft Buffer 零递增 project_revision + [@ev:E001] 事务转正 (+1)
      const projBeforeM3 = (
        await rawHttpRequest({ port: instance3.port, path: `/api/projects/${projectId}`, headers: auth3 })
      ).json
      const revBeforeM3 = projBeforeM3.project_revision
      const secBeforeM3 = projBeforeM3.sections[0]

      const firstHalfCtrl = new AbortController()
      const genFetchRes = await fetch(`http://127.0.0.1:${instance3.port}/api/projects/${projectId}/ai/generate`, {
        method: 'POST',
        headers: {
          ...auth3,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          request_id: 'req_frozen_m3_promote',
          section_id: secBeforeM3.section_id,
          mode: 'append_draft',
          base_version: secBeforeM3.version,
          anchor: {
            selected_text: '',
            prefix_context: secBeforeM3.content.slice(-30),
            suffix_context: '',
            at_start: false,
            at_end: true,
          },
          prompt: '在章节末尾补充便携包溯源结论',
          retrieval_query: 'QuantumLatticeZ9',
        }),
        signal: firstHalfCtrl.signal,
      })
      assert.equal(genFetchRes.status, 200)
      const frozenTaskId = genFetchRes.headers.get('x-task-id')
      assert.ok(frozenTaskId)

      // 读到首包 delta 后主动 abort 模拟前端断连，随后无 offset 重连 GET .../stream
      const reader1 = genFetchRes.body.getReader()
      const dec1 = new TextDecoder('utf-8', { fatal: true })
      let seenDelta1 = false
      let buf1 = ''
      try {
        for (;;) {
          const { value, done } = await reader1.read()
          if (done) break
          buf1 += dec1.decode(value, { stream: true })
          if (buf1.includes('event: delta')) {
            seenDelta1 = true
            firstHalfCtrl.abort()
            break
          }
        }
      } catch {
        // expected AbortError
      }
      assert.equal(seenDelta1, true)

      const resumeFetchRes = await fetch(
        `http://127.0.0.1:${instance3.port}/api/projects/${projectId}/ai/tasks/${frozenTaskId}/stream`,
        { headers: auth3 },
      )
      assert.equal(resumeFetchRes.status, 200)
      const resumedSseText = await resumeFetchRes.text()
      assert.ok(resumedSseText.includes('event: snapshot'), '续传首帧必须下发 snapshot')
      assert.ok(resumedSseText.includes('event: done'), '续传流应正常收敛至 done')

      // 核验未采纳前 project_revision 不变
      const projMidM3 = (
        await rawHttpRequest({ port: instance3.port, path: `/api/projects/${projectId}`, headers: auth3 })
      ).json
      assert.equal(projMidM3.project_revision, revBeforeM3, 'Draft Buffer 阶段绝不可递增 project_revision')

      // 执行 [@ev:E001] 事务转正采纳
      const adoptFrozenRes = await rawHttpRequest({
        port: instance3.port,
        method: 'POST',
        path: `/api/projects/${projectId}/ai/tasks/${frozenTaskId}/adopt`,
        headers: auth3,
        body: {},
      })
      assert.equal(adoptFrozenRes.status, 200, `frozen exe 采纳草稿失败: ${adoptFrozenRes.text}`)
      assert.equal(adoptFrozenRes.json.project_revision, revBeforeM3 + 1)
      assert.equal(adoptFrozenRes.json.promoted_evidences.length, 1)
      assert.equal(adoptFrozenRes.json.promoted_evidences[0].printed_page, '77')

      // 4) 验证 frozen exe 下「证据不足」返回补证建议且不写入任何非法引用
      const insuffFetchRes = await fetch(
        `http://127.0.0.1:${instance3.port}/api/projects/${projectId}/ai/generate`,
        {
          method: 'POST',
          headers: { ...auth3, 'Content-Type': 'application/json' },
          body: JSON.stringify({
            request_id: 'req_frozen_m3_insuff',
            section_id: secBeforeM3.section_id,
            mode: 'append_draft',
            base_version: adoptFrozenRes.json.new_version,
            anchor: { selected_text: '', prefix_context: '', suffix_context: '', at_start: false, at_end: true },
            prompt: '核聚变撕裂模控制 [FROZEN_INSUFFICIENT]',
            retrieval_query: 'QuantumLatticeZ9 MissingTokamakToken',
          }),
        },
      )
      assert.equal(insuffFetchRes.status, 200)
      const insuffTaskId = insuffFetchRes.headers.get('x-task-id')
      await insuffFetchRes.text()

      const insuffSnap = await rawHttpRequest({
        port: instance3.port,
        path: `/api/projects/${projectId}/ai/tasks/${insuffTaskId}`,
        headers: auth3,
      })
      assert.equal(insuffSnap.json.insufficient_evidence, true)
      assert.ok(String(insuffSnap.json.missing_evidence_guidance || '').includes('建议补充'))
      assert.equal(insuffSnap.json.draft_text.includes('[@ev:'), false)

      const adoptInsuffFrozen = await rawHttpRequest({
        port: instance3.port,
        method: 'POST',
        path: `/api/projects/${projectId}/ai/tasks/${insuffTaskId}/adopt`,
        headers: auth3,
        body: {},
      })
      assert.equal(adoptInsuffFrozen.status, 422)
      assert.equal(adoptInsuffFrozen.json.detail.code, 'INSUFFICIENT_EVIDENCE')

      // 验证外置 SQLite 库零 API Key 明文
      const frozenDbBytes = fs.readFileSync(dbFilePath)
      assert.equal(frozenDbBytes.includes(Buffer.from(frozenProbeKey, 'utf-8')), false)

      logPass(
        'S11 frozen exe 检索三档接口、流式续传、[@ev:E001] 事务转正与证据不足补证引导 (M3)',
        `NONE/WEAK/STRONG 校验通过；fetch 流式断线续传 + Draft Buffer 零递增 rev + [@ev:E001] 转正印刷页 p.77 (+1 rev) + 证据不足补证引导 422 拦截全通过`,
      )
    } finally {
      await new Promise((resolve) => mockFrozenLlm.close(() => resolve()))
    }

    const smokeReport = {
      status: 'PASSED',
      portable_package: {
        total_size_mb: pkgMetrics.totalMb,
        total_bytes: pkgMetrics.totalBytes,
        file_count: pkgMetrics.fileCount,
      },
      chinese_space_paths: {
        exe_path: targetExePath,
        external_data_dir: externalDataDir,
      },
      startup_latency_ms: {
        cold_start_stdout_ready_ms: coldStdoutReadyMs,
        cold_start_health_ready_ms: coldHealthReadyMs,
        cold_start_internal_breakdown_ms: coldTimings,
        warm_restart_stdout_ready_ms: warmStdoutReadyMs,
        warm_restart_health_ready_ms: warmHealthReadyMs,
        warm_restart_internal_breakdown_ms: warmTimings,
        post_kill_restart_health_ready_ms: instance3.healthReadyMs,
      },
      steps_passed: passSteps,
      encoding_or_path_anomalies_found: false,
      verified_at: new Date().toISOString(),
    }

    const smokeReportPath = path.join(ROOT_DIR, 'dist', 'portable_m1_smoke_report.json')
    fs.writeFileSync(smokeReportPath, JSON.stringify(smokeReport, null, 2), 'utf-8')

    console.log('----------------------------------------------------------------------')
    console.log(
      `正式便携包中文空格路径全链路加固冒烟验收：全部通过 (${passSteps.length}/${passSteps.length} PASS)！`,
    )
    console.log(`  - 纯净便携包总体积           : ${pkgMetrics.totalMb} MB`)
    console.log(`  - 纯净便携包文件数量         : ${pkgMetrics.fileCount} 个`)
    console.log(
      `  - 冷启动 -> /api/health 就绪 : ${coldHealthReadyMs} ms (stdout ready: ${coldStdoutReadyMs} ms)`,
    )
    console.log(`  - 冷启动进程内分段埋点       : ${JSON.stringify(coldTimings)}`)
    console.log(
      `  - 热重启 -> /api/health 就绪 : ${warmHealthReadyMs} ms (stdout ready: ${warmStdoutReadyMs} ms)`,
    )
    console.log(`  - 热重启进程内分段埋点       : ${JSON.stringify(warmTimings)}`)
    console.log(`  - 验收报告文件               : ${smokeReportPath}`)
    console.log('======================================================================')
  } finally {
    if (instance1) await instance1.stop()
    if (instance2) await instance2.stop()
    if (instance3) await instance3.stop()
  }
}

runPortableSmoke().catch((err) => {
  console.error('\n[FAIL] 便携包冒烟验收失败:', err)
  process.exit(1)
})
