# 中文语音 -> 英文语音（最小 PoC）

本目录是一个**端到端可运行**的最小实现：

```text
麦克风/文件
   -> 流式 ASR   sherpa-onnx streaming paraformer (zh-en, int8, CPU)
                 或 FireRedASR2-AED GGUF + CrispASR (GPU, 更准)
   -> 中译英     Helsinki-NLP/opus-mt-zh-en (PyTorch CPU)  或  llama.cpp (GPU)
   -> 英文 TTS   sherpa-onnx vits-piper en_US-lessac-medium (CPU)
   -> 播放/存 wav
```

默认全 CPU；翻译后端可切到本地 `llama.cpp` GPU（见下文）。

## 目录

```text
voice-trans/
  poc.py                 # 主链路(也可以直接命令行跑)
  model_paths.py         # 模型/运行时文件的路径规则(poc.py 和 vt/ 共用)
  vt/                    # 小工具: 图形界面 / 预检 / 配置
  vt.cmd                 # 双击打开图形界面
  ARCHITECTURE.md        # 分层与依赖关系(改代码前扫一眼)
  config.example.toml    # 配置示例(复制成 config.toml 再改)
  models/
    asr/                 # encoder.int8.onnx, decoder.int8.onnx, tokens.txt
    mt/                  # opus-mt-zh-en
    vad/silero_vad.onnx  # firered 后端切句用
    tts/vits-piper-en_US-lessac-medium/
  .venv/
```

## 小工具 vt（图形界面）

不想记一串命令行参数的话，用 `vt`：一个窗口管住「选参数 → 启停 → 看日志」。
主界面右边是**中英对照表**（点英文那格就复制到剪贴板），日志在单独的窗口里看。

```powershell
# 双击 vt.cmd, 或
.venv\Scripts\python.exe -m vt gui

# 命令行形态
.venv\Scripts\python.exe -m vt doctor          # 预检: 模型/设备/llama/残留进程
.venv\Scripts\python.exe -m vt run             # 按配置跑实时链路
.venv\Scripts\python.exe -m vt file x.wav      # 按配置跑文件模式
.venv\Scripts\python.exe -m vt devices         # 列出音频设备
```

> `vt.cmd` 也能在 cmd 里跑（`vt.cmd doctor`），但它的输出按 cmd 的代码页（cp936）编码，
> 被 PowerShell 管道接住时可能显示乱码——在 PowerShell 里直接用 `python -m vt ...` 就行。

> 双击 `vt.cmd` 只弹界面，不留黑色控制台窗口。这是靠 `vt/launcher.py` 用
> `CREATE_NO_WINDOW` 拉起 GUI 做到的——**不能**改回 `start .venv\Scripts\pythonw.exe`：
> 那个 `pythonw.exe` 是 uv 的转发器，PE 子系统其实是「控制台」而不是 GUI，
> `start` 它会分配一个可见控制台，黑窗口会一直挂到界面退出。

窗口里能切 ASR/翻译后端、麦克风与输出设备（下拉选，带设备名，也能手填编号）、
端点参数、TTS 音色，改完点「保存配置」，下次打开沿用上次。核心链路仍是 `poc.py`
（界面只是拼命令 + 起子进程 + 收日志），所以 `poc.py` 依然可以单独跑，`run.ps1` 也照旧。

代码怎么分层、谁依赖谁、界面和 `poc.py` 之间有哪些约定，见 [ARCHITECTURE.md](ARCHITECTURE.md)。

- **配置**：`config.toml`（本机文件，不入库；示例见 `config.example.toml`）。优先级：界面上的值 > `config.toml` > 程序默认值。
  界面上改一下（约 0.8s 后）就自动存盘，不用手动点「保存配置」；值没实质变化时不会重写文件。
- **Doctor**：检查依赖、模型文件、设备编号、llama-server、残留 crispasr、端口占用；
  「启动 llama-server」按钮会用 WMI 拉起服务（避开 job object 连带清理，见下文「GPU 翻译方案」）。
