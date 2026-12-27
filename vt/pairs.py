"""中英对照的数据模型: 按句子 id 把中文和英文配成一对。

为什么不能靠日志文本配对: 抢话补播会让同一句中文出现两次英文, 空译文
又会少一条英文, FIFO 一定会错位。所以核心链路给每句一个 id, 界面按 id 配。

为什么键是 tag 名而不是 id: pipeline.py 每轮运行的句子 id 都从 1 重新开始, 光用 id
会撞车; 给每轮加个前缀(epoch)之后, 用 tag 名当键, 上一轮的行也就还在,
还能点开复制。

这一层不碰 Tk: 纯数据, 视图(列表)怎么画是 gui.py 的事。
"""

LIMIT = 5000   # by_tag 里最多留多少条(见 _new)


class Entry:
    """一句(中文 + 英文)。"""

    __slots__ = ("zh", "en", "err", "xtag", "ztag")

    def __init__(self, xtag, ztag):
        self.zh = ""
        self.en = ""
        self.err = None
        self.xtag = xtag      # 英文行的 tag 名
        self.ztag = ztag      # 中文行的 tag 名

    @property
    def copy_text(self):
        """点一下要复制到剪贴板的文字(没翻译出来就是空)。"""
        return self.en if not self.err else ""


class PairStore:
    """中英对照的模型。"""

    def __init__(self):
        self.epoch = 0
        self.entries = {}     # 句子 id -> Entry
        self.by_tag = {}      # 英文行的 tag 名 -> Entry(点哪一行靠它找)

    # ------------------------------------------------------------------ 轮次
    def new_round(self):
        """新一轮运行: 句子 id 重新从 1 开始, 旧映射清掉。

        旧条目(by_tag)留着不清: 上一轮的行还显示在列表里, 得还能点开复制。
        """
        self.epoch += 1
        self.entries.clear()

    # ------------------------------------------------------------------ 事件
    def apply_zh(self, uid, zh):
        """吃一条中文事件。返回 (条目, 是不是新的一条)。"""
        e = self.entries.get(uid)
        if e is None:
            e = self._new(uid)
            e.zh = zh or ""
            return e, True
        e.zh = zh or ""
        return e, False

    def apply_en(self, uid, en, err=None):
        """吃一条英文事件(补播是同一个 id, 覆盖同一句)。"""
        e = self.entries.get(uid)
        if e is None:
            e = self._new(uid)
            e.en = en or ""
            e.err = err
            return e, True
        e.en = en or ""
        e.err = err
        return e, False

    # ------------------------------------------------------------------ 查询
    def text_for_tag(self, tag):
        """这个 tag 对应的那句英文(点一下就复制它)。"""
        e = self.by_tag.get(tag)
        return e.copy_text if e is not None else ""

    def entry(self, uid):
        return self.entries.get(uid)

    # ------------------------------------------------------------------ 内部
    def _new(self, uid):
        xtag = f"x{self.epoch}_{uid}"
        ztag = f"z{self.epoch}_{uid}"
        e = Entry(xtag, ztag)
        self.entries[uid] = e
        # by_tag 是跨轮次只增不减的(上一轮的行还要能点开复制),
        # 不设上限的话跑一天下来内存一直涨。这里留个上限:
        # 超了就把最早的丢掉 —— 那些行还在列表里, 只是点不动了。
        # (正常说话量根本碰不到这个数)
        while len(self.by_tag) >= LIMIT:
            self.by_tag.pop(next(iter(self.by_tag)))
        self.by_tag[xtag] = e
        return e
