"""界面配色: 一套亮色、一套暗色, 随时能切。

以前颜色散在 gui.py 里(十几个十六进制值硬编码), 要加暗色就得满仓库找。
这里把两套配色集中起来, 切换的时候统一刷一遍 ttk 样式和 tk.Text 的颜色。

用:
    th = thememod.Theme("dark")                  # 或 thememod.resolve("system")
    th.apply(root)                               # 设 ttk 主题 + 样式
    th.paint_text(text_widget, {"err": "err"})    # 给 tk.Text 上色

约定:
- 配色值是十六进制字符串, 直接能给 Tk 用;
- 语义名(ok/warn/err/muted/accent/fg/bg...)和实际颜色分开, 换配色时
  代码里不用改颜色名, 只改这张表;
- 亮色用系统原生的 vista 主题(Windows 默认外观, 和以前一模一样),
  暗色用 clam 主题再逐个控件改色 —— vista 不允许改背景色, 想上暗色只能换 clam。
"""
import sys

# 语义名 -> 颜色。亮色这套是 GitHub 的配色, 和 gui.py 原来硬编码的一致。
LIGHT = {
    "bg": "#ffffff",
    "fg": "#1f2328",
    "muted": "#57606a",
    "accent": "#0969da",
    "ok": "#1a7f37",
    "warn": "#9a6700",
    "err": "#cf222e",
    "text_bg": "#ffffff",
    "text_fg": "#1f2328",
    "sel_bg": "#b6d7ff",
    "sel_fg": "#1f2328",
    "insert": "#1f2328",
    "entry_bg": "#ffffff",
    "entry_fg": "#1f2328",
    "border": "#d0d7de",
    "btn_bg": "#f6f8fa",
    "btn_hi": "#eaeef2",
    "thumb": "#c9d1d9",
    "trough": "#f0f2f4",
    # 窗口本身(Tk/Toplevel)的底色: 亮色用系统色, 跟着系统主题走
    "win_bg": "SystemButtonFace",
}

# 暗色这套是 GitHub Dark 的配色。
DARK = {
    "bg": "#0d1117",
    "fg": "#e6edf3",
    "muted": "#8b949e",
    "accent": "#58a6ff",
    "ok": "#3fb950",
    "warn": "#d29922",
    "err": "#f85149",
    "text_bg": "#0d1117",
    "text_fg": "#e6edf3",
    "sel_bg": "#264f78",
    "sel_fg": "#ffffff",
    "insert": "#e6edf3",
    "entry_bg": "#161b22",
    "entry_fg": "#e6edf3",
    "border": "#30363d",
    "btn_bg": "#21262d",
    "btn_hi": "#30363d",
    "thumb": "#30363d",
    "trough": "#161b22",
    "win_bg": "#0d1117",
}

PALETTES = {"light": LIGHT, "dark": DARK}

# 标题栏/边框是 Windows 自己画的(DWM), 不是 Tk 画的, ttk 样式管不到。
# DWMWA_USE_IMMERSIVE_DARK_MODE = 20, 告诉系统「这个窗口用暗色画标题栏」。
# 只在 Windows 2004(19041)以后有效; 更早的用 19。设了不生效也不影响别的。
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19

# 改完属性得让系统把标题栏重画一遍, 不然要等窗口被激活才变暗。
# SetWindowPos 的 FRAMECHANGED 让系统重算非客户区(标题栏+边框);
# RedrawWindow 的 RDW_FRAME 才是「连非客户区一起重画」—— 少了它系统只
# 重画客户区, 标题栏那条一直白着, 少这两个标志就前功尽弃。
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_FRAMECHANGED = 0x0020
_RDW_INVALIDATE = 0x0001
_RDW_ERASE = 0x0004
_RDW_FRAME = 0x0400
_RDW_UPDATENOW = 0x0100

# 界面上的显示名 -> 存进配置里的值
CHOICES = [("浅色", "light"), ("深色", "dark"), ("跟随系统", "system")]
LABEL_TO_VALUE = {label: value for label, value in CHOICES}
VALUE_TO_LABEL = {value: label for label, value in CHOICES}


def system_is_dark():
    """Windows 系统是不是深色模式。

    读注册表 Personalize\\AppsUseLightTheme: 1 = 浅色, 0 = 深色。
    读不到(不是 Windows / 权限不够 / 值不存在)就当浅色, 不给用户添堵。
    """
    if sys.platform != "win32":
        return False
    try:
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            val, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
        return int(val) == 0
    except Exception:
        return False


