# 第三方开源组件与许可声明 / Third-Party Open Source Notices

**CitePeg · 引锚（v1.0.0）** 整体基于 **GNU AGPL-3.0** 协议发布，并使用或内置了下列第三方开源软件、原生运行时及引文样式数据文件。各组件均保留其原始版权与许可声明；完整的常用开源协议文本随附于本仓库与便携包的 `licenses/` 目录中。

---

## 1. 强/弱传染性协议与重点组件声明

### 1.1 PyMuPDF & MuPDF（GNU AGPL-3.0）
* **版本**：`PyMuPDF 1.28.2` · 底层 `MuPDF 1.28.2`
* **版权方**：Artifex Software, Inc.
* **许可证**：Dual Licensed — **GNU Affero General Public License v3.0 (GNU AGPL-3.0)** or Artifex Commercial License
* **本项目选用协议**：**GNU AGPL-3.0**
* **对应源码**：随同版本 Release 附件一并提供（详见 `SOURCE_CODE.txt`）。

### 1.2 citeproc-js（npm 包名：`citeproc`）（CPAL-1.0-or-later OR GNU AGPL-3.0-or-later）
* **版本**：`citeproc 2.5.0`
* **作者 / 维护者**：Michael McMillan（npm 封装）、Frank Bennett（上游作者）
* **实查上游 `LICENSE` 版权与许可原文**：
  > `Copyright (c) 2009-2019 Frank Bennett`  
  > `This program is free software: you can redistribute it and/or modify it under EITHER`  
  > `* the terms of the Common Public Attribution License (CPAL) as published by the Open Source Initiative, either version 1 of the CPAL, or (at your option) any later version; OR`  
  > `* the terms of the GNU Affero General Public License (AGPL) as published by the Free Software Foundation, either version 3 of the AGPL, or (at your option) any later version.`
* **核查备注**：上游 `package.json` 中的 `"license"` 字段存在笔误（写作 `"CPAL-1.0 OR AGPL-1.0"`），实际以包内 `LICENSE` 文件正文为准。**CitePeg · 引锚选择按 GNU AGPL-3.0 条款使用与分发本组件**，与整包协议保持一致。

### 1.3 certifi（MPL-2.0）
* **版本**：`2026.11.20`
* **许可证**：Mozilla Public License 2.0 (`MPL-2.0`)
* **说明**：CitePeg 未修改 `certifi` 源码；根据 MPL-2.0 第 3.2 条，其源码可从对应源码归档或上游仓库 <https://github.com/certifi/python-certifi> 获取。

### 1.4 内置 CSL 引文样式与 Locale 语言文件（CC BY-SA 3.0）

下列引文样式（`.csl`）与本地化语言文件（`.xml`）为独立的数据定义文件，采用 **Creative Commons Attribution-ShareAlike 3.0 Unported（CC BY-SA 3.0）** 协议（<http://creativecommons.org/licenses/by-sa/3.0/>）授权，源自 Citation Style Language（CSL）社区项目。若你修改并再分发这些样式或语言文件，请同样保留署名并以 CC BY-SA 3.0（或兼容的后续版本）共享：

| 仓库路径 | 样式 / 语言名称 | 原作者 / 译者署名 | 许可证 |
| :--- | :--- | :--- | :--- |
| `frontend/src/citation/csl/gb7714-2025-numeric.csl` | `GB/T 7714—2025（顺序编码，双语）` | Author: `Zeping Lee <zepinglee@gmail.com>` | CC BY-SA 3.0 |
| `frontend/src/citation/csl/apa.csl` | `APA Style 7th edition` | Authors: `Brenton M. Wiernik`, `Andrew Dunning`; Contributor: `Jay Pfaffman` | CC BY-SA 3.0 |
| `frontend/src/citation/locales/locales-en-US.xml` | `en-US` locale | Translators: `Andrew Dunning`, `Sebastian Karcher`, `Rintze M. Zelle`, `Denis Meier`, `Brenton M. Wiernik` | CC BY-SA 3.0 |
| `frontend/src/citation/locales/locales-zh-CN.xml` | `zh-CN` locale | Translators: `rongls`, `sati-bodhi`, `Heromyth`, `Zeping Lee`, `韩小土`, `韩敏义` | CC BY-SA 3.0 |

---

## 2. Python 后端运行时依赖清单（锁定于 v1.0.0）

* **Python 运行时**：CPython `3.12.10` (`MSC v.1943 64 bit (AMD64)`) — **PSF-2.0**

| 包名 | 精确版本 | 许可证 |
| :--- | :--- | :--- |
| `fastapi` | `0.168.5` | MIT |
| `uvicorn` | `0.58.0` | BSD-3-Clause |
| `starlette` | `1.11.2` | BSD-3-Clause |
| `pydantic` | `2.14.4` | MIT |
| `pydantic_core` | `2.50.5` | MIT |
| `SQLAlchemy` | `2.0.59` | MIT |
| `greenlet` | `3.5.6` | MIT AND PSF-2.0 |
| `pymupdf` | `1.28.2` | GNU AGPL-3.0 (or Artifex Commercial; elected GNU AGPL-3.0) |
| `jieba` | `0.42.1` | MIT |
| `python-docx` | `1.2.0` | MIT |
| `lxml` | `6.2.1` | BSD-3-Clause |
| `markdown-it-py` | `3.0.0` | MIT |
| `mdurl` | `0.1.2` | MIT |
| `httpx` | `0.29.0` | BSD-3-Clause |
| `httpcore` | `1.0.9` | BSD-3-Clause |
| `h11` | `0.16.0` | MIT |
| `anyio` | `4.16.0` | MIT |
| `idna` | `3.22` | BSD-3-Clause |
| `certifi` | `2026.11.20` | MPL-2.0 |
| `python-multipart` | `0.0.37` | Apache-2.0 |
| `click` | `8.5.1` | BSD-3-Clause |
| `annotated-doc` | `0.0.7` | MIT |
| `annotated-types` | `0.8.0` | MIT |
| `opentelemetry-api` | `1.46.2` | Apache-2.0 |
| `typing_extensions` | `4.16.0` | PSF-2.0 |
| `typing-inspection` | `0.4.5` | MIT |

