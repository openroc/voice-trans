"""分环节延时评估: 用假麦克风连续灌几句中文, 把每句的分段延时写成 CSV 再汇总.

用法:
    VT_MT_BACKEND=llama python tools\\bench_stages.py [源wav] [重复次数] [停顿秒数]

输出: 每个环节(端点->文本 / 排队 / MT / TTS首包 / 端到端)的 平均/中位/最大, 以及总表.
"""
import csv
import os
import signal
import sys
import threading
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import pipeline  # noqa: E402
import bench_live  # noqa: E402


def build_pcm(src_wav, repeat, gap_s):
    w = wave.open(src_wav, "rb")
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    gap = np.zeros(int(gap_s * pipeline.SAMPLE_RATE), dtype=np.float32)
    parts = []
    for i in range(repeat):
        if i:
            parts.append(gap)
        parts.append(pcm)
    parts.append(np.zeros(int(4.0 * pipeline.SAMPLE_RATE), dtype=np.float32))
    return np.concatenate(parts)


def summarize(csv_path):
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        print("没有记录")
        return
    stages = ["asr_ms", "queue_ms", "mt_ms", "tts_first_ms", "tts_total_ms", "e2e_ms"]
    names = {"asr_ms": "端点->文本", "queue_ms": "排队", "mt_ms": "MT翻译",
             "tts_first_ms": "TTS首包", "tts_total_ms": "TTS合成总", "e2e_ms": "语音停->出声"}
    print(f"\n{'环节':<14}{'平均':>9}{'中位':>9}{'最大':>9}{'最小':>9}")
    print("-" * 50)
    for s in stages:
        vals = [float(r[s]) for r in rows if r.get(s) not in ("", None)]
        if not vals:
            continue
        vals.sort()
        med = vals[len(vals) // 2]
        print(f"{names[s]:<14}{sum(vals)/len(vals):>8.0f}m{med:>8.0f}m{vals[-1]:>8.0f}m{vals[0]:>8.0f}m")
    print("-" * 50)
    print(f"共 {len(rows)} 句")
    for r in rows:
        print(f"  {r['zh'][:22]:<24} -> {r['en'][:40]}")


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "models", "asr", "test_wavs_1.wav")
    repeat = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    gap = float(sys.argv[3]) if len(sys.argv) > 3 else 8.0
    csv_path = os.path.join(ROOT, "tools", "latency.csv")
    if os.path.exists(csv_path):
        os.remove(csv_path)

    bench_live.FAKE_PCM = build_pcm(src, repeat, gap)
    bench_live.install_fake_devices()

    class Args:
        asr_backend = "firered"
        firered_model = r"H:\Models\models\firered-asr2-aed-q8_0.gguf"
        firered_exe = None
        firered_mode = "server"
        firered_url = None
        threads = 8
        endpoint_silence = 1.2
        endpoint_rule1 = 2.4
        mt_backend = os.environ.get("VT_MT_BACKEND", "opus")
        llama_url = os.environ.get("VT_LLAMA_URL", "http://127.0.0.1:8090")
        llama_timeout = 60.0
        mt_max_tokens = 256
        mt_thinking = False
        mt_mode = os.environ.get("VT_MT_MODE", "completion")
        tts_model_dir = os.path.join(ROOT, "models", "tts", "vits-piper-en_US-ryan-medium")
        mic = None
        out_device = None
        barge_in = False
        barge_rms = 0.012
        max_utt_secs = (float(os.environ["VT_MAX_UTT_SECS"])
                        if os.environ.get("VT_MAX_UTT_SECS") else None)
        vad_threshold = float(os.environ.get("VT_VAD_THRESHOLD", "0.5"))
        mic_gate_rms = float(os.environ.get("VT_MIC_GATE_RMS", "0.0"))
        latency_csv = csv_path

    try:
        pipeline.run_live(Args())
    except KeyboardInterrupt:
        pass
    print("\n===== 分环节延时汇总 =====")
    summarize(csv_path)


if __name__ == "__main__":
    main()
