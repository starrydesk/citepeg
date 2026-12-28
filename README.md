<div align="center">

# CitePeg · 引锚

**先有证据，再落正文**  
*Evidence first, prose second.*

本地优先的学术写作与 PDF 证据锚定工作台（Windows 10/11 x64 便携版）  
*A local-first academic writing & PDF evidence-anchoring workbench for Windows.*

`GNU AGPL-3.0` · `Windows 10/11 (x64)` · `v1.1.0` · `Local-First`

[简体中文](#简体中文) · [English](#english) · [官方网站](https://starrydesk.github.io/citepeg/) · [使用手册 (USER_GUIDE)](./USER_GUIDE.md) · [Releases 下载](https://github.com/starrydesk/citepeg/releases)

</div>

---

## 简体中文

### 这是什么（以及它不是什么）

**CitePeg · 引锚** 是一款面向本科生、课程论文与毕业设计场景的**本地优先**学术写作辅助工作台，基于 **GNU AGPL-3.0** 协议开源免费发布。

> **明确边界：这不是“AI 一键代写论文”工具。**  
> 本工具不鼓励、也不提供脱离文献原文的自动生成流水线。它的目标是把**“可核查”**放回写作第一步：所有 AI 写作辅助都必须先回查你导入的本地 PDF 文献，附上证据 ID 与双页码；证据不足时明确拒答；生成的建议落在独立草稿区，由你逐段核对后再决定是否采纳。

### 核心机制

* **本地 PDF 证据 ID 与双页码锚定**：每条引用证据绑定唯一 ID（如 `E-014`），同时记录 **PDF 物理页码**与**论文印刷页码**，方便随时跳回原文逐字核对，避免只看无出处摘要。
* **证据不足明确拒答**：当本地文献库中找不到足够支撑依据时，工作台直接说明证据不足并拒绝强行补写结论，从机制上降低虚构参考文献、编造数据与张冠李戴的风险。
* **独立 Draft Buffer 采纳转正**：模型输出默认进入隔离的 **Draft Buffer（草稿缓冲区）**，不会自动覆盖你的正式稿件；只有作者人工审阅并显式点击采纳后，才会写入正文并保留证据关联。
* **纯净 DOCX / CSL 导出**：支持按标准 CSL 样式生成文内引用与参考文献列表，导出结构干净的 `.docx` 文档，方便后续排版与提交。
* **本地 SQLite + BYOK 隐私边界**：项目、PDF 与索引数据保存在本地，不设中心业务服务器。采用自备 API Key（BYOK）模式，密钥通过 **Windows DPAPI** 绑定当前系统账户加密存储；仅在你主动发起 AI 请求时，将当前选中的文本片段发往你自行配置的第三方接口服务商。

### 下载与校验（Windows 10/11 x64 便携版）

> **致国内用户提示**：如果你无法打开项目官网 `https://starrydesk.github.io/citepeg/`，本页面（以及同步的国内镜像仓库 README）已包含完整的下载、校验与运行说明。

| 项目 | 说明 |
| :--- | :--- |
| **版本号** | `v1.1.0` |
| **运行平台** | Windows 10 / Windows 11（64 位 x64） |
| **便携包文件名** | `CitePeg-v1.1.0-windows-x64-portable.zip` |
| **便携包体积** | `43.83 MB (45,962,641 Bytes)`（解压后约 `89.74 MB`） |
| **开源协议** | GNU AGPL-3.0 |
| **SHA-256 校验值** | `ccd129ef2859e1b79a155e014803550bc347566e2c41662282aaadd62d73170f` |

#### 官方下载渠道

1. **GitHub Releases（主渠道）**：前往 [Releases 页面](https://github.com/starrydesk/citepeg/releases/tag/v1.1.0)，在 `v1.1.0` 附件列表中点击下载 **`CitePeg-v1.1.0-windows-x64-portable.zip`**。
2. **国内官方镜像（GitCode / AtomGit，免登录直下）**：前往 [GitCode Releases 页面](https://gitcode.com/starrydesk/citepeg/releases)，在 `v1.1.0` 附件列表中下载 **`CitePeg-v1.1.0-windows-x64-portable.zip`**。

> **下载与安全提醒（请务必阅读）**
> * **不要下错压缩包**：请下载 `CitePeg-v1.1.0-windows-x64-portable.zip`，不要误点平台自动生成的 `Source code (zip)` / `Source code (tar.gz)`。
> * **渠道与完整性核验**：两个官方渠道均发布同一份构建包，下载后请务必核对上方 SHA-256 校验值（完整校验清单见 Release 附件 `CHECKSUMS-v1.1.0.sha256.txt`）。
> * **拒绝非官方搬运包**：仅从本仓库、官方镜像或官网 `https://starrydesk.github.io/citepeg/` 列出的地址下载；任何第三方加速站或二次打包版本均未经验证。

在便携包所在目录打开 PowerShell 或命令提示符，运行以下命令核对 SHA-256：

```powershell
certutil -hashfile CitePeg-v1.1.0-windows-x64-portable.zip SHA256
```

### 快速上手（4 步）

详细排查、5 分钟拿 API Key 与升级备份步骤请阅读 **[完整使用手册 `USER_GUIDE.md`](./USER_GUIDE.md)**：

1. **完整解压**：将 `CitePeg-v1.1.0-windows-x64-portable.zip` **完整解压**到普通可写文件夹（如 `D:\Tools\CitePeg-v1.1.0\`），**不要**直接在压缩软件预览窗口里双击运行，也不要放在 OneDrive 等实时网盘同步目录中。
2. **启动程序**：运行解压目录内的主程序 `CitePeg.exe`。首次启动若遇 Windows SmartScreen 风险提示，核对 SHA-256 无误后可点「更多信息 → 仍要运行」；若 Windows 11 开启了「智能应用控制（Smart App Control）」导致直接拦截且无绕过按钮，**请勿随意关闭系统安全防护**，详情见 [`USER_GUIDE.md`](./USER_GUIDE.md#2-首次启动与-windows-安全提示)。
3. **配置自备 API Key（BYOK）**：在设置页填入你自己申请的兼容大模型 API Key 与接口地址并测试连通（仅在你主动点击 AI 功能时发送选中文本，并可能产生对应服务商接口费用）。
4. **导入可读文本 PDF 开始写作**：建议先导入 2–3 篇可正常划词复制文字的 PDF 体验证据锚定与 Draft Buffer 采纳流程，再导入整篇论文文献库。

### 当前版本边界（v1.1.0）

* **仅支持原生文本 PDF**：暂不支持纯图片扫描版 PDF，也不内置 OCR 功能。
* **仅提供 Windows x64 便携构建**：暂未提供 macOS / Linux 预编译包（可参考 `BUILDING.md` 自行尝试从源码构建）。
* **未签名开源构建**：个人免费开源发布，暂未购买商业代码签名证书。
* **DPAPI 密钥绑定本机账户**：将便携文件夹复制到另一台电脑或重装系统后，需重新填写 API Key（项目文献与文稿数据不受影响）。

### 隐私与数据说明

* **无中心服务器、无遥测追踪**：本软件不会向作者或任何第三方统计平台上传你的文献、文稿、使用日志或 API Key。
* **第三方模型接口边界**：当你主动发起 AI 辅助请求时，系统仅按你的操作将必要上下文发送到你自己配置的 API 服务商；请自行遵守所选服务商的隐私政策及所在院校的学术规范。
* **升级前务必备份**：跨版本升级时，请先**彻底退出**旧版程序、备份本地数据目录 `%LOCALAPPDATA%\CitePeg` 并导出项目 ZIP，再将新版解压到**新文件夹**启动，切勿直接覆盖旧目录。

### 源码构建、开源协议与商标说明

* **开源协议**：本项目整体采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 发布，完整协议见 [`LICENSE`](./LICENSE)。
* **对应源码归档（AGPL-3.0）**：便携包内附带 `LICENSE`、`NOTICE`、`SOURCE_CODE.txt`、`THIRD_PARTY_NOTICES.md`、`TRADEMARKS.md` 及 `licenses/` 目录。随同版本 Release 附件一并提供完整对应源码归档（含所需第三方组件源码、依赖锁文件及 [`BUILDING.md`](./BUILDING.md)）；若单组件或合集超过镜像平台单文件 100 MB 上限，将按组件拆分为多个独立归档并附带清单与校验值。
* **名称与标识**：**CitePeg**、**引锚** 及相关标识的合理使用与衍生版改名说明见 [`TRADEMARKS.md`](./TRADEMARKS.md)。
* **问题反馈与安全报告**：使用排错与 Bug 模板见 [`USER_GUIDE.md`](./USER_GUIDE.md)；发现安全漏洞请先阅读 [`SECURITY.md`](./SECURITY.md)；参与贡献请阅读 [`CONTRIBUTING.md`](./CONTRIBUTING.md)。

---

## English

### Overview

**CitePeg (引锚)** is a **local-first** academic writing and PDF evidence-anchoring workbench for Windows 10/11 (x64), released as free and open-source software under the **GNU AGPL-3.0**.

> **Not a one-click AI essay generator.**  
> CitePeg enforces *"evidence first, prose second"*: AI assistance must ground claims in your local PDFs with traceable Evidence IDs and dual page numbers, refuse when supporting evidence is insufficient, and stage all suggestions in an isolated **Draft Buffer** for explicit human review before anything enters your manuscript.

### Key Capabilities

* **Local PDF Evidence IDs & Dual Page Mapping**: Links every claim to a unique Evidence ID with both PDF physical page numbers and printed journal/book page numbers for fast, verbatim verification.
* **Explicit Refusal on Insufficient Evidence**: Declines to fabricate conclusions or citations when your imported PDFs lack supporting evidence.
* **Isolated Draft Buffer**: Keeps AI suggestions strictly separate from your manuscript until you review, edit, and explicitly adopt them.
* **Clean DOCX & CSL Export**: Formats in-text citations and bibliographies via standard CSL styles and exports clean `.docx` files.
* **Local SQLite & BYOK Privacy Boundary**: All projects and PDFs stay on your machine with zero telemetry or central backend. Bring Your Own API Key (protected via **Windows DPAPI**); selected text is only sent to the API provider you configure when you explicitly invoke an AI action.

### Download & Verification (Windows x64 Portable)

* **Package**: `CitePeg-v1.1.0-windows-x64-portable.zip` (`43.83 MB (45,962,641 Bytes)`, ~`89.74 MB` extracted)
* **SHA-256**: `ccd129ef2859e1b79a155e014803550bc347566e2c41662282aaadd62d73170f`
* **Official Download**: [GitHub Releases](https://github.com/starrydesk/citepeg/releases/tag/v1.1.0) *(Please download the portable ZIP above, not GitHub's auto-generated `Source code` archive.)*
* **Mainland China Official Mirror**: [GitCode (AtomGit) Releases](https://gitcode.com/starrydesk/citepeg/releases) *(direct download without login)*

Verify the checksum on Windows before extracting:

```powershell
certutil -hashfile CitePeg-v1.1.0-windows-x64-portable.zip SHA256
```

> **Unsigned Build Notice**: This is an unsigned personal open-source build. Download only from links listed on this repository or `https://starrydesk.github.io/citepeg/` and verify the SHA-256 hash. Windows SmartScreen may show a warning (`More info -> Run anyway`), while Windows 11 **Smart App Control** may block unsigned binaries with no bypass button. **Do not disable your system security protection**; you can inspect the source and build locally via `BUILDING.md`.

### Known Limitations (v1.1.0)

* **Text-selectable PDFs only**: Scanned image-only PDFs are not supported in v1.1.0 (no built-in OCR).
* **Windows x64 portable build**: Extract the entire ZIP into a normal writable folder before launching. Do not run directly inside an archive viewer or inside a cloud-synced folder.
* **Machine-bound API keys**: Because keys are encrypted with Windows DPAPI, moving the folder to another PC requires re-entering your API key.

### License, Corresponding Source & Trademarks

* Licensed under **GNU AGPL-3.0** — see [`LICENSE`](./LICENSE), [`NOTICE`](./NOTICE), [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md), and [`SOURCE_CODE.txt`](./SOURCE_CODE.txt).
* Complete corresponding source archives (including required third-party component sources, lock files, and [`BUILDING.md`](./BUILDING.md)) are published alongside each release.
* Name and branding guidelines are documented in [`TRADEMARKS.md`](./TRADEMARKS.md).
* For detailed onboarding, troubleshooting, backup/upgrade procedures, and the bug report template, see [`USER_GUIDE.md`](./USER_GUIDE.md) (in Chinese).

---

<sub>© 2026 starrydesk · Official site: <https://starrydesk.github.io/citepeg/></sub>
