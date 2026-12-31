#!/usr/bin/env python
"""TTS 音色对比探针: 同一批英文句子, 分别用不同音色模型合成, 比音质(给人听)和速度(给数字)。

背景
----
SpeakHub 用的是 Kokoro(int8 multi-lang v1.1), 我们现在用的是 vits-piper。
两边的 sherpa-onnx 都是同一个上游, 本机 `sherpa_onnx` 1.13.8 自带
`OfflineTtsKokoroModelConfig`, 所以换音色不用装任何新东西, 换个模型目录就行。

本脚本只做对比, 不接主链路:
- 逐个音色模型合成同一批句子, 打印加载耗时/每句合成耗时/音频时长/RTF;
- 合成结果写成 wav 放到 models/tts/_probe/ 下, 自己听;
- 音色模型加载走的是主链路那个 Tts 类(pipeline.Tts), 不用在这里再抄一遍配置。

用法
----
     python tools/tts_probe.py                       # 对比所有找到的音色模型
     python tools/tts_probe.py --only kokoro         # 只测 Kokoro
     python tools/tts_probe.py --only kokoro --sid 1 # Kokoro 换一个音色号
     python tools/tts_probe.py --list-voices         # 只列音色数就退出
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
import model_paths  # noqa: E402

TTS_DIR = os.path.join(ROOT, "models", "tts")
OUT_DIR = os.path.join(TTS_DIR, "_probe")

# kokoro v1.1-zh 的音色顺序(见 sherpa-onnx scripts/kokoro/v1.1-zh/generate_voices_bin.py):
# 0=af_maple 1=af_sol 2=bf_vale, 之后全是中文音色 zf_001.. / zm_009..
KOKORO_VOICE_NAMES = {0: "af_maple", 1: "af_sol", 2: "bf_vale"}

# 真实链路上会出现的英文句子(取自本机 MT 实测输出), 覆盖短句/长句/数字/专有名词
SENTENCES = [
    "Yesterday is Monday.",
    "Today is Tuesday, the day after tomorrow is Wednesday.",
    "The basic process of real-time speech translation tools is as follows.",
    "First, the microphone audio is collected and then sent into a speech recognition model.",
    "The price is 3.14 dollars per unit and the minimum order quantity is one hundred pieces.",
    "Let me know if you want a discount. We can deliver within three working days.",
]


def find_model_dirs(tts_dir):
    """找出音色目录: 有 .onnx 的子目录(排除 _probe 这种输出目录)。"""
    out = []
    if not os.path.isdir(tts_dir):
        return out
    for name in sorted(os.listdir(tts_dir)):
        d = os.path.join(tts_dir, name)
        if not os.path.isdir(d) or name.startswith("_"):
            continue
        if any(f.endswith(".onnx") for f in os.listdir(d)):
            out.append((name, d))
    return out


def write_wav(path, samples, sr):
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def run_model(name, model_dir, sid, speed, out_dir, sentences):
    print(f"\n================ {name} ================")
    t0 = time.perf_counter()
    tts = pipeline.Tts(model_dir=model_dir, voice_id=sid)
    load_s = time.perf_counter() - t0
    kind = tts.kind
    n_voices = model_paths.kokoro_voice_count(model_dir) if kind == "kokoro" else 1
    if kind == "kokoro" and sid >= n_voices:
        print(f"  [warn] sid={sid} 超出音色数 {n_voices}, 用 0")
        sid = 0
    voice = KOKORO_VOICE_NAMES.get(sid, f"#{sid}") if kind == "kokoro" else "唯一的音色"
    print(f"类型={kind}  加载耗时={load_s:.2f}s  采样率={tts.sample_rate}  "
          f"音色数={n_voices}  用音色={voice}")

    rows = []
    for i, text in enumerate(sentences, 1):
        t0 = time.perf_counter()
        audio = tts.tts.generate(text, sid=sid, speed=speed)
        dt = time.perf_counter() - t0
        dur = len(audio.samples) / float(audio.sample_rate) if audio.sample_rate else 0.0
        rtf = dt / dur if dur else 0.0
        rows.append((text, dt, dur, rtf))
        print(f"  [{i}] {dt * 1000:7.0f}ms  音频 {dur:5.2f}s  RTF {rtf:.2f}  | {text}")
        if out_dir:
            write_wav(os.path.join(out_dir, f"{name}_sid{sid}_{i}.wav"),
                      audio.samples, audio.sample_rate)

    tot_dt = sum(r[1] for r in rows)
    tot_dur = sum(r[2] for r in rows)
    if tot_dur:
        print(f"  合计: 合成 {tot_dt:.2f}s, 音频 {tot_dur:.2f}s, 整体 RTF {tot_dt / tot_dur:.2f}")
    else:
        print("  合计: 没出音频")
    return {"name": name, "kind": kind, "load_s": load_s, "sid": sid,
            "total_dt": tot_dt, "total_dur": tot_dur}


def main():
    ap = argparse.ArgumentParser(description="TTS 音色对比探针(只验证, 不接主链路)")
    ap.add_argument("--only", default=None, help="只测名字里含这个串的模型")
    ap.add_argument("--sid", type=int, default=0, help="音色号")
    ap.add_argument("--speed", type=float, default=1.0, help="语速")
    ap.add_argument("--threads", type=int, default=4, help="合成线程数")
    ap.add_argument("--no-write", action="store_true", help="不写 wav")
    ap.add_argument("--list-voices", action="store_true", help="只列音色数就退出")
    args = ap.parse_args()

    dirs = find_model_dirs(TTS_DIR)
    if not dirs:
        print(f"{TTS_DIR} 下没找到音色模型")
        return 1
    print("找到的音色模型: " + ", ".join(n for n, _ in dirs))

    if args.list_voices:
        for name, d in dirs:
            if model_paths.tts_model_kind(d) != "kokoro":
                continue
            print(f"{name}: kokoro, 音色数={model_paths.kokoro_voice_count(d)}, "
                  f"英文音色 0/1/2 = af_maple/af_sol/bf_vale")
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    out_dir = None if args.no_write else OUT_DIR
    results = []
    for name, d in dirs:
        if args.only and args.only.lower() not in name.lower():
            continue
        try:
            results.append(run_model(name, d, args.sid, args.speed, out_dir, SENTENCES))
        except Exception as e:
            print(f"{name}: 失败 {e}")

    if len(results) > 1:
        print("\n================ 汇总 ================")
        for r in results:
            print(f"{r['name']:36s} sid={r['sid']:<3} 加载 {r['load_s']:5.2f}s  "
                  f"合成 {r['total_dt']:6.2f}s  音频 {r['total_dur']:6.2f}s  "
                  f"RTF {r['total_dt'] / r['total_dur']:.2f}")
    if out_dir:
        print(f"\nwav 写到: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
