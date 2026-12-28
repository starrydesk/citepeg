/**
 * CitePeg · 引锚 v1.0.0 — Milestone 4-A 数据安全加固与端到端验证脚本
 *
 * 运行命令：
 *   node scripts/verify_m4_e2e.mjs
 *
 * 覆盖验收矩阵（M4A-01 ~ M4A-06）：
 *  1. M4A-01: SQLite WAL 一致性在线备份（活跃 WAL 态生成独立单文件快照、无 -wal/-shm 残留、integrity_check=ok、含最新写入数据）
 *  2. M4A-02: 数据库 Schema 迁移前自动留底（模拟旧版 schema_version=0 升级至 v1，校验迁移前备份生成与内容完整性）
 *  3. M4A-03: Windows DPAPI 解密失败降级兜底（损坏密文 & 损坏 JSON 不崩溃、平滑降级“密钥待重新填写”、项目与 PDF 正常读取）
 *  4. M4A-04: 项目 ZIP 导出无 API Key 泄露检查（绝不含 provider_config.json / byok/ / 明文或 DPAPI 密文 Key）
 *  5. M4A-05: 项目 ZIP 完整往返导入还原（文稿、引用锚点、双页码 physical_page/printed_page、PDF 字节 SHA-256 与 FTS 检索）
 *  6. M4A-06: Zip Slip 路径穿越 / 损坏 ZIP / 缺少 manifest / SHA-256 篡改拦截与干净回滚（零数据目录污染）
 */

import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { fileURLToPath } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')

function sha256Buffer(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex')
}

function runPython(code, extraEnv = {}) {
  return execFileSync(PYTHON_EXE, ['-c', code], {
    cwd: ROOT_DIR,
    env: { ...process.env, ...extraEnv },
    encoding: 'utf-8',
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim()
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
        if (!finalHeaders['Content-Type']) {
          finalHeaders['Content-Type'] = 'application/json'
        }
      }
      finalHeaders['Content-Length'] = String(payload.length)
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
          const text = buf.toString('utf-8')
          let json = null
          try {
            json = JSON.parse(text)
          } catch {
            // binary or non-json
          }
          resolve({ status: res.statusCode, headers: res.headers, buf, text, json })
        })
      },
    )
    req.on('error', reject)
    if (payload) req.write(payload)
    req.end()
  })
}

function buildMultipartFileBody(fieldName, filename, contentType, fileBuffer) {
  const boundary = '----m4aForm_' + crypto.randomBytes(8).toString('hex')
  const body = Buffer.concat([
    Buffer.from(
      `--${boundary}\r\nContent-Disposition: form-data; name="${fieldName}"; filename="${filename}"\r\nContent-Type: ${contentType}\r\n\r\n`,
      'utf-8',
    ),
    fileBuffer,
    Buffer.from(`\r\n--${boundary}--\r\n`, 'utf-8'),
  ])
  return {
    contentType: `multipart/form-data; boundary=${boundary}`,
    body,
  }
}

async function startBackendProcess(dataDir, sessionToken) {
  const proc = spawn(PYTHON_EXE, ['-m', 'backend.main', '--data-dir', dataDir, '--no-browser'], {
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
      reject(new Error(`后端启动超时 (18s)。stderr:\n${stderrBuf}`))
    }, 18000)

    const rl = readline.createInterface({ input: proc.stdout })
    rl.on('line', (line) => {
      try {
        const parsed = JSON.parse(line.trim())
        if (parsed.event === 'ready') {
          clearTimeout(timer)
          resolve(parsed)
        }
      } catch {
        // ignore non-json log lines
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
        if (proc.exitCode === null) proc.kill('SIGKILL')
      }, 4000)
    })
  }

  return { port: readyInfo.port, stop }
}

function generateSamplePdf(pdfPath, uniqueKeyword) {
  runPython(
    `
import fitz
doc = fitz.open()
for idx, label in enumerate(["i", "15", "16"], start=1):
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 120), f"CitePeg M4A Test Page {idx} (printed {label})", fontsize=14)
    page.insert_text((72, 160), "Keyword: ${uniqueKeyword}", fontsize=12)
    page.insert_text((72, 200), "Evidence sentence for dual-page anchor round-trip verification.", fontsize=11)
doc.set_page_labels([
    {"startpage": 0, "style": "r", "firstpagenum": 1},
    {"startpage": 1, "style": "D", "firstpagenum": 15},
])
doc.save(${JSON.stringify(pdfPath)})
doc.close()
`,
  )
  return fs.readFileSync(pdfPath)
}

