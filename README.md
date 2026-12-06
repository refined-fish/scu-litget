# scu-litget

`scu-litget` 是一个面向 AI Agent 与科研命令行工作流的四川大学机构学术文献分层获取工具：给定具体的目标文献 URL、DOI、PMID、PMCID 或 Elsevier PII，通过四川大学机构权限通道（WebVPN / CARSI）按三层渐进方式获取题录路由卡、结构化全文切片、原版 PDF、高清图表与补充材料。

> 本工具专为需要机构订阅权限的非公开文献设计；对于已知开放获取（Open Access）的公开文献，建议优先使用轻量公开接口以减少不必要的等待开销。架构设计见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 环境要求与安装

### 前置环境
- **操作系统**：Windows 10/11 x64 或 Linux x64（支持桌面环境与无桌面 SSH 服务器）
- **通用底座**：宿主已安装 `Python 3.11~3.13`（或全局 `uv`）；Linux 无头服务器需具备基础 Chromium 系统动态库与字体（缺失时 `scu-litget doctor` 会给出精确安装命令）。项目专属依赖包与浏览器内核由主程序自动隔离托管至单一私有目录（Windows `%LOCALAPPDATA%\scu-litget`，Linux `~/.scu-litget`）。

### 单行安装引导

```powershell
# Windows PowerShell
irm https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.ps1 | iex

# Linux
curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.sh | bash
```

本地源码仓库构建并安装：

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Local

# Linux
bash ./scripts/install.sh --local
```

---

## 初始化与认证管理

```powershell
# 交互式初始化（校验前置环境、准备私有运行时、部署全局 Skill 并加密录入川大凭据）
scu-litget init

# 暂时跳过凭据录入（下次交互启动时会自动提醒重入）
scu-litget init --skip

# 非交互管道安全录入凭据（严禁命令行参数明文传密）
$pwd | scu-litget init --username 2024xxxxxx --password-stdin

# 查看会话状态 / 尝试无损续期 / 手动终端登录 / 退出会话
scu-litget auth status --renew --compact
scu-litget auth login
scu-litget auth logout --forget --compact
```

---

## 三层渐进使用方法

所有业务与诊断命令向 `stdout` 输出纯净 UTF-8 JSON（加 `--compact` 输出单行 JSON），日志与提示输出至 `stderr`。涉及浏览器会话的命令共享互斥锁，请串行调用。

```powershell
# [L1] 元数据、摘要、资源概览与通道路由卡（毫秒级缓存复用）
scu-litget info "10.1038/s41586-024-07487-w" --compact

# [L2] 全文转换缓存与按需切片（默认返回章节大纲与 1-based 行号区间）
scu-litget text "10.1038/s41586-024-07487-w" --compact
scu-litget text "10.1038/s41586-024-07487-w" --lines 120:260 --compact
scu-litget text "10.1038/s41586-024-07487-w" --sections "Methods,Discussion" --max-chars 20000 --compact

# [L3] 资产句柄探测与指定路径导出（仅缓存句柄清单，不缓存重型二进制文件）
scu-litget assets "10.1038/s41586-024-07487-w" --compact
scu-litget assets "10.1038/s41586-024-07487-w" --download --ids "fig-1,supp-1" -o .\downloads --compact
scu-litget pdf "10.1038/s41586-024-07487-w" -o .\downloads --compact

# 强制刷新本地缓存（适用于 info / text / assets / pdf）
scu-litget text "10.1038/s41586-024-07487-w" --refresh --compact

# 桌面环境打开可见浏览器窗口完成首次 CARSI 机构确认或人工访问验证
scu-litget open "10.1126/science.add4639" --carsi
```

---

## 运维、缓存、升级与卸载

```powershell
# 环境与会话全面自检
scu-litget doctor --compact

# 查看或清空本地文献元数据/全文缓存（默认上限 500 MB 自动 LRU 淘汰）
scu-litget cache status --compact
scu-litget cache clean --compact

# 增量升级组件与同步 Skill（若有任务正在运行会提示等待结束后再更新）
scu-litget upgrade
scu-litget upgrade --local .

# 彻底卸载（终止受管进程、按 manifest.json 精准清除外部 Skill 与 PATH 配置、彻底删除内部根目录）
scu-litget uninstall
```

配置示例见 [config.example.json](config.example.json)，可选环境变量覆盖见 [.env.example](.env.example)。
