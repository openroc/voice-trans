# 启动实时语音翻译 (中文 -> 英文)
# 用法: .\run.ps1  [额外参数传给 pipeline.py]
param(
    [int]$Mic = 60,
    [int]$OutDevice = 56,
    [double]$EndpointSilence = 1.2,
    [string]$TtsModelDir = "models\tts\vits-piper-en_US-ryan-medium",
    [string]$AsrBackend = "firered",
    [string]$MtBackend = "llama",
    [string]$LlamaUrl = "http://127.0.0.1:8090",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Host "找不到虚拟环境: $python" -ForegroundColor Red
    Write-Host "请先执行: uv venv .venv --python 3.12; uv pip install -r requirements.txt" -ForegroundColor Yellow
    exit 1
}

# 残留的 crispasr server 每个约占 1.4GB 显存, 容易导致 CUDA OOM / [WinError 10054]
# 这里只提示, 不自动清理(不排除别人正在用的实例)
$stale = Get-Process -Name crispasr -ErrorAction SilentlyContinue
if ($stale) {
    Write-Host "警告: 检测到已存在的 crispasr 进程(每个约 1.4GB 显存):" -ForegroundColor Yellow
    foreach ($p in $stale) { Write-Host ("  PID {0}" -f $p.Id) -ForegroundColor Yellow }
    Write-Host "如需清理请手动执行: .\tools\kill_crispasr.ps1" -ForegroundColor Yellow
}

$cliArgs = @(
    "pipeline.py",
    "--mic", $Mic,
    "--out-device", $OutDevice,
    "--endpoint-silence", $EndpointSilence,
    "--tts-model-dir", $TtsModelDir,
    "--asr-backend", $AsrBackend,
    "--mt-backend", $MtBackend,
    "--llama-url", $LlamaUrl
)
if ($ExtraArgs) { $cliArgs += $ExtraArgs }

Write-Host "启动: $python $($cliArgs -join ' ')" -ForegroundColor Cyan
& $python @cliArgs
exit $LASTEXITCODE
