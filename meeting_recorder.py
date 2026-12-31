# -*- coding: utf-8 -*-
"""会议自动录制（MeetingRecorder）正式版 v1.1

用途：本机参加他人会议时的个人复盘存档（已获会议方明确同意）。
      不做任何“正在录制”提示框/悬浮窗，不注入腾讯会议，不改其进程与设置。

采集：
  视频 FFmpeg ddagrab（DXGI Desktop Duplication，非黑屏）
  音频 WASAPI 共享模式双路：eRender+LOOPBACK（系统混音） / eCapture（麦克风）
合成：
  ffmpeg amix 混音，视频流直拷，音频 AAC 192k
输出：
  默认 %USERPROFILE%\Videos\屏幕录制\屏幕录制 YYYY-MM-DD HHMMSS <TAG>.mp4
缓存/日志/临时：
  默认 %LOCALAPPDATA%\MeetingRecorder\（recorder.log、tmp\）
  可用环境变量 MEETING_RECORDER_OUT_DIR / MEETING_RECORDER_CACHE_DIR / MEETING_RECORDER_TAG 覆盖

用法（Python 3.10+，依赖 imageio-ffmpeg 与 psutil）：
  pythonw.exe meeting_recorder.py              守护（默认：腾讯会议存在可见窗口即录[含最小化]，
                                               窗口关闭/托盘退出后自动封装；仅后台常驻进程不触发）
  python.exe   meeting_recorder.py --selftest  自检（1 秒抓屏 + 5 秒双路音频）
  python.exe   meeting_recorder.py --stop      优雅停止并完成封装
  python.exe   meeting_recorder.py --manual    跳过进程检测，立即录制
  python.exe   meeting_recorder.py --strict    仅在存在可见会中窗口时录制
"""
import argparse
import ctypes as C
import datetime as dt
import os
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes as W
from pathlib import Path

APP_TITLE = "会议自动录制"


def _load_env_file():
    """Optional UTF-8 key=value file next to the script/exe; real env vars take precedence."""
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    cfg = base / "meeting_recorder.env"
    if not cfg.exists():
        return
    for line in cfg.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_env_file()


def _cfg_path(env_name, default):
    raw = os.environ.get(env_name)
    return Path(raw if raw else default).expanduser()


OUT_DIR = _cfg_path("MEETING_RECORDER_OUT_DIR", "~/Videos/屏幕录制")
CACHE_ROOT = _cfg_path("MEETING_RECORDER_CACHE_DIR", "~/AppData/Local/MeetingRecorder")
STATE_DIR = CACHE_ROOT
TMP_DIR = CACHE_ROOT / "tmp"
LOG_PATH = CACHE_ROOT / "recorder.log"
STOP_FLAG = CACHE_ROOT / "stop.flag"
TAG = os.environ.get("MEETING_RECORDER_TAG", "飞书")
FPS = 30
PROCESS_NAMES = {"wemeetapp.exe", "wemeet.exe"}
TITLE_EXCLUDE = {"腾讯会议", ""}

CLSCTX_ALL = 0x17
E_RENDER, E_CAPTURE, E_CONSOLE = 0, 1, 0
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Local\\MeetingRecorder_Daemon_SingleInstance"

_mutex_handle = None


