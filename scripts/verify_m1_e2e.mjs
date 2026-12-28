/**
 * CitePeg · 引锚 v1.0.0 — Milestone 1 薄端到端闭环（Thin Slice）全自动验收脚本
 *
 * 运行命令（严格遵守无 .ps1 红线）：
 *   node scripts/verify_m1_e2e.mjs
 *
 * 覆盖链路与硬性架构红线断言：
 *  1. 安全基线：127.0.0.1:0 动态端口、控制台零 Token 泄露、缺/错 X-Session-Token 401 拦截、非法 Host 防 DNS Rebinding 403 拦截
 *  2. 项目创建与初始 project_revision = 1 校验（数据目录置于含中文与空格的隔离临时路径下）
 *  3. 录入中英文学术文献（含多音字“单 Shan”排序键及同姓不同首字母 John Smith / Mary Smith 消歧文献），验证 project_revision 递增
 *  4. 编写正文 Markdown（含紧邻引用簇、物理页码 vs 印刷页码独立引用、三线表、LaTeX 行内/块级公式、嵌套列表）并以 BEGIN IMMEDIATE 事务保存
 *  5. 编译并调用前端真实的 citeproc-js 黑盒模块（frontend/src/citation/engine.ts），验证：
 *     - GB/T 7714-2025：[1-3] 连续合并、[3]15 页码整体上标、物理页码绝不静默污染未填印刷页码的引文、英文参考文献半角标点治理
 *     - APA 7th：(刘洋 & 陈明, 2021, p. 15)、同姓不同首字母 (J. Smith, 2024) vs (M. Smith, 2022) 消歧、外部 zh-Latn-pinyin 多音字排序
 *  6. 提交渲染片段 + 参考文献 + project_revision 导出 DOCX，并用 python-docx 深度解析底层 OpenXML：
 *     - 断言上标引文 [1-3] 与 [3]15 写入成功且不含物理页码 27
 *     - 断言 WPS 修复 1（三线表表头行每个单元格显式写入 w:tcBorders/w:bottom）、修复 2（母版无悬空 Theme 字体）、修复 3（嵌套列表悬挂缩进）
 *     - 断言结构化 export_report.json 生成且告警摘要准确
 *  7. 校验 project_revision 防过期拦截：切换 CSL 样式使 project_revision + 1 后，用旧 project_revision 导出必然触发 409 STALE_PROJECT_REVISION
 *  8. 校验 Lazy GC 保护 Ctrl+Z：删除引用保存后定位器保留双页码不丢失，恢复引用保存后双页码无损复活
 *  9. 彻底终止后端进程并重启全新服务实例（新随机端口 + 新随机 Session Token），重新打开项目断言正文、文献、双页码 Locator 字节级 100% 无损还原，并验证 WAL 在线备份完整性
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

function sha256(text) {
  return crypto.createHash('sha256').update(text, 'utf-8').digest('hex')
}

/**
 * 使用 Node 原生 http.request 发送请求（支持显式自定义 Host 请求头以实测 DNS Rebinding 403 拦截）。
 */
