"""子进程会话: 把 pipeline.py 起起来, 收它的输出, 干净地停掉。

为什么单独一层: 进程生命周期跟界面没关系(不需要 tkinter), 拆出来才能
不建窗口就单测它。

跨进程契约(和 pipeline.py 的约定, 改一边要改另一边):
- 命令行参数: 见 vt/config.py 的 build_args / args_to_cli
- 事件文件: --event-file, 一行一个 JSON(见 vt/events.py)
- 日志文本: "[mic]" 表示初始化完了(之后停止不用久等)
"""
import os
import queue
import signal
import subprocess
import tempfile
import threading
import time

from . import config as cfgmod
from . import events as eventsmod

READY_PREFIX = "[mic]"      # pipeline.py 打印它 = 模型/ASR 都起来了


class _Eof:
    """子进程输出到头的哨兵。

    带上"是哪个进程的": 输出队列是跨多次运行复用的, 上一轮的哨兵要是被
    下一轮当成"这轮结束了", 界面会误报进程退出, 还会把这一轮的事件文件
    当成上一轮的收掉 —— 结果新一轮的中英对照整轮空白。
    """

    __slots__ = ("proc",)

    def __init__(self, proc):
        self.proc = proc


def wait_for(proc, seconds, pump=None):
    """等子进程退出; 期间调 pump(界面层用它刷窗口, 不然界面会僵住几十秒)。"""
    end = time.time() + seconds
    while time.time() < end:
        if proc.poll() is not None:
            return True
        if pump is not None:
            try:
                pump()
            except Exception:
                pass
        time.sleep(0.05)
    return proc.poll() is not None


