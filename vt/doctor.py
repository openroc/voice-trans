"""预检(doctor): 在启动前把"会失败的地方"先查出来, 并给出可操作的提示。

检查项:
  1. 关键依赖能不能 import
  2. 模型/运行时文件在不在(ASR / TTS / VAD / crispasr)
  3. 音频设备编号还有效吗
  4. 提示音文件在不在(仅开了提示音时)
  5. llama-server 通不通(仅 MT=llama)
  6. 有没有残留的 crispasr 进程(每个约 1.4GB 显存)
  7. 相关端口有没有被占
"""
import importlib
import os
import subprocess
import sys

# 模型/运行时的路径规则在共享内核里(纯 stdlib)。
# 以前这里 import pipeline 拿路径, 结果预检会把 torch/transformers/sherpa_onnx
# 全拉起来 —— 为了看几个文件在不在, 代价太大。
import model_paths

from . import config as cfgmod
from . import llamactl

OK, WARN, ERROR = "ok", "warn", "error"

LEVEL_LABEL = {OK: "OK  ", WARN: "WARN", ERROR: "ERR "}


class Check:
    def __init__(self, level, name, detail="", hint=""):
        self.level = level
        self.name = name
        self.detail = detail
        self.hint = hint

    def __repr__(self):
        return f"<Check {self.level} {self.name}: {self.detail}>"


# --------------------------------------------------------------------- 各检查
def check_imports(cfg):
    need = ["numpy", "sounddevice"]
    if cfg["asr"]["backend"] == "sherpa":
        need.append("sherpa_onnx")
    if cfg["mt"]["backend"] == "opus":
        need.append("torch")
        need.append("transformers")
    bad = []
    for m in need:
        try:
            importlib.import_module(m)
        except Exception as e:
            bad.append(f"{m}({e})")
    if bad:
        return Check(ERROR, "依赖", "缺: " + ", ".join(bad),
                    "跑: uv pip install -r requirements.txt")
    return Check(OK, "依赖", ", ".join(need) + " 都在")


def check_asr_files(cfg):
    a = cfg["asr"]
    if a["backend"] == "sherpa":
        need = model_paths.sherpa_model_files()
        missing = [p for p in need if not os.path.isfile(p)]
        if missing:
            return Check(ERROR, "sherpa 模型", "缺: " + ", ".join(missing),
                        "放到 models/asr/ 下, 或跑 .\\tools\\fetch_models.ps1")
        # 标点模型是可选的: 缺了只是输出没标点(子句切分只能硬切), 所以只警告
        if a.get("punctuation", True) and model_paths.find_punct_model() is None:
            return Check(WARN, "标点模型", "没找到(sherpa 的输出会没有标点)",
                         "跑 .\\tools\\fetch_models.ps1, 或把 asr.punctuation 设成 false")
        return Check(OK, "sherpa 模型", "tokens/encoder/decoder 都在")

    # firered
    model = cfgmod.resolve_path(a["firered"]["model"])
    if not os.path.isfile(model):
        return Check(ERROR, "FireRed 模型", f"缺: {model}",
                    "在界面里改成实际的 GGUF 路径")
    try:
        exe = model_paths.find_firered_exe(cfgmod.resolve_path(a["firered"]["exe"]) or None)
    except FileNotFoundError as e:
        return Check(ERROR, "crispasr", str(e),
                    "跑 .\\tools\\fetch_models.ps1 -Gpu 下预编译版, "
                    "或编译 CUDA 版(README「ASR 后端」有步骤), "
                    "或在界面指定 --firered-exe")
    detail = f"{os.path.basename(model)} / {os.path.basename(exe)}"
    if a["firered"]["mode"] == "server" and not a["firered"]["url"]:
        vad = model_paths.VAD_MODEL
        if not os.path.isfile(vad):
            return Check(ERROR, "Silero VAD", f"缺: {vad}",
                        "下载: https://hf-mirror.com/csukuangfj/vad/resolve/main/silero_vad.onnx")
        return Check(OK, "FireRed 模型", detail + " + VAD 在")
    return Check(OK, "FireRed 模型", detail)


def check_tts(cfg):
    d = cfgmod.resolve_path(cfg["tts"]["model_dir"])
    if not os.path.isdir(d):
        return Check(ERROR, "TTS 模型", f"目录不存在: {d}",
                    "跑 .\\tools\\fetch_models.ps1, 或在界面里改成实际音色目录")
    try:
        onnx = model_paths.find_tts_onnx(d)
    except Exception as e:
        return Check(ERROR, "TTS 模型", str(e), "确认目录里有 .onnx 音色文件")
    return Check(OK, "TTS 模型", os.path.basename(onnx))


