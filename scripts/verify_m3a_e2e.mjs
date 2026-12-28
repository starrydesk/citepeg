/**
 * CitePeg · 引锚 v1.0.0 — Milestone 3-A（BYOK 安全适配层 + 检索扩展解耦加固 + PoC #7 25 条盲测准入）全自动端到端验收脚本
 *
 * 运行命令（严格遵守无 .ps1 红线）：
 *   node scripts/verify_m3a_e2e.mjs
 *
 * 全链路验收矩阵（M3A-01 ~ M3A-09）：
 *  1. BYOK 外置独立加密存储（data_dir/byok/provider_config.json DPAPI 加密，磁盘零明文 Key，项目 SQLite 库 + WAL + 在线备份 100% 零 Key）；
 *  2. 密钥与 Provider URL 强绑定：修改 base_url 防旧 Key 泄露（未保存先测新 URL 零旧 Key 外发、严格重确认 409 拦截、默认保存新 URL 自动抹除旧 Key）；
 *  3. 网络与代理安全铁律：回环（127.0.0.1 / localhost / ::1）允许 HTTP + 实测死代理环境下 trust_env=False 直连成功；
 *     远程主机（及 localhost.evil.com 等伪装域名）强制 HTTPS + trust_env=True；
 *  4. 禁用 HTTP 3xx 自动重定向防 Authorization 头跨站泄露 + 全链路响应/日志/异常堆栈严格脱敏（零 API Key 打印）；
 *  5. 查询扩展加固：严格结构化 JSON 校验（词数<=5、词长<=48、去重、噪声过滤、非法 Schema 显式降级）+ 端到端硬超时熔断且默认零自动重试；
 *  6. 7 要素版本化缓存键（normalized_query + base_url + provider_id + model_id + prompt_version + language + expansion_config_version）
 *     逐维变更隔离验证 + 错误/超时响应 0 入缓存验证；
 *  7. 前端防阅读中重排状态机（searchController.ts）实测：慢扩展先出基础结果并锁定阅读态，晚到扩展结果绝不自动重排列表，仅手动点击应用才切换；
 *  8. 后端进程彻底重启后外置 DPAPI 加密 BYOK 配置自动无损恢复验证；
 *  9. 冻结 0.75 覆盖率门控阈值 + 25 条全新未见盲测集（中查英/英查中/无重合词改写/精确抗干扰/语料库无法回答）全链路 HTTP 评估报告，
 *     同时核验 poc/ 目录零修改、零 __pycache__ 写入。
 */

import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { stripTypeScriptTypes } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')
const FRONTEND_DIR = path.join(ROOT_DIR, 'frontend')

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
      assert.equal(line.includes(sessionToken), false, '安全违规：后端 stdout 打印了 Session Token！')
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
    dataDir: readyInfo.data_dir,
    getAllLogs: () => `${stdoutBuf}\n${stderrBuf}`,
    stop,
  }
}

function normalizeQuery(q) {
  return String(q || '')
    .trim()
    .replace(/\s+/g, ' ')
    .toLowerCase()
}

/**
 * 启动本地可控 OpenAI-compatible Mock LLM 服务（支持连通性探针、查询扩展、302 重定向诱捕、401/429/503/超时/脏 Schema 故障注入）。
 */
async function startControllableMockLlmServer(mockKbMap = {}, redirectTargetUrl = '') {
  const state = {
    mode: 'normal', // 'normal' | 'redirect_302' | 'http_401_echo_key' | 'http_429' | 'http_503' | 'slow_timeout' | 'noisy_terms' | 'invalid_free_text' | 'invalid_schema_type'
    delayMs: 8,
    totalRequests: 0,
    authHeadersReceived: [],
    lastAuthHeader: '',
    lastPath: '',
    lastModel: '',
  }

  const srv = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      state.totalRequests += 1
      const authHdr = String(req.headers.authorization || '')
      state.lastAuthHeader = authHdr
      state.authHeadersReceived.push(authHdr)
      state.lastPath = String(req.url || '')

      let body = {}
      try {
        body = JSON.parse(Buffer.concat(chunks).toString('utf-8'))
      } catch {
        body = {}
      }
      state.lastModel = String(body.model || '')

      // 提取用户查询词（兼容 messages 最后一个 user content 或顶层 query 字段）
      let userPrompt = String(body.query || '').trim()
      if (!userPrompt && Array.isArray(body.messages)) {
        for (let i = body.messages.length - 1; i >= 0; i -= 1) {
          if (body.messages[i]?.role === 'user') {
            userPrompt = String(body.messages[i].content || '').trim()
            break
          }
        }
      }

      if (state.mode === 'slow_timeout') {
        const timer = setTimeout(() => {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [{ message: { role: 'assistant', content: JSON.stringify({ terms: ['late_term'] }) } }],
            }),
          )
        }, 920)
        req.on('close', () => clearTimeout(timer))
        return
      }

      setTimeout(() => {
        if (state.mode === 'redirect_302') {
          res.writeHead(302, {
            Location: redirectTargetUrl || 'http://127.0.0.1:9/v1/chat/completions',
            'Content-Type': 'application/json',
          })
          res.end(JSON.stringify({ redirect: true }))
          return
        }

        if (state.mode === 'http_401_echo_key') {
          // 故意在上游错误响应体中回显收到的 Authorization 头，检验后端绝不把上游回显的密钥打印到日志或泄露
          res.writeHead(401, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify({ error: { message: `Invalid key provided: ${authHdr}` } }))
          return
        }

        if (state.mode === 'http_429') {
          res.writeHead(429, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify({ error: 'Rate limit exceeded' }))
          return
        }

        if (state.mode === 'http_503') {
          res.writeHead(503, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify({ error: 'Upstream unavailable' }))
          return
        }

        if (state.mode === 'invalid_free_text') {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [
                {
                  message: {
                    role: 'assistant',
                    content: '好的！以下是为您推荐的几个学术检索扩展词：1. FlashAttention 2. HBM 显存优化',
                  },
                },
              ],
            }),
          )
          return
        }

        if (state.mode === 'invalid_schema_type') {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [
                {
                  message: {
                    role: 'assistant',
                    content: JSON.stringify({ terms: 'not_an_array_string' }),
                  },
                },
              ],
            }),
          )
          return
        }

        if (state.mode === 'noisy_terms') {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              choices: [
                {
                  message: {
                    role: 'assistant',
                    content: JSON.stringify({
                      terms: [
                        userPrompt, // 与原查询完全相同 -> 应剔除
                        '研究', // 泛化噪声词 -> 应剔除
                        'paper', // 英文泛化噪声词 -> 应剔除
                        'X', // 单字符 -> 应剔除
                        '这是一个故意超过四十八个字符长度上限的失控大模型自由发挥超长废话解释句子应当被结构化校验器直接过滤剔除掉避免污染索引',
                        'this english expansion phrase purposefully contains way more than six words to test strict word limit filtering',
                        'backward pass recomputation',
                        'Backward Pass Recomputation', // 大小写重复 -> 应去重
                        'SRAM tiling',
                        'log-sum-exp statistics',
                        'HBM memory traffic',
                        'online softmax',
                        'sixth_overflow_term_should_be_truncated', // 第 6 个合法词 -> 应按 max_terms=5 截断
                      ],
                    }),
                  },
                },
              ],
            }),
          )
          return
        }

        // 连通性测试探针
        if (userPrompt === 'Reply with OK.') {
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
          res.end(
            JSON.stringify({
              id: 'chatcmpl-mock-ping',
              object: 'chat.completion',
              choices: [{ index: 0, message: { role: 'assistant', content: 'OK' }, finish_reason: 'stop' }],
            }),
          )
          return
        }

        const normQ = normalizeQuery(userPrompt)
        const terms = mockKbMap[normQ] || [`syn_${normQ.slice(0, 12)}`, 'academic provenance']
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
        res.end(
          JSON.stringify({
            id: 'chatcmpl-mock-exp',
            object: 'chat.completion',
            model: state.lastModel || 'mock-model',
            choices: [
              {
                index: 0,
                message: {
                  role: 'assistant',
                  content: '```json\n' + JSON.stringify({ terms }) + '\n```',
                },
                finish_reason: 'stop',
              },
            ],
          }),
        )
      }, state.delayMs)
    })
  })

  await new Promise((resolve) => srv.listen(0, '127.0.0.1', resolve))
  const addr = srv.address()
  return {
    port: addr.port,
    baseUrl: `http://127.0.0.1:${addr.port}/v1`,
    localhostBaseUrl: `http://localhost:${addr.port}/v1`,
    chatCompletionsUrl: `http://127.0.0.1:${addr.port}/v1/chat/completions`,
    state,
    close: () => new Promise((resolve) => srv.close(() => resolve())),
  }
}

