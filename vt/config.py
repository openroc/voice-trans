"""配置读写: config.toml <-> dict, 以及和 pipeline.py 参数的互转。

优先级: 命令行/界面上的值 > config.toml > 本文件里的 DEFAULTS。
DEFAULTS 是 pipeline.py 的 argparse 默认值的一份拷贝(界面要能改默认值,
pipeline.py 又要能单独跑, 所以两边各写一份); 两边不一致的话,
tools/test_units.py 里"配置默认值和 pipeline.py 的默认值一致"那条用例会失败 ——
改了一边忘了另一边, 跑单测就知道。没配置时行为和 pipeline.py 完全一致。
"""
import argparse
import os
import sys
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.toml")
EXAMPLE_PATH = os.path.join(ROOT, "config.example.toml")


# --------------------------------------------------------------------- 默认值
# pipeline.py 的 argparse 默认值的拷贝。改 pipeline.py 时这里也要跟着改 ——
# 漏了的话, tools/test_units.py 那条对默认值的用例会失败(别靠人记)。
DEFAULTS = {
    "asr": {
        "backend": "sherpa",
        "endpoint_silence": 1.0,
        "endpoint_rule1": 2.4,
        "max_utt_secs": None,
        "max_clause_chars": 60,
        "vad_threshold": 0.5,
        "mic_gate_rms": 0.0,
        # 给 sherpa 的无标点输出补标点(有标点模型才补; firered 自带标点, 不用)
        "punctuation": True,
        "threads": 8,
        "firered": {
            "model": r"H:\Models\models\firered-asr2-aed-q8_0.gguf",
            "exe": "",
            "mode": "server",
            "url": "",
            "timeout": 30.0,     # 单次转写请求超时(秒)
            "retries": 2,        # 转写请求失败重试次数(只对 5xx/网络错误)
        },
    },
    "mt": {
        "backend": "opus",
        "llama_url": "http://127.0.0.1:8090",
        "llama_timeout": 30.0,
        "mode": "completion",
        "max_tokens": 256,
        "thinking": False,
    },
    "tts": {
        "model_dir": os.path.join("models", "tts", "vits-piper-en_US-lessac-medium"),
        # 音色号: Piper 只有一个(0); Kokoro 目录有 103 个, 0=af_maple 1=af_sol 2=bf_vale
        "voice_id": 0,
    },
    "audio": {
        "mic": None,
        "out_device": None,
        "barge_in": False,
        "barge_rms": 0.012,
        # 抢话判定: silero(本地 Silero VAD) / rms(旧的能量阈值)
        "vad_backend": "silero",
        # 播英文语音之前的提示音: alert_enabled 关掉就完全不影响现有行为
        "alert_enabled": False,
        "alert_wav": os.path.join("vt", "assets", "alert.wav"),
        "alert_delay": 1.0,
    },
    "llama_server": {
        "exe": r"H:\Models\llama\llama-b12541-bin-win-cuda-12.4-x64\llama-server.exe",
        "model": r"H:\Models\models\MiniCPM5-2B\MiniCPM5-2B-Q4_K_M.gguf",
        "args": ["-ngl", "99", "-c", "4096", "-np", "4", "-t", "20"],
        "host": "127.0.0.1",
        "port": 8090,
    },
    "run": {
        "latency_csv": "",
        "log_file": "",
    },
    "ui": {
        # 界面状态: 退出时记下来, 下次启动恢复(窗口大小/位置 + 左右分隔线位置)
        "geometry": "",
        # 分隔线位置(像素)。-1 = 没记过, 用默认比例。
        # 注意不能用 0 当"没记过": 0 是"分隔线拉到最左边"这个真实位置, 得能记住。
        "sash": -1,
        # 配色: light / dark / system(跟随 Windows 的深色模式)
        "theme": "light",
    },
}


