# setup_proxy.ps1 - Windows 版 sing-box 代理初始化（v11，参考 eooce/Auto-Renew-Bothosting）
# 读取环境变量 NODE_LINK（支持 vless:// vmess:// trojan:// hysteria2:// hy2:// tuic:// anytls:// socks5:// socks:// ss://）
# 调 scripts/build_proxy.py 生成 sing-box-config.json，后台启动 sing-box，本地入站：
#   socks5 127.0.0.1:1080 / http 127.0.0.1:1081
# 预检通过后把 IS_PROXY / PROXY_SERVER / EXIT_IP 写入 $env:GITHUB_ENV，供后续步骤使用；失败则写 IS_PROXY=false 不中断流程。

$ErrorActionPreference = "Continue"

function Write-EnvLine([string]$line) {
    if ($env:GITHUB_ENV) {
        [System.IO.File]::AppendAllText($env:GITHUB_ENV, $line + "`n", (New-Object System.Text.UTF8Encoding($false)))
    }
    Write-Host "[ENV] $line"
}

function Write-SanitizedConfig() {
    try {
        if (Test-Path "sing-box-config.json") {
            $txt = Get-Content -Raw -Encoding UTF8 "sing-box-config.json"
            $san = [regex]::Replace($txt, '("(uuid|password|id|public_key)":\s*")[^"]*"', '$1***"')
            [System.IO.File]::WriteAllText((Join-Path (Get-Location) "config.sanitized.json"), $san, (New-Object System.Text.UTF8Encoding($false)))
        }
    } catch {
        Write-Host "[WARN] 生成脱敏配置失败: $_"
    }
}

$NODE_LINK = $env:NODE_LINK
if ([string]::IsNullOrWhiteSpace($NODE_LINK)) {
    Write-Host "[INFO] NODE_LINK 为空, 不使用代理（直连，Turnstile 通过率低）"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}

# ---------------- 1. 解析 NODE_LINK -> sing-box-config.json ----------------
Write-Host "[INFO] 解析 NODE_LINK ..."
$env:OUT_FILE = "sing-box-config.json"
$env:LISTEN_PORT = "1080"
if (-not $env:SKIP_WS_PROBE) { $env:SKIP_WS_PROBE = "0" }
python scripts/build_proxy.py
if ($LASTEXITCODE -ne 0 -or -not (Test-Path "sing-box-config.json")) {
    Write-Host "[ERROR] NODE_LINK 解析失败，回退直连"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}
Write-SanitizedConfig

# ---------------- 2. 下载 sing-box (Windows) ----------------
$version = "1.14.11"
try {
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/SagerNet/sing-box/releases/latest" `
        -Headers @{ "User-Agent" = "GitHubActions" } -TimeoutSec 30
    if ($rel.tag_name) {
        $v = ([string]$rel.tag_name).TrimStart("v")
        if ($v -match '^\d+\.\d+\.\d+') { $version = $v }
    }
} catch {
    Write-Host "[WARN] 获取最新版本失败, 使用默认版本 $version"
}

$downloaded = $false
foreach ($v in @($version, "1.14.11")) {
    $zipName = "sing-box-$v-windows-amd64.zip"
    $zipUrl = "https://github.com/SagerNet/sing-box/releases/download/v$v/$zipName"
    try {
        Write-Host "[INFO] 下载 $zipUrl"
        Invoke-WebRequest -Uri $zipUrl -OutFile $zipName -UseBasicParsing -TimeoutSec 180
        $downloaded = $true
        break
    } catch {
        Write-Host "[WARN] 下载 sing-box v$v 失败, 尝试备用版本"
    }
}
if (-not $downloaded) {
    Write-Host "[ERROR] 无法下载 sing-box，回退直连"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}

try {
    Expand-Archive -Path $zipName -DestinationPath . -Force
} catch {
    Write-Host "[ERROR] 解压 sing-box 失败: $_"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}
$exe = Get-ChildItem -Path . -Recurse -Filter "sing-box.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $exe) {
    Write-Host "[ERROR] 解压后未找到 sing-box.exe"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}
Copy-Item $exe.FullName ".\sing-box.exe" -Force
Write-Host "[INFO] sing-box.exe 就绪 (v$version)"

# ---------------- 3. 启动 sing-box ----------------
Get-Process sing-box -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

$proc = Start-Process -FilePath ".\sing-box.exe" -ArgumentList @("run", "-c", "sing-box-config.json") `
    -RedirectStandardOutput "sing-box.log" -RedirectStandardError "sing-box.err" `
    -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 5

