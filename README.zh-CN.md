# gpool — Gemini Web 多账号本地网关

[English](README.md) | **简体中文**

`gpool` 是面向 Windows 的单进程本地回环网关（`127.0.0.1:48963`），将 Google Gemini 网页会话封装为 OpenAI 兼容接口（`/v1/models`、`/v1/chat/completions`、`/v1/status`、`/v1/diag`），内置多账号错峰轮流调度、遇限自动切号、Windows DPAPI 凭据加密与 TrueColor 交互式终端看板。

![gpool 终端看板实景预览](docs/assets/tui-overview.png)

*上图由当前代码 `app/tui/views.py` 直接渲染，数据全部为虚构脱敏示例（`main` / `work` / `backup` 槽位）。进度条中实心 `█` 表示已用额度，虚框 `░` 表示未用余量。*

> [!CAUTION]
> **非官方工具与风险免责声明**
> `gpool` 是独立的非官方社区项目，与 Google 无任何关联。自动化调用网页会话、多账号池调度或在隔离 Chrome 配置目录中禁用 DBSC（Device Bound Session Credentials）可能触及 Google 服务条款限制，并导致限流、人机验证或账号受限。**请自行评估风险后使用。**

> [!IMPORTANT]
> **仅支持 Windows 10 / 11**
> 运行环境要求 **Windows 10/11**、`PowerShell 5.1+` 或 `7+`、`Python 3.11+` 与 `Google Chrome`（未安装时自动回退同内核的 `Microsoft Edge`）。凭据加密依赖当前用户 Windows DPAPI（`ConvertTo-SecureString` / `ConvertFrom-SecureString`），交互式看板依赖原生 Win32 控制台输入（`CONIN$`），暂不支持 macOS / Linux。

---

## 5 分钟快速上手

### 1. 克隆仓库并一条命令启动

```powershell
git clone https://github.com/Qua-Drant/gpool.git
cd gpool
.\gpool
```

`.\gpool`（即根目录 `gpool.cmd`，也可直接双击）仅对本次进程以 `-ExecutionPolicy Bypass` 运行 `Start-GeminiPool.ps1`，无需修改本机执行策略。检测到 `.venv` 不存在时会自动调用 `.\scripts\setup.ps1` 完成自举：创建独立 `.venv`、安全清理历史遗留的独立 `gemini-webapi` 发行版（如有），并单步可编辑安装 `gpool` 运行时依赖（直接映射仓内 `app` 与加固版 `.\vendor\gemini_webapi`）。需要运行 `pytest` 的开发者请执行 `.\scripts\setup.ps1 -Dev` 额外安装 `dev` 测试依赖。*（手动等效步骤：`python -m venv .venv`，再执行 `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`。）*

> [!NOTE]
> `.venv\Scripts\gpool.exe` 是仅供启动器通过管道注入会话的内部入口；在终端里直接运行会立即给出提示并以退出码 `2` 结束（不再黑屏等待）。请始终用 `.\gpool`（或 `.\Start-GeminiPool.ps1`）启动。

### 2. 首次启动：登录完关窗即自动加密导入（零 F12 抓包、零剪贴板中转，未装 Chrome 自动回退 Edge）

```powershell
.\gpool
```

**系统代理确认复用**：`gpool` 默认直连。首次运行（尚无任何账号）时，若当前进程未设代理环境变量、`.sessions\config.json` 也未保存代理，且 Windows 系统代理处于开启状态，`gpool` 会只读读取该系统代理并询问 `检测到当前 Windows 系统代理为 <url>，是否将其保存为 gpool 上游代理？[Y/n]`；回车或 `Y` 即写入 `.sessions\config.json`，选 `N` 会被记住、之后不再打扰。之后若启动因 `ExitCode=11`（连接上游失败）退出，也会询问一次，确认后自动重试启动 1 次。也可随时用 `.\gpool -Proxy http://127.0.0.1:<PROXY_PORT>` 保存代理，或 `.\gpool -Proxy direct` 清除。

首次启动会自动生成随机 64 位本地 API Token（经 DPAPI 加密写入 `.sessions\.token.sec`，默认不明文回显），并在尚无账号时拉起**独立隔离浏览器**（优先 Google Chrome，未安装时自动回退同内核的 Microsoft Edge；`main` 使用 `chrome-profile/`，其余槽位使用 `profiles/<别名>/`，不触碰日常浏览器配置，仅在该隔离目录内禁用 DBSC）。整个过程只需三步：