def check_alert(cfg):
    """提示音: 开着的时候文件必须在, 不然就播不出来"""
    au = cfg["audio"]
    if not au.get("alert_enabled"):
        return Check(OK, "提示音", "没开(播英文前不放提示音)")
    p = cfgmod.resolve_path(au.get("alert_wav") or "")
    if not p or not os.path.isfile(p):
        return Check(ERROR, "提示音", f"文件不存在: {p or '(空)'}",
                    "在界面里选一个 wav, 或取消勾选")
    try:
        dur = model_paths.wav_duration(p)
    except Exception as e:
        return Check(ERROR, "提示音", f"读不了: {e}", "换成一个正常的 wav")
    return Check(OK, "提示音",
                 f"{os.path.basename(p)} ({dur:.2f}s) "
                 f"-> 英文前等 {float(au.get('alert_delay') or 0):.1f}s")


def check_devices(cfg):
    try:
        import sounddevice as sd
        devs = sd.query_devices()
    except Exception as e:
        return Check(ERROR, "音频设备", f"枚举失败: {e}", "确认声卡驱动/portaudio")
    out = []
    au = cfg["audio"]
    for label, idx in (("输入", au["mic"]), ("输出", au["out_device"])):
        if idx is None:
            out.append(f"{label}=默认")
            continue
        # 设备号可能是手改 config.toml 写坏的("abc"), 别让 int() 抛出去
        # 把整个体检带崩(后面的检查就都跑不到了)
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return Check(ERROR, "音频设备",
                         f"{label}设备编号不是数字: {idx!r}",
                         "在界面的设备下拉框里重选, 或改 config.toml 里的 "
                         "audio.mic / audio.out_device")
        if 0 <= idx < len(devs):
            out.append(f"{label}={idx}({devs[idx]['name']})")
        else:
            return Check(ERROR, "音频设备",
                         f"{label}设备编号 {idx} 无效(共 {len(devs)} 个)",
                         "点 Refresh devices 重新选")
    return Check(OK, "音频设备", ", ".join(out))


def check_llama(cfg):
    m = cfg["mt"]
    if m["backend"] != "llama":
        return Check(OK, "llama-server", "不需要(MT=opus)")
    url = m["llama_url"]
    ok, detail = llamactl.health(url)
    if ok:
        return Check(OK, "llama-server", f"{url} {detail}")
    return Check(ERROR, "llama-server", f"{url} {detail}",
                "先起 llama-server, 或点「Doctor -> 启动 llama-server」")


def check_crispasr(cfg):
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Process crispasr -ErrorAction SilentlyContinue).Id"],
            capture_output=True, text=True, timeout=15).stdout
    except Exception as e:
        return Check(WARN, "crispasr 残留", f"查不了: {e}", "")
    pids = [x.strip() for x in out.split() if x.strip()]
    if not pids:
        return Check(OK, "crispasr 残留", "无")
    return Check(WARN, "crispasr 残留",
                 f"{len(pids)} 个: {', '.join(pids)}",
                 "每个约 1.4GB 显存, 容易 CUDA OOM; 清理: .\\tools\\kill_crispasr.ps1")


def check_ports(cfg):
    busy = []
    if cfg["mt"]["backend"] == "llama":
        ls = cfg["llama_server"]
        if llamactl.port_busy(ls["host"], ls["port"]):
            busy.append(f"{ls['host']}:{ls['port']}(llama)")
    if not busy:
        return Check(OK, "端口", "无冲突")
    # 端口被占不一定是坏事: llama-server 自己跑着就是占着的。
    # 分清"服务在跑"(OK)和"被别的程序占了但服务不通"(警告)。
    healthy = False
    if cfg["mt"]["backend"] == "llama":
        healthy, _ = llamactl.health(cfg["mt"]["llama_url"], timeout=1.0)
    if healthy:
        return Check(OK, "端口", "被占用: " + ", ".join(busy) + "(llama-server 在跑)")
    return Check(WARN, "端口", "被占用: " + ", ".join(busy) + "(但 llama-server 不通)",
                 "可能是别的程序占了这个端口; 换个端口, 或先把它关掉")


# --------------------------------------------------------------------- 组装
def run_checks(cfg):
    checks = [check_imports(cfg), check_asr_files(cfg), check_tts(cfg),
              check_devices(cfg), check_alert(cfg), check_llama(cfg),
              check_crispasr(cfg), check_ports(cfg)]
    return checks


def format_checks(checks):
    lines = []
    for c in checks:
        lines.append(f"[{LEVEL_LABEL[c.level]}] {c.name}: {c.detail}")
        if c.hint and c.level != OK:
            lines.append(f"        -> {c.hint}")
    return "\n".join(lines)


def worst_level(checks):
    if any(c.level == ERROR for c in checks):
        return ERROR
    if any(c.level == WARN for c in checks):
        return WARN
    return OK


def blocking(checks):
    """会阻止启动的错误(llama 不通也算, 因为 MT=llama 时必然失败)."""
    return [c for c in checks if c.level == ERROR]
