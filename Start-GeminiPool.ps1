param(
    [string] $Account = "",
    [string] $Add = "",
    [switch] $Refresh,
    [switch] $NoTui,
    [switch] $CopyToken,
    [switch] $ShowToken,
    [switch] $SetupOpenCode,
    [switch] $ManualCookie,
    [string] $Proxy = "",
    [int] $Port = 48963
)

$ErrorActionPreference = "Stop"

# 从 PowerShell 7 启动 Windows PowerShell 5.1 时会继承带 PS7 模块目录的 PSModulePath，
# 自动加载 ConvertTo-SecureString 会命中不兼容的 PS7 安全模块；此处显式加载 5.1 自带版本。
if ($PSVersionTable.PSEdition -eq 'Desktop') {
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security') -ErrorAction Stop
}

$PortExplicit = $PSBoundParameters.ContainsKey("Port")
if ($PortExplicit -and ($Port -lt 1024 -or $Port -gt 65535)) {
    throw "端口必须在 1024..65535 之间（当前: $Port）。"
}

$PoolRoot     = $PSScriptRoot
$PythonExe    = Join-Path $PoolRoot ".venv\Scripts\python.exe"
$LegacyChrome = Join-Path $PoolRoot "chrome-profile"
$ProfilesDir  = Join-Path $PoolRoot "profiles"
$SessionsDir     = Join-Path $PoolRoot ".sessions"
$TokenFile       = Join-Path $SessionsDir ".token.sec"
$RenewTargetFile = Join-Path $SessionsDir ".renew_target"
$EscChar         = [char]27
$TokenPattern    = '^[0-9a-f]{64}$'
$ReservedDeviceNames = @(
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"
)
$ConfigFile          = Join-Path $SessionsDir "config.json"
$ConfigMaxBytes      = 65536
$DefaultPort         = 48963
$OpenCodeProviderId  = "gemini-web"

# ---------------- 本地偏好 (.sessions\config.json) / 代理 / OpenCode 辅助函数 ----------------
# 以下函数只依赖显式参数，便于在临时目录中离线单测。

function Test-GPoolReparsePoint([string] $Path) {
    if (-not $Path) { return $false }
    try {
        $attrs = [System.IO.File]::GetAttributes($Path)
    } catch [System.IO.FileNotFoundException] {
        return $false
    } catch [System.IO.DirectoryNotFoundException] {
        return $false
    } catch {
        return $true
    }
    return [bool]($attrs -band [System.IO.FileAttributes]::ReparsePoint)
}

function Resolve-GPoolFullPath([string] $Path) {
    # 按 PowerShell 当前位置（而非进程当前目录）把相对路径规范化为绝对文件系统路径。
    if (-not $Path) { return "" }
    try {
        return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    } catch {
        throw "无法解析路径：$Path（$($_.Exception.Message)）"
    }
}

function Test-GPoolNearestExistingDirReparse([string] $Dir) {
    # 待创建目录链上最近的已存在父目录若为符号链接/重解析点则返回 $true，避免 New-Item 穿行联接。
    $cur = $Dir
    while ($cur) {
        if (Test-Path -LiteralPath $cur) { return (Test-GPoolReparsePoint $cur) }
        $parent = Split-Path -Parent $cur
        if ($parent -eq $cur) { break }
        $cur = $parent
    }
    return $false
}

function Write-GPoolTempThenMove([string] $TempPath, [string] $Path, [string] $Text) {
    # 先写临时文件再替换目标（UTF-8 无 BOM）；任一步失败都删除临时文件，避免残留含敏感内容的临时文件。
    try {
        [System.IO.File]::WriteAllText($TempPath, $Text, (New-Object System.Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $TempPath -Destination $Path -Force -ErrorAction Stop
    } catch {
        $err = $_
        try {
            if ((-not (Test-GPoolReparsePoint $TempPath)) -and (Test-Path -LiteralPath $TempPath -PathType Leaf)) {
                Remove-Item -LiteralPath $TempPath -Force -Confirm:$false -ErrorAction SilentlyContinue
            }
        } catch {}
        throw $err
    }
}

function Test-GPoolPortValue($Value) {
    if ($null -eq $Value) { return $false }
    if (-not (($Value -is [int]) -or ($Value -is [long]) -or ($Value -is [int16]))) { return $false }
    return ($Value -ge 1024 -and $Value -le 65535)
}

function Test-GPoolProxyUrl([string] $Url) {
    if (-not $Url) { return $false }
    if ($Url.Length -gt 2048) { return $false }
    if ($Url -match '[\s\x00-\x1f\x7f]') { return $false }
    $uri = $null
    if (-not [System.Uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref] $uri)) { return $false }
    if (@("http", "https", "socks5", "socks5h") -notcontains $uri.Scheme.ToLowerInvariant()) { return $false }
    if (-not $uri.Host) { return $false }
    return $true
}

function Format-GPoolProxyDisplay([string] $Url) {
    $uri = $null
    if ($Url -and [System.Uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref] $uri) -and $uri.UserInfo) {
        return $Url.Replace($uri.UserInfo + "@", "***@")
    }
    return $Url
}

function Read-GPoolConfig([string] $Path, [int] $MaxBytes = 65536) {
    $result = @{}
    if (-not $Path) { return $result }
    $Path = Resolve-GPoolFullPath $Path
    $dir = Split-Path -Parent $Path
    if ((Test-GPoolReparsePoint $dir) -or (Test-GPoolReparsePoint $Path)) {
        Write-Host "[提示] 已忽略 .sessions\config.json：目标或其目录为符号链接/重解析点。" -ForegroundColor Yellow
        return $result
    }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $result }
    try {
        $info = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($info.Length -gt $MaxBytes) {
            Write-Host "[提示] 已忽略 .sessions\config.json：文件超过 $MaxBytes 字节上限。" -ForegroundColor Yellow
            return $result
        }
        $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        $obj = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
    } catch {
        Write-Host "[提示] 已忽略无法解析的 .sessions\config.json（可删除该文件后重试）。" -ForegroundColor Yellow
        return $result
    }
    if ($null -eq $obj -or -not ($obj -is [System.Management.Automation.PSCustomObject])) { return $result }
    $props = $obj.PSObject.Properties
    if ($props["proxy"]) {
        $pv = [string] $props["proxy"].Value
        if (Test-GPoolProxyUrl $pv) { $result["proxy"] = $pv }
    }
    if ($props["port"] -and (Test-GPoolPortValue $props["port"].Value)) {
        $result["port"] = [int] $props["port"].Value
    }
    if ($props["proxy_prompt_dismissed"] -and ($props["proxy_prompt_dismissed"].Value -eq $true)) {
        $result["proxy_prompt_dismissed"] = $true
    }
    return $result
}