class Session:
    """一次运行 = 一个 pipeline.py 子进程。"""

    def __init__(self, root=None, log=None):
        self.root = root or cfgmod.ROOT
        self.log = log or (lambda text, tag=None: None)
        self.proc = None
        self.stop_file = None
        self.event_path = None
        self.events = eventsmod.EventReader()
        self.lines = queue.Queue()
        self.ready = False            # 初始化完了(停止不用久等)
        self.exit_code = None
        self._exit_pending = False

    # ------------------------------------------------------------------ 起
    def start(self, cfg):
        """按配置起一个 pipeline.py; 起不来抛 OSError。"""
        ns = cfgmod.build_args(cfg)
        argv = [cfgmod.python_exe(), "-u", os.path.join(self.root, "pipeline.py")] \
            + cfgmod.args_to_cli(ns)[1:]
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        # 停止信号文件: pipeline.py 看到它出现就走正常清理路径
        self.stop_file = os.path.join(tempfile.gettempdir(),
                                      f"vt_stop_{os.getpid()}_{int(time.time())}.flag")
        # 事件文件: pipeline.py 把"这句中文/这句英文"写成 JSONL, 界面按 id 配对
        self.event_path = os.path.join(tempfile.gettempdir(),
                                       f"vt_events_{os.getpid()}_{int(time.time())}.jsonl")
        for p in (self.stop_file, self.event_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        env["VT_STOP_FILE"] = self.stop_file
        argv += ["--event-file", self.event_path]
        self.events.reset(self.event_path)
        self.ready = False
        self.exit_code = None
        self._exit_pending = False
        self._drain_lines()
        self.log("启动: " + " ".join(argv))
        self.proc = subprocess.Popen(
            argv, cwd=self.root, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        return self.proc

    def _reader(self):
        proc = self.proc
        try:
            for line in proc.stdout:
                self.lines.put(line.rstrip("\n"))
        except Exception:
            pass
        finally:
            self.lines.put(_Eof(proc))      # 哨兵: 这个子进程的输出到头了

    def _drain_lines(self):
        """把上一轮攒下的输出清掉(尤其是上一轮的"输出到头"哨兵)。"""
        while True:
            try:
                self.lines.get_nowait()
            except queue.Empty:
                break

    # ------------------------------------------------------------------ 读
    @property
    def running(self):
        """子进程还在跑吗。"""
        return self.proc is not None and self.proc.poll() is None

    def read_lines(self):
        """把这会儿攒下的输出行取走。"""
        out = []
        while True:
            try:
                item = self.lines.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _Eof):
                if item.proc is not self.proc:
                    continue         # 上一轮的哨兵: 不是这一轮的, 丢掉
                self.exit_code = item.proc.poll()
                self._exit_pending = True
                break
            if item.startswith(READY_PREFIX):
                self.ready = True
            out.append(item)
        return out

    def take_exit(self):
        """子进程退出时取一次: 返回 (退出码, 是否退出了); 没退就 (None, False)。"""
        if not self._exit_pending:
            return None, False
        self._exit_pending = False
        return self.exit_code, True

    def read_events(self):
        """这会儿新出来的结构化事件(见 vt/events.py)。"""
        return self.events.read()

    # ------------------------------------------------------------------ 停
    def stop(self, pump=None):
        """停掉子进程: 停止信号文件 -> CTRL_BREAK -> terminate -> kill。

        pump: 等的过程中调一下(界面层刷窗口用), 不然界面会僵住几十秒。
        """
        proc = self.proc
        stop_file = self.stop_file
        if not proc or proc.poll() is not None:
            self._drop_stop_file()
            return
        self.log("停止中 …", "warn")
        # 启动阶段(model/ASR 还在加载, 十几秒)停止要多等: pipeline.py 得先加载完
        # 才会去看停止信号, 之后才能走正常清理
        wait = 5 if self.ready else 25
        try:
            # 1) 优雅: 写停止信号文件, 让 pipeline.py 走 finally 清理(收 crispasr/声卡)
            if stop_file:
                try:
                    with open(stop_file, "w") as f:
                        f.write("stop")
                except OSError as e:
                    self.log(f"写停止信号失败: {e}", "warn")
            if not self.ready:
                self.log(f"还在初始化, 等它加载完再停(最多 {wait}s)", "warn")
            if wait_for(proc, wait, pump):
                self.log(f"已退出 (code={proc.returncode})")
                return
            # 2) 兜底: CTRL_BREAK, 再不行 terminate / kill
            self.log(f"没在 {wait}s 内退出, 发 CTRL_BREAK", "warn")
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                pass
            if wait_for(proc, 3, pump):
                self.log(f"已退出 (code={proc.returncode})")
                return
            self.log("还是没退, 强制结束", "warn")
            # pipeline.py 被硬杀(terminate/kill)时来不及走自己的清理,
            # 它拉起来的 crispasr 就成了孤儿, 继续占着 ~1.4GB 显存。
            # 先记下这次拉起来的那些(只认父进程是它的), 杀完 pipeline 再收掉。
            kids = self._crispasr_children(proc.pid)
            try:
                proc.terminate()
            except OSError:
                pass
            if not wait_for(proc, 3, pump):
                try:
                    proc.kill()
                except OSError:
                    pass
            if kids:
                self.log("收掉残留的 crispasr: " + ", ".join(str(k) for k in kids), "warn")
                self._kill_pids(kids)
        finally:
            self._drop_stop_file()

    def _drop_stop_file(self):
        if self.stop_file:
            try:
                os.remove(self.stop_file)
            except OSError:
                pass
            self.stop_file = None

    # ------------------------------------------------------- 残留的孙进程
    def _crispasr_children(self, parent_pid, names="crispasr"):
        """祖先链里有 parent_pid 的那些 crispasr(PID 列表)。

        为什么看祖先链而不是直接看父进程: .venv\\Scripts\\python.exe 是个
        转发器, 它自己还会再起一个真正的解释器, 所以 crispasr 的父进程
        是那个解释器, 不是我们拿到的 PID。只认祖先链才不会漏。

        只认祖先链里有我们这个的 —— 不然会误杀手工起的、或者别的实例的
        crispasr。父进程已经死了也能查: Windows 不会把子进程"过继"给别人,
        ParentProcessId 还指着原来那个(可能已经不存在的) PID。
        """
        try:
            ps = ("Get-CimInstance Win32_Process | "
                  "ForEach-Object { \"$($_.Name)|$($_.ProcessId)|$($_.ParentProcessId)\" }")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=30).stdout
        except Exception as e:
            self.log(f"查不到残留的 crispasr: {e}", "warn")
            return []
        parent = int(parent_pid)
        ppid = {}
        cands = []
        for line in out.splitlines():
            parts = line.split("|")
            if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
                continue
            name, pid, pp = parts[0], int(parts[1]), int(parts[2])
            ppid[pid] = pp
            if name.lower().startswith(names.lower()):
                cands.append(pid)
        hit = []
        for pid in cands:
            cur, hops = ppid.get(pid), 0
            while cur and hops < 16:
                if cur == parent:
                    hit.append(pid)
                    break
                cur = ppid.get(cur)
                hops += 1
        return hit

    def _kill_pids(self, pids):
        """按 PID 收掉进程(连它的子进程一起)。"""
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True, timeout=20)
            except Exception:
                pass

    # ------------------------------------------------------------------ 收尾
    def cleanup(self):
        """子进程退了就没人写事件文件了, 收掉。"""
        if self.event_path:
            try:
                os.remove(self.event_path)
            except OSError:
                pass
            self.event_path = None
        self.events.close()
