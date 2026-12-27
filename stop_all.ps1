#Requires -Version 5.1
<#
.SYNOPSIS
    停止 start_all.ps1 启动的 SmartVoyage 全部服务。

.DESCRIPTION
    读取 logs\startup\state.json，按记录的 PID 逐个停止进程；
    仅当进程路径仍为启动时记录的 Python 解释器时才执行停止，避免误杀被复用的 PID。
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root
$StateFile = Join-Path $Root "logs\startup\state.json"

if (-not (Test-Path -LiteralPath $StateFile)) {
    Write-Host "[SmartVoyage] 未找到 logs\startup\state.json，没有由启动脚本托管且正在运行的服务。" -ForegroundColor Yellow
    exit 0
}

try {
    $raw = Get-Content -LiteralPath $StateFile -Raw -Encoding UTF8
    $parsed = $raw | ConvertFrom-Json
    $records = @()
    if ($null -ne $parsed) {
        # Windows PowerShell 5.1 的 ConvertFrom-Json 会把数组作为单个对象输出，这里显式展开
        if ($parsed -is [System.Array]) { $records = $parsed } else { $records = @($parsed) }
    }
} catch {
    Write-Host "[SmartVoyage] 状态文件解析失败，已删除该文件: $($_.Exception.Message)" -ForegroundColor Red
    Remove-Item -LiteralPath $StateFile -Force -ErrorAction SilentlyContinue
    exit 1
}

$stopped = 0
$missing = 0
$failed = 0

foreach ($rec in $records) {
    $proc = Get-Process -Id $rec.pid -ErrorAction SilentlyContinue
    if (-not $proc) {
        Write-Host "  [SKIP] $($rec.name) (PID $($rec.pid)) 已退出" -ForegroundColor DarkGray
        $missing++
        continue
    }
    $samePython = $true
    try {
        if ($rec.python -and $proc.Path) {
            $samePython = ($proc.Path.ToLower() -eq ([string]$rec.python).ToLower())
        }
    } catch {
        $samePython = $false
    }
    if (-not $samePython) {
        Write-Host "  [SKIP] PID $($rec.pid) 已不是启动时的 Python 进程，跳过以免误杀" -ForegroundColor Yellow
        $missing++
        continue
    }
    try {
        Stop-Process -Id $rec.pid -Force -ErrorAction Stop
        Write-Host "  [OK]   已停止 $($rec.name) (PID $($rec.pid), 端口 $($rec.port))" -ForegroundColor Green
        $stopped++
    } catch {
        Write-Host "  [FAIL] 无法停止 $($rec.name) (PID $($rec.pid)): $($_.Exception.Message)" -ForegroundColor Red
        $failed++
    }
}

if ($failed -eq 0) {
    Remove-Item -LiteralPath $StateFile -Force -ErrorAction SilentlyContinue
    Write-Host "[SmartVoyage] 完成：已停止 $stopped 个进程，$missing 个进程此前已退出或已跳过。" -ForegroundColor Cyan
    exit 0
}

Write-Host "[SmartVoyage] 有 $failed 个进程停止失败，已保留 state.json 以便重试。" -ForegroundColor Red
exit 1
