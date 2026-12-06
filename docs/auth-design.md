# 统一身份认证、加密凭据分离与防锁号熔断设计

- 状态：已落地（v1.0.0）
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：[docs/ARCHITECTURE.md](ARCHITECTURE.md)。

## 1. 直连 `id.scu.edu.cn` 免二次验证原理

1. WebVPN `/api/access/auth/start` 返回的 `login_url` 默认被改写为反代域名 `https://https-id-scu-edu-cn-443.webvpn.scu.edu.cn/...`；若经反代网关提交令牌，竹云 IDaaS 会判定风险并强制进入短信二次验证。
2. Rust `auth` 模块通过 `from_webvpn_url()` 将其还原为公网直连 `https://id.scu.edu.cn/...`（强制 `no_proxy` 直连），使用纯 Rust 原生 SM2（`0x04||C1||C2||C3` Base64）提交密码取得 `access_token`。
3. 向 `POST https://id.scu.edu.cn/api/bff/v1.2/commons/session/save` 发送显式字节体 `b"{}"` 种下根域 SSO Cookie（`IDP_SEC_TOKEN`、`IDaaS_ID`），第 0 跳即签发 CAS `ticket`。
4. 全程将 HTTP `User-Agent` 对齐至 `Chrome/146.0.0.0`，确保浏览器后续发起 CARSI SSO（`idp.scu.edu.cn` -> `id.scu.edu.cn`）时免密复用根 Cookie，规避 `code: 827 browser mismatch`。

## 2. 四级会话恢复体系

```text
请求需要 SCU 机构通道（持有 state/session.lock 互斥锁）
  ├─ [第 0 级] 检查 state/storage_state.json 存活（45s 本地缓存） → 直接复用
  ├─ [第 1 级] 直连 id.scu.edu.cn 携带现有根 Cookie 走 CAS 302 → 无损换票续期
  ├─ [第 2 级] 使用 state/idaas_token.json 调 session/save(b"{}") 重种根 Cookie → 换票续期
  ├─ [第 3 级] 读取 credentials.enc 解密凭据 + SM2 + 私有 worker 离线验证码识别 → 免 2FA 自动登录
  └─ [第 4 级] 人工终端兜底（仅交互式 TTY；非交互环境立即快速失败返回退出码 2）：
               ├─ 验证码未识别 → 纯 Rust 解码 PNG 渲染 24-bit ANSI 半块字符画人工输入
               └─ 极端风控要求 2FA → 短信验证码（支持重发）或手机动态口令确认
```

## 3. 凭据物理分离、独占权限与防锁号熔断

| 文件 | 归属路径（`<ROOT>` 内） | 安全策略 |
| :--- | :--- | :--- |
| `config.json` | `<ROOT>/config.json` | 仅存超时、配额等普通配置，**严禁含学工号与密码**（若检出明文账号字段将拒绝加载） |
| `credentials.enc` | `<ROOT>/credentials.enc` | 本机特征（`MachineGuid`/`machine-id` + 用户标识）SHA-256 派生密钥 `ChaCha20-Poly1305` AEAD 加密；强制 Linux `0600` / Windows `icacls` 当前用户独立 ACL |
| `storage_state.json` / `idaas_token.json` | `<ROOT>/state/` | 与加密凭据同等强制 `0600` / Windows 独立 ACL |
| `auth_failure.json` | `<ROOT>/state/auth_failure.json` | 密码错误立即冷却 `300s`；连续认证失败达阈值（默认 `3` 次）触发指数退避熔断（最高 `3600s`），拒绝后台循环重试锁号 |

- 非交互传密仅允许 `--password-stdin`（严禁 `--password` 明文参数）；输出层全局执行敏感令牌过滤与学工号/手机号掩码。
