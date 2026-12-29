"""vt 的图形界面: 一个窗口管住"选参数 -> 启停 -> 看日志"。

这一层只管界面(Tk 控件 + 事件绑定), 别的都在下面:
- 进程生命周期: vt/session.py(起停 pipeline.py, 收它的输出)
- 结构化事件: vt/events.py(读事件文件, 按 id 配中英)
- 中英对照模型: vt/pairs.py
- 日志缓冲: vt/logbuf.py
- 配置/预检: vt/config.py, vt/doctor.py
- 配色: vt/theme.py(浅色/深色两套, 工具栏「主题」下拉切换)

实现要点:
- 核心链路不动: 界面只是拼出 pipeline.py 的命令行, 用子进程跑(音频/声卡/模型都在那边,
  崩了也不拖死窗口), 日志实时读回来显示。
- 停止分四级, 逐级加码(见 vt/session.py 的 stop()):
  停止信号文件 -> CTRL_BREAK -> terminate -> kill。
  第一级是主路径: pipeline.py 看到信号文件就走自己的 finally 清理
  (收掉 crispasr、释放声卡), 比发信号更干净。
- 配置(设备/后端/参数)落盘到 config.toml, 下次打开沿用上次。
"""
import os
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import clipboard as clipmod
from . import config as cfgmod
from . import doctor as doc
from . import logbuf as logbufmod
from . import pairs as pairsmod
from . import session as sessionmod
from . import theme as thememod

try:                      # 托盘只在 Windows 上有; 其它平台直接没有这个功能
    from . import tray as traymod
except Exception:         # pragma: no cover
    traymod = None

ROOT = cfgmod.ROOT

DEV_DEFAULT = "系统默认"


def _dev_parse(s):
    """下拉框里的一行文字 -> 设备编号(int); 空/系统默认 -> None(用系统默认)。

    只看开头的数字, 所以 "60 - Microphone (USB microphone)" 和 "60" 都能解析,
    设备名里带横杠/括号也不影响。
    """
    s = (s or "").strip()
    if not s or s == DEV_DEFAULT:
        return None
    m = re.match(r"^(\d+)", s)
    return int(m.group(1)) if m else None


def _dev_label(idx, name):
    return f"{idx} — {name}"


