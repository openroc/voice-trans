# 改动记录

按时间倒着记。每次改动都配了单测，条目里写了「单测从 N 项加到 M 项」。

## 2026-12-31：sherpa 后端接上标点恢复（P0 的子句切分终于能用上）

- 背景：sherpa 的中文 paraformer **不带标点**（词表里只有 `'` 和 `.`），出来的中文
  是一长串没有标点的字 → P0 的「按标点边界切子句」在 sherpa 后端上只能硬切，
  译文质量也明显比 firered（有标点）差一截。
- 模型：sherpa-onnx 官方的 ct-transformer 标点模型（中英双语），
  `sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8`（压缩包 61.7 MB，
  解出来 model.int8.onnx 72 MB + tokens.json）。fp32 版 266 MB，没必要下。
- 实测（27s 中文录音，sherpa 出 98 字一句）：
  - 标点恢复后：「实时语音翻译工具的基本流程是这样的。首先采集麦克风音频，然后送入
    语音识别模型，得到中文文本，……整个过程在本机完成，不需要联网。」
  - 耗时：**+60ms / 一句**（本机 CPU；短句 6~18ms，98 字的长句 72ms）
  - 子句切分：无标点时按 60 字硬切成 **2 段**（一段尾巴被砍掉）；有标点后按标点
    切成 **3 段**（每段都是完整语义）
  - MT 译文：无标点时是一长串 run-on（"The basic process of real-time voice
    translation is to first take microphone audio and then send it to…"）；
    有标点后明显更好（"The basic process for real-time voice translation is this.
    First, you take microphone audio, then you send it to a voice recognition model…"）
- 改动：
  - `pipeline.PunctuationRestorer`（包 sherpa 的 `OfflinePunctuation`，本机这个版本
    的方法名是 `add_punctuation`，不是 `punctuate`）+ `pipeline.restore_punctuation()`
    （模型出错/返回空 → 用原文，**不能因为标点失败把整句话丢掉**）
  - sherpa 后端的 `take_final()` / `finish()` 在返回文本前补标点；firered 不受影响
    （它自己就带标点）
  - 新增命令行 `--no-punctuation` 和配置 `[asr] punctuation`（默认 true）。
    **没下标点模型也能跑**：启动时提示一行就跳过，`vt/doctor.py` 里是 WARN 不是 ERROR
  - `model_paths.find_punct_model()`：按 `models/punct/*/model*.onnx` 找（int8 优先）
  - `tools/fetch_models.ps1` 加了标点模型下载（tar.bz2 交给 python 解，Windows 自带
    tar 的 bzip2 路径不稳，会报 "Invalid argument"）
- 注意：这个标点模型是**中英双语**的，喂英文时会在小数点两侧加空格
  （"3 . 14"）。我们只对 ASR 的中文输出用标点，英文是 MT 出来的，不受影响。
- 单测从 395 项加到 **407 项**（新增 12 项：标点恢复的四种情况/模型查找规则/
  配置透传），全部通过。

## 2026-12-31：抢话判定改用本地 Silero VAD（可退回旧的 RMS 阈值）

- 来源：SpeakHub 用本地 Silero VAD 的「有人说话」事件触发抢话，我们原来只看
  麦克风块的 **RMS 能量** —— 能量不等于语音，键盘声/关门声/纯音都能过阈值。
- 实测（同一段音频同时跑两种判定，新增 `tools/vad_probe.py`）：
  - 静音：两者都不判有人声 ✓
  - 440Hz 纯音：**RMS 20/20 块全误判**，Silero **0/20**
  - 白噪声(σ=0.05)：**RMS 20/20 误判**，Silero **0/20**
  - 键盘声(短促咔哒)：**RMS 12/20 误判**，Silero **0/20**
  - 真语音（27s 中文录音）：RMS 208/272 块（首次 100ms），Silero 203/272 块
    （首次 400ms）
  - 英文 TTS 合成当参考：Silero 40/43 块，首次 300ms
  - 代价：每 100ms 块约 **1.5ms CPU**（约单核的 1.5%），而且**只在开抢话时才跑**
- 选的是 sherpa 的**有状态** `VoiceActivityDetector`，不是逐窗 `is_speech`：逐窗那个
  版本在词与词的停顿处会判 False（真语音只有 76% 的窗为 True），连续计数会被清零；
  有状态那个内部带 min_speech(0.2s)/min_silence(0.5s) 迟滞，停顿不会清零
  （实测语音→静音→语音：语音段判 True，插 200ms 静音仍 True，再一段静音才 False）。
