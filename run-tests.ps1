param([switch]$NoOpen)
$ErrorActionPreference = 'Stop'
# A failed test must still reach the report generator under PowerShell 7.
$PSNativeCommandUseErrorActionPreference = $false
$ProjectPath = Join-Path $PSScriptRoot 'app'
$TestsPath = Join-Path $ProjectPath 'tests'
if (-not (Test-Path -LiteralPath $TestsPath -PathType Container)) {
    throw '测试源码已归档。请将 trash/20261124-test-source/app/tests 整目录移回 app/tests 后复测。'
}
$PythonCommand = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$Candidates = @(
    (Join-Path $PSScriptRoot '.venv-coordination\Scripts\python.exe')
    (Join-Path $PSScriptRoot '.venv-cpsat\Scripts\python.exe')
    (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')
    if ($PythonCommand) { $PythonCommand.Source }
)
$DependencyCheck = @"
import pytest
from ortools.sat.python import cp_model
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import StateGraph
from langsmith import tracing_context
"@
$PythonPath = $null
foreach ($Candidate in $Candidates) {
    if (-not (Test-Path -LiteralPath $Candidate -PathType Leaf)) { continue }
    & $Candidate -B -X utf8 -c $DependencyCheck *> $null
    if ($LASTEXITCODE -eq 0) {
        $PythonPath = $Candidate
        break
    }
}
if (-not $PythonPath) {
    throw '找不到能运行完整回归测试的 Python 环境。请按《主动协调演示与回退操作》中的步骤，用 requirements-p0-win-py312.lock 准备测试环境。'
}
Write-Host "测试环境 $PythonPath"
$ResultPath = Join-Path $PSScriptRoot ('audit\test-runs\run-' + (Get-Date -Format 'yyyyMMdd_HHmmss_fff'))
New-Item -ItemType Directory -Path $ResultPath | Out-Null
$TestTemp = Join-Path $ResultPath 'pytest-tmp'
$TestResults = Join-Path $ResultPath 'results.xml'
$HtmlReport = Join-Path $ResultPath '测试结果.html'
$LatestReport = Join-Path $PSScriptRoot '文档\03_测试与验收报告\最新回归测试报告.html'
$TestExitCode = 1
$ReportExitCode = 1
Write-Host '正在检查系统，结束后将生成中文网页报告……' -ForegroundColor Cyan
Push-Location -LiteralPath $ProjectPath
try {
    & $PythonPath -X utf8 -m pytest -q "--basetemp=$TestTemp" "--junitxml=$TestResults"
    $TestExitCode = $LASTEXITCODE
    if (Test-Path -LiteralPath $TestResults) {
        & $PythonPath -X utf8 -m fit_model.test_report $TestResults --output $HtmlReport --latest $LatestReport --pytest-exit-code $TestExitCode
        $ReportExitCode = $LASTEXITCODE
    }
}
finally { Pop-Location }
if ($ReportExitCode -ne 0) {
    throw "测试网页未生成。请查看上面的运行信息和本次结果目录：$ResultPath"
}
Write-Host "`n测试结果网页：$HtmlReport" -ForegroundColor Cyan
Write-Host "以后也可双击本文件夹里的 查看测试结果.html。"
if (-not $NoOpen) {
    try { Start-Process -FilePath $HtmlReport -ErrorAction Stop | Out-Null }
    catch { Write-Warning '未能自动打开浏览器，请双击上面的“测试结果.html”。' }
}
if ($TestExitCode -ne 0) {
    Write-Warning '本次测试未全部通过，网页中已标出问题及实际错误详情。'
    exit $TestExitCode
}
