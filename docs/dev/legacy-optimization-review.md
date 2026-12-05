# 其他模块优化点审查（只读，未修改）

- 审查日期：2026-12-05
- 治理依据：本地 `docs/PRINCIPLES.local.md`（v1）。新原则下“稳定获取优先、允许必要的
  反检测/挑战处理”已生效；本清单中与“只检测不绕过”相关的旧建议不再适用，已修复项会标注。
- 范围：`resolver.py`、`fulltext_oa.py`、`pdf_oa.py`、`assets.py`、`institutional.py`、
  `webvpn.py`、`identifiers.py`、`setup_env.py`、`models.py`、`errors.py`、
  `scripts/install.ps1`、`scripts/install.sh`、`skill/`、`README.md`、`.env.example`
- **除已标注“已修复/部分修复”的条目外，本清单只提出问题与建议，未修改对应模块。**
  行号基于当前工作树，后续编辑可能导致漂移。

审查重点是真实可复现的问题；严重度按“是否会导致错误结果/数据丢失/安全风险”排序。
其中第 1、2、3、7、15 项已由主 Agent 对照代码复核；其余来自只读审查，建议人工确认后
再排期。

---

## High

### 1. `--sections` 过滤可能返回空正文却报告成功

- 位置：`src/scu_lit/pdf_oa.py:170-199`、`src/scu_lit/fulltext_oa.py:305-308,368-372`、
  `src/scu_lit/cli.py:162-164,225`
- 问题：章节过滤只匹配“章节标题”。PDF 的 `_split_markdown_sections()` 在常见
  `pymupdf4llm` 输出上只会得到一个 `"Document Start"` 段，因此 `--sections Methods`
  会得到 `section_count: 0`、空字符串；CLI 在目标 `.md` 不存在时仍会写入 0 字节文件并
  返回 `ok: true`。JATS 路径下 `content` 只返回标题+摘要，但磁盘上写的是全文，二者
  不一致。
- 建议：返回 `matched_sections` / `matched: 0`；零匹配时回退全文或报可诊断错误，
  绝不写空文件；统一 `content` 与落盘文件语义。
- 类别：正确性

### 2. `install_global_skill` 会递归删除用户已有目录

- 状态：**已修复（2026-12-05）**。
- 位置：`src/scu_lit/setup_env.py`（安装/卸载逻辑）
- 修复：安装时写入 `.scu-lit-install.json` 标记；遇到无标记目录先重命名为
  `*.backup-<时间戳>`，不删除；`uninstall` 只删除带标记的副本，并返回 `skipped` 列表。
- 原问题：旧实现直接 `shutil.rmtree()`，会静默删除用户手写/手改的同名 skill。
- 类别：安全/数据丢失

### 3. 一次网络抖动会把 WebVPN 域名“拉黑” 7 天

- 位置：`src/scu_lit/webvpn.py:147-171`、`src/scu_lit/resolver.py:516-529`
- 问题：`except httpx.HTTPError: allowed = False`，随后把 `allowed: False` 写入 ACL
  缓存，TTL 为 7 天；一次 DNS/TLS/超时就会让白名单出版商降级到 CARSI。`resolver` 还会
  输出“未在白名单（HTTP 403）”，与真实原因不符。`force_refresh` 参数没有任何调用方，
  只能删缓存文件恢复。另外 `allowed = status != 403 and status < 500` 会把 401/404/429
  也当成“允许”。
- 建议：只缓存确定性结果（200/3xx/403），记录 `reason`；网络异常用短 TTL（如 5 分钟）
  或不缓存；增加 `litget doctor --refresh-acl`/`--refresh` 入口；区分 401/404/429。
- 类别：正确性/稳定性

---

## Medium

### 4. OA 下载失败证据被收集后丢弃

- 位置：`src/scu_lit/pdf_oa.py:69-116`；`assets.py:229-232,136-138`；`fulltext_oa.py` 调用方
- 问题：`download_oa_pdf()` 构造了 `attempts` 列表，但失败时只 `return None`，上层无法
  区分 404、HTML 付费墙、损坏 PDF、超时。Tier 2 可能因此触发一次不必要的登录。多处
  `except Exception: pass` 把解析回归也吞掉了。
- 建议：返回/抛出结构化 `OaDownloadFailed(attempts)`，在 JSON 中暴露 `oa_attempts`；
  收窄宽泛异常并记录 `warnings`。
- 类别：稳定性/可观测性

### 5. 下载无大小上限，整包读入内存后再校验

- 位置：`src/scu_lit/pdf_oa.py:74-80`；`institutional.py:281-289,400-403`；
  `assets.py:358-364`
- 问题：`resp.content` / `await resp.body()` 先把任意大小的响应读入内存，再
  `validate_pdf_bytes`；重定向到超大文件或流式端点可能耗尽内存。
- 建议：流式读取并设置字节上限（如 PDF 60 MB、图片 20 MB），超限即中止；优先检查
  `Content-Length`。
- 类别：稳定性/安全

### 6. 不可信页面的重定向可造成 SSRF 与请求放大