- **停止**：界面点停止会写一个停止信号文件，`poc.py` 看到后走正常的清理路径（收掉 crispasr、释放声卡），
  实测运行阶段 0.7s 内干净退出；启动阶段（模型还在加载）要多等它加载完，最长 25s。
  只有在它不响应时才会退回强杀。
- **退出**：关窗口（X）只是收进托盘，链路继续跑；要结束整个程序点界面右上角的
  「退出」按钮（或托盘右键菜单里的「退出」）。它走的是和「停止」一样的干净路径：
  先写停止信号文件让 `poc.py` 自己收尾（收 crispasr、释放声卡），再收掉托盘图标、销毁窗口。
- **托盘**：关窗口不是退出，而是收进系统托盘（实时链路继续跑）。托盘图标右键有
  「打开界面 / 开始·停止 / 退出」，**要真正退出得点界面上的「退出」或托盘菜单里的「退出」**。
  托盘用 `ctypes` 直接调 Win32 实现（`Shell_NotifyIcon` + message-only 窗口），不引第三方依赖。
  > 坑：设了 `NOTIFYICON_VERSION_4` 之后，shell 发来的事件码在 `LOWORD(lParam)`、
  > 图标 ID 在 `HIWORD(lParam)`，右键发的还是 `WM_CONTEXTMENU` 而不是 `WM_RBUTTONUP`。
  > 按 `lparam == WM_LBUTTONUP` 精确比对永远匹配不上 —— 表现就是「点托盘图标没反应」。
  > 见 `vt/tray.py` 的 `_classify()`。
- **图标**：托盘和窗口标题栏用的是仓库里的 `vt/assets/vt.ico`（自己画的圆角蓝底麦克风）。
  改样式的话编辑 `tools/make_icon.py` 再跑一次即可（纯 stdlib 手搓 PNG/ICO，不引 Pillow）。
- **中英对照**（主界面右侧）：每说一句话就多一条，中文一行、英文一行（蓝色）。
  **点英文那行 = 把那句英文复制到系统剪贴板**（走 Win32 `CF_UNICODETEXT`，
  界面关掉内容还在；复制成功右上角会闪一下「已复制」）。
  英文太长会**自动折行**显示，不会被截断；翻译还没出来时那行先显示「翻译中…」，
  翻译失败（空译文）时显示原因并标红。
  列表跨轮次保留：重新点「开始」之后，上一轮的句子还在列表里，也照样能点开复制。
  - 配对不是靠日志文本猜的：`poc.py` 另开一条结构化事件通道
    （`--event-file <path>`，一行一个 JSON），界面按句子的 id 配对。
    抢话补播会让同一句中文出现两次英文，空译文又会少一条英文，
    只看日志文本配一定错位。
  - 事件文件跟人看的日志（stdout / 日志文件）完全分开，机器可读的行不混进日志。
  > 坑：这里用的是 `tk.Text` 而不是 `ttk.Treeview`：Treeview 的行高是全局的，
  > 一句长英文会把每一行都撑高（也没法只给某一行换行），折行显示做不了。
- **窗口大小会记住**：退出时把窗体的大小/位置和左右分隔线的位置写进 `config.toml`
  的 `[ui]` 段，下次启动自动恢复（左侧配置和右侧中英对照会按上次的窗体大小排布）。
  - 位置跑到别的屏幕/分辨率上去了就只保留大小，窗口不会开在看不见的地方。
  - 分隔线的位置要等窗口布局完才能还原，所以是开窗后过一小会儿才生效的。
  - 分隔线拖到最左边（位置 0）也照记（`sash = -1` 才表示"没记过，用默认比例"）。
  - 改了配置想看效果，点「重新加载」或重开工具。
- **日志**（按钮打开独立窗口）：顶部工具栏点「查看日志」弹出日志窗口，
  关掉再点还会把之前的内容补回来（最多留 5000 行）。
  「清空日志」清空窗口内容。日志同时照旧落盘（`run.log_file` / `--log-file`）。
  > 坑：日志框刷过之后是 `disabled` 状态的，直接 `delete` 会抛 `TclError`，
  > 得先 `state="normal"` 再删（见 `vt/gui.py` 的 `clear_log`）。
