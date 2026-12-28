/**
 * CitePeg · 引锚 v1.0.1 — 单目录便携包一键构建与体积基线采集脚本
 *
 * 目标便携包文件名：CitePeg-v1.0.1-windows-x64-portable.zip
 * 运行命令（严格遵守无 .ps1 红线）：
 *   node scripts/build_portable.mjs
 *
 * 执行流程：
 *  1. 在 frontend 目录执行 `npm.cmd run build`，产出最新生产静态资源 `frontend/dist`；
 *  2. 若 `dist/CitePeg` 已存在，无损归档重命名为 `dist/CitePeg.bak_<timestamp>`（零批量删除操作）；
 *  3. 调用 `.venv\Scripts\python.exe -m PyInstaller CitePeg.spec` 构建 `--onedir` 正式便携包；
 *  4. 将根目录合规文件（`LICENSE`、`NOTICE`、`SOURCE_CODE.txt`、`THIRD_PARTY_NOTICES.md`、`TRADEMARKS.md` 及 `licenses/`）
 *     拷贝至 `dist/CitePeg/` 根目录；
 *  5. 打包生成 `dist/CitePeg-v1.0.1-windows-x64-portable.zip`（解压后顶层为 `CitePeg/`）；
 *  6. 扫描 `dist/CitePeg` 统计便携包总体积（MB）、文件总数、目录总数、zip 体积与主要组件体积分布，
 *     并将基线指标写入 `dist/portable_v1_build_metrics.json`。
 */

import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { performance } from 'node:perf_hooks'
import { fileURLToPath } from 'node:url'

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const FRONTEND_DIR = path.join(ROOT_DIR, 'frontend')
const PYTHON_EXE = path.join(ROOT_DIR, '.venv', 'Scripts', 'python.exe')
const APP_VERSION = 'v1.1.0'
const PORTABLE_ZIP_NAME = `CitePeg-${APP_VERSION}-windows-x64-portable.zip`
const SPEC_PATH = path.join(ROOT_DIR, 'CitePeg.spec')
const DIST_ROOT = path.join(ROOT_DIR, 'dist')
const BUILD_ROOT = path.join(ROOT_DIR, 'build')
const PORTABLE_DIR = path.join(DIST_ROOT, 'CitePeg')

function runChecked(command, args, options = {}) {
  const res = spawnSync(command, args, {
    stdio: 'inherit',
    ...options,
  })
  if (res.error) {
    throw res.error
  }
  if (res.status !== 0) {
    throw new Error(`命令执行失败 (exit=${res.status}): ${command} ${args.join(' ')}`)
  }
}

function collectDirectoryStats(rootDir) {
  let totalBytes = 0
  let fileCount = 0
  let dirCount = 0
  const bucketBytes = new Map()

  function classifyRelPath(relPosix) {
    if (relPosix === 'CitePeg.exe') return 'CitePeg.exe (launcher)'
    if (relPosix.startsWith('_internal/frontend/dist/')) return 'frontend/dist (UI + citeproc-js + KaTeX)'
    if (relPosix.startsWith('_internal/lxml/')) return 'lxml (python-docx XML backend)'
    if (relPosix.startsWith('_internal/pydantic_core/')) return 'pydantic_core'
    if (relPosix.startsWith('_internal/sqlalchemy/')) return 'sqlalchemy'
    if (relPosix.startsWith('_internal/docx/')) return 'python-docx (templates + code)'
    if (/^_internal\/(python3\d+\.dll|base_library\.zip|libcrypto|libssl|_sqlite3|sqlite3)/i.test(relPosix)) {
      return 'Python runtime & stdlib + SQLite DLLs'
    }
    if (relPosix.endsWith('.pyd') || relPosix.endsWith('.dll')) {
      return 'Other native DLLs / PYDs'
    }
    return 'Pure Python bytecode (PYZ) & metadata'
  }

  function walk(currentDir) {
    const entries = fs.readdirSync(currentDir, { withFileTypes: true })
    for (const entry of entries) {
      const fullPath = path.join(currentDir, entry.name)
      if (entry.isDirectory()) {
        dirCount += 1
        walk(fullPath)
      } else if (entry.isFile()) {
        const st = fs.statSync(fullPath)
        fileCount += 1
        totalBytes += st.size
        const relPosix = path.relative(rootDir, fullPath).split(path.sep).join('/')
        const bucket = classifyRelPath(relPosix)
        bucketBytes.set(bucket, (bucketBytes.get(bucket) ?? 0) + st.size)
      }
    }
  }

  walk(rootDir)

  const breakdown = [...bucketBytes.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([component, bytes]) => ({
      component,
      bytes,
      size_mb: Number((bytes / (1024 * 1024)).toFixed(2)),
      share_pct: Number(((bytes / Math.max(totalBytes, 1)) * 100).toFixed(1)),
    }))

  return {
    totalBytes,
    totalMb: Number((totalBytes / (1024 * 1024)).toFixed(2)),
    fileCount,
    dirCount,
    breakdown,
  }
}