- 位置：`src/scu_lit/institutional.py:194-208,280-299`
- 问题：`_html_redirect_targets()` 接受页面里任意 `http(s)` URL（iframe/JS/meta/a），
  包括 `127.0.0.1`、`169.254.169.254`；`_http_try_pdf()` 还会递归展开最多 4 个目标、
  深度 2，并对每个候选做 WebVPN/原始两种路由，单页最多可产生数十次请求。
- 建议：限制跳转目标为同注册域/同主机；拒绝私有/回环/链路本地地址；为单次调用设置
  共享请求预算与深度上限。
- 类别：安全/性能

### 7. 缺少浏览器时退出码是 5，而不是文档承诺的 4

- 位置：`src/scu_lit/institutional.py:122-140`、`src/scu_lit/cli.py:578-614`、
  `skill/literature-retrieval/SKILL.md:94-95`
- 问题：`run_engines()` 捕获 `BrowserUnavailableError` 后继续尝试；如果浏览器是唯一
  可用引擎，最终抛 `EngineFailure`，CLI 映射为 `kind: service` / 退出码 5。文档中的
  `browser_unavailable` / 退出码 4 只在 `litget open` 路径可达。
- 建议：当所有非浏览器引擎都失败、且唯一失败原因是缺浏览器时，重新抛出
  `BrowserUnavailableError`；或在 `EngineFailure` 中保留 `browser_missing` 标记。
- 类别：正确性/文档一致性

### 8. 浏览器 PDF 响应捕获存在竞态

- 位置：`src/scu_lit/institutional.py:402-424`
- 问题：`page.on("response", _on_response)` 注册的是 `async def` 处理器；Playwright
  事件发射器用 `ensure_future` 调度，不会等待。`await page.wait_for_timeout(1500)` 后
  立即读 `captured`，可能 `resp.body()` 还没完成，导致明明下载成功却报“未找到 PDF”。
- 建议：用 `asyncio.Event` 在处理器里 `set()`，在读取 `captured` 前
  `await asyncio.wait_for(event.wait(), timeout)`；或改为在 `goto` 返回的 response 上
  直接处理。
- 类别：稳定性

### 9. PDF 下载按钮探测可能挂起数分钟

- 位置：`src/scu_lit/institutional.py:359-391`
- 问题：7 个 selector 各自 `page.expect_download(timeout=browser_timeout)`（默认 45 秒）
  包在 `except Exception: continue` 中；某个 selector 不触发下载就会烧掉完整超时，最坏
  约 5 分钟，而且页面状态已被改变，后续 selector 更容易失败。
- 建议：设置总 deadline；只捕获 `TimeoutError`；在点击前后校验 URL/下载事件；把
  selector 探测放到独立 page/context 中。
- 类别：性能/稳定性

### 10. 资源下载失败时仍可能返回 `ok: true` 且无失败详情

- 位置：`src/scu_lit/assets.py:413-432`
- 问题：`except EngineFailure: pass` 丢弃 `run_engines()` 聚合的错误。若失败发生在
  逐项下载之前（无目标 URL、gate、缺浏览器、认证问题），结果是
  `requested_count: N, downloaded: [], failed: []`，调用方无法判断原因。
- 建议：把 engine failure message/原因写入结果（如 `engine_errors`），并让
  `failed` 至少包含全局失败项。
- 类别：正确性/可观测性

### 11. `litget assets --probe` 可能触发交互式登录

- 位置：`src/scu_lit/assets.py:246-261`
- 问题：机构 DOM 探测调用 `run_with_scu_auth_retry()`，在 `auto_login` 默认开启时会
  走 `ensure_scu_session()`，可能直接发起登录；这与 skill 中“probe 应零重下载/快速”
  的定位冲突，Agent 调用时可能意外阻塞或弹出验证码。
- 建议：probe 默认不触发登录；仅在 `--force-institution` 或显式
  `--auto-login` 时登录，否则返回 `probe_deferred: auth_required` 及候选 URL。
- 类别：UX/文档一致性

### 12. 资源文件没有内容级校验

- 位置：`src/scu_lit/assets.py:328-339`
- 问题：`_is_asset()` 只要求 200、长度 > 256、Content-Type 不是 `text/html`；JSON/XML
  错误页会被当成图片保存，扩展名取自 URL path，可能写入 `.exe`/`.svg` 等非预期类型。
- 建议：按 `kind` 做 magic-byte/allowlist 校验（JPEG/PNG/TIFF/PDF/ZIP），限制大小，
  扩展名以 MIME 与 magic 为准而非 URL。
- 类别：安全/稳定性

---

## Low

### 13. 元数据抓取静默降级

- 位置：`src/scu_lit/resolver.py:67-75`
- 问题：`_fetch_json()` 吞掉所有 `HTTPError`/`ValueError`，无法区分“API 不可用”和
  “确实没有记录”。
- 建议：返回每源状态/错误，在 `sources` 或 `warnings` 中暴露。
- 类别：可观测性

### 14. ACL 缓存条目类型未校验