- 改动：
  - 新增 `pipeline.VoiceActivity`（`backend="silero"` / `"rms"`）：Silero 用
    `models/vad/silero_vad.onnx`（**和 firered 后端切句是同一个模型**，不用再下一份）；
    RMS 沿用旧规则（超阈值 + 连续 3 块 = 300ms）。
  - 新增命令行 `--vad-backend`（默认 `silero`）和配置 `[audio] vad_backend`；
    `vt/config.py` 的 `DEFAULTS`/`build_args`/`args_to_cli` 三处已同步，
    `config.example.toml` 已加示例。**Silero 模型不在时自动退回 RMS 并打印提示**
    （不会静默换模型）。界面设置页暂时没加这一项的输入框（按约定只改配置层）。
  - 抢话时不再每块都 `jobs.bump()`：说话持续时会反复作废 generation，把排队要播的
    句子反复作废；现在**同一轮播放只打断一次**（`barge_reported` 当闸）。
  - VAD 一直喂音频（不管当前在不在播）：状态断了，下次判定要重新计时。
    VAD 那条流用**独立的一份重采样状态**，和喂 ASR 的那条流各走各的。
- 注意（不是新问题，但换 Silero 后更明显）：外放喇叭时播报声会经麦克风回灌，
  Silero 反而更容易认成人声（它本来就是语音）—— 两种判定都会自打断。
  要抢话就戴耳机或走虚拟声卡（本机就是 CABLE 虚拟声卡，没这个问题）。
- 单测从 386 项加到 **395 项**（新增 9 项：RMS 要连续 3 块、回落后计数清零、
  `reset()` 后从头数、没有 VAD 时 `is_speech` 恒 False、Silero 模型缺失时报错、
  抢话判定方式从配置透传到命令行），全部通过。

## 2026-12-31：Kokoro TTS 实测（不换默认音色）+ TTS 模型类型自动识别

- 来源：看了外部项目 SpeakHub（Electron 做的英语口语练习工具，MIT），它的 TTS 用
  sherpa-onnx 的 **Kokoro**（int8 multi-lang v1.1），我们用 vits-piper（Ryan/Lessac）。
  本机 `sherpa_onnx` 1.13.8 已经带 `OfflineTtsKokoroModelConfig`，模型也是同一份
  官方 release，所以「换个模型目录就能用」，值得实测一下要不要换。
- 实测结论：**本机不换**。下载 `kokoro-int8-multi-lang-v1_1`（tar.bz2 147MB，
  解开后 model.int8.onnx 114MB + voices.bin 54MB + 中英词典 + espeak 数据），
  同一批 6 句英文（22.1s 音频）对比：
  - Kokoro：合成 58.7s，**整体 RTF 2.65**（4 线程 2.54 / 8 线程 2.09 / 16 线程 2.04，
    加线程几乎没用）
  - vits-piper Ryan-medium：合成 2.11s，**RTF 0.10**（Lessac-medium 0.10）
  - 也就是 Kokoro 在本机**慢 22~26 倍**。原因是本机 CPU 是 Xeon E5-2680 v2
    （Ivy Bridge，2013）**没有 AVX2/VNNI**，而装的 `sherpa_onnx` 轮子是 CPU-only
    （无 CUDA）。实时链路里一句 4 秒的英文要合成 10 秒，不能用。
  - **主观音质没有验证**（我听不了）：只验了客观指标（采样率 24kHz、时长、
    RMS/峰值都正常）。试听文件在 `models/tts/_probe/`（Kokoro 与 Piper 各 6 句），
    用户自己听。另有 phonemize 告警（`Unknown token` / `Skip unknown phonemes`），
    个别音素的音标不在词表里，念法可能受影响。
  - Kokoro v1.1-zh 的**音色顺序**取自 sherpa-onnx 官方
    `scripts/kokoro/v1.1-zh/generate_voices_bin.py`：**只有 3 个英文音色**
    （0=af_maple、1=af_sol、2=bf_vale），其余 100 个是中文音色（zf_*/zm_*）。
    推理链路上是全英文，所以实际可用的就是这 3 个。
