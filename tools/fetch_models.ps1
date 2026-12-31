# 下载 README「环境准备」那一节列的模型/运行时文件。
#
#   .\tools\fetch_models.ps1            # 只下 CPU 路线要的东西(默认)
#   .\tools\fetch_models.ps1 -Gpu       # 连 GPU 路线一起下(fireRed GGUF + MT GGUF + llama-server + crispasr)
#   .\tools\fetch_models.ps1 -Force     # 已存在的也重下
#
# 网络: GitHub 直连可用; huggingface.co 直连超时, 一律走 hf-mirror.com。
# models/ 和 tools/crispasr/ 在 .gitignore 里, 下完不用管 git。
param(
  [switch]$Gpu,
  [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$HF = 'https://hf-mirror.com'

# Windows 自带的 PowerShell 5.1 默认只认 SSL3/TLS1.0, 而 GitHub 和 hf-mirror
# 都要求 TLS1.2+, 不显式加上就会报 "Could not create SSL/TLS secure channel"。
# PowerShell 7 本身默认就是 TLS1.2+, 这行在 7 上也没坏处。
[Net.ServicePointManager]::SecurityProtocol = `
  [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Get-Remote($url, $dest) {
  if ((Test-Path $dest) -and -not $Force) { "  skip  $dest"; return }
  $dir = Split-Path -Parent $dest
  if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
  "  get   $dest"
  # -UseBasicParsing: 不走 IE 引擎解析(PS 5.1 下 IE 没初始化好会直接报错)
  Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
}

# ---------------------------------------------------------------- models/asr
# sherpa-onnx 流式 paraformer(中英双语, int8, CPU)
$asr = "$HF/csukuangfj/sherpa-onnx-streaming-paraformer-bilingual-zh-en/resolve/main"
"models/asr (sherpa 流式 paraformer)"
Get-Remote "$asr/encoder.int8.onnx" "$root\models\asr\encoder.int8.onnx"
Get-Remote "$asr/decoder.int8.onnx" "$root\models\asr\decoder.int8.onnx"
Get-Remote "$asr/tokens.txt"       "$root\models\asr\tokens.txt"
# 仓库里叫 test_wavs/0.wav, 本地改名成 test_wavs_0.wav(README 示例直接用它)
Get-Remote "$asr/test_wavs/0.wav"  "$root\models\asr\test_wavs_0.wav"
Get-Remote "$asr/test_wavs/1.wav"  "$root\models\asr\test_wavs_1.wav"

# ----------------------------------------------------------------- models/mt
# Helsinki-NLP/opus-mt-zh-en (CPU 翻译); 不要 tf_model.h5/rust_model.ot
$mt = "$HF/Helsinki-NLP/opus-mt-zh-en/resolve/main"
"models/mt (opus-mt-zh-en)"
foreach ($f in @('config.json', 'generation_config.json', 'metadata.json',
                 'pytorch_model.bin', 'source.spm', 'target.spm',
                 'tokenizer_config.json', 'vocab.json')) {
  Get-Remote "$mt/$f" "$root\models\mt\$f"
}

# --------------------------------------------------------------- models/tts
# piper 音色: 每个音色 3 个文件(onnx / onnx.json / tokens.txt) + espeak-ng-data 词典目录
"models/tts (piper 音色 + espeak-ng-data)"
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "先建 venv: uv venv .venv --python 3.12" }
$env:HF_ENDPOINT = $HF
$jobs = @(
  @('csukuangfj/vits-piper-en_US-lessac-medium', "$root\models\tts\vits-piper-en_US-lessac-medium"),
  @('csukuangfj/vits-piper-en_US-ryan-medium',  "$root\models\tts\vits-piper-en_US-ryan-medium")
)
foreach ($j in $jobs) {
  $repo = $j[0]; $dest = $j[1]
  # 目录里已经有 .onnx 就当下过了(snapshot_download 每次都要重新核对 358 个文件, 慢)
  if ((-not $Force) -and (Get-ChildItem $dest -Filter *.onnx -File -ErrorAction SilentlyContinue)) {
    "  skip  $dest"; continue
  }
  "  get   $dest"
  & $py -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1], local_dir=sys.argv[2], allow_patterns=['*.onnx','*.onnx.json','tokens.txt','espeak-ng-data/**'])" $repo $dest
  if ($LASTEXITCODE -ne 0) { throw "TTS 下载失败(hf-mirror 偶尔限流, 过一会儿重试)" }
}

# --------------------------------------------------------------- models/vad
"models/vad (Silero VAD, firered 后端切句用)"
Get-Remote "$HF/csukuangfj/vad/resolve/main/silero_vad.onnx" "$root\models\vad\silero_vad.onnx"

# -------------------------------------------------------------- models/punct
# 标点恢复模型(sherpa 的中文输出没标点; 挂上它才能按标点边界切子句)
"models/punct (标点恢复, sherpa 后端用)"
$punctUrl = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/punctuation-models/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8.tar.bz2'
$punctDir = "$root\models\punct\sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"
if ((-not $Force) -and (Test-Path "$punctDir\model.int8.onnx")) {
  "  skip  $punctDir"
} else {
  $tmp = "$root\models\punct\_punct.tar.bz2"
  Get-Remote $punctUrl $tmp
  # tar.bz2 交给 python 解(Windows 自带 tar 的 bzip2 路径不稳, 会报 Invalid argument)
  & $py -c "import sys, tarfile; tarfile.open(sys.argv[1], 'r:bz2').extractall(sys.argv[2], filter='data')" $tmp "$root\models\punct"
  if ($LASTEXITCODE -ne 0) { throw "标点模型解压失败" }
  Remove-Item $tmp -Force
}

if (-not $Gpu) {
  ""
  "CPU 路线齐了。接着跑: .venv\Scripts\python.exe -m vt doctor"
  exit 0
}

# ------------------------------------------------------------------ GPU 路线
"GPU 路线"

# FireRed ASR GGUF(firered 后端)
$fr = "$HF/cstr/firered-asr2-aed-GGUF/resolve/main"
Get-Remote "$fr/firered-asr2-aed-q8_0.gguf" "$root\models\fireRed\firered-asr2-aed-q8_0.gguf"

# MT GGUF(llama 后端; 默认 MiniCPM5-2B Q4_K_M)
Get-Remote "$HF/openbmb/MiniCPM5-2B-GGUF/resolve/main/MiniCPM5-2B-Q4_K_M.gguf" `
          "$root\models\mt-gguf\MiniCPM5-2B-Q4_K_M.gguf"

# llama-server 预编译包(CUDA 12.4, 带 sm_61, 1080 能跑)
# 这个 zip 里是平铺的文件(没有顶层目录), 所以解到自己的一个文件夹里
$llamaDir = "$root\tools\llama-b12541-bin-win-cuda-12.4-x64"
$llamaZip = "$root\tools\llama-b12541-bin-win-cuda-12.4-x64.zip"
Get-Remote "https://github.com/ggml-org/llama.cpp/releases/download/b12541/llama-b12541-bin-win-cuda-12.4-x64.zip" $llamaZip
# -Force 重下了 zip 就要重新解压, 不然跑的还是旧 exe(下面两个 crispasr 的 zip
# 一直是每次都解压的, 这里以前不一致)
if ($Force -or -not (Test-Path "$llamaDir\llama-server.exe")) {
  Expand-Archive -Path $llamaZip -DestinationPath $llamaDir -Force
}

# crispasr 运行时(FireRed 推理)
#   cpu-legacy: 解到 tools\crispasr\ 下, 路径正好对上 model_paths 的查找顺序
#   cuda126-non-cuda: 解到 tools\crispasr\cuda\ 下; 这个包不含 CUDA runtime,
#                     要么本机装 CUDA 12.6 runtime, 要么改用 cuda126.zip(自带 runtime)
$cr = "https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.60"
$cpuZip = "$root\tools\crispasr-windows-x86_64-cpu-legacy.zip"
Get-Remote "$cr/crispasr-windows-x86_64-cpu-legacy.zip" $cpuZip
Expand-Archive -Path $cpuZip -DestinationPath "$root\tools\crispasr" -Force

$cudaZip = "$root\tools\crispasr-windows-x86_64-cuda126-non-cuda.zip"
Get-Remote "$cr/crispasr-windows-x86_64-cuda126-non-cuda.zip" $cudaZip
Expand-Archive -Path $cudaZip -DestinationPath "$root\tools\crispasr\cuda" -Force

""
"齐了。接着跑: .venv\Scripts\python.exe -m vt doctor"