---

## 3. 前端运行时依赖清单（打包进入 `frontend/dist`）

| 包名 | 精确版本 | 许可证 | 作者 / 版权方 |
| :--- | :--- | :--- | :--- |
| `react` | `19.3.1` | MIT | Meta Platforms, Inc. |
| `react-dom` | `19.3.1` | MIT | Meta Platforms, Inc. |
| `codemirror` | `6.0.2` | MIT | Marijn Haverbeke |
| `@codemirror/commands` | `6.11.2` | MIT | Marijn Haverbeke |
| `@codemirror/lang-markdown` | `6.5.3` | MIT | Marijn Haverbeke |
| `@codemirror/state` | `6.7.6` | MIT | Marijn Haverbeke |
| `@codemirror/view` | `6.44.5` | MIT | Marijn Haverbeke |
| `citeproc` | `2.5.0` | CPAL-1.0-or-later OR GNU AGPL-3.0-or-later（选用 GNU AGPL-3.0） | Frank Bennett / Michael McMillan |
| `katex` | `0.19.2` | MIT | KaTeX contributors |

*(上述包的间接传递依赖均精确锁定于 `frontend/package-lock.json` 中，可随源码完整核查。)*

---

## 4. 便携包随附原生二进制与系统动态库（`_internal/`）

Windows x64 便携版（`CitePeg.exe` + `_internal/`）包含以下原生动态链接库与扩展模块：

| 类别 | 包含文件 | 来源与许可证 |
| :--- | :--- | :--- |
| **PyInstaller 启动器** | `CitePeg.exe`（内嵌 PyInstaller bootloader） | PyInstaller `6.22.3` — GPL-2.0-or-later with Bootloader Exception |
| **CPython 运行时与标准库扩展** | `python3.dll`, `python312.dll`, `_asyncio.pyd`, `_bz2.pyd`, `_ctypes.pyd`, `_decimal.pyd`, `_hashlib.pyd`, `_lzma.pyd`, `_multiprocessing.pyd`, `_overlapped.pyd`, `_queue.pyd`, `_socket.pyd`, `_sqlite3.pyd`, `_ssl.pyd`, `_uuid.pyd`, `_wmi.pyd`, `_zoneinfo.pyd`, `pyexpat.pyd`, `select.pyd`, `unicodedata.pyd` | Python Software Foundation (`Python 3.12.10`) — PSF-2.0 |
| **PyMuPDF / MuPDF 原生引擎** | `_internal\pymupdf\mupdfcpp64.dll`, `_mupdf.pyd`, `_extra.pyd` | Artifex Software, Inc. (`1.28.2`) — GNU AGPL-3.0 |
| **OpenSSL** | `libcrypto-3.dll`, `libssl-3.dll`（随 CPython 3.12 Windows 官方发行版附带） | OpenSSL Project — Apache-2.0 |
| **libffi** | `libffi-8.dll`（随 CPython 3.12 Windows 官方发行版附带） | libffi contributors — MIT |
| **SQLite** | `sqlite3.dll`（随 CPython 3.12 Windows 官方发行版附带） | SQLite Consortium — Public Domain |
| **Python 第三方原生扩展** | `greenlet\_greenlet.cp312-win_amd64.pyd`, `lxml\*.pyd`, `pydantic_core\_pydantic_core.cp312-win_amd64.pyd`, `sqlalchemy\cyextension\*.pyd` | 见第 2 节对应组件协议（MIT / PSF-2.0 / BSD-3-Clause） |
| **Microsoft Visual C++ 运行时** | `MSVCP140.dll`, `VCRUNTIME140.dll`, `VCRUNTIME140_1.dll` | Microsoft Corporation — Visual C++ Redistributable（依据 GNU AGPL-3.0 第 1 条属于 System Libraries 例外范围） |

---

## 5. 构建期工具清单（不随前端产物分发）

* **Python 构建期**：`pyinstaller` `6.22.3`（GPL-2.0-or-later with Bootloader Exception）、`pyinstaller-hooks-contrib` `2026.11`（Apache-2.0 OR GPL-2.0-or-later）、`altgraph` `0.17.5`（MIT）、`pefile` `2024.8.26`（MIT）、`packaging` `26.4`（Apache-2.0 OR BSD-2-Clause）、`pywin32-ctypes` `0.2.3`（BSD-3-Clause）、`setuptools` `84.2.1`（MIT）、`pip` `25.0.1`（MIT）
* **前端构建期**：Node.js `v26.13.1`（MIT）、`vite` `8.4.6`（MIT）、`@vitejs/plugin-react` `6.4.0`（MIT）、`typescript` `7.1.2`（Apache-2.0）、`@types/katex` `0.16.8` / `@types/node` `26.6.12` / `@types/react` `19.3.4` / `@types/react-dom` `19.3.0`（MIT）

---

如发现本清单存在任何署名遗漏或版本偏差，欢迎通过 <https://github.com/starrydesk/citepeg/issues> 提醒我们及时修正。