- 位置：`src/scu_lit/webvpn.py:147-152`
- 问题：手改或旧版 `acl_cache.json` 中条目不是 dict 时，`entry.get(...)` 抛
  `AttributeError`，`litget info` 直接失败。
- 建议：`if not isinstance(entry, dict): continue`。
- 类别：稳定性

### 15. Tier 选择存在运算符优先级 bug

- 位置：`src/scu_lit/resolver.py:534`
- 问题：`meta.pmcid or (meta.in_pmc or meta.in_epmc) and meta.is_oa` 实际等价于
  `pmcid or ((in_pmc or in_epmc) and is_oa)`；任何有 PMCID 但被 embargo、非 OA 的文章
  也会被推荐为 `pmc_jats`。
- 建议：改为 `meta.pmcid and meta.is_oa`（或按产品语义加括号并测试）。
- 类别：正确性

### 16. PDF outline 结构不完整

- 位置：`src/scu_lit/pdf_oa.py:119-136,151-157`
- 问题：`pymupdf4llm` 输出 `<!-- Page N -->` 标记，但 `_split_markdown_sections()` 只按
  `#` 标题切分；对没有 Markdown 标题的典型 PDF，`--outline` 只返回一个
  “Document Start”。注释声称支持 page markers，实际未实现。
- 建议：同时按 `<!-- Page N -->` 切分，或在 outline 中把页作为一级条目。
- 类别：正确性/UX

### 17. 标识符/文件名的边界情况

- 位置：`src/scu_lit/identifiers.py:11,21-36`
- 问题：旧式 Wiley DOI（如 `10.1002/(SICI)...`）会在 `<` 处被截断；
  `make_safe_slug()` 可能返回 Windows 设备名（`CON`、`com1` 等），导致 `open()` 失败或
  挂起。
- 建议：放宽 DOI 字符集并只去掉成对/尾部标点；对保留设备名加前缀（如 `_CON`）；补
  单元测试。
- 类别：正确性

### 18. PDF 写入非原子

- 位置：`src/scu_lit/pdf_oa.py:92,104`；`institutional.py:221-230`
- 问题：多个 `litget pdf` 并发写同一 slug 时可能交错，生成“能通过校验但内容混合”的
  文件。
- 建议：写 `*.tmp` 后 `os.replace()`；并发下载同一目标时加文件锁。
- 类别：稳定性

### 19. 表格转换死分支 / outline 忽略 max_chars

- 位置：`src/scu_lit/fulltext_oa.py:64-104,320-331`
- 问题：`header_row_count` 的 `if/else` 两个分支相同，多行 `<thead>` 会被当数据；
  outline 模式完全忽略 `max_chars`，大文档 outline 仍可能超长。
- 建议：删除死分支或实现真正的表头行数；outline 也应用字符预算。
- 类别：可维护性

### 20. 安装脚本与一键安装的安全/失败语义

- 状态：**部分修复（2026-12-05）**。
- 位置：`scripts/install.ps1`、`scripts/install.sh`、`scripts/update.ps1`、`scripts/update.sh`
- 已修复：找不到 `litget` 时改为 `exit 1`；新增更新脚本，用 `uv tool install --force`
  重建环境并清理旧依赖；安装默认包含 `[ocr]`，新增 `--skip-init/--no-init`。
- 仍待处理：一键安装仍使用未固定版本的 `git+https://…/scu-lit.git` 与
  `paper-search-mcp`；供应链可复现性仍需固定 tag/commit 与版本。
- 类别：安全/可靠性

### 21. 文档与实现不一致

- 位置：`README.md:190-197`、`.env.example:16-22`、
  `skill/literature-retrieval/references/cli-and-publishers.md:21`
- 问题：
  - README 环境变量表漏了 `.env.example` 中的 `LITGET_OUTPUT_DIR`、
    `LITGET_HTTP_TIMEOUT`、`LITGET_BROWSER_TIMEOUT`、`LITGET_LOGIN_TIMEOUT`；
    `.env.example` 又漏了 `LITGET_GUI`；
  - skill reference 把 `auto` 描述为“HTTP first, browser fallback”，但 CARSI 与
    `--headed` 实际是 browser-first（`institutional.py:111-119`）。
- 建议：以 `.env.example` 为单一事实源同步 README；在 skill reference 中写清
  `auto` 在 WebVPN/CARSI 下的不同顺序。
- 类别：文档

---

## 附：本次已修复、不属于上述清单的问题

- `FileLock` 跨线程未释放：`asyncio.to_thread(lock.acquire)` 在 worker 线程获取，
  事件循环线程 `release` 因 `thread_local=True` 无效，导致登录锁残留、后续请求超时。
  已在 `auth.py` 与 `browser_auth.py` 中改为 `thread_local=False` 并增加锁超时错误。
- 自动登录缺少非交互凭据入口、失败后无限重试、错误原因不可机读：已在
  `auth.py`/`terminal_auth.py`/`credentials.py`/`cli.py` 中补 `auth save`、
  `--password-stdin`、`--save/--no-save`、失败冷却与 `reason` 字段。
