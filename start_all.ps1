#Requires -Version 5.1
<#
.SYNOPSIS
    SmartVoyage 一键启动脚本：MCP 工具层 → A2A 专家层 → API + 前端。

.DESCRIPTION
    按顺序在后台启动 7 个进程并等待端口/健康检查就绪：
        mcp_server.mcp_ticket_server  (:8001)
        mcp_server.mcp_weather_server (:8002)
        mcp_server.mcp_trip_server    (:8003)
        a2a_server.weather_server     (:5005)
        a2a_server.ticket_server      (:5006)
        a2a_server.trip_server        (:5007)
        api.server                    (:8080)
    端口读取 .env（未配置时使用默认值），日志写入 logs\startup\，启动记录写入 logs\startup\state.json。
    停止服务请运行 stop_all.ps1 或双击 stop_all.bat。

.PARAMETER Python
    指定 Python 解释器路径；默认依次查找 SMARTVOYAGE_PYTHON、.venv、conda 环境 martvoyagevenv、PATH。

.PARAMETER NoBrowser
    启动完成后不自动打开浏览器。

.PARAMETER TimeoutSeconds
    单个服务等待就绪的最大秒数，默认 60。
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [switch]$NoBrowser,
    [int]$TimeoutSeconds = 60
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

$StateDir = Join-Path $Root "logs\startup"
$StateFile = Join-Path $StateDir "state.json"
if (-not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}

function Write-Step([string]$Message) { Write-Host "[SmartVoyage] $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message) { Write-Host "  [OK]   $Message" -ForegroundColor Green }
function Write-Warn([string]$Message) { Write-Host "  [WARN] $Message" -ForegroundColor Yellow }
function Write-Err([string]$Message) { Write-Host "  [FAIL] $Message" -ForegroundColor Red }

function Get-DotEnv {
    param([string]$Path)
    $values = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $values }
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -lt 1) { continue }
        $key = $trimmed.Substring(0, $idx).Trim()
        $val = $trimmed.Substring($idx + 1).Trim()
        if ($val.Length -ge 2) {
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        $values[$key] = $val
    }
    return $values
}

function Get-EnvInt {
    param([hashtable]$EnvMap, [string]$Key, [int]$Default)
    if ($EnvMap.ContainsKey($Key)) {
        $parsed = 0
        if ([int]::TryParse($EnvMap[$Key], [ref]$parsed)) { return $parsed }
    }
    return $Default
}

function Resolve-Python {
    param([string]$Preferred)
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($Preferred) { $candidates.Add($Preferred) }
    if ($env:SMARTVOYAGE_PYTHON) { $candidates.Add($env:SMARTVOYAGE_PYTHON) }
    $candidates.Add((Join-Path $Root ".venv\Scripts\python.exe"))
    $candidates.Add((Join-Path $Root "venv\Scripts\python.exe"))
    if ($env:USERPROFILE) {
        $candidates.Add((Join-Path $env:USERPROFILE ".conda\envs\martvoyagevenv\python.exe"))
    }
    if ($env:CONDA_PREFIX) {
        $candidates.Add((Join-Path $env:CONDA_PREFIX "python.exe"))
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { $candidates.Add($cmd.Source) }
    foreach ($c in $candidates) {
        if (-not $c) { continue }
        if (Test-Path -LiteralPath $c) {
            try { return (Resolve-Path -LiteralPath $c).Path } catch { }
        }
    }
    return $null
}

function Test-PortListening {
    param([int]$Port)
    try {
        $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop
        if ($conn) { return $true }
    } catch { }
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(300, $false)
        if ($ok) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
    } catch { }
    return $false
}

function Show-LogTail {
    param([string]$Path, [int]$Lines = 12)
    if (Test-Path -LiteralPath $Path) {
        $content = Get-Content -LiteralPath $Path -Tail $Lines -ErrorAction SilentlyContinue
        if ($content) {
            foreach ($line in $content) { Write-Host "    $line" -ForegroundColor DarkGray }
        }
    }
}

# ---------- 1. 基础检查 ----------
Write-Step "项目目录: $Root"

$envPath = Join-Path $Root ".env"
if (-not (Test-Path -LiteralPath $envPath)) {
    Write-Err "未找到 .env，请先执行: copy .env.example .env，并填写 LLM / MySQL 等配置"
    exit 1
}
$envMap = Get-DotEnv -Path $envPath