function Write-GPoolConfig([string] $Path, [hashtable] $Config, [int] $MaxBytes = 65536) {
    # 白名单写入：仅保存 proxy / port / proxy_prompt_dismissed 三项非敏感偏好，绝不写入 Token 或 Cookie。
    if (-not $Path) { throw "未指定 .sessions\config.json 路径。" }
    $Path = Resolve-GPoolFullPath $Path
    $dir = Split-Path -Parent $Path
    if ((Test-GPoolReparsePoint $dir) -or (Test-GPoolReparsePoint $Path) -or (Test-GPoolNearestExistingDirReparse $dir)) {
        throw "拒绝写入 .sessions\config.json：目标或其目录为符号链接/重解析点。"
    }
    if ($dir -and -not (Test-Path -LiteralPath $dir -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $clean = [ordered]@{}
    if ($Config) {
        if ($Config.ContainsKey("proxy") -and (Test-GPoolProxyUrl ([string] $Config["proxy"]))) {
            $clean["proxy"] = [string] $Config["proxy"]
        }
        if ($Config.ContainsKey("port") -and (Test-GPoolPortValue $Config["port"])) {
            $clean["port"] = [int] $Config["port"]
        }
        if ($Config.ContainsKey("proxy_prompt_dismissed") -and ($Config["proxy_prompt_dismissed"] -eq $true)) {
            $clean["proxy_prompt_dismissed"] = $true
        }
    }
    $json = "{}"
    if ($clean.Count -gt 0) { $json = $clean | ConvertTo-Json -Depth 3 }
    if ($json.Length -gt $MaxBytes) { throw "配置内容超过 $MaxBytes 字节上限，已拒绝写入。" }
    $tmp = "$Path.tmp"
    if (Test-GPoolReparsePoint $tmp) { throw "拒绝写入 .sessions\config.json：临时文件为符号链接/重解析点。" }
    Write-GPoolTempThenMove -TempPath $tmp -Path $Path -Text $json
}

function Resolve-GPoolPort([bool] $Explicit, [int] $CliPort, [hashtable] $Config, [int] $Default = 48963) {
    if ($Explicit) { return $CliPort }
    if ($Config -and $Config.ContainsKey("port") -and (Test-GPoolPortValue $Config["port"])) {
        return [int] $Config["port"]
    }
    return $Default
}

function Get-GPoolEnvProxy {
    foreach ($name in @("GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")) {
        $val = [System.Environment]::GetEnvironmentVariable($name, [System.EnvironmentVariableTarget]::Process)
        if ($val -and $val.Trim()) { return $val.Trim() }
    }
    return ""
}

function Resolve-GPoolProxy([string] $EnvProxy, [hashtable] $Config) {
    if ($EnvProxy) { return @{ Source = "env"; Url = $EnvProxy } }
    if ($Config -and $Config.ContainsKey("proxy") -and (Test-GPoolProxyUrl ([string] $Config["proxy"]))) {
        return @{ Source = "config"; Url = [string] $Config["proxy"] }
    }
    return @{ Source = "direct"; Url = "" }
}

function ConvertFrom-GPoolWinProxyServer([string] $ProxyServer) {
    # 兼容 host:port / http://host:port / https=host:port;http=host:port / socks=host:port 等常见格式。
    if (-not $ProxyServer) { return "" }
    $raw = $ProxyServer.Trim()
    if (-not $raw) { return "" }
    $entries = @{}
    $plain = ""
    foreach ($part in ($raw -split ";")) {
        $item = $part.Trim()
        if (-not $item) { continue }
        $eq = $item.IndexOf("=")
        if ($eq -gt 0 -and ($item.Substring(0, $eq) -notmatch "[:/]")) {
            $key = $item.Substring(0, $eq).Trim().ToLowerInvariant()
            $val = $item.Substring($eq + 1).Trim()
            if ($val -and -not $entries.ContainsKey($key)) { $entries[$key] = $val }
        } elseif (-not $plain) {
            $plain = $item
        }
    }
    $candidates = @()
    if ($plain) { $candidates += ,@("http", $plain) }
    foreach ($key in @("https", "http")) {
        if ($entries.ContainsKey($key)) { $candidates += ,@("http", $entries[$key]) }
    }
    if ($entries.ContainsKey("socks")) { $candidates += ,@("socks5", $entries["socks"]) }
    foreach ($cand in $candidates) {
        $val = [string] $cand[1]
        if ($val -match "^[A-Za-z][A-Za-z0-9+.-]*://") { $url = $val } else { $url = "$($cand[0])://$val" }
        $url = $url.TrimEnd("/")
        if (Test-GPoolProxyUrl $url) { return $url }
    }
    return ""
}

function Get-GPoolSystemProxyFromValues($ProxyEnable, $ProxyServer) {
    if ($null -eq $ProxyEnable) { return "" }
    $enabled = 0
    if (-not [int]::TryParse([string] $ProxyEnable, [ref] $enabled)) { return "" }
    if ($enabled -ne 1) { return "" }
    if (-not $ProxyServer) { return "" }
    return (ConvertFrom-GPoolWinProxyServer ([string] $ProxyServer))
}

function Get-GPoolWindowsSystemProxy([string] $KeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings") {
    # 只读：仅读取当前用户 Internet Settings 的 ProxyEnable / ProxyServer，绝不写注册表。
    try {
        $props = Get-ItemProperty -LiteralPath $KeyPath -ErrorAction Stop
    } catch {
        return ""
    }
    return (Get-GPoolSystemProxyFromValues $props.ProxyEnable $props.ProxyServer)
}

function Test-GPoolInteractiveConsole {
    try {
        if (-not [Environment]::UserInteractive) { return $false }
        if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) { return $false }
        return $true
    } catch {
        return $false
    }
}

function Read-GPoolYesNo([string] $Question) {
    for ($i = 0; $i -lt 3; $i++) {
        $ans = Read-Host $Question
        $t = ""
        if ($null -ne $ans) { $t = $ans.Trim() }
        if ((-not $t) -or ($t -match "^(?i)y(es)?$")) { return $true }
        if ($t -match "^(?i)n(o)?$") { return $false }
        Write-Host "[提示] 请输入 Y 或 N（直接回车视为 Y）。" -ForegroundColor Yellow
    }
    return $false
}

function Set-GPoolJsonProperty($Object, [string] $Name, $Value) {
    if ($Object.PSObject.Properties[$Name]) {
        $Object.PSObject.Properties[$Name].Value = $Value
    } else {
        $Object | Add-Member -NotePropertyName $Name -NotePropertyValue $Value
    }
}

function Get-GPoolJsonObjectProperty($Object, [string] $Name) {
    $prop = $Object.PSObject.Properties[$Name]
    if (-not $prop) { return $null }
    if ($null -ne $prop.Value -and ($prop.Value -is [System.Management.Automation.PSCustomObject])) { return $prop.Value }
    throw "现有 OpenCode 配置中的 `"$Name`" 不是 JSON 对象，已中止且未做任何修改。"
}

function Get-GPoolOpenCodeConfigPath {
    if ($env:GPOOL_OPENCODE_CONFIG -and $env:GPOOL_OPENCODE_CONFIG.Trim()) {
        return (Resolve-GPoolFullPath $env:GPOOL_OPENCODE_CONFIG.Trim())
    }
    return (Resolve-GPoolFullPath (Join-Path $HOME ".config\opencode\opencode.json"))
}

function Test-GPoolOpenCodeHasProvider([string] $Path) {
    # 返回 $true 表示无需（或不宜）再询问：已含 gemini-web（v2 providers 或 1.x 单数 provider），或文件不可安全解析。
    try {
        $Path = Resolve-GPoolFullPath $Path
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
        if (Test-GPoolReparsePoint $Path) { return $true }
        $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        $root = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
        if ($null -eq $root -or -not ($root -is [System.Management.Automation.PSCustomObject])) { return $true }
        foreach ($key in @("providers", "provider")) {
            $prov = $root.PSObject.Properties[$key]
            if (-not $prov -or $null -eq $prov.Value) { continue }
            if (-not ($prov.Value -is [System.Management.Automation.PSCustomObject])) { continue }
            if ($prov.Value.PSObject.Properties["gemini-web"]) { return $true }
        }
        return $false
    } catch {
        return $true
    }
}

function Merge-GPoolOpenCodeConfig([string] $Path, [int] $Port, [string] $Token) {
    # 仅增量合并 providers."gemini-web"，完整保留其他 provider 与自定义字段；全程不回显 Token。
    if (-not $Path) { throw "未指定 OpenCode 配置文件路径。" }
    if ($Token -cnotmatch '^[0-9a-f]{64}$') { throw "本机 API Token 格式无效，已中止写入 OpenCode 配置。" }
    if ($Port -lt 1024 -or $Port -gt 65535) { throw "端口必须在 1024..65535 之间。" }
    $Path = Resolve-GPoolFullPath $Path
    $dir = Split-Path -Parent $Path
    if ((Test-GPoolReparsePoint $Path) -or ($dir -and (Test-GPoolReparsePoint $dir))) {
        throw "拒绝写入 OpenCode 配置：$Path 或其所在目录为符号链接/重解析点。"
    }
    if ($dir -and (Test-GPoolNearestExistingDirReparse $dir)) {
        throw "拒绝写入 OpenCode 配置：$Path 的待创建目录位于符号链接/重解析点之下，已中止且未做任何修改。"
    }

    $exists = Test-Path -LiteralPath $Path
    $root = $null
    if ($exists) {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "OpenCode 配置路径不是普通文件：$Path" }
        $info = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($info.Length -gt 4MB) { throw "OpenCode 配置文件超过 4 MB，已中止且未做任何修改：$Path" }
        $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        try {
            $root = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
        } catch {
            $root = $null
        }
        if ($null -eq $root -or -not ($root -is [System.Management.Automation.PSCustomObject])) {
            throw "现有 OpenCode 配置不是合法的 JSON 对象（$Path），已中止且未做任何修改；请先修复或移走该文件后重试。"
        }
    } else {
        $root = New-Object PSObject
    }

    if ($root.PSObject.Properties["provider"] -and -not $root.PSObject.Properties["providers"]) {
        throw ("检测到 OpenCode 1.x 旧版单数 `"provider`" 配置结构（$Path），为避免写入不兼容字段已中止且未做任何修改。" +
            "请手动在 `"provider`" 下添加 `"gemini-web`"：npm 填 `"@ai-sdk/openai-compatible`"，" +
            "options.baseURL 填 http://127.0.0.1:$Port/v1，options.apiKey 填本机 Token（可用 .\gpool -CopyToken 静默复制）。")
    }

    $providers = Get-GPoolJsonObjectProperty $root "providers"
    if ($null -eq $providers) {
        $providers = New-Object PSObject
        Set-GPoolJsonProperty $root "providers" $providers
    }
    $gw = $null
    $gwProp = $providers.PSObject.Properties["gemini-web"]
    if ($gwProp -and ($gwProp.Value -is [System.Management.Automation.PSCustomObject])) { $gw = $gwProp.Value }
    if ($null -eq $gw) { $gw = New-Object PSObject }
    if (-not $gw.PSObject.Properties["name"]) { Set-GPoolJsonProperty $gw "name" "Gemini Web" }
    if (-not $gw.PSObject.Properties["package"]) { Set-GPoolJsonProperty $gw "package" "@opencode/ai/providers/openai-compatible" }

    $settings = $null
    $sProp = $gw.PSObject.Properties["settings"]
    if ($sProp -and ($sProp.Value -is [System.Management.Automation.PSCustomObject])) { $settings = $sProp.Value }
    if ($null -eq $settings) { $settings = New-Object PSObject }
    Set-GPoolJsonProperty $settings "baseURL" "http://127.0.0.1:$Port/v1"
    Set-GPoolJsonProperty $settings "apiKey" $Token
    Set-GPoolJsonProperty $settings "timeout" $false
    Set-GPoolJsonProperty $settings "headerTimeout" $false
    Set-GPoolJsonProperty $settings "chunkTimeout" $false
    Set-GPoolJsonProperty $gw "settings" $settings

    $models = $null
    $mProp = $gw.PSObject.Properties["models"]
    if ($mProp -and ($mProp.Value -is [System.Management.Automation.PSCustomObject])) { $models = $mProp.Value }
    if ($null -eq $models) { $models = New-Object PSObject }
    $modelDefs = ConvertFrom-Json -InputObject (
        '{"gemini-4-hydrogen":{"name":"Hydrogen Fast (Web)","capabilities":{"tools":true},"limit":{"context":48000,"output":16384}},' +
        '"gemini-4-hydrogen-deep":{"name":"Hydrogen Deep Think (Web)","capabilities":{"tools":true},"limit":{"context":48000,"output":16384}},' +
        '"gemini-neon":{"name":"Neon (Web)","capabilities":{"tools":true},"limit":{"context":48000,"output":16384}},' +
        '"gemini-carbon":{"name":"Carbon Queued (Web)","capabilities":{"tools":true},"limit":{"context":48000,"output":16384}}}'
    )
    foreach ($def in $modelDefs.PSObject.Properties) {
        Set-GPoolJsonProperty $models $def.Name $def.Value
    }
    Set-GPoolJsonProperty $gw "models" $models
    Set-GPoolJsonProperty $providers "gemini-web" $gw

    if (-not $root.PSObject.Properties["model"]) { Set-GPoolJsonProperty $root "model" "gemini-web/gemini-4-hydrogen" }
    if (-not $root.PSObject.Properties["small_model"]) { Set-GPoolJsonProperty $root "small_model" "gemini-web/gemini-neon" }

    $json = ConvertTo-Json -InputObject $root -Depth 64

    $backup = ""
    if ($exists) {
        $backup = "$Path.bak"
        if (Test-GPoolReparsePoint $backup) { throw "拒绝写入备份：$backup 为符号链接/重解析点，已中止且未做任何修改。" }
        Copy-Item -LiteralPath $Path -Destination $backup -Force
    } elseif ($dir -and -not (Test-Path -LiteralPath $dir -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $tmp = "$Path.gpool.tmp"
    if (Test-GPoolReparsePoint $tmp) { throw "拒绝写入：临时文件 $tmp 为符号链接/重解析点。" }
    Write-GPoolTempThenMove -TempPath $tmp -Path $Path -Text $json
    return @{ Path = $Path; Backup = $backup; Created = (-not $exists) }
}

# ---------------- 隔离浏览器：寻路 / 启动参数 / 两阶段自动取号辅助函数 ----------------
# 同样只依赖显式参数（或可覆盖的候选列表），便于在临时目录中离线单测；注册表只读。

function Get-GPoolDbscDisableList {
    return "EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsFederatedRegistration,DeviceBoundSessionsForRestrictedSites,EnableBoundSessionCredentialsContinuity,EnableChromeRefreshTokenBinding,EnableChromeRefreshTokenBindingUpgrade,EnableCookieBindingCookieUpgrade"
}

function ConvertFrom-GPoolAppPathValue([string] $Value) {
    # App Paths 默认值可能带引号或环境变量（如 "%ProgramFiles%\...\chrome.exe"）。
    if (-not $Value) { return "" }
    $v = $Value.Trim().Trim('"').Trim()
    if (-not $v) { return "" }
    return [Environment]::ExpandEnvironmentVariables($v)
}

function Get-GPoolAppPathRegistryValue([string] $Key) {
    # 只读：读取 App Paths 键的默认值，键不存在或无权限时返回空串，绝不写注册表。
    if (-not $Key) { return "" }
    try {
        $item = Get-Item -LiteralPath $Key -ErrorAction Stop
        return (ConvertFrom-GPoolAppPathValue ([string] $item.GetValue("")))
    } catch {
        return ""
    }
}

function Get-GPoolBrowserCandidates([string] $Kind, [string[]] $RegistryKeys = $null) {
    if ($Kind -eq "chrome") {
        $rel = "Google\Chrome\Application\chrome.exe"
        $exeName = "chrome.exe"
    } elseif ($Kind -eq "edge") {
        $rel = "Microsoft\Edge\Application\msedge.exe"
        $exeName = "msedge.exe"
    } else {
        throw "未知浏览器类型：$Kind"
    }
    $list = @()
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LocalAppData)) {
        if ($base) { $list += (Join-Path $base $rel) }
    }
    if ($null -eq $RegistryKeys) {
        $RegistryKeys = @(
            "HKCU:\Software\Microsoft\Windows\CurrentVersion\App Paths\$exeName",
            "HKLM:\Software\Microsoft\Windows\CurrentVersion\App Paths\$exeName"
        )
    }
    foreach ($key in $RegistryKeys) {
        $val = Get-GPoolAppPathRegistryValue $key
        if ($val) { $list += $val }
    }
    return ,$list
}

