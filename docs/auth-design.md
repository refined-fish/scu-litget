# 统一身份认证、直连免二次验证与无损续期设计

- 状态：已落地（2026-12-06）
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：`docs/ARCHITECTURE.md`。

## 1. 为什么直连 `id.scu.edu.cn` 可免触发二次验证

实测排查发现：

- 校外请求 `https://webvpn.scu.edu.cn/api/access/auth/start` 时，WebVPN 返回的 `login_url` 会被改写为未登录态反代域名 `https://https-id-scu-edu-cn-443.webvpn.scu.edu.cn/...`。
- 若经由该 WebVPN 反代域名调用 `rest_token` 与 `session/save`，统一身份认证（竹云 IDaaS）会因反代网关特征与域改写判定风险，导致 `session/save` 失败并强制跳转 `#/second/auth?twoFactoryTarget=USER_TWO_FACTORY` 要求短信二次验证。
- **根治方案**（参考并实测对齐川大校园微服务直连协议）：
  1. 将 `auth/start` 返回的 `login_url` 通过 `from_webvpn_url()` 还原为公网直连地址 `https://id.scu.edu.cn/enduser/api/application/plugin_cas_apereo/scdxplugin_cas_apereo/login?service=https://webvpn.scu.edu.cn/callback/cas/{external_id}`；
  2. 全程直连公网 `https://id.scu.edu.cn` 获取验证码、SM2 公钥并提交显式字节体（携带 `Content-Length`）获取 `access_token`；
  3. 向 `POST https://id.scu.edu.cn/api/bff/v1.2/commons/session/save` 发送空 JSON 对象 `b"{}"`（携带 `Authorization: Bearer <access_token>`），直接在 `id.scu.edu.cn` 域种下 `IDP_SEC_TOKEN`、`IDaaS_ID` 与 `JSESSIONID` 根 Cookie；
  4. 逐跳跟随直连 CAS 地址（跨源自动剥离敏感请求头、转义 `Location` 字面空格），第 0 跳即返回 `302 -> https://webvpn.scu.edu.cn/callback/cas/...?ticket=ST-...`，**无需浏览器环境、无需短信二次验证即可签发 CAS 票据**。
  5. **CARSI 单点登录指纹对齐**：竹云 IDaaS 对 `session/save` 签发的 `IDP_SEC_TOKEN` 与 `access_token` 绑定了请求 `User-Agent`；HTTP 登录层将 `DEFAULT_UA` 严格对齐至 CloakBrowser `0.6.5` 内核原生 `Chrome/146.0.0.0 Safari/537.36`，使持久浏览器发起 CARSI SSO（`idp.scu.edu.cn` -> `id.scu.edu.cn/.../plugin_carsi`）时直接免密复用根 Cookie 换票（规避 `code: 827 browser mismatch`）。

## 2. 四级无损会话恢复与自动登录体系

```text
请求需要 SCU 机构通道
  ├─ [第 0 级] 检查 storage_state.json 中 WebVPN 会话存活（45 秒本地缓存） → 直接复用
  ├─ [第 1 级] 直连 id.scu.edu.cn 携带现有根 Cookie 走 CAS 302 → 无损换票续期
  ├─ [第 2 级] 使用持久化的 idaas_token.json 调 session/save(b"{}") 重种根 Cookie → CAS 换票续期
  ├─ [第 3 级] 读取 config.json/环境变量账号密码 + 本地 ddddocr 识别图形验证码 → 直连免 2FA 自动登录
  │            （交互式终端与 AI Agent 非交互后台调用均支持）
  └─ [第 4 级] 人工兜底（仅交互式终端）：
               ├─ OCR 未识别 → 终端 24-bit 彩色字符画人工输入验证码
               └─ 极端风控要求 2FA → 终端发送短信验证码（支持重发与重试）或输入手机动态口令
```

## 3. 凭据存储与安全边界

| 文件 | 路径（Windows / Linux） | 内容与权限 |
| :--- | :--- | :--- |
| `config.json` | `%APPDATA%\scu-litget\config.json` / `~/.config/scu-litget/config.json` | 学工号与明文密码（当前用户 ACL / `0600` 原子写入） |
| `storage_state.json` | `%LOCALAPPDATA%\scu-litget\storage_state.json` / `~/.local/share/scu-litget/storage_state.json` | `id.scu.edu.cn`、`webvpn.scu.edu.cn` 与出版商 Cookie |
| `idaas_token.json` | 同上数据目录 | IDaaS 短期 `access_token`（供免验证码无损续期，`logout`/`uninstall` 清除） |

- 日志、标准输出 JSON、异常信息与 `scu-litget doctor` 全程脱敏，严禁回显密码、验证码、短信口令或令牌。
- 密码校验失败记录 300 秒冷却（`auth_failure.json`），防止后台循环重试锁号；人工显式传入密码可立即重试。
- 卸载（`scu-litget uninstall`）默认一并清除上述配置、凭据与会话（除非指定 `--keep-config`）。
