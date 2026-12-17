# 手动清理残留的 crispasr 进程.
# 每个 crispasr server 约占 1.4GB 显存, 残留会导致 CUDA OOM / [WinError 10054].
#
# 用法:
#   .\tools\kill_crispasr.ps1          # 交互确认后停止
#   .\tools\kill_crispasr.ps1 -Force   # 直接停止, 不询问
param([switch]$Force)

$procs = Get-Process -Name crispasr -ErrorAction SilentlyContinue
if (-not $procs) {
    Write-Host "没有正在运行的 crispasr 进程" -ForegroundColor Green
    exit 0
}

Write-Host "发现 $($procs.Count) 个 crispasr 进程:" -ForegroundColor Yellow
foreach ($p in $procs) {
    Write-Host ("  PID {0}" -f $p.Id) -ForegroundColor Yellow
}

if (-not $Force) {
    $ans = Read-Host "确认停止这些进程? (y/N)"
    if ($ans -ne "y") {
        Write-Host "已取消" -ForegroundColor Gray
        exit 1
    }
}

$procs | Stop-Process -Force
Write-Host "已清理" -ForegroundColor Green
exit 0