function Test-GPoolBrowserExe([string] $Path, [string] $ExeName) {
    # 命中路径必须是绝对路径、真实存在的普通文件、文件名符合预期，且自身及所在目录均非重解析点。
    if (-not $Path) { return $false }
    if ($Path -match '[\x00-\x1f"]') { return $false }
    try {
        if (-not [System.IO.Path]::IsPathRooted($Path)) { return $false }
        if ($ExeName -and ([System.IO.Path]::GetFileName($Path) -ne $ExeName)) { return $false }
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
        if (Test-GPoolReparsePoint $Path) { return $false }
        $parent = Split-Path -Parent $Path
        if ($parent -and (Test-GPoolReparsePoint $parent)) { return $false }
    } catch {
        return $false
    }
    return $true
}

function Resolve-GPoolBrowser {
    param(
        [string[]] $ChromeCandidates = $null,
        [string[]] $EdgeCandidates = $null
    )
    # Google Chrome 优先（3 个标准路径 + App Paths 注册表），未安装时回退同内核 Microsoft Edge。
    if ($null -eq $ChromeCandidates) { $ChromeCandidates = Get-GPoolBrowserCandidates -Kind "chrome" }
    if ($null -eq $EdgeCandidates) { $EdgeCandidates = Get-GPoolBrowserCandidates -Kind "edge" }
    foreach ($c in $ChromeCandidates) {
        if (Test-GPoolBrowserExe -Path $c -ExeName "chrome.exe") {
            return @{ Kind = "chrome"; Name = "Google Chrome"; Path = [string] $c }
        }
    }
    foreach ($c in $EdgeCandidates) {
        if (Test-GPoolBrowserExe -Path $c -ExeName "msedge.exe") {
            return @{ Kind = "edge"; Name = "Microsoft Edge"; Path = [string] $c }
        }
    }
    throw "未找到可用的 Google Chrome 或 Microsoft Edge（已检查标准安装路径与 App Paths 注册表）。请安装 Google Chrome（推荐）或 Microsoft Edge 后重试。"
}

function Test-GPoolProfileDirSafe([string] $Dir) {
    # 隔离配置目录自身及最近已存在的祖先目录均不得为符号链接/重解析点。
    # 直接父目录（profiles\ 或仓库根）也必须是普通目录；更上层目录保持宽容（允许整仓迁移到联接点下）。
    if (-not $Dir) { return $false }
    if (Test-GPoolReparsePoint $Dir) { return $false }
    $parent = Split-Path -Parent $Dir
    if ($parent -and (Test-GPoolReparsePoint $parent)) { return $false }
    if (Test-GPoolNearestExistingDirReparse $Dir) { return $false }
    return $true
}

function ConvertTo-GPoolBrowserProxy([string] $Url) {
    # Chromium 的 --proxy-server 不识别 socks5h:// 且不支持内嵌账号密码：规范化为 scheme://host:port。
    if (-not (Test-GPoolProxyUrl $Url)) { return "" }
    $uri = New-Object System.Uri($Url)
    $scheme = $uri.Scheme.ToLowerInvariant()
    if ($scheme -eq "socks5h") { $scheme = "socks5" }
    $hostPart = $uri.Host
    if ($hostPart.Contains(":") -and -not $hostPart.StartsWith("[")) { $hostPart = "[$hostPart]" }
    $portPart = ""
    if ($uri.Port -gt 0) {
        $portPart = ":$($uri.Port)"
    } else {
        $m = [regex]::Match($Url, '^[A-Za-z][A-Za-z0-9+.-]*://(?:[^@/]*@)?(?:\[[^\]]*\]|[^:/]*):(\d{1,5})')
        if ($m.Success) { $portPart = ":$($m.Groups[1].Value)" }
    }
    return "${scheme}://$hostPart$portPart"
}

