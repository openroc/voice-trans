"""日志缓冲: 存最近 N 行 + 已刷进窗口的游标。

日志窗口可能关着(内容不能丢), 关掉再开时把缓冲里的补回去;
缓冲有上限, 免得跑一整天把内存吃光。

这一层不碰 Tk: 纯数据, 刷进日志框是视图层的事。
"""

LIMIT = 5000
TRIM = 1000          # 超上限时一次砍掉这么多行


class LogBuffer:
    """日志历史。rows 里每项是 (文本, 标签)。"""

    def __init__(self, limit=LIMIT):
        self.limit = limit
        self.rows = []      # [(文本, 标签)]
        self.flushed = 0    # 已经刷进日志窗口的行数

    def add(self, text, tag=None):
        self.rows.append((text, tag))
        if len(self.rows) > self.limit:
            del self.rows[:TRIM]
            self.flushed = max(0, self.flushed - TRIM)

    def clear(self):
        self.rows = []
        self.flushed = 0

    def pending(self):
        """还没刷进日志窗口的行(视图层拿去 insert)。"""
        if self.flushed >= len(self.rows):
            return []
        return self.rows[self.flushed:]

    def mark_flushed(self):
        """告诉缓冲: 刚才 pending() 的都刷进去了。"""
        self.flushed = len(self.rows)
