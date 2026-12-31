"""离线单元测试: 不需要 GPU / 麦克风 / llama-server.

用法:
    .venv\\Scripts\\python.exe tools\\test_units.py

所有用例失败会打印 FAIL 并以非零码退出(便于以后接 CI).
覆盖: 转写重试/超时、stream 收句、切句边界(不重叠)、强制切句标记、
      真实停口计算、CSV 小数、TTS 空译文/写失败告警、exe 路径校验.
"""
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import contextlib
import urllib.error

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pipeline  # noqa: E402
import model_paths  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok    {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


# --------------------------------------------------------------------------- 辅助
def bare_server_asr(ws=512):
    """造一个不启动 server/线程的 FireRedServerAsr, 只测纯逻辑."""
    a = object.__new__(pipeline.FireRedServerAsr)
    a.model = ""
    a.pre_roll = int(0.30 * pipeline.SAMPLE_RATE)
    a.max_utt_samples = 0
    a._buf = np.zeros(0, dtype=np.float32)
    a._next_win = 0
    a._in_speech = False
    a._speech_start = 0
    a._raw_start = None
    a._last_raw_end = 0
    a._ws = ws
    a._utt_q = queue.Queue()
    a.finals = queue.Queue()
    a._pending = 0
    a._lock = threading.Lock()
    a.last_meta = {}
    return a


class FakeHttpResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# --------------------------------------------------------------------------- 用例
def test_firered_exe_explicit_path():
    """H3: 显式指定的 exe 不存在时必须报错, 不能静默回退"""
    missing = os.path.join(tempfile.gettempdir(), "no_such_crispasr.exe")
    try:
        pipeline._find_firered_exe(missing)
        check("H3 显式 exe 路径无效时报错", False, "没有抛异常")
    except FileNotFoundError:
        check("H3 显式 exe 路径无效时报错", True)
    with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as f:
        f.write(b"MZ")
        tmp = f.name
    try:
        check("H3 显式 exe 路径有效时直接使用", pipeline._find_firered_exe(tmp) == tmp)
    finally:
        os.unlink(tmp)


def test_transcribe_retry():
    """H1: 5xx/网络错误要重试, 4xx 直接失败"""
    calls = {"n": 0}
    orig = pipeline.urllib.request.urlopen

    def fake(urlopen_req=None, timeout=None):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise urllib.error.HTTPError("http://x", 503, "busy", {}, None)
        return FakeHttpResponse({"text": "你好"})

    a = object.__new__(pipeline.FireRedServerAsr)
    a.url = "http://127.0.0.1:1"
    a._http_timeout = 1.0
    a._http_retries = 2
    pipeline.urllib.request.urlopen = fake
    try:
        text = a._transcribe(np.zeros(1600, dtype=np.float32))
        check("H1 前两次 503 后重试成功", text == "你好" and calls["n"] == 3,
              f"text={text!r} calls={calls['n']}")
    except Exception as e:
        check("H1 前两次 503 后重试成功", False, f"异常 {e}")
    finally:
        pipeline.urllib.request.urlopen = orig

    # 4xx 不重试
    calls["n"] = 0

    def fake_404(req=None, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("http://x", 404, "nope", {}, None)

    pipeline.urllib.request.urlopen = fake_404
    try:
        a._transcribe(np.zeros(1600, dtype=np.float32))
        check("H1 4xx 不重试", False, "没有抛异常")
    except Exception:
        check("H1 4xx 不重试", calls["n"] == 1, f"calls={calls['n']}")
    finally:
        pipeline.urllib.request.urlopen = orig


class FakeStreamAsr(pipeline.FireRedAsr):
    """不启动子进程的 stream ASR, 用于测 finish() 收句"""

    def __init__(self, items):
        self._items = list(items)
        self.accepted = 0

    def accept(self, samples):
        self.accepted += 1

    def poll(self):
        if self._items:
            return self._items.pop(0)
        return None


def test_stream_finish_collects_all():
    """H2: stream 模式 finish() 要收齐所有句子, 不是只返回第一句"""
    asr = FakeStreamAsr(["第一句", "第二句", "第三句"])
    out = asr.finish(timeout=5.0, quiet_s=0.2)
    check("H2 stream finish 收齐所有句子",
          out == "第一句 第二句 第三句", f"out={out!r}")


def test_emit_no_overlap():
    """M1: 相邻两句的送解码音频不能重叠(以前 post-roll 会重复计入)"""
    a = bare_server_asr()
    n = pipeline.SAMPLE_RATE
    buf = np.concatenate([
        np.zeros(int(0.5 * n), dtype=np.float32),   # 前置静音
        np.ones(int(1.0 * n), dtype=np.float32),     # "语音"
        np.zeros(int(0.5 * n), dtype=np.float32),   # 后置静音
    ])
    a._buf = buf
    a._in_speech = True
    a._speech_start = int(0.5 * n)
    a._raw_start = int(0.5 * n)
    a._last_raw_end = int(1.5 * n)
    cut = int(1.7 * n)
    s0 = max(0, a._speech_start - a.pre_roll)   # emit 之前先算, emit 会重置 _speech_start
    a._emit(cut)
    utt, meta = a._utt_q.get_nowait()
    check("M1 送解码音频不超过切点", len(utt) == cut - s0,
          f"len={len(utt)} expect={cut - s0}")
    check("M1 缓冲裁剪到切点", len(a._buf) == len(buf) - cut and a._next_win == 0,
          f"buf={len(a._buf)} next_win={a._next_win}")


def test_emit_real_speech_end():
    """M8: 端到端延时要以"真实停口"为起点(主 VAD 会保持 True, 不能直接用)"""
    a = bare_server_asr()
    n = pipeline.SAMPLE_RATE
    a._buf = np.ones(int(2.0 * n), dtype=np.float32)
    a._in_speech = True
    a._speech_start = 0
    a._raw_start = 0
    a._last_raw_end = int(1.0 * n)      # 真实语音在 1s 处结束
    cut = int(1.0 * n + 1.2 * n)        # 端点在真实停口后 1.2s
    a._emit(cut)
    utt, meta = a._utt_q.get_nowait()
    gap = meta["t_endpoint"] - meta["t_speech_end"]
    check("M8 真实停口 = 端点 - 静音间隙", abs(gap - 1.2) < 0.02, f"gap={gap:.3f}s")
    check("M8 语音时长按逐窗结果算", abs(meta["speech_s"] - 1.0) < 0.02,
          f"speech_s={meta['speech_s']:.3f}")


def test_emit_forced_flag():
    """M3: 强制切句要打标记, 供上层不统计端到端延时"""
    a = bare_server_asr()
    a._buf = np.ones(int(1.0 * pipeline.SAMPLE_RATE), dtype=np.float32)
    a._in_speech = True
    a._speech_start = 0
    a._raw_start = 0
    a._last_raw_end = len(a._buf)
    a._emit(len(a._buf), forced=True)
    utt, meta = a._utt_q.get_nowait()
    check("M3 强制切句带 forced 标记", meta.get("forced") is True)


def test_latency_csv_speech_s():
    """M2: CSV 里 speech_s 要保留小数"""
    path = os.path.join(tempfile.mkdtemp(), "lat.csv")
    rec = pipeline.LatencyRecorder(path)
    rec.add(zh="a", en="b", asr_ms=867.4, queue_ms=71.2, mt_ms=939.0,
            tts_first_ms=421.0, tts_total_ms=5365.0, e2e_ms=2298.0, speech_s=5.53)
    rec.close()
    with open(path, encoding="utf-8") as f:
        row = f.read().splitlines()[1].split(",")
    check("M2 CSV speech_s 保留 2 位小数", row[-1] == "5.53", f"row={row}")
    check("M2 CSV 毫秒字段取整", row[3] == "867", f"row={row}")


def test_tts_empty_text_warns():
    """H5: 译文没有可朗读字符时要给出提示"""
    t = object.__new__(pipeline.Tts)
    t.tts = type("FakeTts", (), {"sample_rate": 22050})()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        samples, sr, t_first, n = t.synth("你好，没有英文", play=False)
    check("H5 无可朗读字符时返回空音频", len(samples) == 0)
    check("H5 无可朗读字符时打印提示", "无可朗读字符" in buf.getvalue(),
          buf.getvalue())


def test_tts_write_failure_warns():
    """M5: 输出设备写失败不能静默"""
    t = object.__new__(pipeline.Tts)

    class BadOut:
        def write(self, data):
            raise OSError("device gone")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = t._write_chunk(BadOut(), np.zeros(10, dtype=np.float32),
                            22050, 22050, 1)
    check("M5 写失败返回 False", ok is False)
    check("M5 写失败打印提示", "输出写入失败" in buf.getvalue(), buf.getvalue())


def test_resample_continuity():
    """重采样必须跨块连续(整数倍率/非整数倍率)"""
    x = np.sin(np.arange(4800) * 0.05).astype(np.float32)
    st = {}
    parts = []
    for i in range(0, len(x), 800):
        parts.append(pipeline.resample_audio(x[i:i + 800], 48000, 16000, st))
    y = np.concatenate(parts)
    ref = pipeline.resample_audio(x, 48000, 16000)
    check("重采样整数倍率长度一致", len(y) == len(ref), f"{len(y)} vs {len(ref)}")
    check("重采样整数倍率数值接近", np.max(np.abs(y[:len(ref)] - ref)) < 0.02)


def test_find_tts_onnx_picks_matching_name():
    """L6: 目录里有多个 .onnx 时要挑和目录名对得上的那个"""
    root = tempfile.mkdtemp()
    model_dir = os.path.join(root, "vits-piper-en_US-ryan-medium")
    os.makedirs(model_dir)
    for name in ("zzz_other.onnx", "en_US-ryan-medium.onnx", "model.onnx"):
        open(os.path.join(model_dir, name), "wb").close()
    picked = os.path.basename(pipeline._find_tts_onnx(model_dir))
    check("L6 多个 onx 时按目录名匹配", picked == "en_US-ryan-medium.onnx", picked)

    d2 = tempfile.mkdtemp()
    open(os.path.join(d2, "a.onnx"), "wb").close()
    only = os.path.basename(pipeline._find_tts_onnx(d2))
    check("L6 只有一个 onnx 时直接用", only == "a.onnx", only)

    # 兜底: 谁都匹配不上时按文件名长度挑, 同长度要可复现(不能靠 listdir 顺序)
    d3 = tempfile.mkdtemp()
    for name in ("b.onnx", "a.onnx"):
        open(os.path.join(d3, name), "wb").close()
    picks = {os.path.basename(pipeline._find_tts_onnx(d3)) for _ in range(5)}
    check("L6 兜底选择可复现", len(picks) == 1, str(picks))


def test_tts_model_kind_and_voice_count():
    """L6: 有 voices.bin 的目录按 Kokoro 加载(音色向量单独放一个文件)"""
    root = tempfile.mkdtemp()
    kokoro = os.path.join(root, "kokoro-int8-multi-lang-v1_1")
    os.makedirs(kokoro)
    # 一个音色 510x1x256 个 float32
    per_voice = 510 * 256 * 4
    with open(os.path.join(kokoro, "voices.bin"), "wb") as f:
        f.write(b"\0" * (per_voice * 3))
    check("L6 voices.bin -> kokoro", model_paths.tts_model_kind(kokoro) == "kokoro",
          model_paths.tts_model_kind(kokoro))
    check("L6 kokoro 音色数按 voices.bin 大小算",
          model_paths.kokoro_voice_count(kokoro) == 3,
          model_paths.kokoro_voice_count(kokoro))

    vits = os.path.join(root, "vits-piper-en_US-ryan-medium")
    os.makedirs(vits)
    open(os.path.join(vits, "model.onnx"), "wb").close()
    check("L6 没有 voices.bin -> vits", model_paths.tts_model_kind(vits) == "vits",
          model_paths.tts_model_kind(vits))
    check("L6 非 kokoro 目录音色数 0", model_paths.kokoro_voice_count(vits) == 0)

    check("L6 目录不存在时按 vits 处理",
          model_paths.tts_model_kind(os.path.join(root, "nope")) == "vits")


def test_voice_activity_rms_backend():
    """L6: RMS 判定: 连续 3 块超阈值才算有人声, 中间掉一块就清零"""
    va = pipeline.VoiceActivity(backend="rms", rms_threshold=0.01)
    check("RMS: 没声音时不算有人声", va.speaking(0.001) is False)
    check("RMS: 第 1 块还没到 3 块", va.speaking(0.05) is False)
    check("RMS: 第 2 块还没到 3 块", va.speaking(0.05) is False)
    check("RMS: 第 3 块才判定有人声", va.speaking(0.05) is True)
    va.reset()
    check("RMS: reset 后从头数", va.speaking(0.05) is False)
    va.speaking(0.05)
    va.speaking(0.05)
    check("RMS: 中间静音会把计数清零", va.speaking(0.001) is False)
    check("RMS: 没有 VAD 时 is_speech 恒为 False", va.is_speech() is False)


def test_voice_activity_silero_missing_model():
    """L6: Silero 模型不在时要报错, 上层才能退回 RMS(不能静默用错模型)"""
    old = pipeline.MODELS
    pipeline.MODELS = tempfile.mkdtemp()
    try:
        raised = False
        try:
            pipeline.VoiceActivity(backend="silero")
        except FileNotFoundError:
            raised = True
        check("Silero 模型缺失时报错", raised)
    finally:
        pipeline.MODELS = old


def test_restore_punctuation():
    """L6: 标点恢复: 有模型就用, 没模型/出错了就用原文(不能把整句话丢掉)"""
    class FakeRestorer:
        def __init__(self, out=None, boom=False):
            self.out = out
            self.boom = boom

        def add(self, text):
            if self.boom:
                raise RuntimeError("boom")
            return self.out

    text = "今天我们讨论三个问题第一个是预算问题"
    check("标点: 有模型时用模型的输出",
          pipeline.restore_punctuation(text, FakeRestorer("今天我们讨论三个问题。")) == "今天我们讨论三个问题。")
    check("标点: 没有模型时保持原文",
          pipeline.restore_punctuation(text, None) == text)
    check("标点: 空文本原样返回",
          pipeline.restore_punctuation("", FakeRestorer("x")) == "")
    check("标点: 模型出错时退回原文",
          pipeline.restore_punctuation(text, FakeRestorer(boom=True)) == text)
    check("标点: 模型返回空时退回原文",
          pipeline.restore_punctuation(text, FakeRestorer("")) == text)


def test_find_punct_model():
    """L6: 标点模型按 models/punct/*/model*.onnx 找; 没有就返回 None"""
    root = tempfile.mkdtemp()
    old = model_paths.PUNCT_DIR
    model_paths.PUNCT_DIR = os.path.join(root, "punct")
    try:
        check("标点: 没有目录时返回 None", model_paths.find_punct_model() is None)
        os.makedirs(model_paths.PUNCT_DIR)
        check("标点: 空目录时返回 None", model_paths.find_punct_model() is None)
        d = os.path.join(model_paths.PUNCT_DIR, "sherpa-onnx-punct-ct-transformer")
        os.makedirs(d)
        open(os.path.join(d, "model.int8.onnx"), "wb").close()
        found = model_paths.find_punct_model()
        check("标点: 能找到 model*.onnx",
              found is not None and found.endswith("model.int8.onnx"), str(found))
        # 目录里的其它文件不能被当成模型
        open(os.path.join(d, "tokens.json"), "wb").close()
        check("标点: 仍然只认 onnx",
              os.path.basename(model_paths.find_punct_model()).endswith(".onnx"))
    finally:
        model_paths.PUNCT_DIR = old


def test_port_in_use():
    """L4: 要能区分"端口被抢"和"模型坏了", 前者才值得换端口重试"""
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        busy = pipeline._port_in_use(port)
    finally:
        s.close()
    check("L4 占用中的端口判定为已占用", busy is True)
    check("L4 释放后的端口判定为空闲", pipeline._port_in_use(port) is False)


def test_open_log_appends_and_survives_locked_file():
    """L5: 日志要追加写; 截断失败(别的实例开着)也不能把日志整个丢掉"""
    a = object.__new__(pipeline.FireRedServerAsr)
    d = tempfile.mkdtemp()
    path = os.path.join(d, "srv.log")
    with open(path, "wb") as f:
        f.write(b"x" * (5 * 1024 * 1024 + 10))   # 超过 5MB 上限
    # 模拟另一个实例正开着这个文件(Windows 下 os.remove 会失败)
    holder = open(path, "ab")
    try:
        log = a._open_log(path)
        check("L5 文件被占用时仍返回可用日志句柄", log != subprocess.DEVNULL, repr(log))
        log.write(b"hello")
        log.flush()
        log.close()
    finally:
        holder.close()
    with open(path, "rb") as f:
        data = f.read()
    check("L5 日志是追加而不是覆盖", b"hello" in data and b"x" in data,
          f"len={len(data)}")
    check("L5 截断失败时保留原文件", len(data) > 5 * 1024 * 1024, f"len={len(data)}")


def test_transcribe_timeout_override():
    """预热要能单独指定短超时/不重试, 否则失败时启动会拖成几分钟"""
    calls = {"n": 0}
    orig = pipeline.urllib.request.urlopen

    def fake(req=None, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("http://x", 503, "busy", {}, None)

    a = object.__new__(pipeline.FireRedServerAsr)
    a.url = "http://127.0.0.1:1"
    a._http_timeout = 30.0
    a._http_retries = 2
    pipeline.urllib.request.urlopen = fake
    try:
        a._transcribe(np.zeros(1600, dtype=np.float32), timeout=1.0, retries=0)
        check("T 预热指定 retries=0 时不重试", False, "没有抛异常")
    except Exception:
        check("T 预热指定 retries=0 时不重试", calls["n"] == 1, f"calls={calls['n']}")
    finally:
        pipeline.urllib.request.urlopen = orig


def test_sherpa_endpoint_rules():
    """rule1 是"还没解出内容"时的保护性地板, rule2 才是正常路径的收句阈值"""
    r1, r2 = pipeline._sherpa_endpoint_rules(1.0)
    check("端点规则 默认 rule1 地板 2.4", (r1, r2) == (2.4, 1.0), f"{r1},{r2}")
    r1, r2 = pipeline._sherpa_endpoint_rules(3.0)
    check("端点规则 rule1 不低于 rule2", (r1, r2) == (3.0, 3.0), f"{r1},{r2}")
    r1, r2 = pipeline._sherpa_endpoint_rules(1.0, rule1_floor=1.0)
    check("端点规则 rule1 可被显式调低", (r1, r2) == (1.0, 1.0), f"{r1},{r2}")
    r1, r2 = pipeline._sherpa_endpoint_rules(1.0, rule1_floor=0.5)
    check("端点规则 rule1 仍不小于 rule2", (r1, r2) == (1.0, 1.0), f"{r1},{r2}")


def test_make_asr_passes_rule1():
    """--endpoint-rule1 要一路传到 sherpa 的端点规则里"""
    captured = {}

    class FakeStreamingAsr:
        def __init__(self, num_threads=4, silence=0.8, rule1=2.4, max_utt_secs=None,
                     punct=None):
            captured["silence"] = silence
            captured["rule1"] = rule1
            captured["max_utt_secs"] = max_utt_secs
            captured["punct"] = punct

    class Args:
        asr_backend = "sherpa"
        endpoint_silence = 1.2
        endpoint_rule1 = 0.8
        max_utt_secs = 9.0

    orig = pipeline.StreamingAsr
    orig_punct = pipeline.make_punctuation
    pipeline.StreamingAsr = FakeStreamingAsr
    # 标点恢复器用假的(别在单测里加载真模型)
    pipeline.make_punctuation = lambda enabled=True, num_threads=4: ("RESTORER", enabled)
    try:
        pipeline.make_asr(Args())
    finally:
        pipeline.StreamingAsr = orig
        pipeline.make_punctuation = orig_punct
    check("make_asr 把 endpoint_rule1 传给 StreamingAsr",
          captured.get("rule1") == 0.8 and captured.get("silence") == 1.2,
          str(captured))
    check("make_asr 把 max_utt_secs 传给 StreamingAsr",
          captured.get("max_utt_secs") == 9.0, str(captured))
    check("make_asr 把标点恢复器传给 StreamingAsr",
          captured.get("punct") == ("RESTORER", True), str(captured))


def test_split_clauses():
    """长句按标点边界切小句: 不丢字、不重字、优先按标点切"""
    sp = pipeline.split_clauses

    check("短句不切", sp("你好。", 60) == ["你好。"])
    check("关闭切句时原样返回", sp("你好。今天天气不错。", 0) == ["你好。今天天气不错。"])
    check("空文本切出空列表", sp("   ", 60) == [])
    check("按句末标点切开(几句话攒到上限为止)",
          sp("第一句。第二句。第三句。", 8) == ["第一句。第二句。", "第三句。"],
          str(sp("第一句。第二句。第三句。", 8)))
    check("一句太长时按字数硬切",
          len(sp("这一句特别特别长长长长长长长长长长。", 10)) > 1,
          str(sp("这一句特别特别长长长长长长长长长长。", 10)))
    check("没超上限就不切",
          sp("第一句。第二句。第三句。", 20) == ["第一句。第二句。第三句。"],
          str(sp("第一句。第二句。第三句。", 20)))

    # 不丢字不重字: 去掉空白后拼回去必须和原文一样
    for text, limit in [("第一句。第二句。第三句。", 8),
                        ("很长的一句话没有标点只能硬切", 6),
                        ("Hello world. How are you?", 10),
                        ("甲，乙，丙。", 4),
                        ("第一句很长很长很长很长很长很长很长。第二句。", 12)]:
        got = "".join(sp(text, limit)).replace(" ", "")
        want = text.replace(" ", "")
        check(f"切句不丢字不重字(上限{limit})", got == want, f"{got!r} != {want!r}")

    # 没标点的时候按字数硬切, 但别把英文单词切开
    check("硬切时不把英文单词切开",
          " ".join(sp("alpha beta gamma delta", 12)) == "alpha beta gamma delta",
          str(sp("alpha beta gamma delta", 12)))

    # 英文半角句号也要断句, 但小数点不能断
    check("英文半角句号断句",
          sp("Price is 3.14. Now it is ready.", 16) == ["Price is 3.14.", "Now it is ready."],
          str(sp("Price is 3.14. Now it is ready.", 16)))
    check("小数点不当句号断",
          pipeline._split_keep("3.14. Yes.", ".") == ["3.14.", " Yes."],
          str(pipeline._split_keep("3.14. Yes.", ".")))
    # 子句标点切开的小段也要攒到上限, 不然一个逗号就发一个任务太碎
    check("子句标点切开后也攒到上限",
          sp("一一一一一，二二二二二，三三三三三，四四四四四。", 16)
          == ["一一一一一，二二二二二，", "三三三三三，四四四四四。"],
          str(sp("一一一一一，二二二二二，三三三三三，四四四四四。", 16)))


def test_clause_segmenter():
    """强制切句在最后一个子句边界切开: 前面立刻发, 末尾半截尾巴接到下一句"""
    seg = pipeline.ClauseSegmenter(max_chars=60)

    out = seg.feed("今天天气不错。", forced=False, now=0.0)
    check("普通句子原样发出", out == ["今天天气不错。"], str(out))

    seg = pipeline.ClauseSegmenter(max_chars=60)
    out = seg.feed("我们今天要讨论三个问题，第一个是", forced=True, now=0.0)
    check("强制切句时前面完整子句立刻发、只留末尾半截",
          out == ["我们今天要讨论三个问题，"], str(out))
    out = seg.feed("预算问题，第二个是人力问题。", forced=False, now=1.0)
    check("尾巴接到下一句开头",
          out == ["第一个是预算问题，第二个是人力问题。"], str(out))

    # firered 实测行为: 就算按时间硬切在半截, 也常在末尾补句号/问号
    seg = pipeline.ClauseSegmenter(max_chars=60)
    out = seg.feed("首先采集麦克风音频，然后送入语音.", forced=True, now=0.0)
    check("末尾被 ASR 补了句号也照样留尾巴",
          out == ["首先采集麦克风音频，"], str(out))
    out = seg.feed("识别模型得到中文文本。", forced=False, now=1.0)
    check("补上标点后的尾巴接到下一句能接回原词",
          out == ["然后送入语音识别模型得到中文文本。"], str(out))

    # 正好停在子句边界上(末尾就是逗号/句号)没什么可留的, 全发
    seg = pipeline.ClauseSegmenter(max_chars=60)
    check("正好停在标点上时不硬留尾巴",
          seg.feed("我们今天先讨论到这里，", forced=True, now=0.0)
          == ["我们今天先讨论到这里，"], str(seg.feed("", forced=True, now=1.0)))

    seg = pipeline.ClauseSegmenter(max_chars=60)
    out = seg.feed("这是一句没有标点的话", forced=True, now=0.0)
    check("没有标点时不留尾巴(不然整句一直憋着)",
          out == ["这是一句没有标点的话"], str(out))

    seg = pipeline.ClauseSegmenter(max_chars=60, carry_ttl=5.0)
    seg.feed("我们今天要讨论三个问题，第一个是", forced=True, now=0.0)
    out = seg.feed("换成新话题了。", forced=False, now=100.0)
    check("尾巴过期后不拼到新话题上",
          out == ["第一个是", "换成新话题了。"], str(out))


def test_config_roundtrip():
    """配置存盘再读回来必须一模一样(TOML 没有 null, 空值统一用 "")"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    cfg["asr"]["backend"] = "firered"
    cfg["mt"]["backend"] = "llama"
    cfg["audio"]["mic"] = 60
    cfg["audio"]["out_device"] = None
    cfg["asr"]["max_utt_secs"] = 8.0
    path = os.path.join(tempfile.mkdtemp(), "cfg.toml")
    vc.save_config(cfg, path)
    back, note = vc.load_config(path)
    check("配置存读往返一致", back == cfg, note or "")
    check("配置空值存成空串再还原成 None",
          back["audio"]["out_device"] is None, repr(back["audio"]["out_device"]))


def test_args_to_cli():
    """后端参数一律传下去: 命令行改后端时, 配置里同组的值不能被丢掉"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    cfg["mt"]["backend"] = "opus"
    cfg["asr"]["backend"] = "sherpa"
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("MT=opus 时也传 llama 参数(改后端时配置值不能丢)",
          "--llama-url" in argv and "--mt-backend" in argv, str(argv))
    cfg["mt"]["backend"] = "llama"
    cfg["asr"]["backend"] = "firered"
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("MT=llama 时传 llama 参数", "--llama-url" in argv, str(argv))
    check("ASR=firered 时传 firered 参数",
          "--asr-backend" in argv and "firered" in argv and "--firered-mode" in argv,
          str(argv))
    check("ASR=firered 时也传 endpoint 参数", "--endpoint-silence" in argv, str(argv))
    check("ASR 参数都传下去(切句上限等)",
          "--max-clause-chars" in argv and "--max-utt-secs" not in argv, str(argv))
    cfg["tts"]["voice_id"] = 2
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("音色号传下去", argv[argv.index("--tts-voice") + 1] == "2", str(argv))
    check("抢话判定方式传下去",
          argv[argv.index("--vad-backend") + 1] == "silero", str(argv))
    check("默认不传 --no-punctuation(默认补标点)", "--no-punctuation" not in argv, str(argv))
    cfg["asr"]["punctuation"] = False
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("关掉标点恢复时传 --no-punctuation", "--no-punctuation" in argv, str(argv))


def test_args_to_cli_backend_override():
    """命令行改后端时, 配置里同组的值不能被悄悄丢掉。

    以前 args_to_cli 按当前后端门控参数组: 配置写 mt.backend=opus +
    llama_url=..., 命令行再加 --mt-backend llama, 那组参数就被丢了,
    静默回落成 pipeline.py 的默认值。
    """
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    cfg["mt"]["backend"] = "opus"
    cfg["mt"]["llama_url"] = "http://127.0.0.1:9999"
    cfg["mt"]["llama_timeout"] = 12.5
    argv = vc.args_to_cli(vc.build_args(cfg))
    # 模拟命令行追加 --mt-backend llama(argparse: 后给的值覆盖先给的)
    argv = argv + ["--mt-backend", "llama"]
    ns = pipeline.build_parser().parse_args(argv[1:])
    check("改后端后 llama_url 仍是配置里的值",
          ns.llama_url == "http://127.0.0.1:9999", ns.llama_url)
    check("改后端后 llama_timeout 仍是配置里的值",
          abs(ns.llama_timeout - 12.5) < 1e-6, str(ns.llama_timeout))
    check("改后端确实生效", ns.mt_backend == "llama", ns.mt_backend)


def test_config_bom_and_bad_values():
    """配置带 BOM / 值写错时, 要能读进来并给出提示, 而不是整份丢掉或崩掉"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    d = tempfile.mkdtemp()

    # 1) 带 BOM 的 TOML(Windows 记事本另存为会带): 整份必须读进来
    p = os.path.join(d, "bom.toml")
    with open(p, "wb") as f:
        f.write(b'\xef\xbb\xbf[mt]\nbackend = "llama"\nllama_timeout = 7.5\n')
    cfg, note = vc.load_config(p)
    check("带 BOM 的配置能读进来",
          cfg["mt"]["backend"] == "llama" and abs(cfg["mt"]["llama_timeout"] - 7.5) < 1e-6,
          str(note))
    check("带 BOM 的配置不该报读不了", not (note and "读不了" in note), str(note))

    # 2) 值类型写错: 按默认值处理并给提示, 不能让 build_args 崩
    p2 = os.path.join(d, "bad.toml")
    with open(p2, "w", encoding="utf-8") as f:
        f.write('[mt]\nbackend = "llama"\nmax_tokens = "many"\n'
                '[asr]\nbackend = "sherpa"\nendpoint_silence = "abc"\n')
    cfg2, note2 = vc.load_config(p2)
    check("类型错的配置被换成默认值", cfg2["mt"]["max_tokens"] == 256,
          repr(cfg2["mt"]["max_tokens"]))
    check("类型错的配置有提示", bool(note2) and "max_tokens" in note2, str(note2))
    try:
        vc.build_args(cfg2)
        check("类型错的配置还能正常 build_args", True)
    except Exception as e:
        check("类型错的配置还能正常 build_args", False, f"{type(e).__name__}: {e}")

    # 3) 枚举值写错: 退回默认值
    p3 = os.path.join(d, "enum.toml")
    with open(p3, "w", encoding="utf-8") as f:
        f.write('[asr]\nbackend = "whisper"\n')
    cfg3, note3 = vc.load_config(p3)
    check("枚举值写错退回默认值", cfg3["asr"]["backend"] == "sherpa",
          repr(cfg3["asr"]["backend"]))
    check("枚举值写错有提示", bool(note3) and "asr.backend" in note3, str(note3))

    # 4) 正常的配置不该有任何提示
    p4 = os.path.join(d, "ok.toml")
    with open(p4, "w", encoding="utf-8") as f:
        f.write('[mt]\nbackend = "llama"\nmax_tokens = 128\n'
                '[asr]\nendpoint_silence = 1.2\n')
    cfg4, note4 = vc.load_config(p4)
    check("正常配置没有提示", note4 is None, str(note4))
    check("正常配置的值原样保留", cfg4["mt"]["max_tokens"] == 128, str(cfg4["mt"]))


def test_session_eof_not_leaked_to_next_run():
    """上一轮进程的"输出到头"哨兵不能被下一轮当成"这轮结束了"

    以前哨兵不带身份, 跨轮次串味: 界面会误报退出, 还会把新一轮的事件文件
    当成上一轮的收掉 -> 新一轮的中英对照整轮空白。
    """
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import session as sessmod

    s = sessmod.Session()

    class FakeProc:
        def __init__(self):
            self.returncode = 0

        def poll(self):
            return self.returncode

    old = FakeProc()
    s.proc = old
    s.lines.put(sessmod._Eof(old))          # 上一轮的哨兵
    s.proc = FakeProc()                       # 新一轮的进程
    out = s.read_lines()
    code, exited = s.take_exit()
    check("上一轮的哨兵不算这一轮退出", exited is False, str((code, exited)))
    check("上一轮的哨兵不会带出日志行", out == [], str(out))

    # 这一轮自己的哨兵要能正常报出来
    new = s.proc
    s.lines.put(sessmod._Eof(new))
    s.read_lines()
    code, exited = s.take_exit()
    check("这一轮的哨兵正常报退出", exited is True, str((code, exited)))


def test_open_log_file_restores_stdout():
    """关了日志文件之后 sys.stdout 要还原回去, 不然之后的 print 全炸"""
    d = tempfile.mkdtemp()
    path = os.path.join(d, "vt.log")
    orig = sys.stdout
    tee = pipeline.open_log_file(path)
    check("开日志后 stdout 被包成 tee", sys.stdout is not orig)
    print("hello tee")
    tee.close()
    check("关日志后 stdout 还原了", sys.stdout is orig, repr(sys.stdout))
    try:
        print("还能正常打印")
        check("关日志后还能正常打印", True)
    except Exception as e:
        check("关日志后还能正常打印", False, f"{type(e).__name__}: {e}")
    with open(path, "r", encoding="utf-8") as f:
        check("日志内容落盘了", "hello tee" in f.read())


def test_log_file_config():
    """日志落盘是可选的: 不配不传, 配了传绝对路径(相对路径按仓库根解析)"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("不配 log_file 时不传 --log-file", "--log-file" not in argv, str(argv))
    cfg["run"]["log_file"] = "logs/vt.log"
    ns = vc.build_args(cfg)
    argv = vc.args_to_cli(ns)
    idx = argv.index("--log-file") if "--log-file" in argv else -1
    check("配了 log_file 时传 --log-file", idx >= 0, str(argv))
    check("log_file 相对路径解析成绝对路径",
          idx >= 0 and os.path.isabs(argv[idx + 1]) and argv[idx + 1].endswith("vt.log"),
          str(argv))


def test_job_queue_barge_in_keeps_pending():
    """打断(barge-in)不能把排队没播的句子弄丢, 也不能作废它们"""
    jq = pipeline.JobQueue()
    jq.put("第一句", {})
    jq.put("第二句", {})
    jq.put("第三句", {})
    kept = jq.bump()
    check("打断时保留排队里的句子", kept == 3, str(kept))
    got = []
    while True:
        item = jq.take()
        if item is None:
            break
        got.append(item[1])
    check("排队里的句子顺序不变", got == ["第一句", "第二句", "第三句"], str(got))
    check("打断后 generation 递增", jq.gen == 1, str(jq.gen))


def test_job_queue_stale_job_not_dropped():
    """被打断前的旧任务重新盖上 generation, worker 才不会当成过期任务丢掉"""
    jq = pipeline.JobQueue()
    jq.put("排队中的", {})
    jq.bump()                       # 打断: generation 变了
    item = jq.take()
    check("打断后取到的任务 generation 是新的", item[0] == jq.gen,
          f"{item[0]} vs {jq.gen}")


def test_job_queue_restore_front():
    """被打断的那句塞回队首, 下一个就播它(不会排到新句后面)"""
    jq = pipeline.JobQueue()
    jq.put("排队的", {})
    jq.restore_front("被打断的", {})
    check("队首标记为要等停口", jq.front_needs_silence())
    first = jq.take()
    check("先取到的是被打断那句", first[1] == "被打断的", str(first[1]))
    check("取出来后清掉等停口标记", not first[2].get("wait_silence"))
    normal = jq.take()
    check("普通队列的句子还在后面", normal[1] == "排队的", str(normal[1]))
    check("取空了", jq.take() is None)


def test_job_queue_clear():
    """退出时要能把队列清空"""
    jq = pipeline.JobQueue()
    jq.put("一句", {})
    jq.restore_front("补播", {})
    jq.clear()
    check("清空后取不到任务", jq.take() is None)
    check("清空后队列长度是 0", jq.pending() == 0)


def test_job_queue_restore_bounded():
    """连续抢话时同一句不能无限补播, 再被打断就放弃"""
    jq = pipeline.JobQueue()
    meta = {}
    check("第一次放回队首成功", jq.restore_front("反复被打断的", meta))
    jq.take()
    check("第二次放回被拒(不再补播)", not jq.restore_front("反复被打断的", meta))
    check("队列里没有残留", jq.pending() == 0)

    # bump 不能把补播标记弄丢: 打断后仍要等停口, 否则刚补播又被截断
    jq2 = pipeline.JobQueue()
    m2 = {}
    jq2.restore_front("补播", m2)
    jq2.bump()
    check("打断后补播标记还在", jq2.front_needs_silence())


def test_has_speech_content():
    """firered 的静音误识别 <sil>? 不该当成一句话送去翻译/TTS"""
    for s in ("<sil>?", "？", "? </sil>", "…", "  <sil>  </sil>  "):
        check(f"过滤无内容转写 {s!r}", not pipeline.has_speech_content(s))
    for s in ("嗯", "go", "a", "123", "今天几号", "<sil>? 你好"):
        check(f"保留有内容转写 {s!r}", pipeline.has_speech_content(s))


def test_mt_empty_translation_retried():
    """模型返回空译文时要重试, 不能静默把句子丢掉"""
    calls = []

    class FakeTr(pipeline.LlamaTranslator):
        def __init__(self, outs):
            super().__init__(base_url="http://x", timeout=5, mode="completion")
            self.outs = list(outs)

        def _post(self, text):
            calls.append(text)
            return self.outs.pop(0) if self.outs else ""

    tr = FakeTr(["", "", "Is this really about English?"])
    out = tr.translate("真的这里讲的是英语吗")
    check("空译文会重试", len(calls) == 3, str(len(calls)))
    check("重试后拿到正常译文",
          out == "Is this really about English?", repr(out))

    tr2 = FakeTr(["", "", ""])
    try:
        tr2.translate("还是空的")
        check("一直空要报错而不是静默跳过", False, "没抛异常")
    except RuntimeError as e:
        check("一直空要报错而不是静默跳过", "空" in str(e) or "合格" in str(e), str(e))


def test_mt_chinese_echo_retried():
    """模型把中文原样抄回来(没翻)也算失败, 要重试"""
    calls = []

    class FakeTr(pipeline.LlamaTranslator):
        def __init__(self):
            super().__init__(base_url="http://x", timeout=5, mode="completion")

        def _post(self, text):
            calls.append(text)
            return "真的这里讲的是英语吗" if len(calls) == 1 else "Really, is it about English?"

    tr = FakeTr()
    out = tr.translate("真的这里讲的是英语吗")
    check("原样返回中文算没翻出来, 会重试", len(calls) == 2, str(len(calls)))
    check("重试后拿到英文译文", out == "Really, is it about English?", repr(out))


def test_cut_repetition():
    """模型复读(runaway)时要截断, 否则会连着念几十秒

    截断时保留原文的大小写和标点(之前是拿小写词表拼回来的, 整句变全小写)。
    """
    out = pipeline.cut_repetition("Just be " * 60)
    check("复读会被截断", out == "Just be", repr(out))
    out = pipeline.cut_repetition("just be, ... just be, ... just be, ... just be,")
    check("带标点的复读也会被截断", out == "just be, ...", repr(out))
    out = pipeline.cut_repetition("The first kind is called for and ALWAYS, and ALWAYS, and ALWAYS")
    check("正常前缀保留, 复读部分砍掉",
          out == "The first kind is called for and ALWAYS,", repr(out))
    for good in ("very very good", "No, no, no, I really do not want to go there",
                 "Well, this is written very clearly."):
        check("正常句子不动: %r" % good[:24], pipeline.cut_repetition(good) == good,
              repr(pipeline.cut_repetition(good)))


def test_mt_repetition_truncated():
    """译文复读时要截断再拿去播"""
    class FakeTr(pipeline.LlamaTranslator):
        def __init__(self):
            super().__init__(base_url="http://x", timeout=5, mode="completion")

        def _post(self, text):
            return "Just be " * 60

    tr = FakeTr()
    out = tr.translate("就是就别强强")
    check("复读的译文被截短", len(out) < 30 and out.lower().startswith("just be"), repr(out))


def test_doctor_alert():
    """doctor: 提示音开着但文件不在得报错; 关着就没这回事"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    from vt import doctor as doc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    c = doc.check_alert(cfg)
    check("提示音没开时 doctor 不报错", c.level == doc.OK, c.detail)
    cfg["audio"]["alert_enabled"] = True
    cfg["audio"]["alert_wav"] = os.path.join("vt", "assets", "alert.wav")
    c = doc.check_alert(cfg)
    check("提示音文件在时 doctor 通过", c.level == doc.OK, c.detail)
    cfg["audio"]["alert_wav"] = os.path.join("vt", "assets", "no_such_sound.wav")
    c = doc.check_alert(cfg)
    check("提示音文件不在时 doctor 报错", c.level == doc.ERROR, c.detail)


def test_alert_config():
    """提示音: 关着就不传参数, 开着了才传 wav 和间隔"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as vc
    cfg, _ = vc.load_config(os.path.join(tempfile.gettempdir(), "no_such_config.toml"))
    cfg["audio"]["alert_enabled"] = False
    argv = vc.args_to_cli(vc.build_args(cfg))
    check("提示音关着时不传 --alert-wav", "--alert-wav" not in argv, str(argv))
    check("默认配置里提示音是关的(行为和以前一样)",
          cfg["audio"]["alert_enabled"] is False)

    cfg["audio"]["alert_enabled"] = True
    cfg["audio"]["alert_wav"] = os.path.join("vt", "assets", "alert.wav")
    cfg["audio"]["alert_delay"] = 1.5
    ns = vc.build_args(cfg)
    argv = vc.args_to_cli(ns)
    check("提示音开着了传 --alert-wav", "--alert-wav" in argv, str(argv))
    check("提示音开着了传 --alert-delay", "--alert-delay" in argv, str(argv))
    check("提示音间隔按配置来", "1.5" in argv, str(argv))
    check("提示音路径解析成绝对路径",
          os.path.isabs(ns.alert_wav) and os.path.isfile(ns.alert_wav), str(ns.alert_wav))


def test_alert_sound():
    """提示音: wav 能读出来; 放完提示音要再等配置的间隔才放英文"""
    path = os.path.join(ROOT, "vt", "assets", "alert.wav")
    check("提示音文件在仓库里", os.path.isfile(path), path)
    if not os.path.isfile(path):
        return
    loaded = pipeline.load_wav_mono(path)
    check("提示音能读出来", loaded is not None)
    if loaded is None:
        return
    samples, sr = loaded
    check("提示音读成单声道", samples.ndim == 1, str(samples.shape))
    check("提示音不是空的", len(samples) > 1000, str(len(samples)))
    check("提示音采样率对得上", sr > 0, str(sr))

    # 用一个 0.1s 的小 wav 测时间, 别让测试等一秒多
    import struct
    import wave
    tmp = os.path.join(tempfile.mkdtemp(), "beep.wav")
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", 0) for _ in range(800)))

    t = object.__new__(pipeline.Tts)
    t._alert = pipeline.load_wav_mono(tmp)
    t.alert_delay = 0.2
    written = []

    class FakeOut:
        def write(self, data):
            written.append(data)

    t0 = time.perf_counter()
    ok = t._play_alert(FakeOut(), 8000, 1)
    spent = time.perf_counter() - t0
    check("提示音写进了输出流", len(written) == 1, str(len(written)))
    check("提示音放完了才算完", ok is True)
    check("放提示音+等间隔 >= 提示音时长+间隔",
          spent >= 0.1 + 0.2 - 0.02, f"{spent:.3f}s")

    # 不给提示音文件时直接跳过, 不该有任何等待
    t2 = object.__new__(pipeline.Tts)
    t2._alert = None
    t2.alert_delay = 5.0
    written2 = []

    class FakeOut2:
        def write(self, data):
            written2.append(data)

    t0 = time.perf_counter()
    t2._play_alert(FakeOut2(), 8000, 1)
    spent2 = time.perf_counter() - t0
    check("没配提示音就什么都不放", not written2, str(len(written2)))
    check("没配提示音时不等待", spent2 < 0.2, f"{spent2:.3f}s")

    # 采样率/声道不对时得转成输出流要的格式
    written3 = []

    class FakeOut3:
        def write(self, data):
            written3.append(data)

    t._play_alert(FakeOut3(), 16000, 2)
    check("提示音按输出流的采样率重采样",
          abs(len(written3[0]) - 1600) < 200, str(written3[0].shape))
    check("提示音按输出流的声道数铺开", written3[0].shape[1] == 2, str(written3[0].shape))


def test_alert_before_english():
    """放英文之前得先放提示音(顺序不能反), 中间还得隔够配置的秒数"""
    t = object.__new__(pipeline.Tts)

    class FakeTts:
        sample_rate = 22050

        def generate(self, text, sid=0, speed=1.0, callback=None):
            callback(np.zeros(100, dtype=np.float32), 1)

    t.tts = FakeTts()

    import struct
    import wave
    tmp = os.path.join(tempfile.mkdtemp(), "beep.wav")
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", 1000) for _ in range(800)))
    t._alert = pipeline.load_wav_mono(tmp)
    t.alert_delay = 0.3

    writes = []

    class FakeOut:
        def write(self, data):
            writes.append(data)

        def abort(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    t._open_output_stream = lambda device, sr: (FakeOut(), 22050, 1)
    t0 = time.perf_counter()
    t.synth("Hello there.", play=True)
    spent = time.perf_counter() - t0
    check("提示音和英文各写了一次", len(writes) == 2, str(len(writes)))
    if len(writes) == 2:
        check("先写的是提示音(比英文那一块长)",
              len(writes[0]) > len(writes[1]), str([len(w) for w in writes]))
    check("提示音和英文之间确实隔了间隔", spent >= 0.1 + 0.3 - 0.02, f"{spent:.3f}s")




def test_dev_label_parse():
    """设备下拉框的显示串 <-> 编号: 只看开头数字, 名字里带横杠/括号也不影响"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import gui
    check("设备显示串能解析出编号",
          gui._dev_parse("60 — Microphone (USB microphone)") == 60,
          str(gui._dev_parse("60 — Microphone (USB microphone)")))
    check("纯编号也能解析", gui._dev_parse("12") == 12)
    check("系统默认 -> None", gui._dev_parse(gui.DEV_DEFAULT) is None)
    check("空串 -> None", gui._dev_parse("") is None)
    check("名字里带横杠不影响解析",
          gui._dev_parse("7 — CABLE Input (VB-Audio Virtual Cable)") == 7)
    check("非法输入不炸", gui._dev_parse("abc") is None)


def test_output_sink_reuses_one_stream():
    """输出流整场只开一次: 第二次 open 只是复用, 打断用 abort, 结束才 close"""
    opened = []

    class FakeOut:
        def __init__(self):
            self.starts = 0
            self.aborts = 0
            self.stops = 0
            self.closes = 0
            self.writes = 0

        def start(self):
            self.starts += 1

        def write(self, data):
            self.writes += 1

        def abort(self):
            self.aborts += 1

        def stop(self):
            self.stops += 1

        def close(self):
            self.closes += 1

    def opener(device, sr):
        s = FakeOut()
        opened.append(s)
        return s, 22050, 1

    sink = pipeline.OutputSink(opener, device=7, preferred_sr=22050)
    s1, sr, ch = sink.open()
    check("第一次 open 真的开了流", len(opened) == 1, str(len(opened)))
    s2, _, _ = sink.open()
    check("第二次 open 不新开流", s2 is s1 and len(opened) == 1, str(len(opened)))
    check("复用时会把流重新拉起来", s1.starts >= 1, str(s1.starts))

    sink.abort()
    check("打断会 abort 掉声卡里没播完的", s1.aborts == 1, str(s1.aborts))
    sink.abort()
    check("重复打断也安全", s1.aborts == 2, str(s1.aborts))

    sink.close()
    check("结束时关掉流", s1.closes == 1 and s1.stops == 1, f"{s1.closes}/{s1.stops}")
    sink.close()
    check("重复 close 也安全", s1.closes == 1, str(s1.closes))


def test_synth_with_sink_keeps_stream_open():
    """给了 sink 就不该每句开关一次流(流是整场共用的)"""
    t = pipeline.Tts.__new__(pipeline.Tts)      # 不真的加载模型
    t.tts = None
    t.sample_rate = 22050
    t.alert_wav = None
    t.alert_delay = 0.0
    t._alert = None

    class FakeOut:
        def __init__(self):
            self.writes = 0
            self.closed = 0
            self.aborted = 0

        def start(self):
            pass

        def write(self, data):
            self.writes += 1

        def abort(self):
            self.aborted += 1

        def stop(self):
            pass

        def close(self):
            self.closed += 1

    class FakeTts:
        sample_rate = 22050

        def generate(self, text, sid=0, speed=1.0, callback=None):
            import numpy as np
            callback(np.zeros(100, dtype=np.float32), 1.0)

    t.tts = FakeTts()
    out = FakeOut()
    sink = pipeline.OutputSink(lambda device, sr: (out, 22050, 1))
    t.synth("Hello there.", play=True, sink=sink)
    check("用 sink 合成时流没有被关掉", out.closed == 0, str(out.closed))
    check("内容确实写出去了", out.writes >= 1, str(out.writes))
    t.synth("Hello again.", play=True, sink=sink)
    check("第二句还是同一个流(没有重开)", out.closed == 0 and out.writes >= 2,
          f"closed={out.closed} writes={out.writes}")


def test_job_queue_take_wakes_immediately():
    """worker 在 take() 里等着的时候, 一来句子要立刻醒(不能等 50ms 轮询)"""
    jq = pipeline.JobQueue()
    got = []

    def worker():
        item = jq.take(timeout=5.0)
        got.append(item)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    time.sleep(0.15)                     # 让 worker 先睡下
    t0 = time.perf_counter()
    jq.put("新句子", {})
    th.join(timeout=3.0)
    spent = time.perf_counter() - t0
    check("取到了新句子", len(got) == 1 and got[0][1] == "新句子", str(got))
    check("醒来不用等轮询那一圈(50ms)", spent < 0.05, f"{spent * 1000:.1f}ms")


def test_audio_queue_is_bounded():
    """麦克风队列满了要丢最老的块(延迟有界), 不能无限涨"""
    q = queue.Queue(maxsize=3)
    warned = []
    for i in range(3):
        pipeline._enqueue_audio(q, np.array([i], dtype=np.float32))
    check("没满的时候不丢", q.qsize() == 3 and not warned, str(q.qsize()))
    dropped = pipeline._enqueue_audio(q, np.array([3], dtype=np.float32),
                                      warn=lambda: warned.append(1))
    check("满了之后丢最老的块", dropped and q.qsize() == 3, str(q.qsize()))
    check("丢的是最老的那个", q.get_nowait()[0] == 1, str(q.get_nowait()))
    check("提示只给一次", len(warned) == 1, str(warned))


def test_event_reader_reads_in_bounded_chunks():
    """事件积压再多, 一次也不能读太多(不然界面会被一次几千条事件卡住)"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import events as evmod
    d = tempfile.mkdtemp()
    path = os.path.join(d, "events.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for i in range(5000):
            f.write('{"t": "zh", "id": %d, "zh": "句子%d"}\n' % (i, i))
    r = evmod.EventReader(path)
    first = r.read()
    check("一次读到的条数有上限", len(first) <= 500, str(len(first)))
    check("读到的是最前面的", first and first[0]["id"] == 0, str(first[:1]))
    # 分几次读完, 一条都不能少
    total = list(first)
    for _ in range(50):
        more = r.read()
        if not more:
            break
        total.extend(more)
    check("分几次能读完所有事件", len(total) == 5000, str(len(total)))
    check("顺序没乱", total[-1]["id"] == 4999, str(total[-1]))


def test_doctor_runs_in_background():
    """体检要放后台: 点完立刻返回, 结果由泵在界面线程里显示"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip 界面冒烟: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip 界面冒烟: 建不了窗口({e})")
        return
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import gui
    from vt import doctor as doc
    app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                  with_tray=False)
    root.update()

    orig = doc.run_checks
    doc.run_checks = lambda cfg: [doc.Check(doc.OK, "假检查", "过了")]
    try:
        t0 = time.perf_counter()
        app.do_doctor()
        spent = time.perf_counter() - t0
        check("点体检立刻返回(不卡界面线程)", spent < 0.5, f"{spent:.2f}s")
        check("体检标记成在跑", app._doctor_busy is True)

        deadline = time.time() + 10
        while time.time() < deadline and app._doctor_busy:
            root.update()
            time.sleep(0.05)
        check("后台跑完了", app._doctor_busy is False)
        rows = [r for r in app.logbuf.rows if "假检查" in (r[0] if isinstance(r, tuple) else r)]
        check("结果出现在日志里", len(rows) > 0, str(app.logbuf.rows[-3:]))
    finally:
        doc.run_checks = orig
        try:
            app.quit()
        except Exception:
            pass


def test_doctor_handles_bad_device_number():
    """设备号写成非数字时, 体检要报出来, 不能整个崩掉(后面的检查就没了)"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as cfgmod
    from vt import doctor as doc
    cfg = cfgmod._deep_copy(cfgmod.DEFAULTS)
    cfg["audio"]["mic"] = "abc"
    c = doc.check_devices(cfg)
    check("设备号非数字 -> 报 ERROR 而不是崩", c.level == doc.ERROR, str(c.level))
    check("说清楚是哪个编号坏了", "不是数字" in c.detail, c.detail)
    check("给一句能照着做的提示", bool(c.hint), c.hint)


def test_doctor_ports_tell_busy_from_healthy():
    """端口被占: llama-server 自己通 -> OK; 被别的程序占着 -> 警告"""
    import socket
    import threading as th
    from http.server import BaseHTTPRequestHandler, HTTPServer
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as cfgmod
    from vt import doctor as doc

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    th.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = cfgmod._deep_copy(cfgmod.DEFAULTS)
        cfg["mt"]["backend"] = "llama"
        cfg["llama_server"]["port"] = port
        cfg["mt"]["llama_url"] = f"http://127.0.0.1:{port}"
        c = doc.check_ports(cfg)
        check("端口被占但服务自己在跑 -> OK", c.level == doc.OK, str(c.level))
        check("说清是服务在跑", "在跑" in c.detail, c.detail)
    finally:
        srv.shutdown()
        srv.server_close()

    # 端口被占, 但那个端口上不是 llama-server
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    busy_port = s.getsockname()[1]
    try:
        cfg = cfgmod._deep_copy(cfgmod.DEFAULTS)
        cfg["mt"]["backend"] = "llama"
        cfg["llama_server"]["port"] = busy_port
        cfg["mt"]["llama_url"] = f"http://127.0.0.1:{busy_port}"
        c = doc.check_ports(cfg)
        check("端口被别的程序占着 -> 警告", c.level == doc.WARN, str(c.level))
        check("警告里说清是端口冲突", "被占用" in c.detail, c.detail)
    finally:
        s.close()


def test_args_to_cli_passes_firered_timeout():
    """firered 的超时/重试以前是死字段(写死、改不了、也不传), 现在要真的传下去"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as cfgmod
    cfg = cfgmod._deep_copy(cfgmod.DEFAULTS)
    cfg["asr"]["firered"]["timeout"] = 12.5
    cfg["asr"]["firered"]["retries"] = 4
    ns = cfgmod.build_args(cfg)
    argv = cfgmod.args_to_cli(ns)
    check("超时传下去了", "--firered-timeout" in argv
          and argv[argv.index("--firered-timeout") + 1] == "12.5", str(argv))
    check("重试次数传下去了", "--firered-retries" in argv
          and argv[argv.index("--firered-retries") + 1] == "4", str(argv))
    # 老配置(没有这两个字段)也不能炸
    cfg2 = cfgmod._deep_copy(cfgmod.DEFAULTS)
    cfg2["asr"]["firered"].pop("timeout", None)
    cfg2["asr"]["firered"].pop("retries", None)
    ns2 = cfgmod.build_args(cfg2)
    check("老配置兜底成默认值", ns2.firered_timeout == 30.0 and ns2.firered_retries == 2,
          f"{ns2.firered_timeout}/{ns2.firered_retries}")


def test_run_extra_args_override_config():
    """python -m vt run --barge-in 这种要能透传给 pipeline, 且没给的仍用配置的值"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as cfgmod
    cfg = cfgmod._deep_copy(cfgmod.DEFAULTS)
    cfg["asr"]["endpoint_silence"] = 1.5
    ns = cfgmod.build_args(cfg)
    ns2 = pipeline.build_parser().parse_args(
        ["--barge-in", "--endpoint-silence", "0.8"], namespace=ns)
    check("barge-in 生效了", ns2.barge_in is True, str(ns2.barge_in))
    check("endpoint-silence 被命令行覆盖", ns2.endpoint_silence == 0.8,
          str(ns2.endpoint_silence))
    check("没给的还是配置里的值", ns2.threads == cfg["asr"]["threads"],
          str(ns2.threads))


def test_session_finds_grandchildren():
    """pipeline 被硬杀时, 要能顺着祖先链找出它拉起来的 crispasr"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import session as sessionmod
    parent_code = (
        "import subprocess, sys, time;"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
        "print(p.pid, flush=True); time.sleep(30)"
    )
    par = subprocess.Popen([sys.executable, "-c", parent_code],
                            stdout=subprocess.PIPE, text=True)
    try:
        child_pid = int(par.stdout.readline().strip())
        time.sleep(0.5)
        sess = sessionmod.Session(root=ROOT)
        found = sess._crispasr_children(par.pid, names="python")
        check("顺着祖先链能找到孙进程", child_pid in found, f"{child_pid} vs {found}")
        check("别人的父进程不会被认领",
              sess._crispasr_children(par.pid + 500000, names="python") == [])
    finally:
        try:
            par.kill()
        except OSError:
            pass


def test_cut_repetition_keeps_case_and_punctuation():
    """砍重复的时候不能把整句变成小写、也不能把标点吃掉"""
    got = pipeline.cut_repetition("Hello, world. Hello, world. Hello, world.")
    check("砍重复后大小写和标点都保留", got == "Hello, world.", repr(got))
    got2 = pipeline.cut_repetition("Just be just be just be just be")
    check("首字母大写保留", got2 == "Just be", repr(got2))
    check("正常重复不动", pipeline.cut_repetition("very very good") == "very very good")


def test_latency_csv_escapes_quotes():
    """CSV 里带引号/逗号的句子不能把列冲掉"""
    import csv as csvmod
    path = os.path.join(tempfile.mkdtemp(), "lat.csv")
    rec = pipeline.LatencyRecorder(path)
    rec.add(zh='他说"你好"', en="Hello, world, it's fine", asr_ms=1.0)
    rec.close()
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csvmod.reader(f))
    check("CSV 还是两行", len(rows) == 2, str(rows)[:200])
    check("列数没被冲掉", len(rows) == 2 and len(rows[1]) == len(pipeline.LatencyRecorder.COLUMNS),
          str(rows)[:200])
    check("引号和逗号原样保留",
          rows[1][1] == '他说"你好"' and rows[1][2] == "Hello, world, it's fine",
          str(rows[1][:3]))


def test_read_wav_rejects_stereo():
    """立体声/非 16bit 的 wav 要明确报错(用 assert 的话 python -O 会跳过)"""
    import wave as wavemod
    path = os.path.join(tempfile.mkdtemp(), "st.wav")
    with wavemod.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0" * 400)
    try:
        pipeline.read_wav(path)
        check("立体声 wav 报错", False, "没报错")
    except ValueError as e:
        check("立体声 wav 报错", "单声道" in str(e), str(e))
    except Exception as e:
        check("立体声 wav 报错", False, repr(e))


def test_tts_chunk_resample_is_continuous():
    """同一句的各块要连着重采样: 分块的结果要跟整段重采样一致"""
    sr, out_sr = 22050, 48000
    x = np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.5)) / sr).astype(np.float32)
    whole = pipeline.resample_audio(x, sr, out_sr, {})
    state = {}
    blocks = [pipeline.resample_audio(x[i:i + 1024], sr, out_sr, state)
              for i in range(0, len(x), 1024)]
    joined = np.concatenate(blocks)
    n = min(len(whole), len(joined))
    err = float(np.abs(whole[:n] - joined[:n]).max())
    check("分块重采样 == 整段重采样", err < 0.02, f"maxerr={err}")
    # 老做法(每块不带状态)会差一截, 确认这条用例真的在盯这件事
    stale = np.concatenate([pipeline.resample_audio(x[i:i + 1024], sr, out_sr)
                            for i in range(0, len(x), 1024)])
    err_old = float(np.abs(whole[:n] - stale[:n]).max())
    check("不带状态的做法确实有偏差(用例有效)", err_old > err * 3, f"{err_old} vs {err}")


def test_skip_resample_advances_state():
    """半双工丢掉的块也要推进重采样状态, 不然恢复之后相位对不上"""
    sr, out_sr = 22050, 48000
    x = np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.2)) / sr).astype(np.float32)
    st_keep = {}
    st_skip = {}
    pipeline.resample_audio(x[:1024], sr, out_sr, st_keep)
    pipeline._skip_resample(x[:1024], sr, out_sr, st_skip)
    a = pipeline.resample_audio(x[1024:2048], sr, out_sr, st_keep)
    b = pipeline.resample_audio(x[1024:2048], sr, out_sr, st_skip)
    check("丢块之后状态对得上", float(np.abs(a - b).max()) < 1e-6,
          f"maxdiff={float(np.abs(a - b).max())}")


def test_pipeline_exit_code_on_error():
    """退出码要能区分成败: 出错给 1(以前一律 0)"""
    r = subprocess.run(
        [sys.executable, os.path.join(ROOT, "pipeline.py"), "--file", "不存在的文件.wav"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    check("出错时退出码是 1", r.returncode == 1, f"code={r.returncode}")
    check("出错时栈打出来了", "Traceback" in (r.stderr or ""), (r.stderr or "")[-200:])


def test_pairs_by_tag_bounded():
    """by_tag 只增不减会一直涨内存: 要有上限"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import pairs as pairsmod
    m = pairsmod.PairStore()
    old_limit = pairsmod.LIMIT
    try:
        pairsmod.LIMIT = 10
        for i in range(30):
            m.apply_en(f"u{i}", f"en{i}")
        check("by_tag 不超过上限", len(m.by_tag) <= 10, len(m.by_tag))
        e, _ = m.apply_en("u29", "en29")
        check("新的还在", m.text_for_tag(e.xtag) == "en29", str(list(m.by_tag)[-3:]))
        check("最早的那些被丢掉了", m.text_for_tag("x0_u0") == "", "还在")
    finally:
        pairsmod.LIMIT = old_limit


def test_resolve_path_expands_user():
    """配置里写 ~ 开头的路径要能展开(不然会变成 ROOT\\~\\...)"""
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import config as cfgmod
    got = cfgmod.resolve_path("~/Models/x.gguf")
    check("~ 展开成用户目录", got == os.path.join(os.path.expanduser("~"), "Models", "x.gguf"), got)
    check("绝对路径不动", cfgmod.resolve_path("H:\\Models\\x.gguf") == "H:\\Models\\x.gguf")
    rel = cfgmod.resolve_path("models/x.gguf")
    check("相对路径按仓库根解析", rel == os.path.join(cfgmod.ROOT, "models", "x.gguf"), rel)


def test_clipboard_still_copies():
    """剪贴板那条 Win32 路(加了 GlobalFree 之后)还是能用"""
    if sys.platform != "win32":
        print("skip  剪贴板: 不是 Windows")
        return
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import clipboard as clipmod
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
    except Exception as e:
        print(f"skip  剪贴板: 建不了窗口({e})")
        return
    try:
        txt = "vt 测试 " + str(time.time())
        if not clipmod._win32_copy(txt):
            print("skip  剪贴板: 抢不到剪贴板")
            return
        got = _clip_get(root)
        check("剪贴板内容对得上", got == txt, repr(got))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_warmup_failure_is_logged():
    """预热失败要打出来: 不然用户只看到"第一句特别慢", 不知道是预热没成功"""
    t = object.__new__(pipeline.FireRedServerAsr)
    calls = []

    def boom(*a, **kw):
        calls.append(1)
        raise RuntimeError("server 还没起来")

    t._transcribe = boom
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        t._warmup(attempts=2)
    out = buf.getvalue()
    check("预热失败会打日志", "预热失败" in out, out)
    check("最后一次失败也说了", "预热没成功" in out, out)
    check("失败会重试", len(calls) == 2, len(calls))

    # 成功的时候不要多嘴
    t2 = object.__new__(pipeline.FireRedServerAsr)
    t2._transcribe = lambda *a, **kw: None
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        t2._warmup(attempts=3)
    check("预热成功不打日志", buf2.getvalue().strip() == "", buf2.getvalue())


def test_gui_smoke():
    """GUI 能不能建起来、变量和配置能不能对上(没有显示环境就跳过)"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  GUI 自检: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  GUI 自检: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        # 用临时配置文件: 别把测试里的值写进用户自己的 config.toml
        app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                      with_tray=False)
        app.vars["asr.backend"].set("sherpa")
        app.vars["audio.mic"].set("12")
        cfg = app.collect()
        check("GUI 变量能收回配置",
              cfg["asr"]["backend"] == "sherpa" and cfg["audio"]["mic"] == 12,
              str((cfg["asr"]["backend"], cfg["audio"]["mic"])))
        check("GUI 起来后有日志输出", len(app.logbuf.rows) > 0)
        # 设备下拉框: 选了带名字的显示串, 收回来的还得是编号
        app.vars["audio.out_device"].set("56 — Voicemeeter Input (VB-Audio)")
        check("设备显示串能收回编号",
              app.collect()["audio"]["out_device"] == 56,
              str(app.collect()["audio"]["out_device"]))
        app.vars["audio.out_device"].set(gui.DEV_DEFAULT)
        check("设备选系统默认 -> None",
              app.collect()["audio"]["out_device"] is None)
        check("设备下拉框有候选", len(app.mic_cb["values"]) >= 1)
    finally:
        try:
            root.destroy()
        except Exception:
            pass


class _FakeSession:
    """假会话: 只测界面状态灯, 不真的起 pipeline.py"""

    def __init__(self):
        self.running = False
        self.ready = False
        self.exited = (None, False)

    def start(self, cfg):
        return None

    def read_lines(self):
        return []

    def read_events(self):
        return []

    def take_exit(self):
        return self.exited

    def cleanup(self):
        pass


def _gui_with_fake_session(gui, root):
    """建一个 App, 把预检和会话都打桩(只测界面逻辑, 不碰真模型)。"""
    app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                  with_tray=False)
    app.session = _FakeSession()
    app._orig_run_checks = gui.doc.run_checks
    app._orig_blocking = gui.doc.blocking
    gui.doc.run_checks = lambda cfg: []
    gui.doc.blocking = lambda checks: []
    return app


def _restore_gui_stubs(gui, app):
    gui.doc.run_checks = app._orig_run_checks
    gui.doc.blocking = app._orig_blocking


def test_gui_start_preparing_state():
    """点了「开始」到真正跑起来之间(二十几秒), 状态灯要是黄色的「准备中」"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  准备中状态: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  准备中状态: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = _gui_with_fake_session(gui, root)
        try:
            app.start()
        finally:
            _restore_gui_stubs(gui, app)
        check("点开始后是「准备中」", app.status_text.cget("text") == "准备中 …",
              app.status_text.cget("text"))
        check("准备中是黄色(warn)", app._status_color == "warn", app._status_color)
        # 子进程还在加载模型: 不能变绿
        app._pump()
        check("还没 ready 不能变绿", app.status_text.cget("text") == "准备中 …",
              app.status_text.cget("text"))
        # 子进程打印 "[mic]" = 模型都加载完了, 这才算跑起来
        app.session.ready = True
        app._pump()
        check("ready 之后变「运行中」", app.status_text.cget("text") == "运行中",
              app.status_text.cget("text"))
        check("运行中是绿色(ok)", app._status_color == "ok", app._status_color)
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_start_failed_state():
    """启动中就退出了: 状态灯报「启动失败」, 别装作空闲"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  启动失败状态: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  启动失败状态: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = _gui_with_fake_session(gui, root)
        try:
            app.start()
        finally:
            _restore_gui_stubs(gui, app)
        app.session.exited = (1, True)     # 子进程直接退了
        app._pump()
        check("启动中退出 -> 启动失败", app.status_text.cget("text") == "启动失败",
              app.status_text.cget("text"))
        check("启动失败是红色(err)", app._status_color == "err", app._status_color)
        # 用户主动停的不算失败: 停完是空闲
        app2 = _gui_with_fake_session(gui, root)
        try:
            app2.start()
        finally:
            _restore_gui_stubs(gui, app2)
        app2._starting = False
        app2.session.exited = (0, True)
        app2._pump()
        check("跑完退出 -> 空闲", app2.status_text.cget("text") == "空闲",
              app2.status_text.cget("text"))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_alert_controls():
    """提示音的界面控件: 勾选开关、文件路径、间隔秒数"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  提示音界面: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  提示音界面: 建不了窗口({e})")
        return
    path = os.path.join(tempfile.mkdtemp(), "config.toml")
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = gui.App(root, config_path=path, with_tray=False)
        cfg = app.collect()
        check("提示音默认是关的", cfg["audio"]["alert_enabled"] is False)
        check("提示音文件默认指向仓库里的素材",
              cfg["audio"]["alert_wav"].endswith("alert.wav"),
              cfg["audio"]["alert_wav"])
        check("提示音间隔默认 1 秒", cfg["audio"]["alert_delay"] == 1.0,
              str(cfg["audio"]["alert_delay"]))
        check("关着的时候输入框是灰的",
              app.alert_wav_e.instate(["disabled"]),
              str(app.alert_wav_e.cget("state")))
        app.vars["audio.alert_enabled"].set(True)
        root.update()
        check("勾上后提示音文件框可编辑",
              not app.alert_wav_e.instate(["disabled"]),
              str(app.alert_wav_e.cget("state")))
        app.vars["audio.alert_delay"].set("2.5")
        cfg = app.collect()
        check("界面上的间隔能收回配置", cfg["audio"]["alert_delay"] == 2.5,
              str(cfg["audio"]["alert_delay"]))
        check("勾上后配置里是开的", cfg["audio"]["alert_enabled"] is True)
        app.vars["audio.alert_enabled"].set(False)
        root.update()
        check("取消勾选后输入框变灰",
              app.alert_wav_e.instate(["disabled"]),
              str(app.alert_wav_e.cget("state")))
        check("取消勾选不把路径清掉",
              app.collect()["audio"]["alert_wav"].endswith("alert.wav"))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_autosave():
    """界面改了自动存盘(防抖 ~0.8s); 用临时配置文件, 别碰真的 config.toml"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  自动存盘: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  自动存盘: 建不了窗口({e})")
        return
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "config.toml")
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import config as vc
        from vt import gui
        app = gui.App(root, config_path=path, with_tray=False)

        app.vars["audio.mic"].set("7")
        t0 = time.time()
        while time.time() - t0 < 1.6:      # 等防抖 + 存盘
            root.update()
            time.sleep(0.05)
        saved, note = vc.load_config(path)
        check("界面改动会自动存盘", saved["audio"]["mic"] == 7,
              str(saved["audio"]["mic"]))

        # 实际没变就不该动文件(比如刷新设备重新贴标签)
        mtime = os.path.getmtime(path)
        app.refresh_devices(quiet=True)
        t0 = time.time()
        while time.time() - t0 < 1.2:
            root.update()
            time.sleep(0.05)
        check("没实质变化时不重写配置文件",
              os.path.getmtime(path) == mtime,
              "mtime 变了")
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_layer_no_tkinter():
    """会话层不能碰 tkinter: 碰了就只能建着窗口才测得了。"""
    for name in ("session.py", "events.py", "pairs.py", "logbuf.py"):
        src = io.open(os.path.join(ROOT, "vt", name), encoding="utf-8").read()
        imported = ("import tkinter" in src or "from tkinter" in src)
        check(f"{name} 不依赖 tkinter", not imported)


def test_event_reader():
    """事件文件是增量读的: 半行先留着, 读完一整行才吐出来。"""
    from vt import events as eventsmod
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "ev.jsonl")
    r = eventsmod.EventReader(path)
    check("文件还没建出来时读到空表", r.read() == [])
    with io.open(path, "w", encoding="utf-8") as f:
        f.write('{"t":"zh","id":1,"zh":"你好"}\n{"t":"en","id":1,"en":"Hel')
    got = r.read()
    check("读到完整的那一行", len(got) == 1 and got[0]["zh"] == "你好", str(got))
    check("半行先不吐出来", all(o.get("t") != "en" for o in got), str(got))
    with io.open(path, "a", encoding="utf-8") as f:
        f.write('lo"}\n')
    got = r.read()
    check("剩下的半行接上后能读出来", len(got) == 1 and got[0]["en"] == "Hello", str(got))
    check("读完了再读是空的", r.read() == [])
    with io.open(path, "a", encoding="utf-8") as f:
        f.write("坏行不是 json\n")
    check("坏行被跳过(不会把界面搞崩)", r.read() == [])


def test_pair_store():
    """中英配对: 按 id 配; 补播覆盖同一句; 新一轮 id 从头开始也不撞。"""
    from vt import pairs as pairsmod
    m = pairsmod.PairStore()
    e, is_new = m.apply_zh(1, "你好")
    check("中文事件建了一条", is_new and e.zh == "你好")
    e2, is_new = m.apply_en(1, "Hello")
    check("同一个 id 的英文算同一条", not is_new and e2 is e)
    check("英文存下来了", m.text_for_tag(e.xtag) == "Hello")
    e3, is_new = m.apply_en(1, "Hello again")
    check("补播覆盖同一句", not is_new and m.text_for_tag(e.xtag) == "Hello again")
    e4, is_new = m.apply_en(2, "Second")
    check("没等到中文的英文也建一条", is_new and e4.zh == "")

    old_tag = e.xtag
    m.new_round()               # 新一轮: 句子 id 又从 1 开始
    e5, is_new = m.apply_zh(1, "新一轮")
    check("新一轮的 id 不会撞上上一轮", is_new and e5.xtag != old_tag,
          f"{e5.xtag} == {old_tag}")
    check("上一轮的英文还能复制", m.text_for_tag(old_tag) == "Hello again",
          m.text_for_tag(old_tag))


def test_config_defaults_match_poc():
    """配置里的默认值必须和 pipeline.py 的 argparse 默认值一致。

    这两边是各写各的(界面要能改默认值, pipeline.py 要能独立跑), 以前靠注释提醒
    人肉同步, 漏改的话界面默认值和实际跑起来的不一样, 很难自己发现。
    这条用例把两边对着看。

    有意不一样的两项(不算错):
      - alert_wav: 配置里给了默认路径, pipeline.py 默认 None(不给就不放提示音);
        配置里 alert_enabled 默认是关的, 所以不影响。
      - alert_delay: 配置里 1.0 秒, pipeline.py 0.0 秒(同上, 只在开了提示音时用)。
    """
    from vt import config as cfgmod
    ns = pipeline.build_parser().parse_args([])
    d = cfgmod.DEFAULTS

    def norm(v):
        # TOML 里没有 null: 空值一律存成 "", 读回来还原成 None
        return None if v == "" else v

    same = [
        ("asr.backend", d["asr"]["backend"], ns.asr_backend),
        ("asr.endpoint_silence", d["asr"]["endpoint_silence"], ns.endpoint_silence),
        ("asr.endpoint_rule1", d["asr"]["endpoint_rule1"], ns.endpoint_rule1),
        ("asr.max_utt_secs", d["asr"]["max_utt_secs"], ns.max_utt_secs),
        ("asr.max_clause_chars", d["asr"]["max_clause_chars"], ns.max_clause_chars),
        ("asr.vad_threshold", d["asr"]["vad_threshold"], ns.vad_threshold),
        ("asr.mic_gate_rms", d["asr"]["mic_gate_rms"], ns.mic_gate_rms),
        ("asr.threads", d["asr"]["threads"], ns.threads),
        ("asr.firered.model", d["asr"]["firered"]["model"], ns.firered_model),
        ("asr.firered.exe", norm(d["asr"]["firered"]["exe"]), ns.firered_exe),
        ("asr.firered.mode", d["asr"]["firered"]["mode"], ns.firered_mode),
        ("asr.firered.url", norm(d["asr"]["firered"]["url"]), ns.firered_url),
        ("asr.firered.timeout", d["asr"]["firered"]["timeout"], ns.firered_timeout),
        ("asr.firered.retries", d["asr"]["firered"]["retries"], ns.firered_retries),
        ("mt.backend", d["mt"]["backend"], ns.mt_backend),
        ("mt.llama_url", d["mt"]["llama_url"], ns.llama_url),
        ("mt.llama_timeout", d["mt"]["llama_timeout"], ns.llama_timeout),
        ("mt.mode", d["mt"]["mode"], ns.mt_mode),
        ("mt.max_tokens", d["mt"]["max_tokens"], ns.mt_max_tokens),
        ("mt.thinking", d["mt"]["thinking"], ns.mt_thinking),
        ("audio.mic", d["audio"]["mic"], ns.mic),
        ("audio.out_device", d["audio"]["out_device"], ns.out_device),
        ("audio.barge_in", d["audio"]["barge_in"], ns.barge_in),
        ("audio.barge_rms", d["audio"]["barge_rms"], ns.barge_rms),
        ("run.log_file", norm(d["run"]["log_file"]), ns.log_file),
        ("run.latency_csv", norm(d["run"]["latency_csv"]), ns.latency_csv),
    ]
    bad = [(name, a, b) for name, a, b in same if a != b]
    check("配置默认值和 pipeline.py 的默认值一致", not bad, str(bad))

    # 音色目录: 配置里是相对仓库根的路径, pipeline.py 里是绝对路径, 对齐后再比
    check("tts.model_dir 默认值一致",
          cfgmod.resolve_path(d["tts"]["model_dir"]) == ns.tts_model_dir,
          f"{cfgmod.resolve_path(d['tts']['model_dir'])} != {ns.tts_model_dir}")


def test_no_console_window():
    """双击 vt-gui.cmd 不该留黑色控制台窗口。

    坑: .venv\\Scripts\\pythonw.exe 是 uv 的转发器, PE 子系统其实是
    WINDOWS_CUI(控制台), 不是 GUI。`start` 它就会分配一个可见控制台,
    黑窗口一直挂到 GUI 退出。所以 vt-gui.cmd 改走 vt.launcher, 用
    CREATE_NO_WINDOW 拉起 GUI。
    """
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def console_windows():
        out = []

        def cb(hwnd, lparam):
            if not u.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cls, 256)
            if cls.value == "ConsoleWindowClass":
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.append(pid.value)
            return True

        u.EnumWindows(EnumWindowsProc(cb), 0)
        return set(out)

    def exe_of(pid):
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            return "?"
        buf = ctypes.create_unicode_buffer(260)
        n = wintypes.DWORD()
        k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        k.CloseHandle(h)
        return buf.value

    def gui_window_pids():
        """界面的顶层窗口 -> 进程号(用来收掉自己拉起来的那个 GUI)"""
        out = set()

        def cb(hwnd, lparam):
            if not u.IsWindowVisible(hwnd):
                return True
            ttl = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(hwnd, ttl, 256)
            if "中文语音" in ttl.value:
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.add(pid.value)
            return True

        u.EnumWindows(EnumWindowsProc(cb), 0)
        return out

    # 1) venv 里的 pythonw.exe 其实是控制台子系统 -> 这正是黑窗口的来源,
    #    所以 vt-gui.cmd 不能用 `start` 拉它, 得走 vt.launcher
    pyw = os.path.join(ROOT, ".venv", "Scripts", "pythonw.exe")
    if os.path.isfile(pyw):
        import struct
        with open(pyw, "rb") as f:
            data = f.read()
        pe = struct.unpack("<I", data[0x3C:0x40])[0]
        subsystem = struct.unpack("<H", data[pe + 0x5C:pe + 0x5E])[0]
        check("venv 的 pythonw.exe 是控制台子系统(所以不能 start 它)",
              subsystem == 3, f"subsystem={subsystem}(3=控制台)")

    cmd_path = os.path.join(ROOT, "vt-gui.cmd")
    with open(cmd_path, "r", encoding="utf-8") as f:
        cmd_text = f.read()
    # 只看真正的命令行, 别把 REM 注释里提到的 start/pythonw 也算进去
    cmd_lines = []
    for line in cmd_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.upper().startswith("REM"):
            continue
        cmd_lines.append(stripped.lower())
    active = "\n".join(cmd_lines)
    check("vt-gui.cmd 不用 start 拉 pythonw(会留黑窗口)",
          not ("start" in active and "pythonw" in active),
          "vt-gui.cmd 里还有 start pythonw")
    check("vt-gui.cmd 的 GUI 分支走 vt.launcher",
          "vt.launcher" in active,
          active)

    # 2) launcher 必须用 CREATE_NO_WINDOW
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import launcher
    check("launcher 用了 CREATE_NO_WINDOW",
          launcher.CREATE_NO_WINDOW == 0x08000000,
          hex(launcher.CREATE_NO_WINDOW))

    # 3) 真跑一次: 拉起 GUI, 看有没有冒出控制台窗口
    before = console_windows()
    before_win = gui_window_pids()
    proc = subprocess.Popen(
        [sys.executable, "-m", "vt.launcher"], cwd=ROOT,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL)
    proc.wait(timeout=60)
    time.sleep(4)
    new = console_windows() - before
    # 收掉刚拉起来的 GUI(按窗口标题找, 不会误伤用户自己已经开着的那个)。
    # 不收的话每次跑测试都会留一个 GUI 进程在后台。
    for pid in gui_window_pids() - before_win:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    # 真冒出来过控制台窗口的话, 连它的宿主一起收掉
    for pid in list(new):
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    check("拉起 GUI 不会冒出控制台窗口", not new,
          ", ".join(f"{exe_of(p)}(pid {p})" for p in new))


def test_entry_scripts():
    """入口脚本: vt-gui.cmd 只管开界面, vt-cli.ps1 只管命令行前台

    契约: vt-cli.ps1 先问 `vt cli-args` 要"配置对应的 pipeline.py 参数",
    再把命令行上临时给的接在后面 —— 所以 cli-args 必须输出 JSON 数组,
    且不含脚本名(argv[1:])。
    """
    import json

    gui_cmd = os.path.join(ROOT, "vt-gui.cmd")
    cli_ps1 = os.path.join(ROOT, "vt-cli.ps1")
    check("vt-gui.cmd 在仓库里", os.path.isfile(gui_cmd), gui_cmd)
    check("vt-cli.ps1 在仓库里", os.path.isfile(cli_ps1), cli_ps1)
    check("旧名字 vt.cmd 已经不存在",
          not os.path.exists(os.path.join(ROOT, "vt.cmd")), "vt.cmd")
    check("旧名字 run.ps1 已经不存在",
          not os.path.exists(os.path.join(ROOT, "run.ps1")), "run.ps1")

    if os.path.isfile(cli_ps1):
        text = open(cli_ps1, "rb").read().decode("utf-8-sig")
        check("vt-cli.ps1 走 cli-args 拿配置参数", "cli-args" in text)
        check("vt-cli.ps1 不再自己抄一份设备/后端默认值",
              "--asr-backend" not in text and "--out-device" not in text)

    # cli-args 的输出契约
    proc = subprocess.run([sys.executable, "-m", "vt", "cli-args"],
                          cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", timeout=120)
    check("vt cli-args 能跑通", proc.returncode == 0, proc.stderr[-300:])
    if proc.returncode != 0:
        return
    line = ""
    for ln in proc.stdout.splitlines():
        if ln.strip().startswith("["):
            line = ln
            break
    check("vt cli-args 输出 JSON 数组", bool(line), proc.stdout[-300:])
    if not line:
        return
    try:
        argv = json.loads(line)
    except ValueError as e:
        check("vt cli-args 输出是合法 JSON", False, str(e))
        return
    check("vt cli-args 输出是参数列表", isinstance(argv, list), type(argv).__name__)
    check("vt cli-args 不含脚本名", "pipeline.py" not in argv, str(argv[:3]))
    check("vt cli-args 给出关键参数",
          "--asr-backend" in argv and "--mt-backend" in argv, str(argv[:8]))

    # 下载脚本: 仓库里要有, 且里面写的是"上游真实地址"(不是本机绝对路径)
    fetch_ps1 = os.path.join(ROOT, "tools", "fetch_models.ps1")
    check("下载脚本在仓库里", os.path.isfile(fetch_ps1), fetch_ps1)
    if os.path.isfile(fetch_ps1):
        text = open(fetch_ps1, "rb").read().decode("utf-8-sig")
        for kw in ("hf-mirror.com", "sherpa-onnx-streaming-paraformer-bilingual-zh-en",
                   "opus-mt-zh-en", "vits-piper-en_US-lessac-medium", "silero_vad.onnx",
                   "crispasr-windows-x86_64-cuda126-non-cuda.zip"):
            check(f"下载脚本里有 {kw}", kw in text)
        check("下载脚本不含本机绝对路径", "H:\\Models" not in text)


def test_icon_asset():
    """托盘/窗口图标得在仓库里, 且是合法 ICO(多尺寸 + PNG 数据)"""
    import struct
    path = os.path.join(ROOT, "vt", "assets", "vt.ico")
    check("图标文件在仓库里", os.path.isfile(path), path)
    if not os.path.isfile(path):
        return
    d = open(path, "rb").read()
    res, typ, n = struct.unpack("<HHH", d[:6])
    check("ICO 头合法", res == 0 and typ == 1 and n >= 3, f"{res},{typ},{n}")
    sizes, all_png = [], True
    for i in range(n):
        off = 6 + 16 * i
        w = d[off] or 256
        size, offset = struct.unpack("<II", d[off + 8:off + 16])
        sizes.append(w)
        if d[offset:offset + 8] != b"\x89PNG\r\n\x1a\n":
            all_png = False
    check("ICO 含多种尺寸", len(set(sizes)) >= 3, str(sizes))
    check("ICO 每张图都是 PNG", all_png)


def test_tray():
    """托盘: 消息能泵到窗口过程、命令能排队、关窗口收进托盘(不支持就跳过)"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  托盘: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  托盘: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import tray as traymod
        if traymod is None:
            print("skip  托盘: 本平台不支持")
            return
        got = []
        t = traymod.Tray(tip="vt-test", on_command=got.append)
        if not t.add():
            print("skip  托盘: 图标添加失败")
            return
        try:
            u = traymod.user32
            u.PostMessageW(t.hwnd, traymod.WM_TRAY, 0, 0x0202)        # 左键
            u.PostMessageW(t.hwnd, traymod.WM_COMMAND, traymod.CMD_QUIT, 0)
            t0 = time.time()
            while time.time() - t0 < 3 and len(got) < 2:
                root.update()
                root.after(50, lambda: None)
                t.poll()          # 命令得经 poll 才会交给 on_command
                time.sleep(0.05)
            check("托盘消息能泵到窗口过程", traymod.CMD_OPEN in got, str(got))
            check("托盘命令按队列保留(不被覆盖)", traymod.CMD_QUIT in got, str(got))

            # NOTIFYICON_VERSION_4 的格式: 事件码在 LOWORD(lParam), 图标 ID 在
            # HIWORD(lParam)。shell 真发过来的是 (uID<<16)|事件, 所以拿
            # lparam 直接比对 WM_LBUTTONUP 永远匹配不上 -> "点图标没反应"。
            check("v4 左键((uID<<16)|WM_LBUTTONUP) 认得出",
                  t._classify((1 << 16) | traymod.WM_LBUTTONUP) == "open")
            check("v4 右键((uID<<16)|WM_CONTEXTMENU) 认得出",
                  t._classify((1 << 16) | traymod.WM_CONTEXTMENU) == "menu")
            check("v4 的 NIN_SELECT 也算点开",
                  t._classify((1 << 16) | traymod.NIN_SELECT) == "open")
            check("键盘回车激活(NIN_KEYSELECT)也算点开",
                  t._classify((1 << 16) | traymod.NIN_KEYSELECT) == "open")
            check("老式 v1-v3 格式也认得出",
                  t._classify(traymod.WM_LBUTTONUP) == "open")

            # 端到端: 按 v4 的真实格式投递一次, 应该能唤出界面
            got2 = []
            t2 = traymod.Tray(tip="vt-test2", on_command=got2.append)
            if t2.add():
                try:
                    u.PostMessageW(t2.hwnd, traymod.WM_TRAY, 0,
                                   (1 << 16) | traymod.WM_LBUTTONUP)
                    t0 = time.time()
                    while time.time() - t0 < 3 and not got2:
                        root.update()
                        t2.poll()
                        time.sleep(0.05)
                    check("按 v4 格式点图标能唤出界面",
                          traymod.CMD_OPEN in got2, str(got2))
                finally:
                    t2.remove()

            # 菜单能构建(3 项 + 1 分隔线); 真正弹出是模态的, 只能靠人工点
            hmenu = t._build_menu()
            n = traymod.user32.GetMenuItemCount(hmenu)
            traymod.user32.DestroyMenu(hmenu)
            check("托盘菜单项数正确", n == 4, str(n))
        finally:
            t.remove()

        # 界面层: 关窗口 = 收进托盘, 托盘"打开界面"能恢复
        from vt import gui
        # 用临时配置文件: 退出时会写配置, 别把测试的值写进用户自己的 config.toml
        app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"))
        if app.tray is None:
            print("skip  托盘: App 没建起托盘")
            return
        app.on_close()
        root.update()
        check("关窗口是收进托盘而不是退出", root.state() == "withdrawn", root.state())
        app._tray_cmd(traymod.CMD_OPEN)
        root.update()
        check("托盘能拉回界面", root.state() == "normal", root.state())
        app._tray_cmd(traymod.CMD_QUIT)
        root.update()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _clip_get(root, tries=10):
    """读剪贴板; 剪贴板被别人占着就读不到, 多试几次."""
    for _ in range(tries):
        try:
            return root.clipboard_get()
        except Exception:
            time.sleep(0.05)
    return None


def test_gui_pairs_table():
    """中英对照列表: 事件进来能配上中英, 点英文那行能复制到剪贴板"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  中英对照: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  中英对照: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                      with_tray=False)
        root.update()

        check("中英对照列表建好了", app.pairs is not None)
        app._on_event({"t": "zh", "id": 1, "zh": "你好"})
        app._on_event({"t": "en", "id": 1, "en": "Hello"})
        root.update()
        txt = app.pairs.get("1.0", "end")
        check("中文显示出来了", "你好" in txt, repr(txt))
        check("英文显示出来了", "Hello" in txt, repr(txt))
        check("英文没到时先占位", "翻译中…" not in txt, repr(txt))

        # 同一 id 再来一条英文 = 补播, 应该覆盖原来那行而不是再加一行
        app._on_event({"t": "en", "id": 1, "en": "Hello again"})
        root.update()
        txt = app.pairs.get("1.0", "end")
        check("补播覆盖同一行", txt.count("Hello again") == 1 and "Hello\n" not in txt,
              repr(txt))

        # 翻译为空: 英文那行写明原因
        app._on_event({"t": "zh", "id": 2, "zh": "第二句"})
        app._on_event({"t": "en", "id": 2, "en": "", "err": "翻译为空"})
        root.update()
        txt = app.pairs.get("1.0", "end")
        check("翻译为空时写明原因", "翻译为空" in txt, repr(txt))

        # 点英文那行 = 复制到剪贴板
        tag1 = app.pair_model.entries[1].xtag
        rng = app.pairs.tag_ranges(tag1) if tag1 else ()
        check("英文行有 tag 范围", bool(rng), str(rng))
        if rng:
            bbox = app.pairs.bbox(rng[0])
            check("英文行有位置信息", bool(bbox), str(bbox))
            if bbox:
                x, y, w, h = bbox

                class Ev:
                    pass
                ev = Ev()
                ev.x, ev.y = x + 2, y + h // 2
                ev.widget = app.pairs
                app._on_pairs_click(ev)
                root.update()
                got = _clip_get(root)
                # 补播把这行更新成了 "Hello again", 所以复制到的是最新的那句
                check("点英文把英文复制到剪贴板", got == "Hello again", repr(got))

        # 点中文那行不该复制
        zh_rng = app.pairs.tag_ranges("zh")
        if zh_rng:
            bbox2 = app.pairs.bbox(zh_rng[0])
            if bbox2:
                x, y, w, h = bbox2

                class Ev2:
                    pass
                ev2 = Ev2()
                ev2.x, ev2.y = x + 2, y + h // 2
                ev2.widget = app.pairs
                app._on_pairs_click(ev2)
                root.update()
                check("点中文不复制", _clip_get(root) == "Hello again",
                      repr(_clip_get(root)))

        # 超长英文要折行显示, 折出来的第二行也得能点能复制
        long_en = ("The weather is really nice today, so let's go out for a walk and "
                   "enjoy the sunshine together with some of our friends and their families.")
        app._on_event({"t": "zh", "id": 3, "zh": "今天天气不错"})
        app._on_event({"t": "en", "id": 3, "en": long_en})
        root.update()
        rng3 = app.pairs.tag_ranges(app.pair_model.entries[3].xtag)
        first = app.pairs.bbox(rng3[0]) if rng3 else None
        last = app.pairs.bbox(str(rng3[1]) + "-1c") if rng3 else None
        check("超长英文会折行(首尾不在同一显示行)",
              bool(first and last) and last[1] > first[1], f"{first} {last}")
        if first and last:
            class Ev3:
                pass
            ev3 = Ev3()
            ev3.x, ev3.y = last[0] + 5, last[1] + last[3] // 2
            ev3.widget = app.pairs
            app._on_pairs_click(ev3)
            root.update()
            check("折行后点第二行也能复制", _clip_get(root) == long_en,
                  repr((_clip_get(root) or "")[:40]))

        # 跑完一轮再点「开始」: 上一轮的英文还得能点开复制
        app.pair_model.new_round()
        root.update()
        old_rng = app.pairs.tag_ranges(tag1) if tag1 else ()
        if old_rng:
            ob = app.pairs.bbox(old_rng[0])
            if ob:
                ox, oy, ow, oh = ob

                class Ev4:
                    pass
                ev4 = Ev4()
                ev4.x, ev4.y = ox + 2, oy + oh // 2
                ev4.widget = app.pairs
                app._on_pairs_click(ev4)
                root.update()
                check("重跑一轮后老的那行还能复制", _clip_get(root) == "Hello again",
                      repr(_clip_get(root)))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_bad_config():
    """配置里写成坏值(勾选项写成 "")不能把界面搞崩"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  坏配置: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  坏配置: 建不了窗口({e})")
        return
    path = os.path.join(tempfile.mkdtemp(), "config.toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write('[audio]\nbarge_in = ""\n[mt]\nthinking = ""\n')
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = gui.App(root, config_path=path, with_tray=False)
        root.update()
        check("坏配置不会让界面崩", app is not None)
        check("坏配置里的勾选项按关处理",
              app.collect()["audio"]["barge_in"] is False
              and app.collect()["mt"]["thinking"] is False,
              str((app.collect()["audio"]["barge_in"], app.collect()["mt"]["thinking"])))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_stop_keeps_ui_alive():
    """停止时不能把界面卡死: 等子进程的那段时间里界面还得能刷新"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  停止不卡界面: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  停止不卡界面: 建不了窗口({e})")
        return
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        from vt import session as sessionmod
        app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                      with_tray=False)
        ticks = []
        root.after(100, lambda: ticks.append(1))

        class FakeProc:
            def __init__(self):
                self.n = 0

            def poll(self):
                self.n += 1
                return None if self.n < 10 else 0

        # 等子进程的时候要能刷界面(不然窗口会僵住几十秒不能动)
        sessionmod.wait_for(FakeProc(), 3, pump=app._pump_ui)
        root.update()
        check("等子进程的时候界面还在刷新", len(ticks) > 0, str(ticks))
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_event_file():
    """事件文件: pipeline 写 JSONL, 界面按 id 读出来配对"""
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "events.jsonl")
    fh = pipeline.open_event_file(path)
    check("事件文件能打开", fh is not None)
    pipeline.emit_event({"t": "zh", "id": 7, "zh": "测试中文"})
    pipeline.emit_event({"t": "en", "id": 7, "en": "Test English"})
    pipeline.close_event_file(fh)
    with open(path, "r", encoding="utf-8") as f:
        lines = [json.loads(ln) for ln in f if ln.strip()]
    check("事件文件里每行一个 JSON", len(lines) == 2, str(lines))
    check("中文事件内容对", lines[0] == {"t": "zh", "id": 7, "zh": "测试中文"}, str(lines[0]))
    check("英文事件内容对", lines[1] == {"t": "en", "id": 7, "en": "Test English"}, str(lines[1]))

    # 没开事件文件时 emit_event 不能炸
    pipeline.emit_event({"t": "zh", "id": 8, "zh": "不该写出去"})
    with open(path, "r", encoding="utf-8") as f:
        n = len([ln for ln in f if ln.strip()])
    check("关了事件文件就不再写", n == 2, str(n))

    # 中文字段能正常写(ensure_ascii=False 时是原文)
    check("事件里的中文是原文",
          "测试中文" in open(path, "r", encoding="utf-8").read(), "")


def test_theme_palettes():
    """两套配色要一样全, 不然切主题时有的地方忘了改色"""
    from vt import theme as thememod
    keys = set(thememod.LIGHT)
    check("亮色配色有内容", len(keys) > 10, len(keys))
    check("暗色配色和亮色键一样", set(thememod.DARK) == keys,
          str(set(thememod.DARK) ^ keys))
    for name, pal in thememod.PALETTES.items():
        bad = [k for k, v in pal.items() if not isinstance(v, str) or not v.strip()]
        check(f"{name} 配色没有空值", not bad, str(bad))
    # 亮色得跟原来硬编码的那几个颜色一致(不然换主题等于把界面改了)
    check("亮色的正文色还是原来那个", thememod.LIGHT["fg"] == "#1f2328",
          thememod.LIGHT["fg"])
    check("亮色的英文色还是原来那个", thememod.LIGHT["accent"] == "#0969da",
          thememod.LIGHT["accent"])
    check("亮色的提示色还是原来那个", thememod.LIGHT["muted"] == "#57606a",
          thememod.LIGHT["muted"])


def test_theme_resolve():
    """resolve: 认得的名字原样返回, "system" 跟着系统, 不认识的退回亮色"""
    from vt import theme as thememod
    check("light 原样返回", thememod.resolve("light") == "light")
    check("dark 原样返回", thememod.resolve("dark") == "dark")
    check("不认识的退回亮色", thememod.resolve("purple") == "light",
          thememod.resolve("purple"))
    check("空的退回亮色", thememod.resolve("") == "light")
    check("system 解析成 light/dark 之一",
          thememod.resolve("system") in ("light", "dark"),
          thememod.resolve("system"))
    # system 应该就是跟着系统那个开关来的
    want = "dark" if thememod.system_is_dark() else "light"
    check("system 跟着系统开关", thememod.resolve("system") == want, want)
    # 大小写/空格也认
    check("大小写空格不挑", thememod.resolve(" DARK ") == "dark",
          thememod.resolve(" DARK "))


def test_theme_semantic_and_name():
    """语义名翻成颜色; 名字不认识就当亮色"""
    from vt import theme as thememod
    t = thememod.Theme("dark")
    check("dark 是暗色", t.dark)
    check("语义名 ok -> 颜色", t.semantic("ok") == thememod.DARK["ok"], t.semantic("ok"))
    check("语义名 warn -> 颜色", t.semantic("warn") == thememod.DARK["warn"])
    check("不是语义名就当颜色本身", t.semantic("#ff0000") == "#ff0000")
    check("取不到的颜色给个默认值", t["nope"] == thememod.DARK["fg"], t["nope"])
    t2 = thememod.Theme("light")
    check("light 不是暗色", not t2.dark)
    t3 = thememod.Theme("purple")
    check("不认识的名字退回亮色", t3.name == "light", t3.name)


class _FakeWin:
    """假装是个 Tk 窗口, 用来测标题栏那套在没有真窗口时也不炸。"""

    def __init__(self, frame="0x1234", state="normal"):
        self._frame = frame
        self._state = state
        self.geoms = []

    def wm_frame(self):
        if isinstance(self._frame, Exception):
            raise self._frame
        return self._frame

    def state(self):
        return self._state

    def winfo_width(self):
        return 800

    def winfo_height(self):
        return 600

    def geometry(self, spec=None):
        if spec:
            self.geoms.append(spec)

    def update_idletasks(self):
        pass


def test_titlebar_helpers():
    """标题栏/边框跟着主题变暗的那套: 拿不到窗口句柄就安静跳过"""
    from vt import theme as thememod

    check("没有窗口时拿不到句柄", thememod._hwnd_of(None) is None)
    check("句柄是十六进制转出来的", thememod._hwnd_of(_FakeWin()) == 0x1234)
    check("句柄格式不对就当没有",
          thememod._hwnd_of(_FakeWin(frame="乱写")) is None)
    check("取句柄时炸了就当没有",
          thememod._hwnd_of(_FakeWin(frame=RuntimeError("boom"))) is None)

    check("没有窗口时不动标题栏", thememod.set_titlebar_dark(None) is False)
    check("拿不到句柄就不动标题栏",
          thememod.set_titlebar_dark(_FakeWin(frame="乱写")) is False)

    # 逼系统重画那一步: 窗口大小改一下再改回来
    w = _FakeWin()
    thememod._refresh_caption(w)
    check("逼重画是改一下大小再改回来", len(w.geoms) == 2, str(w.geoms))
    check("只改宽度一点点", w.geoms[0] == "801x600", str(w.geoms))
    check("最后改回原来的大小", w.geoms[-1] == "800x600", str(w.geoms))

    # 最大化的时候改不了大小, 这时候干脆别动它
    z = _FakeWin(state="zoomed")
    thememod._refresh_caption(z)
    check("最大化时不去抖窗口", z.geoms == [], str(z.geoms))


def test_gui_theme_switch():
    """界面上的主题下拉: 切一下立刻生效, 并记进配置"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  主题切换: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  主题切换: 建不了窗口({e})")
        return
    cfg_path = os.path.join(tempfile.mkdtemp(), "config.toml")
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        from vt import theme as thememod
        app = gui.App(root, config_path=cfg_path, with_tray=False)
        root.update()
        check("下拉框有三种选择", len(app.theme_cb["values"]) == 3,
              str(app.theme_cb["values"]))

        # 切到深色: 背景要真的变深
        app.theme_var.set("深色")
        app._on_theme_selected()
        root.update()
        check("切到深色后主题变了", app.theme_pref == "dark", app.theme_pref)
        dark_bg = app.pairs.cget("bg")
        check("深色下中英对照底色变深了", dark_bg != "#ffffff", str(dark_bg))
        # tag_config 返回的是 (选项名, 默认值, 屏幕值, 字体值, 颜色值) 这样的元组
        en_color = app.pairs.tag_config("en")["foreground"][-1]
        check("深色下英文是蓝的", en_color == thememod.DARK["accent"], str(en_color))
        check("深色记进配置了", app.cfg["ui"]["theme"] == "dark",
              str(app.cfg["ui"].get("theme")))

        # 切回亮色: 深色的样式不能留在这儿
        app.theme_var.set("浅色")
        app._on_theme_selected()
        root.update()
        check("切回亮色后主题变了", app.theme_pref == "light", app.theme_pref)
        check("亮色下底色回来了", app.pairs.cget("bg") == "#ffffff",
              str(app.pairs.cget("bg")))
        check("亮色记进配置了", app.cfg["ui"]["theme"] == "light",
              str(app.cfg["ui"].get("theme")))

        # 配置文件里确实写进去了
        with open(cfg_path, encoding="utf-8") as f:
            text = f.read()
        check("配置文件里有 theme", 'theme = "light"' in text, text[-200:])
        root.destroy()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_gui_window_state():
    """退出时记下窗体大小和左右分隔线位置, 下次启动恢复"""
    try:
        import tkinter as tk
    except ImportError:
        print("skip  窗口状态: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  窗口状态: 建不了窗口({e})")
        return
    cfg_path = os.path.join(tempfile.gettempdir(), "vt_test_window_state.toml")
    try:
        os.remove(cfg_path)
    except OSError:
        pass
    try:
        sys.path.insert(0, os.path.join(ROOT, "vt"))
        from vt import gui
        app = gui.App(root, config_path=cfg_path, with_tray=False)
        root.geometry("1150x680+30+40")
        root.update()
        app.body.sashpos(0, 400)
        root.update()
        app._save_window_state()
        geo = app.cfg["ui"]["geometry"]
        check("退出前把窗体大小存进配置了", geo.startswith("1150x680"), geo)
        check("退出前把分隔线位置存进配置了",
              app.cfg["ui"]["sash"] == 400, str(app.cfg["ui"]["sash"]))
        root.destroy()

        # 重新开一个: 应该按上次的大小和分隔线位置来
        root2 = tk.Tk()
        app2 = gui.App(root2, config_path=cfg_path, with_tray=False)
        want = app2.cfg["ui"]["sash"]
        t0 = time.time()
        while time.time() - t0 < 2 and app2.body.sashpos(0) != want:
            root2.update()
            time.sleep(0.05)
        root2.update()
        sw, sh = root2.winfo_screenwidth(), root2.winfo_screenheight()
        w, h = (int(x) for x in app2.cfg["ui"]["geometry"].split("+")[0].split("x"))
        exp_w = max(900, min(w, sw - 80))
        exp_h = max(560, min(h, sh - 100))
        check("下次启动恢复了窗体大小",
              root2.geometry().startswith(f"{exp_w}x{exp_h}"), root2.geometry())
        check("下次启动恢复了分隔线位置", app2.body.sashpos(0) == want,
              f"{app2.body.sashpos(0)} vs {want}")
        root2.destroy()

        # 分隔线拉到最左边(位置 0)也要记住: 0 是真实位置, 不能当成"没记过"
        root3 = tk.Tk()
        app3 = gui.App(root3, config_path=cfg_path, with_tray=False)
        root3.geometry("1150x680+30+40")
        root3.update()
        app3.body.sashpos(0, 0)
        root3.update()
        app3._save_window_state()
        check("拉到最左边时存的是 0", app3.cfg["ui"]["sash"] == 0,
              str(app3.cfg["ui"]["sash"]))
        root3.destroy()

        root4 = tk.Tk()
        app4 = gui.App(root4, config_path=cfg_path, with_tray=False)
        t0 = time.time()
        while time.time() - t0 < 2 and app4.body.sashpos(0) != 0:
            root4.update()
            time.sleep(0.05)
        root4.update()
        check("下次启动恢复了最左边的分隔线", app4.body.sashpos(0) == 0,
              str(app4.body.sashpos(0)))
        root4.destroy()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_quit_during_stop_waits():
    """停止过程中点「退出」: 不能立刻销毁窗口。

    以前 quit() 会直接调 stop(), 而 stop() 开头有"已经在停了就返回"的早退,
    于是退出流程直接往下走 -> 窗口在子进程还活着的时候就被销毁, 事件文件
    也被提前删掉(新一轮的中英对照整轮空白)。
    """
    try:
        import tkinter as tk
    except ImportError:
        print("skip 界面冒烟: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip 界面冒烟: 建不了窗口({e})")
        return
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import gui
    app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                  with_tray=False)
    root.update()

    app._stopping = True          # 假装正在停子进程
    app.quit()
    check("停止过程中点退出不会立刻开始退出流程",
          not app._quit_started, str(app._quit_started))
    check("停止过程中点退出会记下停完再退", app._quit_after_stop is True)

    app._stopping = False
    app.quit()
    check("停完之后真的会退出", app._quit_started and app._quitting,
          f"{app._quit_started}/{app._quitting}")
    try:
        root.update()
    except Exception:
        pass


def test_quit_button():
    """界面工具栏: 有「退出」「查看日志」「清空日志」; 点「退出」能干净关掉窗口

    注意: 这个用例会销毁 Tk root, 所以必须排在最后。
    """
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        print("skip  退出按钮: 没装 tkinter")
        return
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"skip  退出按钮: 建不了窗口({e})")
        return
    sys.path.insert(0, os.path.join(ROOT, "vt"))
    from vt import gui
    # 用临时配置文件: 点「退出」会写配置(记窗体大小), 别写进用户自己的 config.toml
    app = gui.App(root, config_path=os.path.join(tempfile.mkdtemp(), "config.toml"),
                  with_tray=False)
    root.update()

    buttons = {}

    def walk(w):
        for ch in w.winfo_children():
            if isinstance(ch, ttk.Button):
                buttons.setdefault(ch.cget("text"), ch)
            walk(ch)

    walk(root)
    check("界面工具栏有「退出」按钮", "退出" in buttons)
    check("界面工具栏有「清空日志」按钮(不在日志面板下面了)", "清空日志" in buttons)
    check("界面工具栏有「查看日志」按钮", "查看日志" in buttons)

    # 右侧面板(中英对照)下面不该再挂按钮
    body = root.winfo_children()[0].winfo_children()[1]
    right = body.winfo_children()[1]
    check("右侧面板下面没有多余按钮",
          not any(isinstance(c, ttk.Button) for c in right.winfo_children()),
          str([c.winfo_class() for c in right.winfo_children()]))

    # 日志窗口没开的时候 app.log 是空的, 点了「查看日志」才有
    check("日志窗口没开时没有日志控件", app.log is None)
    if "查看日志" in buttons:
        buttons["查看日志"].invoke()
        root.update()
        check("点「查看日志」能开出日志窗口", app.log is not None)
        check("日志窗口是独立窗口", app.log_win is not None
              and app.log_win is not root)

    # 日志泵得在跑(否则日志框永远空的, 也判断不出"就绪")
    t0 = time.time()
    while time.time() - t0 < 1.5 and not (app.log and app.log.get("1.0", "end").strip()):
        root.update()
        time.sleep(0.05)
    check("日志框里有内容(日志泵在工作)",
          bool(app.log and app.log.get("1.0", "end").strip()))

    if "清空日志" in buttons:
        buttons["清空日志"].invoke()
        check("「清空日志」能清空日志框",
              not (app.log and app.log.get("1.0", "end").strip()))
        check("「清空日志」也清了历史缓冲", len(app.logbuf.rows) == 0, str(len(app.logbuf.rows)))

    if "退出" not in buttons:
        root.destroy()
        return
    buttons["退出"].invoke()
    try:
        alive = bool(root.winfo_exists())
    except Exception:
        alive = False          # root 没了 -> winfo_exists 会抛 TclError
    check("点「退出」能关掉窗口", not alive)
    check("退出后进入 _quitting 状态", app._quitting)


def main():
    tests = [
        # 托盘必须第一个跑: 同一个进程里 Tk root 一旦被 destroy, 新 root 就
        # pump 不到自定义窗口消息了(托盘回调就收不到)
        test_tray,
        test_firered_exe_explicit_path,
        test_transcribe_retry,
        test_transcribe_timeout_override,
        test_stream_finish_collects_all,
        test_emit_no_overlap,
        test_emit_real_speech_end,
        test_emit_forced_flag,
        test_latency_csv_speech_s,
        test_tts_empty_text_warns,
        test_tts_write_failure_warns,
        test_resample_continuity,
        test_find_tts_onnx_picks_matching_name,
        test_tts_model_kind_and_voice_count,
        test_voice_activity_rms_backend,
        test_voice_activity_silero_missing_model,
        test_restore_punctuation,
        test_find_punct_model,
        test_port_in_use,
        test_open_log_appends_and_survives_locked_file,
        test_sherpa_endpoint_rules,
        test_make_asr_passes_rule1,
        test_split_clauses,
        test_clause_segmenter,
        test_config_roundtrip,
        test_output_sink_reuses_one_stream,
        test_synth_with_sink_keeps_stream_open,
        test_job_queue_take_wakes_immediately,
        test_audio_queue_is_bounded,
        test_event_reader_reads_in_bounded_chunks,
        test_doctor_runs_in_background,
        test_args_to_cli,
        test_args_to_cli_backend_override,
        test_config_bom_and_bad_values,
        test_session_eof_not_leaked_to_next_run,
        test_open_log_file_restores_stdout,
        test_log_file_config,
        test_alert_config,
        test_doctor_alert,
        test_job_queue_barge_in_keeps_pending,
        test_job_queue_stale_job_not_dropped,
        test_job_queue_restore_front,
        test_job_queue_clear,
        test_job_queue_restore_bounded,
        test_has_speech_content,
        test_mt_empty_translation_retried,
        test_mt_chinese_echo_retried,
        test_cut_repetition,
        test_mt_repetition_truncated,
        test_alert_sound,
        test_alert_before_english,
        test_dev_label_parse,
        test_doctor_handles_bad_device_number,
        test_doctor_ports_tell_busy_from_healthy,
        test_args_to_cli_passes_firered_timeout,
        test_run_extra_args_override_config,
        test_session_finds_grandchildren,
        test_cut_repetition_keeps_case_and_punctuation,
        test_latency_csv_escapes_quotes,
        test_read_wav_rejects_stereo,
        test_tts_chunk_resample_is_continuous,
        test_skip_resample_advances_state,
        test_pipeline_exit_code_on_error,
        test_pairs_by_tag_bounded,
        test_resolve_path_expands_user,
        test_clipboard_still_copies,
        test_warmup_failure_is_logged,
        test_theme_palettes,
        test_theme_resolve,
        test_theme_semantic_and_name,
        test_titlebar_helpers,
        test_gui_theme_switch,
        test_gui_smoke,
        test_gui_start_preparing_state,
        test_gui_start_failed_state,
        test_gui_alert_controls,
        test_gui_autosave,
        test_gui_pairs_table,
        test_gui_event_file,
        test_gui_window_state,
        test_gui_bad_config,
        test_gui_stop_keeps_ui_alive,
        test_config_defaults_match_poc,
        test_layer_no_tkinter,
        test_event_reader,
        test_pair_store,
        test_no_console_window,
        test_entry_scripts,
        test_icon_asset,
        test_quit_during_stop_waits,   # 会销毁 Tk root
        test_quit_button,      # 会销毁 Tk root, 放最后
    ]
    for t in tests:
        try:
            t()
        except Exception as e:
            print(f"FAIL  {t.__name__}  异常 {e}")
            FAILED.append(t.__name__)
    print()
    if FAILED:
        print(f"{len(FAILED)} 个用例失败: {', '.join(FAILED)}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
