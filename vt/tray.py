"""Windows 系统托盘图标: 用 ctypes 直接调 Win32, 不引第三方依赖。

要点:
- 用 message-only 窗口(HWND_MESSAGE)接托盘回调消息, 不会在任务栏留窗口;
- Tk 的事件循环会 PeekMessage/DispatchMessage 线程队列里的所有消息, 所以这个
  窗口的 WNDPROC 能被调到; 但 Tk 空闲时会阻塞等待, 因此需要一个心跳定时器
  (root.after) 把它唤醒, 否则托盘点击收不到 —— 见 gui.py 里的 _tray_poll;
- 菜单用 TPM_RETURNCMD, TrackPopupMenu 立即返回命令号, 不阻塞 Tk 循环;
- 只能靠 ctypes 的原因: 本机没有 pywin32, 也不想为了个图标装 pystray。
"""
import ctypes
import os
from ctypes import wintypes

ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "vt.ico")

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

WM_NCCREATE = 0x0081
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_CONTEXTMENU = 0x007B
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_USER = 0x0400
WM_APP = 0x8000
WM_TRAY = WM_APP + 1

# NOTIFYICON_VERSION_4 下 shell 额外会发这些通知
NIN_SELECT = WM_USER + 0        # 鼠标选中后按回车 = "激活" 这个图标
NIN_KEYSELECT = WM_USER + 1

NIM_ADD, NIM_DELETE, NIM_SETVERSION = 0, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
NIF_SHOWTIP = 0x80               # v4 之后默认不显示系统提示气泡, 想显示得显式要
NOTIFYICON_VERSION_4 = 4

TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800

IDI_APPLICATION = "IDI_APPLICATION"      # 按资源名传(等价于 MAKEINTRESOURCE(32512))
IDC_ARROW = "IDC_ARROW"
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
HWND_MESSAGE = wintypes.HWND(-3)

CMD_OPEN = 1001
CMD_TOGGLE = 1002
CMD_QUIT = 1003


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wintypes.HWND, wintypes.UINT,
                              wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


user32.RegisterClassW.restype = wintypes.ATOM
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadImageW.restype = wintypes.HICON
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t,
                               wintypes.LPCWSTR]
user32.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                    wintypes.LPCVOID]
user32.TrackPopupMenuEx.restype = wintypes.UINT
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.GetMenuItemCount.argtypes = [wintypes.HMENU]
user32.GetMenuItemCount.restype = ctypes.c_int
user32.DefWindowProcW.restype = ctypes.c_longlong
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                  wintypes.LPARAM]
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
shell32.Shell_NotifyIconGetRect.argtypes = [ctypes.POINTER(NOTIFYICONDATAW),
                                           ctypes.POINTER(RECT)]
shell32.Shell_NotifyIconGetRect.restype = wintypes.BOOL