function snapshotDirFiles(rootDir) {
  if (!fs.existsSync(rootDir)) return []
  const out = []
  function walk(dir) {
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name)
      const rel = path.relative(rootDir, full).replace(/\\/g, '/')
      if (ent.isDirectory()) {
        walk(full)
      } else {
        out.push(rel)
      }
    }
  }
  walk(rootDir)
  out.sort()
  return out
}

const results = []
async function runCheck(id, title, fn) {
  const t0 = Date.now()
  try {
    const detail = await fn()
    const ms = Date.now() - t0
    results.push({ id, title, status: 'PASS', ms, detail: detail || '' })
    console.log(`[PASS] ${id} - ${title} (${ms}ms)${detail ? ` :: ${detail}` : ''}`)
  } catch (err) {
    const ms = Date.now() - t0
    results.push({ id, title, status: 'FAIL', ms, detail: err?.message || String(err) })
    console.error(`[FAIL] ${id} - ${title} (${ms}ms) :: ${err?.message || err}`)
    if (err?.stack) console.error(err.stack)
  }
}

async function main() {
  const workRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'citepeg_m4a_e2e_'))
  const dataDir = path.join(workRoot, 'data')
  const migrationDir = path.join(workRoot, 'migration')
  const assetsDir = path.join(workRoot, 'assets')
  fs.mkdirSync(assetsDir, { recursive: true })

  const sessionToken = crypto.randomBytes(24).toString('hex')
  const authHeaders = { 'X-Session-Token': sessionToken }
  const testApiKey = 'sk-m4a-leak-check-abcdef1234567890'
  const uniquePdfKeyword = 'M4A_ROUNDTRIP_TOKEN_7788'
  const walMarkerTitle = 'WAL活跃一致性快照验证项目_9921'

  let server = null
  let primaryProjectId = ''
  let primaryPrefId = ''
  let primaryPdfSha256 = ''
  let exportedZipPath = ''
  let exportedZipBuffer = null

  try {
    server = await startBackendProcess(dataDir, sessionToken)

    // ------------------------------------------------------------------
    // M4A-01: SQLite WAL 一致性在线备份验证
    // ------------------------------------------------------------------
    await runCheck('M4A-01', 'SQLite WAL 一致性在线备份（活跃 WAL 态单文件快照）', async () => {
      const createRes = await rawHttpRequest({
        port: server.port,
        method: 'POST',
        path: '/api/projects',
        headers: authHeaders,
        body: { title: walMarkerTitle, csl_style: 'gb7714-2025', seed_demo: true },
      })
      assert.equal(createRes.status, 201, `创建项目失败: ${createRes.text}`)
      primaryProjectId = createRes.json.project_id

      // 保持服务活跃（WAL 未关闭），立即触发在线一致性备份
      const backupRes = await rawHttpRequest({
        port: server.port,
        method: 'POST',
        path: '/api/backup',
        headers: authHeaders,
      })
      assert.equal(backupRes.status, 200, `触发备份失败: ${backupRes.text}`)
      assert.equal(backupRes.json.ok, true)
      assert.equal(backupRes.json.integrity_ok, true)

      const backupPath = backupRes.json.backup_path
      assert.equal(fs.existsSync(backupPath), true, '备份文件未落盘')
      assert.equal(fs.existsSync(`${backupPath}-wal`), false, '独立备份快照不应附带 -wal')
      assert.equal(fs.existsSync(`${backupPath}-shm`), false, '独立备份快照不应附带 -shm')

      // 用独立只读连接校验快照完整性与最新活跃写入数据
      const checkJson = runPython(`
import json, sqlite3
conn = sqlite3.connect(${JSON.stringify(`file:${backupPath.replace(/\\/g, '/')}?mode=ro`)}, uri=True)
integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
row = conn.execute("SELECT title FROM projects WHERE project_id = ?", (${JSON.stringify(primaryProjectId)},)).fetchone()
jmode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
conn.close()
print(json.dumps({"integrity": integrity, "title": row[0] if row else None, "journal_mode": jmode}, ensure_ascii=False))
`)
      const parsed = JSON.parse(checkJson)
      assert.equal(parsed.integrity, 'ok')
      assert.equal(parsed.title, walMarkerTitle)
      assert.equal(parsed.journal_mode.toLowerCase(), 'delete')
      return `snapshot=${path.basename(backupPath)}, integrity=ok, journal_mode=${parsed.journal_mode}`
    })

    // ------------------------------------------------------------------
    // M4A-02: 数据库 Schema 迁移前自动留底验证
    // ------------------------------------------------------------------
    await runCheck('M4A-02', '数据库 Schema 迁移前自动留底（v0 -> v1）', async () => {
      const migDbPath = path.join(migrationDir, 'paperpilot.db')
      const migBackupsDir = path.join(migrationDir, 'backups')
      const outJson = runPython(`
import json, sqlite3
from pathlib import Path
from backend.database import DatabaseManager, CURRENT_SCHEMA_VERSION, verify_sqlite_integrity

db_path = Path(${JSON.stringify(migDbPath)})
backups_dir = Path(${JSON.stringify(migBackupsDir)})

# 1. 初始化并写入测试记录，然后回退 schema_version 至 0 模拟旧版本库
mgr1 = DatabaseManager(db_path, backups_dir=backups_dir)
mgr1.init_schema()
with mgr1.immediate_session() as s:
    from backend.models import Project
    s.add(Project(project_id="proj_mig_test", title="迁移前留底验证", csl_style="gb7714-2025", project_revision=1, created_at=1.0, updated_at=1.0))
mgr1.dispose()

conn = sqlite3.connect(str(db_path))
conn.execute("UPDATE schema_meta SET schema_version = 0 WHERE id = 1;")
conn.commit()
conn.close()

# 2. 重新 init_schema 触发自动迁移前备份
mgr2 = DatabaseManager(db_path, backups_dir=backups_dir)
mgr2.init_schema()
mgr2.dispose()

# 3. 校验备份文件与版本
bfiles = sorted(backups_dir.glob("citepeg_pre_v0_to_v*.db"))
assert len(bfiles) == 1, f"expected 1 pre-migration backup, got {len(bfiles)}"
bfile = bfiles[0]
assert verify_sqlite_integrity(bfile), "backup integrity_check failed"

bconn = sqlite3.connect(str(bfile))
old_ver = bconn.execute("SELECT schema_version FROM schema_meta WHERE id = 1;").fetchone()[0]
old_title = bconn.execute("SELECT title FROM projects WHERE project_id = 'proj_mig_test';").fetchone()[0]
bconn.close()

mconn = sqlite3.connect(str(db_path))
new_ver = mconn.execute("SELECT schema_version FROM schema_meta WHERE id = 1;").fetchone()[0]
mconn.close()

print(json.dumps({
    "backup_name": bfile.name,
    "old_ver": old_ver,
    "new_ver": new_ver,
    "current_ver": CURRENT_SCHEMA_VERSION,
    "old_title": old_title
}, ensure_ascii=False))
`)
      const parsed = JSON.parse(outJson)
      assert.equal(parsed.old_ver, 0)
      assert.equal(parsed.new_ver, parsed.current_ver)
      assert.equal(parsed.old_title, '迁移前留底验证')
      return `backup=${parsed.backup_name}, v${parsed.old_ver}->v${parsed.new_ver}`
    })

    // ------------------------------------------------------------------
    // 准备含 PDF + 双页码 Locator + BYOK 密钥的项目供 M4A-03 ~ M4A-06 使用
    // ------------------------------------------------------------------
    const pdfPath = path.join(assetsDir, 'm4a_sample.pdf')
    const pdfBuf = generateSamplePdf(pdfPath, uniquePdfKeyword)
    primaryPdfSha256 = sha256Buffer(pdfBuf)

    const importPdfForm = buildMultipartFileBody('file', 'm4a_sample.pdf', 'application/pdf', pdfBuf)
    const uploadPdfRes = await rawHttpRequest({
      port: server.port,
      method: 'POST',
      path: `/api/projects/${primaryProjectId}/references/import-pdf`,
      headers: { ...authHeaders, 'Content-Type': importPdfForm.contentType },
      body: importPdfForm.body,
    })
    assert.equal(uploadPdfRes.status, 201, `上传 PDF 失败: ${uploadPdfRes.text}`)
    primaryPrefId = uploadPdfRes.json.reference.pref_id

    // 更新项目正文，写入带双页码的证据锚点（physical_page=2, printed_page="15"）
    const projDetailBefore = (
      await rawHttpRequest({
        port: server.port,
        method: 'GET',
        path: `/api/projects/${primaryProjectId}`,
        headers: authHeaders,
      })
    ).json
    const sec0 = projDetailBefore.sections[0]
    const updatedContent = `${sec0.content}\n\n新增 M4-A 双页码证据锚点 [@ref:${primaryPrefId}#om4a001]。\n`
    const saveSecRes = await rawHttpRequest({
      port: server.port,
      method: 'PUT',
      path: `/api/projects/${primaryProjectId}/sections/${sec0.section_id}`,
      headers: authHeaders,
      body: {
        content: updatedContent,
        expected_version: sec0.version,
        locators_upsert: [
          {
            occ_id: 'om4a001',
            pref_id: primaryPrefId,
            physical_page: 2,
            printed_page: '15',
          },
        ],
      },
    })
    assert.equal(saveSecRes.status, 200, `保存章节与双页码锚点失败: ${saveSecRes.text}`)

    // 配置真实 BYOK（Windows DPAPI 加密落盘）
    const putByokRes = await rawHttpRequest({
      port: server.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: 'https://api.example-m4a.invalid/v1',
        model: 'gpt-4o-mini',
        api_key: testApiKey,
      },
    })
    assert.equal(putByokRes.status, 200, `保存 BYOK 失败: ${putByokRes.text}`)
    assert.equal(putByokRes.json.has_api_key, true)

    const byokConfigPath = path.join(dataDir, 'byok', 'provider_config.json')
    const byokDiskRaw = JSON.parse(fs.readFileSync(byokConfigPath, 'utf-8'))
    const savedEncryptedKey = byokDiskRaw.encrypted_api_key
    assert.ok(savedEncryptedKey && savedEncryptedKey.length > 16, '磁盘未生成 DPAPI 密文')
    assert.equal(
      JSON.stringify(byokDiskRaw).includes(testApiKey),
      false,
      '安全违规：byok/provider_config.json 出现了明文 API Key',
    )

    // ------------------------------------------------------------------
    // M4A-04: 项目 ZIP 导出无 API Key 泄露检查
    // ------------------------------------------------------------------
    await runCheck('M4A-04', '项目 ZIP 导出无 API Key（明文/DPAPI 密文）泄露检查', async () => {
      const expRes = await rawHttpRequest({
        port: server.port,
        method: 'POST',
        path: `/api/projects/${primaryProjectId}/export/zip`,
        headers: authHeaders,
      })
      assert.equal(expRes.status, 200, `导出项目 ZIP 失败: ${expRes.text}`)
      assert.equal(expRes.json.secret_scan_passed, true)
      assert.equal(expRes.json.pdf_count >= 1, true)

      const dlRes = await rawHttpRequest({
        port: server.port,
        method: 'GET',
        path: expRes.json.download_url,
        headers: authHeaders,
      })
      assert.equal(dlRes.status, 200, `下载 ZIP 失败: ${dlRes.status}`)
      exportedZipBuffer = dlRes.buf
      exportedZipPath = path.join(assetsDir, 'exported_project.zip')
      fs.writeFileSync(exportedZipPath, exportedZipBuffer)

      const scanOut = runPython(`
import json, zipfile
with zipfile.ZipFile(${JSON.stringify(exportedZipPath)}, 'r') as zf:
    names = zf.namelist()
    bad_files = [n for n in names if 'provider_config' in n.lower() or 'byok/' in n.lower() or n.lower().endswith('.env')]
    manifest_raw = zf.read('manifest.json').decode('utf-8')
    has_plain = ${JSON.stringify(testApiKey)} in manifest_raw
    has_cipher = ${JSON.stringify(savedEncryptedKey)} in manifest_raw
    has_key_field = '"encrypted_api_key"' in manifest_raw or '"api_key"' in manifest_raw
    print(json.dumps({
        "entry_count": len(names),
        "bad_files": bad_files,
        "has_plain": has_plain,
        "has_cipher": has_cipher,
        "has_key_field": has_key_field,
        "names": names,
    }))
`)
      const parsed = JSON.parse(scanOut)
      assert.deepEqual(parsed.bad_files, [], `ZIP 包含禁止凭据文件: ${parsed.bad_files}`)
      assert.equal(parsed.has_plain, false, 'ZIP manifest 泄露明文 API Key')
      assert.equal(parsed.has_cipher, false, 'ZIP manifest 泄露 DPAPI 密文 API Key')
      assert.equal(parsed.has_key_field, false, 'ZIP manifest 包含禁止密钥字段')
      return `entries=${parsed.entry_count}, plain=false, cipher=false, key_field=false`
    })

    // ------------------------------------------------------------------
    // M4A-05: 项目 ZIP 完整往返导入还原验证
    // ------------------------------------------------------------------
    await runCheck('M4A-05', '项目 ZIP 安全往返导入（文稿/锚点/双页码/PDF/FTS 检索）', async () => {
      const impForm = buildMultipartFileBody('file', 'exported_project.zip', 'application/zip', exportedZipBuffer)
      const impRes = await rawHttpRequest({
        port: server.port,
        method: 'POST',
        path: '/api/projects/import/zip',
        headers: { ...authHeaders, 'Content-Type': impForm.contentType },
        body: impForm.body,
      })
      assert.equal(impRes.status, 201, `导入项目 ZIP 失败: ${impRes.text}`)
      const imported = impRes.json.project
      assert.notEqual(imported.project_id, primaryProjectId, '导入应分配新 project_id 避免覆盖原项目')
      assert.equal(imported.title, walMarkerTitle)

      // 校验双页码锚点 om4a001 对应的新 locator 完整保留 physical_page=2, printed_page="15"
      const dualPageLoc = imported.locators.find((l) => l.physical_page === 2 && l.printed_page === '15')
      assert.ok(dualPageLoc, '导入后未还原 dual-page locator (physical_page=2, printed_page="15")')
      const joinedContent = imported.sections.map((s) => s.content).join('\n')
      assert.ok(
        joinedContent.includes(`[@ref:${dualPageLoc.pref_id}#${dualPageLoc.occ_id}]`),
        '正文中引用标记未正确重映射到新 pref_id/occ_id',
      )

      // 校验关联 PDF 下载字节 SHA-256 100% 一致
      const impPdfRes = await rawHttpRequest({
        port: server.port,
        method: 'GET',
        path: `/api/projects/${imported.project_id}/references/${dualPageLoc.pref_id}/pdf`,
        headers: authHeaders,
      })
      assert.equal(impPdfRes.status, 200, '导入项目关联 PDF 下载失败')
      assert.equal(sha256Buffer(impPdfRes.buf), primaryPdfSha256, '导入还原的 PDF SHA-256 不一致')

      // 校验导入后 FTS 全文检索立即可用
      const searchRes = await rawHttpRequest({
        port: server.port,
        method: 'POST',
        path: `/api/projects/${imported.project_id}/search`,
        headers: authHeaders,
        body: { query: uniquePdfKeyword, top_k: 5 },
      })
      assert.equal(searchRes.status, 200)
      assert.ok(searchRes.json.hits.length >= 1, '导入项目后 FTS 未检索到 PDF 关键词')
      return `new_project=${imported.project_id}, dual_page=(2,"15"), pdf_sha256=match, fts_hits=${searchRes.json.hits.length}`
    })

    // ------------------------------------------------------------------
    // M4A-06: Zip Slip 路径穿越 / 损坏 ZIP / 篡改 SHA-256 拦截与干净回滚
    // ------------------------------------------------------------------
    await runCheck('M4A-06', 'Zip Slip 路径穿越与损坏 ZIP 拦截及零污染回滚', async () => {
      const beforeProjects = (
        await rawHttpRequest({ port: server.port, method: 'GET', path: '/api/projects', headers: authHeaders })
      ).json.map((p) => p.project_id)
      const beforePdfFiles = snapshotDirFiles(path.join(dataDir, 'pdfs'))

      // 生成恶意/异常 ZIP 测试样本
      const badZipsJson = runPython(`
import io, json, zipfile
from pathlib import Path

out_dir = Path(${JSON.stringify(assetsDir)})

# 1. ../ 路径穿越 (Zip Slip)
p1 = out_dir / "zip_slip_dotdot.zip"
with zipfile.ZipFile(p1, "w") as zf:
    zf.writestr("../evil_escape.txt", "pwned")

# 2. Windows 绝对路径 (Zip Slip)
p2 = out_dir / "zip_slip_winabs.zip"
with zipfile.ZipFile(p2, "w") as zf:
    zf.writestr("C:/Windows/Temp/evil_abs.txt", "pwned")

# 3. POSIX 绝对路径 (Zip Slip)
p3 = out_dir / "zip_slip_posixabs.zip"
with zipfile.ZipFile(p3, "w") as zf:
    zf.writestr("/etc/evil_passwd", "pwned")

# 4. 损坏/截断的非 ZIP 数据
p4 = out_dir / "corrupted.zip"
p4.write_bytes(b"PK\\x03\\x04CORRUPTED_GARBAGE_BYTES_0000")

# 5. 合法 ZIP 但缺少 manifest.json
p5 = out_dir / "missing_manifest.zip"
with zipfile.ZipFile(p5, "w") as zf:
    zf.writestr("notes.txt", "no manifest")

# 6. 基于真实导出包篡改 PDF 内容造成 SHA-256 不一致（验证回滚）
p6 = out_dir / "tampered_pdf_sha.zip"
with zipfile.ZipFile(${JSON.stringify(exportedZipPath)}, "r") as src, zipfile.ZipFile(p6, "w") as dst:
    for info in src.infolist():
        data = src.read(info.filename)
        if info.filename.startswith("pdfs/") and info.filename.endswith(".pdf"):
            data = data + b"%TAMPERED"
        dst.writestr(info.filename, data)

print(json.dumps({
    "dotdot": str(p1),
    "winabs": str(p2),
    "posixabs": str(p3),
    "corrupted": str(p4),
    "missing_manifest": str(p5),
    "tampered_sha": str(p6),
}))
`)
      const badZips = JSON.parse(badZipsJson)
      const expectations = [
        ['dotdot', 400, 'ZIP_SLIP_DETECTED'],
        ['winabs', 400, 'ZIP_SLIP_DETECTED'],
        ['posixabs', 400, 'ZIP_SLIP_DETECTED'],
        ['corrupted', 400, 'INVALID_ZIP_FILE'],
        ['missing_manifest', 400, 'MISSING_MANIFEST'],
        ['tampered_sha', 400, 'ARCHIVE_PDF_HASH_MISMATCH'],
      ]

      for (const [key, expectedStatus, expectedCode] of expectations) {
        const buf = fs.readFileSync(badZips[key])
        const form = buildMultipartFileBody('file', `${key}.zip`, 'application/zip', buf)
        const res = await rawHttpRequest({
          port: server.port,
          method: 'POST',
          path: '/api/projects/import/zip',
          headers: { ...authHeaders, 'Content-Type': form.contentType },
          body: form.body,
        })
        assert.equal(res.status, expectedStatus, `${key} 期望 HTTP ${expectedStatus}，实际 ${res.status}: ${res.text}`)
        assert.equal(
          res.json?.detail?.code,
          expectedCode,
          `${key} 期望错误码 ${expectedCode}，实际 ${res.json?.detail?.code}`,
        )
      }

      assert.equal(fs.existsSync(path.join(workRoot, 'evil_escape.txt')), false, '发生路径穿越写入')

      const afterProjects = (
        await rawHttpRequest({ port: server.port, method: 'GET', path: '/api/projects', headers: authHeaders })
      ).json.map((p) => p.project_id)
      const afterPdfFiles = snapshotDirFiles(path.join(dataDir, 'pdfs'))
      assert.deepEqual(afterProjects, beforeProjects, '失败导入后项目表被污染')
      assert.deepEqual(afterPdfFiles, beforePdfFiles, '失败导入后 pdfs/ 目录存在残留文件')
      return 'blocked 6/6 malicious/corrupted archives, rollback clean'
    })

    // ------------------------------------------------------------------
    // M4A-03: Windows DPAPI 损坏密文 & 损坏 JSON 解密失败降级兜底
    // ------------------------------------------------------------------
    await runCheck('M4A-03', 'Windows DPAPI 损坏密文/配置文件降级兜底（不崩溃且数据可读）', async () => {
      await server.stop()
      server = null

      // 场景 A：损坏 DPAPI 密文（模拟换机 / 重装系统 / 切换账户 / 密文损坏）
      const corruptedCfg = {
        ...byokDiskRaw,
        has_encrypted_api_key: true,
        encrypted_api_key: Buffer.from('CORRUPTED_DPAPI_CIPHER_FROM_ANOTHER_MACHINE').toString('base64'),
      }
      fs.writeFileSync(byokConfigPath, JSON.stringify(corruptedCfg, null, 2), 'utf-8')

      server = await startBackendProcess(dataDir, sessionToken)
      const healthRes = await rawHttpRequest({ port: server.port, method: 'GET', path: '/api/health', headers: authHeaders })
      assert.equal(healthRes.status, 200)

      const byokRes = await rawHttpRequest({ port: server.port, method: 'GET', path: '/api/settings/byok', headers: authHeaders })
      assert.equal(byokRes.status, 200)
      assert.equal(byokRes.json.has_api_key, false)
      assert.equal(byokRes.json.api_key_decrypt_failed, true)
      assert.equal(byokRes.json.api_key_needs_reentry, true)
      assert.ok(
        String(byokRes.json.api_key_status_message || '').includes('密钥待重新填写'),
        `缺少清晰降级提示: ${byokRes.json.api_key_status_message}`,
      )

      // 校验现有项目与关联 PDF 数据可正常读取
      const projRes = await rawHttpRequest({
        port: server.port,
        method: 'GET',
        path: `/api/projects/${primaryProjectId}`,
        headers: authHeaders,
      })
      assert.equal(projRes.status, 200)
      assert.equal(projRes.json.title, walMarkerTitle)

      const pdfRes = await rawHttpRequest({
        port: server.port,
        method: 'GET',
        path: `/api/projects/${primaryProjectId}/references/${primaryPrefId}/pdf`,
        headers: authHeaders,
      })
      assert.equal(pdfRes.status, 200)
      assert.equal(sha256Buffer(pdfRes.buf), primaryPdfSha256)

      // 场景 B：配置文件本身为损坏 JSON
      await server.stop()
      server = null
      fs.writeFileSync(byokConfigPath, '{NOT_VALID_JSON!!!', 'utf-8')

      server = await startBackendProcess(dataDir, sessionToken)
      const byokRes2 = await rawHttpRequest({ port: server.port, method: 'GET', path: '/api/settings/byok', headers: authHeaders })
      assert.equal(byokRes2.status, 200)
      assert.equal(byokRes2.json.has_api_key, false)
      assert.equal(byokRes2.json.api_key_decrypt_failed, true)
      assert.equal(byokRes2.json.api_key_needs_reentry, true)

      return 'cipher_corrupt=degraded, json_corrupt=degraded, project_and_pdf=readable'
    })
  } finally {
    if (server) {
      await server.stop()
    }
    fs.rmSync(workRoot, { recursive: true, force: true })
  }

  const passed = results.filter((r) => r.status === 'PASS').length
  const failed = results.filter((r) => r.status === 'FAIL').length
  console.log(`\n=== M4-A E2E Summary: ${passed}/${results.length} PASS, ${failed} FAIL ===`)
  if (failed > 0) {
    process.exitCode = 1
  }
}

main().catch((err) => {
  console.error('verify_m4_e2e fatal error:', err)
  process.exit(1)
})
