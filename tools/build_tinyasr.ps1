# 编译 tinyasr 的 Windows DLL (给 tools/tinyasr_probe.py 用)。
#
#   .\tools\build_tinyasr.ps1
#
# 做的事:
#   1. sparse clone 上游仓库到 tools/tinyasr-src (只取 src/ include/, 不拉 models/ 里几百 MB 的权重)
#   2. 给 Cargo.toml 加 "cdylib" (上游只有 rlib/staticlib, Python ctypes 只能加载 DLL)
#   3. cargo build --release --features c-api  ->  tools/tinyasr-src/target/release/tinyasr.dll
#
# 需要: rustc >= 1.85 (edition 2024) + VS Build Tools(C++ 生成工具)。
# 注意: 仓库 clone 走 GitHub, 本机直连不通时用本机 Shadowsocks 代理(改 $Proxy 即可)。
param(
  [string]$Proxy = ''
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$src = "$root\tools\tinyasr-src"

$gitArgs = @()
if ($Proxy) { $gitArgs = @('-c', "http.proxy=$Proxy") }

if (-not (Test-Path "$src\.git")) {
  "clone  tinyasr"
  & git @gitArgs clone --filter=blob:none --sparse https://github.com/dkaraush/tinyasr.git $src
  if ($LASTEXITCODE -ne 0) { throw "clone 失败(需要能连 github.com)" }
  & git -C $src @gitArgs sparse-checkout set src include
} else {
  "skip   $src (已存在)"
}

# ctypes 只能 dlopen DLL, 上游默认只出静态库
$toml = Get-Content "$src\Cargo.toml"
if (-not ($toml -match '"cdylib"')) {
  "patch  Cargo.toml: crate-type 加 cdylib"
  $toml = $toml | ForEach-Object {
    if ($_ -match '^crate-type\s*=') { 'crate-type = ["rlib", "staticlib", "cdylib"]' } else { $_ }
  }
  $toml | Set-Content "$src\Cargo.toml" -Encoding UTF8
}

"build  cargo build --release --features c-api"
& cargo build --release --features c-api --manifest-path "$src\Cargo.toml"
if ($LASTEXITCODE -ne 0) { throw "编译失败" }

$dll = "$src\target\release\tinyasr.dll"
if (-not (Test-Path $dll)) { throw "没找到 $dll" }
""
"OK: $dll  ($([math]::Round((Get-Item $dll).Length / 1MB, 1)) MB)"
"下一步: .venv\Scripts\python.exe tools\tinyasr_probe.py --download"