class App:
    def __init__(self, root, config_path=None, with_tray=True):
        self.root = root
        self.with_tray = with_tray
        root.title("vt — 中文语音→英文语音")
        root.geometry("1000x660")
        root.minsize(900, 560)

        self.config_path = config_path or cfgmod.CONFIG_PATH
        self.cfg, self.cfg_note = cfgmod.load_config(self.config_path)
        # 配色: 配置里存 "light"/"dark"/"system", 这里先算成实际的 light/dark
        self.theme_pref = (self.cfg.get("ui") or {}).get("theme") or "light"
        self.theme = thememod.Theme(thememod.resolve(self.theme_pref))
        self.vars = {}
        self._suspend = False        # 程序化改变量时不要触发自动保存
        self._autosave_job = None
        self._quitting = False
        self._quit_started = False   # 退出流程已经在跑(别再来一遍)
        self._stopping = False       # 停止流程已经在跑
        self._starting = False       # 启动中(子进程还在加载模型, 没到"运行中")
        self._quit_after_stop = False  # 停止期间点了「退出」-> 停完再退
        self._bg = queue.Queue()     # 后台线程跑出来的结果(体检/启动 llama-server)
        self._doctor_busy = False
        self._llama_busy = False
        self.tray = None
        # 下面三样是"模型层"(vt/logbuf.py, vt/pairs.py, vt/session.py),
        # 这里只负责把它们的样子画到窗口上
        self.logbuf = logbufmod.LogBuffer()   # 日志历史(窗口关着也不丢)
        self.pair_model = pairsmod.PairStore()   # 中英对照(按句子 id 配对)
        self.session = sessionmod.Session(log=self._log)   # pipeline.py 子进程
        self.log = None             # 日志窗口里的 Text(窗口没开时是 None)
        self.log_win = None         # 日志窗口(Toplevel)
        self.pairs = None             # 中英对照(Text, 自己按宽度折行)
        self._evt_err_shown = False  # 事件读失败只报一次(每轮重置)
        self._status_color = "muted"  # 状态灯用的语义名(换主题时重刷)
        self._hint_job = None       # 提示文字的复位定时器

        self._build()
        self._load_into_form()
        self._restore_window_state()      # 上次退出时的窗体大小/分隔线位置
        self.refresh_devices(quiet=True)   # 自动填好设备下拉框(失败就静默)
        self._watch_vars()                 # 界面改了自动存盘
        self._setup_tray()
        self._set_status("空闲", "muted")
        try:                       # 窗口/任务栏也用同一个图标
            ico = os.path.join(ROOT, "vt", "assets", "vt.ico")
            if os.path.isfile(ico):
                root.iconbitmap(ico)
        except Exception:
            pass
        self._log(f"配置: {self.config_path}"
                  + (f"  ({self.cfg_note})" if self.cfg_note else ""))
        self._log(f"Python: {sys.executable}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._bind_titlebar(root)
        root.after(100, self._tray_poll)   # 心跳: 让 Tk 醒着泵托盘消息
        root.after(120, self._pump)        # 把子进程输出刷到日志框

    # ------------------------------------------------------------------ 窗体状态
    def _restore_window_state(self):
        """按上次退出时记下的东西恢复界面: 窗体大小/位置 + 左右分隔线位置。"""
        ui = self.cfg.get("ui") or {}
        geo = (ui.get("geometry") or "").strip()
        if geo:
            self._apply_geometry(geo)
        sash = ui.get("sash", -1)
        try:
            sash = int(sash)
        except (TypeError, ValueError):
            sash = -1
        if sash >= 0:
            # 分隔线的位置要等窗口布局完(知道多宽)才有意义
            self.root.after_idle(self._restore_sash, sash)

    def _apply_geometry(self, geo):
        """套用上次的窗体大小; 位置跑到屏幕外了就只留大小, 免得窗口开在看不见的地方。"""
        m = re.match(r"^(\d+)x(\d+)(?:([+-])(\d+)([+-])(\d+))?$", geo)
        if not m:
            return
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = max(900, min(int(m.group(1)), sw - 80))
        h = max(560, min(int(m.group(2)), sh - 100))
        if m.group(3):
            # 负偏移(比如 "-50-60")要带符号还原
            x = int(m.group(4)) * (-1 if m.group(3) == "-" else 1)
            y = int(m.group(6)) * (-1 if m.group(5) == "-" else 1)
            # 只要还有一大截在屏幕里就照旧放回原位
            if x < sw - 120 and y < sh - 120 and x + w > 120 and y + h > 120:
                self.root.geometry(f"{w}x{h}{x:+d}{y:+d}")
                return
        self.root.geometry(f"{w}x{h}")

    def _restore_sash(self, sash, tries=0):
        """分隔线的位置要等窗口布局完(知道面板多宽)才能放, 否则会被布局覆盖。"""
        try:
            width = self.body.winfo_width()
        except tk.TclError:
            return
        if width <= 1:
            if tries < 20:               # 还没布局好, 过一会儿再来
                self.root.after(80, self._restore_sash, sash, tries + 1)
            return
        # 0 是"分隔线拉到最左边"(真实位置), 不能给它抬到 120, 不然就等于没记住
        pos = max(0, min(int(sash), max(0, width - 1)))
        try:
            self.body.sashpos(0, pos)
            ok = abs(int(self.body.sashpos(0)) - pos) <= 2
        except tk.TclError:
            ok = False
        if not ok and tries < 20:        # 布局又把它拉回去了, 再试一次
            self.root.after(80, self._restore_sash, sash, tries + 1)

    def _save_window_state(self):
        """退出前把窗体大小/位置和分隔线位置存进配置(下次启动恢复)。"""
        try:
            geo = self.root.geometry()
        except tk.TclError:
            geo = ""
        try:
            sash = int(self.body.sashpos(0))
        except Exception:
            sash = -1              # 面板都没了: 当作"没记过"
        cfg = self.collect()
        ui = cfg.setdefault("ui", {})
        ui["geometry"] = geo
        ui["sash"] = sash
        try:
            cfgmod.save_config(cfg, self.config_path)
            self.cfg = cfg
        except OSError as e:
            self._log(f"保存窗口大小失败: {e}", "err")

    # ------------------------------------------------------------------ 界面
    def _build(self):
        # 先把配色刷上去(建控件之前), 后面的控件直接就是对的颜色
        self.theme.apply(self.root)

        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)

        bar = ttk.Frame(outer)
        bar.pack(fill="x")
        self.status_lamp = ttk.Label(bar, text="●", font=("Segoe UI", 14))
        self.status_lamp.pack(side="left")
        self.status_text = ttk.Label(bar, text="空闲")
        self.status_text.pack(side="left", padx=(4, 12))
        ttk.Button(bar, text="▶ 开始", command=self.start).pack(side="left", padx=2)
        ttk.Button(bar, text="■ 停止", command=self.stop).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="Doctor", command=self.do_doctor).pack(side="left", padx=2)
        ttk.Button(bar, text="启动 llama-server", command=self.start_llama).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="保存配置", command=self.save_config).pack(side="left", padx=2)
        ttk.Button(bar, text="重新加载", command=self.reload_config).pack(side="left", padx=2)
        # 右侧一组: 清空日志 | 退出
        # 关窗口只是收进托盘, 想真退出点「退出」
        ttk.Button(bar, text="退出", command=self.quit).pack(side="right", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="right", fill="y", padx=10)
        ttk.Button(bar, text="查看日志", command=self.show_log_window).pack(side="right", padx=2)
        ttk.Button(bar, text="清空日志", command=self.clear_log).pack(side="right", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="right", fill="y", padx=10)
        # 主题切换: 浅色 / 深色 / 跟随系统
        self.theme_var = tk.StringVar(
            value=thememod.VALUE_TO_LABEL.get(self.theme_pref, "浅色"))
        ttk.Label(bar, text="主题").pack(side="right", padx=(0, 4))
        self.theme_cb = ttk.Combobox(bar, textvariable=self.theme_var, state="readonly",
                                     width=8, values=[label for label, _ in thememod.CHOICES])
        self.theme_cb.pack(side="right")
        self.theme_cb.bind("<<ComboboxSelected>>", self._on_theme_selected)

        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(8, 0))
        self.body = body          # 退出时记分隔线位置, 下次启动恢复

        left = ttk.Frame(body, padding=(0, 0, 8, 0))
        right = ttk.Frame(body)
        body.add(left, weight=3)
        body.add(right, weight=4)

        nb = ttk.Notebook(left)
        nb.pack(fill="both", expand=True)
        self.tab_asr = ttk.Frame(nb, padding=8)
        self.tab_mt = ttk.Frame(nb, padding=8)
        self.tab_audio = ttk.Frame(nb, padding=8)
        nb.add(self.tab_asr, text="ASR")
        nb.add(self.tab_mt, text="翻译")
        nb.add(self.tab_audio, text="音频 / TTS")
        self._build_asr_tab()
        self._build_mt_tab()
        self._build_audio_tab()

        # 右侧: 中英对照(点英文那行 = 复制到剪贴板)
        head = ttk.Frame(right)
        head.pack(fill="x")
        ttk.Label(head, text="中英对照").pack(side="left")
        self.hint_var = tk.StringVar(value="点英文即可复制")
        self.hint_label = ttk.Label(head, textvariable=self.hint_var, style="hint.TLabel")
        self.hint_label.pack(side="right")
        listf = ttk.Frame(right)
        listf.pack(fill="both", expand=True)
        # 用 Text 不用 Treeview: Treeview 的行高是全局的, 一句长英文会把每一行
        # 都撑高(而且没法给某一行单独换行), 折行显示做不了。Text 自己按宽度折。
        self.pairs = tk.Text(listf, wrap="word", height=20,
                              font=("Microsoft YaHei UI", 10),
                              padx=6, pady=4, spacing3=2, state="disabled")
        sb = ttk.Scrollbar(listf, orient="vertical", command=self.pairs.yview)
        self.pairs.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.pairs.pack(side="left", fill="both", expand=True)
        self.pairs.tag_config("zh", spacing1=6)
        self.pairs.tag_config("en", lmargin1=14)
        self.paint_all()
        self.pairs.bind("<Button-1>", self._on_pairs_click)

    # ------------------------------------------------------------------ 配色
    def _bind_titlebar(self, window):
        """窗口显示出来时, 把标题栏/边框的颜色跟系统说清楚。

        窗口刚建好的时候系统还没把外壳窗口画出来, 这时候跟系统说「用暗色
        画标题栏」它听不见 —— 得等 <Map>(窗口真的显示出来) 再说一次。

        <Map> 那一刻窗口还在被系统摆弄, 不能直接去改它大小(改大了会出
        乱子), 所以只先设上属性, 真正的重画推到空闲的时候再做。

        空闲时那次重画只做一遍: 之后每次最大化/最小化都触发 <Map>, 要是
        每次都抖一下, 窗口会一直闪。
        """
        if window is None:
            return
        state = {"pending": False, "done": False}

        def on_map(event=None):
            if event is not None and getattr(event, "widget", None) is not window:
                return
            dark = self.theme.dark
            # 返回 False 表示正在改(或者这系统不支持), 这时候别再排活
            if not thememod.set_titlebar_dark(window, dark, refresh=False):
                return
            if state["pending"] or state["done"]:
                return
            state["pending"] = True

            def later():
                state["pending"] = False
                state["done"] = True
                thememod.set_titlebar_dark(window, dark)

            try:
                window.after_idle(later)
            except tk.TclError:
                state["pending"] = False

        try:
            window.bind("<Map>", on_map, add="+")
        except tk.TclError:
            pass

    def _on_theme_selected(self, event=None):
        """主题下拉被选中: 立刻换色并存进配置。"""
        label = self.theme_var.get()
        pref = thememod.LABEL_TO_VALUE.get(label, "light")
        if pref == self.theme_pref:
            return
        self.apply_theme(pref)

    def paint_all(self):
        """把配色刷到所有 ttk 管不到的地方(换主题后要重刷一遍)。

        tk.Text、Tk/Toplevel 的 background、下拉列表都不归 ttk 管, 只能一个个 configure。
        """
        self.theme.paint_window(self.root)
        self.theme.paint_window(self.log_win)
        self.theme.paint_text(self.pairs, {"zh": "fg", "en": "accent", "err": "err"})
        self.theme.paint_text(getattr(self, "dev_list", None))
        self.theme.paint_text(self.log, {"err": "err", "warn": "warn", "dim": "muted"})
        self.theme.paint_comboboxes(self.root)

    def apply_theme(self, pref):
        """切主题: pref = light / dark / system。立刻生效并记进配置。"""
        self.theme_pref = pref if pref in ("light", "dark", "system") else "light"
        # 复用同一个 Theme 对象: 它记得切深色之前用的是哪个系统主题, 切回来能还原
        self.theme.set_name(thememod.resolve(self.theme_pref))
        self.theme.apply(self.root)
        self.paint_all()
        # 状态灯和提示文字的颜色也要跟着换
        self._set_status(self.status_text.cget("text"), self._status_color)
        if self.hint_var.get() == "点英文即可复制":
            self.hint_label.configure(foreground=self.theme.semantic("muted"))
        # 记进配置(存的是 light/dark/system, 不是解析出来的实际值)
        try:
            cfg = self.collect()          # 连界面上的其它改动一起存, 别覆盖掉
            cfg.setdefault("ui", {})["theme"] = self.theme_pref
            cfgmod.save_config(cfg, self.config_path)
            self.cfg = cfg
        except OSError as e:
            self._log(f"保存主题失败: {e}", "err")

    def _var(self, key, default):
        v = tk.StringVar(value=str(default))
        self.vars[key] = v
        return v

    def _bvar(self, key, default):
        v = tk.BooleanVar(value=bool(default))
        self.vars[key] = v
        return v

    def _row(self, parent, r, label, var, width=28):
        ttk.Label(parent, text=label).grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(parent, textvariable=var, width=width).grid(row=r, column=1, sticky="ew", pady=3)
        return r + 1

    def _build_asr_tab(self):
        p = self.tab_asr
        p.columnconfigure(1, weight=1)
        a = self.cfg["asr"]
        r = 0
        self.vars["asr.backend"] = tk.StringVar(value=a["backend"])
        ttk.Label(p, text="后端").grid(row=r, column=0, sticky="w", pady=3)
        cb = ttk.Combobox(p, textvariable=self.vars["asr.backend"],
                          values=["sherpa", "firered"], state="readonly", width=25)
        cb.grid(row=r, column=1, sticky="ew", pady=3)
        r += 1
        r = self._row(p, r, "端点停顿 (秒)", self._var("asr.endpoint_silence", a["endpoint_silence"]))
        r = self._row(p, r, "sherpa rule1 下限", self._var("asr.endpoint_rule1", a["endpoint_rule1"]))
        r = self._row(p, r, "强制切句秒数(空=不切)", self._var("asr.max_utt_secs",
                                                        a["max_utt_secs"] if a["max_utt_secs"] is not None else ""))
        r = self._row(p, r, "VAD 阈值", self._var("asr.vad_threshold", a["vad_threshold"]))
        r = self._row(p, r, "输入门 RMS(空=关)", self._var("asr.mic_gate_rms", a["mic_gate_rms"]))
        r = self._row(p, r, "线程数", self._var("asr.threads", a["threads"]))
        ttk.Label(p, text="— FireRed —").grid(row=r, column=0, sticky="w", pady=(8, 2))
        r += 1
        r = self._row(p, r, "GGUF 模型", self._var("asr.firered.model", a["firered"]["model"]), width=44)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("asr.firered.model")).grid(row=r - 1, column=2)
        r = self._row(p, r, "crispasr.exe(空=自动)", self._var("asr.firered.exe", a["firered"]["exe"]), width=44)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("asr.firered.exe")).grid(row=r - 1, column=2)
        r = self._row(p, r, "推理方式", self._var("asr.firered.mode", a["firered"]["mode"]))
        r = self._row(p, r, "复用 server URL(空=自起)", self._var("asr.firered.url", a["firered"]["url"]))
        ttk.Label(p, text="rule1 只在 sherpa 下生效; 端点停顿对两个后端都生效", style="hint.TLabel").grid(
            row=r, column=0, columnspan=2, sticky="w")

    def _build_mt_tab(self):
        p = self.tab_mt
        p.columnconfigure(1, weight=1)
        m = self.cfg["mt"]
        r = 0
        self.vars["mt.backend"] = tk.StringVar(value=m["backend"])
        ttk.Label(p, text="后端").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Combobox(p, textvariable=self.vars["mt.backend"],
                     values=["opus", "llama"], state="readonly", width=25).grid(
            row=r, column=1, sticky="ew", pady=3)
        r += 1
        r = self._row(p, r, "llama URL", self._var("mt.llama_url", m["llama_url"]))
        r = self._row(p, r, "接口", self._var("mt.mode", m["mode"]))
        r = self._row(p, r, "超时(秒)", self._var("mt.llama_timeout", m["llama_timeout"]))
        r = self._row(p, r, "最大 token", self._var("mt.max_tokens", m["max_tokens"]))
        self.vars["mt.thinking"] = self._bvar("mt.thinking", m["thinking"])
        ttk.Checkbutton(p, text="保留思考模式(慢 10 倍, 别开)",
                        variable=self.vars["mt.thinking"]).grid(row=r, column=0, sticky="w", pady=3)
        ttk.Label(p, text="— llama-server(Doctor 拉起用) —").grid(
            row=r + 1, column=0, sticky="w", pady=(8, 2))
        ls = self.cfg["llama_server"]
        r = self._row(p, r + 2, "exe", self._var("llama_server.exe", ls["exe"]), width=44)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("llama_server.exe")).grid(row=r - 1, column=2)
        r = self._row(p, r, "模型", self._var("llama_server.model", ls["model"]), width=44)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("llama_server.model")).grid(row=r - 1, column=2)
        r = self._row(p, r, "端口", self._var("llama_server.port", ls["port"]))

    def _build_audio_tab(self):
        p = self.tab_audio
        p.columnconfigure(1, weight=1)
        au = self.cfg["audio"]
        t = self.cfg["tts"]
        r = 0
        self.vars["audio.mic"] = tk.StringVar(value=DEV_DEFAULT)
        ttk.Label(p, text="输入设备").grid(row=r, column=0, sticky="w", pady=3)
        self.mic_cb = ttk.Combobox(p, textvariable=self.vars["audio.mic"],
                                   state="normal", width=52)
        self.mic_cb.grid(row=r, column=1, sticky="ew", pady=3)
        r += 1
        self.vars["audio.out_device"] = tk.StringVar(value=DEV_DEFAULT)
        ttk.Label(p, text="输出设备").grid(row=r, column=0, sticky="w", pady=3)
        self.out_cb = ttk.Combobox(p, textvariable=self.vars["audio.out_device"],
                                   state="normal", width=52)
        self.out_cb.grid(row=r, column=1, sticky="ew", pady=3)
        r += 1
        ttk.Button(p, text="刷新设备", command=self.refresh_devices).grid(row=r, column=0, sticky="w", pady=3)
        r += 1
        self.dev_list = tk.Text(p, height=6, font=("Consolas", 8), state="disabled")
        self.dev_list.grid(row=r, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        self.theme.paint_text(self.dev_list)
        r += 1
        r = self._row(p, r, "TTS 音色目录", self._var("tts.model_dir", t["model_dir"]), width=44)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_dir("tts.model_dir")).grid(row=r - 1, column=2)

        # 播英文语音之前放提示音(默认关; 关着的时候行为和以前完全一样)
        self.vars["audio.alert_enabled"] = self._bvar("audio.alert_enabled", au["alert_enabled"])
        ttk.Checkbutton(p, text="播英文语音之前放提示音",
                        variable=self.vars["audio.alert_enabled"]).grid(row=r, column=0, sticky="w", pady=3)
        r += 1
        ttk.Label(p, text="提示音文件").grid(row=r, column=0, sticky="w", pady=3)
        self.alert_wav_e = ttk.Entry(
            p, textvariable=self._var("audio.alert_wav", au["alert_wav"]), width=44)
        self.alert_wav_e.grid(row=r, column=1, sticky="ew", pady=3)
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("audio.alert_wav")).grid(row=r, column=2)
        r += 1
        ttk.Label(p, text="提示音到英文的间隔(秒)").grid(row=r, column=0, sticky="w", pady=3)
        self.alert_delay_e = ttk.Entry(
            p, textvariable=self._var("audio.alert_delay", au["alert_delay"]))
        self.alert_delay_e.grid(row=r, column=1, sticky="ew", pady=3)
        r += 1

        def _sync_alert_state(*_):
            st = "normal" if self.vars["audio.alert_enabled"].get() else "disabled"
            self.alert_wav_e.configure(state=st)
            self.alert_delay_e.configure(state=st)

        self.vars["audio.alert_enabled"].trace_add("write", _sync_alert_state)
        _sync_alert_state()

        self.vars["audio.barge_in"] = self._bvar("audio.barge_in", au["barge_in"])
        ttk.Checkbutton(p, text="允许抢话打断(必须戴耳机)",
                        variable=self.vars["audio.barge_in"]).grid(row=r, column=0, sticky="w", pady=3)
        r += 1
        r = self._row(p, r, "抢话能量阈值", self._var("audio.barge_rms", au["barge_rms"]))
        r = self._row(p, r, "延时 CSV(空=不写)", self._var("run.latency_csv", self.cfg["run"]["latency_csv"]))
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("run.latency_csv", save=True)).grid(row=r - 1, column=2)
        r = self._row(p, r, "日志文件(空=不写)", self._var("run.log_file", self.cfg["run"].get("log_file", "")))
        ttk.Button(p, text="…", width=3,
                   command=lambda: self._pick_file("run.log_file", save=True)).grid(row=r - 1, column=2)
        ttk.Label(p, text="设备可下拉选, 也能手填编号; 系统默认 = 留给系统决定; "
                          "虚拟麦克风选 CABLE Input", style="hint.TLabel").grid(
            row=r, column=0, columnspan=2, sticky="w")

    # ------------------------------------------------------------------ 读配置
    def _get(self, key):
        v = self.vars.get(key)
        return v.get() if v is not None else None

    def _get_bool(self, key):
        v = self.vars.get(key)
        if v is None:
            return False
        try:
            return bool(v.get())
        except tk.TclError:            # 值不是"是/否"(比如配置里写坏了)
            return False

    def _get_num(self, key, default=None):
        s = (self._get(key) or "").strip()
        if not s:
            return default
        try:
            return float(s)
        except ValueError:
            return default

    def _get_int(self, key, default=None):
        s = (self._get(key) or "").strip()
        if not s:
            return default
        try:
            return int(s)
        except ValueError:
            return default

    def collect(self):
        """界面上的值 -> 配置 dict."""
        cfg = cfgmod._deep_copy(self.cfg)
        cfg["asr"]["backend"] = self._get("asr.backend") or "sherpa"
        cfg["asr"]["endpoint_silence"] = self._get_num("asr.endpoint_silence", 1.0)
        cfg["asr"]["endpoint_rule1"] = self._get_num("asr.endpoint_rule1", 2.4)
        cfg["asr"]["max_utt_secs"] = self._get_num("asr.max_utt_secs", None)
        cfg["asr"]["vad_threshold"] = self._get_num("asr.vad_threshold", 0.5)
        cfg["asr"]["mic_gate_rms"] = self._get_num("asr.mic_gate_rms", 0.0)
        cfg["asr"]["threads"] = self._get_int("asr.threads", 8)
        cfg["asr"]["firered"]["model"] = (self._get("asr.firered.model") or "").strip()
        cfg["asr"]["firered"]["exe"] = (self._get("asr.firered.exe") or "").strip()
        cfg["asr"]["firered"]["mode"] = (self._get("asr.firered.mode") or "server").strip()
        cfg["asr"]["firered"]["url"] = (self._get("asr.firered.url") or "").strip()
        cfg["mt"]["backend"] = self._get("mt.backend") or "opus"
        cfg["mt"]["llama_url"] = (self._get("mt.llama_url") or "").strip()
        cfg["mt"]["mode"] = (self._get("mt.mode") or "completion").strip()
        cfg["mt"]["llama_timeout"] = self._get_num("mt.llama_timeout", 30.0)
        cfg["mt"]["max_tokens"] = self._get_int("mt.max_tokens", 256)
        cfg["mt"]["thinking"] = self._get_bool("mt.thinking")
        cfg["llama_server"]["exe"] = (self._get("llama_server.exe") or "").strip()
        cfg["llama_server"]["model"] = (self._get("llama_server.model") or "").strip()
        cfg["llama_server"]["port"] = self._get_int("llama_server.port", 8090)
        cfg["audio"]["mic"] = _dev_parse(self._get("audio.mic"))
        cfg["audio"]["out_device"] = _dev_parse(self._get("audio.out_device"))
        cfg["audio"]["barge_in"] = self._get_bool("audio.barge_in")
        cfg["audio"]["barge_rms"] = self._get_num("audio.barge_rms", 0.012)
        cfg["audio"]["alert_enabled"] = self._get_bool("audio.alert_enabled")
        cfg["audio"]["alert_wav"] = (self._get("audio.alert_wav") or "").strip()
        cfg["audio"]["alert_delay"] = self._get_num("audio.alert_delay", 1.0)
        cfg["tts"]["model_dir"] = (self._get("tts.model_dir") or "").strip()
        cfg["run"]["latency_csv"] = (self._get("run.latency_csv") or "").strip()
        cfg["run"]["log_file"] = (self._get("run.log_file") or "").strip()
        return cfg

    def _load_into_form(self):
        """配置 dict -> 界面."""
        c = self.cfg
        self._suspend = True
        try:
            self._fill_form(c)
        finally:
            self._suspend = False

    def _fill_form(self, c):
        def setv(key, value):
            v = self.vars.get(key)
            if v is not None:
                v.set("" if value is None else str(value))

        def setb(key, value):
            # 勾选框只能收"是/否": 配置里写成 "" 之类的话会直接把界面搞崩
            v = self.vars.get(key)
            if v is not None:
                try:
                    v.set(bool(value))
                except (tk.TclError, ValueError):
                    v.set(False)

        setv("asr.backend", c["asr"]["backend"])
        setv("asr.endpoint_silence", c["asr"]["endpoint_silence"])
        setv("asr.endpoint_rule1", c["asr"]["endpoint_rule1"])
        setv("asr.max_utt_secs", c["asr"]["max_utt_secs"])
        setv("asr.vad_threshold", c["asr"]["vad_threshold"])
        setv("asr.mic_gate_rms", c["asr"]["mic_gate_rms"])
        setv("asr.threads", c["asr"]["threads"])
        setv("asr.firered.model", c["asr"]["firered"]["model"])
        setv("asr.firered.exe", c["asr"]["firered"]["exe"])
        setv("asr.firered.mode", c["asr"]["firered"]["mode"])
        setv("asr.firered.url", c["asr"]["firered"]["url"])
        setv("mt.backend", c["mt"]["backend"])
        setv("mt.llama_url", c["mt"]["llama_url"])
        setv("mt.mode", c["mt"]["mode"])
        setv("mt.llama_timeout", c["mt"]["llama_timeout"])
        setv("mt.max_tokens", c["mt"]["max_tokens"])
        setb("mt.thinking", c["mt"]["thinking"])
        setv("llama_server.exe", c["llama_server"]["exe"])
        setv("llama_server.model", c["llama_server"]["model"])
        setv("llama_server.port", c["llama_server"]["port"])
        setv("audio.mic", DEV_DEFAULT if c["audio"]["mic"] is None else c["audio"]["mic"])
        setv("audio.out_device",
             DEV_DEFAULT if c["audio"]["out_device"] is None else c["audio"]["out_device"])
        setb("audio.barge_in", c["audio"]["barge_in"])
        setv("audio.barge_rms", c["audio"]["barge_rms"])
        setb("audio.alert_enabled", c["audio"]["alert_enabled"])
        setv("audio.alert_wav", c["audio"]["alert_wav"])
        setv("audio.alert_delay", c["audio"]["alert_delay"])
        setv("tts.model_dir", c["tts"]["model_dir"])
        setv("run.latency_csv", c["run"]["latency_csv"])
        setv("run.log_file", c["run"].get("log_file", ""))

    # ------------------------------------------------------------------ 动作
    def _pick_file(self, key, save=False):
        cur = self._get(key) or ""
        dlg = filedialog.asksaveasfilename if save else filedialog.askopenfilename
        p = dlg(initialdir=os.path.dirname(cur) or ROOT, initialfile=os.path.basename(cur))
        if p:
            self.vars[key].set(p)

    def _pick_dir(self, key):
        cur = self._get(key) or ""
        p = filedialog.askdirectory(initialdir=cur if os.path.isdir(cur) else ROOT)
        if p:
            self.vars[key].set(p)

    def refresh_devices(self, quiet=False):
        """重新枚举音频设备, 填进两个下拉框(当前选择尽量保住)."""
        try:
            import sounddevice as sd
            devs = sd.query_devices()
        except Exception as e:
            if not quiet:
                messagebox.showerror("设备", f"枚举失败: {e}")
            return False
        self._devs = devs
        in_vals, out_vals = [DEV_DEFAULT], [DEV_DEFAULT]
        lines = []
        for i, d in enumerate(devs):
            lines.append(f"{i:3d}  in={d['max_input_channels']} "
                         f"out={d['max_output_channels']}  {d['name']}")
            if d["max_input_channels"] > 0:
                in_vals.append(_dev_label(i, d["name"]))
            if d["max_output_channels"] > 0:
                out_vals.append(_dev_label(i, d["name"]))
        self.mic_cb["values"] = in_vals
        self.out_cb["values"] = out_vals
        # 把当前选择重新贴回"编号 — 名字"形式; 设备没了就只留编号(doctor 会报出来)
        for key in ("audio.mic", "audio.out_device"):
            idx = _dev_parse(self._get(key))
            self.vars[key].set(self._label_for(idx, devs))
        self.dev_list.configure(state="normal")
        self.dev_list.delete("1.0", "end")
        self.dev_list.insert("1.0", "\n".join(lines))
        self.dev_list.configure(state="disabled")
        if not quiet:
            self._log(f"设备: {len(devs)} 个")
        return True

    @staticmethod
    def _label_for(idx, devs):
        if idx is None:
            return DEV_DEFAULT
        if 0 <= idx < len(devs):
            return _dev_label(idx, devs[idx]["name"])
        return f"{idx} (设备不存在)"

    def do_doctor(self):
        """体检: 放后台线程跑。

        体检要查设备/端口/模型/网络, 实测要 5 秒; 在界面线程里跑的话这 5 秒
        界面是僵的(按钮点不动、窗口拖不动)。后台线程把结果丢进队列,
        界面线程在泵里取出来显示。
        """
        cfg = self.collect()
        if self._doctor_busy:
            self._log("体检还在跑, 等它跑完", "warn")
            return
        self._doctor_busy = True
        self._log("—— Doctor ——(后台线程, 要几秒)")

        def work():
            try:
                checks = doc.run_checks(cfg)
                payload = ("doctor", checks)
            except Exception as e:
                payload = ("doctor_error", str(e))
            self._bg.put(payload)

        threading.Thread(target=work, daemon=True).start()

    def start_llama(self):
        """启动 llama-server: 一样放后台(要等模型加载, 实测能到 90 秒)。"""
        cfg = self.collect()
        if self._llama_busy:
            self._log("正在拉起 llama-server, 等它", "warn")
            return
        self._llama_busy = True
        self._log("正在拉起 llama-server …(后台线程)")

        def work():
            try:
                ok, detail = __import__("vt.llamactl", fromlist=["llamactl"]).start_llama(cfg)
                payload = ("llama", (ok, detail))
            except Exception as e:
                payload = ("llama_error", str(e))
            self._bg.put(payload)

        threading.Thread(target=work, daemon=True).start()

    def _drain_bg(self):
        """取后台线程跑出来的结果, 在界面线程里显示(后台线程不碰 Tk)。"""
        while True:
            try:
                kind, payload = self._bg.get_nowait()
            except queue.Empty:
                return
            try:
                if kind == "doctor":
                    self._doctor_busy = False
                    for c in payload:
                        self._log(f"[{doc.LEVEL_LABEL[c.level]}] {c.name}: {c.detail}",
                                  None if c.level == doc.OK else c.level)
                        if c.hint and c.level != doc.OK:
                            self._log(f"        -> {c.hint}", "warn")
                elif kind == "doctor_error":
                    self._doctor_busy = False
                    self._log(f"预检异常: {payload}", "err")
                elif kind == "llama":
                    self._llama_busy = False
                    ok, detail = payload
                    self._log(("OK   " if ok else "ERR  ") + detail, None if ok else "err")
                elif kind == "llama_error":
                    self._llama_busy = False
                    self._log(f"启动 llama-server 出错: {payload}", "err")
            except Exception as e:
                self._log(f"处理后台结果出错: {e}", "err")

    def save_config(self):
        self.cfg = self.collect()
        try:
            path = cfgmod.save_config(self.cfg, self.config_path)
        except OSError as e:
            messagebox.showerror("保存配置", str(e))
            return
        self._log(f"配置已保存: {path}")

    def reload_config(self):
        cfg, note = cfgmod.load_config(self.config_path)
        self.cfg = cfg
        self._load_into_form()
        # 配置里可能改了主题, 跟着换
        pref = (cfg.get("ui") or {}).get("theme") or "light"
        self.theme_var.set(thememod.VALUE_TO_LABEL.get(pref, "浅色"))
        if pref != self.theme_pref:
            self.apply_theme(pref)
        self._log("配置已重新加载" + (f" ({note})" if note else ""))

    # ------------------------------------------------------------------ 自动存盘
    def _watch_vars(self):
        """界面上的值一变就自动存盘(防抖), 免得选好了忘记点保存。"""
        for var in self.vars.values():
            try:
                var.trace_add("write", self._on_var_changed)
            except Exception:
                pass

    def _on_var_changed(self, *args):
        if self._suspend:
            return
        if self._autosave_job is not None:
            try:
                self.root.after_cancel(self._autosave_job)
            except Exception:
                pass
        self._autosave_job = self.root.after(800, self._autosave)

    def _autosave(self):
        self._autosave_job = None
        cfg = self.collect()
        if cfg == self.cfg:          # 实际没变(比如刷新设备重新贴标签)
            return
        try:
            cfgmod.save_config(cfg, self.config_path)
        except OSError as e:
            self._log(f"自动保存失败: {e}", "err")
            return
        self.cfg = cfg
        self._log("配置已自动保存(下次启动生效)")

    # ------------------------------------------------------------------ 运行
    def start(self):
        if self.session.running:
            messagebox.showinfo("运行中", "已经在跑了")
            return
        cfg = self.collect()
        try:
            checks = doc.run_checks(cfg)
        except Exception as e:
            self._log(f"预检异常: {e}", "err")
            return
        bad = doc.blocking(checks)
        if bad:
            self._log("启动前检查没通过:", "err")
            for c in bad:
                self._log(f"  [{c.name}] {c.detail}", "err")
                if c.hint:
                    self._log(f"      -> {c.hint}", "warn")
            messagebox.showerror("启动前检查没通过",
                                 "\n".join(f"{c.name}: {c.detail}\n-> {c.hint}" for c in bad))
            return

        self.pair_model.new_round()   # 新一轮: 句子 id 重新从 1 开始
        self._evt_err_shown = False    # 新一轮重新允许报一次"读事件文件出错"
        try:
            self.session.start(cfg)
        except OSError as e:
            self._log(f"启动失败: {e}", "err")
            messagebox.showerror("启动失败", str(e))
            return
        # 启动要二十几秒(模型/ASR/TTS 全加载), 这期间别装成"运行中":
        # 等子进程打印 "[mic]" 再由 _pump 换成绿色。
        self._starting = True
        self._set_status("准备中 …", "warn")

    def _pump_ui(self):
        """停止子进程时喂给会话层的回调: 等的过程中界面别僵住。"""
        try:
            self.root.update()
        except tk.TclError:
            pass

    def stop(self):
        if self._stopping:
            return                      # 已经在停了, 别再来一遍
        self._stopping = True
        self._starting = False         # 用户主动停的: 别等下当成"启动失败"
        try:
            # 进程怎么停(停止信号文件 -> CTRL_BREAK -> terminate/kill)在会话层,
            # 界面层只管把状态摆对
            self.session.stop(pump=self._pump_ui)
        finally:
            self._stopping = False
        self._set_status("空闲", "muted")
        if self._quit_after_stop:
            # 停止过程中点过「退出」: 现在子进程已经停了, 接着退
            self._quit_after_stop = False
            self.quit()

    def on_close(self):
        """关窗口: 有托盘就收进托盘(继续跑), 没有就真退出。"""
        if self.tray is not None and not self._quitting:
            self.root.withdraw()
            # 日志窗口是独立的 Toplevel, 主窗口收起来时它不会跟着收
            if self.log_win is not None:
                try:
                    self.log_win.withdraw()
                except tk.TclError:
                    pass
            self._log("已收进托盘(还在跑); 托盘右键可以退出", "warn")
            return
        self.quit()

    # ------------------------------------------------------------------ 托盘
    def _setup_tray(self):
        if traymod is None or not self.with_tray:
            return
        try:
            t = traymod.Tray(tip="vt — 中文语音→英文语音", on_command=self._tray_cmd)
            if t.add():
                self.tray = t
                self._log("托盘图标已就绪(关窗口会收进托盘)")
            else:
                self._log("托盘图标添加失败, 关窗口将直接退出", "warn")
        except Exception as e:
            self._log(f"托盘不可用: {e}", "warn")

    def _tray_poll(self):
        # 托盘命令在 Win32 回调线程里收到, 这里(主线程)取出来执行
        if self.tray:
            self.tray.poll()
        if not self._quitting:
            self.root.after(100, self._tray_poll)

    def _tray_cmd(self, cmd):
        if cmd == traymod.CMD_OPEN:
            self._restore_window()
        elif cmd == traymod.CMD_TOGGLE:
            if self.session.running:
                self.stop()
            else:
                self.start()
        elif cmd == traymod.CMD_QUIT:
            self.quit()

    def _restore_window(self):
        """从托盘把窗口叫回来, 而且要真的到最前面。"""
        self.root.deiconify()
        self.root.lift()
        if self.log_win is not None:
            try:
                self.log_win.deiconify()
            except tk.TclError:
                pass
        try:
            self.root.update_idletasks()
        except Exception:
            pass
        if traymod is not None:
            try:
                # 顶层 HWND 用 wm_frame(); winfo_id() 拿到的是 TkChild, 对它
                # 调 SetForegroundWindow 不管用
                traymod.force_foreground(int(self.root.wm_frame(), 16))
            except Exception:
                pass
        try:
            self.root.focus_force()
        except Exception:
            pass

    def quit(self):
        """真退出: 停掉子进程 -> 收托盘图标 -> 销毁窗口。

        关窗口(X)只是收进托盘, 链路继续跑; 想结束这个程序点界面上的「退出」
        (或托盘右键菜单里的「退出」)。走的是和「停止」一样的干净路径: 写
        停止信号文件让 pipeline.py 自己收尾(收 crispasr / 释放声卡)。

        任何一步出错都还是要关掉窗口, 并且不能把子进程留在后台跑着。
        """
        running = self.session.running
        if self._quit_started:
            return                      # 退出流程已经在跑, 别再来一遍
        if self._stopping:
            # 正在停子进程: 这时候销毁窗口会把还在跑的子进程扔在后台,
            # 事件文件也会被提前删掉。改成"停完再退"(stop() 结束后会接着调 quit)。
            self._quit_after_stop = True
            self._log("正在停止, 停完就退出", "warn")
            return
        self._quit_started = True
        try:
            if running:
                self._set_status("正在退出 …", "warn")
                try:
                    self.root.update_idletasks()   # 先把状态刷出来(下面要阻塞几秒)
                except Exception:
                    pass
            if self.tray:
                try:
                    self.tray.remove()
                except Exception:
                    pass
                self.tray = None
            if running:
                try:
                    self.stop()
                except Exception as e:
                    self._log(f"停止时出错: {e}", "err")
                    try:
                        if self.session.proc is not None:
                            self.session.proc.kill()
                    except Exception:
                        pass
        finally:
            self._quitting = True
            self.session.cleanup()
            try:
                self._save_window_state()   # 记下窗体大小和分隔线位置
            except Exception as e:
                self._log(f"保存窗口大小失败: {e}", "err")
            try:
                self.root.destroy()
            except Exception:
                pass

    # ------------------------------------------------------------------ 输出
    def _set_status(self, text, color):
        """状态灯 + 文字。

        color 是语义名("ok"/"warn"/"err"/"muted"), 实际颜色由当前配色决定,
        换主题时不用改这里。
        """
        self._status_color = color
        self.status_text.configure(text=text)
        self.status_lamp.configure(foreground=self.theme.semantic(color))

    def _log(self, text, tag=None):
        self.logbuf.add(text, tag)

    def clear_log(self):
        self.logbuf.clear()
        if self.log is not None:
            # 日志框刷过之后是 disabled 的, 直接 delete 会抛 TclError(按钮等于没用)
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")

    # ------------------------------------------------------------------ 日志窗口
    def show_log_window(self):
        """打开(或叫醒)日志窗口; 关掉再开, 之前的内容还在。"""
        if self.log_win is not None:
            try:
                self.log_win.deiconify()
                self.log_win.lift()
                self.log_win.focus_force()
                return
            except tk.TclError:
                self.log_win = None
                self.log = None
        win = tk.Toplevel(self.root)
        win.title("vt 日志")
        win.geometry("920x460")
        self._bind_titlebar(win)
        self.theme.paint_window(win)
        # 摆到主窗口右边一点, 别整个盖住主窗口
        try:
            self.root.update_idletasks()
            win.geometry(f"920x460+{self.root.winfo_x() + 60}+{self.root.winfo_y() + 80}")
        except tk.TclError:
            pass
        f = ttk.Frame(win, padding=6)
        f.pack(fill="both", expand=True)
        text = tk.Text(f, wrap="none", font=("Consolas", 9))
        sb = ttk.Scrollbar(f, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        win.protocol("WM_DELETE_WINDOW", self._close_log_window)
        self.log_win = win
        self.log = text
        self.theme.paint_text(text, {"err": "err", "warn": "warn", "dim": "muted"})
        self.logbuf.flushed = 0
        self._flush_log()      # 把历史补上(窗口之前关着的时候也有内容)

    def _close_log_window(self):
        if self.log_win is not None:
            try:
                self.log_win.destroy()
            except tk.TclError:
                pass
        self.log_win = None
        self.log = None

    def _flush_log(self):
        if self.log is None:
            return
        pending = self.logbuf.pending()
        if not pending:
            return
        self.log.configure(state="normal")
        for text, tag in pending:
            if text:
                self.log.insert("end", text + "\n", tag or ())
        self.logbuf.mark_flushed()
        self.log.see("end")
        self.log.configure(state="disabled")

    # ------------------------------------------------------------------ 中英对照
    def _on_pairs_click(self, event):
        """点英文那行 = 把那句英文复制到系统剪贴板。"""
        try:
            index = self.pairs.index(f"@{event.x},{event.y}")
        except Exception:
            return
        tag = self._pair_tag_at(index)
        if tag is None:
            # 点在行尾(最后一个字右边)时 index 落在文字之后, 往前一个字再找
            try:
                index = self.pairs.index(f"{index} - 1 chars")
            except Exception:
                return
            tag = self._pair_tag_at(index)
        if tag is None:
            return
        text = self.pair_model.text_for_tag(tag)
        if not text:
            return              # 还没翻译出来(占位行), 不复制
        if clipmod.copy_to_clipboard(text, self.root):
            self._flash_hint("已复制: " + text[:40])
        else:
            self._flash_hint("复制失败", err=True)

    def _pair_tag_at(self, index):
        """这个位置属于哪一句(英文行的 tag 名里带着轮次和句子 id)。"""
        for name in self.pairs.tag_names(index):
            if name.startswith("x") and "_" in name:
                return name
        return None

    def _pairs_write(self, fn):
        """Text 平时是 disabled 的(不让用户乱改), 写之前先放开。"""
        self.pairs.configure(state="normal")
        try:
            fn()
        finally:
            self.pairs.configure(state="disabled")

    def _pairs_line(self, text, tags=()):
        self.pairs.insert("end", text, tags)
        self.pairs.insert("end", "\n")

    def _pairs_block(self, e):
        """新加一条: 空行 + 中文一行 + 英文一行(英文没到先占位)。

        e 是 vt/pairs.py 的 Entry —— 配对逻辑在那儿, 这里只管画出来。
        """
        text = e.err if e.err else (e.en or "翻译中…")
        tags = ("en", e.xtag) if not e.err else ("en", e.xtag, "err")

        def ins():
            self._pairs_line("")                  # 条目之间空一行
            self._pairs_line(e.zh or "", ("zh", e.ztag))
            self._pairs_line(text, tags)
        self._pairs_write(ins)
        self.pairs.see("end")

    def _pairs_replace(self, tag, text, tags):
        """把带这个 tag 的那段文字换掉(原地改, 不另起一行)。"""
        ranges = self.pairs.tag_ranges(tag)

        def rep():
            if ranges:
                self.pairs.delete(ranges[0], ranges[1])
                self.pairs.insert(ranges[0], text, tags)
            else:
                self._pairs_line(text, tags)
        self._pairs_write(rep)
        self.pairs.see("end")

    def _flash_hint(self, text, err=False):
        self.hint_var.set(text)
        color = "err" if err else "ok"
        self.hint_label.configure(foreground=self.theme.semantic(color))
        if self._hint_job is not None:
            try:
                self.root.after_cancel(self._hint_job)
            except Exception:
                pass
        self._hint_job = self.root.after(2500, self._reset_hint)

    def _reset_hint(self):
        self._hint_job = None
        self.hint_var.set("点英文即可复制")
        self.hint_label.configure(foreground=self.theme.semantic("muted"))

    # ------------------------------------------------------------------ 事件通道
    def _on_event(self, obj):
        """吃一条结构化事件(见 vt/events.py), 把中英配对画到表里。

        配对逻辑在 vt/pairs.py(按句子 id 配), 这里只负责画。
        """
        kind = obj.get("t")
        uid = obj.get("id")
        if uid is None:
            return
        if kind == "zh":
            e, is_new = self.pair_model.apply_zh(uid, obj.get("zh", ""))
            if is_new:
                self._pairs_block(e)
            else:
                # 英文先到、中文后到: 原地补上中文, 别把已有的英文冲掉
                self._pairs_replace(e.ztag, e.zh, ("zh", e.ztag))
        elif kind == "en":
            e, is_new = self.pair_model.apply_en(uid, obj.get("en", ""), obj.get("err"))
            if is_new:
                self._pairs_block(e)
            else:
                # 抢话补播是同一个 id: 原地覆盖同一行
                text = e.err if e.err else e.en
                tags = ("en", e.xtag) if not e.err else ("en", e.xtag, "err")
                self._pairs_replace(e.xtag, text, tags)

    def _pump(self):
        """把子进程输出刷到日志框(定时调用)。"""
        if self._quitting:
            return
        try:
            for item in self.session.read_lines():
                tag = None
                low = item.lower()
                if "error" in low or "traceback" in low or "err " in low:
                    tag = "err"
                elif "warn" in low or "warning" in low:
                    tag = "warn"
                self._log(item, tag)
            # 子进程打印 "[mic]" = 模型/ASR/TTS 都加载完了, 这才算真的跑起来
            if self._starting and self.session.ready:
                self._starting = False
                self._set_status("运行中", "ok")
            # 光有子进程输出才刷是不够的: 启动时那几行(配置路径/Python/托盘就绪)
            # 会一直挂着刷不出来, 日志框看着是空的
            self._flush_log()
            # 后台线程(体检/启动 llama-server)的结果, 在界面线程里显示
            self._drain_bg()
            try:
                for obj in self.session.read_events():
                    self._on_event(obj)
            except Exception as e:
                # 别把异常吞了(不然事件读不出来也没人知道); 只报第一次, 免得刷屏
                if not self._evt_err_shown:
                    self._evt_err_shown = True
                    self._log(f"读事件文件出错: {e}", "err")
            # 子进程退了(它的 stdout 收到 EOF), 事件文件这时候才没人写了, 可以收掉
            code, exited = self.session.take_exit()
            if exited:
                if self._starting:
                    # 还没到"运行中"就退了: 启动失败(别装作空闲)
                    self._starting = False
                    self._set_status("启动失败", "err")
                else:
                    self._set_status("空闲", "muted")
                self._log(f"—— 进程退出 (code={code}) ——", "dim")
                self.session.cleanup()
        finally:
            # 重排一定要放在 finally 里: 上面任何一步抛异常, 都不能让日志和
            # 事件通道悄悄停摆(界面看着一切正常, 其实什么都不更新了)
            try:
                if not self._quitting:
                    self.root.after(120, self._pump)
            except tk.TclError:
                pass


def main(config_path=None):
    root = tk.Tk()
    app = App(root, config_path=config_path)
    root.mainloop()
