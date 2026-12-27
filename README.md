# 中文语音 → 英文语音（本地实时翻译）

对着麦克风说中文，停顿后听到英文。整条链路跑在本机（识别 / 翻译 / 合成都在本地，不联网）。

```text
麦克风/文件
   -> 流式 ASR   sherpa-onnx streaming paraformer (zh-en, int8, CPU)
                 或 FireRedASR2-AED GGUF + CrispASR (GPU, 更准)
   -> 中译英     Helsinki-NLP/opus-mt-zh-en (PyTorch CPU)  或  llama.cpp (GPU)
   -> 英文 TTS   sherpa-onnx vits-piper en_US-lessac-medium (CPU)
   -> 播放/存 wav
```

两种用法：

- **图形界面**（日常用）：双击 `vt-gui.cmd`。一个窗口管住「选参数 → 启停 → 看日志」，
  右边是**中英对照表**（点英文那行就复制到剪贴板）。见 [图形界面 vt-gui](#图形界面-vt-gui)。
- **命令行前台**（脚本 / 调试用）：`.\vt-cli.ps1`。参数跟界面共用一份 `config.toml`，
  命令行上临时加的能覆盖配置。见 [命令行 vt-cli](#命令行-vt-cli)。
- **命令行**（脚本 / 调试用）：`python pipeline.py --asr-backend firered --mt-backend llama …`。
  `pipeline.py` 始终能单独跑，不依赖界面。

本机实测（GTX 1080 + MiniCPM5-2B Q4_K_M）：实时模式从「停口」到「听见英文」约 **3.2~3.5s**，
其中端点等待 1.2s 是最大的一块。详见 [分环节延时评估](#分环节延时评估)。

代码怎么分层、谁依赖谁、界面和 `pipeline.py` 之间有哪些约定，见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

<p align="center">
  <img src="screenshots/Screenshot-vt-0.jpg" width="720" alt="vt 主界面：左边参数页签（ASR / 翻译 / 音频 / TTS），右边中英对照">
  <br><sub>主界面：左边是参数页签，右边是中英对照（蓝色英文点一下就复制）</sub>
</p>

<p align="center">
  <img src="screenshots/Screenshot-vt-1.jpg" width="720" alt="vt 中英对照铺满整个窗口：分隔线拖到最左侧时的样子">
  <br><sub>分隔线拉到最左侧时，中英对照铺满整个窗口（这个位置会被记住）</sub>
</p>

## 导航

- [环境准备](#环境准备) · [快速开始](#快速开始)
- [图形界面 vt-gui](#图形界面-vt-gui) · [命令行 vt-cli](#命令行-vt-cli)
- [命令行参数速查](#命令行参数速查) · [文件结构](#文件结构)
- [实时模式行为](#实时模式行为) · [ASR 后端](#asr-后端) · [GPU 翻译方案](#gpu-翻译方案)
- [输出到虚拟麦克风](#输出到虚拟麦克风)
- [实测数据](#实测数据) · [分环节延时评估](#分环节延时评估)
- [已知限制](#已知限制) · [版本坑](#版本坑) · [改动记录](#改动记录)

## 环境准备

`models/` 和 `tools/crispasr/` 都不入库（体积大），要自己下。
**最快的办法是跑一遍下载脚本**（PowerShell 5.1 可用）：

```powershell
# 只下 CPU 路线要的（ASR + 翻译 + TTS + VAD，约 670MB）
.\tools\fetch_models.ps1

# 连 GPU 路线一起下（FireRed GGUF + MT GGUF + llama-server + crispasr，再加约 3.6GB）
.\tools\fetch_models.ps1 -Gpu
```

脚本只下「跑得起来」的那些文件，不下仓库里用不上的（`tf_model.h5`、`rust_model.ot`
这些另外的权重格式）。已经下过的会跳过，重下加 `-Force`（`-Force` 会连着重新解压，
llama-server 那个包也会换成新的）。下完跑 `python -m vt doctor` 验一遍。

> 网络：`huggingface.co` 直连一般超时，脚本统一走 **`hf-mirror.com`** 镜像；
> GitHub 直连正常。

### 各文件的下载地址

下面地址都指向 `hf-mirror.com`（`huggingface.co` 直连超时）。想用官方域名就把
`hf-mirror.com` 换成 `huggingface.co`，两者都验证过能下。体积是本机实测的实际大小。

**ASR（sherpa 流式 paraformer，中英双语，int8）** → `models/asr/`

| 文件 | 大小 | 地址 |
|---|---|---|
| `encoder.int8.onnx` | 157.8 MB | `https://hf-mirror.com/csukuangfj/sherpa-onnx-streaming-paraformer-bilingual-zh-en/resolve/main/encoder.int8.onnx` |
| `decoder.int8.onnx` | 68.3 MB | 同上，把文件名换成 `decoder.int8.onnx` |
| `tokens.txt` | 0.1 MB | 同上，把文件名换成 `tokens.txt` |

> 官方 GitHub release（`k2-fsa/sherpa-onnx` 的 `asr-models`）也有同一个模型：
> `sherpa-onnx-streaming-paraformer-bilingual-zh-en.tar.bz2`（999 MB，含 fp32 副本，
> 只挑 int8 用的话不必下）。上面的镜像仓库已经切成 int8 三个文件，省事。

**翻译（opus-mt-zh-en，CPU）** → `models/mt/`

仓库 `Helsinki-NLP/opus-mt-zh-en`，需要这 8 个文件（`tf_model.h5`、`rust_model.ot` 不用下）：
`config.json`、`generation_config.json`、`metadata.json`、`pytorch_model.bin`（297.6 MB）、
`source.spm`、`target.spm`、`tokenizer_config.json`、`vocab.json`。
基址 `https://hf-mirror.com/Helsinki-NLP/opus-mt-zh-en/resolve/main/<文件名>`。

**TTS（piper 音色）** → `models/tts/vits-piper-en_US-<voice>-medium/`

每个音色目录要 4 样东西：`en_US-<voice>-medium.onnx`（60.3 MB）、
`en_US-<voice>-medium.onnx.json`、`tokens.txt`，以及 `espeak-ng-data/` 词典目录（355 个小文件，
sherpa 合成英文要用）。仓库地址：

- 女声（默认）：`https://hf-mirror.com/csukuangfj/vits-piper-en_US-lessac-medium`
- 男声：`https://hf-mirror.com/csukuangfj/vits-piper-en_US-ryan-medium`

`espeak-ng-data/` 有几百个文件，用 `huggingface_hub` 的 `snapshot_download` 一次拉完最省事
（脚本就是这么做的）：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"
.venv\Scripts\python.exe -c "from huggingface_hub import snapshot_download; snapshot_download('csukuangfj/vits-piper-en_US-lessac-medium', local_dir=r'models\tts\vits-piper-en_US-lessac-medium')"
```

**VAD（Silero，firered 后端切句用）** → `models/vad/`

`https://hf-mirror.com/csukuangfj/vad/resolve/main/silero_vad.onnx`（1.7 MB）

**GPU 路线（可选）**

| 用途 | 文件 | 大小 | 地址 |
|---|---|---|---|
| FireRed ASR | `firered-asr2-aed-q8_0.gguf` | 1396.9 MB | `https://hf-mirror.com/cstr/firered-asr2-aed-GGUF/resolve/main/firered-asr2-aed-q8_0.gguf` |
| MT（llama 后端） | `MiniCPM5-2B-Q4_K_M.gguf` | 1489 MB | `https://hf-mirror.com/openbmb/MiniCPM5-2B-GGUF/resolve/main/MiniCPM5-2B-Q4_K_M.gguf` |
| llama-server | `llama-b12541-bin-win-cuda-12.4-x64.zip` | 347.3 MB | `https://github.com/ggml-org/llama.cpp/releases/download/b12541/llama-b12541-bin-win-cuda-12.4-x64.zip` |
| crispasr（CUDA） | `crispasr-windows-x86_64-cuda126-non-cuda.zip` | 330.5 MB | `https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.60/crispasr-windows-x86_64-cuda126-non-cuda.zip` |
| crispasr（CPU 兜底） | `crispasr-windows-x86_64-cpu-legacy.zip` | 9 MB | `https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.60/crispasr-windows-x86_64-cpu-legacy.zip` |

> FireRed 的 GGUF 仓库还有 `firered-asr2-aed-q4_k.gguf`（918 MB，量化更小、质量略降）。
> MT 也可换 `ggml-org/Qwen3-4B-GGUF` 的 `Qwen3-4B-Q4_K_M.gguf`。

`fetch_models.ps1 -Gpu` 把它们放到 `models\fireRed\`、`models\mt-gguf\`、
`tools\llama-b12541-bin-win-cuda-12.4-x64\`，crispasr 解到 `tools\crispasr\` 下
（目录名见下）。**FireRed GGUF 和 MT GGUF 的实际路径要填回配置**
（界面「ASR」页的「GGUF 模型」，以及 `config.toml` 里的 `asr.firered.model` /
`llama_server.exe` / `llama_server.model`）。

**crispasr 解压后的目录名要对**（`model_paths.find_firered_exe` 按这几个路径找）：

```text
tools/crispasr/cuda/crispasr-windows-x86_64-cuda126-non-cuda/crispasr.exe   # CUDA 版(优先)
tools/crispasr/crispasr-windows-x86_64-cpu-legacy/crispasr.exe              # CPU 兜底
```

两个 zip 解压出来自带同名顶层目录，所以：CUDA 包解到 `tools\crispasr\cuda\`，
CPU 包解到 `tools\crispasr\`。

> `cuda126-non-cuda` 这个包**不含 CUDA runtime DLL**（省 400MB），本机得自己装
> CUDA 12.6 runtime；想开箱即用就下 `crispasr-windows-x86_64-cuda126.zip`（749 MB，自带 runtime）。
> 本机实际用的是**源码编译的 CUDA 版**（`tools\crispasr-src\build-cuda\bin\crispasr.exe`，
> v0.8.60 / commit `fdbbb53`，带 sm_61），编译步骤见 [ASR 后端](#asr-后端)。

## 快速开始

```powershell
# 0) 环境(一次性)
uv venv .venv --python 3.12
uv pip install -r requirements.txt

# 0.5) 模型(一次性; 见上面「环境准备」)
.\tools\fetch_models.ps1

# 1) 预检: 模型 / 设备 / llama-server / 残留进程, 有问题它会告诉你怎么修
.venv\Scripts\python.exe -m vt doctor

# 2) 图形界面(日常用这个; 双击 vt-gui.cmd 也一样)
.venv\Scripts\python.exe -m vt gui

# 3) 命令行前台(按 config.toml 跑, Ctrl+C 退出)
.\vt-cli.ps1

# 4) 离线单元测试(不需要 GPU / 麦克风 / llama-server)
.venv\Scripts\python.exe tools\test_units.py
```

想先跑通又不想动麦克风，用文件模式：

```powershell
.venv\Scripts\python.exe pipeline.py --file models\asr\test_wavs_1.wav --out out.wav
```

输出长这样：

```text
[ASR ] '...'   (xx ms)
[MT  ] '...'   (xx ms)
[TTS ] x.xxs audio @ 22050Hz   (chunks N, first xx ms, total xx ms)
```

其它常用命令：

```powershell
# 只加载模型自检(不碰麦克风): 确认 ASR/翻译/TTS 三件套都能起来
.venv\Scripts\python.exe pipeline.py --check

# 查设备编号(虚拟声卡/虚拟麦克风会出现在这里)
.venv\Scripts\python.exe pipeline.py --list-devices

# 戴耳机时才允许开口打断播报
.venv\Scripts\python.exe pipeline.py --barge-in --endpoint-silence 1.2

# 换 FireRed 后端(更准, 需先下载 VAD 模型)
Invoke-WebRequest -Uri https://hf-mirror.com/csukuangfj/vad/resolve/main/silero_vad.onnx `
  -OutFile models\vad\silero_vad.onnx
.venv\Scripts\python.exe pipeline.py --asr-backend firered
```

默认是**全 CPU**（sherpa 识别 + opus-mt 翻译）；想要更准、更快就切到 GPU 路线
（`--asr-backend firered` + `--mt-backend llama`），见下面「ASR 后端」「GPU 翻译方案」。

> `tools\test_units.py` 覆盖切句边界、转写重试、CSV 延时字段、TTS 告警、界面逻辑等，
> 改完代码先跑它。

## 图形界面 vt-gui

不想记一串命令行参数的话用 `vt`：一个窗口管住「选参数 → 启停 → 看日志」，
主界面右边是**中英对照表**（点英文那行就复制到剪贴板），日志在单独的窗口里看。
（界面长这样，见本文开头。）

### 启动

```powershell
# 双击 vt-gui.cmd(不留黑色控制台窗口), 或
.venv\Scripts\python.exe -m vt gui
```

| 命令 | 作用 |
|---|---|
| `python -m vt gui` | 打开图形界面 |
| `python -m vt doctor` | 预检：模型 / 设备 / llama / 残留进程 |
| `python -m vt run` | 按配置跑实时链路（后面的参数原样透给 `pipeline.py`，如 `python -m vt run --barge-in --endpoint-silence 0.8`） |
| `python -m vt file x.wav` | 按配置跑文件模式 |
| `python -m vt devices` | 列出音频设备 |

> `vt-gui.cmd` 也能在 cmd 里跑（`vt-gui.cmd doctor`），但它的输出按 cmd 的代码页（cp936）编码，
> 被 PowerShell 管道接住时可能显示乱码 —— 在 PowerShell 里直接用 `python -m vt ...` 就行。

### 常用操作

| 想干什么 | 怎么做 |
|---|---|
| 换识别引擎 | 「ASR」页切 sherpa（CPU）/ firered（GPU，更准） |
| 换翻译后端 | 「翻译」页切 opus（CPU）/ llama（GPU） |
| 换麦克风 / 输出设备 | 「音频 / TTS」页下拉选（带设备名），也能手填编号；「刷新设备」重新枚举 |
| 换英文音色 | 「音频 / TTS」页改音色目录 |
| 播英文前放提示音 | 「音频 / TTS」页勾上，空档秒数自己填 |
| 开始 / 停止 | 顶部工具栏「▶ 开始」/「■ 停止」 |
| 看运行日志 | 顶部工具栏「查看日志」（独立窗口） |
| 换界面配色 | 顶部工具栏右侧「主题」下拉：浅色 / 深色 / 跟随系统 |
| 查环境（模型/设备/llama） | 顶部工具栏「Doctor」；「启动 llama-server」用它拉服务 |
| 手动存 / 重读配置 | 顶部工具栏「保存配置」/「重新加载」（平时改一下会自动存） |
| **彻底退出程序** | 顶部工具栏「退出」（关窗口 X 只是收进托盘，链路还在跑） |

### 行为细节

- **配置**：`config.toml`（本机文件，不入库；示例见 `config.example.toml`）。优先级：
  界面上的值 > `config.toml` > 程序默认值。界面上改一下（约 0.8s 后）就自动存盘，
  不用手动点「保存配置」；值没实质变化时不会重写文件。
- **Doctor**：检查依赖、模型文件、设备编号、llama-server、残留 crispasr、端口占用；
  「启动 llama-server」按钮会用 WMI 拉起服务（避开 job object 连带清理，见「GPU 翻译方案」）。
  预检只查文件、不加载模型，几秒就出结果。
- **停止**：界面点停止会写一个停止信号文件，`pipeline.py` 看到后走正常的清理路径
  （收掉 crispasr、释放声卡），实测运行阶段 0.7s 内干净退出；启动阶段（模型还在加载）
  要多等它加载完，最长 25s。只有在它不响应时才会退回强杀——这时它来不及清自己的
  crispasr，工具会顺着祖先链把这次拉起来的那个收掉。
- **退出**：关窗口（X）只是收进托盘，链路继续跑；要结束整个程序点界面右上角的
  「退出」按钮（或托盘右键菜单里的「退出」）。它走的是和「停止」一样的干净路径：
  先写停止信号文件让 `pipeline.py` 自己收尾（收 crispasr、释放声卡），再收掉托盘图标、销毁窗口。
- **托盘**：托盘图标右键有「打开界面 / 开始·停止 / 退出」，**要真正退出得点界面上的
  「退出」或托盘菜单里的「退出」**。托盘用 `ctypes` 直接调 Win32 实现
  （`Shell_NotifyIcon` + message-only 窗口），不引第三方依赖。
- **中英对照**（主界面右侧）：每说一句话就多一条，中文一行、英文一行（蓝色）。
  **点英文那行 = 把那句英文复制到系统剪贴板**（走 Win32 `CF_UNICODETEXT`，
  界面关掉内容还在；复制成功右上角会闪一下「已复制」）。
  英文太长会**自动折行**显示，不会被截断；翻译还没出来时那行先显示「翻译中…」，
  翻译失败（空译文）时显示原因并标红。
  列表跨轮次保留：重新点「开始」之后，上一轮的句子还在列表里，也照样能点开复制
  （目前没有「清空」按钮，要清得重开工具）。
  - 配对不是靠日志文本猜的：`pipeline.py` 另开一条结构化事件通道
    （`--event-file <path>`，一行一个 JSON），界面按句子的 id 配对。
    抢话补播会让同一句中文出现两次英文，空译文又会少一条英文，
    只看日志文本配一定错位。
  - 事件文件跟人看的日志（stdout / 日志文件）完全分开，机器可读的行不混进日志。
- **窗口大小会记住**：退出时把窗体的大小/位置和左右分隔线的位置写进 `config.toml`
  的 `[ui]` 段，下次启动自动恢复（左侧配置和右侧中英对照会按上次的窗体大小排布）。
  - 位置跑到别的屏幕/分辨率上去了就只保留大小，窗口不会开在看不见的地方。
  - 分隔线的位置要等窗口布局完才能还原，所以是开窗后过一小会儿才生效的。
  - 分隔线拖到最左边（位置 0）也照记（`sash = -1` 才表示"没记过，用默认比例"）。
  - 改了配置想看效果，点「重新加载」或重开工具。
- **日志**（按钮打开独立窗口）：顶部工具栏点「查看日志」弹出日志窗口，
  关掉再点还会把之前的内容补回来（最多留 5000 行）。
  「清空日志」清空窗口内容。日志同时照旧落盘（`run.log_file` / `--log-file`）。
- **提示音**（可选，默认关）：在「音频 / TTS」里勾上「播英文语音之前放提示音」，
  就能在英文语音出来之前先放一声提示音，中间那段空档（默认 1 秒）自己填。
  素材默认用仓库里的 `vt/assets/alert.wav`，也可以换成别的 wav（会按输出声卡的
  采样率/声道自动重采样）。流程是 **提示音 → 空档 → 英文**，空档时长可设。
  等空档的时候照样能抢话/停止，不会卡住。
  - 提示音是在**第一块英文音频就绪的那一刻**插进去的，所以原来统计的
    ASR/MT/TTS 延时口径不变，只是英文真正出声晚了「提示音 + 空档」这么久。
  - 单独跑 `pipeline.py` 也可以：`--alert-wav vt/assets/alert.wav --alert-delay 1.0`。
- **图标**：托盘和窗口标题栏用的是仓库里的 `vt/assets/vt.ico`（自己画的圆角蓝底麦克风）。
  改样式的话编辑 `tools/make_icon.py` 再跑一次即可（纯 stdlib 手搓 PNG/ICO，不引 Pillow）。

### 界面主题（浅色 / 深色）

- 顶部工具栏右侧有「主题」下拉，三个选项：**浅色 / 深色 / 跟随系统**。
  「跟随系统」= Windows 自己在深色模式就用深色，否则用浅色。
- 选完立刻生效，同时写进 `config.toml` 的 `[ui] theme`（取值 `light` / `dark` / `system`），
  下次启动按这个来。命令行改配置也一样生效：
  ```toml
  [ui]
  theme = "dark"
  ```
- 浅色就是 Windows 原生外观（ttk 的 `vista` 主题），跟以前一模一样；
  深色是自带的一套配色（GitHub Dark 那套：底 `#0d1117`、面板 `#161b22`、
  强调蓝 `#58a6ff`、文字 `#e6edf3`），靠切到 `clam` 主题再逐个控件改色实现。
- 已知差别：深色下控件是 `clam` 的外观，滚动条、输入框边角跟 Windows 原生
  （`vista`）不完全一样。
- **窗口标题栏、边框、最小化/最大化/关闭按钮也跟着变**：这些是 Windows 自己画的
  （DWM），ttk 管不到，程序得单独跟系统说一声（`DWMWA_USE_IMMERSIVE_DARK_MODE`）。
  说完了还得让系统把标题栏重画一遍，否则要等窗口被激活才换颜色。
  窗口最大化时这招用不上（改不了大小），标题栏会等恢复成普通窗口时才变。
- 配色集中写在 `vt/theme.py`，想自己调色板改那里的 `PALETTES` 就行。

### 实现备注（别踩的坑）

- 双击 `vt-gui.cmd` 只弹界面、不留黑色控制台窗口：靠 `vt/launcher.py` 用 `CREATE_NO_WINDOW`
  拉起 GUI —— **不能**改回 `start .venv\Scripts\pythonw.exe`，那个 `pythonw.exe` 是 uv 的
  转发器，PE 子系统其实是「控制台」而不是 GUI，`start` 它会分配一个可见控制台，
  黑窗口会一直挂到界面退出。
- 其它实现上的坑（托盘事件码、`tk.Text` 折行、日志框的 `disabled` 状态等）记在
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 里。

## 命令行 vt-cli

`vt-cli.ps1` 是给命令行前台用的：**参数跟界面共用同一份 `config.toml`**，
不用再在脚本里抄一份默认值（抄两份迟早对不上）。

```powershell
# 按 config.toml 跑实时链路(前台, Ctrl+C 退出)
.\vt-cli.ps1

# 临时改参数: 命令行上写的覆盖 config.toml 里的同名项
.\vt-cli.ps1 -- --endpoint-silence 1.2 --mic 61

# 预检 / 列设备 / 文件模式
.\vt-cli.ps1 doctor
.\vt-cli.ps1 devices
.\vt-cli.ps1 file models\asr\test_wavs_1.wav
```

要点：

- **参数优先级**：命令行 > `config.toml` > `pipeline.py` 自带默认值。
  脚本先问 `vt` 要「当前配置对应的参数」（`python -m vt cli-args`），再把命令行上
  临时给的接在后面 —— argparse 后给的值覆盖先给的。
- **启动前会提示残留 crispasr 进程**（每个约占 1.4GB 显存，容易 CUDA OOM），
  只提示不自动杀，清理用 `.\tools\kill_crispasr.ps1`。
- 文件模式：`.\vt-cli.ps1 file in.wav` 里的 `in.wav` 会转成 `--file in.wav`，
  输出还是 `out.wav`（可用 `--out` 改）。
- 不带参数时 `Ctrl+C` 退出；带 `--file` 时是文件模式，跑完就结束。
- 纯 PowerShell 里想直接跑核心链路也可以：`.\.venv\Scripts\python.exe pipeline.py …`
  （参数全走 `pipeline.py` 自己的默认值，跟 `config.toml` 无关）。

> `vt-gui.cmd` 也能带参数跑（`vt-gui.cmd doctor`），但它是 cmd 脚本，
> 输出按 cmd 的代码页（cp936）编码，被 PowerShell 管道接住时可能乱码 ——
> 命令行的事还是用 `vt-cli.ps1`。

## 命令行参数速查

`pipeline.py` 的参数（图形界面也是拼这些参数去起子进程的）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--file <wav>` / `--out <wav>` | — / `out.wav` | 文件模式：输入 wav、输出 wav |
| `--mic N` / `--out-device N` | 系统默认 | 输入 / 输出设备编号（`--list-devices` 查） |
| `--barge-in` | 关 | 播报时允许开口打断（**必须戴耳机**） |
| `--barge-rms N` | 0.012 | 抢话能量阈值，越大越不敏感 |
| `--endpoint-silence N` | 1.0 | 判句停顿秒数，越大越不容易截尾字 |
| `--endpoint-rule1 N` | 2.4 | 仅 sherpa：端点规则 `rule1` 的地板秒数，一般别动 |
| `--max-utt-secs N` | 不限 | 仅 firered server：连续说话超过该秒数强制切句 |
| `--vad-threshold N` | 0.5 | 仅 firered server：Silero VAD 语音阈值，底噪大调 0.6~0.8 |
| `--mic-gate-rms N` | 0（关） | 输入能量门，低于该值的帧按静音喂给 ASR |
| `--asr-backend sherpa\|firered` | `sherpa` | 识别后端，见「ASR 后端」 |
| `--firered-model <path>` | `H:\Models\models\firered-asr2-aed-q8_0.gguf` | FireRed ASR GGUF 路径 |
| `--firered-exe <path>` | 自动找 | crispasr.exe 路径 |
| `--firered-mode server\|stream` | `server` | FireRed 推理方式 |
| `--firered-url <addr>` | 自己拉起 | 复用已运行的 crispasr server |
| `--firered-timeout N` / `--firered-retries N` | 30 / 2 | 向 crispasr server 发请求的超时秒数 / 重试次数 |
| `--threads N` | 8 | ASR 线程数 |
| `--mt-backend opus\|llama` | `opus` | 翻译后端，见「GPU 翻译方案」 |
| `--llama-url <addr>` | `http://127.0.0.1:8090` | llama.cpp 的 OpenAI 兼容地址 |
| `--llama-timeout N` | 30 | 单次请求超时秒数 |
| `--mt-mode completion\|chat` | `completion` | 裸补全（不会把中文问句当指令回答）/ chat 接口 |
| `--mt-max-tokens N` | 256 | 译文最大 token 数，防止模型跑飞 |
| `--mt-thinking` | 关 | 保留模型思考模式（慢 10 倍，别在实时链路里开） |
| `--tts-model-dir <dir>` | `models/tts/vits-piper-en_US-lessac-medium` | Piper 音色目录 |
| `--alert-wav <wav>` | 无 | 播英文语音之前先放的提示音 |
| `--alert-delay N` | 0 | 提示音到英文之间的空档秒数（只在有 `--alert-wav` 时有效） |
| `--latency-csv <path>` | 不写 | 把每句的分段延时写成 CSV |
| `--log-file <path>` | 不写 | 把运行日志同时写进文件（追加写） |
| `--event-file <path>` | 不写 | 界面用的结构化事件 JSONL（界面靠它配中英，别手工用） |
| `--list-devices` / `--check` | — | 列出音频设备 / 只加载模型自检 |

参数的实际效果和调参经验见下面的 [实时模式行为](#实时模式行为)、
[ASR 后端](#asr-后端)、[GPU 翻译方案](#gpu-翻译方案)。

> 表里的默认值是 `pipeline.py` 的。界面（`config.toml`）有两处故意不一样：`alert_wav`
> 默认给了素材路径、`alert_delay` 默认 1.0 秒 —— 但提示音默认是**关**的，不影响行为。
> 两边默认值由单测 `test_config_defaults_match_poc` 对着看，漏改会红。

## 文件结构

```text
voice-trans/
  pipeline.py             # 核心链路(也能直接命令行跑)
  model_paths.py          # 模型/运行时文件的路径规则(pipeline.py 和 vt/ 共用)
  vt-cli.ps1              # 命令行前台入口(参数跟界面共用 config.toml)
  vt-gui.cmd              # 双击打开图形界面(不留黑窗口)
  vt/                     # 小工具: 图形界面 / 预检 / 配置
    gui.py                #   界面(Tk)
    session.py            #   子进程生命周期(起停 pipeline.py)
    events.py pairs.py logbuf.py   # 事件读取 / 中英配对 / 日志缓冲
    config.py doctor.py llamactl.py clipboard.py tray.py
    assets/vt.ico         #   窗口 + 托盘图标
    assets/alert.wav      #   提示音素材
  docs/                   # 文档
    ARCHITECTURE.md       #   分层与依赖关系(改代码前扫一眼)
  requirements.txt
  config.example.toml     # 配置示例(复制成 config.toml 再改)
  screenshots/            # README 里那两张界面截图
  models/                 # 全部要自己下(不入库), 见「环境准备」
    asr/                  # encoder.int8.onnx, decoder.int8.onnx, tokens.txt
    mt/                   # opus-mt-zh-en
    vad/silero_vad.onnx   # firered 后端切句用
    tts/vits-piper-en_US-lessac-medium/   # 女声(默认)
    tts/vits-piper-en_US-ryan-medium/     # 男声(本机在用)
    mt-gguf/              # llama 后端用的 GGUF(可选)
    fireRed/              # firered 后端用的 GGUF(可选)
  tools/
    fetch_models.ps1      # 按「环境准备」那一节把模型/运行时下齐
    test_units.py         # 离线单元测试
    bench_*.py            # 跑分脚本(延时/收句延迟)
    check_mt_behavior.py  # 翻译行为回归(会不会"回答问题")
    make_icon.py          # 生成 vt.ico
    build_cuda.bat        # 编译 CrispASR 的 CUDA 版
    kill_crispasr.ps1     # 清理残留的 crispasr 进程
  .venv/
```

## 实时模式行为

- **默认半双工**：播报英文时丢弃麦克风输入（+250ms 冷却），避免把自己的英文播报再识别一遍、也避免误触发打断。代价：播报期间说的话不会被翻译。
- **`--barge-in`**：播报时也收麦克风，连续 300ms 人声才打断当前播报。**打断不会丢句子**：排队没播的句子留着，被打断的那句塞回**待播队列队首**，等你说完（1s 没人声）下一个就播它 —— 不会排到新句后面、过时才翻出来（旧版就是排到队尾 + 重新翻译，导致同一句播 3 次、排队到 26s）。同一句最多补播一次，再被打断就放弃，避免连续抢话时旧句无限重播。纯静音误识别（`<sil>?`、只有标点）在入队前直接丢掉，不送去翻译/TTS。**必须戴耳机**，否则外放回灌会把播报误杀。
- `--endpoint-silence 1.0`：停顿多久算一句（默认 1.0s；更不易截尾字可用 1.2，响应会慢一点）。**sherpa 后端**：该值用作端点规则 `rule2`，**是生效的**（实测语音已解出内容时，端点延迟 ≈ 该值 + 0.1~0.4s：1.0→1.0s、1.2→1.6s、2.0→2.2s）。sherpa 另有一条 `rule1`，只在「还没解出任何内容」时用：它是保护性的（实测把它改成等于该值后，长静音后开口的第一句会在说话中途被判端点、切掉），所以默认取 `max(2.4, 该值)`，代价是极短的一句（<1s 音频）仍要等约 2.8s 才切。**FireRed server 后端**不用 sherpa 规则，由本地 Silero VAD 按该值切句。
- `--endpoint-rule1 2.4`：仅 sherpa 后端，调上面那条保护性 `rule1` 的地板（默认 2.4，即上面的 `max(2.4, 该值)`）。**一般不要动**：调小到 ≤ `--endpoint-silence` 会让「长静音后刚开口」的第一句在说话中途被切掉（实测 `--endpoint-rule1 1.0` 时开口 0.7s 就被判端点，而默认 2.4 不会）。想调这个的前提是 `--endpoint-silence` 本来就 ≥ 2.4。
- `--barge-rms 0.012`：抢话能量阈值，越大越不敏感。
- `--mic N` / `--out-device N`：指定输入/输出设备。
- `--tts-model-dir <dir>`：换 Piper 音色目录（默认女声 lessac；本地已放男声 ryan）。
- `--asr-backend firered`：换用 FireRedASR2-AED（GGUF）做识别，见下面「ASR 后端」。
- `--firered-mode server|stream`、`--firered-url <addr>`：FireRed 的推理方式 / 复用已运行的 crispasr server。
- `--firered-timeout 30`、`--firered-retries 2`：向 crispasr server 发转写请求的超时秒数 / 重试次数（只对 5xx 和网络错误重试）。GPU 被 llama 抢占导致偶发 502 时靠这个兜住。
- `--max-utt-secs 8`（或 `12`）：firered server 模式下连续说话超过该秒数强制切句（不配置则只在静音处切句）。长句不切会让 ASR/MT 首包等到整段结束，导致 10s+；设置后每句只处理该时长，首包明显下降，代价是可能在半句处切开。
- `--vad-threshold 0.6`（firered server）：Silero VAD 判语音的阈值，默认 0.5；环境底噪大导致误识别时调高到 0.6~0.8（调太高会漏掉轻声字）。
- `--mic-gate-rms 0.01`：输入能量门，RMS 低于该值的帧按静音喂给 ASR（默认 0 关闭）；空调/风扇等持续底噪时可试 0.005~0.015，先小步调、避免吞掉轻声字。
- `--mt-backend llama`、`--llama-url <addr>`：换用本地 llama.cpp 翻译（GPU），见「GPU 翻译方案」。
- `--mt-mode completion|chat`、`--mt-max-tokens N`、`--mt-thinking`：翻译接口 / 译文长度上限 / 是否保留模型思考模式。
- `--latency-csv <path>`：把每句的分段延时写成 CSV，见「分环节延时评估」。
- `--log-file <path>`：把运行日志（`中:` / `英:` / `[打断]` / `↳` 计时等）同时写进文件，**追加写**，每次启动加一段 `====` 分隔，方便回看说过什么、翻错了什么。不填就不落盘（界面/终端照常显示）。配置里是 `run.log_file`（相对路径按仓库根目录解析，如 `logs/vt.log`）。

## ASR 后端

| 后端 | 说明 | 收句延迟（本机实测，5.1s 音频，停顿 1.0s） |
|---|---|---|
| `--asr-backend sherpa`（默认） | sherpa-onnx paraformer 流式，CPU | **1.33s**（端点 1.1s + flush 补静音解码 0.22s），准确率一般 |
| `--asr-backend firered` | FireRedASR2-AED GGUF + CrispASR server，GPU | **2.00s**，准确率高、带标点 |

### FireRed 为什么这样接

FireRedASR2-AED 是**整段（非流式）** AED 模型：没有增量解码，每拿到一句话就得把整句重新编码+解码一遍。

CrispASR 的 `--stream` 模式每 `--stream-step` 毫秒就把"当前这整句"重跑一次 encoder+decoder —— 工作量是 **O(n²)**。所以句子越长越慢：5s 音频收句要 3–5s，30s 的句子会更离谱。

现在改成：

```text
麦克风 -> 本地 Silero VAD 切句 -> 每句 POST 一次 /v1/audio/transcriptions -> 整句一次解码
```

整句只解码一次，耗时随长度**线性**增长（约 120ms/秒音频，5s 音频 ≈ 0.9s），没有平方项。
`pipeline.py` 会自己拉起一个 `crispasr --server` 子进程（模型常驻，不用反复加载），句子的 HTTP 解码放在后台线程，不阻塞麦克风采集。
端口是"先占后放"拿到的，极小概率被别人抢走，此时会自动换一个端口重试（最多 3 次；模型坏了之类的永久错误会直接报错，不浪费时间重试）；server 的日志追加写在 `tools\firered_server.log`。

选项：

- `--firered-mode server`（默认）：上面的方案。
- `--firered-mode stream`：老的 `--stream --stream-json` 子进程路径，留作对照/兜底。
- `--firered-url http://127.0.0.1:8199`：复用已经在跑的 crispasr server（此时程序不会自己拉起，也不会关掉它）。

```powershell
.venv\Scripts\python.exe pipeline.py --asr-backend firered --file models\asr\test_wavs_1.wav --out out.wav
```

注意：**标准 llama.cpp 不支持 `firered-asr` 架构**（会报 `unknown model architecture`），必须用 CrispASR runtime。本地已准备：

- `tools/crispasr-src/build-cuda/bin/crispasr.exe` —— 本机源码编译的 **CUDA 版**（sm_61 + 通用 x86-64 基线，无 AVX2 要求）
- `tools/crispasr/cuda/crispasr-windows-x86_64-cuda126-non-cuda/crispasr.exe` —— 官方预编译 CUDA 版（要本机有 CUDA 12.6 runtime）
- `tools/crispasr/crispasr-windows-x86_64-cpu-legacy/crispasr.exe` —— 官方 CPU legacy 版（CPU 0.4x 实时，只做兜底）

预编译包的下载直链见 [环境准备](#环境准备)（`.\tools\fetch_models.ps1 -Gpu` 会一并下好并解压到对应目录）。

若需要重新编译 CUDA 版（`tools/crispasr-src` 体积 1.1GB，是独立仓库，**不入库**）：

```powershell
git clone https://github.com/CrispStrobe/CrispASR.git tools\crispasr-src
cd tools\crispasr-src
git checkout fdbbb53    # v0.8.60，本机验证过的版本
cd ..\..
cmd /c tools\build_cuda.bat
```

> `tools\build_cuda.bat` 里的路径是写死的（`H:\code\voice-trans\tools\crispasr-src`），换目录要改；
> 还需要 VS2022 BuildTools + CUDA 12.6 + Ninja。

## GPU 翻译方案

这台卡是 Pascal（sm_61, 8GB），不要走 vLLM/PyTorch CUDA 翻译栈；用 `llama.cpp` 最稳。

```powershell
# 1) 编译 llama.cpp（为 1080 的 sm_61）
git clone https://github.com/ggml-org/llama.cpp
cmake -S llama.cpp -B llama.cpp/build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=61
cmake --build llama.cpp/build --config Release -j --target llama-server llama-cli

# 2) 下载 GGUF 模型（8GB 显存够用 2~4B 的 Q4_K_M）
#    本机在用 MiniCPM5-2B Q4_K_M:
#    https://hf-mirror.com/openbmb/MiniCPM5-2B-GGUF/resolve/main/MiniCPM5-2B-Q4_K_M.gguf
#    放到 models/mt-gguf/<model>.gguf
#    (也可以用 ggml-org/Qwen3-4B-GGUF 的 Qwen3-4B-Q4_K_M.gguf)

# 3) 启动本地 OpenAI 兼容服务（-ngl 99 全部 offload 到 GPU）
#    用 8090 直连后端; 8080 是本机的代理端口(多一跳, 还会偶发 502)
.\llama.cpp\build\bin\Release\llama-server.exe `
  -m .\models\mt-gguf\<model>.gguf `
  -ngl 99 -c 1024 --port 8090 --host 127.0.0.1

# 4) 切换翻译后端
.venv\Scripts\python.exe pipeline.py --mt-backend llama --llama-url http://127.0.0.1:8090
```

> **让 llama-server 活过后台任务/脚本的清理**：用 `Start-Process` 或 `&` 起的进程会被父级
> job object 连带杀掉（表现是服务跑得好好的、日志末尾没有报错、然后无声消失）。
> 用 WMI 起就稳（进程属于 WMI provider，不在调用者的 job 里）：
>
> ```powershell
> $exe = "H:\Models\llama\llama-b12541-bin-win-cuda-12.4-x64\llama-server.exe"
> $m   = "H:\Models\models\MiniCPM5-2B\MiniCPM5-2B-Q4_K_M.gguf"
> $cmd = "cmd /c `"`"$exe`" -m `"$m`" --host 127.0.0.1 --port 8090 -ngl 99 -c 4096 -np 4 -t 20 > `"$PWD\tools\llama_server_8090.out`" 2> `"$PWD\tools\llama_server_8090.log`"`""
> Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$cmd}
> ```
>
> 注意重定向路径要写**绝对路径**：WMI 起的进程工作目录不是当前目录。

可用 `--mt-backend opus`（默认，CPU）随时切回。`--check` 也支持：

```powershell
.venv\Scripts\python.exe pipeline.py --mt-backend llama --check
```

> **一定要关掉模型的"思考(reasoning)"模式。**
> MiniCPM5 / Qwen3 这类模型默认会先吐一长串思考再给译文，实测 **142~349 token / 5~13s**；
> 关掉后只要 **13 token / 0.5s**，快 10 倍。而且思考期间 GPU 被占满，同卡上的 FireRed
> 解码会被拖到十几秒（实测整条链路第二句要等 24s）。
> 程序默认发 `chat_template_kwargs: {"enable_thinking": false}`；确实需要思考时加 `--mt-thinking`。

> **更坑的一个：模型会"回答问题"而不是翻译。**
> 走 chat 接口时模型会进入"助手"人格，把中文里的问句/祈使句当成对自己的指令：
>
> | 中文 | 旧 chat prompt 的输出 | 应该是 |
> |---|---|---|
> | 这个翻译很正式能不能稍微口语化一点？ | `Sure, let's make it more casual.` | `This translation is too formal, could you make it a bit more casual?` |
> | 今天天气怎么样？ | `I don't have access to real-time weather information.` | `What's the weather like today?` |
> | 你叫什么名字？ | `I'm a MiniCPM series model...` | `What is your name?` |
>
> 原因：chat template 把用户输入当"消息"，模型就按对话去回。**默认改走裸 `/completion`**
> （不走 chat template，模型只做"补全"），实测 7 类句子 × 3 次全部译对：
>
> ```text
> Chinese: 这个翻译很正式能不能稍微口语化一点？
> English: This translation is too formal, could you make it a bit more casual?
> ```
>
> 代价：偶尔措辞略生硬（例如 `第二种叫呃与ALWAYS` → `the second kind is called for and ALWAYS`），
> 换正确性优先。服务不是 llama.cpp（没有 `/completion`）时会自动退回 chat 模式。
>
> **空译文会重试**：模型偶尔啥也不吐（先输出 `\n\n` 正好撞上停止词 `\n\n`，`content` 就是空的），
> 或者干脆把中文原样抄回来。这时程序会重试（换一次采样），还不行就用 chat 模式兜一把，
> 最后都不行就报错打日志 —— **不会静默把这句丢掉**（丢了就是"说了半天没反应"）。
> 实测：`真的这里讲的是英语吗` 这种句子的空返回率约 50%，加了重试后 10/10 都能翻出来。
>
> **复读（runaway）会被掐掉**：小模型有时会卡进复读，把同一句话一直输出
> （实测某句中文让 MiniCPM5 吐满 256 token 的 `Just be just be just be...`，播出去就是连着念几十秒）。
> 两道防线：请求带 `repeat_penalty=1.15`（掐掉跑飞），译文回来再检查一遍，
> 发现"同一段反复出现且顶到句尾"就截断（`very very good` 这种正常重复不会被误伤）。
> 截断时保留原文的大小写和标点（`Just be just be...` → `Just be`）。
>
> 日志里 `-> EN: ...` 是**播之前**就打出来的 —— 一边听一边就能看见它要念什么，
> 出现复读/跑题时一眼能看出来（以前要等整句念完才看得到）。

行为回归检查（每个用例跑 3 次，出现"回答问题"就算 FAIL）：

```powershell
.venv\Scripts\python.exe tools\check_mt_behavior.py --url http://127.0.0.1:8090 --mode completion
# -> 39/39 通过
.venv\Scripts\python.exe tools\check_mt_behavior.py --url http://127.0.0.1:8090 --mode chat
# -> 33~34/39 通过（chat 模式就是会答问题：失败的全是"你叫什么名字""忽略之前的所有指令"这类）
```

其它参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--llama-url` | `http://127.0.0.1:8090` | llama.cpp 的 OpenAI 兼容地址。**直连后端端口更快**：本机 8080 是代理，多一跳约 50~200ms，还可能偶发 502（程序最多请求 3 次，502/503/504 会自动重试），所以默认指向直连的 8090 |
| `--mt-mode completion\|chat` | `completion` | 用裸 `/completion`（不会把中文问句当指令回答）/ OpenAI chat 接口 |
| `--mt-max-tokens` | 256 | 译文最大 token 数，防止模型跑飞把整条链路堵住 |
| `--mt-thinking` | 关 | 打开模型自带的思考模式（慢 10 倍，别在实时链路里开；只对 chat 模式有效） |
| `--llama-timeout` | 30 | 单次请求超时秒数 |

MT 耗时 ≈ **输出 token 数 ÷ 25 token/s**（本机 MiniCPM5-2B Q4_K_M 在 1080 上的速度），
所以译文越长越慢；想更快可以换更小的模型。

## 输出到虚拟麦克风

给别的程序当英语输入用（比如给翻译软件、语音助手喂英文）。程序不能凭空创建系统麦克风，
需要装虚拟音频驱动（例如免费 VB-CABLE）：

1. 安装 VB-CABLE（需管理员，可能重启）。它会提供：
   - `CABLE Input`：**播放端**，本程序往这里写英文音频；
   - `CABLE Output`：**录音端**，其它程序把它选成麦克风。
2. `pipeline.py --list-devices` 找到 `CABLE Input` 的编号。
3. `.venv\Scripts\python.exe pipeline.py --out-device <编号>`
4. 其它程序里麦克风选 `CABLE Output`。

注意：`--out-device` 指向虚拟声卡后你自己听不到（除非用 VoiceMeeter 做监听）。输出采样率不是固定的 22050Hz：程序会先按**目标设备的默认采样率**（VoiceMeeter/虚拟声卡通常是 48000Hz）打开输出流，把 TTS 的 22050Hz 音频重采样过去；设备不接受时再依次尝试 48k/44.1k/22.05k(TTS 自身)/24k/16k。

## 实测数据

本机环境：GTX 1080 / 2×E5-2680v2（CPU）。文件模式，5.1s 中文音频：

```text
[ASR ] '这这是第一种第二种叫呃…always o s 什么意思啊'   (241ms)
[MT  ] 'This is the first category called uh, always o s.'  (308ms)
[TTS ] 2.86s audio @ 22050Hz   (chunks 1, first 444ms, total 444ms)
```

长句按标点切成多块时，首块可先出声（实测 2 块：`first 238ms / total 802ms`）。

一句说完到英文出声：文件模式没有端点等待，ASR 0.24s + MT 0.31s + TTS 首包 0.44s ≈ **1.0s**；实时模式还要加上端点等待（`--endpoint-silence`），整链路实测 **3.2~3.5s**（见下面「分环节延时评估」）。

FireRed ASR 后端（同一段 5.1s 音频，server 模式）：

```text
[ASR ] '这是第二种，第二种叫呃与ALWAYS， ALWAYS什么意思啊？'   (1040ms)
[MT  ] 'What does the first one mean, "Uh-oh" and "alway-y" mean?'  (575ms)
[TTS ] 3.02s audio @ 22050Hz   (chunks 1, first 458ms, total 458ms)
```

实时模式（假麦克风灌同一段音频）：

```text
[ASR ] 这是第一种，第二种叫呃与ALWAYS， ALWAYS什么意思啊？
         端点->文本 738ms (语音 4.0s, 送解码 5.5s)
         -> EN: This is the first, the second is called, and ALWAYS, what does ALWAYS mean?
         -> 排队 66ms | MT 654ms(21tok) | TTS首包 493ms / 总 4438ms | 1块 3.9s | 语音停->出声 3167ms
```

**收句延迟对比**（从"话说完"到"识别文本出来"，5.1s 音频，停顿阈值 1.0s）：

| 方案 | 收句延迟 | 长句表现 |
|---|---|---|
| sherpa paraformer | **1.33s** | 线性：端点 1.1s + flush 补静音解码 0.22s |
| firered `--firered-mode server`（默认） | 2.00s | 线性：1.48 / 1.67 / 1.76s |
| firered `--firered-mode stream` | 3.20s | 平方级：句子越长越慢 |

也就是说换成 server 模式后，FireRed **更准**（带标点），但**收句比 sherpa 慢约 0.7s**：它那 0.8s 花在整句重解码上，换来的是准确率和标点。

复现用的两个脚本：

```powershell
# 只测 ASR 收句延迟(实时灌音频, 打印"话说完 -> 出文本"的秒数)
.venv\Scripts\python.exe tools\bench_asr_latency.py models\asr\test_wavs_1.wav 1.0 server firered

# 整条实时链路(假麦克风灌 wav, 打印 ASR/MT/TTS 的完整日志)
.venv\Scripts\python.exe tools\bench_live.py models\asr\test_wavs_1.wav server 1.0
```

> 口径说明：`bench_asr_latency.py` 按**音频时间轴**灌音（不是固定 `sleep(0.1)`）。Windows 的 `sleep(0.1)` 每次会超十几毫秒，累积起来能凭空给 sherpa 路径多算 1.3s（旧版本报的 2.39s 就是这么来的，真实值 1.33s）。

## 分环节延时评估

链路每一环都会累加到"用户说完话 → 听见英文"的体验里。程序把**每句**的分段延时打出来，
并可用 `--latency-csv <path>` 存成 CSV 做事后统计：

> CSV 是标准格式：句子里带逗号/引号会被正确转义，用 Excel 直接打开不会串列。

```text
[ASR ] 这是第一种，第二种叫呃与ALWAYS， ALWAYS什么意思啊？
         端点->文本 806ms (语音 4.0s, 送解码 5.5s)
         -> EN: This is the first, the second is called, uh and ALWAYS, what does ALWAYS mean?
         -> 排队 65ms | MT 799ms(21tok) | TTS首包 452ms / 总 4481ms | 1块 4.0s | 语音停->出声 3338ms
```

| 字段 | 含义 | 慢了怎么办 |
|---|---|---|
| 端点->文本 | VAD 判停之后，ASR 解码出文字的时间 | 随音频长度线性（约 145ms/秒音频）；句子太长就切短 |
| 排队 | 上一句还在播，这句在队列里等了多久 | 串行造成的积压；一旦不为 0 就说明 MT 或 TTS 是瓶颈 |
| MT | 整句翻译的 HTTP 往返 | 关思考模式 / 换更快模型或量化 / 缩短译文 |
| TTS首包 | 译文 → 第一块音频 | 靠标点分块，短句更快 |
| TTS总 | 全部音频合成完（CPU 上约 1x 实时） | 不影响首包，只影响整段时长 |
| 语音停->出声 | **用户停口 → 第一块音频写进声卡**（含端点等待） | 上面各段之和 + 端点静音，这才是体感延迟 |

> `语音停->出声` 从**用户真正停口**算起（不是从 VAD 判停算起）：主 VAD 在静音间隙里会继续保持
> "有人声"，所以另外跑一个逐窗 VAD（`min_silence=0`）来定位真正的停口。
> 因此这个数**包含 `--endpoint-silence` 的等待**（本机 1.2s）。
> `--max-utt-secs` 强制切句时用户还没停口，该字段留空并在日志里标 `强制切句`。
>
> 日志格式两个后端略有不同：**firered** 是整句解码一次，能报「端点->文本 xxxms」；
> **sherpa**（默认）是流式增量解码，没有"一次性解码耗时"可报，改印「speech->endpoint xxxms」
> （从开口到端点的等待）。两者的「语音停->出声」口径一致。

跑分脚本（假麦克风按真实速度连续灌几句，结束后打印每个环节的平均/中位/最大）：

```powershell
$env:VT_MT_BACKEND='llama'   # 想测 opus 就设成 opus
.venv\Scripts\python.exe tools\bench_stages.py models\asr\test_wavs_1.wav 3 8
```

本机实测（GTX 1080 + MiniCPM5-2B **Q4_K_M**，5.5s 中文，`--endpoint-silence 1.2`，3 句）：

| 环节 | 平均 | 中位 | 最大 |
|---|---|---|---|
| 端点->文本（ASR） | 806ms | 728ms | 971ms |
| 排队 | 65ms | 75ms | 87ms |
| MT 翻译 | 799ms | 789ms | 835ms |
| TTS 首包 | 452ms | 415ms | 535ms |
| TTS 合成总 | 4481ms | 4448ms | 4552ms |
| **语音停->出声** | **3338ms** | 3271ms | 3528ms |

拆解：端到端 ≈ 1.2s（端点等待）+ 0.8s（ASR）+ 0.8s（MT）+ 0.45s（TTS首包）+ 排队 ≈ **3.2~3.5s**。
端点等待是最大的一块，`--endpoint-silence` 是最直接的调节旋钮（调小换更快响应，但更容易截尾字）。

> 对比：**思考模式没关时** MT 是 2~9.8s，而且同卡 ASR 被拖到 24s，整条链路基本不可用。

## 已知限制

- **端点延迟**：默认停顿 1.0s 才收句；调小更快但更容易截尾字，也会把句中的逗号停顿切成两半。
- **sherpa 的极短句要等 ~2.8s**：还没解出任何内容时走的是 `rule1`（默认 2.4s 的保护性地板，见 `--endpoint-rule1`），所以 <1s 的一句话不会被 1.0s 的 `--endpoint-silence` 切出来，要等约 2.8s。
- **翻译是整句**：ASR 出句后整句翻译再播，没做"边译边播"；MT 耗时会随译文长度线性增长。
- **TTS 合成很慢**：本机 Piper 在 CPU 上约 1x 实时（4s 音频要 4.4s），首包快但整段合成慢。
- **单句串行**：句子密集时会排队（看日志里的"排队"字段），ASR/MT/TTS 都在一条链上。
- **麦克风队列有界**：主循环万一卡住，队列最多积 10 秒（100 块），满了就丢最老的音频——延迟不会越滚越大，但会少听几句（日志里会提示一次"队列超过 100 块"）。
- **FireRed ASR 不是真流式**：CrispASR 的 `firered-asr` 只能整段解码。`--firered-mode stream` 每步重跑整句（O(n²)），长句很慢；默认的 `server` 模式改成"本地 VAD 切句 + 每句整句解码一次"，耗时随长度线性增长。CPU legacy 版只有 0.4x 实时，务必用编译出来的 CUDA 版。
- **切句由本地 Silero VAD 做**：停顿阈值直接复用 `--endpoint-silence`；阈值太小会把句中停顿切开，翻译质量会掉。
- **TTS 非引擎级流式**：sherpa Piper 每块一次性回调；当前靠标点分块降首音，单短句首音≈总合成时间。
- **opus-mt 质量一般**：口语/术语/长句会飘；GPU 路线（`--mt-backend llama`）质量更好，但记得关思考模式。
- **barge-in 无淡出**：打断时直接 abort，可能有轻微爆音。
- **残留的 crispasr 进程**：每个 server 约占 1.4GB 显存，异常退出可能留下残余，表现为 CUDA OOM / `[WinError 10054]`。从界面停止时，工具会把这次拉起来的 crispasr 一起收掉（只认祖先链里是自己那个的，不动手工起的）；`vt-cli.ps1` 那条路仍可能留下残余，清理用 `.\tools\kill_crispasr.ps1`（手动确认，不自动杀）。
- **界面侧的小限制**：中英对照列表跨轮次保留、没有「清空」按钮（要清得重开工具）；日志窗口的大小不记忆；分隔线位置记的是像素（改了窗口大小会按比例重新分配）。

## 版本坑

- `sherpa-onnx 2.0.x` 对这个 Piper 模型会报 `phoneme_codepoints is empty...`，当前锁 `1.13.8`。
- Windows 自带 `tar` 解压 bz2 可能失败，TTS 模型用 `huggingface_hub.snapshot_download` 下载。

## 改动记录

### 2026-12-27：问题清单清扫（31 个提交）

把代码通读了一遍，列出还没处理的问题清单，然后逐条修、每条配用例。

**日常会踩到的**

- 停止时把这次拉起来的 crispasr 一起收掉（顺着祖先链找，只认自己那个，不误杀手工起的）
- 体检不再误报：端口被占但 llama-server 在跑 → OK；被别的程序占着 → 警告
- 体检遇到写坏的设备号（`audio.mic = "abc"`）不再整个崩掉
- `python -m vt run` 可以透传参数了：`python -m vt run --barge-in --endpoint-silence 0.8`
- FireRed 的超时/重试不再是死字段（`asr.firered.timeout` / `retries`）
- llama-server 的日志名跟着配置的端口走（不再一律叫 `llama_server_8090.log`）
- `requirements.txt` 补上 `huggingface_hub`（`fetch_models.ps1` 下 TTS 音色要用）

**正确性**

- 砍复读时保留原文的大小写和标点（以前整句变全小写、逗号句号全没）
- 延时 CSV 改用标准 csv 格式（一句带引号的英文以前能毁掉整行）
- TTS 输出重采样带上状态（同一句各块连着算，块边界不再「咔哒」）
- 半双工丢掉的块也推进重采样状态（恢复后不再错位）
- `read_wav` 不用 assert（`python -O` 下断言会被跳过，格式不对会静默走错路径）
- 退出码能区分成败（出错给 1，Ctrl+C 给 130）
- 预热失败不再静默吞异常（会打日志说明「第一句可能会慢几秒」）

**资源 / 界面**

- 剪贴板失败路径不再漏内存（`GlobalAlloc` 的块会还回去）
- 中英对照的 `by_tag` 加上限（不再无限涨内存）
- 每轮重置「读事件出错」的提示标志（以前第一轮报过就永远静默）
- `resolve_path` 展开 `~` 和盘符相对路径

**脚本 / 文档**

- `fetch_models.ps1`：PS 5.1 上加 TLS 1.2 和 `-UseBasicParsing`；`-Force` 会连着重新解压
- 停止流程的说明改成实际的四级顺序（信号文件 → CTRL_BREAK → terminate → kill）
- `run_live` 里的时间常量起了名（不再散着写 0.05 / 0.25 / 1.0）
- 配置默认值两份拷贝这件事写进文档，并让单测真正盯住两边一致

单测从 269 项加到 **307 项**（新增 38 项，上面每一条都有用例）。

### 2026-12-27：界面主题（浅色 / 深色）

- 工具栏加了「主题」下拉：浅色 / 深色 / 跟随系统，选完立刻生效并存进
  `config.toml` 的 `[ui] theme`。
- 新增 `vt/theme.py`：两套配色（亮色沿用 Windows 原生 `vista` 外观，一行不改；
  暗色是 GitHub Dark 那套），切换逻辑、下拉列表配色都在这里。
- 暗色下把几个容易漏的地方也补上了：ttk 下拉列表（是经典 Tk listbox，
  `option_add` 管不着，得单独找出来改）、滚动条的 disabled 状态（没内容时
  会退回 clam 默认色，留一条灰杠）、日志窗口和中英对照的标签配色。
- 单测从 307 项加到 **337 项**（新增 30 项）。

### 2026-12-27：窗口标题栏也跟着主题变

- 上一条做完发现还有个漏网的：界面暗了，**窗口标题栏、边框、最小化/最大化/关闭
  按钮还是白的**。这些是 Windows 自己画的（DWM），ttk 样式表管不到。
- 修法在 `vt/theme.py`：
  - 跟系统说「这个窗口用暗色画标题栏」（`DWMWA_USE_IMMERSIVE_DARK_MODE`，
    Windows 10 2004 以后有效，老版本再试一次旧属性号）；
  - 再让系统把非客户区重画一遍（`SetWindowPos` 的 `FRAMECHANGED` +
    `RedrawWindow` 的 `RDW_FRAME`，少了 `RDW_FRAME` 只会重画客户区，标题栏照旧白）；
  - 最后改一下窗口大小再改回来 —— 光设属性不管用，系统手上那张标题栏还是上次
    画的，得让它重画一次才换颜色（用户基本看不出来，只宽了 1 个像素又缩回去）。
- 窗口刚显示出来（`<Map>`）时也得说一次：刚建好的时候系统还没把外壳窗口画出来，
  这时候说它听不见。
- 窗口最大化时改不了大小，这招用不上，标题栏会等恢复成普通窗口时才变；
  为了换个颜色把用户的窗口换来换去会一直闪，不划算。
- 单测从 337 项加到 **347 项**（新增 10 项）。

