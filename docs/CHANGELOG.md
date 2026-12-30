# 改动记录

按时间倒着记。每次改动都配了单测，条目里写了「单测从 N 项加到 M 项」。

## 2026-12-30：LLaDA3.0-Live / Luna-Translator 调研结论（都不接入）

承接上一条 TinyASR 的调研，又看了两个外部项目。结论都是**不接进主链路**，
但 Luna 的设计思路值得借（子句边界强制切句已在下一条实现）。本次只记结论，
没动代码，单测仍是 355 项。

- **LLaDA3.0-Live**（`inclusionAI/LLaDA3.0-Live`，Apache-2.0，论文 arXiv 2612.44721）：
  端到端全双工语音模型，边听边说边生成语音，不是「ASR+MT+TTS」拼的。
  - 结构：Thinker（7.9B MoE，激活约 1.3B，bf16）+ Talker（28 层，输出 16 码本
    离散语音 token，24kHz / 12.5fps）+ 16 码本 VQ codec。权重 Thinker 17.08GB +
    Talker 4.97GB，HF 上没有量化版。输入按 400ms 一块切成 5 个 embedding，
    走固定对话模板（`chatml_duplex_imend_400ms5_strict_v2`）。
  - 官方指标看着很好：轮次延迟 0.73s、打断响应 0.60s、打断后恢复 0.99s、
    Talker 首帧约 10ms，H20-3e 上 8 并发最差 RTF 0.577。
  - 不接的原因（本机约束，不是模型不好）：
    ① 显存：光权重就约 22GB，本机 GTX 1080 只有 8GB，差太远；
    ② 精度：bf16 训练/bf16 推理，GTX 1080 是 Pascal（sm_61），硬件不支持 bf16；
    ③ 运行时只支持 Linux（依赖 Linux 专有组件/后端），本机是 Windows；
    ④ 依赖和现有 Python 栈冲突，得另起一套环境；
    ⑤ 它是**对话/agent 模型**，本职是「听懂并回答」，不是「只翻译不回答」——
       拿来做翻译有答非所问的风险，提示词也未必压得住。
- **Luna-Translator**（`VUILabsAI/Luna-Translator`，Apache-2.0 带 NOTICE，
  约 8.6k star，v0.3.4）：云 API 同传工具，Go 写的 relay + React Web 前端 +
  Swift/Kotlin 客户端，**零 Python**。
  - 不引入代码的原因：provider 只有 `aliyun` / `gemini` / `lunapublic` /
    `openai` / `qwenasr`（全是云端，**没有 local**）；本地链路只有 issue
    （#46 未实现、#144 只是 RFC 讨论）；Windows 桌面客户端也只是 open issue（#56）。
    它的 Go 栈、事件模型跟我们的 Python 单进程链路不匹配。
  - 可借鉴的三点（按价值排序）：
    ① **子句边界强制切句 + 尾部裁剪**：一段开太久（`MAX_SEGMENT_SECONDS` 默认 45s，
       最小 10s，0 关闭）就在最近的子句边界强制提交；等 provider 真把整句 finalize
       交回来时，把已提交的前缀裁掉，只留没提交的尾巴接着翻（`segment_cap.go`）。
       → 已按我们的架构等价实现，见下一条。
    ② **字幕前缀提交防抖**：连续 N 次识别结果前缀一致才把这段前缀定稿
       （`caption_stabilizer.go`，ConfirmCount 默认 2）。我们 ASR 是整句出结果、
       不流式改字，暂用不上，留作以后上流式 partial 时的参考。
    ③ **统一评测协议与公开基准**：FLEURS 15 方向 xCOMET 0.8699 / MetricX-24 2.75 /
       LAAL 1.61s；RealSI 中→英 MetricX-24 2.94 / LAAL 2.07s；ACL 术语测试
       带 glossary 92.8%、不带 85.9%。以后做翻译质量/延迟基线时可以照这套口径。
  - 顺带一个有用信息：它文档 `docs/local-offline-stacks.md` 里的离线 Track A 跟
    我们现在的栈基本一致，并且把 **Kokoro-82M** 列为首选 TTS、Piper 作兜底——
    Kokoro 可以记一笔，以后想换更好听的英文声音时优先看它。

