# 架构与依赖关系

这份文档说明仓库里的代码怎么分层、谁依赖谁，以及跨进程的那些约定改的时候要注意什么。
给「自己一个人用的工具」写的，所以只记真正影响改动的部分。

软件怎么用见 [README.md](../README.md)；怎么在这个仓库里干活见
[DEVELOPMENT.md](DEVELOPMENT.md)；改了什么见 [CHANGELOG.md](CHANGELOG.md)。

## 1. 分层

依赖**只能往下**，同层之间不互相依赖。

```
L4 入口层     vt/__main__.py      命令行入口(gui/doctor/run/file/devices/cli-args)
               vt/launcher.py      无控制台窗口拉起 GUI
               vt-gui.cmd          双击开 GUI 的壳(cmd 脚本, 纯 ASCII)
               vt-cli.ps1          命令行前台入口(PowerShell)

L3 视图层     vt/gui.py           Tk 控件 + 事件绑定。只管"显示"和"收集输入"

L2 会话层     vt/session.py       子进程生命周期: 起 pipeline.py / 收输出 / 干净地停
               vt/events.py        读事件文件(JSONL -> dict), 增量读
               vt/pairs.py         中英对照的数据模型(按句子 id 配对)
               vt/logbuf.py        日志历史缓冲(上限 5000 行)

L1 服务层     vt/config.py        配置读写 + 和 pipeline.py 参数的互转
               vt/doctor.py        预检(依赖/模型/设备/llama/残留进程)
               vt/llamactl.py      llama-server 进程管理
               vt/clipboard.py     剪贴板(Win32 CF_UNICODETEXT)
               vt/tray.py          系统托盘

L0 共享内核   model_paths.py      模型/运行时文件的路径规则(纯 stdlib)
               pipeline.py         核心链路(ASR/MT/TTS), 能独立跑
```

`model_paths.py` 放在仓库根、`vt/` 包的外面，是为了 `pipeline.py` 和 `vt/` 两边都能用
而不互相依赖：`pipeline.py` 依然可以 `python pipeline.py` 直接跑。

## 2. 依赖图

```text
                 model_paths.py (L0, 纯 stdlib)
                   ^              ^
                   |              |
              pipeline.py      vt/doctor.py
            (核心链路)         (预检)
                   ^
                   | 仅 run/file/devices 子命令需要
              vt/__main__.py

   vt/gui.py (L3 视图)
     |-- vt/session.py (L2)  --> vt/config.py (L1), vt/events.py (L2)
     |-- vt/pairs.py   (L2)
     |-- vt/logbuf.py  (L2)
     |-- vt/config.py  (L1)
     |-- vt/doctor.py  (L1)
     |-- vt/clipboard.py (L1)
     `-- vt/tray.py    (L1)
