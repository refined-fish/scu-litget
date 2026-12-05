# 浏览器 / 文献获取引擎评估与决策

- 评估日期：2026-12-05
- 适用版本：`scu-lit` 0.3.x（`litget`）
- 治理依据：本地 `docs/PRINCIPLES.local.md`（v1，仅本地、仅人工授权修改）。本文件是受版本控制的技术评估，**不能覆盖**该治理文件。
- 结论：**默认保留 Playwright 作为基础引擎；重负载只选一个：优先 CloakBrowser（单组件、更轻），没有 license 时用 FlareSolverr 兼容服务。二者不需要同时配置。**

---

## 1. 结论摘要

1. **出版商样本表明 Cloudflare 是主要失败点。** 2026-12-05 对 14 个主要出版商页面做单次 HTTP 抽样：NEJM、PNAS、Science、OUP、ACS、Wiley、T&F、BMJ、JAMA、ScienceDirect 均返回 `403` / `cf-mitigated: challenge`；IEEE 返回 `202`（CloudFront 挑战）；只有 Springer、Nature 直接 `200`；SAGE 连接超时。机构订阅本身有效，失败发生在“自动化浏览器能否通过挑战页”。
2. **Playwright 单独不够。** 本机 Edge 158 + 加固后的 Playwright：无头访问上述 Cloudflare 页面全部 403；headed 模式只让 NEJM 渲染出文章标题，PNAS 仍是 Cloudflare 错误页。Patchright（CDP 补丁版 Playwright）在无头/headed 下同样全部 403。说明“只改 UA/视口”不足以稳定通过。
3. **如果只选一个：CloakBrowser 更轻、更省心。** 它是单个 Playwright 兼容浏览器（约 200 MB 二进制），
   自己完成挑战和 PDF 下载，不存在“求解器浏览器 → 另一个浏览器”的 cookie/TLS/UA 交接问题；代价是需要
   license key（免费 key 需邮箱，限 1 并发）。FlareSolverr 是 MIT/无 key 的替代方案，但需要额外服务 +
   Chrome，且只提供 clearance cookies，交给 Playwright 下载时仍有小概率指纹不匹配。
4. **Playwright 仍是 API/下载层。** 选 CloakBrowser 时，Playwright Python 包仍被它用作驱动协议，
   但**不需要标准 Playwright Chromium 浏览器**；选 FlareSolverr 时，Playwright 仍是实际抓取/下载引擎。
   “是否需要 Playwright”取决于你指的是 Python 库（需要）还是标准浏览器二进制（CloakBrowser 后端不需要）。
5. **不选 Camoufox 作为默认。** 它是 Firefox 内核，出版商页面/PDF 工具链以 Chromium 为主；评估时官方
   Windows 资源约 **1.32 GB**，安装与下载成本过高。它的 C++ 指纹仿真能力很强，可作为未来可选项。
6. **登录验证码另行解决。** 已接入本地 `ddddocr`（可选依赖）识别 SCU IDaaS 图形验证码；样本 4/4 目视核对正确。
   OCR 失败自动回退人工，不阻塞安装。

---

## 2. 出版商样本（2026-12-05）

方法：普通桌面 UA、跟随重定向、12 秒超时、每个域名一次请求；记录 HTTP 状态、`server`/`cf-mitigated`/`cf-ray` 等头、标题和页面挑战标记。另对 NEJM / ScienceDirect / Wiley / T&F / OUP 的 **机构登录页** 做了同样抽样，均返回 `403` + `cf-mitigated: challenge`（ScienceDirect 标题为 `ScienceDirect`，其余为 `Just a moment...`）。仅用于选型，不进行批量抓取。

| 出版商 | 样本 | 观察 |
| :--- | :--- | :--- |
| ScienceDirect (Elsevier) | 文章页 | `403`，Cloudflare，标题 `ScienceDirect` |
| Wiley | 文章页 | `403`，`cf-mitigated: challenge`，`Just a moment...` |
| Taylor & Francis | 文章页 | `403`，Cloudflare challenge |
| SAGE | 文章页 | 连接超时（未完成抽样） |
| ACS | 文章页 | `403`，Cloudflare challenge |
| IEEE Xplore | 文档页 | `202`，CloudFront，疑似挑战/边缘处理 |
| JAMA | 文章页 | `403`，Cloudflare challenge |
| OUP | 文章页 | `403`，Cloudflare challenge |
| NEJM | 文章页 | `403`，Cloudflare challenge |
| Science/AAAS | 文章页 | `403`，Cloudflare challenge |
| BMJ | 文章页 | `403`，Cloudflare challenge |
| PNAS | 文章页 | `403`，Cloudflare challenge |
| Springer Nature Link | 文章页 | `200`（未触发挑战） |
| Nature | 文章页 | `200`（未触发挑战） |

浏览器复测：