if (Test-Path -LiteralPath $StateFile) {
    Write-Warn "检测到 logs\startup\state.json，若服务仍在运行请先执行 .\stop_all.ps1 再启动"
}

$apiPort = Get-EnvInt -EnvMap $envMap -Key "SMARTVOYAGE_API_PORT" -Default 8080
$apiHostRaw = "127.0.0.1"
if ($envMap.ContainsKey("SMARTVOYAGE_API_HOST") -and $envMap["SMARTVOYAGE_API_HOST"]) {
    $apiHostRaw = $envMap["SMARTVOYAGE_API_HOST"]
}
$apiProbeHost = $apiHostRaw
if ($apiProbeHost -eq "0.0.0.0" -or $apiProbeHost -eq "::") { $apiProbeHost = "127.0.0.1" }

$ticketMcpPort = Get-EnvInt -EnvMap $envMap -Key "TICKET_MCP_PORT" -Default 8001
$weatherMcpPort = Get-EnvInt -EnvMap $envMap -Key "WEATHER_MCP_PORT" -Default 8002
$tripMcpPort = Get-EnvInt -EnvMap $envMap -Key "TRIP_MCP_PORT" -Default 8003
$weatherA2aPort = Get-EnvInt -EnvMap $envMap -Key "WEATHER_A2A_PORT" -Default 5005
$ticketA2aPort = Get-EnvInt -EnvMap $envMap -Key "TICKET_A2A_PORT" -Default 5006
$tripA2aPort = Get-EnvInt -EnvMap $envMap -Key "TRIP_A2A_PORT" -Default 5007
$mysqlPort = Get-EnvInt -EnvMap $envMap -Key "mysql_port" -Default 3306
$milvusPort = Get-EnvInt -EnvMap $envMap -Key "milvus_port" -Default 19530

$services = @(
    @{ Key = "mcp-ticket";    Name = "票务 MCP"; Module = "mcp_server.mcp_ticket_server";   Port = $ticketMcpPort;  Kind = "tcp";  Url = "" },
    @{ Key = "mcp-weather";   Name = "天气 MCP"; Module = "mcp_server.mcp_weather_server";  Port = $weatherMcpPort; Kind = "tcp";  Url = "" },
    @{ Key = "mcp-trip";      Name = "行程 MCP"; Module = "mcp_server.mcp_trip_server";     Port = $tripMcpPort;    Kind = "tcp";  Url = "" },
    @{ Key = "a2a-weather";   Name = "天气专家"; Module = "a2a_server.weather_server";      Port = $weatherA2aPort; Kind = "tcp";  Url = "" },
    @{ Key = "a2a-ticket";    Name = "票务专家"; Module = "a2a_server.ticket_server";       Port = $ticketA2aPort;  Kind = "tcp";  Url = "" },
    @{ Key = "a2a-trip";      Name = "行程专家"; Module = "a2a_server.trip_server";         Port = $tripA2aPort;    Kind = "tcp";  Url = "" },
    @{ Key = "api";           Name = "API 服务"; Module = "api.server";                      Port = $apiPort;        Kind = "http"; Url = "http://${apiProbeHost}:${apiPort}/api/health" }
)

$pyExe = Resolve-Python -Preferred $Python
if (-not $pyExe) {
    Write-Err "未找到 Python 解释器，请通过 -Python 指定路径，或设置环境变量 SMARTVOYAGE_PYTHON"
    exit 1
}
Write-Step "Python: $pyExe"

