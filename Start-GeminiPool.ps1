param(
    [string] $Account = "",
    [string] $Add = "",
    [switch] $Refresh,
    [switch] $NoTui,
    [switch] $CopyToken,
    [switch] $ShowToken,
    [int] $Port = 48963
)

$ErrorActionPreference = "Stop"

if ($Port -lt 1024 -or $Port -gt 65535) {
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
    throw "未找到虚拟环境 Python ($PythonExe)。请先运行 .\scripts\setup.ps1 完成安装。"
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

function Load-AllSessions {
    $files = Get-ChildItem -LiteralPath $SessionsDir -Filter "*.sec" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ne ".token.sec" -and -not $_.Name.StartsWith(".") } |
        Sort-Object Name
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

function Acquire-AccountCookie([string] $Alias) {
    Set-GPoolTitle "账号引导 [$Alias] (127.0.0.1:$Port)"
    Show-GPoolBanner "账号录入与刷新 | 槽位: $Alias"

    $chrome = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $chrome) { throw "未找到 chrome.exe，请安装 Google Chrome 或确认其在标准安装路径。" }

    $profileDir = Get-ChromeProfileDir -Alias $Alias
    $disableList = "EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsFederatedRegistration,DeviceBoundSessionsForRestrictedSites,EnableBoundSessionCredentialsContinuity,EnableChromeRefreshTokenBinding,EnableChromeRefreshTokenBindingUpgrade,EnableCookieBindingCookieUpgrade"

    Start-Process -FilePath $chrome -ArgumentList @(
        "--user-data-dir=`"$profileDir`"",
        "--auto-open-devtools-for-tabs",
        "--disable-features=$disableList",
        "https://gemini.google.com/app"
    )

    Write-Host "`n[账号录入/刷新 · 槽位: $Alias] 已打开独立隔离浏览器（该槽位登录态将持久保留）：" -ForegroundColor Cyan
    Write-Host "  1. 确认网页右上角已登录对应的 Google 账号"
    Write-Host "  2. 在 Network(网络) 面板点 [Doc/文档] -> 按 F5 刷新 -> 右键最新一条 app 请求复制 Cookie 值"
    Write-Host "  3. 回到本窗口直接按 [回车] 从剪贴板自动读取（或静默粘贴后回车，全程零明文回显、按 Esc 取消）`n"

    while ($true) {
        Write-Host "[$Alias] 复制最新 app 请求的 Cookie 后，直接按 [回车] 读取剪贴板：" -ForegroundColor Yellow
        $plainIn = Read-ZeroEchoCookie
        if (-not $plainIn) {
            Write-Host "已取消 [$Alias] 录入。" -ForegroundColor Yellow
            return $false
        }
        if (-not $plainIn.Contains("__Secure-1PSID")) {
            Write-Host "[提示] 输入或剪贴板中未检测到 __Secure-1PSID，请先复制完整 Cookie 值后再试（按 Esc 退出）。" -ForegroundColor Red
            continue
        }
        $secFile = Get-SessionFilePath -Alias $Alias
        Protect-DpapiFile -FilePath $secFile -PlainText $plainIn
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

function Start-PoolGateway([array] $AccountsList, [string] $ActiveAlias) {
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

# 2. 处理命令行显式 -Add / -Refresh
$activeAlias = if ($Account) { Get-CleanAlias $Account } else { "main" }
if (-not $activeAlias) { $activeAlias = "main" }

if ($Add) {
    $addAlias = Get-CleanAlias $Add
    if (-not $addAlias) { throw "账号别名仅支持 1-20 位字母、数字、下划线或连字符（如 alt1）。" }
    if (-not (Acquire-AccountCookie -Alias $addAlias)) { return }
    $activeAlias = $addAlias
} elseif ($Refresh) {
    if (-not (Acquire-AccountCookie -Alias $activeAlias)) { return }
}

# 3. 常驻主循环（支持 TUI 内按 [F2/A] 新增/刷新账号后无缝重进看板，以及失效会话自动引导刷新）
while ($true) {
    $accounts = Load-AllSessions
    if ($accounts.Count -eq 0) {
        if (-not (Acquire-AccountCookie -Alias $activeAlias)) { return }
        $accounts = Load-AllSessions
        if ($accounts.Count -eq 0) { return }
    }

    $aliases = @($accounts | ForEach-Object { $_.alias })
    if ($aliases -notcontains $activeAlias) {
        $activeAlias = $aliases[0]
    }

    Set-GPoolTitle "连接中 [$activeAlias] (127.0.0.1:$Port)"
    Show-GPoolBanner "正在激活槽位: $activeAlias (共 $($accounts.Count) 个)"
    Write-Host "[启动中] 正在以 [$activeAlias] 激活 Gemini Web Pool（备用号按需惰性激活）..." -ForegroundColor Cyan
    Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
    $code = Start-PoolGateway -AccountsList $accounts -ActiveAlias $activeAlias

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
        Write-Host "       请检查本机网络与代理配置（如 `$env:GPOOL_PROXY / HTTPS_PROXY）后重试。" -ForegroundColor Yellow
        return
    } else {
        Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue
        Write-Host "[退出] 网关异常退出（ExitCode=$code）。" -ForegroundColor Red
        return
    }
}
