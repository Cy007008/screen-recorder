#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MP4 录屏软件 (Screen Recorder)
================================
功能：
  - 录制整个屏幕 / 主显示器 / 自定义区域（拖拽框选）
  - 帧率、画质、缩放比例可调节
  - 倒计时后自动开始，录制中弹出悬浮“录制指示器”
  - 全局快捷键 F9 开始/停止（需要管理员权限，失败不影响按钮操作）
  - 编码为 H.264 MP4（使用内置 FFmpeg，兼容性好）

依赖（本机已安装）：
  mss, numpy, opencv-python(cv2), imageio-ffmpeg, tkinter, keyboard
运行：
  python screen_recorder.py
"""

import os
import sys
import json
import time
import queue
import shutil
import threading
import subprocess
import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import warnings
import numpy as np
import mss

# ---------------------------------------------------------------------------
# 定位内置 FFmpeg（优先使用 imageio-ffmpeg 自带的可执行文件，保证 H.264 可用）
# ---------------------------------------------------------------------------
FFMPEG = "ffmpeg"
# 优先用 imageio-ffmpeg 自带的可执行文件（保证 H.264 可用）
try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = "ffmpeg"

# 可选依赖
HAS_CV2 = True
try:
    import cv2
except Exception:
    HAS_CV2 = False

try:
    import keyboard
except Exception:
    keyboard = None

# ---------------------------------------------------------------------------
# 常量与默认配置
# ---------------------------------------------------------------------------
# 支持 PyInstaller 打包：
#   - sys._MEIPASS：PyInstaller 解包目录（内置 ffmpeg / vendor 随包时在此）
#   - sys.executable：exe 所在目录（运行期输出 outputs、config.json 放这里）
#   - 否则回退到脚本所在目录（源码运行）
if getattr(sys, "frozen", False):
    _bundle_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE_DIR = _bundle_dir
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR
OUTPUTS_DIR = os.path.join(APP_DIR, "outputs")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

# 若随包带了 ffmpeg 二进制（--add-data 到 binaries/），优先用它
_ffmpeg_bundled = os.path.join(BUNDLE_DIR, "binaries")
if os.path.isdir(_ffmpeg_bundled):
    for _f in os.listdir(_ffmpeg_bundled):
        if _f.lower().startswith("ffmpeg") and _f.lower().endswith(".exe"):
            FFMPEG = os.path.join(_ffmpeg_bundled, _f)
            break

# 画质选项（CRF：数值越小画质越高、文件越大）
QUALITY_MAP = {
    "低 (文件小)": 30,
    "中 (推荐)": 23,
    "高 (文件大)": 18,
}
FRAMERATE_CHOICES = [10, 15, 24, 30, 60]
SCALE_CHOICES = ["100% (原始)", "75%", "50%", "33%"]
SCALE_PCT = [100, 75, 50, 33]

DEFAULT_CONFIG = {
    "output_dir": OUTPUTS_DIR,
    "framerate": 30,
    "quality": "中 (推荐)",
    "scale": "100% (原始)",
    "countdown": 3,
    "region_mode": "primary",      # primary | full | custom
    "custom_bbox": None,           # (left, top, width, height)
    "hotkey": "f9",
    "record_audio": True,          # 是否录制声音
    "audio_source": "system",      # system=系统声 | mic=麦克风 | both=两者混音
    "mic_device": None,            # 麦克风设备（None=默认）
    "system_device": None,        # 系统回环设备（None=自动）
}


# ---------------------------------------------------------------------------
# 音频库加载（WASAPI 回环）。优先本机已装，其次本地 vendor/ 目录。
# 加载失败不致命：录制时自动降级为纯视频。
# ---------------------------------------------------------------------------
AUDIO_LIB = None
AUDIO_IMPORT_ERR = ""


def _load_audio_lib():
    global AUDIO_LIB, AUDIO_IMPORT_ERR
    if AUDIO_LIB:
        return AUDIO_LIB
    # 1) 直接 import（可能已装到系统 / 用户环境）
    try:
        import pyaudiowpatch as _pa
        AUDIO_LIB = _pa
        return AUDIO_LIB
    except Exception:
        pass
    # 2) 本地 vendor/ 目录（由 start.bat 安装；随仓库克隆后首次运行可自动获得）
    #    打包时也可能在解包目录 BUNDLE_DIR/vendor 里
    for _vendor_base in (BUNDLE_DIR, APP_DIR):
        try:
            vendor = os.path.join(_vendor_base, "vendor")
            if os.path.isdir(vendor) and vendor not in sys.path:
                sys.path.insert(0, vendor)
            import pyaudiowpatch as _pa
            AUDIO_LIB = _pa
            return AUDIO_LIB
        except Exception:
            continue
    try:
        vendor = os.path.join(APP_DIR, "vendor")
        if os.path.isdir(vendor) and vendor not in sys.path:
            sys.path.insert(0, vendor)
        import pyaudiowpatch as _pa
        AUDIO_LIB = _pa
        return AUDIO_LIB
    except Exception as e:
        AUDIO_IMPORT_ERR = f"{type(e).__name__}: {e}"
        return None


_load_audio_lib()


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        cfg.update(data)
    except Exception:
        pass
    cfg.setdefault("output_dir", OUTPUTS_DIR)
    os.makedirs(cfg["output_dir"], exist_ok=True)
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("保存配置失败:", e)


# ---------------------------------------------------------------------------
# 录屏引擎（在独立线程中运行）
# ---------------------------------------------------------------------------
class Recorder(threading.Thread):
    """
    抓取屏幕帧 -> rawvideo 管道；同时（可选）WASAPI 回环采集系统声音 -> 原始 PCM 管道。
    两路（或单路）合入同一个 ffmpeg 进程，编码为带音轨的 H.264 MP4。
    若音频设备不可读 / 加载失败，自动降级为纯视频（-an），不卡死。
    状态通过 status_queue 回传给 GUI（GUI 用 after() 轮询）。
    """

    # 音频源
    SRC_SYSTEM = "system"      # 系统声音（WASAPI 回环）
    SRC_MIC = "mic"           # 麦克风（默认输入设备）
    SRC_BOTH = "both"         # 两者混音

    # 音频采样参数（默认 44.1kHz 立体声 16-bit；运行时会按所选设备原生采样率对齐）
    AUDIO_RATE = 44100
    AUDIO_CHANNELS = 2

    def __init__(self, bbox, fps, crf, scale_pct, output_path, status_queue,
                 record_audio=True, audio_source="system",
                 mic_device=None, system_device=None):
        super().__init__(daemon=True)
        self.bbox = bbox                       # (left, top, width, height)
        self.fps = int(fps)
        self.crf = int(crf)
        self.scale_pct = int(scale_pct)        # 缩放百分比
        self.output_path = output_path
        self.status_queue = status_queue
        self.record_audio = bool(record_audio)
        self.audio_source = audio_source
        self.mic_device = mic_device          # 麦克风设备索引或名称（None=默认）
        self.system_device = system_device    # 系统回环设备索引或名称（None=自动）

        self.stop_flag = threading.Event()
        self.proc = None
        self.start_wall = None
        self.stop_wall = None
        # 音频相关
        self._audio_streams = []              # 打开的输入流列表
        self._audio_pa = None                # 持有 PyAudio 实例（stream 依赖它，须全程存活）
        self._audio_ok = False
        self._audio_rate = self.AUDIO_RATE
        self._audio_channels = self.AUDIO_CHANNELS
        # 读线程（每个源一个）+ 有界队列（watchdog，读不出就补静音，绝不卡死）
        self._audio_q = queue.Queue(maxsize=16)
        self._audio_readers = []
        self._audio_reader_stop = threading.Event()
        self._pending_block = None       # (data_bytes, src_channels, offset) 未用完的块
        # 实时电平（供 GUI 指示器显示）
        self._level = 0.0                    # 0.0 ~ 1.0（最近一块的峰值归一化）
        self._level_lock = threading.Lock()

    # ---------------- 帧尺寸 ----------------
    def _target_size(self):
        l, t, w, h = self.bbox
        w, h = int(w), int(h)
        if self.scale_pct != 100:
            w = max(2, int(round(w * self.scale_pct / 100.0)))
            h = max(2, int(round(h * self.scale_pct / 100.0)))
        # H.264 + yuv420p 要求宽高为偶数
        if w % 2:
            w += 1
        if h % 2:
            h += 1
        return w, h

    def _push(self, kind, **kw):
        msg = dict(kind=kind)
        msg.update(kw)
        self.status_queue.put(msg)

    def run(self):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                self._run_inner()
        except Exception as e:
            self._push("error", message=f"录制出错: {e}")

    def _run_inner(self):
        l, t, w, h = self.bbox
        bbox = {"left": int(l), "top": int(t), "width": int(w), "height": int(h)}
        tw, th = self._target_size()

        # ---- 准备音频（多源：系统声 / 麦克风 / 两者混音）----
        # 每个源一条读线程 + 有界队列（watchdog，读不出就补静音，绝不卡死）；
        # 各源 PCM 在写盘前混合到同一声道布局，落临时文件，最后与画面管道
        # 在同一 ffmpeg 进程混流编码（单次编码，音画同步）。
        audio_pcm_path = None
        audio_pcm_file = None
        opened = []
        if self.record_audio:
            opened = self._open_audio_inputs()
            if opened:
                # 输出统一为立体声；_open_specs 已含各源声道数，供读线程归一化
                self._audio_channels = self.AUDIO_CHANNELS
                audio_pcm_path = self.output_path + ".pcm"
                audio_pcm_file = open(audio_pcm_path, "wb")
                self._audio_streams = [s for (_, s, _) in opened]
                self._push("audio_started",
                           source=self.audio_source,
                           device=", ".join(self._audio_device_name(d) for (d, _, _) in opened))
            else:
                self._push("audio_unavailable",
                           message="所选音频源不可用，本次录制为纯视频")

        effective_audio = bool(opened)
        self._audio_ok = effective_audio

        with mss.mss() as sct:
            sct.grab(bbox)  # 试抓一帧，确认区域有效
            self._push("started", width=tw, height=th, fps=self.fps,
                       audio=effective_audio)

            # ---- 第一阶段：实时把画面写进"无声"临时 MP4；音频单独落完整 PCM 文件 ----
            # （ffmpeg 对普通文件输入会一次读到底，"边写边读"拿不到后写入的数据，
            #   所以音频必须先录成完整文件，录完后再合并，这样音轨才真正有内容）
            video_tmp = self.output_path + ".video.mp4"
            cmd = [
                FFMPEG, "-y",
                # 输入 0：屏幕画面（rawvideo，实时管道）
                "-f", "rawvideo",
                "-pixel_format", "rgb24",
                "-s", f"{tw}x{th}",
                "-framerate", str(self.fps),
                "-i", "pipe:0",
                "-c:v", "libx264", "-preset", "medium",
                "-crf", str(self.crf), "-pix_fmt", "yuv420p",
                "-x264-params", "aq-mode=2",   # 对屏幕/文字内容更友好
                "-an", video_tmp,
            ]
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            frame_interval = 1.0 / self.fps
            loop_start = time.perf_counter()
            last_push = 0.0
            self.start_wall = time.time()
            frames_written = 0

            # 启动各源读线程
            if effective_audio:
                self._start_audio_readers()

            while not self.stop_flag.is_set():
                # 1) 抓屏帧
                shot = sct.grab(bbox)
                rgb = np.frombuffer(shot.rgb, np.uint8).reshape(shot.height, shot.width, 3)
                if (rgb.shape[1], rgb.shape[0]) != (tw, th):
                    rgb = self._resize(rgb, tw, th)
                frame_bytes = rgb.tobytes()

                # 2) 按墙钟补齐帧数（抓帧跟不上目标帧率时重复当前帧，保持实时时长）
                elapsed_s = time.perf_counter() - loop_start
                target_frames = int(elapsed_s * self.fps)
                frames_to_write = target_frames - frames_written
                if frames_to_write < 1:
                    frames_to_write = 1
                for _ in range(frames_to_write):
                    try:
                        self.proc.stdin.write(frame_bytes)
                        frames_written += 1
                    except (BrokenPipeError, OSError):
                        break

                # 3) 采集同时长音频 -> 追加到完整 PCM 文件（与视频等长，保持同步）
                if effective_audio:
                    self._write_audio_chunk(frames_to_write * frame_interval, audio_pcm_file)

                # 4) 每秒回传进度（附当前电平，供悬浮指示器显示）
                if elapsed_s - last_push >= 1.0:
                    last_push = elapsed_s
                    self._push("progress", seconds=int(elapsed_s),
                               audio=effective_audio, level=self.get_level())

                # 5) 轻节流，避免空转吃满 CPU
                time.sleep(0.001)

            self.stop_wall = time.time()

        # ---- 收尾：停音频、关视频管道，等第一阶段 ffmpeg 写完无声 MP4 ----
        if effective_audio:
            self._close_audio_stream()
            try:
                audio_pcm_file.close()
            except Exception:
                pass
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            self.proc.wait()
            self.proc = None

        # ---- 第二阶段：合并音画 / 无音频则直接把无声视频作为结果 ----
        if effective_audio:
            self._mux_audio(video_tmp, audio_pcm_path)
        else:
            # 纯视频：把第一阶段的无声 MP4 直接作为最终产物
            if os.path.exists(video_tmp):
                try:
                    os.replace(video_tmp, self.output_path)
                except Exception:
                    shutil.move(video_tmp, self.output_path)

        # 删除临时文件
        for tmp in (video_tmp, audio_pcm_path):
            try:
                if tmp and os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

        dur = (self.stop_wall or time.time()) - (self.start_wall or 0)
        size = os.path.getsize(self.output_path) if os.path.exists(self.output_path) else 0
        self._push("done", path=self.output_path, seconds=int(dur),
                   size=size, audio=effective_audio)

    def _mux_audio(self, video_tmp, pcm_path):
        """把无声视频与完整 PCM 合并成最终 MP4。
        视频用 -c:v copy（不重编码、零损耗、极快），音频编 AAC。
        用 -shortest 让音画严格对齐（此时两者时长本应一致）。"""
        cmd = [
            FFMPEG, "-y",
            "-i", video_tmp,
            "-f", "s16le", "-ar", str(self._audio_rate),
            "-ac", str(self.AUDIO_CHANNELS), "-i", pcm_path,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            "-shortest",
            self.output_path,
        ]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 合并失败（如 ffmpeg 异常）则回退：直接用无声视频当结果，保证有产物
        if r.returncode != 0 or not os.path.exists(self.output_path):
            try:
                if os.path.exists(video_tmp):
                    shutil.move(video_tmp, self.output_path)
            except Exception:
                pass

    # ---------------- 音频设备发现 ----------------
    def _resolve_mic_device(self, pa_inst):
        """选麦克风：优先用户指定/默认输入，取不到就扫所有输入设备。
        不再做"预读自检"（反复开关同一 WASAPI 设备会崩原生层），
        直接选设备，读不到时由读线程补静音兜底。"""
        candidates = []
        if self.mic_device is not None:
            candidates.append(self.mic_device)
        try:
            candidates.append(pa_inst.get_default_input_device_info()["index"])
        except Exception:
            pass
        try:
            for i in range(pa_inst.get_device_count()):
                info = pa_inst.get_device_info_by_index(i)
                if info.get("maxInputChannels", 0) > 0 and \
                        "[Loopback]" not in info.get("name", ""):
                    candidates.append(i)
        except Exception:
            pass
        for idx in candidates:
            if idx is None:
                continue
            try:
                rate = int(pa_inst.get_device_info_by_index(idx).get(
                    "defaultSampleRate", self.AUDIO_RATE))
            except Exception:
                rate = self.AUDIO_RATE
            return idx, rate
        return None, self.AUDIO_RATE

    def _find_loopback_device(self):
        """找一个真正有输入通道的 WASAPI 回环设备（系统声音）。找不到返回 None。"""
        if not AUDIO_LIB:
            return None
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if "[Loopback]" in info.get("name", "") and \
                            info.get("maxInputChannels", 0) > 0:
                        return i
            finally:
                p.terminate()
        except Exception:
            pass
        return None

    def _resolve_device(self, spec, kind):
        """把用户选择（名称 str / 索引 int / None）解析成设备索引。
        kind: 'system'（回环）或 'mic'（普通输入设备）。"""
        if not AUDIO_LIB:
            return None
        if spec is None:
            if kind == "system":
                return self._find_loopback_device()
            return None
        if isinstance(spec, int):
            return spec
        # 字符串：按名称子串匹配
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    name = info.get("name", "")
                    if spec and spec in name:
                        if kind == "system" and "[Loopback]" in name:
                            return i
                        if kind == "mic" and "[Loopback]" not in name \
                                and info.get("maxInputChannels", 0) > 0:
                            return i
            finally:
                p.terminate()
        except Exception:
            pass
        return None

    def _open_audio_inputs(self):
        """按 self.audio_source 打开音频源。每个设备只 open 一次（不反复开关，
        避免 pyaudiowpatch 原生层对同一设备多次 open/close 崩溃）。
        读不出数据的设备由读线程看门狗兜底（补静音），不影响其它源。
        返回 [(dev_idx, stream, rate), ...]；全失败返回 []（上层降级纯视频）。
        麦克风单声道、系统声双声道。"""
        if not self.record_audio or not AUDIO_LIB:
            return []
        pa = AUDIO_LIB
        pa_inst = pa.PyAudio()
        self._audio_pa = pa_inst
        self._audio_rate = self.AUDIO_RATE
        specs = []                       # [(dev_idx, rate, src_channels)] 尚未 open

        want_system = self.audio_source in (self.SRC_SYSTEM, self.SRC_BOTH)
        want_mic = self.audio_source in (self.SRC_MIC, self.SRC_BOTH)

        if want_system:
            sys_idx = self._resolve_device(self.system_device, "system")
            if sys_idx is not None:
                try:
                    specs.append((sys_idx, int(pa_inst.get_device_info_by_index(sys_idx).get(
                        "defaultSampleRate", self.AUDIO_RATE)), self.AUDIO_CHANNELS))
                except Exception:
                    specs.append((sys_idx, self.AUDIO_RATE, self.AUDIO_CHANNELS))

        if want_mic:
            mic_idx = self._resolve_device(self.mic_device, "mic")
            if mic_idx is None:
                try:
                    mic_idx = pa_inst.get_default_input_device_info()["index"]
                except Exception:
                    mic_idx = None
            if mic_idx is not None:
                specs.append((mic_idx, self.AUDIO_RATE, 1))

        # 逐个 open（每个设备只开一次）
        opened = []
        for (idx, rate, ch) in specs:
            try:
                s = pa_inst.open(format=pa.paInt16, channels=ch, rate=rate, input=True,
                                  input_device_index=idx,
                                  frames_per_buffer=max(64, rate // 50))
                opened.append((idx, s, rate, ch))
            except Exception:
                continue
        self._open_specs = opened
        self._audio_rate = opened[0][2] if opened else self.AUDIO_RATE
        opened_triples = [(i, s, r) for (i, s, r, _c) in opened]

        if not opened_triples:
            try:
                pa_inst.terminate()
            except Exception:
                pass
            self._audio_pa = None
            self._open_specs = []
        return opened_triples


    def _start_audio_readers(self):
        """为每个已打开的源开一个读线程，把 (块字节, 源声道数) 塞进共享有界队列。
        带看门狗：某次 read 超过 500ms 没返回（设备卡死）就判定该源已死并停止，
        避免读线程永久阻塞导致队列恒空。"""
        stop_ev = self._audio_reader_stop
        rate = self._audio_rate
        for (dev_idx, stream, _r, src_ch) in getattr(self, "_open_specs", []):
            def _reader(stream=stream, src_ch=src_ch):
                buf = rate // 10                     # 100ms 一块（读线程节奏与视频对齐）
                last = time.time()
                while not stop_ev.is_set():
                    try:
                        data = stream.read(buf, exception_on_overflow=False)
                    except Exception:
                        break
                    # 看门狗：这一轮耗时过长说明设备卡死，退出该源
                    if time.time() - last > 0.5:
                        break
                    last = time.time()
                    if not data:
                        continue
                    if self._audio_q.full():
                        try:
                            self._audio_q.get_nowait()
                        except queue.Empty:
                            pass
                    self._audio_q.put((data, src_ch))
            t = threading.Thread(target=_reader, daemon=True)
            self._audio_readers.append(t)
            t.start()

    def _normalize_block(self, data, src_channels):
        """一块原始 PCM → AUDIO_CHANNELS 声道 int16 数组。单声道→复制到每声道。"""
        samples = np.frombuffer(data, dtype=np.int16)
        if src_channels >= self.AUDIO_CHANNELS:
            return samples[:self.AUDIO_CHANNELS]
        mono = samples
        return np.repeat(mono, self.AUDIO_CHANNELS, axis=0) if len(mono) else \
            np.zeros(0, dtype=np.int16)

    def _write_audio_chunk(self, seconds, pcm_file):
        """非阻塞写入与 seconds 对应的混音立体声 s16le PCM。
        队列取块 → 归一化声道 → 逐采样相加限幅；不足补静音对齐；同时更新电平。
        未用完的块会保留到下下次调用（_chunk_offset），绝不丢弃真实数据。"""
        rate = self._audio_rate
        channels = self.AUDIO_CHANNELS
        frames = int(seconds * rate)
        if frames <= 0 or pcm_file is None:
            return
        need_bytes = frames * channels * 2
        acc = np.zeros(frames * channels, dtype=np.int32)
        acc_len = 0
        # 先继续用上次没读完的块（避免每次只用 1/3 就丢弃 2/3）
        if self._pending_block is not None:
            pend, pend_ch, off = self._pending_block
            norm = self._normalize_block(pend, pend_ch)
            avail = len(norm) - off
            take = min(avail, frames * channels - acc_len)
            if take > 0:
                acc[acc_len:acc_len + take] += norm[off:off + take]
                acc_len += take
                if off + take >= len(norm):
                    self._pending_block = None
                else:
                    self._pending_block = (pend, pend_ch, off + take)
        try:
            while acc_len < frames * channels:
                data, src_ch = self._audio_q.get_nowait()
                norm = self._normalize_block(data, src_ch)
                take = min(len(norm), frames * channels - acc_len)
                acc[acc_len:acc_len + take] += norm[:take]
                consumed = acc_len + take
                if take < len(norm):
                    # 本次只用了一部分，剩余留到下次（保留偏移，不丢弃）
                    self._pending_block = (data, src_ch, take)
                acc_len = consumed
        except queue.Empty:
            pass
        if acc_len < frames * channels:
            # 补静音对齐
            pass
        np.clip(acc, -32768, 32767, out=acc)
        out = acc.astype(np.int16).tobytes()
        if len(out) < need_bytes:
            out += b"\x00" * (need_bytes - len(out))
        out = out[:need_bytes]
        try:
            pcm_file.write(out)
            pcm_file.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        # 更新电平（用本次真正写进去的有效数据峰值，0.0~1.0）
        with self._level_lock:
            self._level = min(1.0, int(np.max(np.abs(acc[:acc_len]))) / 32768.0) if acc_len else 0.0


    def get_level(self):
        """当前音频电平 0.0~1.0（供 GUI 显示）。"""
        with self._level_lock:
            return self._level

    def _close_audio_stream(self):
        """安全收尾：WASAPI 读可能永久阻塞，不 join 读线程、不 close 流
        （会卡在阻塞中的 read）；置停止标志并断开引用，daemon 线程随进程结束。"""
        try:
            self._audio_reader_stop.set()
        except Exception:
            pass
        self._audio_readers = []
        self._audio_streams = []
        self._audio_pa = None
        self._audio_q = queue.Queue(maxsize=16)

    def _audio_device_name(self, idx):
        if not AUDIO_LIB or idx is None:
            return "默认"
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                return p.get_device_info_by_index(idx).get("name", "audio")
            finally:
                p.terminate()
        except Exception:
            return "audio"

    # 暴露给 GUI 的设备清单
    def list_system_devices(self):
        if not AUDIO_LIB:
            return []
        out = []
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if "[Loopback]" in info.get("name", "") and \
                            info.get("maxInputChannels", 0) > 0:
                        out.append((i, info.get("name", f"#{i}")))
            finally:
                p.terminate()
        except Exception:
            pass
        return out

    def list_mic_devices(self):
        if not AUDIO_LIB:
            return []
        out = []
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if info.get("maxInputChannels", 0) > 0 and \
                            "[Loopback]" not in info.get("name", ""):
                        out.append((i, info.get("name", f"#{i}")))
            finally:
                p.terminate()
        except Exception:
            pass
        return out

    def _resize(self, rgb, tw, th):
        if HAS_CV2:
            return cv2.resize(rgb, (tw, th), interpolation=cv2.INTER_AREA)
        # 回退：用 PIL
        from PIL import Image
        return np.array(Image.fromarray(rgb, "RGB").resize((tw, th), Image.BILINEAR))

    def request_stop(self):
        self.stop_flag.set()


# ---------------------------------------------------------------------------
# 区域选择浮层（全屏半透明 + 橡皮筋框选）
# ---------------------------------------------------------------------------
class RegionSelector(tk.Toplevel):
    def __init__(self, parent, on_select):
        super().__init__(parent)
        self.on_select = on_select
        self.title("选择录制区域")
        self.attributes("-fullscreen", True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.30)
        except Exception:
            self.config(bg="black")
        self.configure(bg="black")

        self.canvas = tk.Canvas(self, bg="black", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)

        self._rect = None
        self._x0 = self._y0 = None
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.bind("<Escape>", lambda e: self._cancel())

        hint = tk.Label(
            self, text="拖拽框选录制区域 · Enter 确认 · Esc 取消",
            bg="white", fg="black", anchor="s", relief="raised",
        )
        hint.place(relx=0.5, rely=0.97, anchor="center")

        # 让选择器保持焦点
        self.focus_force()

    def _press(self, e):
        self._x0, self._y0 = e.x, e.y
        if self._rect:
            self.canvas.delete(self._rect)
        self._rect = self.canvas.create_rectangle(
            e.x, e.y, e.x, e.y, outline="red", width=3)

    def _drag(self, e):
        self.canvas.coords(self._rect, self._x0, self._y0, e.x, e.y)

    def _release(self, e):
        x1, y1, x2, y2 = self._x0, self._y0, e.x, e.y
        left, top = min(x1, x2), min(y1, y2)
        width, height = abs(x2 - x1), abs(y2 - y1)
        # 物理坐标（全屏 = 主屏坐标起点 0,0）
        if width > 5 and height > 5:
            self.on_select((left, top, width, height))
        else:
            self.on_select(None)
        self.destroy()

    def _cancel(self):
        self.on_select(None)
        self.destroy()


# ---------------------------------------------------------------------------
# 主界面
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.status_queue = queue.Queue()
        self.recorder = None
        self.counting = False

        root.title("MP4 录屏软件")
        root.configure(bg="#f4f4f4")
        root.minsize(460, 0)

        self._build_ui()

        # 全局快捷键（尽力而为，失败不影响按钮）
        self._register_hotkey()

        # 轮询录制状态
        self.root.after(100, self._poll_status)

        # 保存配置于退出
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- 界面 ----------------
    def _build_ui(self):
        pad = dict(padx=12, pady=6)

        # 顶部标题
        tk.Label(self.root, text="MP4 屏幕录制", bg="#f4f4f4",
                 font=("Microsoft YaHei", 16, "bold")).pack(anchor="w", padx=14, pady=(12, 4))

        # ---- 区域 ----
        frame_region = tk.LabelFrame(self.root, text="  录制区域  ", bg="#f4f4f4",
                                     font=("Microsoft YaHei", 10, "bold"))
        frame_region.pack(fill="x", **pad)

        self.region_mode = tk.StringVar(value=self.cfg.get("region_mode", "primary"))
        rb_full = tk.Radiobutton(frame_region, text="全部屏幕", value="full",
                                 variable=self.region_mode, bg="#f4f4f4", command=self._refresh_region)
        rb_pri = tk.Radiobutton(frame_region, text="主显示器", value="primary",
                                variable=self.region_mode, bg="#f4f4f4", command=self._refresh_region)
        rb_custom = tk.Radiobutton(frame_region, text="自定义区域", value="custom",
                                   variable=self.region_mode, bg="#f4f4f4", command=self._refresh_region)
        rb_full.pack(side="left", padx=10, pady=6)
        rb_pri.pack(side="left", padx=10, pady=6)
        rb_custom.pack(side="left", padx=10, pady=6)

        row2 = tk.Frame(frame_region, bg="#f4f4f4")
        row2.pack(fill="x", padx=10, pady=(0, 6))
        self.btn_select = tk.Button(row2, text="选择区域…", width=14,
                                   command=self._pick_region, bg="#e8e8e8")
        self.btn_select.pack(side="left")
        self.region_label = tk.Label(row2, text="", bg="#f4f4f4", fg="#555")
        self.region_label.pack(side="left", padx=10)

        # ---- 参数 ----
        frame_params = tk.LabelFrame(self.root, text="  参数  ", bg="#f4f4f4",
                                     font=("Microsoft YaHei", 10, "bold"))
        frame_params.pack(fill="x", **pad)

        # 帧率
        tk.Label(frame_params, text="帧率:", bg="#f4f4f4").grid(row=0, column=0, sticky="w", padx=12, pady=4)
        self.fps_var = tk.StringVar(value=str(self.cfg.get("framerate", 30)))
        fps_box = ttk.Combobox(frame_params, textvariable=self.fps_var,
                               values=FRAMERATE_CHOICES, width=8, state="readonly")
        fps_box.grid(row=0, column=1, sticky="w")
        fps_box.set(str(self.cfg.get("framerate", 30)))

        # 画质
        tk.Label(frame_params, text="画质:", bg="#f4f4f4").grid(row=1, column=0, sticky="w", padx=12, pady=4)
        self.quality_var = tk.StringVar(value=self.cfg.get("quality", "中 (推荐)"))
        q_box = ttk.Combobox(frame_params, textvariable=self.quality_var,
                             values=list(QUALITY_MAP.keys()), width=12, state="readonly")
        q_box.grid(row=1, column=1, sticky="w")
        q_box.set(self.cfg.get("quality", "中 (推荐)"))

        # 缩放
        tk.Label(frame_params, text="缩放:", bg="#f4f4f4").grid(row=2, column=0, sticky="w", padx=12, pady=4)
        self.scale_var = tk.StringVar(value=self.cfg.get("scale", "100% (原始)"))
        s_box = ttk.Combobox(frame_params, textvariable=self.scale_var,
                             values=SCALE_CHOICES, width=12, state="readonly")
        s_box.grid(row=2, column=1, sticky="w")
        s_box.set(self.cfg.get("scale", "100% (原始)"))

        # 倒计时
        tk.Label(frame_params, text="倒计时(秒):", bg="#f4f4f4").grid(row=3, column=0, sticky="w", padx=12, pady=4)
        self.countdown_var = tk.StringVar(value=str(self.cfg.get("countdown", 3)))
        cd_box = ttk.Combobox(frame_params, textvariable=self.countdown_var,
                              values=["0", "1", "2", "3", "5", "10"], width=8, state="readonly")
        cd_box.grid(row=3, column=1, sticky="w")
        cd_box.set(str(self.cfg.get("countdown", 3)))

        # 声音源（系统声 / 麦克风 / 两者混音）
        self.record_audio_var = tk.BooleanVar(value=bool(self.cfg.get("record_audio", True)))
        self.audio_source_var = tk.StringVar(value=str(self.cfg.get("audio_source", "system")))
        # 声音源选择行
        src_row = tk.Frame(frame_params, bg="#f4f4f4")
        src_row.grid(row=4, column=0, columnspan=2, sticky="ew", padx=12, pady=(4, 2))
        tk.Label(src_row, text="声音源:", bg="#f4f4f4").pack(side="left")
        self.cb_audio = tk.Checkbutton(src_row, text=" 录制声音", variable=self.record_audio_var,
                                       bg="#f4f4f4", command=self._on_audio_toggle)
        self.cb_audio.pack(side="left")
        self.src_box = ttk.Combobox(
            src_row, textvariable=self.audio_source_var,
            values=["system", "mic", "both"], width=8, state="readonly")
        self.src_box.pack(side="left", padx=8)
        self.src_box.set(self.audio_source_var.get())
        self.src_box.bind("<<ComboboxSelected>>", lambda e: self._on_source_changed())

        # 麦克风设备选择行（mic / both 时可见）
        self.mic_row = tk.Frame(frame_params, bg="#f4f4f4")
        self.mic_row.grid(row=5, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 2))
        tk.Label(self.mic_row, text="麦克风:", bg="#f4f4f4").pack(side="left")
        mic_names = ["(默认麦克风)"] + [n for (_, n) in self._list_mic_items()]
        self.mic_var = tk.StringVar()
        self._mic_idx_map = {n: i for (i, n) in self._list_mic_items()}
        self._mic_idx_map["(默认麦克风)"] = None
        self.mic_var.set(self.cfg.get("mic_device") or "(默认麦克风)")
        if self.mic_var.get() not in self._mic_idx_map:
            self.mic_var.set("(默认麦克风)")
        ttk.Combobox(self.mic_row, textvariable=self.mic_var, values=mic_names,
                     width=22, state="readonly").pack(side="left", padx=8, fill="x", expand=True)

        # 系统声设备选择行（system / both 时可见）
        self.sys_row = tk.Frame(frame_params, bg="#f4f4f4")
        self.sys_row.grid(row=6, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 2))
        tk.Label(self.sys_row, text="系统声:", bg="#f4f4f4").pack(side="left")
        sys_names = ["(自动回环)"] + [n for (_, n) in self._list_system_items()]
        self.sys_var = tk.StringVar()
        self._sys_idx_map = {n: i for (i, n) in self._list_system_items()}
        self._sys_idx_map["(自动回环)"] = None
        self.sys_var.set(self.cfg.get("system_device") or "(自动回环)")
        if self.sys_var.get() not in self._sys_idx_map:
            self.sys_var.set("(自动回环)")
        ttk.Combobox(self.sys_row, textvariable=self.sys_var, values=sys_names,
                     width=22, state="readonly").pack(side="left", padx=8, fill="x", expand=True)

        self._apply_source_visibility()

        # 提示
        audio_note = tk.Label(
            frame_params, text="说明：若所选音频源不可用，将自动降级为纯视频。",
            bg="#f4f4f4", fg="#888", font=("Microsoft YaHei", 8), anchor="w",
        )
        audio_note.grid(row=7, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 6))
        if not AUDIO_LIB:
            audio_note.config(text=f"音频库未就绪（{AUDIO_IMPORT_ERR or '未安装'}），本次为纯视频。")
            self.record_audio_var.set(False)

        # ---- 输出目录 ----
        frame_out = tk.LabelFrame(self.root, text="  保存位置  ", bg="#f4f4f4",
                                  font=("Microsoft YaHei", 10, "bold"))
        frame_out.pack(fill="x", **pad)
        out_row = tk.Frame(frame_out, bg="#f4f4f4")
        out_row.pack(fill="x", padx=12, pady=6)
        self.outdir_var = tk.StringVar(value=self.cfg.get("output_dir", OUTPUTS_DIR))
        tk.Entry(out_row, textvariable=self.outdir_var, width=34, bg="white").pack(side="left", fill="x", expand=True)
        tk.Button(out_row, text="浏览…", command=self._browse_dir, width=8, bg="#e8e8e8").pack(side="left", padx=6)

        # ---- 控制区 ----
        frame_ctrl = tk.Frame(self.root, bg="#f4f4f4")
        frame_ctrl.pack(fill="x", **pad)
        self.btn_start = tk.Button(frame_ctrl, text="●  开始录制", font=("Microsoft YaHei", 14, "bold"),
                                   fg="white", bg="#d33", activebackground="#a22",
                                   activeforeground="white", relief="flat", height=2,
                                   command=self.toggle_record)
        self.btn_start.pack(fill="x", ipady=4)

        self.status_var = tk.StringVar(value="就绪")
        tk.Label(frame_ctrl, textvariable=self.status_var, bg="#f4f4f4",
                 font=("Microsoft YaHei", 11)).pack(fill="x", pady=6)

        # 悬浮指示器（录制中显示）
        self._build_indicator()

        self._refresh_region()

    def _build_indicator(self):
        self.indicator = tk.Toplevel(self.root)
        self.indicator.title("正在录制")
        self.indicator.configure(bg="#111")
        self.indicator.attributes("-topmost", True)
        self.indicator.resizable(False, False)
        self.ind_ind = tk.Label(self.indicator, text="● 00:00", fg="#ff4444", bg="#111",
                                font=("Consolas", 16, "bold"), padx=14)
        self.ind_ind.grid(row=0, column=0, rowspan=3)
        self.ind_path = tk.Label(self.indicator, text="", fg="#888", bg="#111", font=("Consolas", 8),
                                 anchor="w")
        self.ind_path.grid(row=0, column=1, padx=(0, 10), pady=4, sticky="w")
        # 实时音频电平条（Canvas 横条 + 数值）
        self.ind_level_label = tk.Label(self.indicator, text="电平 —", fg="#7fd1ff", bg="#111",
                                        font=("Consolas", 8))
        self.ind_level_label.grid(row=1, column=1, padx=(0, 10), pady=0, sticky="w")
        self.ind_level_canvas = tk.Canvas(self.indicator, width=120, height=8, bg="#333",
                                          highlightthickness=0)
        self.ind_level_canvas.grid(row=1, column=1, padx=(0, 10), pady=(0, 2), sticky="w")
        self._level_fill = self.ind_level_canvas.create_rectangle(
            0, 0, 0, 8, fill="#37e08a", outline="")
        self.ind_btn = tk.Button(self.indicator, text="■ 停止 (F9)", fg="white", bg="#d33",
                                 activebackground="#a22", activeforeground="white",
                                 command=self.toggle_record, relief="flat")
        self.ind_btn.grid(row=2, column=1, padx=10, pady=(0, 8))
        # 轮询电平（仅当有活跃 recorder）
        self._schedule_level_poll()
        self.indicator.withdraw()

    def _schedule_level_poll(self):
        self.root.after(150, self._poll_level)

    def _poll_level(self):
        rec = self.recorder
        if rec and rec.is_alive() and getattr(rec, "_audio_ok", False):
            lvl = rec.get_level()
            bar_w = int(120 * lvl)
            self.ind_level_canvas.coords(self._level_fill, 0, 0, bar_w, 8)
            # 电平越高越红绿渐变
            color = "#37e08a" if lvl < 0.5 else ("#ffd24a" if lvl < 0.8 else "#ff4d4d")
            self.ind_level_canvas.itemconfig(self._level_fill, fill=color)
            db = 20 * (lvl ** 0.5) * 0.6   # 简单映射到 ~ -60..0 dB 观感
            self.ind_level_label.config(
                text=f"电平 {lvl*100:3.0f}%", fg="#7fd1ff")
        else:
            self.ind_level_canvas.coords(self._level_fill, 0, 0, 0, 8)
            self.ind_level_label.config(text="电平 —", fg="#555")
        self.root.after(150, self._poll_level)

    # ---------------- 区域计算 ----------------
    def _current_bbox(self):
        with mss.mss() as sct:  # noqa (mss.mss 兼容旧版；mss>=10 仍可用)
            mons = sct.monitors
            if self.region_mode.get() == "full":
                m = mons[0]      # 虚拟屏（所有显示器）
            else:
                m = mons[1]      # 主显示器
            return (m["left"], m["top"], m["width"], m["height"])

    def _refresh_region(self):
        mode = self.region_mode.get()
        try:
            if mode == "custom" and self.cfg.get("custom_bbox"):
                l, t, w, h = self.cfg["custom_bbox"]
                self.region_label.config(text=f"自定义 {w}×{h} @ ({l},{t})")
            elif mode == "full":
                with mss.mss() as sct:
                    m = sct.monitors[0]
                self.region_label.config(text=f"全部屏幕 {m['width']}×{m['height']}")
            else:
                with mss.mss() as sct:
                    m = sct.monitors[1]
                self.region_label.config(text=f"主显示器 {m['width']}×{m['height']}")
        except Exception:
            self.region_label.config(text="")

    def _pick_region(self):
        self.region_mode.set("custom")
        self._refresh_region()

        def cb(bbox):
            if bbox:
                self.cfg["custom_bbox"] = list(bbox)
                self._refresh_region()
            self._save_params()

        RegionSelector(self.root, cb)

    def _browse_dir(self):
        d = filedialog.askdirectory(initialdir=self.outdir_var.get(), title="选择保存目录")
        if d:
            self.outdir_var.set(d)
            self._save_params()

    def _save_params(self):
        self.cfg["region_mode"] = self.region_mode.get()
        try:
            self.cfg["framerate"] = int(self.fps_var.get())
        except Exception:
            pass
        self.cfg["quality"] = self.quality_var.get()
        self.cfg["scale"] = self.scale_var.get()
        try:
            self.cfg["countdown"] = int(self.countdown_var.get())
        except Exception:
            pass
        self.cfg["output_dir"] = self.outdir_var.get()
        self.cfg["record_audio"] = bool(self.record_audio_var.get()) if hasattr(self, "record_audio_var") else self.cfg.get("record_audio", True)
        if hasattr(self, "audio_source_var"):
            self.cfg["audio_source"] = self.audio_source_var.get()
        if hasattr(self, "mic_var"):
            self.cfg["mic_device"] = self._mic_idx_map.get(self.mic_var.get())
        if hasattr(self, "sys_var"):
            self.cfg["system_device"] = self._sys_idx_map.get(self.sys_var.get())
        save_config(self.cfg)

    # ---------------- 音频源 UI 辅助 ----------------
    def _list_mic_items(self):
        return self._probe_mic_devices()

    def _list_system_items(self):
        return self._probe_system_devices()

    def _list_mic_names(self):
        return [n for (_, n) in self._list_mic_items()]

    def _list_system_names(self):
        return [n for (_, n) in self._list_system_items()]

    def _probe_mic_devices(self):
        if not AUDIO_LIB:
            return []
        out = []
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if info.get("maxInputChannels", 0) > 0 and \
                            "[Loopback]" not in info.get("name", ""):
                        out.append((i, info.get("name", f"#{i}")))
            finally:
                p.terminate()
        except Exception:
            pass
        return out

    def _probe_system_devices(self):
        if not AUDIO_LIB:
            return []
        out = []
        try:
            p = AUDIO_LIB.PyAudio()
            try:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if "[Loopback]" in info.get("name", "") and \
                            info.get("maxInputChannels", 0) > 0:
                        out.append((i, info.get("name", f"#{i}")))
            finally:
                p.terminate()
        except Exception:
            pass
        return out

    def _on_audio_toggle(self):
        self._apply_source_visibility()

    def _on_source_changed(self):
        self._save_params()
        self._apply_source_visibility()

    def _apply_source_visibility(self):
        src = self.audio_source_var.get()
        show_mic = src in ("mic", "both")
        show_sys = src in ("system", "both")
        self.mic_row.grid() if show_mic else self.mic_row.grid_remove()
        self.sys_row.grid() if show_sys else self.sys_row.grid_remove()

    # ---------------- 快捷键 ----------------
    def _register_hotkey(self):
        if keyboard is None:
            return
        try:
            keyboard.add_hotkey(self.cfg.get("hotkey", "f9"), self.toggle_record)
        except Exception as e:
            print("全局快捷键注册失败（可能需要管理员权限）:", e)

    # ---------------- 录制控制 ----------------
    def toggle_record(self):
        if self.recorder and self.recorder.is_alive():
            self._stop()
        else:
            self._start()

    def _start(self):
        self._save_params()
        self.status_var.set("准备开始…")
        self.btn_start.config(text="■  停止录制", bg="#38a169", activebackground="#2f855a")

        bbox = self._resolve_bbox()
        fps = int(self.cfg["framerate"])
        crf = QUALITY_MAP.get(self.cfg["quality"], 23)
        scale = SCALE_PCT[SCALE_CHOICES.index(self.cfg["scale"])] if self.cfg["scale"] in SCALE_CHOICES else 100
        countdown = int(self.cfg["countdown"])

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = self.cfg["output_dir"]
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"录屏_{ts}.mp4")

        # 主窗最小化，弹出悬浮指示器
        self.root.iconify()
        self.indicator.deiconify()
        self.indicator.transient(self.root)
        self.ind_path.config(text=os.path.basename(out_path))
        self._place_indicator()

        mic_idx = self._mic_idx_map.get(self.mic_var.get()) if hasattr(self, "mic_var") else None
        sys_idx = self._sys_idx_map.get(self.sys_var.get()) if hasattr(self, "sys_var") else None
        self.recorder = Recorder(
            bbox, fps, crf, scale, out_path, self.status_queue,
            record_audio=self.record_audio_var.get(),
            audio_source=self.audio_source_var.get(),
            mic_device=mic_idx,
            system_device=sys_idx,
        )
        # 先做倒计时（在 GUI 线程，保持指示器可见），再真正启动录制线程
        self._countdown_then_start(countdown, self.recorder)

    def _countdown_then_start(self, seconds, recorder):
        def step(n):
            if self.recorder and not self.recorder.is_alive() and n > -1:
                if n == 0:
                    self.status_var.set("开始录制")
                    recorder.start()
                    return
                self.status_var.set(f"倒计时 {n}")
                self.ind_ind.config(text=f"{n}")
                self.root.after(1000, step, n - 1)
            # 若已被请求停止（倒计时中点了停止），则取消
            elif getattr(recorder, "stop_flag", None) and recorder.stop_flag.is_set():
                self._cancel_pending(recorder)
        if seconds <= 0:
            recorder.start()
            self.status_var.set("开始录制")
        else:
            self.root.after(50, step, seconds)

    def _cancel_pending(self, recorder):
        # 倒计时阶段用户点了停止：终止该录制
        recorder.stop_flag.set()
        self._hide_indicator()
        self.root.deiconify()
        self._reset_ui()
        self.status_var.set("已取消")

    def _resolve_bbox(self):
        mode = self.region_mode.get()
        if mode == "custom" and self.cfg.get("custom_bbox"):
            return tuple(self.cfg["custom_bbox"])
        with mss.mss() as sct:
            m = sct.monitors[0] if mode == "full" else sct.monitors[1]
            return (m["left"], m["top"], m["width"], m["height"])

    def _stop(self):
        if self.recorder:
            self.recorder.request_stop()
            self.status_var.set("正在停止并收尾…")

    def _hide_indicator(self):
        self.indicator.withdraw()

    def _place_indicator(self):
        try:
            self.indicator.update_idletasks()
            sw, sh = self.indicator.winfo_screenwidth(), self.indicator.winfo_screenheight()
            self.indicator.geometry(f"+{sw - self.indicator.winfo_width() - 12}+{12}")
        except Exception:
            pass

    # ---------------- 状态轮询 ----------------
    def _poll_status(self):
        try:
            while True:
                msg = self.status_queue.get_nowait()
                self._handle_status(msg)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_status)

    def _handle_status(self, msg):
        kind = msg.get("kind")
        if kind == "progress":
            sec = msg.get("seconds", 0)
            self.ind_ind.config(text=f"{sec//60:02d}:{sec%60:02d}")
            suffix = "  (带声音)" if msg.get("audio") else ""
            self.status_var.set(f"录制中 {sec//60:02d}:{sec%60:02d}{suffix}")
        elif kind == "started":
            suffix = "（含声音）" if msg.get("audio") else ""
            self.status_var.set(f"开始录制{suffix}")
        elif kind == "audio_started":
            src = msg.get("source", "system")
            self._audio_dev = msg.get("device", "")
            name = {"system": "系统声音", "mic": "麦克风", "both": "系统声+麦克风"}.get(src, src)
            self.status_var.set(f"已捕获声音：{name}")
        elif kind == "audio_unavailable":
            self.status_var.set(msg.get("message", "所选音频源不可用，已降级为纯视频"))
        elif kind == "audio_source_unavailable":
            self.status_var.set(msg.get("message", "该音频源读不出数据，已自动改用其他源"))
        elif kind == "done":
            self._on_done(msg.get("path"), msg.get("seconds", 0), msg.get("size", 0),
                          audio=msg.get("audio", False))
        elif kind == "error":
            self._hide_indicator()
            self.root.deiconify()
            self._reset_ui()
            messagebox.showerror("录制错误", msg.get("message", ""))

    def _on_done(self, path, seconds, size, audio=False):
        self._hide_indicator()
        self.root.deiconify()
        self._reset_ui()
        mb, f = divmod(size, 1024 * 1024)
        self.status_var.set(f"完成：{os.path.basename(path)}  ({mb:.1f} MB / {seconds}s)")
        self._show_result(path, seconds, size, audio=audio,
                           source=self.audio_source_var.get() if hasattr(self, "audio_source_var") else "system")

    def _show_result(self, path, seconds, size, audio=False, source="system"):
        res = tk.Toplevel(self.root)
        res.title("录制完成")
        res.configure(bg="#f4f4f4")
        res.resizable(False, False)
        res.attributes("-topmost", True)
        res.transient(self.root)
        res.geometry("+%d+%d" % (self.root.winfo_x() + 120, self.root.winfo_y() + 180))

        mb, f = divmod(size, 1024 * 1024)
        if f:
            kb, rem = divmod(int(f * 1024), 1024)
            size_str = f"{f:.0f} KB"
        else:
            size_str = f"{mb:.1f} MB"

        src_name = {"system": "系统声音", "mic": "麦克风", "both": "系统声+麦克风"}.get(source, source)
        sound_line = f"声音：已录制 {src_name}" if audio else "声音：纯视频（无音轨）"
        lines = [
            "录制完成 ✔",
            "",
            f"时长：{seconds//60:02d}:{seconds%60:02d}",
            f"大小：{size_str}",
            sound_line,
            "",
            path,
        ]
        tk.Label(res, text="\n".join(lines), bg="#f4f4f4",
                 font=("Consolas", 10), justify="left").pack(padx=18, pady=14)
        btns = tk.Frame(res, bg="#f4f4f4")
        btns.pack(pady=(0, 14))
        tk.Button(btns, text="打开所在文件夹", width=16, bg="#3b82f6", fg="white",
                  command=lambda: self._open_folder(path)).pack(side="left", padx=6)
        tk.Button(btns, text="关闭", width=8, bg="#e8e8e8",
                  command=res.destroy).pack(side="left", padx=6)
        res.focus_force()

    def _open_folder(self, path):
        folder = os.path.dirname(path)
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)
            elif sys.platform == "darwin":
                subprocess.run(["open", folder])
            else:
                subprocess.run(["xdg-open", folder])
        except Exception as e:
            messagebox.showwarning("无法打开", f"无法打开文件夹：\n{folder}\n\n{e}")

    def _reset_ui(self):
        self.btn_start.config(text="●  开始录制", bg="#d33", activebackground="#a22")
        self.recorder = None

    def _on_close(self):
        if self.recorder and self.recorder.is_alive():
            if not messagebox.askokcancel("退出", "正在录制中，确定要停止并退出吗？"):
                return
            self.recorder.request_stop()
            time.sleep(0.5)
        self._save_params()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        # 让 ttk 更协调（可选，失败不影响）
        style = ttk.Style()
        style.theme_use("clam")
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