1. 在弹出的独立浏览器中登录 Google 账号，并确认已打开 Gemini 对话页（`https://gemini.google.com/app`）。
2. 直接**关闭该浏览器窗口**（或切回 `gpool` 终端按 **`Enter`** 自动关闭；按 **`M`** 改用手动剪贴板粘贴；按 **`Esc`** 取消）。
3. 约 1 秒后终端显示 `[已自动导入并加密保存]` 即完成 — Cookie 已经 DPAPI 加密存入 `.sessions\<别名>.sec`。

> [!NOTE]
> **工作原理**：登录窗口不带任何调试或自动化参数（无 F12 面板，也不会触发“此浏览器或应用可能不安全”拦截）；若已解析出上游代理（环境变量 / `-Proxy` / `.sessions\config.json`），会以 `--proxy-server` 传给该窗口（`socks5h://` 自动转为浏览器识别的 `socks5://`）。关窗后，`gpool` 以无头模式在同一隔离目录上打开离线 `about:blank`，仅经 `127.0.0.1` 的一次性本地调试端口读取 Google 域 Cookie（不带 `Origin` 头、不放开跨源访问），结果只经内存管道交给启动器加密保存，全程不落盘明文、不经剪贴板，读取完毕即结束该无头进程。若提示未检测到已登录会话（关窗过早），按 `Enter` 重新打开继续登录即可；原有 `.sec` 文件在取消或失败时始终保持不变。

<details>
<summary>手动剪贴板兜底（<code>-ManualCookie</code>）</summary>

当企业组策略禁用了浏览器远程调试等原因导致自动导入不可用时，`gpool` 会自动切换为手动模式；也可用 `.\gpool -ManualCookie`（可与 `-Add` / `-Refresh` 组合）显式选用。手动模式会带 DevTools 打开同一隔离浏览器：

1. 在 **`Network`（网络）** 面板筛选 **`Doc`（文档）** 并按 **`F5`** 刷新。
2. 右键最新一条 `app` 请求 -> **Copy as cURL (bash)**（或直接复制请求头 **`Cookie`** 值，需包含 `__Secure-1PSID`）。
3. 切回 `gpool` 终端按 **`Enter`** — 零明文回显读取剪贴板、随即清空剪贴板，并经 DPAPI 加密存入 `.sessions\<别名>.sec`。

</details>

后续新增备用号可执行 `.\gpool -Add work`，或在看板内直接按 **`F2`**。首个账号录入成功后，若检测到本机已安装 OpenCode，还会提示一次：网关启动后在另一个终端运行 `.\gpool -SetupOpenCode` 同步接入配置（模型列表取自运行中的网关，网关启动前无法写入）。

### 3. 带本机 Token 的连通自检

新开一个 PowerShell 窗口进入仓库目录，直接测试运行中的本地接口：

```powershell
# 读取本机 Bearer Token 到临时变量
$token = .\Start-GeminiPool.ps1 -ShowToken

# 1) curl.exe 检查可用模型列表
curl.exe -s http://127.0.0.1:48963/v1/models -H "Authorization: Bearer $token"

# 2) PowerShell 检查网关状态并发送一次非流式对话自检
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod -Uri "http://127.0.0.1:48963/v1/status" -Headers $headers | Select-Object status, active_alias, active_accounts, total_accounts

$body = @{
    model    = "gemini-helium"
    stream   = $false
    messages = @(@{ role = "user"; content = "只回复 OK。" })
} | ConvertTo-Json -Depth 4
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:48963/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
```

### 4. 接入 OpenCode 与其他客户端

**一键接入（推荐）：**

```powershell
.\gpool -SetupOpenCode
```

请在网关运行期间（另开一个终端）执行。该命令先读取 `GET http://127.0.0.1:<端口>/v1/models` 的实时模型 id，再只增量合并 `~/.config/opencode/opencode.json` 中的 `providers."gemini-web"`：Base URL、本机 Token、关闭超时，并为文件中尚未列出的每个实时模型补一条配置（仅当原文件缺少顶层 `model` / `small_model` 时才设为第一个实时模型）。已有模型条目、其他 provider 与自定义字段原样保留；已不在 `/v1/models` 中的条目只列出提示、绝不删除。写入前将原文件备份为 `opencode.json.bak`（恢复该文件即可撤销），结果无变化时不写入，以 UTF-8 无 BOM 写回，全程不回显 Token。若 `/v1/models` 读取失败（网关未运行、端口或 Token 不对、非 JSON 或空列表）或原文件不是合法 JSON 对象，则报错退出且不做任何修改。可用环境变量 `GPOOL_OPENCODE_CONFIG` 指定其他目标文件。

