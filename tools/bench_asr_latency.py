"""收句延迟基准: 实时喂音频给 ASR 后端, 测"话说完 -> 文本出来"的秒数.

用法:
    python tools\\bench_asr_latency.py <wav> [停顿秒数] [server|stream] [sherpa|firered]

例:
    python tools\\bench_asr_latency.py models\\asr\\test_wavs_1.wav 1.0 server firered
"""
import os
import sys
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pipeline  # noqa: E402


class Args:
    asr_backend = "firered"
    firered_model = r"H:\Models\models\firered-asr2-aed-q8_0.gguf"
    firered_exe = None
    firered_mode = "server"
    firered_url = None
    threads = 8
    endpoint_silence = 1.0
    endpoint_rule1 = 2.4


def main():
    wav = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "models", "asr", "test_wavs_1.wav")
    endpoint = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
    Args.endpoint_silence = endpoint
    if len(sys.argv) > 3:
        Args.firered_mode = sys.argv[3]
    if len(sys.argv) > 4:
        Args.asr_backend = sys.argv[4]

    w = wave.open(wav, "rb")
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    # 后面接 3s 静音, 让 VAD 能收句
    pcm = np.concatenate([pcm, np.zeros(int(3.0 * pipeline.SAMPLE_RATE), dtype=np.float32)])

    asr = pipeline.make_asr(Args(), silence=endpoint)
    chunk = int(0.1 * pipeline.SAMPLE_RATE)
    t_feed = 0.0
    t_start = time.perf_counter()
    lat = []
    last_loud = 0.0
    for i in range(0, len(pcm), chunk):
        piece = pcm[i : i + chunk]
        asr.accept(piece)
        t_feed += len(piece) / pipeline.SAMPLE_RATE
        if float(np.sqrt(np.mean(piece ** 2))) > 0.01:
            last_loud = t_feed
        while True:
            txt = asr.take_final()
            if not txt:
                break
            d = time.perf_counter() - (t_start + last_loud)
            lat.append(d)
            print(f"  话说完~{last_loud:.2f}s  ->  {d:.2f}s 后出文本  {txt!r}", flush=True)
        # 按音频进度对齐真实时间轴: 固定 sleep(0.1) 每次会超十几毫秒,
        # 累积起来凭空多出 1s 多的"延迟"(实测 sherpa 收句 2.39s -> 1.10s)
        target = t_start + t_feed
        now = time.perf_counter()
        if target > now:
            time.sleep(target - now)
    if lat:
        print(f"平均收句延迟: {sum(lat) / len(lat):.2f}s  (n={len(lat)})")
    if hasattr(asr, "close"):
        asr.close()


if __name__ == "__main__":
    main()
