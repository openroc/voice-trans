"""整条实时链路基准: 用假麦克风把 wav 灌进 pipeline.run_live(), 看端到端日志.

用法:
    python tools\\bench_live.py <wav> [server|stream] [停顿秒数]
"""
import os
import signal
import sys
import threading
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pipeline  # noqa: E402

FAKE_PCM = None


class FakeIn:
    """假的 sounddevice.InputStream: 按真实速度把 wav 推给回调."""

    def __init__(self, samplerate=16000, callback=None, **kw):
        self.samplerate = samplerate
        self.callback = callback

    def __enter__(self):
        pcm = FAKE_PCM

        def run():
            chunk = int(0.1 * self.samplerate)
            for i in range(0, len(pcm), chunk):
                piece = pcm[i : i + chunk]
                if len(piece) < chunk:
                    piece = np.pad(piece, (0, chunk - len(piece)))
                self.callback(piece.reshape(-1, 1), None, None, None)
                time.sleep(0.1)
            time.sleep(8)
            # Windows 下 signal.raise_signal 不能中断主线程, 直接挂 stop 事件
            if pipeline.LIVE_STOP is not None:
                pipeline.LIVE_STOP.set()

        threading.Thread(target=run, daemon=True).start()
        return self

    def __exit__(self, *a):
        return False


def install_fake_devices():
    """把 sounddevice 换成假麦克风(按真实速度灌 wav), 并让设备查询返回 16kHz."""
    pipeline.sd.InputStream = FakeIn
    _real_qd = pipeline.sd.query_devices

    def qd(dev=None, kind=None):
        if kind == "input":
            return {"default_samplerate": 16000.0, "max_input_channels": 1}
        return _real_qd(dev, kind)

    pipeline.sd.query_devices = qd


def main():
    global FAKE_PCM
    wav = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "models", "asr", "test_wavs_1.wav")
    mode = sys.argv[2] if len(sys.argv) > 2 else "server"

    w = wave.open(wav, "rb")
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    pcm = np.concatenate([pcm, np.zeros(int(4.0 * pipeline.SAMPLE_RATE), dtype=np.float32)])

    FAKE_PCM = pcm
    install_fake_devices()

    class Args:
        asr_backend = "firered"
        firered_model = r"H:\Models\models\firered-asr2-aed-q8_0.gguf"
        firered_exe = None
        firered_mode = mode
        firered_url = None
        threads = 8
        endpoint_silence = 1.0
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
        latency_csv = os.environ.get("VT_LATENCY_CSV")

    if len(sys.argv) > 3:
        Args.endpoint_silence = float(sys.argv[3])
    if len(sys.argv) > 4:
        Args.asr_backend = sys.argv[4]
    try:
        pipeline.run_live(Args())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