**其他 OpenAI 兼容客户端**：在看板设置页（`[4]`）选中「复制客户端接入参数」并按 **`Enter`**，即把 `Base URL: http://127.0.0.1:<端口>/v1` 与 `API Key: <Token>` 复制到剪贴板，界面不显示 Token 明文。

> [!IMPORTANT]
> 客户端里请填写 `127.0.0.1`，不要填 `localhost`：`gpool` 只监听 IPv4 回环并严格校验 `Host` 请求头，`localhost` 可能解析到 `::1` 而连接失败或被拒绝。

**手动配置：**

1. 将本地随机 Token 静默复制到剪贴板：
   ```powershell
   .\gpool -CopyToken
   ```
2. 编辑 `~/.config/opencode/opencode.json`，将 `<YOUR_GPOOL_TOKEN>` 替换为剪贴板中的 Token，并按 `GET /v1/models` 实际返回的模型 id 填写 `models`（下例仅为示例）：

```json
{
  "model": "gemini-web/gemini-helium",
  "small_model": "gemini-web/gemini-auto",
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
        "gemini-auto": { "name": "Auto (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-helium": { "name": "Helium (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-neon": { "name": "Neon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-carbon": { "name": "Carbon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } }
      }
    }
  }
}
```

> [!TIP]
> **OpenCode 1.x**：`provider` + `npm: "@ai-sdk/openai-compatible"` + `options.baseURL` / `options.apiKey` 同样可直接对接 `http://127.0.0.1:48963/v1`。
> **可选 `$PROFILE` 快捷命令**：`function gpool { & "<path-to-gpool>\gpool.cmd" @args }`

---

## 常用运维速查表

### 启动脚本参数（`Start-GeminiPool.ps1`）