& $pyExe -c "import fastapi, uvicorn, langchain_openai, mysql.connector, pymilvus" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Err "当前 Python 缺少项目依赖，请先执行: `"$pyExe`" -m pip install -r requirements.txt"
    exit 1
}

$conflicts = @()
foreach ($svc in $services) {
    if (Test-PortListening -Port $svc.Port) {
        $conflicts += "$($svc.Name) :$($svc.Port)"
    }
}
if ($conflicts.Count -gt 0) {
    Write-Err ("以下端口已被占用: " + ($conflicts -join ", "))
    Write-Host "         若由本脚本启动，请先执行 .\stop_all.ps1（或双击 stop_all.bat）；否则请手动结束占用端口的进程。" -ForegroundColor Yellow
    exit 1
}

if (-not (Test-PortListening -Port $mysqlPort)) {
    Write-Warn "MySQL :$mysqlPort 未监听，记忆将降级为纯内存，业务数据查询可能失败"
}
if (-not (Test-PortListening -Port $milvusPort)) {
    Write-Warn "Milvus :$milvusPort 未监听，旅游团语义检索将不可用（其余功能不受影响）"
}

# ---------- 2. 依次启动并等待就绪 ----------
$started = @()

try {
    foreach ($svc in $services) {
        $outLog = Join-Path $StateDir "$($svc.Key).out.log"
        $errLog = Join-Path $StateDir "$($svc.Key).err.log"
        if (Test-Path -LiteralPath $outLog) { Remove-Item -LiteralPath $outLog -Force }
        if (Test-Path -LiteralPath $errLog) { Remove-Item -LiteralPath $errLog -Force }

        Write-Host "  启动 $($svc.Name) (:$($svc.Port)) ... " -NoNewline
        $proc = Start-Process -FilePath $pyExe `
            -ArgumentList @("-u", "-m", $svc.Module) `
            -WorkingDirectory $Root `
            -WindowStyle Hidden `
            -PassThru `
            -RedirectStandardOutput $outLog `
            -RedirectStandardError $errLog

        $record = [pscustomobject]@{
            key        = $svc.Key
            name       = $svc.Name
            module     = $svc.Module
            port       = $svc.Port
            pid        = $proc.Id
            python     = $pyExe
            out_log    = $outLog
            err_log    = $errLog
            started_at = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        }
        $started += $record

        $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
        $ready = $false
        while ((Get-Date) -lt $deadline) {
            $proc.Refresh()
            if ($proc.HasExited) {
                throw "$($svc.Name) 进程提前退出（ExitCode=$($proc.ExitCode)）"
            }
            if ($svc.Kind -eq "http") {
                try {
                    $resp = Invoke-WebRequest -Uri $svc.Url -UseBasicParsing -TimeoutSec 2
                    if ($resp.StatusCode -eq 200) {
                        $ready = $true
                        break
                    }
                } catch { }
            } elseif (Test-PortListening -Port $svc.Port) {
                $ready = $true
                break
            }
            Start-Sleep -Milliseconds 400
        }
        if (-not $ready) {
            throw "$($svc.Name) 在 ${TimeoutSeconds}s 内未就绪（端口 $($svc.Port)）"
        }
        Write-Host "就绪 (PID $($proc.Id))" -ForegroundColor Green
    }
} catch {
    Write-Host ""
    Write-Err $_.Exception.Message
    $last = $null
    if ($started.Count -gt 0) { $last = $started[$started.Count - 1] }
    if ($last) {
        Write-Warn "服务 $($last.name) 错误日志（$($last.err_log)）:"
        Show-LogTail -Path $last.err_log -Lines 12
        Show-LogTail -Path $last.out_log -Lines 8
    }
    foreach ($rec in $started) {
        try {
            $p = Get-Process -Id $rec.pid -ErrorAction SilentlyContinue
            if ($p) { Stop-Process -Id $rec.pid -Force -ErrorAction SilentlyContinue }
        } catch { }
    }
    Write-Warn "已回滚并停止本次启动的所有进程"
    exit 1
}

# ---------- 3. 保存状态并输出摘要 ----------
$started | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $StateFile -Encoding UTF8

$url = "http://${apiProbeHost}:${apiPort}/"
Write-Host ""
Write-Host "SmartVoyage 已全部启动" -ForegroundColor Green
foreach ($rec in $started) {
    $line = "  {0,-10} 端口 {1,-5}  PID {2}" -f $rec.name, $rec.port, $rec.pid
    Write-Host $line
}
Write-Host "  前端地址  $url"
Write-Host "  日志目录  $StateDir"
Write-Host "  停止服务  powershell -ExecutionPolicy Bypass -File .\stop_all.ps1（或双击 stop_all.bat）"
Write-Host ""

if (-not $NoBrowser) {
    try {
        Start-Process $url | Out-Null
    } catch {
        Write-Warn "自动打开浏览器失败，请手动访问 $url"
    }
}

exit 0