function Get-GPoolBrowserArgs([string] $ProfileDir, [string] $ProxyUrl = "", [switch] $Manual) {
    # 阶段 1（默认）严禁任何调试/自动化参数；仅手动剪贴板模式额外打开 DevTools。
    $list = @(
        "--user-data-dir=`"$ProfileDir`"",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=$(Get-GPoolDbscDisableList)"
    )
    $bp = ConvertTo-GPoolBrowserProxy $ProxyUrl
    if ($bp) { $list += "--proxy-server=`"$bp`"" }
    if ($Manual) { $list += "--auto-open-devtools-for-tabs" }
    $list += "https://gemini.google.com/app"
    return $list
}

function Test-GPoolProfileInUse([string] $ProfileDir) {
    # 浏览器运行期间独占持有 <profile>\lockfile（只允许他人读）；以读写方式试开失败即视为仍被占用。
    if (-not $ProfileDir) { return $false }
    $lock = Join-Path $ProfileDir "lockfile"
    if (Test-GPoolReparsePoint $lock) { return $true }
    if (-not (Test-Path -LiteralPath $lock -PathType Leaf)) { return $false }
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($lock, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::Read)
        return $false
    } catch [System.IO.FileNotFoundException] {
        return $false
    } catch [System.IO.DirectoryNotFoundException] {
        return $false
    } catch {
        return $true
    } finally {
        if ($fs) { $fs.Dispose() }
    }
}

function Wait-GPoolProfileReleased([string] $ProfileDir, [int] $TimeoutMs = 8000) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while (Test-GPoolProfileInUse $ProfileDir) {
        if ($sw.ElapsedMilliseconds -ge $TimeoutMs) { return $false }
        Start-Sleep -Milliseconds 150
    }
    return $true
}