def _hwnd_of(window):
    """拿 Tk 窗口对应的 Windows 窗口句柄(带标题栏那个外壳)。

    Tk 在 Windows 上会套一层外壳窗口: 真正的标题栏/边框画在外壳上,
    Tk 控件画在里面的子窗口上。要改标题栏颜色得找外壳。
    """
    if window is None:
        return None
    try:
        frame = window.wm_frame()
    except Exception:
        return None
    try:
        return int(frame, 16)
    except (TypeError, ValueError):
        return None


# 正在改标题栏的窗口。改的过程中系统会发 <Map> 事件(Maximize/Restore 都会),
# 界面那边收到就会又来改一次 —— 不挡住就成死循环了。
_titlebar_busy = set()


def _refresh_caption(window):
    """逼 DWM 把标题栏重画一遍。

    光设属性不管用 —— 系统手上那张标题栏还是上次画的, 得让它重画
    一次才会换成新颜色。改一下窗口大小再改回来, 系统就得重画。

    这一步用户基本看不出来(就宽了 1 个像素又缩回去), 但标题栏确实
    跟着换了颜色。

    窗口最大化的时候改不了大小, 这招用不上, 干脆不动它 —— 免得
    为了换个标题栏颜色把用户的窗口换来换去(会一直闪)。
    """
    try:
        if window.state() == "zoomed":
            return
        w = window.winfo_width()
        h = window.winfo_height()
        if w < 10 or h < 10:
            # 窗口还没定下大小(刚创建的时候), 别乱改
            return
        window.geometry(f"{w + 1}x{h}")
        window.update_idletasks()
        window.geometry(f"{w}x{h}")
        window.update_idletasks()
    except Exception:
        pass


