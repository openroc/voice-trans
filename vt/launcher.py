"""在后台拉起图形界面, 且不留控制台窗口。

为什么需要这个:
  .venv\\Scripts\\pythonw.exe 名字看着像"无窗口版", 但它其实是 uv 的转发器 ——
  PE 子系统是 WINDOWS_CUI(控制台), 真正的解释器由它再拉起一个 python.exe。
  于是双击 vt-gui.cmd 时 `start` 给它分配了一个控制台, 那个黑窗口就一直挂在
  屏幕上(直到 GUI 退出)。

这里不用 venv 里的 pythonw, 而是:
  1. 用 CREATE_NO_WINDOW 拉起 GUI 进程 -> 不会分配可见的控制台窗口;
  2. stdio 全部重定向到文件/DEVNULL -> 不会把调用方的管道句柄攥住
     (否则调用方会一直等不到 EOF)。
"""
import os
import subprocess
import sys

from . import config as cfgmod

ROOT = cfgmod.ROOT

CREATE_NO_WINDOW = 0x08000000


def _log_path():
    return os.path.join(ROOT, "tools", "vt_gui.log")


def launch_gui():
    """拉起 GUI 进程, 返回 pid。"""
    exe = cfgmod.python_exe()
    argv = [exe, "-m", "vt", "gui"]
    log_path = _log_path()
    log = subprocess.DEVNULL
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        log = open(log_path, "wb")        # 每次启动重新截断, 免得日志无限长
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            argv, cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=CREATE_NO_WINDOW,
            close_fds=True,
        )
    finally:
        if log is not subprocess.DEVNULL:
            log.close()
    return proc.pid


def main():
    pid = launch_gui()
    print(f"GUI 已启动 (pid {pid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
