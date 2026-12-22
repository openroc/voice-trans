# 架构与依赖关系

这份文档说明仓库里的代码怎么分层、谁依赖谁，以及跨进程的那些约定改的时候要注意什么。
给「自己一个人用的工具」写的，所以只记真正影响改动的部分。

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

`[mic]` 这个约定写在 `vt/session.py: READY_PREFIX`：它决定「停止」时等多久
（初始化完等 5 秒，没初始化完等 25 秒，因为 `pipeline.py` 得先加载完才会去看停止信号）。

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