function main() {
  const buildStart = performance.now()
  console.log('======================================================================')
  console.log('CitePeg · 引锚 v1.1.0 — 正式便携包（PyInstaller --onedir）构建')
  console.log('======================================================================')

  if (!fs.existsSync(PYTHON_EXE)) {
    throw new Error(`未找到虚拟环境 Python: ${PYTHON_EXE}`)
  }
  if (!fs.existsSync(SPEC_PATH)) {
    throw new Error(`未找到打包配置文件: ${SPEC_PATH}`)
  }

  // 1. 前端生产构建（Windows 下通过 cmd.exe /d /s /c 调用 npm.cmd，严守禁 .ps1 红线）
  console.log('\n[1/3] 正在执行前端生产构建 (npm.cmd run build)...')
  runChecked('cmd.exe', ['/d', '/s', '/c', 'npm.cmd run build'], { cwd: FRONTEND_DIR })

  const indexHtmlPath = path.join(FRONTEND_DIR, 'dist', 'index.html')
  if (!fs.existsSync(indexHtmlPath)) {
    throw new Error(`前端构建完成后未找到产物: ${indexHtmlPath}`)
  }

  // 2. 无损归档已有 dist/CitePeg（不执行批量删除，确保统计目录 100% 纯净）
  const runStamp = new Date().toISOString().replace(/[-:TZ.]/g, '').slice(0, 14)
  fs.mkdirSync(DIST_ROOT, { recursive: true })
  fs.mkdirSync(BUILD_ROOT, { recursive: true })

  if (fs.existsSync(PORTABLE_DIR)) {
    const archivedDir = path.join(DIST_ROOT, `CitePeg.bak_${runStamp}`)
    console.log(`[2/3] 检测到已有便携包目录，已无损归档至: ${archivedDir}`)
    fs.renameSync(PORTABLE_DIR, archivedDir)
  }

  const workPath = path.join(BUILD_ROOT, `work_${runStamp}`)
  console.log('\n[2/3] 正在运行 PyInstaller 构建单目录便携包 (--onedir)...')
  runChecked(
    PYTHON_EXE,
    ['-m', 'PyInstaller', SPEC_PATH, '--distpath', DIST_ROOT, '--workpath', workPath],
    { cwd: ROOT_DIR },
  )

  const exePath = path.join(PORTABLE_DIR, 'CitePeg.exe')
  const bundledIndex = path.join(PORTABLE_DIR, '_internal', 'frontend', 'dist', 'index.html')
  const bundledDocxTpl = path.join(PORTABLE_DIR, '_internal', 'docx', 'templates', 'default.docx')

  for (const requiredFile of [exePath, bundledIndex, bundledDocxTpl]) {
    if (!fs.existsSync(requiredFile)) {
      throw new Error(`便携包关键产物缺失: ${requiredFile}`)
    }
  }

  // 2.5 拷贝合规声明与第三方许可原文到 dist/CitePeg/ 根目录
  console.log('\n[3/5] 正在拷贝合规文件与 licenses/ 到便携包根目录...')
  const complianceFiles = [
    'LICENSE',
    'NOTICE',
    'SOURCE_CODE.txt',
    'THIRD_PARTY_NOTICES.md',
    'TRADEMARKS.md',
  ]
  for (const fileName of complianceFiles) {
    const src = path.join(ROOT_DIR, fileName)
    if (!fs.existsSync(src)) {
      throw new Error(`缺少必需的合规文件: ${src}`)
    }
    fs.copyFileSync(src, path.join(PORTABLE_DIR, fileName))
  }
  const srcLicensesDir = path.join(ROOT_DIR, 'licenses')
  const dstLicensesDir = path.join(PORTABLE_DIR, 'licenses')
  if (!fs.existsSync(srcLicensesDir)) {
    throw new Error(`缺少必需的许可原文目录: ${srcLicensesDir}`)
  }
  fs.cpSync(srcLicensesDir, dstLicensesDir, { recursive: true })

  // 3. 打包生成 dist/CitePeg-v1.0.1-windows-x64-portable.zip（解压后顶层为 CitePeg/）
  const portableZipPath = path.join(DIST_ROOT, PORTABLE_ZIP_NAME)
  console.log(`\n[4/5] 正在打包便携压缩包: ${portableZipPath} ...`)
  const zipScript = [
    'import os, sys, zipfile',
    'src_dir = sys.argv[1]',
    'zip_path = sys.argv[2]',
    'parent_dir = os.path.dirname(src_dir)',
    'with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:',
    '    for root, dirs, files in os.walk(src_dir):',
    '        dirs.sort()',
    '        files.sort()',
    '        for f in files:',
    '            full = os.path.join(root, f)',
    '            arcname = os.path.relpath(full, parent_dir).replace(os.sep, "/")',
    '            zf.write(full, arcname)',
  ].join('\n')
  runChecked(PYTHON_EXE, ['-c', zipScript, PORTABLE_DIR, portableZipPath], { cwd: ROOT_DIR })
  const zipBytes = fs.statSync(portableZipPath).size
  const zipMb = Number((zipBytes / (1024 * 1024)).toFixed(2))

  // 4. 采集体积与文件数基线
  console.log('\n[5/5] 正在统计纯净便携包体积与文件数量基线...')
  const stats = collectDirectoryStats(PORTABLE_DIR)
  const buildDurationMs = Math.round(performance.now() - buildStart)

  const metrics = {
    version: APP_VERSION,
    target_portable_zip: PORTABLE_ZIP_NAME,
    portable_zip_path: portableZipPath,
    portable_zip_bytes: zipBytes,
    portable_zip_mb: zipMb,
    mode: 'PyInstaller --onedir',
    portable_dir: PORTABLE_DIR,
    exe_path: exePath,
    total_bytes: stats.totalBytes,
    total_size_mb: stats.totalMb,
    file_count: stats.fileCount,
    directory_count: stats.dirCount,
    build_duration_ms: buildDurationMs,
    breakdown: stats.breakdown,
    generated_at: new Date().toISOString(),
  }

  const metricsPath = path.join(DIST_ROOT, 'portable_v110_build_metrics.json')
  fs.writeFileSync(metricsPath, JSON.stringify(metrics, null, 2), 'utf-8')

  console.log('\n----------------------------------------------------------------------')
  console.log(`构建完成！产物目录: ${PORTABLE_DIR}`)
  console.log(`  - 总文件夹体积 : ${stats.totalMb} MB (${stats.totalBytes.toLocaleString()} Bytes)`)
  console.log(`  - 便携 ZIP 体积: ${zipMb} MB (${zipBytes.toLocaleString()} Bytes) -> ${PORTABLE_ZIP_NAME}`)
  console.log(`  - 总文件数量   : ${stats.fileCount} 个文件 (含 ${stats.dirCount} 个子目录)`)
  console.log(`  - 构建总耗时   : ${(buildDurationMs / 1000).toFixed(2)} s`)
  console.log('  - 组件体积构成 :')
  for (const item of stats.breakdown) {
    console.log(`      * ${item.component.padEnd(42)} ${String(item.size_mb).padStart(6)} MB (${item.share_pct}%)`)
  }
  console.log(`  - 基线记录文件 : ${metricsPath}`)
  console.log('----------------------------------------------------------------------')
}

main()
