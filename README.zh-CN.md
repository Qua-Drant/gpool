# gpool — Gemini Web 多账号本地网关

[English](README.md) | **简体中文**

> [!CAUTION]
> **非官方工具与风险免责声明**
> `gpool` 是独立的非官方社区工具，通过浏览器网页会话 Cookie 将 Google Gemini Web 封装为本地 OpenAI 兼容回环接口（`127.0.0.1`），与 Google 无任何关联。自动化调用网页会话、多账号轮询或在隔离 Chrome 配置目录中禁用 DBSC（Device Bound Session Credentials）可能触发 Google 服务条款限制、人机验证或账号封禁风险。**请自行评估风险后使用。**

> [!IMPORTANT]
> **仅支持 Windows 10 / 11**
> 本工具面向 **Windows 10/11**（需 `PowerShell 5.1+` / `7+`、`Python 3.11+` 与 `Google Chrome`）。凭据加密依赖当前用户 Windows DPAPI（`ConvertTo-SecureString` / `ConvertFrom-SecureString`），交互式 TUI 看板依赖原生 Win32 控制台输入（`CONIN$`），暂不支持 macOS / Linux。

---

## 核心特性

- **纯本地回环边界**：仅监听 `127.0.0.1`，强校验 64 位小写十六进制 Bearer Token 与精确 `Host` 请求头。
- **零明文密钥落盘**：首次启动自动通过 `.NET RandomNumberGenerator` 生成随机 64 位本地 API Token，与账号 Cookie 一同经当前用户 DPAPI 加密保存在 `.sessions/` 目录，常规启动绝不明文回显。
- **多账号池与自动切号**：支持多组隔离账号（`main`、`alt1` 等）、多号轮流错峰调度、遇 429 限流或额度耗尽时自动切至备用号，以及备用号按需惰性激活。
- **TrueColor 终端看板**：四视图交互界面（总览 / 账号池 / 日志 / 设置），实时展示 5 小时与本周算力额度、延迟和 Braille 点阵流量波形。
- **开箱对接 OpenCode**：提供 `/v1/models`、`/v1/chat/completions`（流式输出、`reasoning_content` 思考流、工具调用）、`/v1/status`、`/v1/diag`，并内置 OpenCode 自动标题 `<1ms` 本地快路径。

---

## 快速开始

### 1. 一键创建环境并安装依赖

```powershell
git clone https://github.com/Qua-Drant/gpool.git
cd gpool
.\scripts\setup.ps1
```

`.\scripts\setup.ps1` 会自动创建独立 `.venv`，按本地路径安装清洗后的 `vendor/gemini_webapi` 以及项目与测试依赖（无需从 PyPI 拉取外部未发布版本）。

### 2. 启动网关

```powershell
.\Start-GeminiPool.ps1
```

首次启动时：
1. 脚本自动生成随机 64 位本机 API Token 并经 DPAPI 加密写入 `.sessions\.token.sec`（终端不打印明文）。
2. 若尚未录入账号，会自动拉起独立隔离 Chrome 引导录入首个账号槽位（`main`）。

### 可选：在 PowerShell `$PROFILE` 中添加 `gpool` 快捷命令

将下面函数加入你的 `$PROFILE`（将 `<path-to-gpool>` 替换为你的实际克隆目录）：

```powershell
function gpool {
    & "<path-to-gpool>\Start-GeminiPool.ps1" @args
}
```

### 常用参数与环境变量

| 参数 / 环境变量 | 说明 |
| --- | --- |
| `-Account <别名>` | 指定启动时激活的账号槽位（默认 `main`）。 |
| `-Add <别名>` | 打开隔离 Chrome 新增一个账号槽位（1–20 位字母、数字、`_` 或 `-`）。 |
| `-Refresh` | 重新抓取当前 `-Account`（默认 `main`）的最新 Cookie。 |
| `-CopyToken` | 将本机 API Token 静默复制到剪贴板后退出（终端零回显）。 |
| `-ShowToken` | 仅在显式指定时打印本机 API Token 并退出。 |
| `-NoTui` | 关闭交互式 TUI，改为纯文本日志模式运行。 |
| `-Port <1024..65535>` | 自定义本地监听端口（默认 `48963`）。 |
| `GPOOL_TOKEN` | 可选环境变量，显式指定 64 位小写十六进制 Token（优先于 `.sessions\.token.sec`）。 |
| `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` | 可选上游代理地址（如 `http://127.0.0.1:8080`）。默认直连，不自动探测任何本机端口。 |
| `GPOOL_PROMPT_FILTER` | 可选，指向本机一个 `.py` 提示词过滤插件（见下文）。默认不设置。 |

### 可选：本地提示词过滤插件

有些客户端会在提示词里附带很长的专用模板（状态块、重复提醒、本机路径等），你可能想在发往上游模型前裁剪或遮蔽它们，又不想改动 gpool 本身。把 `GPOOL_PROMPT_FILTER` 设为本机一个 `.py` 文件的路径即可；不设置时，提示词转换与原来完全一致。插件模块可以按需定义以下任意钩子：

| 钩子 | 传入内容 | 返回值 |
| --- | --- | --- |
| `mask_text(text)` | 即将进入内置本机路径遮蔽的文本。 | 遮蔽后的文本。 |
| `filter_section(section)` | 系统指令的每一段。 | 直接采用的替换文本；返回 `None` 则沿用内置清洗。 |
| `filter_message(text, *, role, view)` | 内置清洗前的每条消息文本；`view` 为 `full`、`latest`、`compact` 或 `title`。 | 过滤后的文本。 |

插件加载失败、运行报错或返回类型不对时，gpool 只记一条告警并原样放行，不会中断请求。插件在网关进程内以你的用户权限运行：请只放在本机、只加载你信任的代码；修改后需重启 gpool。

