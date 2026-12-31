#!/usr/bin/env python
"""抢话判定探针: 比较「本地 Silero VAD」和「旧的 RMS 能量阈值」, 只验证不改主链路。

背景
----
实时链路抢话(`--barge-in`)原来只看麦克风块的 RMS 能量: 超过阈值、连续 3 块
(300ms)就算有人说话。问题是能量不等于语音 —— 键盘声、关门声、纯音都能过阈值。
现在多了一个选择: 本地 Silero VAD(`--vad-backend silero`, 默认), 它判的是"是不是
人声"。

本脚本拿同一段音频同时跑两种判定, 打印每块的判断和触发时刻, 方便对比:
  1. 哪些声音会被误判成"有人说话"(静音/纯音/白噪声/键盘声)?
  2. 真人说话时, 两种判定分别多久才认出来(抢话延迟)?
  3. Silero 判定为"有人说话"的比例是多少(决定抢话是否够灵敏)?

用法
----
     python tools/vad_probe.py                              # 内置合成样例(不需要音频)
     python tools/vad_probe.py --wav a.wav                 # 真实录音(16k/单声道最好)
     python tools/vad_probe.py --wav a.wav --rms 0.012     # 换 RMS 阈值
     python tools/vad_probe.py --mic --seconds 10          # 录 10 秒麦克风实时看
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pipeline  # noqa: E402

SR = pipeline.SAMPLE_RATE          # 16000
BLOCK = 1600                       # 100ms, 和实时链路一致


def synth_cases(seconds=2.0):
    """内置的四种声音: 静音/纯音/白噪声/合成语音(拿 TTS 音色合一句英文当"人声")."""
    n = int(seconds * SR)
    t = np.arange(n, dtype=np.float32) / SR
    cases = [
        ("静音", np.zeros(n, dtype=np.float32)),
        ("440Hz 纯音", (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)),
        ("白噪声(σ=0.05)", (np.random.default_rng(0).standard_normal(n) * 0.05).astype(np.float32)),
        ("键盘声(短促咔哒)", keyboard(n)),
    ]
    return cases


def keyboard(n, rate=6.0):
    """模拟键盘声: 每秒几次短促的高频脉冲 + 咔哒噪声."""
    out = np.zeros(n, dtype=np.float32)
    rng = np.random.default_rng(1)
    per = 0.02
    for start in np.arange(0, n / SR, 1.0 / rate):
        i = int(start * SR)
        ln = int(per * SR)
        if i + ln >= n:
            break
        env = np.exp(-np.linspace(0, 6, ln)).astype(np.float32)
        out[i:i + ln] += (rng.standard_normal(ln) * env * 0.35).astype(np.float32)
    return out


def read_wav(path):
    """读 wav, 统一成 16k 单声道 float32。"""
    with wave.open(path, "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError(f"只支持 16-bit wav: {path}")
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if sr != SR:
        idx = np.linspace(0, len(a) - 1, int(len(a) * SR / sr))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
    return a


def run_case(label, audio, rms_threshold, make_silero=None):
    """同一段音频同时跑两种判定。"""
    n_blocks = len(audio) // BLOCK
    rms_flags, rms_of = [], []
    for i in range(n_blocks):
        blk = audio[i * BLOCK:(i + 1) * BLOCK]
        r = float(np.sqrt(np.mean(blk ** 2)))
        rms_of.append(r)
        rms_flags.append(r > rms_threshold)

    sil_flags = []
    silero = None
    if make_silero is not None:
        silero = make_silero()
        for i in range(n_blocks):
            silero.feed(audio[i * BLOCK:(i + 1) * BLOCK])
            sil_flags.append(silero.is_speech())

    def first_true(flags):
        for i, f in enumerate(flags):
            if f:
                return i * 100
        return None

    print(f"\n--- {label} ({n_blocks * 100}ms, RMS 均值 {np.mean(rms_of):.4f}, "
          f"峰值 {max(rms_of):.4f})")
    print(f"  RMS  判定为有人声: {sum(rms_flags)}/{n_blocks} 块, 首次 {first_true(rms_flags)} ms")
    if silero is not None:
        print(f"  Silero 判定为有人声: {sum(sil_flags)}/{n_blocks} 块, 首次 {first_true(sil_flags)} ms")
    return rms_flags, sil_flags


def main():
    ap = argparse.ArgumentParser(description="抢话判定探针(Silero vs RMS)")
    ap.add_argument("--wav", default=None, help="音频文件(16k/单声道最好)")
    ap.add_argument("--mic", action="store_true", help="录麦克风实时看")
    ap.add_argument("--seconds", type=float, default=5.0, help="--mic 录多少秒")
    ap.add_argument("--rms", type=float, default=0.012, help="RMS 阈值")
    ap.add_argument("--threshold", type=float, default=0.5, help="Silero 语音阈值")
    ap.add_argument("--no-silero", action="store_true", help="不跑 Silero(模型缺失时用)")
    args = ap.parse_args()

    silero = None
    make_silero = None
    if not args.no_silero:
        try:
            model = os.path.join(pipeline.MODELS, "vad", "silero_vad.onnx")
            if not os.path.isfile(model):
                raise FileNotFoundError(model)
            print(f"Silero VAD: {model}")
            make_silero = lambda: pipeline.VoiceActivity(backend="silero",
                                                        threshold=args.threshold)
        except Exception as e:
            print(f"Silero 不可用({e}), 只跑 RMS 判定")
            make_silero = None

    if args.wav:
        audio = read_wav(args.wav)
        run_case(os.path.basename(args.wav), audio, args.rms, make_silero)
    elif args.mic:
        import sounddevice as sd
        print(f"录 {args.seconds:.0f}s 麦克风...")
        buf = []
        with sd.InputStream(samplerate=SR, channels=1, dtype="float32",
                            blocksize=BLOCK) as st:
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < args.seconds:
                data, _ = st.read(BLOCK)
                buf.append(data.reshape(-1))
        run_case("麦克风", np.concatenate(buf), args.rms, make_silero)
    else:
        cases = synth_cases()
        # 再加一段真语音: 用本机的英文 TTS 合成一句(当"人声"参考)
        try:
            tts = pipeline.Tts()
            audio = tts.tts.generate(
                "Yesterday is Monday, today is Tuesday, and the day after tomorrow is Wednesday.",
                sid=0, speed=1.0)
            a = np.asarray(audio.samples, dtype=np.float32)
            if audio.sample_rate != SR:   # VAD 只吃 16k, 必须先重采样(不然判定是假的)
                idx = np.linspace(0, len(a) - 1, int(len(a) * SR / audio.sample_rate))
                a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
            cases.append((f"英文 TTS 合成(原 {audio.sample_rate}Hz)", a))
        except Exception as e:
            print(f"(没合成参考语音: {e})")
        for label, a in cases:
            run_case(label, a, args.rms, make_silero)
    return 0


if __name__ == "__main__":
    sys.exit(main())