| 参数 | 说明 |
| --- | --- |
| `-Account <别名>` | 指定启动时激活的账号槽位（默认 `main`）。 |
| `-Add <别名>` | 打开独立隔离浏览器新增账号槽位（1–20 位字母、数字、`_` 或 `-`，禁止 Windows 保留设备名）；登录后关窗即自动加密导入。 |
| `-Refresh` | 为 `-Account`（默认 `main`）重新打开独立隔离浏览器刷新 Cookie（关窗即自动导入）。 |
| `-ManualCookie` | 改用手动剪贴板录入（带 DevTools 打开隔离浏览器，复制 `app` 请求的 cURL 或 Cookie 后回车）；可与 `-Add` / `-Refresh` 组合，自动导入不可用时也会自动回退到此模式。 |
| `-CopyToken` | 将 64 位本地 API Token 静默复制到剪贴板后退出（零明文回显）。 |
| `-ShowToken` | 显式输出 64 位本地 API Token 到标准输出并退出。 |
| `-NoTui` | 关闭交互式 TUI，改为纯文本日志模式运行。 |
| `-Port <1024..65535>` | 自定义本地回环监听端口。优先级：命令行显式 `-Port` > `.sessions\config.json` 中合法 `port` > 默认 `48963`。 |
| `-Proxy <url\|direct>` | 将上游代理（`http`、`https`、`socks5`、`socks5h`，如 `http://127.0.0.1:<PROXY_PORT>`）保存到 `.sessions\config.json` 并用于本次运行；`direct`（或 `none`）清除已保存的代理。代理优先级：进程环境变量 `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` > 已保存的 `proxy` > 直连。 |
| `-SetupOpenCode` | 按运行中网关的 `/v1/models` 将 `gemini-web` 与模型列表增量同步进 OpenCode 配置（生成 `.bak` 备份、保留已有条目与其他 provider、不回显 Token）后退出。 |
| `-Remove <别名>` | 移除账号槽位：默认全清，即删除 `.sessions\<别名>.sec` 与该槽位的隔离浏览器目录（`main` 为 `chrome-profile\`，其余为 `profiles\<别名>\`），完成后直接退出、不启动网关。与 `-Add` / `-Refresh` / `-ManualCookie` / `-SetupOpenCode` 等互斥。 |
| `-KeepProfile` | 仅与 `-Remove` 合用：只删除凭据，保留隔离浏览器目录（保留登录态，之后可用 `-Add <别名>` 快速恢复）。 |
| `-Yes`（别名 `-Force`） | 仅与 `-Remove` 合用：供非交互脚本跳过「输入别名全名」确认；其余安全校验照常执行。 |

`.sessions\config.json` 仅保存非敏感偏好（`proxy`、`port`、`proxy_prompt_dismissed`），绝不保存 Token 或 Cookie；拒绝读写符号链接/重解析点与超过 64 KB 的文件。

**移除账号槽位**（`.\gpool -Remove work`，或在看板内按 `Delete` / `F8`）：

- 交互终端会列出本次将删除的路径，并要求**逐字输入槽位别名全名**确认；空回车或输入不符即取消，不做任何改动。非交互终端必须显式加 `-Yes`。
- 网关正在运行（端口在线）时 `-Remove` 会拒绝执行，请在运行中的看板内按 `Delete` / `F8` 移除，或先按 `Q` 停止网关。
- 先删除凭据（以及指向该别名的 `.renew_target` / `.remove_target`），确保槽位先出池，再删除隔离浏览器目录；gpool 目录本身、`.sessions`、凭据、`profiles` 或浏览器目录（含其内部任何子目录）只要存在符号链接/联接就整体拒绝，删除时也绝不跟随。
- 该槽位的隔离浏览器仍在运行时会先优雅关闭（不影响日常浏览器）；超时仍占用则不会强删，只提示「凭据已移除、浏览器目录因占用未删」，关闭窗口后重跑 `-Remove <别名>` 即可清理残余（只剩浏览器目录的孤立槽位也可这样清理）。
- `.sessions\.token.sec`、`.sessions\config.json`、其他槽位与手工备份 `<别名>.sec.bak-*` 一律不动（检测到同别名备份只提示路径）。若 `GPOOL_RESERVED_ACCOUNTS`、`GPOOL_ACCOUNT_MIN_INTERVAL_S`、`GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES`、`GPOOL_IMAGE_ACCOUNT_ORDER` 仍引用已删别名，只打印一次提醒，不会改 `$PROFILE` 或 `opencode.json`。
- 退出码：`0` 已移除；`1` 拒绝、取消或删除凭据失败（零改动）；`2` 参数错误或非交互缺 `-Yes`；`3` 凭据已移除但浏览器目录未能删除。

安装脚本（`scripts\setup.ps1`）：`-Dev` 额外安装 `dev` 测试依赖（运行 `pytest` 必需）；`-Recreate` 重建 `.venv`；`-Python <路径>` 指定基础解释器。

### 本地 API 端点与模型名

全部端点仅监听 `127.0.0.1`，强校验 `Host: 127.0.0.1:<端口>` 与 `Authorization: Bearer <64位十六进制Token>`：

| 端点 | 用途 |
| --- | --- |
| `GET /v1/models` | 返回默认池对话策略下真正可用的模型列表。 |
| `POST /v1/chat/completions` | OpenAI 兼容对话补全（SSE 流式、`reasoning_content` 思考流、工具调用、`<1ms` 本地标题快路径）。 |
| `GET /a/<scope>/v1/models` | 返回指定单号（`/a/work/v1/models`）或逗号分隔子池（`/a/work,backup/v1/models`）的可用模型并集。 |
| `POST /a/<scope>/v1/chat/completions` | 按单号或子池隔离的对话补全（标准 OpenAI `base_url` 零改动兼容；绝不改写全局活跃槽位，也绝不跨出 `<scope>` 切号）。 |
| `GET /v1/status` | 实时内存态网关快照（活跃槽位、双窗口额度、P95 延迟、健康率、排队数、近期日志）。 |
| `GET /v1/diag` | 最近 15 条已脱敏的纯内存请求诊断记录（含 `route_scope`、`queue_wait_ms`、`paced_ms`、`retry_after_s`），以及最近 50 条固定兜底拒答和错误卡片样本（`recent_refusals`：只记 `started_at` 日期时间、账号、模型、字数、`error_card`、重试标记和 `refusal_rules`，不记提示词和回复正文）。`refusal_rules` 依次列出每次固定拒答命中的规则：`error_card`，或规则组加它在 `app/generation.py` 中的序号，例如 `zh_stem:2`。 |

- **模型名与深度思考后缀**：模型按各账号实际发现结果暴露（常见 `gemini-auto`、`gemini-helium`、`gemini-neon`、`gemini-carbon`，`auto` / `default` 回落至 `gemini-auto`）。模型 id 始终为 ASCII：发现模型时向 Google 请求英文名称，若 Google 仍返回本地化名称，则映射为对应英文名（如 `氦` → `gemini-helium`、`自动` → `gemini-auto`），无法识别的按模型 mode 命名为 `gemini-mode<N>`；`gemini-mode<N>` 也可直接选中当前服务 mode N 的模型（图片接口默认用 `gemini-mode1`）。已下线的旧名 `gemini-4-hydrogen`（及 `gemini-4-hydrogen-deep`）仍可调用，会路由到当前同 mode 的模型（`gemini-helium`），响应中的 `model` 字段返回实际服务的模型 id。默认走快速原生思考，显式追加 **`-deep`** 后缀（如 `gemini-helium-deep`）才开启 Deep Think 扩展思考。
- **绑定账号 / 子池隔离路由**：仅支持配置 `base_url` + `api_key` + `model` 的标准 OpenAI 客户端，直接把 `base_url` 设为 `http://127.0.0.1:48963/a/work/v1`（单号绑定）或 `http://127.0.0.1:48963/a/work,backup/v1`（子池内均衡与切号）即可；支持自定义请求头的客户端也可用 `X-GPool-Account: work` 或 `work,backup` 访问 `/v1/...`（路径与请求头同时给出且不一致时返回 `400`）。如需让默认 `/v1/...` 也避开专职槽位实现双向隔离，可设置 `GPOOL_RESERVED_ACCOUNTS`（例如 `GPOOL_RESERVED_ACCOUNTS=backup`）。
- **单号路由背压**：绑定单号的路由无法切号，其非流式请求在号忙、冷却、排队超时（上限 `60` 秒），或上游返回过载、错误码 `1095` 时，统一返回 `429` 并附 `Retry-After`（不超过 `60` 秒；错误码为 `account_busy` / `upstream_busy`）。上游吃紧时，该号对单号路由的并发上限减半（`4 -> 2 -> 1`，到 1 仍报错则按 `503` 退避短暂停，最长 `60` 秒）；每连续成功 3 次加回一档。暂停期间到达的请求若能在排队预算内等到暂停结束，就排队等待而不立刻失败。
- **子池背压**：多号子池（`/a/work,backup/v1`）的非流式请求遇到可切号错误时，在子池内每个号最多各试一次；自上次成功以来没有上游报错的号优先于刚出冷却的带病号。同一个号连续上游 `1095` 时冷却按 `45 -> 180 -> 600 -> 1800` 秒逐级拉长，成功一次即清零。子池全忙、排队超出预算（上限 `60` 秒）或子池内各号均报过载 / `1095` 时，统一返回 `429` 并附 `Retry-After`（`1..60` 秒），不返回 `502` / `503`。任一限定账号的非流式路由上，常规重试后仍为错误卡片或固定错误原话的回复会换号或返回 `429`，不会以 `200` 返回。
- **后台批量流量**：限定账号的非流式请求视为后台批量流量：在号上距上次发车至少等待 `GPOOL_BATCH_MIN_INTERVAL_S`（叠加该号自身间隔），并把共享号让给正在排队的交互请求（默认 `/v1/...` 与所有流式请求）。交互请求不受批量间隔约束。
- **微批聚合**：限定账号、无工具、无图片的非流式请求，若在 `GPOOL_BATCH_COALESCE_MS` 窗口内对同一子池与模型并发到达，且提示词有序公共行占比不低于 80%，会合并为一次上游生成：末尾为 JSON 数组 `[{"id": <整数>, "input": "<文本>", ...}]` 的请求按 id 拆回；最后一条用户消息由规则头加一段短正文组成的单段请求（规则头止于提示词累计达到 200 字后的第一个 `...:` 指令行），各自拿回纯文本输出。各请求独有的提示行作为该条的 `context` 一并发送；规则头与正文的分界拿不准时不合并。窗口内只有一条时原样发送。合并回复无法逐条精确拆回时绝不返回，改为对仍在线的请求逐条单独生成。
- **估算 `usage` 统计**：非流式响应（含 `<1ms` 本地标题快路径）与流式响应均返回本地保守估算的 `usage`（`prompt_tokens`、`completion_tokens`、`total_tokens = prompt_tokens + completion_tokens`，计入正文、`reasoning_content` 与序列化后的 `tool_calls`）。流式模式下默认附在携带 `finish_reason` 的最终分块上，传入 `stream_options: {"include_usage": false}` 可省略。