```

规则：

- L3 可以用 L2/L1，L2 可以用 L1，L1 之间尽量不互相依赖（L1 之间唯一的横向依赖是
  `doctor` -> `llamactl`，因为预检 llama-server 端口时要用同一套地址解析）。
- L2 里三个模块（session / events / pairs / logbuf）都不 import tkinter，
  所以能不建窗口就单测。
- `pipeline.py` 不 import `vt/` 任何东西；`vt/` 只有 `__main__.py` 的 run/file/devices
  子命令会 import `pipeline`（在进程内直接跑链路）。
- 两个入口脚本的分工：`vt-gui.cmd` 只管拉 GUI（双击用），`vt-cli.ps1` 只管命令行前台。
  参数只有一处来源 —— `config.toml`；脚本不再自己抄一份默认值。

## 3. 跨进程契约

界面和 `pipeline.py` 是两个进程，靠三样东西通信。**改任何一边，另一边都要跟着改。**

| 契约 | 位置 | 说明 |
| --- | --- | --- |
| 命令行参数 | `vt/config.py: build_args / args_to_cli` | 界面拼出 `pipeline.py` 的参数 |
| 命令行参数(脚本) | `vt/__main__.py: cli-args` | `vt-cli.ps1` 先问 vt 要配置对应的参数(JSON 数组), 再把命令行上临时给的接在后面, 最后起 `pipeline.py` |
| 事件文件 | `pipeline.py: open_event_file / emit_event` + `vt/events.py` | `--event-file` 写 JSONL(一行一个 JSON)，界面按 `id` 把中英配对 |
| 日志文本 | `pipeline.py` 打印 + `vt/gui.py: _pump` | `[mic]` = 初始化完了；关键字 `error/warn` 决定日志着色 |

事件文件为什么必须独立于日志（stdout）：抢话补播会让同一句中文出现两次英文，
空译文又会少一条英文，靠日志行做 FIFO 配对一定会错位。所以核心链路给每句一个
`id`，界面按 `id` 配。

长句按子句切开（`pipeline.py: split_clauses` / `ClauseSegmenter`，`--max-clause-chars`）
也是走这条契约：一个 ASR 结果拆成几个子句就各发各的 `zh`/`en`、各占一个 `id`，
所以界面的配对逻辑不用改。注意**发出来的 `zh` 事件数和 ASR 结果数不一定相等**
（一句 ASR 可能拆成几条，强制切句时也可能先只发前半截、尾巴并到下一句），界面
只按 `id` 配对即可，别假设一一对应。只有第一句带 `t_speech_end`（端到端延迟有意义），
拆出来的后续小句 `t_speech_end`/`speech_s` 为 `None`、`forced` 为 `False`（CSV 里写空）。

`[mic]` 这个约定写在 `vt/session.py: READY_PREFIX`：它决定「停止」时等多久
（初始化完等 5 秒，没初始化完等 25 秒，因为 `pipeline.py` 得先加载完才会去看停止信号），
也决定界面状态灯：点「开始」先亮黄灯「准备中 …」，看到 `[mic]` 才换成绿灯「运行中」
（模型/ASR/TTS 全加载要二十几秒，早早显示"运行中"是骗人）。

## 4. 配置默认值的一致性

`vt/config.py` 的 `DEFAULTS` 和 `pipeline.py` 的 argparse 默认值是**各写各的**
（界面要能改默认值，`pipeline.py` 要能独立跑），靠 `tools/test_units.py` 里的
`test_config_defaults_match_poc` 对着看，漏改的话那条用例会红。

有意不一样的两项：`alert_wav`（配置里有默认路径、`pipeline.py` 默认 `None`）和
`alert_delay`（配置里 1.0 秒、`pipeline.py` 0.0 秒）——配置里 `alert_enabled`
默认是关的，所以不影响。

## 5. 改代码时常见的坑

- **别在 L2 里 import tkinter**：`session.py` / `events.py` / `pairs.py` / `logbuf.py`
  要能单测，装了 tk 也不能建窗口。
- **界面层不碰子进程**：`vt/gui.py` 里不该出现 `subprocess.Popen` / `send_signal` /
  `os.remove(stop_file)`，这些都在 `vt/session.py` 里。界面层只调
  `session.start/stop/read_lines/read_events`。
- **配对逻辑放 `vt/pairs.py`**：界面层只负责把模型里的条目画到 `tk.Text` 上，
  以及点英文时把 `pair_model.text_for_tag(tag)` 复制出去。
- **每轮的句子 id 从 1 重新开始**：`pairs.PairStore` 用 `epoch` 给 tag 名加前缀
  （`x<epoch>_<id>`），所以上一轮的行还留在列表里、还能点开复制。
- **窗口状态**：`[ui] geometry` / `[ui] sash`。`sash` 用 `-1` 表示"没记过"，
  `0` 是"拉到最左边"这个真实位置，别把两个搞混。

## 6. 实现上的坑（改之前先看一眼）

- **托盘右键收不到点击**：设了 `NOTIFYICON_VERSION_4` 之后，shell 发来的事件码在
  `LOWORD(lParam)`、图标 ID 在 `HIWORD(lParam)`，右键发的还是 `WM_CONTEXTMENU`
  而不是 `WM_RBUTTONUP`。按 `lparam == WM_LBUTTONUP` 精确比对永远匹配不上 ——
  表现就是「点托盘图标没反应」。见 `vt/tray.py` 的 `_classify()`。
- **中英对照用 `tk.Text` 而不是 `ttk.Treeview`**：Treeview 的行高是全局的，
  一句长英文会把每一行都撑高（也没法只给某一行换行），折行显示做不了。
  代价是 tag 范围、bbox 得自己算（`tag_ranges` 返回 Tcl_Obj，`bbox` 取字符矩形）。
- **日志框刷过之后是 `disabled` 状态的**：直接 `delete` 会抛 `TclError`（表现是
  「清空日志」按钮等于没用），得先 `state="normal"` 再删。见 `vt/gui.py` 的 `clear_log`。
- **别用 venv 里的 `pythonw.exe` 起 GUI**：它是 uv 的转发器，PE 子系统是
  `WINDOWS_CUI`（控制台），`start` 它会分配一个可见控制台，黑窗口一直挂到 GUI 退出。
  用 `vt/launcher.py` 的 `CREATE_NO_WINDOW` 起。

## 7. 仓库结构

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
    theme.py              #   浅色/深色两套配色 + 标题栏深色
    assets/vt.ico         #   窗口 + 托盘图标
    assets/alert.wav      #   提示音素材
  docs/                   # 文档
    ARCHITECTURE.md       #   分层与依赖关系(改代码前扫一眼)
    DEVELOPMENT.md        #   开发环境 / 单测 / 脚本 / 版本钉死
    CHANGELOG.md          #   改动记录
  requirements.txt
  config.example.toml     # 配置示例(复制成 config.toml 再改)
  screenshots/            # README 里那两张界面截图
  models/                 # 全部要自己下(不入库), 见 README「环境准备」
    asr/                  # encoder.int8.onnx, decoder.int8.onnx, tokens.txt
    mt/                   # opus-mt-zh-en
    vad/silero_vad.onnx   # firered 后端切句用
    punct/                # 标点恢复模型(sherpa 的中文输出没标点, 可选但强烈建议)
    tts/vits-piper-en_US-lessac-medium/   # 女声(默认)
    tts/vits-piper-en_US-ryan-medium/     # 男声(本机在用)
    tts/kokoro-int8-multi-lang-v1_1/      # Kokoro(可选, 本机太慢, 见 CHANGELOG)
    mt-gguf/              # llama 后端用的 GGUF(可选)
    fireRed/              # firered 后端用的 GGUF(可选)
  tools/
    fetch_models.ps1      # 把模型/运行时下齐
    test_units.py         # 离线单元测试
    bench_*.py            # 跑分脚本(延时/收句延迟)
    clause_probe.py       # 子句切句探针
    tts_probe.py          # TTS 音色探针(比 RTF, 出 wav)
    vad_probe.py          # 抢话判定探针(Silero vs RMS)
    punct_probe.py        # 标点恢复探针(补标点前后的子句切分/译文对比)
    check_mt_behavior.py  # 翻译行为回归(会不会"回答问题")
    make_icon.py          # 生成 vt.ico
    build_cuda.bat        # 编译 CrispASR 的 CUDA 版
    kill_crispasr.ps1     # 清理残留的 crispasr 进程
  .venv/
```

