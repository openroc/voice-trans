"""vt 小工具包: 配置 / 预检 / GUI。

设计约束(见 README「小工具」章节):
- 不复制 poc.py 的 ASR/MT/TTS 逻辑, 只负责"选参数 -> 拼命令 -> 起进程 -> 看日志";
- poc.py 保持可独立运行, 本包只当它的外壳。
"""
__all__ = ["config", "doctor", "llamactl", "gui"]