- **提示音**（可选，默认关）：在「音频 / TTS」里勾上「播英文语音之前放提示音」，
  就能在英文语音出来之前先放一声提示音，中间那段空档（默认 1 秒）自己填。
  素材默认用仓库里的 `vt/assets/alert.wav`，也可以换成别的 wav（会按输出声卡的
  采样率/声道自动重采样）。流程是 **提示音 → 空档 → 英文**，空档时长可设。
  等空档的时候照样能抢话/停止，不会卡住。
  - 提示音是在**第一块英文音频就绪的那一刻**插进去的，所以原来统计的
    ASR/MT/TTS 延时口径不变，只是英文真正出声晚了「提示音 + 空档」这么久。
  - 单独跑 `poc.py` 也可以：`--alert-wav vt/assets/alert.wav --alert-delay 1.0`。

## 快速验证

```powershell
# 0) 环境
uv venv .venv --python 3.12
uv pip install -r requirements.txt

# 1) 只加载模型, 确认三件套都能起来
.venv\Scripts\python.exe poc.py --check

# 2) 文件模式: 不碰麦克风
.venv\Scripts\python.exe poc.py --file models\asr\test_wavs_1.wav --out out.wav

# 3) 实时: 对麦克风说中文, 停顿后听英文
.venv\Scripts\python.exe poc.py

# 3b) 戴耳机时才允许开口打断播报
.venv\Scripts\python.exe poc.py --barge-in --endpoint-silence 1.2

# 3c) 看设备编号(虚拟声卡/虚拟麦克风会出现在这里)
.venv\Scripts\python.exe poc.py --list-devices

# 3d) 用 FireRed 后端(更准, 需先下载 VAD 模型)
Invoke-WebRequest -Uri https://hf-mirror.com/csukuangfj/vad/resolve/main/silero_vad.onnx `
  -OutFile models\vad\silero_vad.onnx
.venv\Scripts\python.exe poc.py --asr-backend firered

# 4) 离线单元测试(不需要 GPU/麦克风/llama-server)
.venv\Scripts\python.exe tools\test_units.py

# 5) 不想记参数就用图形界面(见上面「小工具 vt」)
.venv\Scripts\python.exe -m vt doctor
```

`tools\test_units.py` 覆盖切句边界、转写重试、CSV 延时字段、TTS 告警等逻辑，改完代码先跑它。

`--file` 模式会打印：

```text
[ASR ] '...'   (xx ms)
[MT  ] '...'   (xx ms)
[TTS ] x.xxs audio @ 22050Hz   (chunks N, first xx ms, total xx ms)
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

本 PoC 改成：

```text
麦克风 -> 本地 Silero VAD 切句 -> 每句 POST 一次 /v1/audio/transcriptions -> 整句一次解码
```

整句只解码一次，耗时随长度**线性**增长（约 120ms/秒音频，5s 音频 ≈ 0.9s），没有平方项。
`poc.py` 会自己拉起一个 `crispasr --server` 子进程（模型常驻，不用反复加载），句子的 HTTP 解码放在后台线程，不阻塞麦克风采集。
端口是"先占后放"拿到的，极小概率被别人抢走，此时会自动换一个端口重试（最多 3 次；模型坏了之类的永久错误会直接报错，不浪费时间重试）；server 的日志追加写在 `tools\firered_server.log`。

选项：

- `--firered-mode server`（默认）：上面的方案。
- `--firered-mode stream`：老的 `--stream --stream-json` 子进程路径，留作对照/兜底。
- `--firered-url http://127.0.0.1:8199`：复用已经在跑的 crispasr server（此时 PoC 不会自己拉起，也不会关掉它）。

```powershell
.venv\Scripts\python.exe poc.py --asr-backend firered --file models\asr\test_wavs_1.wav --out out.wav
```