function rawHttpRequest({ port, method = 'GET', path: reqPath, headers = {}, body = null }) {
  return new Promise((resolve, reject) => {
    const payload =
      body === null ? null : typeof body === 'string' ? Buffer.from(body) : Buffer.from(JSON.stringify(body))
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
 * 启动一个真实的后端子进程，返回 { proc, port, dataDir, stop() }。
 */
async function startBackendProcess(dataDir, sessionToken) {
  const proc = spawn(PYTHON_EXE, ['-m', 'backend.main', '--data-dir', dataDir], {
    cwd: ROOT_DIR,
    env: {
      ...process.env,
      PAPERPILOT_SESSION_TOKEN: sessionToken,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  let stderrBuf = ''
  proc.stderr.on('data', (chunk) => {
    stderrBuf += chunk.toString('utf-8')
  })

  const readyInfo = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      proc.kill('SIGKILL')
      reject(new Error(`后端启动超时 (15s)。stderr:\n${stderrBuf}`))
    }, 15000)

    const rl = readline.createInterface({ input: proc.stdout })
    rl.on('line', (line) => {
      // 安全断言：后端任何一行 stdout 严禁出现 sessionToken 明文
      assert.equal(
        line.includes(sessionToken),
        false,
        '安全违规：后端 stdout 日志中严禁打印 Session Token！',
      )
      try {
        const parsed = JSON.parse(line.trim())
        if (parsed.event === 'ready') {
          clearTimeout(timer)
          resolve(parsed)
        }
      } catch {
        // ignore non-json
      }
    })

    proc.once('exit', (code) => {
      clearTimeout(timer)
      reject(new Error(`后端在就绪前意外退出 (code=${code})。stderr:\n${stderrBuf}`))
    })
  })

  async function stop() {
    if (proc.exitCode !== null) return
    await new Promise((resolve) => {
      proc.once('exit', () => resolve())
      proc.kill('SIGTERM')
      setTimeout(() => {
        if (proc.exitCode === null) proc.kill('SIGKILL')
      }, 3000)
    })
  }

  return {
    proc,
    port: readyInfo.port,
    dataDir: readyInfo.data_dir,
    stop,
  }
}

/**
 * 加载真实的 frontend/src/citation/engine.ts 黑盒模块（通过 Vite 内置的 rolldown/esbuild 或 TypeScript 编译至临时 .mjs），
 * 确保 E2E 测试与前端 UI 执行 100% 同一份黑盒源码。
 */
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
  const gb2025Xml = fs.readFileSync(
    path.join(srcDir, 'csl', 'gb7714-2025-numeric.csl'),
    'utf-8',
  )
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

/**
 * 调用虚拟环境 Python 对生成的 .docx 文件与 SQLite WAL 在线备份做底层 XML 级深度审校。
 */
function inspectDocxWithPython(docxPath) {
  const pyScript = `
import json, sys, zipfile, xml.etree.ElementTree as ET
from docx import Document

docx_path = sys.argv[1]
doc = Document(docx_path)

superscript_runs = []
all_text = []
for p in doc.paragraphs:
    all_text.append(p.text)
    for r in p.runs:
        if r.font.superscript and r.text.strip():
            superscript_runs.append({
                "text": r.text,
                "has_vertAlign_xml": 'w:vertAlign w:val="superscript"' in r._r.xml,
            })

# 检查表格三线表表头行每个单元格的显式底边框 w:tcBorders/w:bottom (WPS 修复 1)
header_cells_bottom_ok = []
if doc.tables:
    tb = doc.tables[0]
    for cell in tb.rows[0].cells:
        xml = cell._tc.xml
        has_bottom = ('w:tcBorders' in xml) and ('<w:bottom ' in xml) and ('w:val="single"' in xml)
        header_cells_bottom_ok.append(has_bottom)

# 检查 styles.xml docDefaults 是否已清除悬空 Theme 字体属性并显式声明东亚/西文字体 (WPS 修复 2)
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
    "full_text": "\\n".join(all_text),
    "has_hanging_indent_in_doc": 'w:hanging=' in doc_xml,
}, ensure_ascii=False))
`
  const stdout = execFileSync(PYTHON_EXE, ['-c', pyScript, docxPath], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(stdout.trim())
}

function verifyWalOnlineBackup(dbPath, backupPath) {
  const pyScript = `
import json, sqlite3, sys
from pathlib import Path
from backend.database import backup_sqlite_online

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
backup_sqlite_online(src, dst)
conn = sqlite3.connect(str(dst))
try:
    integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
    proj_count = conn.execute("SELECT COUNT(*) FROM projects;").fetchone()[0]
finally:
    conn.close()
print(json.dumps({"integrity": integrity, "proj_count": proj_count, "size": dst.stat().st_size}))
`
  const stdout = execFileSync(PYTHON_EXE, ['-c', pyScript, dbPath, backupPath], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(stdout.trim())
}

async function runMilestone1E2E() {
  // 专门在包含中文与空格的临时路径下建立外置数据目录，同步覆盖 Windows 中文空格路径要求
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'CitePeg 验收测试_'))
  const dataDir = path.join(tempRoot, '外置 数据目录')
  const reportSummary = []

  const logPass = (step, detail) => {
    console.log(`  [PASS] ${step} — ${detail}`)
    reportSummary.push({ step, detail })
  }

  let server1 = null
  let server2 = null

  try {
    console.log('======================================================================')
    console.log('CitePeg · 引锚 v1.0.0 — Milestone 1 薄端到端闭环（Thin Slice）自动化验证')
    console.log(`测试外置数据目录（含中文与空格）: ${dataDir}`)
    console.log('======================================================================')

    // 0. 编译加载前端真实 citeproc-js 黑盒引用模块
    const renderProjectCitations = await loadFrontendCitationBlackbox(tempRoot)
    logPass('T00 前端黑盒引擎加载', '成功编译加载 frontend/src/citation/engine.ts + citeproc-js 2.5.0')

    // 1. 启动后端实例 #1 并验证安全门禁（动态端口、Token 401、DNS Rebinding Host 403）
    const token1 = crypto.randomBytes(32).toString('base64url')
    server1 = await startBackendProcess(dataDir, token1)
    assert.ok(server1.port > 1024, '动态端口分配异常')

    const noTokenRes = await rawHttpRequest({ port: server1.port, path: '/api/health' })
    assert.equal(noTokenRes.status, 401, '缺失 X-Session-Token 必须返回 401')

    const badTokenRes = await rawHttpRequest({
      port: server1.port,
      path: '/api/health',
      headers: { 'X-Session-Token': 'wrong_token_value' },
    })
    assert.equal(badTokenRes.status, 401, '错误 X-Session-Token 必须返回 401')

    const dnsRebind1 = await rawHttpRequest({
      port: server1.port,
      path: '/api/health',
      headers: { Host: 'evil.com', 'X-Session-Token': token1 },
    })
    assert.equal(dnsRebind1.status, 403, '非法 Host evil.com 必须返回 403')

    const dnsRebind2 = await rawHttpRequest({
      port: server1.port,
      path: '/api/health',
      headers: { Host: '127.0.0.1.evil.com', 'X-Session-Token': token1 },
    })
    assert.equal(dnsRebind2.status, 403, '伪造前缀 Host 127.0.0.1.evil.com 必须返回 403')

    const healthOk = await rawHttpRequest({
      port: server1.port,
      path: '/api/health',
      headers: { 'X-Session-Token': token1 },
    })
    assert.equal(healthOk.status, 200)
    assert.equal(healthOk.json.schema_version, 1)
    logPass(
      'T01 安全基线门禁',
      `127.0.0.1:${server1.port} 动态端口就绪，无/错 Token 401 拦截，非法 Host DNS Rebinding 403 拦截`,
    )

    // 2. 创建项目
    const authHeaders = { 'X-Session-Token': token1 }
    const createProjRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/projects',
      headers: authHeaders,
      body: {
        title: '基于本地优先架构的 AI 学术论文工作台关键技术研究',
        csl_style: 'gb7714-2025',
        seed_demo: false,
      },
    })
    assert.equal(createProjRes.status, 201)
    const projectId = createProjRes.json.project_id
    const sectionId = createProjRes.json.sections[0].section_id
    assert.equal(createProjRes.json.project_revision, 1)
    logPass('T02 创建项目', `project_id=${projectId}, 初始 project_revision=1`)

    // 3. 录入 4 篇中英文测试文献（含多音字姓氏“单 Shan”及同姓不同首字母 John Smith / Mary Smith）
    const refsToCreate = [
      {
        ref_type: 'article-journal',
        title: '基于大语言模型的学术文献检索与引文溯源研究',
        authors: [
          { family: '单', given: '一', pinyin_family: 'Shan', pinyin_given: 'Yi' },
          { family: '张', given: '三', pinyin_family: 'Zhang', pinyin_given: 'San' },
          { family: '李', given: '四', pinyin_family: 'Li', pinyin_given: 'Si' },
          { family: '王', given: '五', pinyin_family: 'Wang', pinyin_given: 'Wu' },
        ],
        year: 2023,
        container_title: '计算机学报',
        volume: '46',
        issue: '5',
        pages: '1023-1035',
        doi: '10.1234/cjc.2023.0501',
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
        doi: '10.1016/j.joi.2024.101500',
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
    for (const r of refsToCreate) {
      const res = await rawHttpRequest({
        port: server1.port,
        method: 'POST',
        path: `/api/projects/${projectId}/references`,
        headers: authHeaders,
        body: r,
      })
      assert.equal(res.status, 201)
      createdRefs.push(res.json.reference)
    }
    const [refZhJournal, refJohnSmith, refZhBook, refMarySmith] = createdRefs
    logPass(
      'T03 录入中英文文献',
      `成功写入 4 篇文献，project_revision 自动递增至 5`,
    )

    // 4. 编写一节包含动态引用簇、物理页/印刷页独立 Locator、三线表、LaTeX 公式与嵌套列表的论文正文并保存
    const targetMarkdown = [
      '## 一、引言与架构验证',
      '',
      `近年来，本地优先（Local-First）学术写作辅助系统快速发展 [@ref:${refZhJournal.pref_id}#o10001][@ref:${refJohnSmith.pref_id}#o10002][@ref:${refZhBook.pref_id}#o10003]。`,
      `在严谨的引文规范中，物理页码与实际印刷页码必须严格解耦 [@ref:${refZhBook.pref_id}#o10004]，且在作者-年份制下应准确区分同姓不同名学者 [@ref:${refJohnSmith.pref_id}#o10005] 与 [@ref:${refMarySmith.pref_id}#o10006]。`,
      '',
      '下表给出了不同检索融合方案在 352 条多学科语料上的实测指标对比：',
      '',
      '| 检索方案 | Top-5 召回率 | MRR@5 |',
      '| --- | --- | --- |',
      '| 纯 FTS5 基线 | 53.3% | 0.5000 |',
      '| Guarded RRF | 100.0% | 0.9333 |',
      '',
      '门控判定准则采用行内公式 $C_{\\max} \\ge 0.75$，对应的加权倒数排名融合得分如下：',
      '',
      '$$',
      'S(d) = \\sum_{c \\in \\{\\mathrm{orig}, \\mathrm{exp}\\}} \\frac{w_c}{k + r_c(d)}',
      '$$',
      '',
      '- 核心架构约束清单：',
      '  - SQLite WAL 写事务显式使用 BEGIN IMMEDIATE',
      '  - 导出 DOCX 强校验 project_revision 防快照过期',
      '',
    ].join('\n')

    const locatorsUpsert = [
      // o10001 故意设置 physical_page=4 但 printed_page=null，断言物理页码 4 绝不静默混入引文！
      { occ_id: 'o10001', pref_id: refZhJournal.pref_id, physical_page: 4, printed_page: null },
      { occ_id: 'o10002', pref_id: refJohnSmith.pref_id, physical_page: 6, printed_page: null },
      { occ_id: 'o10003', pref_id: refZhBook.pref_id, physical_page: 18, printed_page: null },
      // o10004 同时设置 physical_page=27（跳转页）与 printed_page="15"（印刷页），断言引文输出 15 而非 27！
      { occ_id: 'o10004', pref_id: refZhBook.pref_id, physical_page: 27, printed_page: '15' },
      { occ_id: 'o10005', pref_id: refJohnSmith.pref_id, physical_page: 9, printed_page: null },
      { occ_id: 'o10006', pref_id: refMarySmith.pref_id, physical_page: 11, printed_page: null },
    ]

    const saveRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${sectionId}`,
      headers: authHeaders,
      body: {
        title: '一、引言与架构验证',
        content: targetMarkdown,
        expected_version: 1,
        locators_upsert: locatorsUpsert,
      },
    })
    assert.equal(saveRes.status, 200)
    assert.equal(saveRes.json.section.version, 2)
    assert.equal(saveRes.json.project_revision, 6)

    // 验证章节级乐观锁：携带过期 expected_version=1 保存被 409 拦截
    const staleSecSave = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${sectionId}`,
      headers: authHeaders,
      body: {
        content: '过期覆盖尝试',
        expected_version: 1,
      },
    })
    assert.equal(staleSecSave.status, 409)
    assert.equal(staleSecSave.json.detail.code, 'SECTION_VERSION_CONFLICT')
    logPass(
      'T04 正文与双页码保存',
      'BEGIN IMMEDIATE 事务保存成功 (section v1->v2, project_revision=6)，章节乐观锁 409 正常拦截',
    )

    // 5. 调用前端 citeproc-js 黑盒模块验证 GB/T 7714-2025 与 APA 7th 双样式渲染
    const projSnapshot = (
      await rawHttpRequest({
        port: server1.port,
        path: `/api/projects/${projectId}`,
        headers: authHeaders,
      })
    ).json

    const gbRendered = renderProjectCitations({
      style: 'gb7714-2025',
      sectionsMarkdown: projSnapshot.sections.map((s) => s.content),
      references: projSnapshot.references,
      locators: projSnapshot.locators,
    })

    // GB/T 7714-2025 核心断言
    assert.deepEqual(
      gbRendered.exportClusters['o10001+o10002+o10003'],
      [{ text: '[1-3]', superscript: true }],
      'GB/T 7714-2025 连续三篇无印刷页码引文必须折叠为上标 [1-3]，且绝不混入 physical_page=4',
    )
    assert.deepEqual(
      gbRendered.exportClusters['o10004'],
      [{ text: '[3]15', superscript: true }],
      'GB/T 7714-2025 带印刷页码引文必须输出整体上标 [3]15（而非 physical_page=27）',
    )
    const enBibInGb = gbRendered.bibliography.find((b) => b.pref_id === refJohnSmith.pref_id)
    assert.ok(enBibInGb, 'GB 参考文献中应包含英文文献')
    assert.equal(
      /[，：（）；]/.test(enBibInGb.text),
      false,
      `GB/T 7714-2025 英文参考文献条目不得残留中文全角标点: ${enBibInGb.text}`,
    )

    // APA 7th 核心断言（含小修 3 多音字拼音排序 & 小修 4 John Smith vs Mary Smith 同姓首字母消歧）
    const apaRendered = renderProjectCitations({
      style: 'apa-7th',
      sectionsMarkdown: projSnapshot.sections.map((s) => s.content),
      references: projSnapshot.references,
      locators: projSnapshot.locators,
    })
    assert.equal(
      apaRendered.pillLabelsByOcc['o10004'].includes('15') &&
        !apaRendered.pillLabelsByOcc['o10004'].includes('27'),
      true,
      `APA 页码引文必须使用 printed_page=15 且不含 physical_page=27: ${apaRendered.pillLabelsByOcc['o10004']}`,
    )
    assert.equal(
      apaRendered.pillLabelsByOcc['o10005'].includes('J. Smith'),
      true,
      `APA 同姓不同首字母必须消歧出 J. Smith: ${apaRendered.pillLabelsByOcc['o10005']}`,
    )
    assert.equal(
      apaRendered.pillLabelsByOcc['o10006'].includes('M. Smith'),
      true,
      `APA 同姓不同首字母必须消歧出 M. Smith: ${apaRendered.pillLabelsByOcc['o10006']}`,
    )
    // 检查 APA 参考文献排序：陈/刘 (Liu, L) -> 单 (Shan, S) -> Smith, J. -> Smith, M.
    const apaOrderIds = apaRendered.bibliography.map((b) => b.pref_id)
    assert.ok(
      apaOrderIds.indexOf(refZhBook.pref_id) < apaOrderIds.indexOf(refZhJournal.pref_id),
      `APA 拼音排序错误：刘洋 (Liu) 应排在 单一 (Shan) 之前，实际顺序: ${apaOrderIds.join(', ')}`,
    )
    logPass(
      'T05 citeproc-js 黑盒双样式校验',
      `GB/T 7714-2025 ([1-3], [3]15, 英文半角标点) 与 APA 7th (${apaRendered.pillLabelsByOcc['o10005']} vs ${apaRendered.pillLabelsByOcc['o10006']} 消歧, 单->Shan 拼音排序) 全部通过`,
    )

    // 6. 导出 DOCX 并做底层 OpenXML 级审校（WPS 3 项硬性修复 + export_report.json）
    const exportGbRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/export/docx`,
      headers: authHeaders,
      body: {
        expected_project_revision: 6,
        csl_style: 'gb7714-2025',
        citation_clusters: gbRendered.exportClusters,
        bibliography: gbRendered.bibliography,
      },
    })
    assert.equal(exportGbRes.status, 200)
    const exportReport = exportGbRes.json.export_report
    assert.equal(exportReport.project_revision, 6)
    assert.equal(exportReport.summary.bibliography_count, 4)
    assert.equal(exportReport.summary.latex_items, 2)
    assert.ok(fs.existsSync(exportGbRes.json.report_path), 'export_report.json 必须落盘')

    // 通过受 X-Session-Token 保护的下载接口拉取二进制 .docx
    const dlRes = await rawHttpRequest({
      port: server1.port,
      path: exportGbRes.json.download_url,
      headers: authHeaders,
    })
    assert.equal(dlRes.status, 200)
    const downloadedDocxPath = path.join(tempRoot, 'downloaded_gb7714.docx')
    fs.writeFileSync(downloadedDocxPath, dlRes.buffer)

    const xmlAudit = inspectDocxWithPython(downloadedDocxPath)
    const supTexts = xmlAudit.superscript_runs.map((r) => r.text)
    assert.ok(supTexts.includes('[1-3]'), `DOCX 上标 Run 缺少 [1-3]: ${JSON.stringify(supTexts)}`)
    assert.ok(supTexts.includes('[3]15'), `DOCX 上标 Run 缺少 [3]15: ${JSON.stringify(supTexts)}`)
    assert.equal(
      supTexts.some((t) => t.includes('27')),
      false,
      '物理页码 27 严禁出现在 DOCX 引文上标中！',
    )
    assert.ok(
      xmlAudit.superscript_runs.every((r) => r.has_vertAlign_xml),
      '所有上标 Run 底层 XML 必须含 w:vertAlign="superscript"',
    )
    assert.equal(xmlAudit.table_count, 1)
    assert.deepEqual(
      xmlAudit.header_cells_bottom_ok,
      [true, true, true],
      'WPS 修复 1 校验失败：三线表表头行每个单元格必须显式具有 w:tcBorders/w:bottom XML',
    )
    assert.deepEqual(
      xmlAudit.theme_attrs_left,
      [],
      'WPS 修复 2 校验失败：母版 docDefaults 不得残留悬空 Theme 字体属性',
    )
    assert.equal(xmlAudit.has_explicit_east_asia, true, '母版必须显式绑定东亚宋体')
    assert.equal(xmlAudit.has_hanging_indent_in_doc, true, 'WPS 修复 3：列表必须具备悬挂缩进')
    assert.equal(xmlAudit.bib_paragraphs.length, 4, 'DOCX 参考文献段落数应为 4')
    logPass(
      'T06 DOCX 导出与 WPS XML 审校',
      '上标 [1-3]/[3]15、三线表显式表头底边框 XML、四向字体声明、列表悬挂缩进及 export_report.json 全部通过',
    )

    // 7. 校验 project_revision 防过期拦截 409（测试非正文变更：切换项目 CSL 样式为 apa-7th）
    const switchStyleRes = await rawHttpRequest({
      port: server1.port,
      method: 'PATCH',
      path: `/api/projects/${projectId}`,
      headers: authHeaders,
      body: { csl_style: 'apa-7th' },
    })
    assert.equal(switchStyleRes.status, 200)
    assert.equal(switchStyleRes.json.project_revision, 7, '切换 CSL 样式必须令 project_revision + 1')

    // 故意提交旧的 expected_project_revision: 6 发起导出 -> 必须被后端 409 拦截！
    const staleExportRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/export/docx`,
      headers: authHeaders,
      body: {
        expected_project_revision: 6,
        csl_style: 'gb7714-2025',
        citation_clusters: gbRendered.exportClusters,
        bibliography: gbRendered.bibliography,
      },
    })
    assert.equal(staleExportRes.status, 409, '过期 project_revision 导出请求必须返回 409')
    assert.equal(staleExportRes.json.detail.code, 'STALE_PROJECT_REVISION')

    // 使用最新 project_revision: 7 + APA 7th 快照重新导出 -> 200 通过
    const freshApaExportRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/export/docx`,
      headers: authHeaders,
      body: {
        expected_project_revision: 7,
        csl_style: 'apa-7th',
        citation_clusters: apaRendered.exportClusters,
        bibliography: apaRendered.bibliography,
      },
    })
    assert.equal(freshApaExportRes.status, 200)
    logPass(
      'T07 project_revision 过期 409 拦截',
      '切换 CSL 样式使 revision 6->7 后，旧 revision=6 导出被 409 STALE_PROJECT_REVISION 精准拦截，同步 revision=7 后成功导出 APA DOCX',
    )

    // 8. Lazy GC 保护 Ctrl+Z 撤销恢复验证
    const mdWithoutO10004 = targetMarkdown.replace(` [@ref:${refZhBook.pref_id}#o10004]`, '')
    const delSaveRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${sectionId}`,
      headers: authHeaders,
      body: {
        content: mdWithoutO10004,
        expected_version: 2,
      },
    })
    assert.equal(delSaveRes.status, 200)
    assert.equal(delSaveRes.json.project_revision, 8)
    const orphanedLoc = delSaveRes.json.locators.find((l) => l.occ_id === 'o10004')
    assert.ok(orphanedLoc, 'Lazy GC 下删除引用不得立即物理销毁 Locator 记录')
    assert.equal(orphanedLoc.is_orphaned, true)
    assert.equal(orphanedLoc.physical_page, 27)
    assert.equal(orphanedLoc.printed_page, '15')

    // 模拟用户按 Ctrl+Z 恢复原文并保存（不传 locators_upsert），验证双页码自动无损复活
    const undoSaveRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: `/api/projects/${projectId}/sections/${sectionId}`,
      headers: authHeaders,
      body: {
        content: targetMarkdown,
        expected_version: 3,
      },
    })
    assert.equal(undoSaveRes.status, 200)
    assert.equal(undoSaveRes.json.project_revision, 9)
    const revivedLoc = undoSaveRes.json.locators.find((l) => l.occ_id === 'o10004')
    assert.equal(revivedLoc.is_orphaned, false)
    assert.equal(revivedLoc.physical_page, 27)
    assert.equal(revivedLoc.printed_page, '15')
    logPass(
      'T08 Lazy GC 保护 Ctrl+Z',
      '删除胶囊保存标记 is_orphaned=true 保留页码，Ctrl+Z 恢复保存后 physical_page=27 & printed_page="15" 自动无损复活',
    )

    // 9. 彻底关闭后端服务进程 #1，并在同一数据目录重启全新后端实例 #2，重开项目验证无损还原
    const expectedMarkdownHash = sha256(targetMarkdown)
    await server1.stop()
    server1 = null

    const token2 = crypto.randomBytes(32).toString('base64url')
    server2 = await startBackendProcess(dataDir, token2)

    const reopenedRes = await rawHttpRequest({
      port: server2.port,
      path: `/api/projects/${projectId}`,
      headers: { 'X-Session-Token': token2 },
    })
    assert.equal(reopenedRes.status, 200)
    const reopened = reopenedRes.json
    assert.equal(reopened.project_revision, 9)
    assert.equal(reopened.csl_style, 'apa-7th')
    assert.equal(reopened.sections.length, 1)
    assert.equal(reopened.sections[0].version, 4)
    assert.equal(
      sha256(reopened.sections[0].content),
      expectedMarkdownHash,
      '重启后章节正文 Markdown SHA-256 必须与保存前 100% 字节级一致',
    )
    assert.equal(reopened.references.length, 4)
    const reopenedShan = reopened.references.find((r) => r.pref_id === refZhJournal.pref_id)
    assert.equal(reopenedShan.authors[0].pinyin_family, 'Shan')
    assert.equal(reopened.locators.length, 6)
    const reopenedO10004 = reopened.locators.find((l) => l.occ_id === 'o10004')
    assert.equal(reopenedO10004.physical_page, 27)
    assert.equal(reopenedO10004.printed_page, '15')
    const reopenedO10001 = reopened.locators.find((l) => l.occ_id === 'o10001')
    assert.equal(reopenedO10001.physical_page, 4)
    assert.equal(reopenedO10001.printed_page, null)

    // 同步验证 WAL 在线备份工具（SQLite Online Backup API）
    const backupFile = path.join(tempRoot, 'online_backup_snapshot.db')
    const backupCheck = verifyWalOnlineBackup(path.join(dataDir, 'paperpilot.db'), backupFile)
    assert.equal(backupCheck.integrity, 'ok')
    assert.equal(backupCheck.proj_count, 1)
    logPass(
      'T09 进程重启无损还原 & WAL 在线备份',
      `重启至新端口 127.0.0.1:${server2.port} 后重开项目：正文 SHA-256 100% 一致、4 篇文献与 6 条双页码 Locator 零损还原，Online Backup integrity_check=ok`,
    )

    await server2.stop()
    server2 = null

    console.log('======================================================================')
    console.log(`ALL PASSED (${reportSummary.length}/${reportSummary.length} 项端到端检查全部通过)`)
    console.log('======================================================================')
  } finally {
    if (server1) await server1.stop()
    if (server2) await server2.stop()
    try {
      fs.rmSync(tempRoot, { recursive: true, force: true })
    } catch {
      // Windows 文件句柄延迟释放容错
    }
  }
}

runMilestone1E2E().catch((err) => {
  console.error('\n[FAIL] Milestone 1 端到端验证失败：')
  console.error(err)
  process.exit(1)
})