### 终端看板 4 视图与快捷键

画布自适应 `84×24` 至 `148×46`，采用 DEC 2026 同步帧刷新，运行期间自动关闭 Win32 QuickEdit（退出恢复，防止鼠标点击冻结输出），路由动效仅在真有活跃请求时播放：

- **`[1]` 总览** — 3D Logo、账号池与 5h 实心/虚框进度条、实时遥测与 60s Braille 点阵波形、实时请求流。
- **`[2]` 账号池** — 展开展示 5 小时与本周双窗口额度、复位时间，并支持视口滚动与范围提示。
- **`[3]` 日志** — 可滚动查看最近 40 条纯内存请求日志与置顶 `LIVE` 流式任务。
- **`[4]` 设置** — 交互式切换多号轮流、自动切号、立即同步额度、账号续期、**复制客户端接入参数**（Base URL 与 API Key 复制到剪贴板，仅 `Enter` 触发，界面不显示 Token）、**移除账号槽位**（仅 `Enter` 触发）及快捷键帮助。

| 快捷键 | 功能 |
| --- | --- |
| `1`–`4` / `Tab` / `←` `→` | 切换「总览 / 账号池 / 日志 / 设置」四个视图 |
| `↑` / `↓`（`k` / `j`） | 在账号池或设置页移动选中光标，或在日志页逐行滚动 |
| `PgUp` / `PgDn` / `Home` / `End` | 在日志页（`[3]`）整页翻动或直达最新/最早记录 |
| `Enter` | 热切换至选中账号（`[1]`/`[2]`），或执行/切换选中设置项（`[4]`） |
| `Space` | 热切换选中账号（`[1]`/`[2]`），或在设置页（`[4]`）切换开关 *（故意不触发“添加/续期账号”“复制客户端接入参数”“移除账号槽位”三项，防误触）* |
| `Esc` | 取消待确认的退出/续期提示，或从其他页返回「总览（`[1]`）」 |
| `F1` | 打开「设置与快捷键帮助（`[4]`）」 |
| `F2` / `A` | 添加新账号或续期当前高亮选中的槽位 *（自动预填该槽位；有流式请求时 3 秒内再按一次确认）* |
| `Delete` / `F8` | 在 `[1]`/`[2]` 页移除当前高亮的槽位：网关停服后回到启动器，选择槽位、默认全清或输入 `K` 保留浏览器目录，再输入别名全名确认后删除 *（有流式请求时 3 秒内再按一次确认，`Esc` 取消；删掉的是当前活跃号则自动切到剩余首个槽位，删空最后一个账号则直接退出）* |
| `F3` / `F4` | 直达「账号池详情（`[2]`）」或「完整请求日志（`[3]`）」 |
| `F5` / `L` | 开关「多号轮流」错峰调度 |
| `F6` / `F` | 开关「遇限自动切号」保护 |
| `F9` / `R` | 立即同步当前活跃账号的 5 小时与本周网页额度 |
| `C` | 清空界面纯内存请求日志显示 |
| `Q` / `Ctrl+C` | 安全停止网关 *（有流式请求时 `Q` 需 3 秒内二次确认；`Ctrl+C` 立即退出）* |