模型和运行时文件的查找规则在仓库根的 `model_paths.py`（纯 stdlib，两边都能用）：
`pipeline.py` 和 `vt/` 都从它拿路径，所以改「模型放哪」只改一个地方。

## 8. 界面主题的实现

配色集中在 `vt/theme.py`（两套 `PALETTES`，切主题就是重新 apply 一遍 ttk 样式）。

- **亮色**用系统原生的 `vista` 主题，一行不改 —— 跟以前的外观完全一样。
- **深色**必须切到 `clam` 再逐控件 `style.configure`：vista 不允许改背景色，
  想上暗色只能换主题（代价是滚动条、输入框边角跟原生略有差别）。
- 几个容易漏的地方：ttk 下拉列表其实是经典 Tk listbox（`option_add` 匹配不上，
  得用 `ttk::combobox::PopdownWindow` 找出来单独 configure）、滚动条的 disabled 状态
  （没内容时退回 clam 默认色，会留一条灰杠）、`tk.Text` 的标签配色。
- **标题栏/边框/最小化·最大化·关闭按钮是 Windows 自己画的（DWM）**，ttk 管不到，
  得单独跟系统说：
  1. `DwmSetWindowAttribute(DWMWA_USE_IMMERSIVE_DARK_MODE = 20)`（Win10 2004 以后；
     更早的用 19。`uxtheme.dll` 没有 `AllowDarkModeForWindow` 那条老路）；
  2. `SetWindowPos(SWP_FRAMECHANGED)` + `RedrawWindow(RDW_FRAME)` 让系统重画非客户区
     （少了 `RDW_FRAME` 只会重画客户区，标题栏照旧白）；
  3. 最后改一下窗口大小再改回来 —— 光设属性不管用，系统手上那张标题栏还是上次画的，
     得让它重画一次才换颜色（就宽了 1 个像素又缩回去）。
- 窗口刚建好的时候系统还没把外壳窗口画出来，得等 `<Map>`（窗口真显示出来）再说一次；
  但 `<Map>` 那一刻不能直接改窗口大小（系统还在摆弄它），所以只先设属性，
  真正的重画推到空闲的时候做。**那次重画只做一遍**：之后每次最大化/最小化都会触发
  `<Map>`，每次都抖一下窗口会一直闪。
- 窗口最大化时改不了大小，第 3 招用不上，标题栏会等恢复成普通窗口时才变。

## 9. 停止流程

界面点「停止」/「退出」时走的是同一条干净路径，顺序是四级：

1. 写一个**停止信号文件**，`pipeline.py` 看到后走自己的正常清理路径
   （收掉 crispasr、释放声卡）—— 运行阶段实测 0.7s 内干净退出；
   启动阶段（模型还在加载）要等它加载完，最长 25s（`pipeline.py` 得先加载完才会去看信号）；
2. 不响应就发 `CTRL_BREAK`；
3. 还不行就 `terminate`；
4. 最后才 `kill`。

强杀时 `pipeline.py` 来不及清自己的 crispasr，所以工具会**顺着祖先链**把这次拉起来的
那个收掉（只认自己拉起来的那个，不动手工起的）。
