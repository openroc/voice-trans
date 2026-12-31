# 开发须知

改代码之前先扫一眼 [ARCHITECTURE.md](ARCHITECTURE.md)（分层、跨进程契约、几个必踩的坑），
这份文档讲的是「怎么在这个仓库里干活」。

## 1. 开发环境

```powershell
uv venv .venv --python 3.12
uv pip install -r requirements.txt
```

`requirements.txt` 里带 `huggingface_hub`（`fetch_models.ps1` 下 TTS 音色要用，别删）。

模型和运行时文件不在库里，要自己下（见 README「环境准备」）：

```powershell
.\tools\fetch_models.ps1          # CPU 路线
.\tools\fetch_models.ps1 -Gpu     # 连 GPU 路线一起下
```

## 2. 单测

```powershell
.venv\Scripts\python.exe tools\test_units.py
```

- 离线跑，不需要 GPU / 麦克风 / llama-server。
- 覆盖：切句边界、转写重试、CSV 延时字段、TTS 告警、界面逻辑、配置默认值一致性等。
- **改完代码先跑它**。配置默认值在 `vt/config.py` 和 `pipeline.py` 里各写一份，
  `test_config_defaults_match_poc` 盯着两边一致，漏改那条会红。
- 界面相关的用例会真的建 Tk 窗口，输出里那几行 `invalid command name "…_tray_poll"`
  是窗口销毁后残留的 `after` 回调在报错，不影响结果。

## 3. tools/ 脚本速查

| 脚本 | 干嘛的 |
|---|---|
| `fetch_models.ps1` | 按 README「环境准备」把模型/运行时下齐；`-Gpu` 连 GPU 路线一起下，`-Force` 重下重解压 |
| `test_units.py` | 离线单元测试 |
| `bench_asr_latency.py` | 只测 ASR 收句延迟（按音频时间轴灌音，不按 `sleep`） |
| `bench_live.py` | 整条实时链路（假麦克风灌 wav，打印 ASR/MT/TTS 日志） |
| `bench_stages.py` | 跑分脚本：每个环节的平均/中位/最大延时 |
| `check_mt_behavior.py` | 翻译行为回归（模型会不会"回答问题"而不是翻译） |
| `make_icon.py` | 生成 `vt/assets/vt.ico`（纯 stdlib 手搓 PNG/ICO，不引 Pillow） |
| `build_cuda.bat` | 编译 CrispASR 的 CUDA 版（路径是写死的，换目录要改） |
| `kill_crispasr.ps1` | 清理残留的 crispasr 进程（每个约占 1.4GB 显存） |
| `build_tinyasr.ps1` | 编译 tinyasr 的 Windows DLL（Rust，实验用，见下） |
| `tinyasr_probe.py` | tinyasr 本机探针：下模型 + 识别 wav/麦克风，打文本、收句延时、RTF |
| `clause_probe.py` | 子句切句探针：文本/wav 跑 `split_clauses`/`ClauseSegmenter`，看切分、强制切句尾巴续接和整句翻/切子句翻对比（纯验证，不接主链路） |
| `tts_probe.py` | TTS 音色探针：同一批英文句子在各个音色模型（vits-piper / Kokoro）上合成，比加载耗时/RTF，并把 wav 写到 `models/tts/_probe/` 自己听 |
| `vad_probe.py` | 抢话判定探针：同一段音频同时跑 Silero VAD 和 RMS 能量阈值，看谁被键盘声/纯音骗到、谁先认出"有人说话"（内置合成样例 / `--wav` / `--mic`） |
| `punct_probe.py` | 标点恢复探针：sherpa 的原始输出 vs 补标点后的输出，看子句切分和译文有什么变化（`--wav` / `--mt`） |

`tools/crispasr/`（预编译二进制）和 `tools/crispasr-src/`（源码，1.1GB）是独立仓库，
**不入库**。

### tinyasr 探针（实验，没接进主链路）

TinyASR 是自定义 `.tzf` 权重 + Rust 运行时，sherpa-onnx 读不了，所以另起一套：

```powershell
.\tools\build_tinyasr.ps1                                  # 需要 rustc>=1.85 + VS Build Tools
.venv\Scripts\python.exe tools\tinyasr_probe.py --download  # 下模型到 models/tinyasr/
.venv\Scripts\python.exe tools\tinyasr_probe.py --wav <wav>  # 识别
.venv\Scripts\python.exe tools\tinyasr_probe.py --mic        # 麦克风
```

`tools/tinyasr-src/`（上游源码 + 编译产物）**不入库**。上游库和模型都是 GPL-3.0，
别把它编进要分发的程序里。

## 4. 版本钉死

- `sherpa-onnx` 锁 **1.13.8**：`2.0.x` 对这个 Piper 模型会报
  `phoneme_codepoints is empty...`。
- Windows 自带的 `tar` 解压 bz2 可能失败，TTS 模型用
  `huggingface_hub.snapshot_download` 下载（`fetch_models.ps1` 就是这么干的）。

## 5. 改代码前要看的

- 分层和依赖方向 → [ARCHITECTURE.md 第 1、2 节](ARCHITECTURE.md)
- 界面和 `pipeline.py` 靠什么通信 → [ARCHITECTURE.md 第 3 节](ARCHITECTURE.md)
- 界面层能碰什么、不能碰什么 → [ARCHITECTURE.md 第 5 节](ARCHITECTURE.md)
- 托盘事件码 / `tk.Text` 折行 / 日志框 `disabled` 等实现上的坑 →
  [ARCHITECTURE.md 第 6 节](ARCHITECTURE.md)

## 6. 文档分工

| 文件 | 管什么 |
|---|---|
| [README.md](../README.md) | 软件功能、怎么用、调参、实测数据、已知限制 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 分层、依赖、跨进程契约、配置默认值、改代码时的坑 |
| [CHANGELOG.md](CHANGELOG.md) | 改动记录（什么时候改了什么） |
| 本文件 | 开发环境、单测、脚本、版本钉死 |