### 环境变量表

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `GPOOL_TOKEN` | *（读取 DPAPI 文件）* | 可选，显式指定 64 位小写十六进制 Token（优先于 `.sessions\.token.sec`）。 |
| `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` | *（直连）* | 可选上游代理地址（如 `http://127.0.0.1:<PROXY_PORT>`）。默认直连，绝不自动探测任何本机端口。 |
| `GPOOL_PREWARM_ACCOUNTS` | `1` | 网关就绪后以 `1.5s` 错峰节奏在后台保守预热备用号。设为 `0`（`false`/`no`/`off`）可关闭预热、退回纯按需惰性激活；会话保活固定维持 `180s`。 |
| `GPOOL_ACCOUNT_CONCURRENCY` | `1` | 单个账号允许的最大并发上游请求数（`1..4`）。默认 `1`，防止同号并发冲击上游触发 `503` 过载。 |
| `GPOOL_MIN_INTERVAL_S` | `2.0` | 单账号相邻两次发车的最小时间间隔（秒，`0..30`）。 |
| `GPOOL_PACING_JITTER_S` | `0.25` | 发车随机抖动上限（秒，`0..5`），用于打散并发批量请求的同步共振。 |
| `GPOOL_POST_FINISH_GAP_S` | `0.5` | 单次请求结束后复用同一槽位前的保底间隔（秒，`0..10`）。 |
| `GPOOL_MAX_QUEUE_DEPTH` | `24` | 单作用域最大排队深度（`0..256`；默认 `/v1` 始终保留专属名额，防止隔离作用域排满饿死默认池）。 |
| `GPOOL_QUEUE_TIMEOUT_S` | `90.0` | 单请求在本地队列中的最大等待时长（秒，`0..600`），超时返回 `503 gateway_queue_timeout`。 |
| `GPOOL_503_BACKOFF_BASE_S` | `8.0` | 上游返回 HTTP `503` 时的首次退避冷却基数（秒，`1..120`，不触发 `needs_renew`）。 |
| `GPOOL_503_BACKOFF_MAX_S` | `60.0` | 连续上游 HTTP `503` 指数退避的冷却上限（秒，`base..300`）。 |
| `GPOOL_LIMIT_CONCURRENCY` | `64` | Uvicorn 本地并发 HTTP 连接上限（`16..512`）。 |
| `GPOOL_RETRYABLE_503` | `0` | 控制非流式 HTTP `503` 响应的 `x-should-retry` 与 `Retry-After` 响应头（`0` 为 `false` 并附 `Retry-After` 防 SDK 重试放大；`1` 为 `true`；流式 `503` 在初始 `200 OK` 后通过 SSE 错误事件返回）。 |
| `GPOOL_RESERVED_ACCOUNTS` | *（未设置）* | 逗号分隔的保留账号别名，自动从默认 `/v1/...` 均衡与切号中排除，但仍可通过 `/a/<scope>/v1` 或 `X-GPool-Account` 显式直达。 |
| `GPOOL_ACCOUNT_MIN_INTERVAL_S` | *（未设置）* | 可选，逗号分隔的按账号最小发车间隔覆写（`alias=秒数`，别名忽略大小写，如 `batch=35,work=0`；非法、负数或非有限条目记警告并忽略）。 |
| `GPOOL_BATCH_MIN_INTERVAL_S` | `0` | 后台批量请求（限定账号的非流式请求）在某号上距该号上次发车的最小间隔（秒），实际间隔取它与该号自身间隔的较大值；交互流量不受影响。非法、负数或非有限值记警告并忽略。在 `GET /v1/status` 中显示为 `batch_min_interval_s`。 |
| `GPOOL_BATCH_COALESCE_MS` | `250` | 限定账号非流式请求的微批聚合窗口（毫秒）。设为 `<= 0` 关闭聚合。 |
| `GPOOL_BATCH_COALESCE_MAX_CHARS` | `12000` | 合并后提示词的字符上限；窗口达到上限即立即发送。 |
| `GPOOL_BATCH_COALESCE_MAX_ITEMS` | `48` | 合并条目数上限；窗口达到上限即立即发送。 |
| `GPOOL_BATCH_TEXT_ANCHOR` | *（未设置）* | 可选，单段请求规则头的结束行（逐字匹配整行，忽略行尾空白），适用于提示词是两层嵌套的客户端。设置后，规则头止于最后一条用户消息里第一次出现的该行，其后全部是正文；不含该行的请求不按单段聚合。未设置时，按启发式寻找规则头结束行。`GET /v1/status` 只报 `batch_text_anchor_set`，不回显该行内容。 |
| `GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES` | *（未设置）* | 可选，逗号分隔的按账号并发上限覆写（`alias=1..4`，别名忽略大小写，如 `batch=1`，同时封顶常规调度与单号自适应恢复上限；非法或非正条目记警告并忽略）。 |
| `GPOOL_TOOL_OUTPUT_KEEP_RECENT` | `3` | 长对话翻译时完整保留的最近工具输出条数；更早的超长工具输出会保留头尾并插入省略标记。设为 `<= 0`（如 `0`）可关闭截断。 |
| `GPOOL_TOOL_OUTPUT_MAX_CHARS` | `3600` | 超出 `GPOOL_TOOL_OUTPUT_KEEP_RECENT` 的更早工具输出触发头尾截断的字符阈值与长度上限（头尾各最多 1500 字并附省略标记）。设为 `<= 0` 可关闭截断。 |
| `GPOOL_DIAG_PREVIEW` | `0` | 仅供排障：设为 `1` 并重启后，`GET /v1/diag` 的 `recent_requests` 会附带已遮蔽的 `prompt_head` / `prompt_tail` 首尾预览（各最多 220 字）。默认不保留任何提示词原文。 |
| `GPOOL_PROMPT_FILTER` | *（未设置）* | 可选，指向本机一个 `.py` 提示词过滤插件文件路径。 |