| 引擎 | 模式 | 结果 |
| :--- | :--- | :--- |
| Playwright + 系统 Edge 158（本项目加固） | headless | NEJM/PNAS/ScienceDirect 均 403 / challenge |
| Playwright + 系统 Edge 158（本项目加固） | headed | NEJM 渲染出文章标题；PNAS 仍 403 challenge |
| Patchright 1.64 + 系统 Edge | headless | NEJM/PNAS/Science/OUP 等 403 |
| Patchright 1.64 + 系统 Edge | headed | 同上，仍 403 |

结论：Cloudflare 不是“换个 UA”能解决的问题；需要真正的挑战求解服务或具备 C++ 级指纹修改的隐身浏览器。

---

## 3. 候选方案

### 3.1 FlareSolverr（推荐作为挑战求解模块）

来源：<https://github.com/FlareSolverr/FlareSolverr>；最新 release v3.5.2（2026-09-12）。

- 工作方式：本地 HTTP 服务（默认 `127.0.0.1:8191`），用 Selenium + undetected-chromedriver 打开目标页，等待 Cloudflare/DDoS-GUARD 挑战，返回 HTML、cookies、UA。
- 优点：专门解决本项目观测到的 Cloudflare 问题；返回 cookie 后可与现有 Playwright/HTTP 下载链无缝衔接。
- 局限：推荐 Docker/独立二进制；每个请求默认新开浏览器；**CAPTCHA solver 目前均不可用**；只应作为可选的“重模块”，不应偷偷常驻。
- 合规：项目治理文件已授权在合法账号下使用挑战处理手段；仍应只访问本人有权访问的文献，不做批量再分发。

### 3.2 CloakBrowser（可选 CDP 重浏览器）

来源：<https://github.com/CloakHQ/CloakBrowser>；最新 wrapper v0.7.4（2026-12-03），Chromium 158。

- 源码级 C++ 指纹修改的 Chromium，Playwright 兼容 API；对 Cloudflare Turnstile 等有较强通过率。
- 需要 license key；免费 key 需邮箱且限 1 并发；二进制闭源、首次下载约 200 MB、随检测对抗频繁更新。
- 本项目**不打包**；用户可自行运行 `cloakserve`，通过 `LITGET_BROWSER_CDP_URL=http://127.0.0.1:9222` 接入。这样可以获得 Chromium 的 PDF/下载兼容性，同时避免把闭源二进制变成项目依赖。

### 3.3 Playwright（默认基础引擎）

- 官方维护、PDF/下载/上下文/Storage State 能力完整；无许可证、可离线。
- 本次保留并加固：无头 UA 去掉 `HeadlessChrome`、桌面视口/屏幕、系统 locale/timezone、`--disable-blink-features=AutomationControlled`、Cookie/Profile 复用、持久 profile、外部 CDP。
- 它仍是 PDF 下载的“执行层”；挑战页由 FlareSolverr 或外部 CDP 浏览器解决，解决后把 cookie 交回 Playwright。

### 3.4 Camoufox（暂不默认）

- 开源 Firefox 反检测浏览器，C++ 级指纹一致性很强；MIT/MPL 许可。
- 但它是 Firefox 身份，部分 WAF 会检查 SpiderMonkey 引擎行为；出版商 PDF/下载链主要以 Chromium 为基准。
- 评估时官方 Windows 资源约 **1.32 GB**，且 GitHub 直连下载中断；不适合作为默认依赖。若未来需要纯开源方案，可作为可选 `challenge_solver` 后端重新评估。

### 3.5 FlareSolverr vs CloakBrowser 选择矩阵

| 维度 | FlareSolverr 兼容服务 | CloakBrowser | Playwright（默认） |
| :--- | :---: | :---: | :---: |
| 解决 Cloudflare | 强（专用） | 强 | 弱 |
| 与现有 PDF 下载链兼容 | 好（只取 cookies） | 好（Playwright API/CDP） | 原生 |
| 额外依赖 | Docker/独立服务 | 闭源二进制 + license | 无 |
| 许可证 | MIT（服务） | 免费 key/Pro 付费 | Apache-2.0 |
| 资源 | 中（服务 + 浏览器） | 重（约 200 MB） | 轻 |
| 可复现/可审计 | 较好 | 二进制闭源 | 最好 |
| **本项目定位** | **无 license 时的可选替代** | **推荐的单组件重浏览器（有 key 时）** | **默认执行层 / API** |

### 3.6 只选一个时的建议

| 场景 | 推荐 | 配置 | 是否还需要标准 Playwright 浏览器 |
| :--- | :--- | :--- | :--- |
| Windows 桌面、能接受 CloakBrowser license | **只装 CloakBrowser** | `pip/uv` 安装 `[cloak]`；`CLOAKBROWSER_LICENSE_KEY=...`；`LITGET_BROWSER_BACKEND=cloakbrowser` | 不需要；Playwright Python 包仍作为 CloakBrowser 的驱动 API |
| 不想申请 license / 无 CloakBrowser | **只装 FlareSolverr 兼容服务 + Playwright** | 运行服务；`LITGET_FLARESOLVERR_URL=http://127.0.0.1:8191` | 需要；Playwright 负责页面和 PDF 下载 |
| 已有 `cloakserve` 或远程 Chromium | **只配 CDP** | `LITGET_BROWSER_CDP_URL=http://127.0.0.1:9222` | 需要；Playwright 作为 CDP 客户端 |
| 两者都配 | 可以，但非必须 | `backend=cloakbrowser` + `LITGET_FLARESOLVERR_URL` | CloakBrowser 优先；FlareSolverr 作为挑战兜底 |