- 顺带做的（让「换个模型目录」这条路不至于直接崩）：
  - `model_paths.py` 新增 `tts_model_kind(model_dir)`（目录里有 `voices.bin` 就是
    Kokoro，否则 vits）和 `kokoro_voice_count(model_dir)`（按 voices.bin 大小算，
    一个音色 510×1×256 个 float32）。
  - `pipeline.py: Tts` 按类型选配置：Kokoro 走 `OfflineTtsKokoroModelConfig`
    （词典转音 + `phone-zh/date-zh/number-zh.fst` 规则），vits 走原来的
    `OfflineTtsVitsModelConfig`。**以前把 `model_dir` 指向 Kokoro 目录会崩**
    （sherpa 拿 vits 配置去读 Kokoro 模型，报错看不懂）。
  - 新增音色号：配置 `[tts] voice_id`（默认 0）+ 命令行 `--tts-voice`。
    Piper 只有一个音色（0）；Kokoro 可以选 0/1/2 那三个英文音色。
    `vt/config.py` 的 `DEFAULTS`/`build_args`/`args_to_cli` 三处已同步，
    `config.example.toml` 已加示例。界面设置页**暂时没加这一项的输入框**
    （按约定只改配置层），在 `config.toml` 里手改即可，界面保存时不会弄丢。
  - 新增 `tools/tts_probe.py`（独立探针，只验证不改主链路）：逐个音色模型合成同一批
    句子，打印加载耗时/每句耗时/RTF，wav 写到 `models/tts/_probe/`；`--sid` 换音色；
    `--list-voices` 只列音色数。音色模型的加载走主链路那个 `Tts` 类，不在探针里
    再抄一遍配置。
- 单测从 380 项加到 **386 项**（新增 6 项：voices.bin 判成 Kokoro / 音色数按文件大小
  算 / 没有 voices.bin 判成 vits / 非 Kokoro 目录音色数 0 / 目录不存在时按 vits 处理 /
  音色号从配置透传到命令行），全部通过。

## 2026-12-30：长句按子句边界切小句 + 强制切句的半截尾巴接下一句

- 来源：上一条调研 Luna-Translator 借来的第一点（它的 `segment_cap.go`：一段话
  开太久就在最近的子句边界强制提交）。针对的问题是：连续说一大段时，ASR 攒出
  很长一句话，MT（逐句模型）翻得慢、llama 后端还可能被 `max_tokens` 截断，
  第一句译文和第一声英文都要等很久。
- 切法（`pipeline.py: split_clauses(text, max_chars)`，纯函数，优先级从高到低）：
  ① 句末标点切句（`。！？!?…；;.`；`.` 后面紧跟数字是小数点 `3.14`，不断）；
  ② 几句话攒成一组、不超过 `max_chars`（不超限就不动，普通句子完全不受影响）；
  ③ 一组还太长，先按子句标点（`，,、：:～~`）切，没有才按字数硬切（优先在空格处断，
  不把英文单词切开）。
  保证**不丢字不重字**：各片段去掉空白后按顺序拼起来 == 原文去掉空白。
  `max_chars <= 0` 表示不切。
- 实时链路（`run_live`）：一句 ASR 结果拆成几个子句，每个子句一个独立任务、一个
  编号 `id`，各自翻译/合成，界面按 `id` 配对中文英文的逻辑**不用改**（各自有各自
  的中英事件）。只有第一小句算端到端延迟；拆出来的后面几小句不是语音刚停就出的，
  `t_speech_end` / `speech_s` 置空（CSV 写空）、不重复标「强制切句」。
- 文件模式（`run_file`）：逐子句翻译再拼成整段英文后合成，落盘仍是一句音频。
- 强制切句的尾巴（`ClauseSegmenter`，等价 Luna 的「尾部裁剪」）：
  - Luna 那边 provider 是流式吐字、之后会把整句再交一次，所以它能「把已提交的前缀
    裁掉只留尾巴」。我们这边的 ASR 是**整句给出、没有第二次交付**，没法照抄。
  - 等价做法：遇到**强制切句**（`forced=True`，按时间硬切）时，在**最后一个子句
    边界（逗号/顿号/冒号/句号都算）**处切开：前面的完整子句**立刻发出去**（不陪尾巴
    等），最后那个边界之后剩下的半截留作「尾巴」，接到下一句开头一起翻（直接拼接、
    不补空格，免得把硬切处的词接错）。尾巴 30 秒还没等来下一句就当过期，单独发出去，
    不硬拼到新话题上。
  - **关键细节（实测踩出来的坑）**：firered 就算被按时间硬切在半截，也常在末尾
    自己补一个句号/问号（实测输出过 `...然后送入语音.`、`...最后由.`、
    `...整个过程在本？`）。所以判断切点时要**先把末尾的句末标点摘掉**再往回找
    子句边界，同时尾巴本身也去掉这个假句末标点再存起来。最初写成「末尾不是句末
    标点才留尾巴」，结果实测一次尾巴都没留住。
  - 两种**不留尾巴**的情况：不是强制切句（正常停口收的句，整句直接发）；或整段
    一个标点都没有（找不到子句边界，留了尾巴等于把整句一直憋着不说 —— sherpa
    中文就走这条，原样发出）。