def log(msg):
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    # pythonw.exe 无控制台，sys.stdout 为 None，必须容错
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def ensure_dirs():
    for d in (STATE_DIR, TMP_DIR, OUT_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _kernel32():
    # use_last_error=True 才能用 get_last_error() 取到“本次调用”的错误码，
    # 直接用 windll + GetLastError() 会读到进程陈旧值，导致单实例误判。
    k32 = C.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = C.c_void_p
    k32.CreateMutexW.argtypes = [C.c_void_p, C.c_bool, C.c_wchar_p]
    k32.CloseHandle.restype = C.c_bool
    k32.CloseHandle.argtypes = [C.c_void_p]
    return k32


def acquire_daemon_mutex():
    """单实例互斥体：重复双击不会产生第二个守护进程。"""
    global _mutex_handle
    k32 = _kernel32()
    C.set_last_error(0)
    handle = k32.CreateMutexW(None, False, MUTEX_NAME)
    err = C.get_last_error()
    if not handle:
        return True, "CreateMutexW 失败，跳过单实例检查"
    if err == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return False, "已有守护进程在运行"
    _mutex_handle = handle
    return True, "单实例互斥体已获取"


def daemon_is_running():
    k32 = _kernel32()
    C.set_last_error(0)
    handle = k32.CreateMutexW(None, False, MUTEX_NAME)
    err = C.get_last_error()
    if not handle:
        return False
    k32.CloseHandle(handle)
    return err == ERROR_ALREADY_EXISTS


class GUID(C.Structure):
    _fields_ = [("Data1", C.c_uint32), ("Data2", C.c_uint16),
                ("Data3", C.c_uint16), ("Data4", C.c_ubyte * 8)]

    @classmethod
    def from_str(cls, s):
        a, b, c, d, e = s.strip("{}").split("-")
        g = cls()
        g.Data1, g.Data2, g.Data3 = int(a, 16), int(b, 16), int(c, 16)
        raw = bytes.fromhex(d + e)
        for i in range(8):
            g.Data4[i] = raw[i]
        return g


class WAVEFORMATEX(C.Structure):
    _fields_ = [("wFormatTag", W.WORD), ("nChannels", W.WORD),
                ("nSamplesPerSec", W.DWORD), ("nAvgBytesPerSec", W.DWORD),
                ("nBlockAlign", W.WORD), ("wBitsPerSample", W.WORD),
                ("cbSize", W.WORD)]


class ComPtr:
    def __init__(self, ptr):
        if not ptr:
            raise OSError("COM pointer is null")
        self.ptr = ptr
        self._vtbl = C.cast(ptr, C.POINTER(C.POINTER(C.c_void_p))).contents
        self._cache = {}

    def call(self, idx, restype, argtypes, *args):
        key = (idx, restype, tuple(argtypes))
        fn = self._cache.get(key)
        if fn is None:
            fn = C.WINFUNCTYPE(restype, C.c_void_p, *argtypes)(self._vtbl[idx])
            self._cache[key] = fn
        return fn(self.ptr, *args)

    def release(self):
        if self.ptr:
            try:
                self.call(2, C.c_ulong, [])()
            except Exception:
                pass
            self.ptr = None


def check_hr(hr, what):
    if hr < 0:
        raise OSError(f"{what} failed: HRESULT=0x{hr & 0xFFFFFFFF:08X}")


class WavWriter:
    def __init__(self, path, channels, rate, bits):
        self.channels, self.rate, self.bits = channels, rate, bits
        self.block = channels * (bits // 8)
        self.fmt_tag = 3 if bits == 32 else 1  # 32bit 为 IEEE float，标签必须是 3
        self.size = 0
        self.f = open(path, "wb")
        self.f.write(b"\x00" * 44)

    def write(self, data):
        self.f.write(data)
        self.size += len(data)

    def close(self):
        header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36 + self.size, b"WAVE", b"fmt ", 16,
            self.fmt_tag, self.channels, self.rate,
            self.rate * self.block, self.block, self.bits,
            b"data", self.size,
        )
        self.f.seek(0)
        self.f.write(header)
        self.f.close()


class WasapiCapture(threading.Thread):
    """WASAPI 共享模式抓单路音频（loopback=系统混音 / 否则=麦克风）。"""

    def __init__(self, loopback, wav_path, stop_evt):
        super().__init__(daemon=True, name="loopback" if loopback else "microphone")
        self.loopback = loopback
        self.wav_path = wav_path
        self.stop_evt = stop_evt
        self.error = None
        self.frames_written = 0
        self.peak = 0.0

    def run(self):
        ole32 = C.windll.ole32
        ole32.CoInitializeEx(None, 0)
        enum = cap = client = dev = None
        try:
            ptr = C.c_void_p()
            check_hr(ole32.CoCreateInstance(
                C.byref(GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")),
                None, CLSCTX_ALL,
                C.byref(GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")),
                C.byref(ptr)), "CoCreateInstance(MMDeviceEnumerator)")
            enum = ComPtr(ptr)

            dev_ptr = C.c_void_p()
            check_hr(enum.call(4, C.c_long,
                               [C.c_int, C.c_int, C.POINTER(C.c_void_p)],
                               E_RENDER if self.loopback else E_CAPTURE, E_CONSOLE,
                               C.byref(dev_ptr)), "GetDefaultAudioEndpoint")
            dev = ComPtr(dev_ptr)

            client_ptr = C.c_void_p()
            check_hr(dev.call(3, C.c_long,
                              [C.POINTER(GUID), C.c_uint32,
                               C.c_void_p, C.POINTER(C.c_void_p)],
                              C.byref(GUID.from_str("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")),
                              CLSCTX_ALL, None, C.byref(client_ptr)), "Activate(IAudioClient)")
            client = ComPtr(client_ptr)

            fmt_ptr = C.c_void_p()
            check_hr(client.call(8, C.c_long,
                                 [C.POINTER(C.c_void_p)],
                                 C.byref(fmt_ptr)), "GetMixFormat")
            fmt = C.cast(fmt_ptr, C.POINTER(WAVEFORMATEX)).contents
            channels, rate, bits = fmt.nChannels, fmt.nSamplesPerSec, fmt.wBitsPerSample
            if channels <= 0 or rate <= 0 or bits not in (16, 32):
                raise OSError(f"Unsupported audio format: {channels}ch {rate}Hz {bits}bit")

            flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self.loopback else 0
            check_hr(client.call(3, C.c_long,
                                 [C.c_int, C.c_uint32, C.c_int64,
                                  C.c_int64, C.c_void_p, C.POINTER(GUID)],
                                 AUDCLNT_SHAREMODE_SHARED, flags, 10_000_000, 0,
                                 fmt_ptr, None), "IAudioClient.Initialize")

            cap_ptr = C.c_void_p()
            check_hr(client.call(14, C.c_long,
                                 [C.POINTER(GUID), C.POINTER(C.c_void_p)],
                                 C.byref(GUID.from_str("C8ADBD64-E71E-48A0-A4DE-185C395CD317")),
                                 C.byref(cap_ptr)), "GetService(IAudioCaptureClient)")
            cap = ComPtr(cap_ptr)
            check_hr(client.call(10, C.c_long, []), "IAudioClient.Start")

            writer = WavWriter(self.wav_path, channels, rate, bits)
            block = channels * (bits // 8)
            log(f"Audio started [{'loopback' if self.loopback else 'mic'}]: "
                f"{channels}ch {rate}Hz {bits}bit")
            try:
                while not self.stop_evt.is_set():
                    packet = C.c_uint32()
                    hr = cap.call(5, C.c_long,
                                  [C.POINTER(C.c_uint32)], C.byref(packet))
                    if hr < 0:
                        check_hr(hr, "GetNextPacketSize")
                    if packet.value == 0:
                        time.sleep(0.01)
                        continue
                    buf = C.c_void_p()
                    frames = C.c_uint32()
                    bflags = C.c_uint32()
                    ts = C.c_int64()
                    pos = C.c_uint32()
                    check_hr(cap.call(3, C.c_long,
                                      [C.POINTER(C.c_void_p), C.POINTER(C.c_uint32),
                                       C.POINTER(C.c_uint32), C.POINTER(C.c_int64),
                                       C.POINTER(C.c_uint32)],
                                      C.byref(buf), C.byref(frames), C.byref(bflags),
                                      C.byref(ts), C.byref(pos)), "GetBuffer")
                    n = frames.value
                    if n > 0:
                        if bflags.value & AUDCLNT_BUFFERFLAGS_SILENT:
                            data = b"\x00" * (n * block)
                        else:
                            data = C.string_at(buf.value, n * block)
                            if bits == 32:
                                vals = C.cast(buf.value, C.POINTER(C.c_float))
                                for i in range(min(n * channels, 48000)):
                                    a = abs(vals[i])
                                    if a > self.peak:
                                        self.peak = a
                        writer.write(data)
                        self.frames_written += n
                    check_hr(cap.call(4, C.c_long,
                                      [C.c_uint32], n), "ReleaseBuffer")
            finally:
                writer.close()
                client.call(11, C.c_long, [])
        except Exception as e:
            self.error = str(e)
            log(f"Audio ERROR [{'loopback' if self.loopback else 'mic'}]: {e}")
        finally:
            for obj in (cap, client, dev, enum):
                if obj is not None:
                    obj.release()
            ole32.CoUninitialize()


def get_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as e:
        raise RuntimeError("缺少 imageio-ffmpeg，请先运行: python -m pip install imageio-ffmpeg") from e


def ffmpeg_supports_ddagrab(ffmpeg):
    out = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         creationflags=subprocess.CREATE_NO_WINDOW)
    return "ddagrab" in out.stdout


def meeting_pids():
    import psutil
    out = set()
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() in PROCESS_NAMES:
                out.add(p.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return out


def visible_titles(pids):
    user32 = C.windll.user32
    user32.IsWindowVisible.argtypes = [W.HWND]
    user32.IsWindowVisible.restype = C.c_bool
    user32.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user32.GetWindowTextLengthW.argtypes = [W.HWND]
    user32.GetWindowTextW.argtypes = [W.HWND, C.c_wchar_p, C.c_int]
    results = []
    WNDENUMPROC = C.WINFUNCTYPE(C.c_bool, W.HWND, W.LPARAM)

    def cb(hwnd, _):
        pid = W.DWORD()
        user32.GetWindowThreadProcessId(hwnd, C.byref(pid))
        # 只要求 IsWindowVisible；最小化窗口仍为可见窗口（IsIconic 为真），
        # 不排除最小化，避免开会时最小化被误判为“会议结束”。
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = C.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                results.append(buf.value)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return results


def in_meeting(strict=False):
    """默认触发：腾讯会议进程存在 **且** 存在可见窗口（含最小化）。

    仅凭进程存在会把“托盘退出后仍常驻的 wemeetapp.exe”误判为开会中，
    因此必须同时要求有可见窗口。
    """
    pids = meeting_pids()
    if not pids:
        return False, "no wemeet process"
    titles = visible_titles(pids)
    if not strict:
        if not titles:
            return False, f"pids={sorted(pids)} 无可见窗口（后台常驻/已退到托盘）"
        return True, f"pids={sorted(pids)} titles={titles}"
    for t in titles:
        if t.strip() not in TITLE_EXCLUDE:
            return True, f"strict window: {t}"
    return False, f"only background/lobby window: {titles}"


class Recording:
    def __init__(self, ffmpeg):
        self.ffmpeg = ffmpeg
        self.stamp = dt.datetime.now().strftime("%Y-%m-%d %H%M%S")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        self.video = TMP_DIR / f"v_{self.stamp}.mp4"
        self.sys_wav = TMP_DIR / f"sys_{self.stamp}.wav"
        self.mic_wav = TMP_DIR / f"mic_{self.stamp}.wav"
        self.final = OUT_DIR / f"屏幕录制 {self.stamp} {TAG}.mp4"
        self.stop_evt = threading.Event()
        self.threads = []
        self.proc = None
        self.video_ok = False

    def video_cmd(self, target):
        # ddagrab 输出 d3d11 硬件帧：必须带 -init_hw_device/-filter_hw_device 与 hwdownload
        return [self.ffmpeg, "-y", "-loglevel", "error",
                "-init_hw_device", "d3d11va=hw", "-filter_hw_device", "hw",
                "-f", "lavfi", "-i", f"ddagrab=framerate={FPS}:draw_mouse=1",
                "-vf", "hwdownload,format=bgra",
                "-c:v", "libx264", "-preset", "veryfast", "-threads", "4",
                "-crf", "23", "-pix_fmt", "yuv420p", str(target)]

    def start(self):
        self.proc = subprocess.Popen(self.video_cmd(self.video),
                                     stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(1.2)
        if self.proc.poll() is not None:
            err = self.proc.stderr.read().decode("utf-8", errors="replace").strip()
            log(f"警告：ddagrab 视频采集启动失败，只录制音频 | {err[-500:]}")
        else:
            self.video_ok = True
        for loopback, path in ((True, self.sys_wav), (False, self.mic_wav)):
            t = WasapiCapture(loopback, path, self.stop_evt)
            t.start()
            self.threads.append(t)
        log(f"开始录制 -> {self.final.name}")

    def _cleanup_tmp(self):
        for p in (self.video, self.sys_wav, self.mic_wav):
            try:
                p.unlink()
            except OSError:
                pass

    def stop(self):
        self.stop_evt.set()
        for t in self.threads:
            t.join(timeout=5)
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(b"q\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=8)
            except Exception:
                self.proc.terminate()
                self.proc.wait(timeout=5)
        if self.proc and self.proc.stderr:
            try:
                self.proc.stderr.close()
            except Exception:
                pass
        if not self.video.exists() or self.video.stat().st_size < 4096:
            log("警告：视频文件为空，ddagrab 未抓到画面；已清理本次临时文件")
            self._cleanup_tmp()
            return
        cmd = [self.ffmpeg, "-y", "-loglevel", "error",
               "-i", str(self.video), "-i", str(self.sys_wav), "-i", str(self.mic_wav),
               "-filter_complex",
               "[1:a]volume=1.0[a1];[2:a]volume=1.0[a2];[a1][a2]amix=inputs=2:duration=longest:normalize=0[a]",
               "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
               "-shortest", str(self.final)]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            log(f"合成失败: {r.stderr.strip()[:600]}")
            return
        log(f"已保存: {self.final} ({self.final.stat().st_size / 1048576:.1f} MB)")
        self._cleanup_tmp()


def selftest(ffmpeg):
    log("=== 自检开始 ===")
    log(f"ffmpeg: {ffmpeg}")
    log(f"ddagrab 可用: {ffmpeg_supports_ddagrab(ffmpeg)}")
    ok = True
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    vprobe = TMP_DIR / "selftest_video.mp4"
    cmd = [ffmpeg, "-y", "-loglevel", "error",
           "-init_hw_device", "d3d11va=hw", "-filter_hw_device", "hw",
           "-f", "lavfi", "-i", "ddagrab=framerate=30:draw_mouse=1",
           "-vf", "hwdownload,format=bgra",
           "-c:v", "libx264", "-preset", "veryfast", "-threads", "4",
           "-crf", "23", "-pix_fmt", "yuv420p", "-t", "1", str(vprobe)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    size = vprobe.stat().st_size if vprobe.exists() else 0
    log(f"[video] {'OK' if r.returncode == 0 and size > 4096 else 'FAIL'}, size={size} bytes"
        + (f" | {r.stderr.strip()[-300:]}" if r.returncode != 0 else ""))
    if r.returncode != 0 or size <= 4096:
        ok = False
    try:
        vprobe.unlink()
    except OSError:
        pass
    stop = threading.Event()
    captures = []
    for loopback, name in ((True, "system_loopback"), (False, "microphone")):
        p = TMP_DIR / f"selftest_{name}.wav"
        t = WasapiCapture(loopback, p, stop)
        t.start()
        captures.append((t, p))
    time.sleep(5)
    stop.set()
    for t, p in captures:
        t.join(timeout=5)
        if t.error:
            log(f"[{t.name}] 失败: {t.error}")
            ok = False
        else:
            log(f"[{t.name}] OK, frames={t.frames_written}, peak={t.peak:.4f}")
            if t.frames_written == 0:
                ok = False
        try:
            p.unlink()
        except OSError:
            pass
    log("=== 自检结束：" + ("通过，可以正式运行" if ok else "有失败项，看上方日志") + " ===")
    return ok


def request_stop():
    running = daemon_is_running()
    STOP_FLAG.write_bytes(b"")
    log("已发送停止指令" + ("（守护进程在线，稍候自动完成封装）" if running else "（当前无守护进程，标记将在下次启动时清除）"))
    if not running:
        return True
    for _ in range(60):
        time.sleep(0.5)
        if not daemon_is_running():
            log("守护进程已退出")
            return True
    log("警告：等待守护进程退出超时（仍可能在封装大文件）")
    return False


def main():
    ap = argparse.ArgumentParser(prog="meeting_recorder.py", description=APP_TITLE)
    ap.add_argument("--selftest", action="store_true", help="自检抓屏与双路音频采集")
    ap.add_argument("--manual", action="store_true", help="跳过会议检测，立即开始录制")
    ap.add_argument("--strict", action="store_true", help="仅在存在可见会中窗口时录制")
    ap.add_argument("--stop", action="store_true", help="请求后台守护优雅停止并封装")
    args = ap.parse_args()

    ensure_dirs()

    if args.stop:
        request_stop()
        return

    ffmpeg = get_ffmpeg()

    if args.selftest:
        ok = selftest(ffmpeg)
        sys.exit(0 if ok else 1)

    alive, info = acquire_daemon_mutex()
    if not alive:
        log(f"忽略本次启动：{info}（双击多开已被单实例保护拦截）")
        return

    # 上一轮遗留的停止标记不应影响本次启动
    try:
        if STOP_FLAG.exists():
            STOP_FLAG.unlink()
    except OSError:
        pass

    mode = "manual" if args.manual else ("strict window" if args.strict else "visible window")
    log(f"后台守护已启动 [{APP_TITLE}] 触发模式: {mode}；停止: python meeting_recorder.py --stop")
    rec = None
    hit_off = 0
    was_active = False
    try:
        while True:
            if STOP_FLAG.exists():
                try:
                    STOP_FLAG.unlink()
                except OSError:
                    pass
                log("收到停止指令")
                break
            active, info = (True, "manual") if args.manual else in_meeting(args.strict)
            if active != was_active:
                log(("检测到腾讯会议可见窗口 -> 开始录制"
                     if active else "会议窗口已关闭/托盘退出 -> 准备封装") + f" | {info}")
                was_active = active
            if active:
                hit_off = 0
                if rec is None:
                    try:
                        rec = Recording(ffmpeg)
                        rec.start()
                    except Exception as e:
                        log(f"启动录制失败: {e}")
                        rec = None
            else:
                hit_off += 1
                if rec is not None and hit_off >= 2:
                    rec.stop()
                    rec = None
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        if rec is not None:
            rec.stop()
        log("守护进程已退出")


if __name__ == "__main__":
    main()