if ($proc.HasExited) {
    Write-Host "[ERROR] sing-box 启动失败:"
    if (Test-Path "sing-box.log") { Get-Content "sing-box.log" -ErrorAction SilentlyContinue | Select-Object -Last 30 | ForEach-Object { Write-Host $_ } }
    if (Test-Path "sing-box.err") { Get-Content "sing-box.err" -ErrorAction SilentlyContinue | Select-Object -Last 30 | ForEach-Object { Write-Host $_ } }
    Write-Host "---- config.sanitized.json ----"
    if (Test-Path "config.sanitized.json") { Get-Content "config.sanitized.json" -Encoding UTF8 | Select-Object -First 80 | ForEach-Object { Write-Host $_ } }
    Write-EnvLine "IS_PROXY=false"
    exit 0
}

# ---------------- 4. 预检：经代理访问外网 + 目标站点 ----------------
$siteUrl = if ($env:BASE_URL) { $env:BASE_URL.TrimEnd("/") } else { "https://freegp.meowlix.cc" }
$exitIp = ""
for ($i = 1; $i -le 3; $i++) {
    $out = & curl.exe -x "socks5h://127.0.0.1:1080" -s --max-time 20 "https://api.ipify.org" 2>$null
    if ($LASTEXITCODE -eq 0 -and $out -and ($out -match '^\d{1,3}(\.\d{1,3}){3}$')) {
        $exitIp = $out.Trim()
        Write-Host "[INFO] 代理可用, 出口 IP: $exitIp"
        break
    }
    Write-Host "[WARN] 代理预检失败 ($i/3)..."
    Start-Sleep -Seconds 3
}

if (-not $exitIp) {
    Write-Host "[ERROR] 代理不可用（3 次预检均失败）"
    if (Test-Path "sing-box.log") { Get-Content "sing-box.log" -ErrorAction SilentlyContinue | Select-Object -Last 30 | ForEach-Object { Write-Host $_ } }
    if (Test-Path "sing-box.err") { Get-Content "sing-box.err" -ErrorAction SilentlyContinue | Select-Object -Last 30 | ForEach-Object { Write-Host $_ } }
    Write-Host "---- config.sanitized.json ----"
    if (Test-Path "config.sanitized.json") { Get-Content "config.sanitized.json" -Encoding UTF8 | Select-Object -First 80 | ForEach-Object { Write-Host $_ } }
    Get-Process sing-box -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-EnvLine "IS_PROXY=false"
    exit 0
}

# 目标站点连通性诊断（用 Chrome UA 访问；仅打印状态码/关键响应头/正文片段，便于判断 403 是 CF 挑战还是 IP 被封）
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
foreach ($u in @("$siteUrl/", "$siteUrl/auth/login")) {
    $bodyFile = [System.IO.Path]::GetTempFileName()
    $hdrFile = [System.IO.Path]::GetTempFileName()
    $code = & curl.exe -x "socks5h://127.0.0.1:1080" -s -A $UA `
        -H "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8" `
        -H "Accept-Language: en-US,en;q=0.9" `
        -D $hdrFile -o $bodyFile -w "%{http_code}" --max-time 25 $u 2>$null
    Write-Host "[INFO] 经代理访问 $u -> HTTP $code"
    try {
        Get-Content $hdrFile -ErrorAction SilentlyContinue | Select-String -Pattern '^(HTTP/|cf-mitigated|cf-ray|server:|location:)' | ForEach-Object { Write-Host "[INFO]   $($_.Line.Trim())" }
    } catch {}
    try {
        $txt = Get-Content -Raw $bodyFile -ErrorAction SilentlyContinue
        if ($txt) {
            $snippet = ($txt -replace '\s+', ' ').Trim()
            if ($snippet.Length -gt 180) { $snippet = $snippet.Substring(0, 180) }
            Write-Host "[INFO]   body: $snippet"
        }
    } catch {}
    Remove-Item -Force -ErrorAction SilentlyContinue $hdrFile, $bodyFile
}
$cf = & curl.exe -x "socks5h://127.0.0.1:1080" -s --max-time 20 "https://www.cloudflare.com/cdn-cgi/trace" 2>$null
if ($cf) {
    ($cf | Select-String -Pattern '^(ip|loc|colo|tls)=' | ForEach-Object { Write-Host "[INFO] cf-trace $_" })
}

Write-EnvLine "IS_PROXY=true"
Write-EnvLine "PROXY_SERVER=socks5://127.0.0.1:1080"
Write-EnvLine "EXIT_IP=$exitIp"
exit 0
