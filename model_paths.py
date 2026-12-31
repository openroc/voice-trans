"""模型/运行时文件的位置和查找规则(纯 stdlib, 谁都能 import)。

为什么单独放一个模块:
- pipeline.py(核心链路)和 vt/doctor.py(预检)都要知道"模型在哪、crispasr 在哪、
  TTS 音色该选哪个"。以前预检是 import pipeline 拿这些的, 结果为了看几个文件
  在不在, 把 torch/transformers/sherpa_onnx 全拉起来了(慢, 还占内存)。
- pipeline.py 保持能独立跑(`python pipeline.py`), 所以这个模块放在仓库根目录,
  放在 vt/ 包的外面, 两边都能 import, 谁也不依赖谁。

分层位置: 共享内核(最底层) <- 核心链路(pipeline.py) / 应用层(vt/*)
"""
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(ROOT, "models")
ASR_DIR = os.path.join(MODELS, "asr")
MT_DIR = os.path.join(MODELS, "mt")
DEFAULT_TTS_DIR = os.path.join(MODELS, "tts", "vits-piper-en_US-lessac-medium")
VAD_MODEL = os.path.join(MODELS, "vad", "silero_vad.onnx")
PUNCT_DIR = os.path.join(MODELS, "punct")

SHERPA_FILES = ("tokens.txt", "encoder.int8.onnx", "decoder.int8.onnx")


def sherpa_model_files():
    """sherpa 后端要的三个模型文件(全路径)。"""
    return [os.path.join(ASR_DIR, n) for n in SHERPA_FILES]


def find_firered_exe(explicit=None):
    """找 crispasr.exe; 显式指定的不存在就直接报错(不静默回退)。

    显式指定时不回退是有意的: 否则用户以为在测自定义 runtime, 其实没有。
    """
    if explicit:
        if not os.path.isfile(explicit):
            raise FileNotFoundError(f"指定的 crispasr 可执行文件不存在: {explicit}")
        return explicit
    candidates = [
        # 本机源码编译的 CUDA 版 (sm_61, 无 AVX2 基线) — 优先
        os.path.join(ROOT, "tools", "crispasr-src", "build-cuda", "bin", "crispasr.exe"),
        os.path.join(ROOT, "tools", "crispasr", "cuda", "crispasr-windows-x86_64-cuda126-non-cuda", "crispasr.exe"),
        os.path.join(ROOT, "tools", "crispasr", "crispasr-windows-x86_64-cpu-legacy", "crispasr.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise FileNotFoundError(
        "找不到 crispasr.exe, 请用 --firered-exe 指定 (CrispASR runtime, 支持 firered-asr GGUF)"
    )


def tts_model_kind(model_dir):
    """音色模型是哪一类: "kokoro" 还是 "vits"。

    判据是目录里有没有 voices.bin —— Kokoro 的音色向量单独存在这个文件里,
    vits(Piper) 是一个音色一个 .onnx, 没有 voices.bin。
    """
    try:
        return "kokoro" if os.path.isfile(os.path.join(model_dir, "voices.bin")) else "vits"
    except OSError:
        return "vits"


def kokoro_voice_count(model_dir):
    """Kokoro 的音色个数(voices.bin 里每个音色 510x1x256 个 float32)。"""
    path = os.path.join(model_dir, "voices.bin")
    if not os.path.isfile(path):
        return 0
    per_voice = 510 * 1 * 256 * 4
    return os.path.getsize(path) // per_voice


def find_tts_onnx(model_dir):
    """音色目录里挑一个 .onnx; 多个时挑文件名和目录名对得上的那个。"""
    files = [f for f in os.listdir(model_dir) if f.endswith(".onnx")]
    if not files:
        raise FileNotFoundError(f"no .onnx model found in {model_dir}")
    if len(files) == 1:
        return os.path.join(model_dir, files[0])
    # 多个 onnx 时: 优先挑文件名和目录名对得上的(目录名一般是 <厂商>-<音色>),
    # 否则退回文件名最短的, 免得加载到目录里多余的模型
    base = os.path.basename(os.path.normpath(model_dir)).lower()

    def score(f):
        stem = os.path.splitext(f)[0].lower()
        if not stem:
            return (4, 0, f)
        if stem == base:
            return (0, -len(stem), f)      # 完全同名
        if base.endswith(stem):
            return (1, -len(stem), f)      # 去掉厂商前缀后的同名, 越长越具体
        if stem in base:
            return (2, -len(stem), f)
        if base in stem:
            return (3, -len(stem), f)
        return (4, len(stem), f)            # 兜底: 最短文件名(同名长度按字典序, 保证可复现)

    files.sort(key=score)
    return os.path.join(model_dir, files[0])


def find_punct_model():
    """找标点恢复模型(给 sherpa 的无标点输出补标点); 找不到返回 None。

    目录约定: models/punct/<模型目录>/model*.onnx。int8 版优先(小 4 倍)。
    """
    if not os.path.isdir(PUNCT_DIR):
        return None
    for name in sorted(os.listdir(PUNCT_DIR)):
        d = os.path.join(PUNCT_DIR, name)
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if f.startswith("model") and f.endswith(".onnx"):
                return os.path.join(d, f)
    return None


def wav_duration(path):
    """读 wav 的时长(秒); 读不了就抛异常(调用方自己兜)。

    只用 stdlib 的 wave: 预检只要知道"这个提示音多长", 不值得为了它把 numpy 拉起来。
    """
    import wave
    with wave.open(path, "rb") as w:
        frames = w.getnframes()
        rate = w.getframerate() or 1
    return frames / float(rate)
