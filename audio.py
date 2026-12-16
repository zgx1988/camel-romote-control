"""远程声音采集（WASAPI Loopback）与播放"""
import logging
import queue
import threading
import time

import numpy as np

log = logging.getLogger("audio")

try:
    import pyaudiowpatch as pyaudio
except Exception:
    pyaudio = None

# PortAudio 的初始化与流打开/关闭在多线程同时调用时非线程安全，使用全局锁 + 单例保护
_pa_lock = threading.Lock()
_pa_inst = None


def _get_pa():
    global _pa_inst
    if pyaudio is None:
        return None
    if _pa_inst is None:
        _pa_inst = pyaudio.PyAudio()
    return _pa_inst


class AudioSender:
    """被控端：采集系统播放的声音并通过 send_fn(rate, channels, pcm_bytes) 发送"""

    def __init__(self, send_fn):
        self.send_fn = send_fn
        self.enabled = True
        self.running = False
        self._q = queue.Queue(maxsize=10)
        self._thread = None

    def set_enabled(self, enabled: bool):
        self.enabled = bool(enabled)

    def start(self):
        if pyaudio is None or self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self.running = False
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def _run(self):
        while self.running:
            stream = None
            try:
                with _pa_lock:
                    pa = _get_pa()
                    dev = pa.get_default_wasapi_loopback()
                    rate = int(dev["defaultSampleRate"])
                    ch = max(1, min(2, int(dev["maxInputChannels"])))
                    frames = max(256, int(rate * 0.04))  # 40ms

                    def _cb(in_data, frame_count, time_info, status):
                        if self.running and self.enabled and in_data:
                            try:
                                self._q.put_nowait((rate, ch, in_data))
                            except queue.Full:
                                try:
                                    self._q.get_nowait()
                                    self._q.put_nowait((rate, ch, in_data))
                                except Exception:
                                    pass
                        return (None, pyaudio.paContinue if self.running else pyaudio.paComplete)

                    stream = pa.open(
                        format=pyaudio.paInt16,
                        channels=ch,
                        rate=rate,
                        input=True,
                        input_device_index=dev["index"],
                        frames_per_buffer=frames,
                        stream_callback=_cb,
                    )
                    stream.start_stream()
                log.info("音频采集已启动: %s (%dHz %dch)", dev["name"], rate, ch)

                silent_streak = 0
                while self.running and stream.is_active():
                    try:
                        item = self._q.get(timeout=0.3)
                    except queue.Empty:
                        continue
                    if item is None:
                        break
                    if not self.enabled:
                        continue
                    r, c, pcm = item
                    arr = np.frombuffer(pcm, dtype=np.int16)
                    if arr.size and int(np.max(np.abs(arr))) < 8:
                        silent_streak += 1
                        if silent_streak > 3:
                            continue
                    else:
                        silent_streak = 0
                    try:
                        self.send_fn(r, c, pcm)
                    except Exception:
                        self.running = False
                        break
            except Exception as e:
                if self.running:
                    log.warning("音频采集异常（将在 2 秒后重试）: %s", e)
                    time.sleep(2.0)
            finally:
                if stream is not None:
                    with _pa_lock:
                        try:
                            stream.stop_stream()
                            stream.close()
                        except Exception:
                            pass


class AudioPlayer:
    """控制端：接收远端 PCM 音频并实时播放"""

    def __init__(self):
        self.muted = False
        self.running = False
        self._q = queue.Queue(maxsize=16)
        self._thread = None

    def start(self):
        if pyaudio is None or self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_muted(self, muted: bool):
        self.muted = bool(muted)
        if self.muted:
            while not self._q.empty():
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break

    def feed(self, rate: int, ch: int, pcm: bytes):
        if not self.running or self.muted or not pcm:
            return
        try:
            self._q.put_nowait((rate, ch, pcm))
        except queue.Full:
            try:
                self._q.get_nowait()
                self._q.put_nowait((rate, ch, pcm))
            except Exception:
                pass

    def stop(self):
        self.running = False
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    @staticmethod
    def _resample(pcm: bytes, src_rate: int, src_ch: int, dst_rate: int, dst_ch: int) -> bytes:
        arr = np.frombuffer(pcm, dtype=np.int16)
        if src_ch > 1:
            arr = arr.reshape(-1, src_ch)
        else:
            arr = arr.reshape(-1, 1)
        if src_ch != dst_ch:
            if dst_ch == 1:
                arr = arr.mean(axis=1, keepdims=True)
            else:
                arr = np.repeat(arr[:, :1], dst_ch, axis=1)
        if src_rate != dst_rate and arr.shape[0] > 1:
            n_out = max(1, int(round(arr.shape[0] * dst_rate / src_rate)))
            x_old = np.linspace(0, 1, arr.shape[0], endpoint=False)
            x_new = np.linspace(0, 1, n_out, endpoint=False)
            out = np.empty((n_out, dst_ch), dtype=np.int16)
            for c in range(dst_ch):
                out[:, c] = np.interp(x_new, x_old, arr[:, c]).astype(np.int16)
            return out.tobytes()
        return arr.astype(np.int16).tobytes()

    def _run(self):
        stream = None
        cur_fmt = None  # (src_rate, src_ch, out_rate, out_ch)
        try:
            while self.running:
                try:
                    item = self._q.get(timeout=0.3)
                except queue.Empty:
                    continue
                if item is None:
                    break
                if self.muted:
                    continue
                rate, ch, pcm = item
                if cur_fmt is None or cur_fmt[0] != rate or cur_fmt[1] != ch:
                    with _pa_lock:
                        if stream is not None:
                            try:
                                stream.stop_stream()
                                stream.close()
                            except Exception:
                                pass
                            stream = None
                        pa = _get_pa()
                        out_rate, out_ch = rate, ch
                        try:
                            stream = pa.open(format=pyaudio.paInt16, channels=out_ch, rate=out_rate, output=True)
                        except Exception:
                            dev = pa.get_default_output_device_info()
                            out_rate = int(dev["defaultSampleRate"])
                            out_ch = max(1, min(2, int(dev["maxOutputChannels"])))
                            stream = pa.open(format=pyaudio.paInt16, channels=out_ch, rate=out_rate, output=True)
                    cur_fmt = (rate, ch, out_rate, out_ch)
                    log.info("音频播放已就绪: 输入 %dHz/%dch -> 输出 %dHz/%dch", rate, ch, out_rate, out_ch)
                _, _, out_rate, out_ch = cur_fmt
                if out_rate != rate or out_ch != ch:
                    pcm = self._resample(pcm, rate, ch, out_rate, out_ch)
                try:
                    stream.write(pcm)
                except Exception as e:
                    log.warning("音频播放写入失败: %s", e)
                    cur_fmt = None
        except Exception as e:
            log.warning("音频播放器异常: %s", e)
        finally:
            if stream is not None:
                with _pa_lock:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