注意：**标准 llama.cpp 不支持 `firered-asr` 架构**（会报 `unknown model architecture`），必须用 CrispASR runtime。本地已准备：

- `tools/crispasr-src/build-cuda/bin/crispasr.exe` —— 本机源码编译的 **CUDA 版**（sm_61 + 通用 x86-64 基线，无 AVX2 要求）
- `tools/crispasr/crispasr-windows-x86_64-cpu-legacy/crispasr.exe` —— 官方 CPU legacy 版（CPU 0.4x 实时，只做兜底）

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

## GPU 翻译方案（GTX 1080 / sm_61）

这台卡是 Pascal（sm_61, 8GB），不要走 vLLM/PyTorch CUDA 翻译栈；用 `llama.cpp` 最稳。

```powershell
# 1) 编译 llama.cpp（为 1080 的 sm_61）
git clone https://github.com/ggml-org/llama.cpp
cmake -S llama.cpp -B llama.cpp/build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=61
cmake --build llama.cpp/build --config Release -j --target llama-server llama-cli

# 2) 下载 GGUF 模型（建议 Qwen 3/2.5 4B Instruct Q4_K_M，8GB 显存够用）
# 放到 models/mt-gguf/<model>.gguf

# 3) 启动本地 OpenAI 兼容服务（-ngl 99 全部 offload 到 GPU）
#    用 8090 直连后端; 8080 是本机的代理端口(多一跳, 还会偶发 502)
.\llama.cpp\build\bin\Release\llama-server.exe `
  -m .\models\mt-gguf\<model>.gguf `
  -ngl 99 -c 1024 --port 8090 --host 127.0.0.1

# 4) 切换 PoC 翻译后端
.venv\Scripts\python.exe poc.py --mt-backend llama --llama-url http://127.0.0.1:8090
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
.venv\Scripts\python.exe poc.py --mt-backend llama --check
```

> **一定要关掉模型的"思考(reasoning)"模式。**
> MiniCPM5 / Qwen3 这类模型默认会先吐一长串思考再给译文，实测 **142~349 token / 5~13s**；
> 关掉后只要 **13 token / 0.5s**，快 10 倍。而且思考期间 GPU 被占满，同卡上的 FireRed
> 解码会被拖到十几秒（实测整条链路第二句要等 24s）。
> PoC 默认发 `chat_template_kwargs: {"enable_thinking": false}`；确实需要思考时加 `--mt-thinking`。

> **更坑的一个：模型会"回答问题"而不是翻译。**
> 走 chat 接口时模型会进入"助手"人格，把中文里的问句/祈使句当成对自己的指令：
>
> | 中文 | 旧 chat prompt 的输出 | 应该是 |
> |---|---|---|
> | 这个翻译很正式能不能稍微口语化一点？ | `Sure, let's make it more casual.` | `This translation is too formal, could you make it a bit more casual?` |
> | 今天天气怎么样？ | `I don't have access to real-time weather information.` | `What's the weather like today?` |
> | 你叫什么名字？ | `I'm a MiniCPM series model...` | `What is your name?` |
>
> 原因：chat template 把用户输入当"消息"，模型就按对话去回。**PoC 默认改走裸 `/completion`**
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
> 或者干脆把中文原样抄回来。这时 PoC 会重试（换一次采样），还不行就用 chat 模式兜一把，
> 最后都不行就报错打日志 —— **不会静默把这句丢掉**（丢了就是"说了半天没反应"）。
> 实测：`真的这里讲的是英语吗` 这种句子的空返回率约 50%，加了重试后 10/10 都能翻出来。
>
> **复读（runaway）会被掐掉**：小模型有时会卡进复读，把同一句话一直输出
> （实测某句中文让 MiniCPM5 吐满 256 token 的 `Just be just be just be...`，播出去就是连着念几十秒）。
> 两道防线：请求带 `repeat_penalty=1.15`（掐掉跑飞），译文回来再检查一遍，
> 发现"同一段反复出现且顶到句尾"就截断（`very very good` 这种正常重复不会被误伤）。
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
| `--llama-url` | `http://127.0.0.1:8090` | llama.cpp 的 OpenAI 兼容地址。**直连后端端口更快**：本机 8080 是代理，多一跳约 50~200ms，还可能偶发 502（PoC 最多请求 3 次，502/503/504 会自动重试），所以默认指向直连的 8090 |
| `--mt-mode completion\|chat` | `completion` | 用裸 `/completion`（不会把中文问句当指令回答）/ OpenAI chat 接口 |
| `--mt-max-tokens` | 256 | 译文最大 token 数，防止模型跑飞把整条链路堵住 |
| `--mt-thinking` | 关 | 打开模型自带的思考模式（慢 10 倍，别在实时链路里开；只对 chat 模式有效） |
| `--llama-timeout` | 30 | 单次请求超时秒数 |

