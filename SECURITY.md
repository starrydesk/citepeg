# 安全策略与漏洞报告 / Security Policy

## 支持的版本

| 版本 | 安全修复支持 |
| :--- | :--- |
| `v1.0.x` | 支持（当前维护版本） |

## 本项目的安全边界

* **本地优先**：CitePeg · 引锚不设中心业务服务器，项目文献与文稿保存在本机 `%LOCALAPPDATA%\CitePeg`。
* **BYOK 密钥保护**：自备 API Key 使用 Windows DPAPI 绑定本机与当前 Windows 用户加密存储，不会写入项目导出 ZIP。
* **未签名开源构建**：个人免费开源构建暂未购买商业代码签名证书。请务必仅从官方仓库、官方 GitCode（AtomGit）镜像或官网 `https://starrydesk.github.io/citepeg/` 下载，并先使用 `certutil -hashfile ... SHA256` 核对校验值。

## 如何报告安全漏洞

如果你发现了可能影响用户数据安全或本机安全的漏洞（例如：Zip Slip 绕过、SQLite/XSS 注入、API Key 泄露、本地服务鉴权绕过等）：

1. **请勿直接在公开 Issues 中发布可利用的漏洞细节或 PoC。**
2. 请优先使用 GitHub 仓库的 **Private Vulnerability Reporting**（路径：仓库顶部 **Security** 标签 → **Advisories** → **Report a vulnerability**）私密提交。
3. 报告中请尽量包含：受影响版本号、复现步骤、影响范围，以及建议修复思路（如有）；提交前请先脱敏个人密钥与真实路径。

作为个人学生维护的开源项目，我会尽量在 **7 个工作日内**确认收到并与你同步排查进展，待修复版本发布后再统一公开致谢与说明。
