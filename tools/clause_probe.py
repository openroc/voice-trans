#!/usr/bin/env python
"""子句切句探针: 验证「长句按标点切小句 + 强制切句的半截尾巴续到下一句」, 不接入也不改主链路。

背景
----
`pipeline.py` 的 `split_clauses` / `ClauseSegmenter` 是 P0 改动(借鉴 Luna-Translator
的子句边界强制切句)。本脚本只做观察, 方便回答两个问题:
  1. 给定一段文字/一段真实录音, 到底会切成哪几小句? 有没有丢字/重字?
  2. 尾巴续接起不起作用? 换不同后端(firered 有标点 / sherpa 中文无标点)差别在哪?

前置条件
--------
- 纯文本模式(--text / 默认内置样例)不需要模型、不需要 GPU。
- 音频模式(--wav)用 `pipeline.make_asr` 真跑 ASR, 后端/模型路径读 config.toml
  (可用 --backend 覆盖); `--translate` 再用 config.toml 的 MT 后端真翻一遍
  (mt.backend="llama" 时需要 llama-server 已启动, 或先用 mt.backend="opus")。

用法
----
     python tools/clause_probe.py                                   # 内置文本样例
     python tools/clause_probe.py --text "第一句。第二句。第三句。" --max-clause-chars 12
     python tools/clause_probe.py --wav models/asr/test_wavs_0.wav
     python tools/clause_probe.py --wav a.wav --backend firered --max-clause-chars 30 --translate
     python tools/clause_probe.py --wav a.wav --max-utt-secs 8 --translate --mt-backend opus

说明: 音频是一次性按帧喂进去的(不等实时), 但 VAD/端点规则都按样本数和静音段判,
所以切出来的句子和实时说话基本一致; `--max-utt-secs` 的强制切句同理按音频时长触发。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pipeline  # noqa: E402
from vt import config as cfgmod  # noqa: E402

# 内置样例: 第 1 条是 firered 实测输出(句末标点+混英文+半角句号), 第 2 条只有逗号
# (演示子句标点档), 第 3 条完全没标点(演示硬切档), 第 4 条演示小数点不当句号
SAMPLES = [
    "昨天是MONDAY, TODAY IS礼拜？THE DAY AFTER TOMORROW是星期三."
    "这是第一种，第二种叫呃与ALWAYS？ALWAYS什么意思啊？",
    "我们今天要讨论三个问题，第一个是预算问题，第二个是人力问题，"
    "第三个是上线时间，如果大家都没有意见的话那就先这么定下来，后续有问题再随时调整。",
    "我们今天要讨论三个问题第一个是预算问题第二个是人力问题第三个是上线时间"
    "如果大家都没有意见那就先这么定下来后续有问题再随时调整不用客气",
    "The price is 3.14 dollars per unit and the minimum order quantity is "
    "one hundred pieces. Let me know if you want a discount.",
]


def _squash(s):
    """去掉所有空白, 用来校验「不丢字不重字」."""
    return "".join(str(s).split())


def show_clauses(label, text, clauses):
    """打印一条结果切成了什么, 并校验拼回去还是原文."""
    print(f"{label}: ({len(text)} 字) {text}")
    for i, c in enumerate(clauses, 1):
        print(f"  [{i}] ({len(c)} 字) {c}")
    ok = _squash("".join(clauses)) == _squash(text)
    print(f"  -> 共 {len(clauses)} 段; 拼回不丢字不重字: {'OK' if ok else 'FAIL'}")
    return ok


def run_text(texts, max_chars):
    all_ok = True
    for t in texts:
        all_ok &= show_clauses("原文", t, pipeline.split_clauses(t, max_chars))

    # ClauseSegmenter 的尾巴续接: 模拟「连续说话被按时间硬切」的连续几条 ASR 结果
    print("\n--- 模拟连续说话 + 强制切句(尾巴续接) ---")
    seg = pipeline.ClauseSegmenter(max_chars)
    script = [
        ("我们今天要讨论三个问题，第一个是预算问题，第二个是", True),
        ("人力问题，第三个是上线时间，大家都记一下。", False),
        ("这一整段没有任何标点只能按时间硬切所以后半截", True),
        ("直接跟下一句一起说完了。", False),
        # firered 实测特征: 硬切在半截也会补句号
        ("先采集音频，然后送入语音.", True),
        ("识别模型得到中文文本。", False),
    ]
    for now, (text, forced) in enumerate(script):
        out = seg.feed(text, forced=forced, now=float(now))
        tag = "强制切句" if forced else "正常收句"
        print(f"[{tag}] 进: {text}")
        if not out:
            print("       出: (这次不发, 末尾半截留作尾巴)")
        for c in out:
            print(f"       出: {c}")
    # 探针里直接看一眼内部残留的尾巴(生产代码不读私有属性, 退出时随队列丢弃)
    if seg._carry:
        print(f"[结束] 还留着没发的尾巴(退出即丢弃): {seg._carry}")
    return all_ok


def transcribe_wav(asr, wav, quiet_s=3.0, timeout=120.0):
    """按 run_live 的方式喂 wav, 收集 (文本, forced) 列表.

    只用公开方法: 喂帧 -> take_final() 收句 -> 补静音等最后一句判停(拿到过句子后
    再安静 quiet_s 秒就收工, 规则同 FireRedAsr.finish) -> 各后端 finish() 兜底。
    """
    audio = pipeline.read_wav(wav)
    print(f"[wav] {wav}  {len(audio) / pipeline.SAMPLE_RATE:.2f}s")
    out = []

    def drain():
        got = 0
        while True:
            zh = asr.take_final()
            if not zh:
                break
            if pipeline.has_speech_content(zh):
                meta = dict(getattr(asr, "last_meta", None) or {})
                out.append((zh.strip(), bool(meta.get("forced"))))
                got += 1
        return got

    step = pipeline.FRAME_SIZE * 10
    for i in range(0, len(audio), step):
        asr.accept(audio[i:i + step])
        drain()

    pad = np.zeros(int(0.2 * pipeline.SAMPLE_RATE), dtype=np.float32)
    t0 = time.perf_counter()
    last_got = time.perf_counter() if out else None
    while time.perf_counter() - t0 < timeout:
        asr.accept(pad)
        time.sleep(0.2)
        if drain():
            last_got = time.perf_counter()
            continue
        if last_got is not None and time.perf_counter() - last_got >= quiet_s:
            break
        if last_got is None and time.perf_counter() - t0 >= 6.0:
            break      # 一直没判成句(短音频/太轻), 交给 finish 的兜底解码

    rest = str(asr.finish() or "").strip()
    if rest and pipeline.has_speech_content(rest):
        out.append((rest, False))
    return out


def run_wav(args, max_chars):
    cfg, err = cfgmod.load_config()
    if err:
        print(f"[warn] {err}")
    overrides = {"asr_backend": args.backend, "max_utt_secs": args.max_utt_secs,
                 "firered_exe": args.firered_exe, "mt_backend": args.mt_backend}
    ns = cfgmod.build_args(cfg, overrides)
    asr = pipeline.make_asr(ns)
    try:
        utts = transcribe_wav(asr, args.wav)
    finally:
        if hasattr(asr, "close"):
            asr.close()
    print(f"\n[ASR] 共收 {len(utts)} 句, max_clause_chars={max_chars}")

    seg = pipeline.ClauseSegmenter(max_chars)
    emitted = []
    for idx, (zh, forced) in enumerate(utts, 1):
        now = float(idx)
        parts = seg.feed(zh, forced=forced, now=now)
        emitted.extend(parts)
        forced_tag = " [强制切句]" if forced else ""
        print(f"#{idx}{forced_tag} 进({len(zh)}字): {zh}")
        for j, p in enumerate(parts, 1):
            print(f"      出{j}({len(p)}字): {p}")
        if not parts:
            print("      出: (尾巴留到下一句)")
    if seg._carry:
        print(f"[结束] 残留未发的尾巴(退出即丢弃): {seg._carry}")

    if not utts:
        print("没有识别到内容, 结束")
        return True
    # 丢字校验: 强制切句时会有意丢掉「切点上 ASR 补的句末标点」(它是假的句末, 留着会把
    # 半截话当完整句), 所以比的是「去掉空白和句末标点后的内容」
    def content(s):
        return "".join(ch for ch in s if ch not in " \t\r\n" + pipeline._CLAUSE_TERMINAL)

    lost = content("".join(u for u, _ in utts)) != content("".join(emitted))
    print(f"所有子句拼回 == 所有 ASR 原文(忽略空白和句末标点): {'OK' if not lost else 'FAIL'}")
    ok = not lost

    if args.translate:
        tr = pipeline.make_translator(ns)
        print(f"\n[MT] 后端={ns.mt_backend} 对比「整句翻」和「切子句翻」")
        t0 = time.perf_counter()
        whole_ens = [tr.translate(zh) for zh, _ in utts]
        t_whole = time.perf_counter() - t0
        t0 = time.perf_counter()
        clause_ens = [tr.translate(p) for p in emitted]
        t_split = time.perf_counter() - t0
        print(f"整句翻: {len(utts)} 次, 共 {t_whole:.2f}s -> {' '.join(whole_ens)}")
        print(f"切子句: {len(emitted)} 次, 共 {t_split:.2f}s -> {' '.join(clause_ens)}")
    return ok


def main():
    ap = argparse.ArgumentParser(description="子句切句探针(只验证, 不接主链路)")
    ap.add_argument("--wav", help="给 wav 文件真跑 ASR 看切句; 不给则只跑文本")
    ap.add_argument("--text", action="append", help="自定义文本(可多次给), 不给用内置样例")
    ap.add_argument("--max-clause-chars", type=int, default=None,
                    help="切句上限字符数, 0=不切; 默认取 config.toml 的 asr.max_clause_chars")
    ap.add_argument("--backend", choices=["sherpa", "firered"], default=None,
                    help="ASR 后端(默认取 config.toml)")
    ap.add_argument("--firered-exe", default=None, help="覆盖 crispasr.exe 路径")
    ap.add_argument("--max-utt-secs", type=float, default=None,
                    help="强制切句秒数(演示尾巴续接用, 例如 --max-utt-secs 8)")
    ap.add_argument("--translate", action="store_true",
                    help="音频模式下再用 MT 后端对比整句翻/切子句翻")
    ap.add_argument("--mt-backend", choices=["opus", "llama"], default=None,
                    help="--translate 用的 MT 后端(默认取 config.toml; llama 需先起服务)")
    args = ap.parse_args()

    cfg, err = cfgmod.load_config()
    if err:
        print(f"[warn] {err}")
    max_chars = args.max_clause_chars
    if max_chars is None:
        max_chars = int(cfg["asr"].get("max_clause_chars", 60) or 0)

    if args.wav:
        ok = run_wav(args, max_chars)
    else:
        ok = run_text(args.text or SAMPLES, max_chars)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
