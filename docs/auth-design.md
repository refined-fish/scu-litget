# 认证、配置与冷启动设计

- 状态：已落地（2026-12-05）
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：`docs/ARCHITECTURE.md`。

## 1. 配置与凭据

### 位置

| 内容 | Windows | Linux |
| :--- | :--- | :--- |
| 配置（含账号密码） | `%APPDATA%\scu-lit\config.json` | `~/.config/scu-lit/config.json` |
| 会话/缓存/profile | `%LOCALAPPDATA%\scu-lit\` | `~/.local/share/scu-lit/` |

### 保存方式

- 账号密码以**明文**保存在 `config.json`；项目所有者已确认接受暴露风险。
- Windows 使用当前用户 ACL；Linux `chmod 600`。
- 原子写入：临时文件 + `replace`。
- 日志、JSON、异常、`doctor` 输出必须脱敏。
- 环境变量优先于配置文件：
  `LITGET_SCU_USERNAME`、`LITGET_SCU_PASSWORD`、`LITGET_CONFIG_DIR`、`LITGET_DATA_DIR`。

## 2. 首次配置

命令：`litget init`（安装器也会自动进入）。

流程：

1. 说明账号密码将保存在配置文件；
2. 输入学工号；
3. 输入密码并确认；
4. 写入 `config.json`；
5. 可选立即验证登录（可能触发 OCR/人工验证码）；
6. 可跳过；跳过后下次启动再提醒。

非交互式 Agent 调用不会阻塞初始化；需要凭据时会返回 `scu_auth_required`。

## 3. 冷启动登录

```text
检查 storage_state.json
  ├─ WebVPN 会话有效 → 复用
  └─ 无效
      ├─ 静默 SSO 续期（IdP 登录态仍有效）
      └─ 交互式终端：使用 config.json 的账号密码
          ├─ 获取 IDaaS 验证码
          ├─ ddddocr 本地识别 → 提交
          └─ 失败 → 交互式终端人工输入；无 TTY 返回错误
```

非交互式 Agent 调用在会话无效时不执行密码/OCR/2FA 流程，直接返回 `login_required`，提示用户先运行 `litget init`。

登录成功后：

- IDaaS access token → CAS ticket → WebVPN `auth/finish`；
- Cookie 合并写入 `storage_state.json`；
- 后续请求复用，不重复登录。

## 4. OCR

- 依赖：`ddddocr==1.6.1`，本地运行，不联网。
- 输入：IDaaS `one_time_login/captcha` 返回的 PNG。
- 输出：4 位字符；失败/低置信度返回空。
- OCR 失败自动换图重试；超过尝试次数或不可用则回退人工。
- 验证码文本不写入日志、JSON 或配置。
- 已知限制：OCR 不是 100% 准确；账号级 2FA/短信/人脸仍需人工。

## 5. 会话状态

| 文件 | 内容 |
| :--- | :--- |
| `config.json` | 账号、浏览器、网络、登录配置 |
| `storage_state.json` | WebVPN/出版商 Cookie |
| `browser/` | CloakBrowser 内核/ profile |
| `logs/` | 脱敏日志 |
| `installation.json` | 组件版本、CloakBrowser 内核信息、路径 |

- 会话文件可删除以强制重新登录。
- `litget auth logout` 清除会话；`--forget` 清除配置中的密码与初始化状态。

## 6. 错误与冷却

| 场景 | 原因码 | 处理 |
| :--- | :--- | :--- |
| 需要登录 | `scu_auth_required` | 运行 `litget init` 或 `litget auth login` |
| 非交互未登录 | `login_required` | 直接提示用户运行 `litget init` |
| 验证码 | `captcha_required` | 终端人工输入，或检查 OCR 安装 |
| 密码错误 | `invalid_credentials` | 更新配置；进入冷却避免锁号 |
| 账号锁定 | `account_locked` | 用户前往 id.scu.edu.cn |
| 二次认证 | `two_factor_required` | 工具暂不支持，需人工 |
| 需改密 | `password_change_required` | 用户先改密 |
| 并发登录 | `login_busy` | 稍后重试 |

密码失败冷却默认 300 秒；显式 `litget auth login` 可绕过。

## 7. 安全边界

- 配置文件是敏感文件；不要提交、同步、共享或放入公开备份。
- 卸载默认保留配置；`--purge` 才删除。
- 任何自动更新/迁移不得把密码写入日志或远程服务。
