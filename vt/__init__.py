"""vt 小工具包: 配置 / 预检 / GUI。

设计约束(见 README「小工具」章节):
- 不复制 pipeline.py 的 ASR/MT/TTS 逻辑, 只负责"选参数 -> 拼命令 -> 起进程 -> 看日志";
- pipeline.py 保持可独立运行, 本包只当它的外壳。

分层(依赖只能往下, 见 docs/ARCHITECTURE.md):
    视图层   gui.py
    会话层   session.py / events.py / pairs.py / logbuf.py
    服务层   config.py / doctor.py / llamactl.py / clipboard.py / tray.py
    入口层   __main__.py / launcher.py
    共享内核 model_paths.py(在仓库根, 核心链路 pipeline.py 也用)
"""
import os
import sys

# 仓库根必须在 sys.path 里: "import model_paths" / "import pipeline" 才找得到。
# python -m vt 时 sys.path[0] 是启动时的目录, 不一定是仓库根, 所以这里兜一下。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

__all__ = ["config", "doctor", "llamactl", "gui", "session", "events", "pairs", "logbuf"]
