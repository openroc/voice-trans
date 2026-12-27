"""读 pipeline.py 写的事件文件(一行一个 JSON)。

为什么要有这条通道: 界面要把"这句中文"和"这句英文"配成一对, 光看日志文本
配不准 —— 抢话补播会让同一句中文出现两次英文, 空译文又会少一条英文,
FIFO 一定会错位。所以核心链路另开一条结构化通道, 跟人看的日志(stdout)
完全分开, 机器可读的行不混进人看的日志。

这一层不碰 Tk: 纯文件 IO, 可以不建窗口就单测。
"""
import json


class EventReader:
    """增量读事件文件: 记住读到哪了, 剩下的半行留着等下次。"""

    # 一次最多读这么多字节(约 400 条事件)。积压再多也一次只处理这么多,
    # 不然界面会被一次几千条事件卡住(泵是定时跑的, 卡住就什么都不刷新了)。
    MAX_BYTES = 16 * 1024
    # 攒着的半行超过这个大小就当坏行丢掉(防止一个没有换行的坏行把内存吃光)
    MAX_BUF = 1024 * 1024

    def __init__(self, path=None):
        self.path = path
        self._pos = 0
        self._buf = b""

    def reset(self, path):
        """换到新的事件文件(每轮运行换一个), 从头读。"""
        self.path = path
        self._pos = 0
        self._buf = b""

    def read(self):
        """这会儿新出来的事件(list[dict]); 文件还没建出来就返回空表。"""
        if not self.path:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self._pos)
                data = f.read(self.MAX_BYTES)
                self._pos = f.tell()
        except OSError:
            return []          # 文件还没建出来 / 刚被删了: 等下一轮
        if not data:
            return []
        self._buf += data
        if len(self._buf) > self.MAX_BUF:
            # 一行都没断开: 这行是坏的, 丢掉它重新对齐
            self._buf = self._buf[self._buf.rfind(b"\n") + 1:]
        out = []
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line.decode("utf-8", "replace")))
            except ValueError:
                continue      # 坏行: 跳过, 别把界面搞崩
        return out

    def close(self):
        """不再读这个文件(子进程退了就没人写了)。"""
        self.path = None
