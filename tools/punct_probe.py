#!/usr/bin/env python
"""标点恢复探针: 看 sherpa 的无标点输出补上标点之后, 子句切分和译文有什么变化。

背景
----
sherpa 的中文 paraformer 不带标点(词表里只有 ' 和 .), 出来的中文是一长串没有
标点的字。P0 的「按标点边界切子句」在 sherpa 后端上就没法生效, 只能按字数硬切。
挂一个 ct-transformer 标点模型(sherpa-onnx 官方, 中英双语)就能把标点补回来。

本脚本拿同一段录音跑三件事, 方便对比:
  1. sherpa 原始输出(无标点)
  2. 标点恢复后的输出(带标点)
  3. 两种输出各自的子句切分结果和 MT 译文

用法
----
     python tools/punct_probe.py                                  # 用内置中文测试句
     python tools/punct_probe.py --wav a.wav                      # 真实录音
     python tools/punct_probe.py --wav a.wav --mt                 # 再对比一下译文
     python tools/punct_probe.py --wav a.wav --clause-chars 30    # 换子句长度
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

SAMPLE_TEXT = (
    "实时语音翻译工具的基本流程是这样的首先采集麦克风音频然后送入语音识别模型"
    "得到中文文本接着调用机器翻译把中文翻成英文最后由语音和合成英文读出来"
    "同时把中文字幕显示在界面上整个过程在本机完成不需要联网"
)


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
    if sr != pipeline.SAMPLE_RATE:
        idx = np.linspace(0, len(a) - 1, int(len(a) * pipeline.SAMPLE_RATE / sr))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
    return a


def main():
    ap = argparse.ArgumentParser(description="标点恢复探针")
    ap.add_argument("--wav", default=None, help="音频文件(不给就用内置文本)")
    ap.add_argument("--clause-chars", type=int, default=60, help="子句最大字符数")
    ap.add_argument("--mt", action="store_true", help="对比两种输出的 MT 译文")
    args = ap.parse_args()

    restorer = pipeline.make_punctuation()
    if restorer is None:
        print("没有标点模型, 只能看原始输出(下载见 README「环境准备」)")

    if args.wav:
        audio = read_wav(args.wav)
        asr = pipeline.StreamingAsr()
        asr.accept(audio)
        plain = asr.finish()
        source = os.path.basename(args.wav)
    else:
        plain = SAMPLE_TEXT
        source = "内置中文测试句"

    t0 = time.perf_counter()
    punct = pipeline.restore_punctuation(plain, restorer)
    dt = (time.perf_counter() - t0) * 1000

    print(f"\n=== {source} ===")
    print(f"\n[无标点] {plain}")
    print(f"\n[有标点] {punct}")
    print(f"\n标点恢复耗时: {dt:.0f}ms")

    plain_clauses = pipeline.split_clauses(plain, args.clause_chars)
    punct_clauses = pipeline.split_clauses(punct, args.clause_chars)
    print(f"\n子句切分(无标点, {len(plain_clauses)} 段):")
    for c in plain_clauses:
        print(f"  - {c}")
    print(f"\n子句切分(有标点, {len(punct_clauses)} 段):")
    for c in punct_clauses:
        print(f"  - {c}")

    if args.mt:
        tr = pipeline.make_translator(type("A", (), {"mt_backend": "opus"})())
        print("\n[翻译 无标点]")
        for c in plain_clauses:
            print(f"  - {tr.translate(c)}")
        print("\n[翻译 有标点]")
        for c in punct_clauses:
            print(f"  - {tr.translate(c)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