<details>
<summary>可选：本地提示词过滤插件钩子（<code>GPOOL_PROMPT_FILTER</code>）</summary>

将 `GPOOL_PROMPT_FILTER` 指向受信任的本机 `.py` 文件，可按需实现以下任意钩子（异常时仅记一条告警并原样放行；修改已配置的插件文件内容会在下一次请求自动热生效，仅切换环境变量路径时需重启网关）：

| 钩子 | 传入内容 | 返回值 |
| --- | --- | --- |
| `mask_text(text)` | 即将进入内置本机路径遮蔽的文本 | 遮蔽后的文本 |
| `filter_section(section)` | 系统指令的每一段 | 直接采用的替换文本；返回 `None` 则沿用内置清洗 |
| `filter_message(text, *, role, view)` | 内置清洗前的每条消息（`view` 为 `full` / `latest` / `title`） | 过滤后的文本 |

</details>

### 离线自检与本地性能回归基准

以下命令均可 100% 离线运行，无需 Google 凭据与外网访问：

```powershell
# 1. 离线回环边界与安全退出自检
.\.venv\Scripts\python.exe -B -m app --offline-probe

# 2. 全量单元与集成测试套件（需先运行 .\scripts\setup.ps1 -Dev）
.\.venv\Scripts\pytest.exe -q

# 3. 离线性能回归基准（250 帧流式、200 KB 入站翻译、端到端模拟）
.\.venv\Scripts\python.exe scripts\bench_local.py

# 4. 仓库零泄露脱敏门禁
.\.venv\Scripts\python.exe scripts\check_sanitized.py
```