function Test-GPoolProfileCommandLine([string] $CommandLine, [string] $ProfileDir) {
    if (-not $CommandLine -or -not $ProfileDir) { return $false }
    # 引号必须成对，且参数须以空白或行首开头、以空白或行尾结束，避免 "<目录> 后缀" 或 --foo--user-data-dir 误命中。
    $esc = [regex]::Escape($ProfileDir)
    $pattern = '(?:^|\s)--user-data-dir=(?:"' + $esc + '"|' + $esc + ')(?=\s|$)'
    return [regex]::IsMatch($CommandLine, $pattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
}

function Get-GPoolProfileBrowserProcesses([string] $ProfileDir) {
    # 只匹配命令行中 --user-data-dir 精确等于本槽位隔离目录的 chrome.exe / msedge.exe，绝不触碰日常浏览器。
    $found = @()
    try {
        $rows = Get-CimInstance -ClassName Win32_Process -Filter "Name='chrome.exe' OR Name='msedge.exe'" -ErrorAction Stop
    } catch {
        return ,$found
    }
    foreach ($row in $rows) {
        if (Test-GPoolProfileCommandLine ([string] $row.CommandLine) $ProfileDir) {
            try { $found += (Get-Process -Id ([int] $row.ProcessId) -ErrorAction Stop) } catch {}
        }
    }
    return ,$found
}

function Stop-GPoolProfileBrowser($Proc, [string] $ProfileDir, [int] $GraceMs = 4000) {
    # 先 CloseMainWindow 让浏览器优雅落盘 Cookie，最多等待 GraceMs；仍未退出再受控结束该隔离进程。
    $targets = @()
    if ($Proc) {
        try { if (-not $Proc.HasExited) { $targets += $Proc } } catch {}
    }
    foreach ($p in (Get-GPoolProfileBrowserProcesses $ProfileDir)) {
        if (-not ($targets | Where-Object { $_.Id -eq $p.Id })) { $targets += $p }
    }
    foreach ($p in $targets) {
        try {
            $p.Refresh()
            if ($p.MainWindowHandle -ne [IntPtr]::Zero) { [void] $p.CloseMainWindow() }
        } catch {}
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    foreach ($p in $targets) {
        $left = [int] [Math]::Max(0, $GraceMs - $sw.ElapsedMilliseconds)
        try { [void] $p.WaitForExit($left) } catch {}
    }
    foreach ($p in $targets) {
        try {
            if (-not $p.HasExited) {
                $p.Kill()
                [void] $p.WaitForExit(2000)
            }
        } catch {}
    }
}

function ConvertFrom-GPoolBrowserAuthOutput([string] $Stdout, [int] $ExitCode) {
    # 解析 app.browser_auth 的单行 JSON；任何异常都归为 cdp_unavailable，且 Reason 绝不含 Cookie。
    $res = @{ Ok = $false; Code = "cdp_unavailable"; Cookie = ""; Reason = ""; ExitCode = $ExitCode }
    $line = ""
    if ($Stdout) {
        $lines = @($Stdout -split "`r?`n" | Where-Object { $_.Trim() })
        if ($lines.Count -gt 0) { $line = $lines[$lines.Count - 1].Trim() }
    }
    if (-not $line) {
        $res.Reason = "取号子进程无输出（ExitCode=$ExitCode）"
        return $res
    }
    try {
        $obj = ConvertFrom-Json -InputObject $line -ErrorAction Stop
    } catch {
        $res.Reason = "取号子进程输出无法解析（ExitCode=$ExitCode）"
        return $res
    }
    if ($null -eq $obj -or -not ($obj -is [System.Management.Automation.PSCustomObject])) {
        $res.Reason = "取号子进程输出结构异常（ExitCode=$ExitCode）"
        return $res
    }
    $props = $obj.PSObject.Properties
    if ($ExitCode -eq 0 -and $props["ok"] -and ($props["ok"].Value -eq $true) -and $props["cookie"]) {
        $cookie = [string] $props["cookie"].Value
        if ($cookie -and $cookie.Contains("__Secure-1PSID")) {
            $res.Ok = $true
            $res.Code = "ok"
            $res.Cookie = $cookie
            return $res
        }
        $res.Code = "missing_psid"
        return $res
    }
    $code = ""
    if ($props["code"]) { $code = [string] $props["code"].Value }
    if ($code -eq "missing_psid" -and $ExitCode -eq 10) {
        $res.Code = "missing_psid"
        return $res
    }
    $reason = ""
    if ($props["reason"]) { $reason = [string] $props["reason"].Value }
    if ($reason.Length -gt 200) { $reason = $reason.Substring(0, 200) }
    if (-not $reason) { $reason = "ExitCode=$ExitCode" }
    $res.Reason = $reason
    return $res
}

function Invoke-GPoolBrowserAuth([string] $PythonExe, [string] $WorkDir, [string] $ProfileDir, [string] $BrowserExe, [int] $TimeoutSec = 10) {
    # 阶段 2：经重定向的 stdout 管道在内存中读取 app.browser_auth 结果（非 TTY），全程不落盘、不碰剪贴板。
    foreach ($p in @($ProfileDir, $BrowserExe)) {
        if ((-not $p) -or $p.Contains('"') -or $p.EndsWith("\")) {
            return @{ Ok = $false; Code = "cdp_unavailable"; Cookie = ""; Reason = "路径参数非法"; ExitCode = -1 }
        }
    }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PythonExe
    $psi.Arguments = "-B -m app.browser_auth --profile-dir `"$ProfileDir`" --browser-exe `"$BrowserExe`" --timeout $TimeoutSec"
    $psi.WorkingDirectory = $WorkDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
    } catch {
        return @{ Ok = $false; Code = "cdp_unavailable"; Cookie = ""; Reason = "无法启动取号子进程"; ExitCode = -1 }
    }
    try {
        $proc.StandardInput.Close()
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        # 子进程自身超时 = 等待配置目录释放 + TimeoutSec；此处再留足余量，防止任何情况下无限挂起。
        if (-not $proc.WaitForExit(($TimeoutSec + 30) * 1000)) {
            try { $proc.Kill() } catch {}
            return @{ Ok = $false; Code = "cdp_unavailable"; Cookie = ""; Reason = "取号子进程超时"; ExitCode = -1 }
        }
        $proc.WaitForExit()
        $stdout = $outTask.Result
        [void] $errTask.Result
        return (ConvertFrom-GPoolBrowserAuthOutput -Stdout $stdout -ExitCode $proc.ExitCode)
    } finally {
        try { if (-not $proc.HasExited) { $proc.Kill() } } catch {}
        $proc.Dispose()
    }
}

function Read-GPoolKeyChoice {
    # 返回 enter / manual / cancel；输入被重定向（无法读键）时返回 cancel。
    try {
        if ([Console]::IsInputRedirected) { return "cancel" }
        while ([Console]::KeyAvailable) { [void] [Console]::ReadKey($true) }
        while ($true) {
            $k = [Console]::ReadKey($true)
            if ($k.Key -eq [ConsoleKey]::Enter) { return "enter" }
            if ($k.Key -eq [ConsoleKey]::M) { return "manual" }
            if ($k.Key -eq [ConsoleKey]::Escape) { return "cancel" }
        }
    } catch {
        return "cancel"
    }
}

function Wait-GPoolPhase1Login($Proc, [string] $ProfileDir, [int] $PollMs = 150) {
    # 双触发：浏览器（含同目录残留进程）已退出 -> closed；回车 -> 优雅关闭后 closed；M -> manual；Esc -> cancel。
    $canReadKeys = $true
    try { if ([Console]::IsInputRedirected) { $canReadKeys = $false } } catch { $canReadKeys = $false }
    if ($canReadKeys) {
        try { while ([Console]::KeyAvailable) { [void] [Console]::ReadKey($true) } } catch { $canReadKeys = $false }
    }
    while ($true) {
        $exited = $true
        if ($Proc) {
            try { $exited = $Proc.HasExited } catch { $exited = $true }
        }
        if ($exited -and -not (Test-GPoolProfileInUse $ProfileDir)) { return "closed" }
        if ($canReadKeys) {
            $avail = $false
            try { $avail = [Console]::KeyAvailable } catch { $canReadKeys = $false }
            if ($avail) {
                $k = [Console]::ReadKey($true)
                if ($k.Key -eq [ConsoleKey]::Enter) {
                    Write-Host "[处理中] 正在关闭独立浏览器（最多等待 4 秒让其保存登录状态）..." -ForegroundColor DarkCyan
                    Stop-GPoolProfileBrowser -Proc $Proc -ProfileDir $ProfileDir -GraceMs 4000
                    return "closed"
                }
                if ($k.Key -eq [ConsoleKey]::M) {
                    Stop-GPoolProfileBrowser -Proc $Proc -ProfileDir $ProfileDir -GraceMs 4000
                    return "manual"
                }
                if ($k.Key -eq [ConsoleKey]::Escape) { return "cancel" }
            }
        }
        Start-Sleep -Milliseconds $PollMs
    }
}

# 端口优先级：命令行显式 -Port > .sessions\config.json 合法 port > 默认 48963
$GPoolConfig = Read-GPoolConfig -Path $ConfigFile -MaxBytes $ConfigMaxBytes
$Port = Resolve-GPoolPort -Explicit $PortExplicit -CliPort $Port -Config $GPoolConfig -Default $DefaultPort

function Set-GPoolTitle([string] $Sub = "Gemini Web Pool (127.0.0.1:$Port)") {
    $full = "GPool - $Sub"
    try { $Host.UI.RawUI.WindowTitle = $full } catch {}
    try { [Console]::Write("$EscChar]0;$full$([char]7)") } catch {}
}

function Ensure-SessionsDir {
    if (-not (Test-Path -LiteralPath $SessionsDir)) {
        New-Item -ItemType Directory -Force -Path $SessionsDir | Out-Null
    }
}

function Unprotect-DpapiFile([string] $FilePath) {
    $rawSec = (Get-Content -LiteralPath $FilePath -Raw).Trim()
    if (-not $rawSec) { return "" }
    $sec = $rawSec | ConvertTo-SecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Protect-DpapiFile([string] $FilePath, [string] $PlainText) {
    $secInput = ConvertTo-SecureString -String $PlainText -AsPlainText -Force
    $encrypted = $secInput | ConvertFrom-SecureString
    Set-Content -LiteralPath $FilePath -Value $encrypted -Encoding ASCII -NoNewline
}

function New-RandomHexToken {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
        return ([BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    } finally {
        [Array]::Clear($bytes, 0, $bytes.Length)
        $rng.Dispose()
    }
}

function Get-OrCreateGPoolToken {
    if ($env:GPOOL_TOKEN) {
        $envTok = $env:GPOOL_TOKEN.Trim()
        if ($envTok -cnotmatch $TokenPattern) {
            throw "环境变量 GPOOL_TOKEN 必须是 64 位小写十六进制字符串。"
        }
        return $envTok
    }

    Ensure-SessionsDir
    if (Test-Path -LiteralPath $TokenFile) {
        try {
            $saved = (Unprotect-DpapiFile -FilePath $TokenFile).Trim()
            if ($saved -cmatch $TokenPattern) {
                return $saved
            }
        } catch {
            Write-Host "[提示] 本机 .sessions\.token.sec 无法解密（可能来自其他 Windows 用户），正在重新生成随机 Token..." -ForegroundColor Yellow
        }
    }

    $generated = New-RandomHexToken
    Protect-DpapiFile -FilePath $TokenFile -PlainText $generated
    Write-Host "[已初始化] 已生成本机随机 API Token 并经当前用户 DPAPI 加密保存至 .sessions\.token.sec（可用 -CopyToken 复制供 OpenCode 配置）。" -ForegroundColor Cyan
    return $generated
}

$ApiToken = Get-OrCreateGPoolToken

if ($CopyToken) {
    Set-Clipboard -Value $ApiToken
    Write-Host "[已复制] 本机 GPool API Token 已静默复制到剪贴板（全程不明文回显）。" -ForegroundColor Green
    if (-not $ShowToken) {
        return
    }
}

if ($ShowToken) {
    Write-Output $ApiToken
    return
}

# -Proxy <url|direct>：保存/清除上游代理偏好（仅写入 .sessions\config.json 的非敏感字段）
# 本次生效的代理只经 Start-PoolGateway 注入网关子进程环境，绝不修改当前 PowerShell 进程的 $env:GPOOL_PROXY。
$CliProxy = ""
if ($PSBoundParameters.ContainsKey("Proxy")) {
    $proxyArg = ""
    if ($null -ne $Proxy) { $proxyArg = $Proxy.Trim() }
    if (@("direct", "none") -contains $proxyArg.ToLowerInvariant()) {
        Ensure-SessionsDir
        $cfgEdit = Read-GPoolConfig -Path $ConfigFile -MaxBytes $ConfigMaxBytes
        [void] $cfgEdit.Remove("proxy")
        $cfgEdit["proxy_prompt_dismissed"] = $true
        Write-GPoolConfig -Path $ConfigFile -Config $cfgEdit -MaxBytes $ConfigMaxBytes
        Write-Host "[已清除] 已移除 .sessions\config.json 中保存的上游代理。" -ForegroundColor Green
        if (Get-GPoolEnvProxy) {
            Write-Host "[提示] 当前进程仍设置了代理环境变量（GPOOL_PROXY / HTTPS_PROXY / HTTP_PROXY），本次运行仍走该代理。" -ForegroundColor Yellow
        }
    } elseif (Test-GPoolProxyUrl $proxyArg) {
        Ensure-SessionsDir
        $cfgEdit = Read-GPoolConfig -Path $ConfigFile -MaxBytes $ConfigMaxBytes
        $cfgEdit["proxy"] = $proxyArg
        Write-GPoolConfig -Path $ConfigFile -Config $cfgEdit -MaxBytes $ConfigMaxBytes
        $CliProxy = $proxyArg
        Write-Host "[已保存] 上游代理 $(Format-GPoolProxyDisplay $proxyArg) 已写入 .sessions\config.json，并用于本次运行。" -ForegroundColor Green
    } else {
        throw "-Proxy 仅支持 http / https / socks5 / socks5h 代理 URL（如 http://127.0.0.1:<PROXY_PORT>），或 direct / none 清除已保存的代理。"
    }
    $GPoolConfig = Read-GPoolConfig -Path $ConfigFile -MaxBytes $ConfigMaxBytes
}

# -SetupOpenCode：将 gemini-web 增量合并进 OpenCode 配置（先备份 .bak，零明文回显 Token）
if ($SetupOpenCode) {
    $ocPath = Get-GPoolOpenCodeConfigPath
    try {
        $ocResult = Merge-GPoolOpenCodeConfig -Path $ocPath -Port $Port -Token $ApiToken
    } catch {
        throw "[OpenCode] 写入失败：$($_.Exception.Message)"
    }
    if ($ocResult.Created) {
        Write-Host "[已写入] 已新建 OpenCode 配置 $ocPath 并接入 gemini-web（Base URL: http://127.0.0.1:$Port/v1，API Key 已写入但不回显）。" -ForegroundColor Green
    } else {
        Write-Host "[已合并] 已将 gemini-web 增量合并到 $ocPath（原文件已备份为 $($ocResult.Backup)，其余 provider 与自定义字段原样保留，API Key 不回显）。" -ForegroundColor Green
    }
    if (-not ($Add -or $Refresh -or $Account)) {
        return
    }
}

function Show-GPoolBanner([string] $Sub = "Gemini Web Pool v2.0") {
    $cols = 100
    try { $cols = [Console]::WindowWidth } catch {}
    $e = $EscChar
    if ($cols -ge 80) {
        $logo = @(
            " ██████╗ ██████╗  ██████╗  ██████╗ ██╗     ",
            "██╔════╝ ██╔══██╗██╔═══██╗██╔═══██╗██║     ",
            "██║  ███╗██████╔╝██║   ██║██║   ██║██║     ",
            "██║   ██║██╔═══╝ ██║   ██║██║   ██║██║     ",
            "╚██████╔╝██║     ╚██████╔╝╚██████╔╝███████╗",
            " ╚═════╝ ╚═╝      ╚═════╝  ╚═════╝ ╚══════╝"
        )
        $meta = @(
            "",
            "$e[1;38;2;248;250;252mGemini Web Pool v2.0$e[0m",
            "$e[38;2;56;189;248m$Sub$e[0m",
            "$e[38;2;107;114;128m监听 127.0.0.1:$Port | 单进程纯内存不落盘$e[0m",
            "$e[38;2;107;114;128m支持多号轮流与遇限自动切号 | 画布 84x24~148x46$e[0m",
            "$e[38;2;75;85;99m──────────────────────────────────────────────$e[0m"
        )
        Write-Host ""
        for ($r = 0; $r -lt $logo.Count; $r++) {
            $ln = $logo[$r]
            $sb = New-Object System.Text.StringBuilder
            for ($c = 0; $c -lt $ln.Length; $c++) {
                $ch = $ln[$c]
                if ($ch -eq ' ') {
                    [void]$sb.Append(' ')
                } else {
                    $t = 0.72 * ($c / 42.0) + 0.28 * ($r / 5.0)
                    $cr = [int][math]::Round(56 + (129 - 56) * $t)
                    $cg = [int][math]::Round(189 + (140 - 189) * $t)
                    $cb = 248
                    if ($ch -ne [char]0x2588) {
                        $cr = [int]($cr * 0.52); $cg = [int]($cg * 0.56); $cb = [int]($cb * 0.68)
                    }
                    [void]$sb.Append("$e[38;2;$cr;$cg;${cb}m$ch")
                }
            }
            [void]$sb.Append("$e[0m  $($meta[$r])")
            [Console]::WriteLine($sb.ToString())
        }
        Write-Host ""
    } else {
        Write-Host "`n[GPool] $Sub (127.0.0.1:$Port)`n" -ForegroundColor Cyan
    }
}

if (-not (Test-Path -LiteralPath $PythonExe)) {
    # 首次运行自动自举：调用 scripts\setup.ps1 创建 .venv 并安装运行时依赖
    $SetupScript = Join-Path $PoolRoot "scripts\setup.ps1"
    Write-Host "[初始化] 未检测到 .venv，正在自动初始化运行环境（首次约需 1~3 分钟）..." -ForegroundColor Cyan
    if (-not (Test-Path -LiteralPath $SetupScript -PathType Leaf)) {
        throw "未找到安装脚本 ($SetupScript)，无法自动初始化运行环境。"
    }
    $global:LASTEXITCODE = 0
    try {
        & $SetupScript
    } catch {
        throw "自动初始化运行环境失败（ExitCode=$LASTEXITCODE）：$($_.Exception.Message) 可手动运行 .\scripts\setup.ps1 查看详细输出。"
    }
    if (-not (Test-Path -LiteralPath $PythonExe)) {
        throw "自动初始化运行环境后仍未找到虚拟环境 Python ($PythonExe)（ExitCode=$LASTEXITCODE）。请手动运行 .\scripts\setup.ps1 排查。"
    }
    Write-Host "[初始化] 运行环境已就绪。" -ForegroundColor Green
}

Set-GPoolTitle "启动引导 (127.0.0.1:$Port)"

# 1. 检测端口是否已在线（优先读取 /v1/status 展示实时状态与额度）
$tcp = New-Object System.Net.Sockets.TcpClient
try {
    $iar = $tcp.BeginConnect("127.0.0.1", $Port, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(250) -and $tcp.Connected) {
        $hdr = @{ Authorization = "Bearer $ApiToken"; Host = "127.0.0.1:$Port" }
        try {
            $st = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/status" -Headers $hdr -TimeoutSec 5
            $q5 = if ($st.active_quota -and $st.active_quota.current_5h) { "$($st.active_quota.current_5h.usage_percentage)%" } else { "-" }
            $qw = if ($st.active_quota -and $st.active_quota.weekly) { "$($st.active_quota.weekly.usage_percentage)%" } else { "-" }
            Write-Host "[已在线] Gemini Web Pool 运行于 127.0.0.1:$Port | 活跃账号: $($st.active_alias) ($($st.active_accounts)/$($st.total_accounts)) | 额度 5h:$q5 周:$qw | 总请求: $($st.total_requests)" -ForegroundColor Green
            return
        } catch {
            try {
                $res = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/models" -Headers $hdr -TimeoutSec 5
                $ids = ($res.data | ForEach-Object { $_.id }) -join ", "
                Write-Host "[已在线] Gemini Web Pool 正在 127.0.0.1:$Port 运行，可用模型: $ids" -ForegroundColor Green
                return
            } catch {
                Write-Host "[警告] 端口 $Port 已被占用但会话未就绪（或 Token 不匹配），请先关闭旧代理窗口后重试。" -ForegroundColor Yellow
                return
            }
        }
    }
} finally {
    $tcp.Close()
}

Ensure-SessionsDir

# 代理优先级：本次 -Proxy <url> > 进程已有代理环境变量 > .sessions\config.json 合法 proxy > 直连
if ($CliProxy) {
    $ProxyChoice = @{ Source = "cli"; Url = $CliProxy }
} else {
    $ProxyChoice = Resolve-GPoolProxy -EnvProxy (Get-GPoolEnvProxy) -Config $GPoolConfig
}
if ($ProxyChoice.Source -eq "config") {
    Write-Host "[代理] 已启用 .sessions\config.json 中保存的上游代理 $(Format-GPoolProxyDisplay $ProxyChoice.Url)（可用 -Proxy direct 清除）。" -ForegroundColor DarkCyan
}

function Get-CleanAlias([string] $Raw) {
    $a = if ($null -ne $Raw) { $Raw.Trim() } else { "" }
    if (-not $a) { return "" }
    if ($a -notmatch '^[A-Za-z0-9_-]{1,20}$') { return "" }
    if ($ReservedDeviceNames -contains $a.ToUpperInvariant()) { return "" }
    return $a
}

function Get-ChromeProfileDir([string] $Alias) {
    if ($Alias -eq "main") {
        return $LegacyChrome
    }
    if (-not (Test-Path -LiteralPath $ProfilesDir)) {
        New-Item -ItemType Directory -Force -Path $ProfilesDir | Out-Null
    }
    return (Join-Path $ProfilesDir $Alias)
}

function Get-SessionFilePath([string] $Alias) {
    return (Join-Path $SessionsDir "$Alias.sec")
}

function Get-AccountSecFiles {
    return @(Get-ChildItem -LiteralPath $SessionsDir -Filter "*.sec" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ne ".token.sec" -and -not $_.Name.StartsWith(".") } |
        Sort-Object Name)
}

function Load-AllSessions {
    $files = Get-AccountSecFiles
    $ordered = @()
    foreach ($f in $files) {
        if ($f.BaseName -eq "main") { $ordered = @($f) + $ordered }
        else { $ordered += $f }
    }
    $result = @()
    foreach ($f in $ordered) {
        try {
            $cookie = Unprotect-DpapiFile -FilePath $f.FullName
            if ($cookie) {
                $result += @{ alias = $f.BaseName; cookie = $cookie }
            }
        } catch {
            Write-Host "[提示] 槽位 $($f.BaseName) 的旧缓存无法解密，已跳过。" -ForegroundColor Yellow
        }
    }
    return ,$result
}

function Read-ZeroEchoCookie {
    $sb = New-Object System.Text.StringBuilder 8192
    $shownLen = -1
    while ($true) {
        $k = [Console]::ReadKey($true)
        if ($k.Key -eq [ConsoleKey]::Escape) {
            Write-Host ""
            return ""
        }
        if (($k.Modifiers -band [ConsoleModifiers]::Control) -and ($k.Key -eq [ConsoleKey]::V)) {
            $clip = Get-Clipboard -Raw -ErrorAction SilentlyContinue
            if ($clip) { [void]$sb.Append($clip) }
        } elseif ($k.Key -eq [ConsoleKey]::Enter) {
            if (-not [Console]::KeyAvailable) {
                Start-Sleep -Milliseconds 20
            }
            if ([Console]::KeyAvailable) {
                [void]$sb.Append("`n")
                continue
            }
            if ($sb.Length -eq 0) {
                $clip = Get-Clipboard -Raw -ErrorAction SilentlyContinue
                if ($clip) {
                    $trimmedClip = $clip.Trim()
                    if ($trimmedClip.Contains("__Secure-1PSID")) {
                        Write-Host "`r[已从剪贴板静默读取 Cookie（长度 $($trimmedClip.Length) 字符，全程零明文回显）]          " -ForegroundColor DarkGray
                        return $trimmedClip
                    }
                }
            }
            Write-Host "`r[Cookie 已静默接收（长度 $($sb.Length) 字符，全程零明文回显）]                        " -ForegroundColor DarkGray
            return $sb.ToString().Trim()
        } elseif ($k.Key -eq [ConsoleKey]::Backspace) {
            if ($sb.Length -gt 0) {
                $sb.Length = $sb.Length - 1
            }
        } elseif ([int]$k.KeyChar -ge 32 -or $k.KeyChar -eq "`t") {
            [void]$sb.Append($k.KeyChar)
        }

        if ((-not [Console]::KeyAvailable) -and ($sb.Length -ne $shownLen)) {
            $shownLen = $sb.Length
            if ($shownLen -gt 0) {
                Write-Host "`r  [已静默接收 $shownLen 字符（零明文回显），请按回车确认]          " -NoNewline -ForegroundColor DarkCyan
            } else {
                Write-Host "`r                                                                   `r" -NoNewline
            }
        }
    }
}

function Save-GPoolCookieSec([string] $SecFile, [string] $Cookie) {
    # 仅经当前用户 DPAPI 加密后写入 .sessions\<别名>.sec；明文 Cookie 只存在于内存。
    if (-not $SecFile) { throw "未指定凭据文件路径。" }
    if (-not $Cookie -or -not $Cookie.Contains("__Secure-1PSID")) { throw "Cookie 缺少 __Secure-1PSID，已拒绝写入。" }
    $dir = Split-Path -Parent $SecFile
    if ((Test-GPoolReparsePoint $SecFile) -or ($dir -and (Test-GPoolReparsePoint $dir))) {
        throw "拒绝写入 $SecFile：目标或其目录为符号链接/重解析点。"
    }
    Protect-DpapiFile -FilePath $SecFile -PlainText $Cookie
}

function Invoke-ManualCookieCapture([string] $Alias, [hashtable] $Browser, [string] $ProfileDir) {
    # 手动剪贴板兜底：带 DevTools 拉起同一隔离目录，沿用 Read-ZeroEchoCookie 零明文回显录入。
    if (Test-GPoolProfileInUse $ProfileDir) {
        Stop-GPoolProfileBrowser -Proc $null -ProfileDir $ProfileDir -GraceMs 4000
        [void] (Wait-GPoolProfileReleased -ProfileDir $ProfileDir -TimeoutMs 8000)
    }
    $argList = Get-GPoolBrowserArgs -ProfileDir $ProfileDir -ProxyUrl $ProxyChoice.Url -Manual
    Start-Process -FilePath $Browser.Path -ArgumentList $argList | Out-Null

    Write-Host "`n[手动录入 · 槽位: $Alias] 已打开独立隔离浏览器（$($Browser.Name)，已自动打开 DevTools）：" -ForegroundColor Cyan
    Write-Host "  1. 确认网页右上角已登录对应的 Google 账号"
    Write-Host "  2. 在 Network -> Doc 刷新后右键 app 请求 -> Copy as cURL (bash)（或直接复制请求头 Cookie 值）-> 切回终端按回车"
    Write-Host "  3. 回到本窗口直接按 [回车] 从剪贴板自动读取（或静默粘贴后回车，全程零明文回显、按 Esc 取消）`n"

    while ($true) {
        Write-Host "[$Alias] 复制最新 app 请求（cURL 或 Cookie 值）后，直接按 [回车] 读取剪贴板：" -ForegroundColor Yellow
        $plainIn = Read-ZeroEchoCookie
        if (-not $plainIn) {
            Write-Host "已取消 [$Alias] 录入（原有凭据文件保持不变）。" -ForegroundColor Yellow
            return $false
        }
        if (-not $plainIn.Contains("__Secure-1PSID")) {
            Write-Host "[提示] 输入或剪贴板中未检测到 __Secure-1PSID，请先复制完整 Cookie 值后再试（按 Esc 退出）。" -ForegroundColor Red
            continue
        }
        Save-GPoolCookieSec -SecFile (Get-SessionFilePath -Alias $Alias) -Cookie $plainIn
        $plainIn = $null
        try {
            $clipCheck = Get-Clipboard -Raw -ErrorAction SilentlyContinue
            if ($clipCheck -and $clipCheck.Contains("__Secure-1PSID")) {
                Set-Clipboard -Value "" -ErrorAction SilentlyContinue
            }
        } catch {}
        Write-Host "[已加密保存] 槽位 [$Alias] 已写入本机加密存储（剪贴板已清空）。" -ForegroundColor Green
        return $true
    }
}

function Acquire-AccountCookie([string] $Alias) {
    Set-GPoolTitle "账号引导 [$Alias] (127.0.0.1:$Port)"
    Show-GPoolBanner "账号录入与刷新 | 槽位: $Alias"

    $browser = Resolve-GPoolBrowser
    $profileDir = Get-ChromeProfileDir -Alias $Alias
    if (-not (Test-GPoolProfileDirSafe $profileDir)) {
        throw "拒绝使用隔离配置目录 $profileDir：该目录或其最近的已存在上级目录为符号链接/重解析点。"
    }
    if ($browser.Kind -eq "edge") {
        Write-Host "[提示] 未检测到 Google Chrome，已自动改用同内核的 Microsoft Edge（$($browser.Path)）。" -ForegroundColor DarkCyan
    }

    $mode = "auto"
    if ($ManualCookie) { $mode = "manual" }
    while ($true) {
        if ($mode -eq "manual") {
            return (Invoke-ManualCookieCapture -Alias $Alias -Browser $browser -ProfileDir $profileDir)
        }

        # 阶段 1：无任何调试/自动化参数的干净登录窗口
        if (Test-GPoolProfileInUse $profileDir) {
            Write-Host "[提示] 槽位 [$Alias] 的独立浏览器已在运行，将在该窗口中打开 Gemini。" -ForegroundColor DarkCyan
        }
        $argList = Get-GPoolBrowserArgs -ProfileDir $profileDir -ProxyUrl $ProxyChoice.Url
        $proc = Start-Process -FilePath $browser.Path -ArgumentList $argList -PassThru
        Write-Host "`n[账号录入/刷新 · 槽位: $Alias] 已打开独立隔离浏览器（$($browser.Name)，该槽位登录态将持久保留）：" -ForegroundColor Cyan
        Write-Host "  1. 在弹出的独立浏览器中登录 Google 账号并确认打开 Gemini 对话页"
        Write-Host "  2. 完成后直接【关闭该浏览器窗口】（或切回本窗口按【回车】自动关闭并导入；按【M】改用手动剪贴板粘贴；按【Esc】取消）`n"

        $step = Wait-GPoolPhase1Login -Proc $proc -ProfileDir $profileDir
        if ($step -eq "cancel") {
            Write-Host "已取消 [$Alias] 录入（原有凭据文件保持不变）。" -ForegroundColor Yellow
            return $false
        }
        if ($step -eq "manual") {
            $mode = "manual"
            continue
        }

        # 阶段 2：离线 about:blank 本地 CDP 纯内存取 Cookie
        Write-Host "[导入中] 正在从隔离配置目录读取登录状态（约 1 秒，最长 10 秒）..." -ForegroundColor DarkCyan
        if (-not (Wait-GPoolProfileReleased -ProfileDir $profileDir -TimeoutMs 8000)) {
            $auth = @{ Ok = $false; Code = "cdp_unavailable"; Cookie = ""; Reason = "隔离配置目录仍被其他浏览器进程占用" }
        } else {
            $auth = Invoke-GPoolBrowserAuth -PythonExe $PythonExe -WorkDir $PoolRoot -ProfileDir $profileDir -BrowserExe $browser.Path -TimeoutSec 10
        }
        if ($auth.Ok) {
            Save-GPoolCookieSec -SecFile (Get-SessionFilePath -Alias $Alias) -Cookie $auth.Cookie
            $auth.Cookie = ""
            $auth = $null
            Write-Host "[已自动导入并加密保存] 槽位 [$Alias] 已就绪（全程零明文回显、零剪贴板中转）。" -ForegroundColor Green
            return $true
        }
        if ($auth.Code -eq "missing_psid") {
            Write-Host "[提示] 未检测到已登录的 Google 会话（可能在登录完成前关闭了窗口），原有凭据文件保持不变。" -ForegroundColor Yellow
            Write-Host "       按 [Enter] 重新打开独立浏览器继续登录，按 [M] 改用手动剪贴板模式，按 [Esc] 取消。" -ForegroundColor Yellow
            $choice = Read-GPoolKeyChoice
            if ($choice -eq "enter") { continue }
            if ($choice -eq "manual") {
                $mode = "manual"
                continue
            }
            Write-Host "已取消 [$Alias] 录入（原有凭据文件保持不变）。" -ForegroundColor Yellow
            return $false
        }
        Write-Host "[提示] 自动导入暂不可用（$($auth.Reason)），已切换为手动剪贴板录入模式。" -ForegroundColor Yellow
        $mode = "manual"
    }
}

function Invoke-SystemProxyOffer([string] $SystemProxy, [bool] $FirstRun) {
    $shown = Format-GPoolProxyDisplay $SystemProxy
    $yes = Read-GPoolYesNo "检测到当前 Windows 系统代理为 $shown，是否将其保存为 gpool 上游代理？[Y/n]"
    $cfgEdit = Read-GPoolConfig -Path $ConfigFile -MaxBytes $ConfigMaxBytes
    if ($yes) {
        $cfgEdit["proxy"] = $SystemProxy
        Write-GPoolConfig -Path $ConfigFile -Config $cfgEdit -MaxBytes $ConfigMaxBytes
        Write-Host "[已保存] 上游代理 $shown 已写入 .sessions\config.json（可用 -Proxy direct 清除）。" -ForegroundColor Green
        return $true
    }
    if ($FirstRun) {
        $cfgEdit["proxy_prompt_dismissed"] = $true
        Write-GPoolConfig -Path $ConfigFile -Config $cfgEdit -MaxBytes $ConfigMaxBytes
        Write-Host "[已记住] 后续不再询问；如需代理可随时运行 .\gpool -Proxy <url>。" -ForegroundColor DarkGray
    }
    return $false
}

$script:OpenCodeOfferDone = $false
function Invoke-OpenCodeFirstAccountOffer {
    if ($script:OpenCodeOfferDone) { return }
    $script:OpenCodeOfferDone = $true
    if (-not (Test-GPoolInteractiveConsole)) { return }
    $ocPath = Get-GPoolOpenCodeConfigPath
    $ocDir = Split-Path -Parent $ocPath
    $hasOpenCode = (Test-Path -LiteralPath $ocDir -PathType Container) -or [bool] (Get-Command opencode -ErrorAction SilentlyContinue)
    if (-not $hasOpenCode) { return }
    if (Test-GPoolOpenCodeHasProvider -Path $ocPath) { return }
    if (-not (Read-GPoolYesNo "检测到本机 OpenCode，是否将 gpool 接入参数（gemini-web）自动合并写入 $ocPath？[Y/n]")) {
        Write-Host "[跳过] 之后可随时运行 .\gpool -SetupOpenCode 一键写入。" -ForegroundColor DarkGray
        return
    }
    try {
        $r = Merge-GPoolOpenCodeConfig -Path $ocPath -Port $Port -Token $ApiToken
        if ($r.Backup) {
            Write-Host "[已合并] gemini-web 已写入 $ocPath（原文件已备份为 $($r.Backup)，API Key 不回显）。" -ForegroundColor Green
        } else {
            Write-Host "[已写入] 已新建 $ocPath 并接入 gemini-web（API Key 不回显）。" -ForegroundColor Green
        }
    } catch {
        Write-Host "[跳过] OpenCode 配置未修改：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}

function Start-PoolGateway([array] $AccountsList, [string] $ActiveAlias, [string] $ProxyUrl = "") {
    $payloadObj = @{
        token         = $ApiToken
        active        = $ActiveAlias
        auto_failover = $true
        tui           = (-not $NoTui)
        accounts      = $AccountsList
    }
    $payload = $payloadObj | ConvertTo-Json -Depth 5 -Compress

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PythonExe
    $argsStr = "-B -m app --port $Port"
    if ($NoTui) { $argsStr += " --no-tui" }
    $psi.Arguments = $argsStr
    $psi.WorkingDirectory = $PoolRoot
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    if ($ProxyUrl) {
        # 仅对网关子进程生效（GPOOL_PROXY 优先级最高），不污染调用方 PowerShell 会话。
        $psi.EnvironmentVariables["GPOOL_PROXY"] = $ProxyUrl
    }

    $proc = [System.Diagnostics.Process]::Start($psi)
    $proc.StandardInput.WriteLine($payload)
    $proc.StandardInput.Close()
    try {
        $proc.WaitForExit()
        return $proc.ExitCode
    } finally {
        if (-not $proc.HasExited) {
            try { $proc.Kill() } catch {}
        }
    }
}

# 首次引导：尚无账号、未设代理且未拒绝过时，只读检测 Windows 系统代理并询问是否复用
$StartedWithZeroAccounts = (@(Get-AccountSecFiles).Count -eq 0)
$ProxyRetryUsed = $false
if ($ProxyChoice.Source -eq "direct" -and $StartedWithZeroAccounts -and (-not $GPoolConfig["proxy_prompt_dismissed"]) -and (Test-GPoolInteractiveConsole)) {
    $sysProxy = Get-GPoolWindowsSystemProxy
    if ($sysProxy) {
        if (Invoke-SystemProxyOffer -SystemProxy $sysProxy -FirstRun $true) {
            $ProxyChoice = @{ Source = "config"; Url = $sysProxy }
        }
    }
}

# 2. 处理命令行显式 -Add / -Refresh
$activeAlias = if ($Account) { Get-CleanAlias $Account } else { "main" }
if (-not $activeAlias) { $activeAlias = "main" }

if ($Add) {
    $addAlias = Get-CleanAlias $Add
    if (-not $addAlias) { throw "账号别名仅支持 1-20 位字母、数字、下划线或连字符（如 alt1）。" }
    if (-not (Acquire-AccountCookie -Alias $addAlias)) { return }
    $activeAlias = $addAlias
    if ($StartedWithZeroAccounts) { Invoke-OpenCodeFirstAccountOffer }
} elseif ($Refresh) {
    if (-not (Acquire-AccountCookie -Alias $activeAlias)) { return }
    if ($StartedWithZeroAccounts) { Invoke-OpenCodeFirstAccountOffer }
}

# 3. 常驻主循环（支持 TUI 内按 [F2/A] 新增/刷新账号后无缝重进看板，以及失效会话自动引导刷新）
while ($true) {
    $accounts = Load-AllSessions
    if ($accounts.Count -eq 0) {
        if (-not (Acquire-AccountCookie -Alias $activeAlias)) { return }
        $accounts = Load-AllSessions
        if ($accounts.Count -eq 0) { return }
        if ($StartedWithZeroAccounts) { Invoke-OpenCodeFirstAccountOffer }
    }

    $aliases = @($accounts | ForEach-Object { $_.alias })
    if ($aliases -notcontains $activeAlias) {
        $activeAlias = $aliases[0]
    }

    Set-GPoolTitle "连接中 [$activeAlias] (127.0.0.1:$Port)"
    Show-GPoolBanner "正在激活槽位: $activeAlias (共 $($accounts.Count) 个)"
    Write-Host "[启动中] 正在以 [$activeAlias] 激活 Gemini Web Pool（备用号按需惰性激活）..." -ForegroundColor Cyan
    Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
    $code = Start-PoolGateway -AccountsList $accounts -ActiveAlias $activeAlias -ProxyUrl $ProxyChoice.Url

    if ($code -eq 0) {
        Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        Set-GPoolTitle "已停止"
        Write-Host "[已退出] Gemini Web Pool 已安全停止。" -ForegroundColor DarkGray
        return
    } elseif ($code -eq 20) {
        $defaultRenew = $activeAlias
        try {
            if (Test-Path -LiteralPath $RenewTargetFile -PathType Leaf) {
                $rtInfo = Get-Item -LiteralPath $RenewTargetFile -Force -ErrorAction Stop
                $isReparse = [bool]($rtInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
                if ((-not $isReparse) -and ($rtInfo.Length -gt 0) -and ($rtInfo.Length -le 64)) {
                    $rawTarget = Get-Content -LiteralPath $RenewTargetFile -Raw -Encoding Ascii -ErrorAction Stop
                    if ($null -ne $rawTarget -and $rawTarget.Length -le 64) {
                        $firstLine = ($rawTarget -split "`r?`n", 2)[0]
                        $renewTarget = Get-CleanAlias $firstLine
                        if ($renewTarget -and ($aliases -contains $renewTarget)) {
                            $defaultRenew = $renewTarget
                        }
                    }
                }
            }
        } catch {
            $defaultRenew = $activeAlias
        } finally {
            Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        }

        try { while ([Console]::KeyAvailable) { [void][Console]::ReadKey($true) } } catch {}
        Set-GPoolTitle "账号添加与续期 (127.0.0.1:$Port)"
        $numbered = for ($i = 0; $i -lt $aliases.Count; $i++) { "[$($i + 1)] $($aliases[$i])" }
        Show-GPoolBanner "账号添加与续期 | 槽位: $($aliases -join ', ')"
        Write-Host "[账号添加与续期] 当前已保存槽位: $($numbered -join '  ')" -ForegroundColor Cyan
        $inputAlias = Read-Host "输入序号或别名续期（直接回车续期 [$defaultRenew]，输入新名称如 alt2 新增，输入 q 返回看板）"
        $trimmed = if ($null -ne $inputAlias) { $inputAlias.Trim() } else { "" }
        if ($trimmed -eq "q" -or $trimmed -eq "Q") {
            continue
        }
        $target = ""
        if (-not $trimmed) {
            $target = $defaultRenew
        } elseif ($trimmed -match '^\d+$') {
            $pick = [int]$trimmed
            if ($pick -ge 1 -and $pick -le $aliases.Count) {
                $target = $aliases[$pick - 1]
            }
        } else {
            $target = Get-CleanAlias $trimmed
        }
        if (-not $target) {
            Write-Host "[提示] 请输入有效序号或合法别名（字母/数字/_/-，1~20字符），正在返回看板..." -ForegroundColor Yellow
            Start-Sleep -Milliseconds 1200
            continue
        }
        if (Acquire-AccountCookie -Alias $target) {
            $activeAlias = $target
        }
        continue
    } elseif ($code -eq 10) {
        Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        Write-Host "`n[提示] 槽位 [$activeAlias] 的会话已过期或需要重新认证（原凭据文件已保留，仅在新 Cookie 录入成功时覆盖；按 Esc 取消保留原文件），正在打开隔离浏览器刷新..." -ForegroundColor Yellow
        if (-not (Acquire-AccountCookie -Alias $activeAlias)) {
            return
        }
        continue
    } elseif ($code -eq 11) {
        Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        Set-GPoolTitle "启动失败"
        Write-Host "`n[提示] 网关启动连接上游失败（ExitCode=11，临时网络/代理/超时或上游异常）；已保留槽位 [$activeAlias] 的现有凭据。" -ForegroundColor Yellow
        if ((-not $ProxyRetryUsed) -and $ProxyChoice.Source -eq "direct" -and (Test-GPoolInteractiveConsole)) {
            $sysProxy = Get-GPoolWindowsSystemProxy
            if ($sysProxy) {
                $ProxyRetryUsed = $true
                if (Invoke-SystemProxyOffer -SystemProxy $sysProxy -FirstRun $false) {
                    $ProxyChoice = @{ Source = "config"; Url = $sysProxy }
                    Write-Host "[重试] 已改用系统代理，正在重新启动网关（仅自动重试 1 次）..." -ForegroundColor Cyan
                    continue
                }
            }
        }
        Write-Host "       请检查本机网络与代理配置（如 `$env:GPOOL_PROXY / HTTPS_PROXY，或 .\gpool -Proxy <url> 保存代理）后重试。" -ForegroundColor Yellow
        return
    } else {
        Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        Write-Host "[退出] 网关异常退出（ExitCode=$code）。" -ForegroundColor Red
        return
    }
}