# --------------------------------------------------------------------- 读
def load_config(path=CONFIG_PATH):
    """读配置; 文件不存在或坏掉都退回默认值(不让工具因为配置坏掉而不能用)."""
    cfg = _deep_copy(DEFAULTS)
    if not path or not os.path.isfile(path):
        return cfg, None
    try:
        with open(path, "rb") as f:
            raw = f.read()
        # utf-8-sig: 有 BOM 就剥掉(Windows 记事本另存为会带 BOM, 带 BOM 的
        # TOML tomllib 直接报 "Invalid statement", 整份配置会被悄悄丢掉)
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return cfg, f"配置读不了({e}), 已用默认值"
    _merge(cfg, data)
    problems = validate(cfg)
    if problems:
        return cfg, ("配置里有几项不对, 已按默认值处理: " + "; ".join(problems))
    return cfg, None


# 取值只有这几个的字段(写错了就退回默认值)
_ENUMS = {
    ("asr", "backend"): ("sherpa", "firered"),
    ("asr", "firered", "mode"): ("server", "stream"),
    ("mt", "backend"): ("opus", "llama"),
    ("mt", "mode"): ("completion", "chat"),
    ("ui", "theme"): ("light", "dark", "system"),
    ("audio", "vad_backend"): ("silero", "rms"),
}

_BAD = object()


def _coerce(value, default):
    """把配置里的值收敛成默认值的类型; 收不回来返回 _BAD.

    为什么要: 手改 config.toml 写错时, 要么按默认值跑, 要么给一句人话,
    而不是跑到一半抛一个裸的 ValueError。
    """
    if isinstance(default, bool):
        return value if isinstance(value, bool) else _BAD
    if isinstance(default, int):
        # bool 是 int 的子类, 但 "true" 不该当 1 用
        if isinstance(value, bool) or not isinstance(value, int):
            return _BAD
        return value
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return _BAD
        return float(value)
    if isinstance(default, str):
        return value if isinstance(value, str) else _BAD
    if isinstance(default, list):
        if not isinstance(value, list):
            return _BAD
        return [str(x) for x in value]
    if default is None:
        # 默认是 None 的字段是"可空的数字"(设备号/时长)
        if value is None:
            return None
        if isinstance(value, bool):
            return _BAD
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None
            try:
                return int(s)
            except ValueError:
                pass
            try:
                return float(s)
            except ValueError:
                return _BAD
        return _BAD
    return _BAD


def validate(cfg, defaults=None):
    """把配置里类型/取值不对的字段按默认值修正, 返回问题描述列表(空 = 全对).

    在 cfg 上就地改。
    """
    defaults = defaults or DEFAULTS
    problems = []

    def walk(node, def_node, path):
        for k, dv in def_node.items():
            p = path + (k,)
            if isinstance(dv, dict):
                sub = node.get(k)
                if not isinstance(sub, dict):
                    if sub is not None:
                        problems.append(f"{'.'.join(p)} 应该是表, 已用默认值")
                    node[k] = _deep_copy(dv)
                else:
                    walk(sub, dv, p)
                continue
            if k not in node:
                node[k] = _deep_copy(dv)
                continue
            v = node[k]
            new = _coerce(v, dv)
            if new is _BAD:
                problems.append(f"{'.'.join(p)} = {v!r} 不对, 已用默认值 {dv!r}")
                node[k] = _deep_copy(dv)
            else:
                if new != v and not (isinstance(new, (int, float))
                                    and isinstance(v, (int, float)) and new == v):
                    problems.append(f"{'.'.join(p)} = {v!r} 已按默认值的类型转成 {new!r}")
                node[k] = new
            allowed = _ENUMS.get(p)
            if allowed is not None and node[k] not in allowed:
                problems.append(
                    f"{'.'.join(p)} = {node[k]!r} 不在 {allowed} 里, 已用默认值 {dv!r}")
                node[k] = _deep_copy(dv)

    walk(cfg, defaults, ())
    return problems


def _merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        elif v == "" and dst.get(k) is None:
            # TOML 没有 null: 空值一律存成 "", 读回来还原成 None
            continue
        else:
            dst[k] = v


