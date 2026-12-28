/**
 * CitePeg · 引锚 v1.0.0 一键本地开发启动脚本（禁止使用 .ps1，直接运行 `node scripts/dev.mjs`）：
 * 1. 在内存中动态生成高熵随机 Session Token（绝不落盘、绝不输出至控制台日志）；
 * 2. 启动本地 FastAPI 后端（.venv\Scripts\python.exe -m backend.main），等待 127.0.0.1:0 动态端口就绪；
 * 3. 启动前端 Vite 开发服务器（自动配置 /api 代理至后端动态端口并在内存 HTML 中注入会话上下文）；
 * 4. 监听 SIGINT / SIGTERM 联动清理前后端子进程。
 */

import { spawn } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import readline from 'node:readline'
import { fileURLToPath } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')
const FRONTEND_DIR = path.join(ROOT_DIR, 'frontend')

if (!fs.existsSync(PYTHON_EXE)) {
  console.error(`[CitePeg] 未找到虚拟环境 Python: ${PYTHON_EXE}`)
  process.exit(1)
}

// 内存态随机生成本次会话凭证，严禁打印或落盘
const sessionToken = crypto.randomBytes(32).toString('base64url')

console.log('[CitePeg] 正在启动本地 FastAPI 后端 (127.0.0.1:0 动态端口)...')

const backendProc = spawn(PYTHON_EXE, ['-m', 'backend.main'], {
  cwd: ROOT_DIR,
  env: {
    ...process.env,
    PAPERPILOT_SESSION_TOKEN: sessionToken,
  },
  stdio: ['ignore', 'pipe', 'inherit'],
})

let frontendProc = null
let shuttingDown = false

function shutdownAll(exitCode = 0) {
  if (shuttingDown) return
  shuttingDown = true
  if (frontendProc && !frontendProc.killed) {
    frontendProc.kill('SIGTERM')
  }
  if (!backendProc.killed) {
    backendProc.kill('SIGTERM')
  }
  setTimeout(() => process.exit(exitCode), 300)
}

process.on('SIGINT', () => shutdownAll(0))
process.on('SIGTERM', () => shutdownAll(0))

backendProc.on('exit', (code) => {
  if (!shuttingDown) {
    console.error(`[CitePeg] 后端进程已退出 (code=${code})`)
    shutdownAll(code ?? 1)
  }
})

const rl = readline.createInterface({ input: backendProc.stdout })

rl.on('line', (line) => {
  const trimmed = line.trim()
  if (!trimmed) return
  try {
    const msg = JSON.parse(trimmed)
    if (msg.event === 'ready' && msg.port) {
      console.log(`[CitePeg] 后端已就绪 -> http://127.0.0.1:${msg.port}`)
      console.log(`[CitePeg] 外置数据目录 -> ${msg.data_dir}`)
      console.log('[CitePeg] 正在启动前端 Vite 工作台...')

      const viteBin = path.join(FRONTEND_DIR, 'node_modules', 'vite', 'bin', 'vite.js')
      frontendProc = spawn(process.execPath, [viteBin, '--host', '127.0.0.1'], {
        cwd: FRONTEND_DIR,
        env: {
          ...process.env,
          PAPERPILOT_BACKEND_PORT: String(msg.port),
          PAPERPILOT_SESSION_TOKEN: sessionToken,
        },
        stdio: 'inherit',
      })

      frontendProc.on('exit', (code) => {
        if (!shuttingDown) {
          shutdownAll(code ?? 0)
        }
      })
      return
    }
  } catch {
    // 普通非 JSON 输出原样转发
  }
  console.log(`[Backend] ${trimmed}`)
})
