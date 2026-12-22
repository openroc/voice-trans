# 命令行前台入口: 中文语音 -> 英文语音
#
# 用法:
#   .\vt-cli.ps1                      按 config.toml 起实时链路(前台, Ctrl+C 退出)
#   .\vt-cli.ps1 doctor               预检(模型/设备/llama/残留进程)
#   .\vt-cli.ps1 devices              列出音频设备
#   .\vt-cli.ps1 file in.wav          文件模式
#
# 其余参数原样透传给 pipeline.py, 后写的覆盖前面的(也能覆盖 config.toml 里的同名项):
#   .\vt-cli.ps1 -- --endpoint-silence 1.2 --mic 61
#
# 参数优先级: 命令行 > config.toml > pipeline.py 自带默认值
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

# ------------------------------------------------------------------ 拆参数
# "--" 只是分隔符, 去掉
$argv = @($args | Where-Object { $_ -ne "--" })

$mode = "run"
$extra = @()
if ($argv.Count -gt 0) {
    $first = $argv[0]
    if ($first -eq "doctor" -or $first -eq "devices" -or $first -eq "file") {
        $mode = $first
        if ($argv.Count -gt 1) { $extra = @($argv[1..($argv.Count - 1)]) }
    }
    else {
        $extra = @($argv)
    }
}

switch ($mode) {
    "doctor" {
        & $python -m vt doctor @extra
        exit $LASTEXITCODE
    }
    "devices" {
        & $python -m vt devices @extra
        exit $LASTEXITCODE
    }
}

# ------------------------------------------------- 配置 -> pipeline.py 参数
# 问 vt 要"当前配置对应的参数"; 输出里可能有"提示: ..."那行, 只取 JSON 那行
$out = @(& $python -m vt cli-args)
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$json = $out | Where-Object { $_.TrimStart().StartsWith("[") } | Select-Object -First 1
if (-not $json) {
    Write-Host "拿不到配置对应的参数, vt cli-args 没输出 JSON:" -ForegroundColor Red
    $out | ForEach-Object { Write-Host "  $_" }
    exit 1
}

# PS 5.1 的 ConvertFrom-Json 返回的是数组对象, 得逐个摊平
$cfgArgs = @()
foreach ($a in ($json | ConvertFrom-Json)) { $cfgArgs += [string]$a }

# 临时加的参数接在后面: argparse 后面给的值覆盖前面给的
$cliArgs = @($cfgArgs) + @($extra)

if ($mode -eq "file") {
    # file 模式: 第一个不带 -- 的位置参数是输入 wav, 剩下的当临时参数
    $wav = $null
    $flags = @()
    foreach ($a in $extra) {
        if ($null -eq $wav -and -not $a.StartsWith("--")) { $wav = $a }
        else { $flags += $a }
    }
    if (-not $wav) {
        Write-Host "file 模式要指定输入 wav, 例如: .\vt-cli.ps1 file in.wav" -ForegroundColor Yellow
        exit 1
    }
    # --file 放最前, 配置里的参数在后, 临时参数最后(后者覆盖前者)
    $cliArgs = @("--file", $wav) + @($cfgArgs) + @($flags)
}

Write-Host "启动: $python pipeline.py $($cliArgs -join ' ')" -ForegroundColor Cyan
& $python (Join-Path $PSScriptRoot "pipeline.py") @cliArgs
exit $LASTEXITCODE