def _deep_copy(obj):
    if isinstance(obj, dict):
        return {k: _deep_copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return list(obj)
    return obj


# --------------------------------------------------------------------- 写
def _toml_value(v):
    if v is None:
        return '""'          # TOML 没有 null; 空串读回来会还原成 None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + s + '"'


def _toml_dump(cfg, prefix=()):
    """最小 TOML 输出: 只支持本文件用到的 str/int/float/bool/列表, 够用且无依赖."""
    lines = []
    scalars = []
    tables = []
    for k, v in cfg.items():
        if isinstance(v, dict):
            tables.append((k, v))
        else:
            scalars.append((k, v))
    for k, v in scalars:
        lines.append(f"{k} = {_toml_value(v)}")
    for k, v in tables:
        name = ".".join(prefix + (k,))
        lines.append("")
        lines.append(f"[{name}]")
        lines.extend(_toml_dump(v, prefix + (k,)))
    return lines


def save_config(cfg, path=CONFIG_PATH):
    """写配置. 只写用户改过的键(和默认值相同的也写, 保持文件是完整的快照)."""
    text = "\n".join(_toml_dump(cfg)).strip() + "\n"
    header = ("# vt 小工具配置(由界面保存; 可直接手改)\n"
              "# 改完在界面点 Reload 生效, 或重新打开工具\n")
    # 先写临时文件再改名: 中途崩了也不会把原来的配置写成半截
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(header + text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return path


# ----------------------------------------------------------- 与 pipeline.py 参数互转
def _opt_float(v):
    """配置里的可空数字: 空/None/无效 -> None."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def build_args(cfg, overrides=None):
    """配置 -> argparse.Namespace(字段和 pipeline.py 的参数同名)."""
    a = cfg["asr"]
    m = cfg["mt"]
    t = cfg["tts"]
    au = cfg["audio"]
    fr = a["firered"]
    ns = argparse.Namespace(
        file=None,
        out="out.wav",
        mic=au["mic"],
        out_device=au["out_device"],
        barge_in=bool(au["barge_in"]),
        barge_rms=float(au["barge_rms"]),
        vad_backend=au.get("vad_backend", "silero"),
        alert_wav=(resolve_path(au["alert_wav"]) if au.get("alert_enabled") else None),
        alert_delay=float(au.get("alert_delay") or 0.0),
        endpoint_silence=float(a["endpoint_silence"]),
        endpoint_rule1=float(a["endpoint_rule1"]),
        max_utt_secs=_opt_float(a["max_utt_secs"]),
        max_clause_chars=int(a.get("max_clause_chars", 60) or 0),
        vad_threshold=float(a["vad_threshold"]),
        mic_gate_rms=float(a["mic_gate_rms"]),
        asr_punctuation_off=not bool(a.get("punctuation", True)),
        mt_backend=m["backend"],
        llama_url=m["llama_url"],
        llama_timeout=float(m["llama_timeout"]),
        mt_max_tokens=int(m["max_tokens"]),
        mt_thinking=bool(m["thinking"]),
        mt_mode=m["mode"],
        latency_csv=(cfg["run"]["latency_csv"] or None),
        log_file=(resolve_path(cfg["run"].get("log_file")) or None),
        tts_model_dir=t["model_dir"],
        tts_voice=int(t.get("voice_id", 0) or 0),
        asr_backend=a["backend"],
        firered_model=fr["model"],
        firered_exe=(fr["exe"] or None),
        firered_mode=fr["mode"],
        firered_url=(fr["url"] or None),
        firered_timeout=float(fr.get("timeout", 30.0)),
        firered_retries=int(fr.get("retries", 2)),
        threads=int(a["threads"]),
        list_devices=False,
        check=False,
    )
    for k, v in (overrides or {}).items():
        if v is not None:
            setattr(ns, k, v)
    return ns


def args_to_cli(ns):
    """Namespace -> pipeline.py 命令行(只传非默认/有意义的项)."""
    argv = ["pipeline.py"]
    if ns.file:
        argv += ["--file", str(ns.file)]
    if ns.out:
        argv += ["--out", str(ns.out)]
    if ns.mic is not None:
        argv += ["--mic", str(ns.mic)]
    if ns.out_device is not None:
        argv += ["--out-device", str(ns.out_device)]
    if ns.barge_in:
        argv += ["--barge-in"]
    argv += ["--barge-rms", str(ns.barge_rms)]
    argv += ["--vad-backend", getattr(ns, "vad_backend", "silero")]
    if ns.alert_wav:
        argv += ["--alert-wav", str(ns.alert_wav)]
        argv += ["--alert-delay", str(ns.alert_delay)]
    argv += ["--endpoint-silence", str(ns.endpoint_silence)]
    argv += ["--endpoint-rule1", str(ns.endpoint_rule1)]
    if ns.max_utt_secs is not None:
        argv += ["--max-utt-secs", str(ns.max_utt_secs)]
    argv += ["--max-clause-chars", str(ns.max_clause_chars)]
    argv += ["--vad-threshold", str(ns.vad_threshold)]
    argv += ["--mic-gate-rms", str(ns.mic_gate_rms)]
    if getattr(ns, "asr_punctuation_off", False):
        argv += ["--no-punctuation"]
    argv += ["--mt-backend", ns.mt_backend]
    # llama/firered 这两组参数一律传下去, 不按当前后端门控。
    # 原因: 命令行改后端(比如 vt-cli.ps1 -- --mt-backend llama)时, 配置里
    # 同组的值不能被丢掉, 否则会静默回落成 pipeline.py 的默认值(实测:
    # 配置里写的 llama_url 被丢掉, 变成 8090)。pipeline 的 choices 不依赖
    # 后端, 多传无害。
    if ns.llama_url:
        argv += ["--llama-url", str(ns.llama_url)]
    argv += ["--llama-timeout", str(ns.llama_timeout)]
    argv += ["--mt-mode", ns.mt_mode]
    argv += ["--mt-max-tokens", str(ns.mt_max_tokens)]
    if ns.mt_thinking:
        argv += ["--mt-thinking"]
    if ns.latency_csv:
        argv += ["--latency-csv", str(ns.latency_csv)]
    if getattr(ns, "log_file", None):
        argv += ["--log-file", str(ns.log_file)]
    argv += ["--tts-model-dir", ns.tts_model_dir]
    argv += ["--tts-voice", str(getattr(ns, "tts_voice", 0) or 0)]
    argv += ["--asr-backend", ns.asr_backend]
    if ns.firered_model:
        argv += ["--firered-model", str(ns.firered_model)]
    if ns.firered_exe:
        argv += ["--firered-exe", str(ns.firered_exe)]
    argv += ["--firered-mode", ns.firered_mode]
    if ns.firered_url:
        argv += ["--firered-url", str(ns.firered_url)]
    # 超时/重试以前是写死的, 界面上改不了 —— 现在跟着配置走
    argv += ["--firered-timeout", str(ns.firered_timeout)]
    argv += ["--firered-retries", str(ns.firered_retries)]
    argv += ["--threads", str(ns.threads)]
    return argv


def resolve_path(p):
    """配置里的路径按仓库根目录解析(相对路径要跟着仓库走)。

    ~ 开头按用户目录展开(~/Models/x -> C:\\Users\\roc\\Models\\x);
    带盘符但还是相对的(C:foo)按那个盘当前的目录解析。
    """
    if not p:
        return p
    p = os.path.expanduser(p)
    if os.path.isabs(p):
        return os.path.normpath(p)
    if os.path.splitdrive(p)[0]:
        return os.path.abspath(p)
    return os.path.normpath(os.path.join(ROOT, p))


def python_exe():
    """优先用仓库自己的 .venv, 退回当前解释器."""
    cand = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    if os.path.isfile(cand):
        return cand
    return sys.executable