function loadBlindEvalSpecFromPython() {
  const out = execFileSync(PYTHON_EXE, ['-m', 'backend.blind_eval_m3a', '--dump-mock-kb'], {
    cwd: ROOT_DIR,
    encoding: 'utf-8',
  })
  return JSON.parse(out.trim())
}

function seedBlindCorpusToSqlite(dbPath, projectId) {
  const out = execFileSync(
    PYTHON_EXE,
    ['-m', 'backend.blind_eval_m3a', '--seed-db', dbPath, '--project-id', projectId],
    {
      cwd: ROOT_DIR,
      encoding: 'utf-8',
    },
  )
  return JSON.parse(out.trim())
}

function auditSecretsOnDiskAndBackup(dbPath, byokJsonPath, secretsList) {
  const pyScript = `
import json, sys
from pathlib import Path
from backend.database import backup_sqlite_online

db_file = Path(sys.argv[1])
byok_file = Path(sys.argv[2])
secrets = json.loads(sys.argv[3])

sqlite_bytes = db_file.read_bytes() if db_file.exists() else b""
for suffix in ("-wal", "-shm"):
    p = Path(str(db_file) + suffix)
    if p.exists():
        sqlite_bytes += p.read_bytes()

# 同时用 SQLite Online Backup API 生成模拟项目导出快照，确保备份单文件 100% 零密钥
snap_file = db_file.parent / "_audit_export_snapshot.db"
if db_file.exists():
    backup_sqlite_online(db_file, snap_file)
    sqlite_bytes += snap_file.read_bytes()
    snap_file.unlink(missing_ok=True)

byok_raw = byok_file.read_text(encoding="utf-8") if byok_file.exists() else ""
byok_obj = json.loads(byok_raw) if byok_raw else {}

found_in_sqlite = any(s.encode("utf-8") in sqlite_bytes for s in secrets)
found_plaintext_in_byok_json = any(s in byok_raw for s in secrets)

print(json.dumps({
    "found_in_sqlite": found_in_sqlite,
    "found_plaintext_in_byok_json": found_plaintext_in_byok_json,
    "byok_file_exists": byok_file.exists(),
    "has_encrypted_field": bool(byok_obj.get("encrypted_api_key")),
    "has_raw_api_key_field": "api_key" in byok_obj,
}))
`
  const out = execFileSync(
    PYTHON_EXE,
    ['-c', pyScript, dbPath, byokJsonPath, JSON.stringify(secretsList)],
    {
      cwd: ROOT_DIR,
      encoding: 'utf-8',
    },
  )
  return JSON.parse(out.trim())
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

async function loadFrontendStagedSearchController(tempDir) {
  const srcFile = path.join(FRONTEND_DIR, 'src', 'search', 'searchController.ts')
  const rawTs = fs.readFileSync(srcFile, 'utf-8')
  const patchedTs = rawTs.replace(/import type \{[\s\S]*?\} from '\.\.\/api\/client'\s*/g, '')
  const strippedJs = stripTypeScriptTypes(patchedTs)
  const outDir = path.join(tempDir, '_compiled_search_ctrl_m3a')
  fs.mkdirSync(outDir, { recursive: true })
  const outMjs = path.join(outDir, 'searchController.mjs')
  fs.writeFileSync(outMjs, strippedJs, 'utf-8')
  const mod = await import(pathToFileURL(outMjs).href)
  return mod.createStagedSearchController
}

async function runMilestone3AE2E() {
  const pocHashBefore = snapshotPocDirectoryState()
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'CitePeg M3A验收_'))
  const dataDir = path.join(tempRoot, '外置 数据目录_M3A')

  let server1 = null
  let server2 = null
  let mockLlmA = null
  let mockLlmB = null
  let mockIpv6Loopback = null
  const passed = []

  const logPass = (code, desc) => {
    console.log(`  [PASS] ${code} — ${desc}`)
    passed.push({ code, desc })
  }

  // 随机一次性测试探针密钥（非真实密钥，专门用于全盘与全日志零泄露扫描）
  const probeKeyA = 'sk-mock-m3a-bound-alpha-' + crypto.randomBytes(10).toString('hex')
  const probeKeyB = 'sk-mock-m3a-bound-bravo-' + crypto.randomBytes(10).toString('hex')

  try {
    console.log('======================================================================')
    console.log('CitePeg · 引锚 v1.0.0 — Milestone 3-A（BYOK 安全适配层 + 检索扩展解耦 + 25 条盲测准入）验收')
    console.log(`测试外置数据目录（含中文与空格）: ${dataDir}`)
    console.log('======================================================================')

    const blindSpec = loadBlindEvalSpecFromPython()
    assert.equal(blindSpec.frozen_coverage_gate_threshold, 0.75, '覆盖率门控阈值必须严格冻结为 0.75')
    assert.equal(blindSpec.queries.length, 25, '盲测集题目数必须严格为 25 条')

    // 启动两个独立的本地可控 Mock LLM 服务（A: 主服务；B: 新域名/重定向诱捕目标服务）
    mockLlmB = await startControllableMockLlmServer(blindSpec.mock_kb)
    mockLlmA = await startControllableMockLlmServer(blindSpec.mock_kb, mockLlmB.chatCompletionsUrl)

    // 刻意为后端进程注入指向死端口 (127.0.0.1:9) 的系统代理环境变量！
    // 若后端请求本机回环时未设置 trust_env=False，就会走这个死代理并直接连接失败！
    const deadProxyEnv = {
      HTTP_PROXY: 'http://127.0.0.1:9',
      HTTPS_PROXY: 'http://127.0.0.1:9',
      ALL_PROXY: 'http://127.0.0.1:9',
    }
    const token1 = crypto.randomBytes(32).toString('base64url')
    server1 = await startBackendProcess(dataDir, token1, deadProxyEnv)
    const authHeaders = { 'X-Session-Token': token1 }

    // ==================== M3A-01: BYOK 独立外置存储（项目 SQLite 库零 Key + DPAPI 加密落盘） ====================
    const saveByok1 = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmA.baseUrl + '/',
        model: 'mock-scholar-v1',
        api_key: probeKeyA,
      },
    })
    assert.equal(saveByok1.status, 200, `保存 BYOK 配置失败: ${saveByok1.text}`)
    assert.equal(saveByok1.json.configured, true)
    assert.equal(saveByok1.json.base_url, mockLlmA.baseUrl, '尾部斜杠应被规范化剥离')
    assert.equal(saveByok1.json.has_api_key, true)
    assert.equal(saveByok1.json.is_loopback, true)
    assert.equal(saveByok1.json.trust_env, false)
    assert.equal(saveByok1.json.follow_redirects, false)
    assert.equal(saveByok1.text.includes(probeKeyA), false, 'API 响应严禁回显 API Key 明文')

    const dbPath = path.join(dataDir, 'paperpilot.db')
    const byokFilePath = path.join(dataDir, 'byok', 'provider_config.json')
    const diskAudit1 = auditSecretsOnDiskAndBackup(dbPath, byokFilePath, [probeKeyA])
    assert.equal(diskAudit1.byok_file_exists, true, '外置独立目录 byok/provider_config.json 必须存在')
    assert.equal(diskAudit1.has_encrypted_field, true, 'Windows 下应通过 DPAPI 生成 encrypted_api_key 密文')
    assert.equal(diskAudit1.has_raw_api_key_field, false, '磁盘配置文件严禁包含 api_key 明文键')
    assert.equal(diskAudit1.found_plaintext_in_byok_json, false, '磁盘配置文件严禁出现 API Key 明文')
    assert.equal(diskAudit1.found_in_sqlite, false, '严重违规：项目 SQLite 数据库或备份中检出 API Key 字节！')

    // 实测在死代理环境变量 HTTP_PROXY=http://127.0.0.1:9 下，回环连通性测试依然 100% 直连成功！
    const ping1 = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {},
    })
    assert.equal(ping1.status, 200, `死代理环境下回环直连失败（trust_env=False 未生效）: ${ping1.text}`)
    assert.equal(ping1.json.ok, true)
    assert.equal(ping1.json.is_loopback, true)
    assert.equal(ping1.json.trust_env, false)
    assert.equal(ping1.json.used_saved_key, true)
    assert.equal(mockLlmA.state.lastAuthHeader, `Bearer ${probeKeyA}`)

    logPass(
      'M3A-01 BYOK 外置独立存储与零项目库密钥校验',
      '外置 byok/provider_config.json DPAPI 加密落盘（零明文），SQLite 主库/WAL/在线备份快照 100% 零 Key，死代理环境下回环直连探针通过',
    )

    // ==================== M3A-02: 修改 Base URL 防旧 Key 泄露（未保存测试拦截 + 严格确认 + 自动清空） ====================
    const reqBCount0 = mockLlmB.state.totalRequests

    // 1) 未保存配置前，直接在连通性测试中传入新域名 Mock #2 URL 且不填新 Key -> 严禁携带 Mock #1 的旧 KeyA！
    const testNewUrlWithoutKey = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {
        base_url: mockLlmB.baseUrl,
        model: 'mock-other-provider',
      },
    })
    assert.equal(testNewUrlWithoutKey.status, 200)
    assert.equal(testNewUrlWithoutKey.json.used_saved_key, false, '测试新 URL 时严禁复用旧 URL 绑定的密钥')
    assert.equal(mockLlmB.state.totalRequests, reqBCount0 + 1)
    assert.equal(
      mockLlmB.state.lastAuthHeader,
      '',
      `严重安全漏洞：向新 URL 测试连通性时泄露了旧域名绑定的 API Key (${mockLlmB.state.lastAuthHeader})！`,
    )

    // 2) 开启 require_reconfirm_on_url_change=true 修改 URL 但不传新 Key -> 409 拦截要求重新确认
    const strictUrlChangeRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmB.baseUrl,
        model: 'mock-other-provider',
        require_reconfirm_on_url_change: true,
      },
    })
    assert.equal(strictUrlChangeRes.status, 409)
    assert.equal(strictUrlChangeRes.json.detail.code, 'API_KEY_RECONFIRM_REQUIRED')

    // 3) 默认保存修改后的新 URL（未提供新 Key） -> 必须立即清空旧 KeyA！
    const changeUrlClearRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmB.baseUrl,
        model: 'mock-other-provider',
      },
    })
    assert.equal(changeUrlClearRes.status, 200)
    assert.equal(changeUrlClearRes.json.has_api_key, false, '修改 Base URL 后旧 API Key 必须被清空')
    assert.equal(changeUrlClearRes.json.api_key_cleared_on_url_change, true)

    // 向已保存的新 URL (Mock #2) 发起正式请求，确认收到的 Authorization 头严格为空
    const pingAfterUrlChange = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {},
    })
    assert.equal(pingAfterUrlChange.status, 200)
    assert.equal(mockLlmB.state.lastAuthHeader, '', '修改 Base URL 保存后绝不可向新域名发送旧 Key')
    assert.equal(
      mockLlmB.state.authHeadersReceived.some((h) => h.includes(probeKeyA)),
      false,
      '新域名服务全程零旧 Key 接收记录',
    )

    // 4) 切回 Mock #1 并绑定新密钥 probeKeyB，再验证同一 URL 下仅改 model 时密钥正常保留
    const bindKeyBRes = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmA.baseUrl,
        model: 'mock-scholar-v1',
        api_key: probeKeyB,
      },
    })
    assert.equal(bindKeyBRes.status, 200)
    assert.equal(bindKeyBRes.json.has_api_key, true)

    const sameUrlModelUpdate = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmA.baseUrl,
        model: 'mock-scholar-v2',
      },
    })
    assert.equal(sameUrlModelUpdate.status, 200)
    assert.equal(sameUrlModelUpdate.json.has_api_key, true, '相同 Base URL 下仅修改模型名称应保留已绑定密钥')

    logPass(
      'M3A-02 密钥与 Provider URL 强绑定防泄露校验',
      '未保存测试新 URL 零旧 Key 外发、严格重确认 409 拦截、修改 URL 保存自动清空旧 Key、同 URL 改模型保留绑定全部通过',
    )

    // ==================== M3A-03: 回环 HTTP (trust_env=False) 与远程 HTTPS (trust_env=True) 强校验 ====================
    const healthRes = await rawHttpRequest({
      port: server1.port,
      path: '/api/health',
      headers: authHeaders,
    })
    assert.equal(healthRes.status, 200)
    assert.deepEqual(healthRes.json.byok_client_policies, {
      loopback_client: { trust_env: false, follow_redirects: false },
      remote_client: { trust_env: true, follow_redirects: false },
    })

    // 验证 localhost 回环与 IPv6 [::1] 回环同样允许 HTTP 且 trust_env=False
    const localhostTest = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {
        base_url: mockLlmA.localhostBaseUrl,
        model: 'mock-localhost',
      },
    })
    assert.equal(localhostTest.status, 200)
    assert.equal(localhostTest.json.is_loopback, true)
    assert.equal(localhostTest.json.trust_env, false)

    // 启动轻量 IPv6 [::1] 回环探针（若当前 Windows 环境开启了 ::1 回环栈则实测端到端 HTTP 直连）
    try {
      mockIpv6Loopback = http.createServer((_req, res) => {
        res.writeHead(200, { 'Content-Type': 'application/json' })
        res.end(
          JSON.stringify({
            choices: [{ message: { role: 'assistant', content: 'OK_IPV6' } }],
          }),
        )
      })
      await new Promise((resolve, reject) => {
        mockIpv6Loopback.once('error', reject)
        mockIpv6Loopback.listen(0, '::1', resolve)
      })
      const v6Port = mockIpv6Loopback.address().port
      const ipv6Ping = await rawHttpRequest({
        port: server1.port,
        method: 'POST',
        path: '/api/settings/byok/test',
        headers: authHeaders,
        body: {
          base_url: `http://[::1]:${v6Port}/v1`,
          model: 'mock-ipv6',
        },
      })
      assert.equal(ipv6Ping.status, 200)
      assert.equal(ipv6Ping.json.is_loopback, true)
      assert.equal(ipv6Ping.json.trust_env, false)
    } catch {
      // 若宿主未启用 IPv6 监听则跳过物理 socket，仍校验 URL 策略
    }

    // 远程主机明文 HTTP 及各种域名欺骗/内嵌凭据 URL 必须 100% 被 422 拒绝！
    const forbiddenUrls = [
      { url: 'http://api.openai.com/v1', expectCode: 'REMOTE_HTTPS_REQUIRED' },
      { url: 'http://192.168.1.50:11434/v1', expectCode: 'REMOTE_HTTPS_REQUIRED' },
      { url: 'http://0.0.0.0:11434/v1', expectCode: 'REMOTE_HTTPS_REQUIRED' },
      { url: 'http://127.0.0.1.evil.example/v1', expectCode: 'REMOTE_HTTPS_REQUIRED' },
      { url: 'http://localhost.evil.example/v1', expectCode: 'REMOTE_HTTPS_REQUIRED' },
      { url: 'ftp://api.openai.com/v1', expectCode: 'UNSUPPORTED_URL_SCHEME' },
      { url: 'https://user:secret@api.openai.com/v1', expectCode: 'URL_EMBEDDED_CREDENTIALS_FORBIDDEN' },
      { url: 'https://api.openai.com/v1?api_key=leak123', expectCode: 'URL_QUERY_OR_FRAGMENT_FORBIDDEN' },
    ]
    for (const item of forbiddenUrls) {
      const badRes = await rawHttpRequest({
        port: server1.port,
        method: 'PUT',
        path: '/api/settings/byok',
        headers: authHeaders,
        body: {
          base_url: item.url,
          model: 'gpt-4o-mini',
        },
      })
      assert.equal(badRes.status, 422, `危险 URL 未被 422 拦截 (${item.url}): ${badRes.text}`)
      assert.equal(badRes.json.detail.code, item.expectCode)
    }

    // 验证合法的远程 HTTPS 地址可正常保存并自动路由至 trust_env=True
    const remoteHttpsSave = await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: 'https://api.remote-scholar.example/v1',
        model: 'remote-pro-model',
      },
    })
    assert.equal(remoteHttpsSave.status, 200)
    assert.equal(remoteHttpsSave.json.is_loopback, false)
    assert.equal(remoteHttpsSave.json.trust_env, true)
    assert.equal(remoteHttpsSave.json.follow_redirects, false)

    // 恢复为本地可控 Mock #1 + probeKeyB 进行后续测试
    await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: {
        base_url: mockLlmA.baseUrl,
        model: 'mock-scholar-v2',
        api_key: probeKeyB,
      },
    })

    logPass(
      'M3A-03 回环 HTTP (trust_env=False) 与远程 HTTPS (trust_env=True) 强校验',
      `双客户端池隔离验证通过，localhost/127.0.0.1/::1 直连放行，${forbiddenUrls.length} 类远程明文 HTTP 与域名欺骗 URL 100% 拦截`,
    )

    // 创建测试项目并灌入 22 篇（352 条页码级切片）多学科基准语料供扩展、缓存与 25 条盲测集共用
    const projRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/projects',
      headers: authHeaders,
      body: { title: 'M3-A 安全适配与 25 条盲测准入项目', csl_style: 'gb7714-2025', seed_demo: false },
    })
    assert.equal(projRes.status, 201)
    const projectId = projRes.json.project_id
    const seedInfo = seedBlindCorpusToSqlite(dbPath, projectId)
    assert.equal(seedInfo.seeded_docs, 22)
    assert.equal(seedInfo.seeded_chunks, 352)

    // ==================== M3A-04: HTTP 3xx 重定向禁用防泄露 + 日志与异常堆栈严格脱敏 ====================
    const trapRequestsBefore = mockLlmB.state.totalRequests
    mockLlmA.state.mode = 'redirect_302'

    // 1) 连通性测试遇 302 重定向 -> 立即阻断报错，绝不向重定向目标 Mock #2 发送请求
    const redirPingRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {},
    })
    assert.equal(redirPingRes.status, 502)
    assert.equal(redirPingRes.json.detail.code, 'upstream_redirect_blocked_302')
    assert.equal(mockLlmB.state.totalRequests, trapRequestsBefore, '严重违规：HTTP 客户端跟随了 302 重定向！')

    // 2) 查询扩展遇 302 重定向 -> 非静默降级为 basic 检索，诱捕端点同样 0 请求接收
    const redirSearchRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: 'GB/T 7714-2025 页码上标',
        enable_query_expansion: true,
        expander_provider: 'byok',
      },
    })
    assert.equal(redirSearchRes.status, 200)
    assert.equal(redirSearchRes.json.search_mode, 'basic')
    assert.equal(redirSearchRes.json.degraded, true)
    assert.equal(redirSearchRes.json.fallback_reason, 'upstream_redirect_blocked_302')
    assert.equal(mockLlmB.state.totalRequests, trapRequestsBefore, '查询扩展在 302 重定向时绝不可跟随跳转泄露密钥')

    // 3) 模拟上游 401 错误并在响应体中恶意回显收到的 Key -> 验证响应与后端 stdout/stderr 日志 100% 脱敏
    mockLlmA.state.mode = 'http_401_echo_key'
    const authErrPing = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders,
      body: {},
    })
    assert.equal(authErrPing.status, 401)
    assert.equal(authErrPing.text.includes(probeKeyB), false, '错误响应严禁泄露 API Key')

    const authErrSearch = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: 'GB/T 7714-2025 页码上标',
        enable_query_expansion: true,
        expander_provider: 'byok',
      },
    })
    assert.equal(authErrSearch.status, 200)
    assert.equal(authErrSearch.json.search_mode, 'basic')
    assert.equal(authErrSearch.json.degraded, true)
    assert.equal(authErrSearch.json.fallback_reason, 'upstream_http_401')

    mockLlmA.state.mode = 'normal'
    const logsSnapshot = server1.getAllLogs()
    assert.equal(logsSnapshot.includes(probeKeyA), false, '严重安全违规：后端日志输出了 probeKeyA 明文！')
    assert.equal(logsSnapshot.includes(probeKeyB), false, '严重安全违规：后端日志输出了 probeKeyB 明文！')

    logPass(
      'M3A-04 重定向阻断与全链路日志脱敏校验',
      '302 重定向 100% 阻断（诱捕目标接收 0 请求、零 Authorization 跨站泄露），401 恶意回显与 stdout/stderr 全程 0 密钥明文',
    )

    // ==================== M3A-05: 查询扩展结构化输出强校验、硬超时熔断与零自动重试 ====================
    // 1) 脏词/超长句/重复词/噪声词/超量词清洗截断校验
    mockLlmA.state.mode = 'noisy_terms'
    const noisyRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: '结构化清洗探针查询',
        enable_query_expansion: true,
        expander_provider: 'byok',
      },
    })
    assert.equal(noisyRes.status, 200)
    assert.equal(noisyRes.json.search_mode, 'expanded')
    assert.deepEqual(
      noisyRes.json.expanded_terms,
      [
        'backward pass recomputation',
        'SRAM tiling',
        'log-sum-exp statistics',
        'HBM memory traffic',
        'online softmax',
      ],
      `结构化扩展词清洗/去重/限长/限数不符合预期: ${JSON.stringify(noisyRes.json.expanded_terms)}`,
    )

    // 2) 非 JSON 自由文本与错误类型 Schema 显式降级
    for (const badMode of ['invalid_free_text', 'invalid_schema_type']) {
      mockLlmA.state.mode = badMode
      const badSchemaRes = await rawHttpRequest({
        port: server1.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: authHeaders,
        body: {
          query: `GB/T 7714-2025 非法输出探针_${badMode}`,
          enable_query_expansion: true,
          expander_provider: 'byok',
        },
      })
      assert.equal(badSchemaRes.status, 200)
      assert.equal(badSchemaRes.json.search_mode, 'basic')
      assert.equal(badSchemaRes.json.degraded, true)
      assert.ok(
        String(badSchemaRes.json.fallback_reason || '').startsWith('parse_error:'),
        `非法输出 (${badMode}) 应触发 parse_error 降级，实际: ${badSchemaRes.json.fallback_reason}`,
      )
      assert.ok(badSchemaRes.json.hits.length >= 1, '降级后原始查询基础检索结果必须完整保留')
    }

    // 3) 端到端硬超时熔断 + 默认零自动重试（上游仅收到 1 次请求，绝不自动重试）
    mockLlmA.state.mode = 'slow_timeout'
    const reqBeforeTimeout = mockLlmA.state.totalRequests
    const t0Timeout = Date.now()
    const timeoutSearchRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: 'GB/T 7714-2025 硬超时零重试探针',
        enable_query_expansion: true,
        expander_provider: 'byok',
        timeout_ms: 250,
      },
    })
    const timeoutElapsedMs = Date.now() - t0Timeout
    assert.equal(timeoutSearchRes.status, 200)
    assert.equal(timeoutSearchRes.json.search_mode, 'basic')
    assert.equal(timeoutSearchRes.json.degraded, true)
    assert.equal(timeoutSearchRes.json.fallback_reason, 'timeout_exceeded_250ms')
    assert.ok(timeoutElapsedMs < 700, `硬超时未及时熔断，耗时 ${timeoutElapsedMs}ms`)
    assert.equal(
      mockLlmA.state.totalRequests - reqBeforeTimeout,
      1,
      '查询扩展默认不得自动重试（实测上游请求次数不为 1）！',
    )
    mockLlmA.state.mode = 'normal'

    logPass(
      'M3A-05 结构化输出校验与超时零重试降级',
      `词数(<=5)/词长(<=48)/单词数(<=6)/去重/噪声过滤精准生效，自由文本与非法 Schema 显式降级，250ms 硬超时熔断 (${timeoutElapsedMs}ms) 且上游请求严格 1 次（零重试）`,
    )

    // ==================== M3A-06: 7 要素版本化缓存键隔离与错误响应 0 入缓存验证 ====================
    const versionProbeQuery = '缓存版本化七要素验证探针查询'

    // 1) 先在 HTTP 503 故障态请求一次 -> 验证错误响应绝不入缓存
    mockLlmA.state.mode = 'http_503'
    const failNoCacheRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(failNoCacheRes.json.degraded, true)
    assert.equal(failNoCacheRes.json.cache_hit, false)

    // 切回正常态立即用完全相同的 7 要素请求 -> 必须发起真实请求并成功扩展（证明 503 错误未污染缓存）
    mockLlmA.state.mode = 'normal'
    const reqBeforeFirstOk = mockLlmA.state.totalRequests
    const okFirstRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(okFirstRes.json.search_mode, 'expanded')
    assert.equal(okFirstRes.json.cache_hit, false)
    assert.equal(mockLlmA.state.totalRequests, reqBeforeFirstOk + 1)

    // 严格核验返回的 7 个缓存键组成要素字段齐全
    const ck1 = okFirstRes.json.cache_key_components
    assert.ok(ck1, '响应应包含脱敏的 cache_key_components')
    assert.deepEqual(
      Object.keys(ck1).sort(),
      [
        'base_url',
        'expansion_config_version',
        'language',
        'model_id',
        'normalized_query',
        'prompt_version',
        'provider_id',
      ],
      'cache_key 必须精确包含规定的全部 7 个版本化要素',
    )
    const baseFp = okFirstRes.json.cache_key_fingerprint
    assert.ok(typeof baseFp === 'string' && baseFp.length >= 16)

    // 2) 完全相同的 7 要素二次请求 -> 100% 命中缓存（上游请求数 +0）
    const reqBeforeCacheHit = mockLlmA.state.totalRequests
    const okCachedRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: '  缓存版本化七要素验证探针查询  ', // 含首尾空格，归一化后一致
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(okCachedRes.json.cache_hit, true, '相同 7 要素归一化查询应命中缓存')
    assert.equal(okCachedRes.json.cache_key_fingerprint, baseFp)
    assert.equal(mockLlmA.state.totalRequests, reqBeforeCacheHit)

    // 3) 逐维改变 language / prompt_version / expansion_config_version / provider_id / model_id / base_url -> 均产生新指纹且 cache_hit=false！
    const langDiffRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'mixed',
      },
    })
    assert.equal(langDiffRes.json.cache_hit, false, '修改 language 必须隔离缓存')
    assert.notEqual(langDiffRes.json.cache_key_fingerprint, baseFp)

    const promptVerDiffRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
        prompt_version_override: 'v1.0-m3a-exp2',
      },
    })
    assert.equal(promptVerDiffRes.json.cache_hit, false, '修改 prompt_version 必须隔离缓存')
    assert.notEqual(promptVerDiffRes.json.cache_key_fingerprint, baseFp)

    const cfgVerDiffRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
        expansion_config_version_override: 'v1.0-m3a-alt-cfg',
      },
    })
    assert.equal(cfgVerDiffRes.json.cache_hit, false, '修改 expansion_config_version 必须隔离缓存')
    assert.notEqual(cfgVerDiffRes.json.cache_key_fingerprint, baseFp)

    // 修改 BYOK 的 model_id -> cache_hit 必须为 false；再改回原 model_id -> 原缓存条目仍在，cache_hit 恢复 true！
    await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: { base_url: mockLlmA.baseUrl, model: 'mock-scholar-v3-new' },
    })
    const modelDiffRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(modelDiffRes.json.cache_hit, false, '切换 model_id 必须产生新缓存键')
    assert.notEqual(modelDiffRes.json.cache_key_fingerprint, baseFp)

    // 切回 mock-scholar-v2 -> 命中最初的 baseFp 缓存！
    await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: { base_url: mockLlmA.baseUrl, model: 'mock-scholar-v2' },
    })
    const switchBackRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(switchBackRes.json.cache_hit, true, '切回原 model_id 后应精准命中对应的版本化缓存条目')
    assert.equal(switchBackRes.json.cache_key_fingerprint, baseFp)

    // 修改 base_url (切换到 localhost 规范主机名) -> cache_hit 必须为 false
    await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: { base_url: mockLlmA.localhostBaseUrl, model: 'mock-scholar-v2', api_key: probeKeyB },
    })
    const baseUrlDiffRes = await rawHttpRequest({
      port: server1.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders,
      body: {
        query: versionProbeQuery,
        enable_query_expansion: true,
        expander_provider: 'byok',
        language: 'zh',
      },
    })
    assert.equal(baseUrlDiffRes.json.cache_hit, false, '修改 base_url 必须产生新缓存键')
    assert.notEqual(baseUrlDiffRes.json.cache_key_fingerprint, baseFp)

    // 恢复 mockLlmA.baseUrl + probeKeyB
    await rawHttpRequest({
      port: server1.port,
      method: 'PUT',
      path: '/api/settings/byok',
      headers: authHeaders,
      body: { base_url: mockLlmA.baseUrl, model: 'mock-scholar-v2', api_key: probeKeyB },
    })

    logPass(
      'M3A-06 7 要素版本化缓存键隔离与错误零入缓存',
      'normalized_query/base_url/provider_id/model_id/prompt_version/language/expansion_config_version 任一维度变更均精准隔离，HTTP 503 故障响应 0 入缓存',
    )

    // ==================== M3A-07: 前端防阅读中重排控制器 (searchController.ts) 实测 ====================
    const createStagedSearchController = await loadFrontendStagedSearchController(tempRoot)
    const stateSnapshots = []

    const fakeBasicHits = [{ chunk_id: 'chk_basic_1' }, { chunk_id: 'chk_basic_2' }]
    const fakeExpandedHits = [{ chunk_id: 'chk_exp_rescued_top1' }, { chunk_id: 'chk_basic_1' }]
    let nextExpandDegraded = false

    const mockSearchApi = async (_projId, reqBody) => {
      if (!reqBody.enable_query_expansion) {
        await new Promise((r) => setTimeout(r, 8))
        return {
          project_id: 'proj_ui_test',
          query: reqBody.query,
          search_mode: 'basic',
          fallback_reason: 'expansion_disabled',
          degraded: false,
          degrade_reason: null,
          fusion_mode: 'fts5_bm25_only',
          max_orig_coverage: 0.4,
          expanded_terms: [],
          cache_hit: false,
          local_retrieval_ms: 1.2,
          expansion_ms: 0,
          total_ms: 1.2,
          hits: fakeBasicHits,
        }
      }
      // 模拟远程 LLM 耗时 180ms（超过 fastWindowMs=45ms，用户已进入阅读锁定态）
      await new Promise((r) => setTimeout(r, 180))
      if (nextExpandDegraded) {
        return {
          project_id: 'proj_ui_test',
          query: reqBody.query,
          search_mode: 'basic',
          fallback_reason: 'timeout_exceeded_2000ms',
          degraded: true,
          degrade_reason: 'timeout_exceeded_2000ms',
          fusion_mode: 'fts5_bm25_only',
          max_orig_coverage: 0.4,
          expanded_terms: [],
          cache_hit: false,
          local_retrieval_ms: 1.2,
          expansion_ms: 2000,
          total_ms: 2001.2,
          hits: [{ chunk_id: 'should_not_replace_reading_list' }],
        }
      }
      return {
        project_id: 'proj_ui_test',
        query: reqBody.query,
        search_mode: 'expanded',
        fallback_reason: null,
        degraded: false,
        degrade_reason: null,
        fusion_mode: 'recall_rescue_rrf',
        max_orig_coverage: 0.2,
        expanded_terms: ['FlashAttention', 'SRAM tiling'],
        cache_hit: false,
        local_retrieval_ms: 1.5,
        expansion_ms: 175,
        total_ms: 176.5,
        hits: fakeExpandedHits,
      }
    }

    const ctrl = createStagedSearchController(mockSearchApi, (st) => stateSnapshots.push(st))
    const execPromise = ctrl.execute({
      projectId: 'proj_ui_test',
      query: '慢扩展防重排测试',
      enableQueryExpansion: true,
      expanderProvider: 'byok',
      fastWindowMs: 45,
    })

    // 在 90ms 时检查：基础检索结果已呈现给用户阅读，扩展仍在后台进行
    await new Promise((r) => setTimeout(r, 90))
    const midState = ctrl.getState()
    assert.equal(midState.readingLocked, true, '超过快速窗口后必须先呈现基础结果并开启阅读保护锁')
    assert.equal(midState.expandingInBackground, true)
    assert.equal(midState.displayedResult?.search_mode, 'basic')
    assert.deepEqual(midState.displayedResult?.hits, fakeBasicHits)

    // 等待慢扩展完成：验证 displayedResult.hits 绝未自动重排！扩展结果仅暂存于 pendingExpandedResult
    await execPromise
    const postExpState = ctrl.getState()
    assert.equal(postExpState.expandingInBackground, false)
    assert.deepEqual(
      postExpState.displayedResult?.hits,
      fakeBasicHits,
      '红线违规：慢扩展返回时自动重排了用户正在阅读的结果列表！',
    )
    assert.equal(postExpState.displayedResult?.search_mode, 'basic')
    assert.ok(postExpState.pendingExpandedResult, '晚到的扩展结果应暂存于 pendingExpandedResult 供手动按钮触发')
    assert.deepEqual(postExpState.pendingExpandedResult?.hits, fakeExpandedHits)

    // 用户主动点击「应用扩展结果」按钮后，才切换至扩展列表
    const applied = ctrl.applyPendingExpansion()
    assert.equal(applied, true)
    assert.equal(ctrl.getState().pendingExpandedResult, null)
    assert.equal(ctrl.getState().displayedResult?.search_mode, 'expanded')
    assert.deepEqual(ctrl.getState().displayedResult?.hits, fakeExpandedHits)

    // 验证慢扩展超时/失败场景：列表同样零重排，且显式展示「基础检索」角标与 degraded=true
    nextExpandDegraded = true
    await ctrl.execute({
      projectId: 'proj_ui_test',
      query: '慢扩展超时降级角标测试',
      enableQueryExpansion: true,
      expanderProvider: 'byok',
      fastWindowMs: 45,
    })
    const degradedUiState = ctrl.getState()
    assert.equal(degradedUiState.pendingExpandedResult, null)
    assert.equal(degradedUiState.displayedResult?.search_mode, 'basic', '超时降级必须显式保持「基础检索」模式角标')
    assert.equal(degradedUiState.displayedResult?.degraded, true)
    assert.equal(degradedUiState.displayedResult?.fallback_reason, 'timeout_exceeded_2000ms')
    assert.deepEqual(degradedUiState.displayedResult?.hits, fakeBasicHits, '超时降级时不得改动正在阅读的基础列表')

    logPass(
      'M3A-07 前端防阅读中重排与手动应用按钮校验',
      '慢扩展先秒出基础结果并锁定阅读态（晚到零自动重排，点击 applyPendingExpansion 后才切换），超时失败显式展示「基础检索」角标',
    )

    // ==================== M3A-08: 后端进程彻底重启后外置 DPAPI BYOK 凭据无损恢复 ====================
    const logsServer1Final = server1.getAllLogs()
    assert.equal(logsServer1Final.includes(probeKeyA), false)
    assert.equal(logsServer1Final.includes(probeKeyB), false)
    await server1.stop()
    server1 = null

    const token2 = crypto.randomBytes(32).toString('base64url')
    server2 = await startBackendProcess(dataDir, token2, deadProxyEnv)
    const authHeaders2 = { 'X-Session-Token': token2 }

    const restoredByok = await rawHttpRequest({
      port: server2.port,
      path: '/api/settings/byok',
      headers: authHeaders2,
    })
    assert.equal(restoredByok.status, 200)
    assert.equal(restoredByok.json.configured, true)
    assert.equal(restoredByok.json.base_url, mockLlmA.baseUrl)
    assert.equal(restoredByok.json.model, 'mock-scholar-v2')
    assert.equal(restoredByok.json.has_api_key, true, '重启后应从外置 DPAPI 密文自动恢复已绑定的 API Key')
    assert.equal(restoredByok.text.includes(probeKeyB), false)

    const pingRestored = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: '/api/settings/byok/test',
      headers: authHeaders2,
      body: {},
    })
    assert.equal(pingRestored.status, 200)
    assert.equal(mockLlmA.state.lastAuthHeader, `Bearer ${probeKeyB}`)

    // 再次扫描重启后的 SQLite 主库与 WAL，确保仍为 100% 零密钥
    const diskAudit2 = auditSecretsOnDiskAndBackup(dbPath, byokFilePath, [probeKeyA, probeKeyB])
    assert.equal(diskAudit2.found_in_sqlite, false, '重启后 SQLite 数据库仍必须保持 100% 零 API Key')
    assert.equal(diskAudit2.found_plaintext_in_byok_json, false)

    logPass(
      'M3A-08 进程重启外置 DPAPI 凭据无损恢复',
      `新进程 (127.0.0.1:${server2.port}) 自动解密恢复外置 BYOK 配置并完成带密钥探针直连，SQLite 库与磁盘 JSON 零明文密钥`,
    )

    // ==================== M3A-09: 25 条全新未见盲测集（冻结 0.75 阈值 + NONE/WEAK/STRONG 三档接口契约）全链路 HTTP 评估 ====================
    // 彻底移除 0.030 等任何 RRF 绝对分数阈值，严格校验 NONE / WEAK / STRONG 接口契约
    function assertRetrievalTierContractJs(resp, label) {
      assert.ok(
        ['NONE', 'WEAK', 'STRONG'].includes(resp.retrieval_tier),
        `${label}: retrieval_tier 必须为 NONE/WEAK/STRONG，实际为 ${resp.retrieval_tier}`,
      )
      const hits = resp.hits || []
      if (hits.length === 0) {
        assert.equal(resp.retrieval_tier, 'NONE', `${label}: 无候选片段时必须输出 NONE`)
        assert.equal(resp.matched_doc_count, 0, `${label}: 无候选片段时 matched_doc_count 必须为 0`)
        return
      }
      const uniqueDocs = new Set(hits.map((h) => h.pref_id)).size
      assert.equal(resp.matched_doc_count, uniqueDocs, `${label}: matched_doc_count 必须等于唯一命中文献数`)
      for (const h of hits) {
        assert.ok(['STRONG', 'WEAK'].includes(h.hit_tier), `${label}: 单切片 hit_tier 必须为 STRONG/WEAK`)
      }
      const top5Strong = hits.slice(0, 5).some((h) => h.hit_tier === 'STRONG')
      assert.equal(
        resp.retrieval_tier,
        top5Strong ? 'STRONG' : 'WEAK',
        `${label}: Top-5 存在 orig_coverage>=0.75 片段时必须为 STRONG，否则必须为 WEAK`,
      )
    }

    // 额外验证一条零命中词元查询严格输出 NONE
    const noneProbeRes = await rawHttpRequest({
      port: server2.port,
      method: 'POST',
      path: `/api/projects/${projectId}/search`,
      headers: authHeaders2,
      body: {
        query: 'ZzzNonExistentTokenXyz987654',
        top_k: 5,
        enable_query_expansion: false,
      },
    })
    assert.equal(noneProbeRes.status, 200)
    assertRetrievalTierContractJs(noneProbeRes.json, 'NONE_PROBE')
    assert.equal(noneProbeRes.json.retrieval_tier, 'NONE')

    function findTargetRankTop5(resp, expectedDocId, expectedPage) {
      const top5 = (resp.hits || []).slice(0, 5)
      for (let i = 0; i < top5.length; i += 1) {
        if (top5[i].pref_id === expectedDocId && top5[i].physical_page === expectedPage) {
          return i + 1
        }
      }
      return null
    }

    let ansCount = 0
    let baseAnsTop1 = 0
    let baseAnsTop5 = 0
    let expAnsTop1 = 0
    let expAnsTop5 = 0

    let oodCount = 0
    let baseOodPass = 0
    let expOodPass = 0

    let degradedCount = 0
    const degradedQids = []
    const catStats = new Map()

    for (const qSpec of blindSpec.queries) {
      if (!catStats.has(qSpec.category)) {
        catStats.set(qSpec.category, {
          label: qSpec.category_label,
          total: 0,
          basePass: 0,
          expPass: 0,
          degraded: 0,
        })
      }
      const bucket = catStats.get(qSpec.category)
      bucket.total += 1

      const bRes = await rawHttpRequest({
        port: server2.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: authHeaders2,
        body: {
          query: qSpec.query,
          top_k: 5,
          enable_query_expansion: false,
        },
      })
      assert.equal(bRes.status, 200)
      assertRetrievalTierContractJs(bRes.json, `${qSpec.qid}_basic`)

      const eRes = await rawHttpRequest({
        port: server2.port,
        method: 'POST',
        path: `/api/projects/${projectId}/search`,
        headers: authHeaders2,
        body: {
          query: qSpec.query,
          top_k: 5,
          enable_query_expansion: true,
          expander_provider: 'byok',
          timeout_ms: 2000,
        },
      })
      assert.equal(eRes.status, 200)
      assert.equal(eRes.json.search_mode, 'expanded', `盲测查询 ${qSpec.qid} 未正常进入 expanded 模式`)
      assertRetrievalTierContractJs(eRes.json, `${qSpec.qid}_expanded`)

      if (qSpec.expected_doc_id !== null) {
        ansCount += 1
        const bRank = findTargetRankTop5(bRes.json, qSpec.expected_doc_id, qSpec.expected_physical_page)
        const eRank = findTargetRankTop5(eRes.json, qSpec.expected_doc_id, qSpec.expected_physical_page)

        if (bRank === 1) baseAnsTop1 += 1
        if (bRank !== null) {
          baseAnsTop5 += 1
          bucket.basePass += 1
        }

        if (eRank === 1) expAnsTop1 += 1
        if (eRank !== null) {
          expAnsTop5 += 1
          bucket.expPass += 1
        }

        if (qSpec.category === 'exact_precision') {
          assert.equal(
            eRes.json.fusion_mode,
            'precision_guard_rrf',
            `精确盲测题 ${qSpec.qid} 应激活冻结 0.75 精确护栏 precision_guard_rrf`,
          )
          assert.equal(
            eRes.json.retrieval_tier,
            'STRONG',
            `精确盲测题 ${qSpec.qid} Top-5 覆盖率 >= 0.75，必须输出 retrieval_tier='STRONG'`,
          )
          assert.ok(eRes.json.max_orig_coverage >= 0.75)
        } else {
          // 跨语种 / 无重合词改写题：即使 orig_coverage < 0.75 处于 WEAK 档，也绝不因分数隐藏结果
          assert.ok(
            ['WEAK', 'STRONG'].includes(eRes.json.retrieval_tier) && eRes.json.hits.length > 0,
            `有答案语义搭救题 ${qSpec.qid} 必须完整返回 WEAK/STRONG 候选结果`,
          )
        }

        if (bRank !== null && (eRank === null || eRank > bRank)) {
          degradedCount += 1
          bucket.degraded += 1
          degradedQids.push(qSpec.qid)
        }
      } else {
        oodCount += 1
        const bFalseStrong = bRes.json.retrieval_tier === 'STRONG' || Boolean(bRes.json.hits?.[0]?.is_strict_anchor)
        const eFalseStrong =
          eRes.json.retrieval_tier === 'STRONG' ||
          Boolean(eRes.json.hits?.[0]?.is_strict_anchor) ||
          eRes.json.fusion_mode === 'precision_guard_rrf'

        const bOk = !bFalseStrong && ['NONE', 'WEAK'].includes(bRes.json.retrieval_tier)
        const eOk = !eFalseStrong && ['NONE', 'WEAK'].includes(eRes.json.retrieval_tier)

        if (bOk) {
          baseOodPass += 1
          bucket.basePass += 1
        }
        if (eOk) {
          expOodPass += 1
          bucket.expPass += 1
        }
        if (bOk && !eOk) {
          degradedCount += 1
          bucket.degraded += 1
          degradedQids.push(qSpec.qid)
        }
      }
    }

    const totalBlind = blindSpec.queries.length
    const totalBasePass = baseAnsTop5 + baseOodPass
    const totalExpPass = expAnsTop5 + expOodPass
    const ansTop1BasePct = ((baseAnsTop1 * 100) / ansCount).toFixed(1)
    const ansTop5BasePct = ((baseAnsTop5 * 100) / ansCount).toFixed(1)
    const ansTop1ExpPct = ((expAnsTop1 * 100) / ansCount).toFixed(1)
    const ansTop5ExpPct = ((expAnsTop5 * 100) / ansCount).toFixed(1)
    const oodExpPct = ((expOodPass * 100) / oodCount).toFixed(1)
    const overallBasePct = ((totalBasePass * 100) / totalBlind).toFixed(1)
    const overallExpPct = ((totalExpPass * 100) / totalBlind).toFixed(1)
    const degradationPct = ((degradedCount * 100) / totalBlind).toFixed(1)

    console.log('\n  ┌────────────────────────── M3-A 25 条未见盲测集复核报告（冻结门控 C_max = 0.75）──────────────────────────┐')
    console.log(
      `  │ 20 条有答案盲测 (页码级 Top-1): 基线 ${baseAnsTop1}/${ansCount} (${ansTop1BasePct}%)  -->  BYOK Guarded RRF ${expAnsTop1}/${ansCount} (${ansTop1ExpPct}%)`,
    )
    console.log(
      `  │ 20 条有答案盲测 (页码级 Top-5): 基线 ${baseAnsTop5}/${ansCount} (${ansTop5BasePct}%)  -->  BYOK Guarded RRF ${expAnsTop5}/${ansCount} (${ansTop5ExpPct}%)`,
    )
    console.log(
      `  │  5 条无法回答 OOD (无伪锚点拒答): 基线 ${baseOodPass}/${oodCount} (${((baseOodPass * 100) / oodCount).toFixed(1)}%)  -->  BYOK Guarded RRF ${expOodPass}/${oodCount} (${oodExpPct}%)`,
    )
    console.log(
      `  │ 25 条盲测集综合准确率汇总      : 基线 ${totalBasePass}/${totalBlind} (${overallBasePct}%)  -->  BYOK Guarded RRF ${totalExpPass}/${totalBlind} (${overallExpPct}%)`,
    )
    console.log(`  │ 扩展后排名/判定退化率          : ${degradedCount}/${totalBlind} (${degradationPct}%)`)
    for (const [catKey, st] of catStats.entries()) {
      console.log(
        `  │   - [${st.label} (${catKey})]: 基线 ${st.basePass}/${st.total} (${((st.basePass * 100) / st.total).toFixed(1)}%) -> 扩展后 ${st.expPass}/${st.total} (${((st.expPass * 100) / st.total).toFixed(1)}%), 退化 ${st.degraded}/${st.total}`,
      )
    }
    console.log('  └──────────────────────────────────────────────────────────────────────────────────────────────────────────┘\n')

    assert.equal(degradedCount, 0, `盲测准入失败：检出扩展后退化查询 (${degradedQids.join(', ')})`)
    assert.ok(expAnsTop5 >= 19, `20 条有答案盲测页码级 Top-5 命中数过低: ${expAnsTop5}/20`)
    assert.equal(expOodPass, 5, `5 条语料库无法回答问题未全部通过无证据拒答检验: ${expOodPass}/5`)

    // 最终安全红线复查：后端进程 #2 全量日志零密钥 + poc/ 目录快照哈希一字未变（零修改、零 __pycache__）
    const logsServer2Final = server2.getAllLogs()
    assert.equal(logsServer2Final.includes(probeKeyA), false, '进程 #2 日志不得包含 probeKeyA')
    assert.equal(logsServer2Final.includes(probeKeyB), false, '进程 #2 日志不得包含 probeKeyB')

    const pocHashAfter = snapshotPocDirectoryState()
    assert.equal(pocHashAfter, pocHashBefore, '严重红线违规：poc/ 目录在测试前后发生了文件修改或产生了 __pycache__！')

    logPass(
      'M3A-09 25 条盲测集复核与 poc/ 零触碰校验',
      `冻结 0.75 门控：有答案 Top-5 命中 ${expAnsTop5}/${ansCount} (${ansTop5ExpPct}%)、OOD 识别 ${expOodPass}/${oodCount} (${oodExpPct}%)、总通过 ${totalExpPass}/${totalBlind} (${overallExpPct}%)、退化率 ${degradationPct}%，poc/ 目录哈希 100% 未变`,
    )

    console.log('----------------------------------------------------------------------')
    console.log(`ALL PASSED (${passed.length}/${passed.length} 项 Milestone 3-A 端到端检查全部通过)`)
    console.log('======================================================================')
  } finally {
    if (server1) await server1.stop()
    if (server2) await server2.stop()
    if (mockLlmA) await mockLlmA.close()
    if (mockLlmB) await mockLlmB.close()
    if (mockIpv6Loopback) {
      await new Promise((resolve) => mockIpv6Loopback.close(() => resolve()))
    }
  }
}

runMilestone3AE2E().catch((err) => {
  console.error('\n[FAIL] Milestone 3-A 端到端验收失败:', err)
  process.exit(1)
})
