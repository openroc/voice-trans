"""把文本复制到系统剪贴板。

为什么不用 Tk 的 clipboard_append: Tk 在 Windows 上是"延迟渲染" —— 数据还留在
本进程里, 别的程序来取的时候才向我们要。程序一关, 剪贴板里的内容就没了。
这里直接调 Win32 的 CF_UNICODETEXT, 数据拷进系统内存, 关掉程序也还在。

非 Windows 上退回 Tk 的 clipboard_append(本项目主要在 Windows 上用)。
"""
import ctypes
import sys
import time
from ctypes import wintypes

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _win32_copy(text):
    """走 Win32 API 写剪贴板; 成功返回 True."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    # 剪贴板经常被别人短暂占着(别的程序正在复制), 抢不到就重试几次
    for i in range(6):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        data = (text + "\0").encode("utf-16-le")
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        locked = kernel32.GlobalLock(handle)
        if not locked:
            # 锁不上就没人会来释放这块内存 -> 得自己还回去
            kernel32.GlobalFree(handle)
            return False
        try:
            ctypes.memmove(locked, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        # 成功之后内存归系统所有, 不能再 Free
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            # 没交给系统 -> 内存还是我们的, 得还回去(不然每次失败漏一块)
            kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        user32.CloseClipboard()


def copy_to_clipboard(text, root=None):
    """把 text 放进系统剪贴板; 成功返回 True.

    root 给的是 Tk 根窗口: Win32 那条路走不通时用它兜底。
    """
    if not text:
        return False
    if sys.platform == "win32":
        try:
            if _win32_copy(text):
                return True
        except Exception:
            pass
    if root is not None:
        try:
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            return True
        except Exception:
            return False
    return False
