# 参与贡献 / Contributing to CitePeg · 引锚

欢迎通过提交 Issue、完善文档、补充测试用例或提交 Pull Request 来一起改进 **CitePeg · 引锚**。

---

## 1. 提交前请先确认方向

CitePeg · 引锚的核心原则是 **「先有证据，再落正文」** 与 **「本地优先」**：

* 欢迎：PDF 解析与双页码准确性改进、证据检索与拒答质量提升、CSL 引用与 DOCX 导出修复、数据安全/备份健壮性增强、文档与易用性优化。
* 暂不接受：脱离本地文献证据的“一键代写论文”功能、强制联网账号体系或任何第三方统计追踪 SDK。

对较大改动（如新增数据库表结构、更换核心依赖），建议先开一个 Issue 讨论方案再动手。

## 2. 本地开发与必跑检查

环境配置与启动命令见 [`BUILDING.md`](./BUILDING.md)。提交 Pull Request 前，请确保以下检查全部通过：

```powershell
# 前端类型检查
.\frontend\node_modules\.bin\tsc.cmd -p frontend\tsconfig.json --noEmit

# 后端与全链路回归测试
node scripts/verify_m3a_e2e.mjs
node scripts/verify_m4_e2e.mjs
```

同时请遵守以下底线：
* 不要提交你的真实 API Key、私人论文 PDF、个人用户名硬编码路径或测试产生的临时数据库文件。
* 若新增了第三方依赖或 `.csl` 样式文件，请务必核对协议是否与 **GNU AGPL-3.0** 兼容，并同步更新 `THIRD_PARTY_NOTICES.md`。

## 3. 贡献许可约定（Inbound = Outbound）

向本仓库提交 Pull Request、补丁或其他贡献，即表示你确认：
1. 你有权提交该部分代码或文档；
2. 你同意你的贡献依照本项目相同的 **GNU Affero General Public License v3.0 (GNU AGPL-3.0)** 协议授权与分发，并且本项目维护者可以依据该协议将其整合进官方版本及衍生构建中（除非你在贡献中对特定独立数据文件另有兼容许可声明并获维护者明确同意）。