*（可选：在仓库根目录建不入库的 `.sanitize-blocklist`，按行填 `sha256:<小写词 SHA-256 前 16 位>` 或 `port:<端口号>` 拦截私人词与本机端口；缺省时跳过私有规则并继续执行通用检查。）*

---

## 常见排障（Troubleshooting）

- **Cookie 失效（状态变为 `EXPIRED` 或触发验证）**：在看板内用 `↑` / `↓` 选中对应槽位后直接按 **`F2`**（会自动带入该槽位名），或在终端运行 `.\Start-GeminiPool.ps1 -Account <别名> -Refresh`，在独立隔离浏览器中重新登录后关窗即可自动导入。
- **某账号调用指定模型不可用 / 被自动跳过**：`gpool` 以账号的模型列表加网页对话策略为准；若某模型虽在列表里但对话策略未开放聊天入口（例如 Plus 账号未开放 `gemini-neon`、Pro 账号未开放 `gemini-carbon`），该槽位会将其标记锁定并在多号路由时自动跳过。可通过 `GET /v1/models` 查看当前账号可用模型，或切换到有权限的槽位。
- **需要走本机代理才能访问上游**：`gpool` 默认直连且不自动探测本机端口。可一次性保存代理（或在系统代理询问时选 `Y`），也可只对当前窗口临时设置：
  ```powershell
  .\gpool -Proxy http://127.0.0.1:<PROXY_PORT>
  # 或仅对当前窗口生效：
  $env:GPOOL_PROXY = "http://127.0.0.1:<PROXY_PORT>"
  .\gpool
  ```
- **直接运行 `gpool.exe` 只打印提示并以退出码 `2` 结束**：`.venv\Scripts\gpool.exe` 仅供启动器管道注入会话，请改用 `.\gpool` 启动。
- **客户端填 `localhost` 连不上**：Base URL 请填写 `http://127.0.0.1:<端口>/v1`。
- **拉取更新（`git pull`）后出现导入报错或特性未生效**：若更新涉及 `vendor/gemini_webapi` 或 `pyproject.toml` 依赖变更，请重新执行安装脚本刷新可编辑安装并清理旧副本：
  ```powershell
  .\scripts\setup.ps1
  # 如需彻底重建 .venv：
  .\scripts\setup.ps1 -Recreate
  ```
- **端口被占用或 Token 不匹配**：关闭已运行的旧网关窗口，或使用 `-Port <1024..65535>` 指定新端口。

---

## 隐私说明、许可证与上游致谢

- **隐私与零落盘设计**：所有上游对话默认启用**临时对话模式（`temporary=True`）**，不写入 Google 账号聊天记录；Cookie 轮转、请求日志与 `/v1/diag` 诊断全部常驻纯内存零盘缓存；本机 Token 与账号 Cookie 仅经当前用户 Windows DPAPI 加密存于 `.sessions\`。
- **开源协议**：本仓库整体采用 **GNU AGPL-3.0-or-later**（`AGPL-3.0-or-later`）开源，全文见 [`LICENSE`](LICENSE)。
- **上游版权致谢**：
  - 网关核心源自 [`Avasz/gemini-web-to-openai-proxy`](https://github.com/Avasz/gemini-web-to-openai-proxy)（`Copyright (c) 2026 avasz`，MIT 协议）。
  - 定制客户端 `vendor/gemini_webapi/` 源自 [`HanaokaYuzu/Gemini-API`](https://github.com/HanaokaYuzu/Gemini-API)（作者 `UZQueen`，`AGPL-3.0-or-later`），已按 AGPL-3.0 §5(a) 注明端点白名单、零盘缓存、显式代理开关与离线测试桩改造。
  - 完整上游版权声明与修改摘要见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
