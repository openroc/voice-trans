#!/usr/bin/env python
"""tinyasr 独立探针: 只验证「本机能不能跑、准不准、快不快」, 不接入 pipeline.py。

背景
----
TinyASR (https://huggingface.co/TelegramMessenger/TinyASR) 不是 ONNX/GGUF,
sherpa-onnx 和 CrispASR 都读不了。它的运行时是 Rust 库 tinyasr, 通过 C API
暴露, 模型是自定义 .tzf 格式。本脚本用 ctypes 直接调那个 C API。

前置条件
--------
1) 编译 DLL (Rust edition 2024, 需要 rustc>=1.85 + VS Build Tools):
     git clone --filter=blob:none --sparse https://github.com/dkaraush/tinyasr.git tools/tinyasr-src
     cd tools/tinyasr-src && git sparse-checkout set src include
     # 上游 Cargo.toml 只有 rlib/staticlib, ctypes 只能加载 DLL, 需加 cdylib:
     #   [lib] crate-type = ["rlib", "staticlib", "cdylib"]
     cargo build --release --features c-api
     # 产物: tools/tinyasr-src/target/release/tinyasr.dll
   也可以直接跑 tools/build_tinyasr.ps1。

2) 模型 (走 hf-mirror, huggingface.co 直连超时):
     python tools/tinyasr_probe.py --download
   会下 models/tinyasr/zh.tzf.gz + models/tinyasr/silero_vad.onnx.gz,
   解压成库要的未压缩格式: models/tinyasr/zh.tzf / models/tinyasr/silero_vad.onnx。

用法
----
     python tools/tinyasr_probe.py --wav models/asr/test_wavs_0.wav   # 跑一个 wav
     python tools/tinyasr_probe.py --mic                             # 麦克风实时
     python tools/tinyasr_probe.py --wav a.wav --compare              # 同时跑文件模式
                                                                  # (全上下文第二遍)
注意: tinyasr 是 GPL-3.0-or-later, 本脚本只是本地验证用, 别把它编进要分发的程序。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sys
import time
import urllib.request
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.path.join(ROOT, "models", "tinyasr")
DLL_PATH = os.path.join(ROOT, "tools", "tinyasr-src", "target", "release", "tinyasr.dll")
HF = "https://hf-mirror.com"
REPO = "TelegramMessenger/TinyASR"
SR = 16000

CLOCK = ctypes.CFUNCTYPE(ctypes.c_double)


def _lib() -> ctypes.CDLL:
    if not os.path.exists(DLL_PATH):
        sys.exit(
            f"找不到 DLL: {DLL_PATH}\n"
            "先编译: tools\\build_tinyasr.ps1"
        )
    lib = ctypes.CDLL(DLL_PATH)
    lib.tinyasr_load_file.restype = ctypes.c_void_p
    lib.tinyasr_load_file.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                      ctypes.c_char_p, ctypes.c_size_t]
    lib.tinyasr_free.argtypes = [ctypes.c_void_p]
    lib.tinyasr_set_threads.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    lib.tinyasr_chunk_ms.restype = ctypes.c_uint32
    lib.tinyasr_chunk_ms.argtypes = [ctypes.c_void_p]
    lib.tinyasr_lang_count.restype = ctypes.c_uint32
    lib.tinyasr_lang_count.argtypes = [ctypes.c_void_p]
    lib.tinyasr_lang.restype = ctypes.c_char_p
    lib.tinyasr_lang.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    lib.tinyasr_session_new.restype = ctypes.c_void_p
    lib.tinyasr_session_new.argtypes = [ctypes.c_void_p, ctypes.c_char_p, CLOCK,
                                        ctypes.c_uint32, ctypes.c_int,
                                        ctypes.c_char_p, ctypes.c_size_t]
    lib.tinyasr_session_push.restype = ctypes.c_char_p
    lib.tinyasr_session_push.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float),
                                         ctypes.c_size_t]
    lib.tinyasr_session_finish.restype = ctypes.c_char_p
    lib.tinyasr_session_finish.argtypes = [ctypes.c_void_p]
    lib.tinyasr_session_free.argtypes = [ctypes.c_void_p]
    lib.tinyasr_file_new.restype = ctypes.c_void_p
    lib.tinyasr_file_new.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                     ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
    lib.tinyasr_file_push.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float),
                                      ctypes.c_size_t]
    lib.tinyasr_file_next.restype = ctypes.c_char_p
    lib.tinyasr_file_next.argtypes = [ctypes.c_void_p]
    lib.tinyasr_file_finish.argtypes = [ctypes.c_void_p]
    lib.tinyasr_file_free.argtypes = [ctypes.c_void_p]
    return lib


def _err_buf(n: int = 512) -> ctypes.Array:
    return ctypes.create_string_buffer(n)


def download() -> None:
    """从 hf-mirror 下模型并解压成库要的格式 (.tzf / .onnx, 不带 .gz)。"""
    os.makedirs(MODEL_DIR, exist_ok=True)
    files = [("models/zh.tzf.gz", "zh.tzf"), ("models/silero_vad.onnx.gz", "silero_vad.onnx")]
    for remote, local in files:
        dest = os.path.join(MODEL_DIR, local)
        if os.path.exists(dest):
            print(f"  skip {dest}")
            continue
        gz = dest + ".gz"
        url = f"{HF}/{REPO}/resolve/main/{remote}"
        print(f"  get  {url}")
        with urllib.request.urlopen(url, timeout=120) as r, open(gz, "wb") as f:
            shutil.copyfileobj(r, f)
        import gzip
        with gzip.open(gz, "rb") as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.remove(gz)
        print(f"       -> {dest} ({os.path.getsize(dest) / 1e6:.1f} MB)")


def read_wav(path: str) -> list[float]:
    """读 wav -> mono float32 16k。"""
    with wave.open(path, "rb") as w:
        ch, width, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        sys.exit(f"只支持 16bit wav (当前 {width * 8}bit): {path}")
    import array
    a = array.array("h")
    a.frombytes(raw)
    if ch > 1:
        a = array.array("h", [sum(a[i:i + ch]) // ch for i in range(0, len(a), ch)])
    x = [v / 32768.0 for v in a]
    if sr != SR:
        ratio = SR / sr
        n2 = int(len(x) * ratio)
        x = [x[min(len(x) - 1, int(i / ratio))] for i in range(n2)]
    return x


def _words_text(words) -> str:
    return "".join(w.get("text", "") for w in words)


class TinyAsr:
    def __init__(self, lang: str | None = None, beam: int = 4, threads: int = 4):
        self.lib = _lib()
        self.err = _err_buf()
        asr = os.path.join(MODEL_DIR, "zh.tzf")
        vad = os.path.join(MODEL_DIR, "silero_vad.onnx")
        for p in (asr, vad):
            if not os.path.exists(p):
                sys.exit(f"缺模型文件: {p}\n先跑: python tools/tinyasr_probe.py --download")
        self.models = self.lib.tinyasr_load_file(asr.encode(), vad.encode(),
                                                 self.err, len(self.err))
        if not self.models:
            sys.exit(f"加载模型失败: {self.err.value.decode(errors='replace')}")
        self.lib.tinyasr_set_threads(self.models, threads)
        langs = [self.lib.tinyasr_lang(self.models, i).decode()
                 for i in range(self.lib.tinyasr_lang_count(self.models))]
        print(f"[tinyasr] 语言: {langs}  chunk={self.lib.tinyasr_chunk_ms(self.models)}ms")
        self.lang = lang if lang else (langs[0] if langs else "zh-Hans")
        print(f"[tinyasr] 使用语言: {self.lang}")

    def session(self):
        clock = CLOCK(lambda: time.perf_counter())
        self._clock = clock  # 必须留住引用, 否则回调被回收
        s = self.lib.tinyasr_session_new(self.models, self.lang.encode(), clock,
                                         4, 0, self.err, len(self.err))
        if not s:
            sys.exit(f"建 session 失败: {self.err.value.decode(errors='replace')}")
        return s

    def close(self):
        if self.models:
            self.lib.tinyasr_free(self.models)
            self.models = None


def run_stream(asr: TinyAsr, chunks, label: str = "") -> str:
    """喂音频块, 打印事件, 返回最终提交文本。"""
    s = asr.session()
    parts: list[str] = []
    t0 = time.perf_counter()
    first_commit = None
    audio_s = 0.0
    try:
        for chunk in chunks:
            buf = (ctypes.c_float * len(chunk))(*chunk)
            out = asr.lib.tinyasr_session_push(s, buf, len(chunk))
            audio_s += len(chunk) / SR
            for ev in json.loads(out or "[]"):
                kind = ev.get("type")
                if kind == "commit":
                    txt = _words_text(ev.get("words", []))
                    parts.append(txt)
                    if first_commit is None:
                        first_commit = time.perf_counter() - t0
                    print(f"  [commit {time.perf_counter() - t0:6.2f}s] {txt}")
                elif kind == "partial":
                    op = _words_text(ev.get("open", []))
                    tail = _words_text(ev.get("tail", []))
                    print(f"  [partial {time.perf_counter() - t0:6.2f}s] {op}|{tail}")
                elif kind == "eou":
                    print(f"  [eou    {time.perf_counter() - t0:6.2f}s] p={ev.get('p')}")
        out = asr.lib.tinyasr_session_finish(s)
        for ev in json.loads(out or "[]"):
            kind = ev.get("type")
            if kind == "commit":
                txt = _words_text(ev.get("words", []))
                parts.append(txt)
                print(f"  [commit {time.perf_counter() - t0:6.2f}s] {txt}")
            elif kind == "replace":
                txt = _words_text(ev.get("words", []))
                parts = [txt]
                print(f"  [replace {time.perf_counter() - t0:6.2f}s] {txt}")
            elif kind == "partial":
                print(f"  [partial {time.perf_counter() - t0:6.2f}s] "
                      f"{_words_text(ev.get('open', []))}|{_words_text(ev.get('tail', []))}")
    finally:
        asr.lib.tinyasr_session_free(s)
    dt = time.perf_counter() - t0
    text = "".join(parts)
    print(f"\n[{label}] 文本: {text}")
    print(f"[{label}] 音频 {audio_s:.2f}s / 耗时 {dt:.2f}s -> RTF {dt / max(audio_s, 1e-9):.3f}"
          + (f", 首次 commit {first_commit:.2f}s" if first_commit else ""))
    return text


def run_file(asr: TinyAsr, pcm: list[float]) -> str:
    """文件模式: 全上下文解码(相当于第二遍), 比流式更准但没有实时性。"""
    f = asr.lib.tinyasr_file_new(asr.models, asr.lang.encode(), 4,
                                  asr.err, len(asr.err))
    if not f:
        sys.exit(f"建 file 失败: {asr.err.value.decode(errors='replace')}")
    t0 = time.perf_counter()
    try:
        step = SR // 2
        for i in range(0, len(pcm), step):
            chunk = pcm[i:i + step]
            buf = (ctypes.c_float * len(chunk))(*chunk)
            asr.lib.tinyasr_file_push(f, buf, len(chunk))
            while True:
                out = asr.lib.tinyasr_file_next(f)
                if not out:
                    break
                for piece in json.loads(out or "[]"):
                    print(f"  [piece] {piece.get('text')}")
        asr.lib.tinyasr_file_finish(f)
        while True:
            out = asr.lib.tinyasr_file_next(f)
            if not out:
                break
            for piece in json.loads(out or "[]"):
                print(f"  [piece] {piece.get('text')}")
    finally:
        asr.lib.tinyasr_file_free(f)
    dt = time.perf_counter() - t0
    print(f"[file] 耗时 {dt:.2f}s -> RTF {dt / max(len(pcm) / SR, 1e-9):.3f}")
    return ""


def run_mic(asr: TinyAsr) -> None:
    import numpy as np
    import sounddevice as sd

    s = asr.session()
    print("[mic] 说中文, Ctrl+C 结束")
    blocksize = 1600  # 100ms

    def cb(indata, frames, time_info, status):
        if status:
            print("  [warn]", status)
        x = indata[:, 0].astype(np.float32).tolist()
        buf = (ctypes.c_float * len(x))(*x)
        out = asr.lib.tinyasr_session_push(s, buf, len(x))
        for ev in json.loads(out or "[]"):
            if ev.get("type") == "commit":
                print("  >>", _words_text(ev.get("words", [])))
            elif ev.get("type") == "eou":
                print(f"  [eou] p={ev.get('p')}")

    try:
        with sd.InputStream(samplerate=SR, channels=1, dtype="float32",
                            blocksize=blocksize, callback=cb):
            while True:
                time.sleep(0.5)
    except KeyboardInterrupt:
        print()
    finally:
        out = asr.lib.tinyasr_session_finish(s)
        for ev in json.loads(out or "[]"):
            if ev.get("type") in ("commit", "replace"):
                print("  >>", _words_text(ev.get("words", [])))
        asr.lib.tinyasr_session_free(s)


def main() -> None:
    ap = argparse.ArgumentParser(description="tinyasr 本机探针")
    ap.add_argument("--download", action="store_true", help="下模型 (hf-mirror)")
    ap.add_argument("--wav", help="要识别的 wav 文件")
    ap.add_argument("--mic", action="store_true", help="麦克风实时识别")
    ap.add_argument("--compare", action="store_true", help="额外跑一遍文件模式(全上下文)")
    ap.add_argument("--lang", help="语言码, 默认用模型里的第一个 (zh-Hans)")
    ap.add_argument("--threads", type=int, default=4, help="tinyasr 线程数")
    args = ap.parse_args()

    if args.download:
        download()
        if not (args.wav or args.mic):
            return

    if not (args.wav or args.mic):
        ap.error("给 --wav 或 --mic 之一 (或先跑 --download)")

    asr = TinyAsr(lang=args.lang, threads=args.threads)
    try:
        if args.wav:
            pcm = read_wav(args.wav)
            print(f"[wav] {args.wav}  {len(pcm) / SR:.2f}s")
            chunks = [pcm[i:i + 1600] for i in range(0, len(pcm), 1600)]
            run_stream(asr, chunks, "stream")
            if args.compare:
                run_file(asr, pcm)
        else:
            run_mic(asr)
    finally:
        asr.close()


if __name__ == "__main__":
    main()