def set_titlebar_dark(window, on=True, refresh=True):
    """让 Windows 把这个窗口的标题栏/边框画成暗色(on=False 换回浅色)。

    标题栏和边框是 DWM 画的, 和 ttk 主题是两套东西 —— 界面配色改了,
    标题栏还是系统默认的浅色, 得单独跟系统说一声。

    refresh=False 时只设属性、不去逼系统重画。窗口刚显示出来(<Map>)的
    时候不能直接逼 —— 那会儿窗口还在被系统摆弄, 改它大小会出问题。

    深色模式(DWMWA_USE_IMMERSIVE_DARK_MODE)只在 Windows 10 2004 以后
    有效; 老版本再试一次旧属性号。都不是 Windows 或者调用失败就安静
    跳过 —— 顶多多一条白边, 不该因此让程序起不来。
    """
    if sys.platform != "win32":
        return False
    hwnd = _hwnd_of(window)
    if not hwnd:
        return False
    key = id(window)
    if key in _titlebar_busy:
        return False       # 已经在改了, 别再进一次
    try:
        import ctypes
        import ctypes.wintypes as wt
        dwmapi = ctypes.windll.dwmapi
        user32 = ctypes.windll.user32
    except Exception:
        return False

    def set_dark(value):
        v = ctypes.c_int(1 if value else 0)
        for attr in (_DWMWA_USE_IMMERSIVE_DARK_MODE,
                     _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            try:
                hr = dwmapi.DwmSetWindowAttribute(
                    wt.HWND(hwnd), ctypes.c_uint(attr),
                    ctypes.byref(v), ctypes.sizeof(v))
            except Exception:
                continue
            if hr == 0:
                return True
        return False

    _titlebar_busy.add(key)
    try:
        if not set_dark(on):
            return False
        # 让系统重画非客户区(标题栏+边框)
        try:
            user32.SetWindowPos(wt.HWND(hwnd), 0, 0, 0, 0, 0,
                                _SWP_FRAMECHANGED | _SWP_NOMOVE |
                                _SWP_NOSIZE | _SWP_NOZORDER)
            user32.RedrawWindow(wt.HWND(hwnd), None, None,
                                _RDW_INVALIDATE | _RDW_ERASE |
                                _RDW_FRAME | _RDW_UPDATENOW)
            dwmapi.DwmFlush()
        except Exception:
            pass
        if refresh:
            _refresh_caption(window)
        return True
    finally:
        _titlebar_busy.discard(key)


def resolve(name):
    """配置里存的名字 -> 实际用的配色名(light/dark)。

    "system" 跟着系统, 别的名字不认识就退回亮色。
    """
    name = (name or "").strip().lower()
    if name == "system":
        return "dark" if system_is_dark() else "light"
    return name if name in PALETTES else "light"


def _native_theme(style):
    """系统原生主题的名字(Windows 上是 vista)。没有就用 clam 兜底。"""
    try:
        names = list(style.theme_names())
    except Exception:
        names = []
    for name in ("vista", "winnative", "xpnative", "default"):
        if name in names:
            return name
    return "clam"


def _iter_widgets(widget, class_name, out=None):
    """递归找出 widget 底下所有 class 名等于 class_name 的控件。"""
    if out is None:
        out = []
    try:
        kids = widget.winfo_children()
    except Exception:
        return out
    for kid in kids:
        try:
            if kid.winfo_class() == class_name:
                out.append(kid)
        except Exception:
            pass
        _iter_widgets(kid, class_name, out)
    return out


def _iter_listboxes(tk, path):
    """找出某个 Tk 路径底下 class 是 Listbox 的控件(返回路径字符串)。"""
    out = []
    try:
        kids = tk.call("winfo", "children", path)
    except Exception:
        return out
    for kid in kids:
        try:
            if tk.call("winfo", "class", kid) == "Listbox":
                out.append(kid)
        except Exception:
            pass
        out.extend(_iter_listboxes(tk, kid))
    return out


class Theme:
    """一套配色。名字是 light / dark。

    同一个实例可以来回切(改名字再 apply), 这样才知道切深色之前用的是哪个
    系统主题, 切回来能原样还原。
    """

    def __init__(self, name="light"):
        self.name = "light"
        self.c = dict(PALETTES["light"])
        self._prev_theme = None      # 切到深色之前用的系统主题
        self.set_name(name)

    def set_name(self, name):
        name = name if name in PALETTES else "light"
        self.name = name
        self.c = dict(PALETTES[name])
        return self

    @property
    def dark(self):
        return self.name == "dark"

    def __getitem__(self, key):
        # 没配到的键给个中性色, 免得界面某个角落变成默认黑
        return self.c.get(key, self.c["fg"])

    def semantic(self, token):
        """把 'ok'/'warn'/'muted' 这种词翻成颜色; 不是词就当颜色本身。"""
        return self.c.get(token, token)

    # ------------------------------------------------------------------ ttk
    def apply(self, root):
        """把这一套配色刷到 root 上的所有 ttk 控件。"""
        import tkinter.ttk as ttk
        style = ttk.Style(root)
        if self.dark:
            # vista 不让改背景色, 上暗色只能换 clam(外观和 vista 略有差别)
            cur = style.theme_use()
            if cur != "clam":
                self._prev_theme = cur
            self._use_theme(style, "clam")
            self._configure_dark(style, root)
        else:
            # 亮色: 回到系统原生主题(vista 是 Windows 的默认外观),
            # 之前切到深色时用的哪个主题, 切回来就用哪个
            target = self._prev_theme or _native_theme(style)
            self._use_theme(style, target)
            self._configure_light(style, root)
        return style

    @staticmethod
    def _use_theme(style, name):
        try:
            style.theme_use(name)
        except Exception:
            # 别的平台上可能没有这个主题, 退回 clam(clam 哪儿都有)
            try:
                style.theme_use("clam")
            except Exception:
                pass

    def _configure_light(self, style, root):
        """亮色。

        不用改 ttk 的配色: vista 主题自己就是系统原生外观, 和以前一样。
        只需要把 hint 标签调灰。
        """
        c = self.c
        style.configure("hint.TLabel", foreground=c["muted"])

    def _configure_dark(self, style, root):
        c = self.c
        style.configure(".",
                        background=c["bg"], foreground=c["fg"],
                        fieldbackground=c["entry_bg"],
                        bordercolor=c["border"], darkcolor=c["border"],
                        lightcolor=c["border"], insertcolor=c["insert"],
                        troughcolor=c["trough"],
                        selectbackground=c["sel_bg"], selectforeground=c["sel_fg"])
        style.configure("TFrame", background=c["bg"])
        style.configure("TLabel", background=c["bg"], foreground=c["fg"])
        style.configure("hint.TLabel", background=c["bg"], foreground=c["muted"])
        style.configure("TButton", background=c["btn_bg"], foreground=c["fg"],
                        bordercolor=c["border"], darkcolor=c["border"],
                        lightcolor=c["border"], focuscolor=c["btn_bg"],
                        relief="flat", padding=(6, 3))
        style.map("TButton",
                  background=[("active", c["btn_hi"]), ("disabled", c["trough"])],
                  foreground=[("disabled", c["muted"])])
        style.configure("TCheckbutton", background=c["bg"], foreground=c["fg"])
        style.map("TCheckbutton",
                  background=[("active", c["bg"])],
                  foreground=[("disabled", c["muted"])])
        style.configure("TEntry", fieldbackground=c["entry_bg"], foreground=c["entry_fg"],
                        insertcolor=c["insert"], bordercolor=c["border"],
                        darkcolor=c["border"], lightcolor=c["border"])
        style.configure("TCombobox", fieldbackground=c["entry_bg"], foreground=c["entry_fg"],
                        insertcolor=c["insert"], bordercolor=c["border"],
                        darkcolor=c["border"], lightcolor=c["border"],
                        arrowcolor=c["fg"], selectbackground=c["entry_bg"],
                        selectforeground=c["entry_fg"])
        style.map("TCombobox",
                  fieldbackground=[("readonly", c["entry_bg"])],
                  foreground=[("readonly", c["entry_fg"]), ("disabled", c["muted"])],
                  arrowcolor=[("disabled", c["muted"])])
        style.configure("TSeparator", background=c["border"])
        style.configure("TNotebook", background=c["bg"], bordercolor=c["border"])
        style.configure("TNotebook.Tab", background=c["trough"], foreground=c["fg"],
                        bordercolor=c["border"])
        style.map("TNotebook.Tab",
                  background=[("selected", c["bg"])],
                  foreground=[("selected", c["fg"])])
        style.configure("TPanedwindow", background=c["bg"])
        # 滚动条: TScrollbar 是底子, 竖/横两个具体样式都得配 —— 只配竖的,
        # 横向的槽还会留着 clam 的默认灰
        for name in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(name, background=c["thumb"], troughcolor=c["trough"],
                            bordercolor=c["trough"], darkcolor=c["thumb"],
                            lightcolor=c["thumb"], arrowcolor=c["fg"])
            # 控件没内容时滚动条是 disabled 状态, ttk 会拿 clam 的默认色,
            # 不给 disabled 也映射一份就会留下一条灰杠
            style.map(name,
                      background=[("disabled", c["thumb"])],
                      troughcolor=[("disabled", c["trough"])],
                      bordercolor=[("disabled", c["trough"])],
                      darkcolor=[("disabled", c["thumb"])],
                      lightcolor=[("disabled", c["thumb"])],
                      arrowcolor=[("disabled", c["muted"])])

    # ------------------------------------------------------------------ 窗口
    def paint_window(self, window):
        """设置窗口本身的背景(Tk/Toplevel 的 background 不归 ttk 管, 得单独设)。

        顺带把标题栏/边框也切成暗色: 那是 Windows 画的, 和 ttk 是两套东西。
        """
        if window is None:
            return
        try:
            window.configure(bg=self.c["win_bg"])
        except Exception:
            pass
        set_titlebar_dark(window, self.dark)

    # ------------------------------------------------------------ 下拉列表
    def _listbox_colors(self):
        """下拉列表用的颜色。亮色回系统默认(和以前一模一样), 暗色用暗色那套。"""
        if self.dark:
            c = self.c
            return (c["entry_bg"], c["entry_fg"], c["sel_bg"], c["sel_fg"],
                    c["border"], c["accent"])
        # 亮色下原来就是系统默认色, 换回去
        return ("SystemWindow", "SystemButtonText", "SystemHighlight",
                "SystemHighlightText", "SystemButtonFace", "SystemHighlight")

    def paint_comboboxes(self, root):
        """给 ttk.Combobox 的下拉列表上色。

        ttk 的下拉不是 ttk 控件, 是 ttk 内部建的一个经典 Tk listbox, 藏在
        combobox 的 popdown 窗口里 —— 样式表管不到它, option_add 也匹配不上
        (它建出来的时候 option_add 已经过去了), 只能自己找到它 configure。
        """
        if root is None:
            return
        bg, fg, sel_bg, sel_fg, border, accent = self._listbox_colors()
        for cb in _iter_widgets(root, "TCombobox"):
            try:
                # 这个调用会顺带把下拉窗口建出来(平时是第一次展开才建)
                popdown = cb.tk.call("ttk::combobox::PopdownWindow", cb._w)
            except Exception:
                continue
            try:
                cb.tk.call(popdown, "configure", "-background", self.c["win_bg"])
            except Exception:
                pass
            for lb in _iter_listboxes(cb.tk, popdown):
                try:
                    cb.tk.call(lb, "configure",
                               "-background", bg,
                               "-foreground", fg,
                               "-selectbackground", sel_bg,
                               "-selectforeground", sel_fg,
                               "-highlightbackground", border,
                               "-highlightcolor", accent)
                except Exception:
                    pass

    # --------------------------------------------------------------- tk.Text
    def paint_text(self, widget, tags=None):
        """给 tk.Text 上色。

        tags: {标签名: 语义名}, 比如 {"err": "err", "dim": "muted"}。
        只改颜色, 标签原来的缩进/间距不受影响。
        """
        if widget is None:
            return
        c = self.c
        try:
            widget.configure(bg=c["text_bg"], fg=c["text_fg"],
                             insertbackground=c["insert"],
                             selectbackground=c["sel_bg"],
                             selectforeground=c["sel_fg"],
                             highlightbackground=c["border"],
                             highlightcolor=c["accent"])
        except Exception:
            return
        for tag, key in (tags or {}).items():
            try:
                widget.tag_config(tag, foreground=self.c.get(key, key))
            except Exception:
                pass