- 顺带把 `--max-utt-secs` 接给了 sherpa 后端：以前只有 firered 用得上，现在会传给
  sherpa 端点规则 `rule3_min_utterance_length`（一句话超过该秒数即判端点收句），
  不配时仍是原来的 300 秒。注意 sherpa 的 rule3 走的是端点、`forced` 标记为 False，
  不会触发上面的尾巴续接（它收的是「一句」，不是硬切半截）。
- 适用边界与本机实测（都跑过真 ASR，不只看单测）：
  - **sherpa 后端的中文输出没有标点**（`models/asr/tokens.txt` 词表里只有 `'` 和 `.`
    两个标点 token）。本机实测 27s 连续中文，sherpa 出 5 句全是无标点文本，子句切分
    只能在超 `max_chars` 时硬切、尾巴续接也不生效（没标点就不留尾巴）。要让 sherpa
    也能按标点切，得给它另挂标点模型（如 sherpa-onnx 的 PunctuationModel，约 280MB），
    本次没做。
  - **firered 后端带标点**（当前 `config.toml` 用的就是它），这条改动主要为它做的：
    - 27s 连续中文不设时长上限：firered 一整句 105 字 → 按逗号边界切成 3 段
      （45 / 44 / 16 字），拼回内容不丢字。llama MT（当时 8090 上的服务，`-np 4`）
      实测：整句翻 1 次共 3.66s，切 3 段翻 3 次共 3.33s（多个 llama slot 并行，
      总耗时反而略短，第一段译文也出得更早）。代价：子句各自成句，衔接处的
      连词/大小写不如整句翻连贯（比如第二段以 `Next,` 开头）。
    - 同一段音频 `--max-utt-secs 8` 强制切句：firered 切出 4 段，末尾分别被补了
      `。` / `。` / `？`。尾巴续接按上面的规则工作：第 1 段立刻发
      `实时语音翻译工具的基本流程是这样的，首先采集麦克风音频，`、留尾巴
      `然后送入语音`；第 2 段来时拼成 `然后送入语音识别模型得到中文文本…`
      （**「语音」和「识别」接回了原词**）；后面 `最后由`+`语音合成`、
      `整个过程在本`+`完成` 也都接回去了。
    - 这 4 段用 opus-mt 实测「整句翻 vs 切子句翻」：耗时几乎一样（4 次共 1.89s
      vs 1.96s），但质量差别明显 —— 整句翻把硬切出来的半截话翻得很碎（出现
      `and then sending voice.`、`finally by the following.`、
      `Complete, no need for networking.` 这种断句/丢主语），切子句（带尾巴
      续接）翻出的是 `...voice recognition model...`、`The entire process is
      completed...` 这样的完整句。
  - 新增 `tools/clause_probe.py`（独立探针，只验证不改主链路）：不带参数跑内置文本
    样例（四种切法 + 尾巴续接模拟，不需要模型）；`--wav a.wav` 用配置的 ASR 后端真跑；
    加 `--max-utt-secs 8` 演示强制切句尾巴续接；加 `--translate`（可配 `--mt-backend
    opus`）对比「整句翻 / 切子句翻」的结果和耗时。
- 配置：`[asr] max_clause_chars`（默认 **60**，`0` = 不切）和命令行
  `--max-clause-chars`；`vt/config.py` 的 `DEFAULTS` / `build_args` / `args_to_cli`
  三处已同步，`config.example.toml` 已加示例。
  界面设置页**暂时没加这一项的输入框**（本次按约定只改了配置层）：在 `config.toml`
  里手改即可，界面保存配置时不会把它弄丢（`collect()` 是在整份配置深拷贝上改键），
  只是设置页上看不到它。
- 单测从 355 项加到 **380 项**（新增 25 项：子句切分（句末/子句标点攒组/硬切/
  英文单词不断/半角句号与小数点）、尾巴续接（边界切开、ASR 假句末标点、正好停在
  标点上、TTL 过期、无标点不留）、配置默认值一致与 CLI 透传、`make_asr` 传
  `max_utt_secs`），全部通过。

## 2026-12-30：LLaDA3.0-Live / Luna-Translator 调研结论（都不接入）

承接上一条 TinyASR 的调研，又看了两个外部项目。结论都是**不接进主链路**，
但 Luna 的设计思路值得借（子句边界强制切句已在下一条实现）。本次只记结论，
没动代码，单测仍是 355 项。（子句切句见同日另一条，排在它上面。）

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
