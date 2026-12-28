# 从源码构建与打包指南 / Building CitePeg from Source（v1.1.1）

本文档说明如何在 Windows 10/11 (x64) 环境下，从完整对应源码复现 **CitePeg · 引锚 v1.1.1** 的开发运行环境与独立便携版构建（`CitePeg.exe` + `_internal/`）。

---

## 1. 构建环境要求（官方 v1.1.1 实测基线）

| 组件 | 官方构建版本 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | Windows 10 / 11 (x64) | 依赖 Windows DPAPI (`CryptProtectData` / `CryptUnprotectData`) 与 Win32 单实例互斥锁 |
| **Python** | `3.12.10`（64-bit AMD64, MSC v.1943） | 建议使用 Python 3.12.x 64 位版本 |
| **Node.js / npm** | `v26.13.1`（及配套 npm） | 用于执行 TypeScript 类型检查与 Vite 前端静态构建 |
| **PyInstaller** | `6.22.3` | 通过虚拟环境安装，按 `CitePeg.spec` 执行 `--onedir` 打包 |

---

## 2. 关键构建文件与锁文件

| 路径 | 用途 |
| :--- | :--- |
| `CitePeg.spec` | PyInstaller `--onedir` 打包配置（产物为 `dist/CitePeg/CitePeg.exe` + `_internal/`） |
| `scripts/build_portable.mjs` | 一键构建脚本：串联前端构建、PyInstaller 打包、合规文件拷贝与产物指标输出 |
| `scripts/dev.mjs` | 本地前后端联调启动脚本 |
| `backend/requirements.txt` | 后端 Python 依赖声明 |
| `backend/requirements.lock.txt` | 后端精确锁定版本清单（随 v1.1.1 源码一并提供，便于精确复现） |
| `frontend/package.json` | 前端项目元信息与构建脚本 |
| `frontend/package-lock.json` | 前端依赖精确锁文件（`lockfileVersion: 3`） |

---

## 3. 准备依赖（Windows PowerShell / CMD）

在项目根目录打开终端，依次执行：

### 3.1 创建 Python 虚拟环境并安装后端依赖

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
# 推荐优先使用锁文件精确复现；如仅做开发可改用 backend/requirements.txt
.\.venv\Scripts\pip.exe install -r backend/requirements.lock.txt
```

*(国内网络环境可按需追加镜像源参数，例如 `-i https://pypi.tuna.tsinghua.edu.cn/simple`。)*

### 3.2 安装前端依赖

```powershell
cmd.exe /d /s /c "cd /d frontend && npm.cmd ci"
```

---

## 4. 本地开发模式运行

依赖安装完成后，可直接启动本地开发环境：

```powershell
node scripts/dev.mjs
```

---

## 5. 构建 Windows x64 便携版

### 5.1 仅构建前端静态产物（`frontend/dist`）

```powershell
cmd.exe /d /s /c "cd /d frontend && npm.cmd run build"
```

该命令内部执行 `tsc -b && vite build`，将前端静态资源输出至 `frontend/dist`。

### 5.2 一键构建独立便携目录（`dist/CitePeg/`）

```powershell
node scripts/build_portable.mjs
```

脚本内部会依次完成：
1. 调用 `npm.cmd run build` 生成最新 `frontend/dist`；
2. 调用 `.\.venv\Scripts\python.exe -m PyInstaller CitePeg.spec --distpath dist --workpath build/work_<ts>` 生成单目录产物 `dist/CitePeg/`（包含主程序 `CitePeg.exe` 与 `_internal/` 运行时）；
3. 确认随包合规文件（`LICENSE`、`NOTICE`、`SOURCE_CODE.txt`、`THIRD_PARTY_NOTICES.md`、`TRADEMARKS.md` 及 `licenses/`）完整进入发布目录；
4. 输出构建指标至 `dist/portable_v1_build_metrics.json`，并在启用归档步骤时生成目标便携包 `CitePeg-v1.1.1-windows-x64-portable.zip`。

---

## 6. 自动化测试与冒烟验证

在构建或提交修改前，建议依次运行以下验证脚本：

```powershell
# 1. 前端 TypeScript 严格类型检查
.\frontend\node_modules\.bin\tsc.cmd -p frontend\tsconfig.json --noEmit

# 2. M3A 核心检索与写作闭环回归测试
node scripts/verify_m3a_e2e.mjs

# 3. M4 数据安全加固验证（SQLite WAL 备份、迁移留底、DPAPI 降级、项目 ZIP 往返与 Zip Slip 防护）
node scripts/verify_m4_e2e.mjs

# 4. 便携版构建产物冒烟测试（针对 dist/CitePeg/CitePeg.exe）
node scripts/verify_portable_smoke.mjs
```

---

## 7. 运行期数据目录与环境变量说明

便携版启动后默认将数据写入当前 Windows 用户的本地应用数据目录，与程序目录分离，方便跨版本安全升级：

* **默认本地数据目录**：`%LOCALAPPDATA%\CitePeg`（若环境未定义 `LOCALAPPDATA`，回退至 `~/.citepeg`）
* **自定义数据目录**：启动时可传入 `--data-dir <路径>` 参数，或设置兼容环境变量 `PAPERPILOT_DATA_DIR`
* **目录内部结构**：
  * 主数据库：`%LOCALAPPDATA%\CitePeg\paperpilot.db`（为保持与既有测试及早期数据库结构兼容，文件名保留原值）
  * 自动与手动备份：`%LOCALAPPDATA%\CitePeg\backups\citepeg_pre_v{old}_to_v{new}_{ts}.db` 及 `citepeg_{label}_v{ver}_{ts}.db`
  * BYOK 加密凭据：`%LOCALAPPDATA%\CitePeg\byok\provider_config.json`（使用 Windows DPAPI 绑定本机与当前用户账户，与项目导出 ZIP 物理隔离）

---

## 8. 离线 / 源码级复现第三方组件说明

若需离线从源码重新编译底层原生依赖（特别是 **PyMuPDF 1.28.2 / MuPDF 1.28.2**）：

* 请使用同版本 Release 附件中附带的对应源码归档（见 `SOURCE_CODE.txt`），其中包含 PyMuPDF / MuPDF 对应版本源码。
* 编译 PyMuPDF / MuPDF 需安装 Microsoft Visual Studio Build Tools（MSVC C/C++ 工具链），具体编译参数请参阅 PyMuPDF / MuPDF 源码包内的官方文档。