MT 耗时 ≈ **输出 token 数 ÷ 25 token/s**（本机 MiniCPM5-2B Q4_K_M 在 1080 上的速度），
所以译文越长越慢；想更快可以换更小的模型。

## 输出到“虚拟麦克风”（给其它程序当英语输入）

程序不能凭空创建系统麦克风，需要装虚拟音频驱动（例如免费 VB-CABLE）：

1. 安装 VB-CABLE（需管理员，可能重启）。它会提供：
   - `CABLE Input`：**播放端**，本程序往这里写英文音频；
   - `CABLE Output`：**录音端**，其它程序把它选成麦克风。
2. `poc.py --list-devices` 找到 `CABLE Input` 的编号。
3. `.venv\Scripts\python.exe poc.py --out-device <编号>`
4. 其它程序里麦克风选 `CABLE Output`。

注意：`--out-device` 指向虚拟声卡后你自己听不到（除非用 VoiceMeeter 做监听）。输出采样率不是固定的 22050Hz：程序会先按**目标设备的默认采样率**（VoiceMeeter/虚拟声卡通常是 48000Hz）打开输出流，把 TTS 的 22050Hz 音频重采样过去；设备不接受时再依次尝试 48k/44.1k/22.05k(TTS 自身)/24k/16k。

## 实测（本机 GTX 1080 / 2×E5-2680v2，CPU）

文件模式，5.1s 中文音频：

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

链路每一环都会累加到"用户说完话 → 听见英文"的体验里。PoC 把**每句**的分段延时打出来，
并可用 `--latency-csv <path>` 存成 CSV 做事后统计：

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
- **FireRed ASR 不是真流式**：CrispASR 的 `firered-asr` 只能整段解码。`--firered-mode stream` 每步重跑整句（O(n²)），长句很慢；默认的 `server` 模式改成"本地 VAD 切句 + 每句整句解码一次"，耗时随长度线性增长。CPU legacy 版只有 0.4x 实时，务必用编译出来的 CUDA 版。
- **切句由本地 Silero VAD 做**：停顿阈值直接复用 `--endpoint-silence`；阈值太小会把句中停顿切开，翻译质量会掉。
- **TTS 非引擎级流式**：sherpa Piper 每块一次性回调；当前靠标点分块降首音，单短句首音≈总合成时间。
- **opus-mt 质量一般**：口语/术语/长句会飘；GPU 路线（`--mt-backend llama`）质量更好，但记得关思考模式。
- **barge-in 无淡出**：打断时直接 abort，可能有轻微爆音。
- **残留的 crispasr 进程**：每个 server 约占 1.4GB 显存，异常退出可能留下残余，表现为 CUDA OOM / `[WinError 10054]`。`run.ps1` 启动时会打印残留 PID，清理用 `.\tools\kill_crispasr.ps1`（手动确认，不自动杀）。

## 版本坑

- `sherpa-onnx 2.0.x` 对这个 Piper 模型会报 `phoneme_codepoints is empty...`，当前锁 `1.13.8`。
- Windows 自带 `tar` 解压 bz2 可能失败，TTS 模型用 `huggingface_hub.snapshot_download` 下载。