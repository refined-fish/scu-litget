# SCU 自动登录实现参考与许可证说明

- 参考项目：<https://github.com/The-Brotherhood-of-SCU/SCU-CLI>
- 参考日期：2026-12-05
- 本项目许可证：MIT（见 `LICENSE`）

## 1. 结论

SCU-CLI 的 IDaaS 协议实现和“自动获取验证码 + OCR 重试”流程有价值，**但本项目没有直接复制其代码或 OCR 模型**。原因：

1. **许可证不兼容**：SCU-CLI 为 AGPL-3.0；其 README 说明协议层移植自 Bugaoshan（AGPL-3.0），验证码 OCR 移植自 scu-plus（GPL-3.0）。把代码/模型直接并入 MIT 项目会要求整个衍生作品按 AGPL/GPL 发布。除非项目所有者决定整体改许可证，否则不能直接复用。
2. **凭据存储方式不同**：SCU-CLI 将账号密码/token 写入 `credentials.json`（0600）。本项目治理原则要求优先使用操作系统凭据库；因此我们保留 `keyring` 方案，不复制其明文凭据文件设计。
3. **登录目标不同**：SCU-CLI 的 token 主要服务教务/电费/第二课堂等校园系统；本项目需要的是 **WebVPN / CARSI** 会话。其 `rest_token` 之后的 CAS ticket / WebVPN `auth/finish` 流程仍需本项目自己的实现。

## 2. 已采用的“行为参考”（独立实现）

- `rest_token` 响应同时兼容 `code == "200"` 与 `success == true` 两种 envelope；
- 验证码接口返回 `data.captcha`（base64）与 `data.code`；
- `invalid_captcha` 时换新验证码重试，最多 5 次；
- 验证码错误与密码错误分开处理，避免把 OCR 失败误判为密码错误；
- 密码用 SM2 公钥加密后提交，密码/验证码不进入日志或 JSON 输出。

## 3. OCR 方案对比

| 方案 | 许可证 | 本项目是否采用 | 说明 |
| :--- | :--- | :---: | :--- |
| SCU-CLI 的质心模板 OCR | GPL-3.0 衍生 | 否 | 效果经过验证，但不能直接复制 |
| `ddddocr`（PyPI） | MIT | 是（可选 `[ocr]` extra） | 纯本地；对 SCU 验证码样本 4/4 目视核对正确；失败自动回退人工 |
| 云端打码服务 | 商业/隐私风险 | 否 | 会把验证码图片发往第三方，不符合本地优先 |

## 4. 参考链接

- SCU-CLI：<https://github.com/The-Brotherhood-of-SCU/SCU-CLI>
- Bugaoshan：<https://github.com/The-Brotherhood-of-SCU/Bugaoshan>
- scu-plus：<https://github.com/The-Brotherhood-of-SCU/scu-plus>
- ddddocr：<https://github.com/sml2h3/ddddocr>

## 5. 当前账号密码如何保存

### 保存路径

`litget auth save` / `litget init` 使用 Python `keyring`：

| 平台 | 实际存储 |
| :--- | :--- |
| Windows | 凭据管理器（`WinVaultKeyring`），条目属于当前 Windows 用户 |
| macOS | Keychain |
| Linux 桌面 | Secret Service（GNOME Keyring / KWallet 等） |
| Linux 无桌面/容器 | 通常没有可用 Secret Service，`keyring` 返回不可用 |

内部键名：

- service：`scu-lit`
- 用户名指针：`__username__` → 学工号
- 密码：学工号 → 密码

不写入 `storage_state.json`、`.env`、日志或 JSON 输出。`auth status` 只显示
`saved/source/username`，不显示密码。

### 什么是“无系统凭据库”

指 `keyring.get_keyring()` 返回 `fail.Keyring`、优先级为 0，或没有可用的 Secret Service/D-Bus
（典型：无桌面的 Linux 服务器、精简容器、以服务账号运行）。此时：

- `litget auth save` 返回 `keyring_unavailable`（退出码 6）；
- 初始化会提示失败并保持“未完成”，下次启动再次提示；
- 不会自动退化为明文文件。

### 当前可用的兜底

1. **环境变量**（推荐给 Agent/服务器）：
   ```powershell
   $env:LITGET_SCU_USERNAME = "2024xxxxxx"
   $env:LITGET_SCU_PASSWORD = "..."   # 由密钥管理工具注入，不要写进仓库
   ```
2. **交互式登录**：每次失效时人工输入密码（验证码可 OCR，密码仍需输入）。
3. **修复系统凭据库**：Linux 桌面启动 gnome-keyring/KWallet；Windows 确认凭据管理器服务可用。

### 可选增强（尚未实现）

如果确实需要在“无 keyring”的机器上持久化，可增加：

- Windows：DPAPI（`CryptProtectData`，绑定当前用户）加密的本地文件；
- macOS：Keychain 已覆盖；
- Linux：`secret-tool` / `libsecret`，或 `age`/GPG 带口令的加密文件；
- 绝不以明文 0600 文件作为默认方案（SCU-CLI 的 `credentials.json` 就属于这种，本项目有意不采用）。

当前 Windows 桌面环境已确认 `WinVaultKeyring` 可用，因此默认方案足够；如果主要部署在无桌面
Linux 容器，建议优先用环境变量注入。