## 2026-12-29：启动时状态灯先黄后绿

- 点「开始」时状态灯立刻变绿显示"运行中"，但模型/ASR/TTS 加载要二十几秒，
  这二十几秒里界面看着像已经好了，其实还没开始收音。
- 改成三态：黄灯「准备中 …」（`warn` 色）→ 子进程打印 `[mic]`（= 加载完了）
  换绿灯「运行中」（`ok` 色）→ 停完回灰灯「空闲」。
- 启动中进程直接退出（参数错、模型缺失等）不再显示"空闲"，改成红灯「启动失败」，
  免得看着像没事一样。用户主动点「停止」的仍算正常结束（`stop()` 里先把
  `_starting` 清掉，退出时就不会误报成失败）。
- 判定还是靠已有的跨进程约定：`[mic]` = 初始化完了（`vt/session.py: READY_PREFIX`），
  没改 `pipeline.py`。
- 单测从 347 项加到 **355 项**（新增 8 项）。

## 2026-12-28：TinyASR 可行性验证（只加探针，没接主链路）

- 起因：看能不能用 [TinyASR](https://huggingface.co/TelegramMessenger/TinyASR)
  换掉现在的 ASR。结论是**技术上可行，但暂时不接进主链路**，原因见下。
- TinyASR 不是 ONNX/GGUF：权重是自定义 `.tzf`（INT4，Zapformer/TDT），
  运行时是 Rust 库 `tinyasr`（C API）。sherpa-onnx 和 CrispASR 都读不了，
  只能自己编译一个 DLL（上游 `Cargo.toml` 只有 `rlib/staticlib`，
  `ctypes` 只能加载 DLL，得自己加 `cdylib`）。
- 新增 `tools/build_tinyasr.ps1`（编译 DLL）和 `tools/tinyasr_probe.py`
  （本机探针：下模型、识别 wav/麦克风，打文本/收句延时/RTF）。
  `tools/tinyasr-src/` 和 `models/tinyasr/` 不入库。
- 本机实测（2×E5-2680v2，AVX 路径，无 AVX2/VNNI）：
  - 识别质量比现在的 sherpa paraformer 好一档：13s 真实录音上
    CER 0.000（sherpa 0.062），且自带标点（sherpa 输出没标点）；
  - 收句延迟 1.2~1.6s，和 sherpa（1.33s）一个量级；
  - 整句解码很快：3s 句子约 260ms（RTF≈0.07），比 firered server 快；
  - 自带端点判定很「黏」：27s 连读段落只切成 1 句，句子边界要靠外部 VAD 切
    （就像 firered 后端那样），`--endpoint-silence` 这类参数在它那儿没有对应物。
- 没接进主链路的理由：① 库和模型都是 GPL-3.0-or-later，本项目是 MIT，
  分发会传染；② 只能中文，英文夹说会垮（现在的 paraformer 是中英双语）；
  ③ 多一套 Rust 工具链 + DLL 依赖，收益（更准一点、带标点）不足以换掉现有两条路线。
- 本次没动 `pipeline.py` 和任何主链路代码，单测仍是 347 项。

## 2026-12-27：窗口标题栏也跟着主题变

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

## 2026-12-27：界面主题（浅色 / 深色）

- 工具栏加了「主题」下拉：浅色 / 深色 / 跟随系统，选完立刻生效并存进
  `config.toml` 的 `[ui] theme`。
- 新增 `vt/theme.py`：两套配色（亮色沿用 Windows 原生 `vista` 外观，一行不改；
  暗色是 GitHub Dark 那套），切换逻辑、下拉列表配色都在这里。
- 暗色下把几个容易漏的地方也补上了：ttk 下拉列表（是经典 Tk listbox，
  `option_add` 管不着，得单独找出来改）、滚动条的 disabled 状态（没内容时
  会退回 clam 默认色，留一条灰杠）、日志窗口和中英对照的标签配色。
- 单测从 307 项加到 **337 项**（新增 30 项）。

## 2026-12-27：问题清单清扫（31 个提交）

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