---

## 隔离 Chrome 验证与取 Cookie 指引

首次启动，或在运行中按 `F2` / `A`、或执行 `.\Start-GeminiPool.ps1 -Add <别名>` / `-Refresh` 时，脚本会启动**独立隔离 Chrome**（`main` 槽位使用 `chrome-profile/`，其余槽位使用 `profiles/<别名>/`），完全不触碰你日常使用的 Chrome 配置，并持久保存各槽位登录态。

启动隔离 Chrome 时附带 `--user-data-dir` 与 `--disable-features=...`（仅在该隔离目录内禁用 Chrome DBSC 设备绑定 Cookie 机制），用于防止提取出的网页会话 Cookie 因绑定浏览器硬件密钥而被本地网关拒认。

**录入步骤（约 15 秒）：**
1. 在弹出的隔离 Chrome 窗口中登录目标 Google 账号并打开 `https://gemini.google.com/app`。
2. 在自动打开的 DevTools 中切换到 **`Network`（网络）** 面板，点击 **`Doc`（文档）** 过滤，按 **`F5`** 刷新页面。
3. 点击最新一条 `app` 文档请求，找到请求头里的 **`Cookie`**（需包含 `__Secure-1PSID`）并复制其值。
4. 切回 `gpool` 终端窗口直接按 **`Enter`（回车）**。
   - 脚本会**零明文回显**地从剪贴板读取 Cookie，随即自动清空剪贴板，并通过当前用户 Windows DPAPI 加密保存到 `.sessions\<别名>.sec`。

---

## 连接 OpenCode 指引

1. 静默复制本机随机生成的 API Token 到剪贴板：
   ```powershell
   .\Start-GeminiPool.ps1 -CopyToken
   ```
   *（如需直接查看明文，可显式运行 `.\Start-GeminiPool.ps1 -ShowToken`。）*

2. 编辑 `~/.config/opencode/opencode.json`，将 `<YOUR_GPOOL_TOKEN>` 替换为上一步复制的 Token：

```json
{
  "model": "gemini-web/gemini-4-hydrogen",
  "small_model": "gemini-web/gemini-neon",
  "providers": {
    "gemini-web": {
      "name": "Gemini Web",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:48963/v1",
        "apiKey": "<YOUR_GPOOL_TOKEN>",
        "timeout": false,
        "headerTimeout": false,
        "chunkTimeout": false
      },
      "models": {
        "gemini-4-hydrogen": { "name": "Hydrogen Fast (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-4-hydrogen-deep": { "name": "Hydrogen Deep Think (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-neon": { "name": "Neon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-carbon": { "name": "Carbon Queued (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } }
      }
    }
  }
}
```

> [!TIP]
> **OpenCode 1.x 用户提示**：若配置格式为 `provider` + `npm: "@ai-sdk/openai-compatible"` + `options.baseURL` / `options.apiKey`，同样可直接对接 `http://127.0.0.1:48963/v1` 与上述 Token。

3. 验活测试（确认模型列表可正常返回）：
   ```powershell
   curl.exe -s http://127.0.0.1:48963/v1/models -H "Authorization: Bearer <YOUR_GPOOL_TOKEN>"
   ```

---

## TUI 看板常用热键

| 按键 | 功能 |
| --- | --- |
| `1`–`4` / `Tab` / `←` `→` | 切换「总览 / 账号池 / 日志 / 设置」四个视图 |
| `↑` / `↓`（或 `k` / `j`） | 移动账号/设置选中光标，或在日志页上下滚动 |
| `Enter` / `Space` | 热切换至选中账号，或在设置页确认切换 |
| `F1` | 打开设置与快捷键速查页 |
| `F2` / `A` | 添加新账号或刷新已有槽位 Cookie |
| `F3` / `F4` | 快速跳转至账号池详情（`F3`）或完整请求日志（`F4`） |
| `F5` / `L` | 开关「多号轮流」错峰调度 |
| `F6` / `F` | 开关「遇限自动切号」保护 |
| `F9` / `R` | 立即同步当前活跃账号的 5 小时 / 本周网页额度 |
| `C` | 清空界面请求日志显示 |
| `Q` / `Ctrl+C` | 安全退出网关 |

---

## 离线自检与零泄露门禁

以下全部命令均可完全离线运行，无需登录 Google 账号：

```powershell
.\.venv\Scripts\python.exe -B -m app --offline-probe
.\.venv\Scripts\pytest.exe -q
.\.venv\Scripts\python.exe scripts\check_sanitized.py
```

可选的私有检查：在仓库根目录建一个不入库的 `.sanitize-blocklist`（已加入 `.gitignore`），每行一条 `sha256:<小写词的 SHA-256 前 16 位十六进制>` 或 `port:<端口号>`，用来拦截你自己的私人标识词和本机代理端口。没有这个文件时，门禁会打印 `[SKIP]` 提示，只跑通用检查。

---

## 许可证与上游致谢

- 本仓库整体采用 **GNU AGPL-3.0-or-later**（`AGPL-3.0-or-later`）协议开源，全文见 [`LICENSE`](LICENSE)。
- 网关核心源自 [`Avasz/gemini-web-to-openai-proxy`](https://github.com/Avasz/gemini-web-to-openai-proxy)（`Copyright (c) 2026 avasz`，MIT 协议）。
- 定制客户端 `vendor/gemini_webapi/` 源自 [`HanaokaYuzu/Gemini-API`](https://github.com/HanaokaYuzu/Gemini-API)（作者 `UZQueen`，`AGPL-3.0-or-later`），已按 AGPL-3.0 §5(a) 注明端点白名单、零盘缓存、显式代理开关与离线测试桩改造。
- 完整上游版权与修改摘要见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
