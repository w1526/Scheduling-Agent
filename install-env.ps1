$ErrorActionPreference = 'Stop'
$ProjectPath = $PSScriptRoot
$PythonCommand = Get-Command python -ErrorAction Stop
$PythonPath = Join-Path $ProjectPath '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $PythonPath)) { & $PythonCommand.Source -m venv (Join-Path $ProjectPath '.venv'); if ($LASTEXITCODE -ne 0) { throw '创建Python环境失败。' } }
& $PythonPath -m pip install -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请查看网络与pip输出。' }
Write-Output '环境已准备好，可以运行 start.ps1。'