class Tray:
    """托盘图标。命令通过 on_command(cmd) 回调交给上层处理。"""

    def __init__(self, tip="vt", on_command=None):
        self.tip = tip
        self.on_command = on_command
        self.hwnd = None
        self._nid = None
        self._icon = None
        self._own_icon = False
        self._cmds = []           # 待处理的命令(队列, 免得后一条把前一条盖掉)
        # 窗口类名要每个实例唯一: 同名类只能注册一次, 第二次 RegisterClassW
        # 会被忽略, 于是新窗口还是跑老实例的 WNDPROC, 命令就发到别人那儿去了
        self._cls_name = "VtTrayWindow_%08x" % (id(self) & 0xFFFFFFFF)
        self._wndproc = None      # 必须留住, 否则被 GC 后回调会崩
        self._cls = None

    # ------------------------------------------------------------------ 建立
    def _classify(self, lparam):
        """把 shell 给的 lParam 翻译成 "open" / "menu" / None。

        NOTIFYICON_VERSION_4 的坑: 事件码在 LOWORD(lParam), 图标 ID 在
        HIWORD(lParam)。所以 lParam 不是 WM_LBUTTONUP 本身, 而是
        (uID << 16) | WM_LBUTTONUP —— 直接拿 lparam 比对永远匹配不上,
        表现就是"点托盘图标没反应"。
        """
        ev = lparam & 0xFFFF
        if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
            return "menu"       # v4 之后右键发的是 WM_CONTEXTMENU
        if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_SELECT, NIN_KEYSELECT):
            return "open"       # 点一下 / 双击 / 回车激活
        return None

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            kind = self._classify(lparam)
            if kind == "menu":
                self._show_menu()
            elif kind == "open":
                self._cmds.append(CMD_OPEN)
        elif msg == WM_COMMAND:
            self._cmds.append(int(wparam) & 0xFFFF)
        elif msg == WM_NCCREATE:
            # 必须返回 TRUE, 否则 CreateWindowEx 失败(错误码还可能是 0, 很难查)
            return 1
        elif msg == WM_DESTROY:
            user32.PostMessageW(hwnd, 0, 0, 0)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _create_window(self):
        hinst = kernel32.GetModuleHandleW(None)
        self._wndproc = WNDPROC(self._wnd_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.hCursor = user32.LoadCursorW(None, IDC_ARROW)
        wc.lpszClassName = self._cls_name
        if not user32.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:      # ERROR_CLASS_ALREADY_EXISTS: 允许复用
                return False
        self.hwnd = user32.CreateWindowExW(
            0, self._cls_name, "vt-tray", 0, 0, 0, 0, 0,
            HWND_MESSAGE, None, hinst, None)
        return bool(self.hwnd)

    # ------------------------------------------------------------------ 图标
    def _load_icon(self):
        """优先用仓库里的 vt.ico, 加载不到就用系统默认图标。"""
        if os.path.isfile(ICON_PATH):
            h = user32.LoadImageW(None, ICON_PATH, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
            if h:
                self._own_icon = True
                return h
        return user32.LoadIconW(None, IDI_APPLICATION)

    def add(self):
        if self.hwnd is None and not self._create_window():
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
        nid.uCallbackMessage = WM_TRAY
        self._icon = self._load_icon()
        nid.hIcon = self._icon
        nid.szTip = self.tip[:127]
        self._nid = nid
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            return False
        # 设成 v4 之后, Shell_NotifyIconGetRect 能查到图标位置(可用来验证图标真的在)
        nid.uVersion = NOTIFYICON_VERSION_4
        shell32.Shell_NotifyIconW(NIM_SETVERSION, ctypes.byref(nid))
        return True

    def get_rect(self):
        """图标在屏幕上的位置; 查不到返回 None。

        注意: 部分 Windows 版本上 Shell_NotifyIconGetRect 直接返回 E_INVALIDARG,
        所以这只是辅助信息, 判断"图标有没有加进去"要靠 add() 的返回值。
        """
        if self._nid is None:
            return None
        r = RECT()
        if not shell32.Shell_NotifyIconGetRect(ctypes.byref(self._nid), ctypes.byref(r)):
            return None
        if (r.left, r.top, r.right, r.bottom) == (0, 0, 0, 0):
            return None
        return (r.left, r.top, r.right, r.bottom)

    def remove(self):
        if self._nid is not None:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            self._nid = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None
        if self._own_icon and self._icon:
            user32.DestroyIcon(self._icon)
            self._icon = None
            self._own_icon = False

    # ------------------------------------------------------------------ 菜单
    def _build_menu(self):
        hmenu = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN, "打开界面")
        user32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE, "开始 / 停止")
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, "退出")
        return hmenu

    def _show_menu(self):
        hmenu = self._build_menu()
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        cmd = user32.TrackPopupMenuEx(hmenu,
                                      TPM_RIGHTBUTTON | TPM_RETURNCMD,
                                      pt.x, pt.y, 0, self.hwnd, None)
        user32.DestroyMenu(hmenu)
        if cmd:
            self._cmds.append(cmd)

    def poll(self):
        """取走一条待处理命令(菜单/左键), 没有就返回 None."""
        if not self._cmds:
            return None
        cmd = self._cmds.pop(0)
        if self.on_command:
            try:
                self.on_command(cmd)
            except Exception:
                pass
        return cmd


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

SW_RESTORE = 9
HWND_TOP = 0
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040


def force_foreground(hwnd):
    """把顶层窗口拉到最前面并给焦点。

    坑: 点托盘图标时鼠标输入是 shell(explorer) 拿到的, 我们这个进程没有
    "最后一次输入"的资格, 系统会拒绝 SetForegroundWindow / BringWindowToTop。
    于是窗口虽然恢复了(deiconify 成功), 却压在别的窗口底下, 看着像没反应。
    解法: AttachThreadInput 临时把我们的线程和前台线程挂到一起, 再抢前台。

    注意 hwnd 必须是**顶层**窗口(Tk 里用 root.wm_frame()), winfo_id() 拿到
    的是子窗口, 对它调 SetForegroundWindow 是无效的。
    """
    if not hwnd:
        return False
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.BringWindowToTop(hwnd)
        user32.SetWindowPos(hwnd, wintypes.HWND(HWND_TOP), 0, 0, 0, 0,
                            SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW)
        return bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