**轻量比较**：CloakBrowser 约 200 MB 单二进制，不需要额外 Chrome/服务；FlareSolverr 的 Windows 包约
378 MB，且官方要求本机有 Chrome/Chromium，另需一个常驻服务。若 license 可接受，**CloakBrowser 是更轻、
更少交接环节的那个**；若完全不想引入商业授权，再选 FlareSolverr。

---

## 4. 已实施

1. **挑战等待**：`institutional.ensure_no_gate_browser()` 在 headless 下也会等待最多 18 秒，让非交互 Turnstile 自行完成；headed 再等待人工。
2. **FlareSolverr 客户端**：`src/scu_lit/challenge_solver.py`，`LITGET_FLARESOLVERR_URL` 配置后：
   - 只把目标主机相关的 Cookie 转发给本地求解服务；
   - 求解成功后将返回的 clearance cookies 注入当前浏览器上下文并 reload；
   - 仍失败才抛 `human_verification_required`（退出码 3）。
3. **CloakBrowser/CDP**：`LITGET_BROWSER_CDP_URL` 已可直连外部 Chromium，配合 `storage_state` 注入/导出。
4. **登录 OCR**：`src/scu_lit/captcha_ocr.py` + 可选 `[ocr]` extra；`terminal_login` 在验证码出现时先 OCR、失败再人工，支持非交互自动登录。
5. **初始化与自动登录**：安装后自动进入可跳过的 `litget init`；凭据写入系统凭据库；后续调用自动使用。
6. **无头特征一致性**：UA/视口/屏幕/locale/timezone/Cookie/Profile 已加固（见下节实测）。
7. **安装/更新**：`scripts/install.*` 默认安装 `scu-lit[ocr]`；`scripts/update.*` 用 `uv tool install --force` 重建环境，自动清理旧依赖。

实测前后（本机 Edge 158，headless）：

```text
默认 Playwright: HeadlessChrome/158.0.0.0 ...; webdriver=true(未加参数); screen 1280x720
加固后:          Chrome/158.0.0.0 ... Edg/158.0.0.0; webdriver=false; viewport 1440x900; screen 1920x1080
```

---

## 5. 使用建议

- **日常/轻度**：保持默认 Playwright；遇到 Cloudflare 时先让程序等待，仍失败再加 `--headed`。
- **长期稳定（推荐）**：在本机运行 FlareSolverr 兼容服务并设置：
  ```powershell
  # 有 Docker 时（服务只监听本机，不要暴露到公网）
  docker run -d --name flaresolverr -p 127.0.0.1:8191:8191 `
    --restart unless-stopped ghcr.io/flaresolverr/flaresolverr:latest

  set LITGET_FLARESOLVERR_URL=http://127.0.0.1:8191
  ```
  这样 Cloudflare 页面自动取 cookie，PDF 仍由 Playwright/HTTP 下载。没有 Docker 时可下载
  FlareSolverr Windows/Linux 单文件二进制并让它在 `127.0.0.1:8191` 运行（该服务需要一个
  Chrome/Chromium；Edge 不一定兼容，建议同时安装 Chrome）。
- **已有 CloakBrowser 许可证**：运行 `cloakserve`，设置 `LITGET_BROWSER_CDP_URL`；可同时保留 FlareSolverr 作为兜底。
- **离线/无 Docker**：只能依赖 Playwright；接受部分出版商需 `--headed` 人工完成。这是能力边界，不是配置错误。

---

## 6. 残余风险

- FlareSolverr 对真正的 CAPTCHA（非 Turnstile 自动挑战）仍无解；需要人工或商业打码，本项目不内置。
- Cloudflare 策略变化会使任何求解器失效；需保留 `--headed` 人工兜底和日志。
- CloakBrowser 闭源、许可证与版本更新风险由使用者承担；不要把 CDP 端口暴露到公网。
- 出版商 IP/频率风控不是浏览器能完全解决的；请控制请求频率、不要批量下载。
- 账号安全：OCR 只处理验证码，不改变密码保存/冷却/锁号保护。

---

## 7. 参考资料

- FlareSolverr：<https://github.com/FlareSolverr/FlareSolverr>
- FlareSolverr releases：<https://github.com/FlareSolverr/FlareSolverr/releases>
- CloakBrowser：<https://github.com/CloakHQ/CloakBrowser>
- CloakBrowser releases：<https://github.com/CloakHQ/CloakBrowser/releases>
- Camoufox：<https://github.com/daijro/camoufox>
- Playwright：<https://playwright.dev/python/docs/browsers>
- ddddocr：<https://github.com/sml2h3/ddddocr>
- SCU-CLI（协议/OCR 思路参考，AGPL-3.0；未直接复制代码）：<https://github.com/The-Brotherhood-of-SCU/SCU-CLI>
