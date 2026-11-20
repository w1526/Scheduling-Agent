param([int]$Port = 8030)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$ProjectPath = Join-Path $PSScriptRoot 'app'
$DatabasePath = Join-Path $ProjectPath 'data\fit_runs.sqlite3'
$Candidates = @((Join-Path $PSScriptRoot '.venv-cpsat\Scripts\python.exe'), (Join-Path $PSScriptRoot '.venv\Scripts\python.exe'))
$PythonPath = $Candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $PythonPath) { $PythonCommand = Get-Command python -ErrorAction SilentlyContinue; if ($PythonCommand) { $PythonPath = $PythonCommand.Source } }
if (-not $PythonPath) { throw '请先安装 Python 3.11 或以上版本。' }

function Stop-PreviousSite {
    if ($Port -eq 0) { return }

    $listener = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if (-not $listener) { return }

    $process = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
    if (-not $process) { return }

    try {
        # Hold the process handle while checking its command line and stopping it.
        $null = $process.Handle
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.Id)"
        if ($process.HasExited) { return }

        $siteModule = '(?:^|\s)-m\s+(?:"fit_model\.server"|fit_model\.server)(?=\s|$)'
        $database = [regex]::Escape($DatabasePath)
        $siteDatabase = '(?:^|\s)--db(?:\s+|=)(?:"' + $database + '"|' + $database + ')(?=\s|$)'
        if ($owner.Name -ne 'python.exe' -or
            $owner.CommandLine -notmatch $siteModule -or
            $owner.CommandLine -notmatch $siteDatabase) {
            throw "端口 $Port 被其他程序占用（PID $($process.Id)）。请释放端口后再启动。"
        }

        Write-Host "正在停止端口 $Port 上的旧排班实例（PID $($process.Id)）……"
        $process.Kill()
        if (-not $process.WaitForExit(5000)) {
            throw "旧排班实例未能在 5 秒内退出，请稍后重试。"
        }
    }
    finally { $process.Dispose() }
}

Stop-PreviousSite
Push-Location -LiteralPath $ProjectPath
try { & $PythonPath -m fit_model.server --port $Port --db $DatabasePath }
finally { Pop-Location }
exit $LASTEXITCODE
