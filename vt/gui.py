"""vt 的图形界面: 一个窗口管住"选参数 -> 启停 -> 看日志"。

实现要点:
- 核心链路不动: 界面只是拼出 poc.py 的命令行, 用子进程跑(音频/声卡/模型都在那边,
  崩了也不拖死窗口), 日志实时读回来显示。
- 停止用 CTRL_BREAK: poc.py 已有 KeyboardInterrupt 清理路径(会收掉 crispasr),
  所以先温和停, 几秒不退再 terminate/kill 兜底。
- 配置(设备/后端/参数)落盘到 config.toml, 下次打开沿用上次。
"""
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import clipboard as clipmod
from . import config as cfgmod
from . import doctor as doc

try:                      # 托盘只在 Windows 上有; 其它平台直接没有这个功能
    from . import tray as traymod
except Exception:         # pragma: no cover
    traymod = None

ROOT = cfgmod.ROOT

LEVEL_COLOR = {doc.OK: "#1a7f37", doc.WARN: "#9a6700", doc.ERROR: "#cf222e"}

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
        self.vars = {}
        self.proc = None
        self.stop_file = None
        self._ready = False
        self._suspend = False        # 程序化改变量时不要触发自动保存
        self._autosave_job = None
        self._quitting = False
        self._quit_started = False   # 退出流程已经在跑(别再来一遍)
        self._stopping = False       # 停止流程已经在跑
        self.tray = None
        self.log_q = queue.Queue()
        self.log_hist = []          # 全部日志行 [(文本, 标签)], 窗口关掉也不丢
        self.log_flushed = 0        # 已经刷进日志窗口的行数
        self.log = None             # 日志窗口里的 Text(窗口没开时是 None)
        self.log_win = None         # 日志窗口(Toplevel)
        self.pairs = None             # 中英对照(Text, 自己按宽度折行)
        # 按 tag 名存英文文本(复制用): tag 名带轮次, 上一轮的行也还能点开复制
        self._pair_en = {}           # 英文行的 tag 名 -> 英文文本
        self._pair_tag = {}          # poc 的句子 id -> 英文行的 tag 名
        self._pair_zh_tag = {}       # poc 的句子 id -> 中文行的 tag 名
        self._pair_epoch = 0         # 第几轮运行(多轮的行 id 要不撞)
        self.event_path = None      # 子进程写事件的文件
        self._evt_pos = 0           # 事件文件读到哪了
        self._evt_buf = b""         # 半行(等下一段读完)
        self._evt_err_shown = False  # 事件读失败只报一次
        self._hint_job = None       # 提示文字的复位定时器

        self._build()
        self._load_into_form()
        self._restore_window_state()      # 上次退出时的窗体大小/分隔线位置
        self.refresh_devices(quiet=True)   # 自动填好设备下拉框(失败就静默)
        self._watch_vars()                 # 界面改了自动存盘
        self._setup_tray()
        self._set_status("空闲", "gray")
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
        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)

        ttk.Style(self.root).configure("hint.TLabel", foreground="#57606a")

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
        self.pairs.tag_config("zh", foreground="#1f2328", spacing1=6)
        self.pairs.tag_config("en", foreground="#0969da", lmargin1=14)
        self.pairs.tag_config("err", foreground="#cf222e")
        self.pairs.bind("<Button-1>", self._on_pairs_click)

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
        cfg = self.collect()
        self._log("—— Doctor ——")
        try:
            checks = doc.run_checks(cfg)
        except Exception as e:
            self._log(f"预检异常: {e}", "err")
            return
        for c in checks:
            self._log(f"[{doc.LEVEL_LABEL[c.level]}] {c.name}: {c.detail}",
                      None if c.level == doc.OK else c.level)
            if c.hint and c.level != doc.OK:
                self._log(f"        -> {c.hint}", "warn")

    def start_llama(self):
        cfg = self.collect()
        self._log("正在拉起 llama-server …")
        ok, detail = __import__("vt.llamactl", fromlist=["llamactl"]).start_llama(cfg)
        self._log(("OK   " if ok else "ERR  ") + detail, None if ok else "err")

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
        if self.proc and self.proc.poll() is None:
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

        ns = cfgmod.build_args(cfg)
        argv = [cfgmod.python_exe(), "-u", os.path.join(ROOT, "poc.py")] + cfgmod.args_to_cli(ns)[1:]
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        # 停止信号文件: poc.py 看到它出现就走正常清理路径
        self.stop_file = os.path.join(tempfile.gettempdir(),
                                      f"vt_stop_{os.getpid()}_{int(time.time())}.flag")
        try:
            if os.path.exists(self.stop_file):
                os.remove(self.stop_file)
        except OSError:
            pass
        env["VT_STOP_FILE"] = self.stop_file
        # 事件文件: poc.py 把"这句中文/这句英文"写成 JSONL, 界面按 id 配对
        self.event_path = os.path.join(tempfile.gettempdir(),
                                       f"vt_events_{os.getpid()}_{int(time.time())}.jsonl")
        try:
            if os.path.exists(self.event_path):
                os.remove(self.event_path)
        except OSError:
            pass
        self._evt_pos = 0
        self._evt_buf = b""
        self._pair_epoch += 1
        self._pair_tag = {}          # 句子 id 重新从 1 开始
        self._pair_zh_tag = {}
        # _pair_en 不清: 上一轮的行还留在列表里, 得还能点开复制
        argv += ["--event-file", self.event_path]
        self._ready = False
        self._log("启动: " + " ".join(argv))
        try:
            self.proc = subprocess.Popen(
                argv, cwd=ROOT, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except OSError as e:
            self._log(f"启动失败: {e}", "err")
            messagebox.showerror("启动失败", str(e))
            return
        self._set_status("运行中", "#1a7f37")
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        proc = self.proc
        try:
            for line in proc.stdout:
                self.log_q.put(line.rstrip("\n"))
        except Exception:
            pass
        finally:
            self.log_q.put(None)

    def _wait_proc(self, proc, seconds):
        """等子进程退出; 期间照样刷界面(不然窗口会僵住几十秒不能动)。"""
        end = time.time() + seconds
        while time.time() < end:
            if proc.poll() is not None:
                return True
            try:
                self.root.update()
            except tk.TclError:
                return proc.poll() is not None
            time.sleep(0.05)
        return proc.poll() is not None

    def stop(self):
        if self._stopping:
            return                      # 已经在停了, 别再来一遍
        proc = self.proc
        stop_file = self.stop_file
        if not proc or proc.poll() is not None:
            self._set_status("空闲", "gray")
            if stop_file:
                try:
                    os.remove(stop_file)
                except OSError:
                    pass
                self.stop_file = None
            return
        self._stopping = True
        self._log("停止中 …", "warn")
        # 启动阶段(model/ASR 还在加载, 十几秒)停止要多等: poc.py 得先加载完
        # 才会去看停止信号, 之后才能走正常清理
        wait = 5 if self._ready else 25
        try:
            # 1) 优雅: 写停止信号文件, 让 poc.py 走 finally 清理(收 crispasr/声卡)
            if stop_file:
                try:
                    with open(stop_file, "w") as f:
                        f.write("stop")
                except OSError as e:
                    self._log(f"写停止信号失败: {e}", "warn")
            if not self._ready:
                self._log("还在初始化, 等它加载完再停(最多 %ds)" % wait, "warn")
            if self._wait_proc(proc, wait):
                self._set_status("空闲", "gray")
                self._log(f"已退出 (code={proc.returncode})")
                return
            # 2) 兜底: CTRL_BREAK, 再不行 terminate / kill
            self._log(f"没在 {wait}s 内退出, 发 CTRL_BREAK", "warn")
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                pass
            if self._wait_proc(proc, 3):
                self._set_status("空闲", "gray")
                self._log(f"已退出 (code={proc.returncode})")
                return
            self._log("还是没退, 强制结束", "warn")
            try:
                proc.terminate()
            except OSError:
                pass
            if not self._wait_proc(proc, 3):
                try:
                    proc.kill()
                except OSError:
                    pass
            self._set_status("空闲", "gray")
        finally:
            self._stopping = False
            if stop_file:
                try:
                    os.remove(stop_file)
                except OSError:
                    pass
                self.stop_file = None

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
            if self.proc and self.proc.poll() is None:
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
        停止信号文件让 poc.py 自己收尾(收 crispasr / 释放声卡)。

        任何一步出错都还是要关掉窗口, 并且不能把子进程留在后台跑着。
        """
        running = self.proc is not None and self.proc.poll() is None
        if self._quit_started:
            return                      # 退出流程已经在跑, 别再来一遍
        self._quit_started = True
        try:
            if running:
                self._set_status("正在退出 …", LEVEL_COLOR[doc.WARN])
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
                        self.proc.kill()
                    except Exception:
                        pass
        finally:
            self._quitting = True
            self._cleanup_event_file()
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
        self.status_text.configure(text=text)
        self.status_lamp.configure(foreground=color)

    def _log(self, text, tag=None):
        self.log_hist.append((text, tag))
        if len(self.log_hist) > 5000:
            del self.log_hist[:1000]
            self.log_flushed = max(0, self.log_flushed - 1000)

    def clear_log(self):
        self.log_hist = []
        self.log_flushed = 0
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
        text.tag_config("err", foreground="#cf222e")
        text.tag_config("warn", foreground="#9a6700")
        text.tag_config("dim", foreground="#57606a")
        win.protocol("WM_DELETE_WINDOW", self._close_log_window)
        self.log_win = win
        self.log = text
        self.log_flushed = 0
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
        if self.log_flushed >= len(self.log_hist):
            return
        self.log.configure(state="normal")
        for text, tag in self.log_hist[self.log_flushed:]:
            if text:
                self.log.insert("end", text + "\n", tag or ())
        self.log_flushed = len(self.log_hist)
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
        text = self._pair_en.get(tag, "")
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

    def _pairs_add(self, uid, zh, en=""):
        """新增一句: 中文一行 + 英文一行(英文没到先占位)。"""
        if uid in self._pair_tag:
            # 已经有这条了(英文先到): 只补没补上的那部分, 别把已有的英文冲掉
            if zh:
                self._pairs_set_zh(uid, zh)
            if en:
                self._pairs_set_en(uid, en)
            return
        xtag = f"x{self._pair_epoch}_{uid}"
        ztag = f"z{self._pair_epoch}_{uid}"
        self._pair_tag[uid] = xtag
        self._pair_zh_tag[uid] = ztag
        self._pair_en[xtag] = en

        def ins():
            self._pairs_line("")                  # 条目之间空一行
            self._pairs_line(zh or "", ("zh", ztag))
            self._pairs_line(en or "翻译中…", ("en", xtag))
        self._pairs_write(ins)
        self.pairs.see("end")

    def _pairs_set_zh(self, uid, zh):
        """中文回填(正常是中文先到, 这条是给"英文先到"兜底用的)。"""
        ztag = self._pair_zh_tag.get(uid)
        if ztag is None:
            return
        self._pairs_replace(ztag, zh, ("zh", ztag))

    def _pairs_set_en(self, uid, en, err=None):
        """英文回填: 找到那一行原地替换(抢话补播是同一个 id, 覆盖同一行)。"""
        xtag = self._pair_tag.get(uid)
        if xtag is None:
            self._pairs_add(uid, "", en)      # 没等到中文事件, 补一条
            return
        self._pair_en[xtag] = en
        text = err if err else en
        tags = ("en", xtag) if not err else ("en", xtag, "err")
        self._pairs_replace(xtag, text, tags)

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
        color = "#cf222e" if err else "#1a7f37"
        self.hint_label.configure(foreground=color)
        if self._hint_job is not None:
            try:
                self.root.after_cancel(self._hint_job)
            except Exception:
                pass
        self._hint_job = self.root.after(2500, self._reset_hint)

    def _reset_hint(self):
        self._hint_job = None
        self.hint_var.set("点英文即可复制")
        self.hint_label.configure(foreground="#57606a")

    # ------------------------------------------------------------------ 事件通道
    def _drain_events(self):
        """读子进程写的事件文件(一行一个 JSON), 把中英配对到表里。"""
        if not self.event_path:
            return
        try:
            with open(self.event_path, "rb") as f:
                f.seek(self._evt_pos)
                data = f.read()
                self._evt_pos = f.tell()
        except OSError:
            return
        if not data:
            return
        self._evt_buf += data
        while b"\n" in self._evt_buf:
            line, self._evt_buf = self._evt_buf.split(b"\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            self._on_event(obj)

    def _on_event(self, obj):
        kind = obj.get("t")
        uid = obj.get("id")
        if uid is None:
            return
        if kind == "zh":
            self._pairs_add(uid, obj.get("zh", ""))
        elif kind == "en":
            self._pairs_set_en(uid, obj.get("en", ""), obj.get("err"))

    def _pump(self):
        """把子进程输出刷到日志框(定时调用)。"""
        if self._quitting:
            return
        while True:
            try:
                item = self.log_q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                code = self.proc.poll() if self.proc else None
                self._set_status("空闲", "gray")
                self._log(f"—— 进程退出 (code={code}) ——", "dim")
                self.proc = None
                break
            tag = None
            low = item.lower()
            if item.startswith("[mic]"):
                # 过了初始化(模型/ASR 都起来了), 之后停止就不用久等
                self._ready = True
            if "error" in low or "traceback" in low or "err " in low:
                tag = "err"
            elif "warn" in low or "warning" in low:
                tag = "warn"
            self._log(item, tag)
        # 光有子进程输出才刷是不够的: 启动时那几行(配置路径/Python/托盘就绪)
        # 会一直挂着刷不出来, 日志框看着是空的
        self._flush_log()
        try:
            self._drain_events()
        except Exception as e:
            # 别把异常吞了(不然事件读不出来也没人知道); 只报第一次, 免得刷屏
            if not self._evt_err_shown:
                self._evt_err_shown = True
                self._log(f"读事件文件出错: {e}", "err")
        # 子进程退了(它的 stdout 收到 EOF), 事件文件这时候才没人写了, 可以收掉
        if self.proc is None:
            self._cleanup_event_file()
        self.root.after(120, self._pump)

    def _cleanup_event_file(self):
        if not self.event_path:
            return
        try:
            os.remove(self.event_path)
        except OSError:
            pass
        self.event_path = None


def main():
    root = tk.Tk()
    app = App(root)
    root.mainloop()
