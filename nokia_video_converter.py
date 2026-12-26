#!/usr/bin/env python3
"""Nokia 老手机视频转换器（仅依赖 Python 标准库和 FFmpeg）。"""

from __future__ import annotations

import errno
import json
import math
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # 命令行模式不依赖 Tk
    tk = None


@dataclass(frozen=True)
class Device:
    size: str
    codec: str
    fps: int
    vbitrate: int
    abitrate: int
    audio_rate: int
    note: str


DEVICES = {
    "诺基亚 E72（推荐/原生播放器）": Device("320x240", "mpeg4", 20, 500, 64, 44100, "稳定优化：20fps、短关键帧、受控峰值；兼顾缩放清晰度与 E72 解码能力"),
    "诺基亚 E71 / E63": Device("320x240", "mpeg4", 15, 400, 64, 44100, "较弱机型使用 15fps，降低瞬时解码压力"),
    "诺基亚 N95 / N82（原厂 H.264 路线）": Device("320x240", "libx264", 25, 640, 96, 44100, "参考原厂 Nseries：H.264 Constrained Baseline、25fps、无 B 帧"),
    "诺基亚 5800 / 5230 / X6": Device("640x360", "libx264", 25, 800, 96, 44100, "H.264 Baseline，适合 640×360 触屏 S60"),
    "诺基亚 N8 / E7 / C7": Device("640x360", "libx264", 25, 1100, 96, 44100, "H.264 Baseline，Symbian^3 机型"),
    "诺基亚 S40 通用（最兼容）": Device("176x144", "h263", 15, 220, 48, 22050, "3GP/H.263 + AAC，默认保持比例并补黑边至 176×144"),
}

QUALITIES = {
    "极省空间": (0.55, 0.75),
    "省空间": (0.75, 0.85),
    "均衡（推荐）": (1.0, 1.0),
    "高质量": (1.35, 1.15),
    "最高质量": (1.75, 1.3),
}

SCALE_MODES = (
    "智能适配屏幕（推荐，无黑边）",
    "按长边缩放（无黑边）",
    "按宽度缩放（无黑边）",
    "按高度缩放（无黑边）",
    "适应屏幕（保持比例并补黑边）",
    "裁剪铺满（保持比例，无黑边）",
    "强制拉伸到目标分辨率",
    "保留原分辨率",
)

PORTRAIT_MODES = (
    "保持拍摄方向（推荐）",
    "竖屏自动顺时针旋转为横屏",
)

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".mpg", ".mpeg", ".ts", ".mts", ".3gp"}


def app_dir() -> Path:
    return Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def find_tool(name: str) -> str | None:
    """支持 PATH，以及放在程序旁或 ffmpeg/bin 中的 Windows 版本。"""
    exe = name + (".exe" if os.name == "nt" else "")
    for candidate in (app_dir() / exe, app_dir() / "ffmpeg" / "bin" / exe, app_dir() / "bin" / exe):
        if candidate.is_file():
            return str(candidate)
    return shutil.which(exe) or shutil.which(name)


@dataclass
class Clip:
    source: Path
    output: Path
    note: str = ""
    original_stat: os.stat_result | None = None
    source_stat: os.stat_result | None = None
    duration: float = 0
    original: str = "—"
    geometry: str = "—"
    size_mb: float | None = None
    error: str = ""


def same_file_version(current: os.stat_result, previous: os.stat_result) -> bool:
    return (os.path.samestat(current, previous) and current.st_size == previous.st_size
            and current.st_mtime_ns == previous.st_mtime_ns)


def check_source(clip: Clip) -> None:
    try:
        if clip.source_stat is not None and same_file_version(clip.source.stat(), clip.source_stat):
            return
    except OSError:
        pass
    raise ValueError(f"输入文件已变化或无法读取，请重新预检：{clip.source}")


def rename_new_linux(target: Path, out: Path) -> None:
    """Publish on Linux filesystems without hard links, without a copy or a check/unlink race."""
    import ctypes

    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "系统不支持安全改名，请选择支持硬链接的输出目录")
    at_fdcwd, no_replace = -100, 1  # Linux AT_FDCWD and RENAME_NOREPLACE
    if rename(at_fdcwd, os.fsencode(target), at_fdcwd, os.fsencode(out), no_replace) != 0:
        code = ctypes.get_errno()
        if code in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
            raise OSError(code, "此文件系统不支持安全改名，请更换输出目录", str(out))
        raise OSError(code, os.strerror(code), str(out))


def plan_outputs(files: list[Path], folder: Path, codec: str, overwrite: bool) -> list[Clip]:
    """Reserve names across the whole batch, including inputs that have not been probed yet."""
    extension = ".3gp" if codec == "h263" else ".mp4"
    reserved = {path.resolve() for path in files}
    clips = []
    for source in files:
        target = folder / f"{source.stem}_NOKIA{extension}"
        clip = Clip(source, target)
        number = 1
        while True:
            path = clip.output
            if path.resolve() not in reserved and not path.is_symlink():
                if not path.exists():
                    break
                if number == 1 and overwrite and path.is_file() and path.stat().st_nlink == 1:
                    clip.note = "将覆盖已有文件"
                    clip.original_stat = path.stat()
                    break
            number += 1
            clip.output = target.with_name(f"{target.stem}_{number}{extension}")
            clip.note = "同名，已改名"
        reserved.add(clip.output.resolve())
        clips.append(clip)
    return clips


def inspect_clip(clip: Clip, ffprobe: str, ffmpeg: str, filters: str, vb: int, ab: int) -> None:
    """Read local metadata and run the actual scaling chain on the first video frame."""
    if not clip.source.is_file():
        raise ValueError("找不到输入文件")
    clip.source_stat = clip.source.stat()
    local = ["-protocol_whitelist", "file,pipe", "-i", str(clip.source)]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height:stream_disposition=attached_pic", "-of", "json", *local],
        capture_output=True, timeout=15, creationflags=flags,
    )
    check_source(clip)
    if probe.returncode:
        raise ValueError("无法读取媒体，请检查文件格式或完整性")
    data = json.loads(probe.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video or video.get("disposition", {}).get("attached_pic"):
        raise ValueError("首个视频流缺失或为封面")
    sound = any(s.get("codec_type") == "audio" for s in streams)
    clip.original = f"{video.get('width')}×{video.get('height')}" + (" 有声" if sound else " 无声")
    try:
        clip.duration = float(data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError, OverflowError):
        clip.duration = 0
    if not math.isfinite(clip.duration) or clip.duration <= 0:
        clip.duration = 0
        raise ValueError("无法确定有效时长")
    clip.size_mb = clip.duration * (vb + (ab if sound else 0)) / 8000
    frame = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", *local, "-map", "0:v:0", "-vf", filters + ",showinfo",
         "-frames:v", "1", "-an", "-f", "null", "-"],
        capture_output=True, timeout=15, creationflags=flags,
    )
    check_source(clip)
    match = re.search(rb"\[Parsed_showinfo_\d+ [^\n]+\bs:(\d+x\d+)\b", frame.stderr)
    if frame.returncode or not match:
        raise ValueError("首帧解码或缩放失败，请检查视频与画面设置")
    clip.geometry = match[1].decode().replace("x", "×")
    if clip.output.suffix == ".3gp" and clip.geometry not in {"128×96", "176×144", "352×288", "704×576", "1408×1152"}:
        raise ValueError("H.263 不支持此尺寸，可选 176x144 并补黑边，或改用 MPEG-4")


class NokiaConverter(tk.Tk if tk else object):
    def __init__(self) -> None:
        super().__init__()
        self.title("诺基亚视频转换器 v1.7")
        self.geometry("980x720")
        self.minsize(780, 640)
        self.files: list[Path] = []
        self.running = False
        self.cancelled = False
        self.proc: subprocess.Popen | None = None
        self.ffmpeg = find_tool("ffmpeg")
        self.ffprobe = find_tool("ffprobe")
        self.started_at = 0.0
        self.events: queue.Queue = queue.Queue()
        self._make_vars()
        self._build()
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _make_vars(self) -> None:
        self.applied_device: Device | None = None
        self.device = tk.StringVar(value=next(iter(DEVICES)))
        self.quality = tk.StringVar(value="均衡（推荐）")
        self.outdir = tk.StringVar(value=str(Path.home() / "Videos" / "Nokia"))
        self.outdir_display = tk.StringVar()
        self.outdir.trace_add("write", self._sync_outdir_display)
        self._sync_outdir_display()
        self.size = tk.StringVar()
        self.codec = tk.StringVar()
        self.fps = tk.StringVar()
        self.vbitrate = tk.StringVar()
        self.abitrate = tk.StringVar()
        self.audio_rate = tk.StringVar()
        self.scale_mode = tk.StringVar(value=SCALE_MODES[0])
        self.portrait_mode = tk.StringVar(value=PORTRAIT_MODES[0])
        self.stereo = tk.BooleanVar(value=True)
        self.two_pass = tk.BooleanVar(value=True)
        self.deinterlace = tk.BooleanVar(value=False)
        self.normalize = tk.BooleanVar(value=False)
        self.overwrite = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="添加视频后即可开始")
        self.progress_text = tk.StringVar(value="尚未开始")
        self.progress = tk.DoubleVar(value=0)

    def _build(self) -> None:
        root = ttk.Frame(self, padding=14)
        root.pack(fill="both", expand=True)
        title = ttk.Label(root, text="诺基亚视频转换器  v1.7", font=("sans", 19, "bold"))
        title.pack(anchor="w")
        ttk.Label(root, text="为老款诺基亚原生播放器生成稳定、清晰且体积可控的视频").pack(anchor="w", pady=(2, 12))

        top = ttk.Frame(root)
        top.pack(fill="x")
        ttk.Label(top, text="手机型号").grid(row=0, column=0, sticky="w")
        box = ttk.Combobox(top, textvariable=self.device, values=list(DEVICES), state="readonly", width=35)
        box.grid(row=1, column=0, sticky="ew", padx=(0, 10))
        box.bind("<<ComboboxSelected>>", lambda _e: self._apply_preset())
        ttk.Label(top, text="质量/体积").grid(row=0, column=1, sticky="w")
        qbox = ttk.Combobox(top, textvariable=self.quality, values=list(QUALITIES), state="readonly", width=18)
        qbox.grid(row=1, column=1, sticky="ew", padx=(0, 10))
        qbox.bind("<<ComboboxSelected>>", lambda _e: self._apply_preset())
        ttk.Button(top, text="批量选择视频…", command=self._add).grid(row=1, column=2, padx=3)
        ttk.Button(top, text="添加文件夹…", command=self._add_folder).grid(row=1, column=3, padx=3)
        ttk.Button(top, text="移除", command=self._remove).grid(row=1, column=4, padx=3)
        ttk.Button(top, text="清空", command=self._clear).grid(row=1, column=5, padx=3)
        top.columnconfigure(0, weight=2); top.columnconfigure(1, weight=1)

        # 固定在顶部，不能被会扩展的文件列表或高级选项挤出窗口。
        scaling = ttk.LabelFrame(root, text="画面设置（保持可见）", padding=(10, 7))
        scaling.pack(fill="x", pady=(9, 0))
        ttk.Label(scaling, text="缩放方式：").grid(row=0, column=0, sticky="w")
        ttk.Combobox(scaling, textvariable=self.scale_mode, values=SCALE_MODES,
                     state="readonly", width=34).grid(row=0, column=1, sticky="ew", padx=(3, 16))
        ttk.Label(scaling, text="竖屏处理：").grid(row=0, column=2, sticky="w")
        ttk.Combobox(scaling, textvariable=self.portrait_mode, values=PORTRAIT_MODES,
                     state="readonly", width=29).grid(row=0, column=3, sticky="ew", padx=(3, 0))
        scaling.columnconfigure(1, weight=1); scaling.columnconfigure(3, weight=1)
        ttk.Label(scaling, text="智能模式保持比例且不加黑边；S40 默认补黑边以符合 H.263 尺寸要求",
                  foreground="#555555").grid(row=1, column=0, columnspan=4, sticky="w", pady=(5, 0))

        # 关键操作置于顶部，窗口较矮时也不会被遮住。
        action = ttk.Frame(root, padding=(0, 10, 0, 2))
        action.pack(fill="x")
        self.start_btn = tk.Button(action, text="▶  预检并转换…", command=self._start,
                                   bg="#16833b", fg="white", activebackground="#116c31",
                                   activeforeground="white", font=("sans", 12, "bold"),
                                   padx=24, pady=7, relief="flat", cursor="hand2")
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(action, text="取消转换", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Label(action, text="输出到：").pack(side="left", padx=(14, 3))
        ttk.Label(action, textvariable=self.outdir_display, foreground="#1769aa").pack(side="left", fill="x", expand=True)
        ttk.Button(action, text="打开输出文件夹", command=self._open_out).pack(side="right")

        # 进度区固定在开始按钮下方，不受文件列表和高级选项高度影响。
        progress_box = ttk.LabelFrame(root, text="转换进度", padding=(10, 7))
        progress_box.pack(fill="x", pady=(7, 2))
        self.bar = ttk.Progressbar(progress_box, variable=self.progress, maximum=100, mode="determinate")
        self.bar.pack(fill="x", ipady=5)
        ttk.Label(progress_box, textvariable=self.progress_text, anchor="center",
                  font=("sans", 10, "bold")).pack(fill="x", pady=(5, 0))
        ttk.Label(progress_box, textvariable=self.status, anchor="center",
                  foreground="#555555").pack(fill="x", pady=(2, 0))

        frame = ttk.Frame(root)
        frame.pack(fill="both", expand=True, pady=5)
        self.listbox = tk.Listbox(frame, selectmode="extended", height=1)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")

        self.note = ttk.Label(root, foreground="#1769aa")
        self.note.pack(anchor="w", pady=(0, 6))
        adv = ttk.LabelFrame(root, text="详细调节（改动后以这里的参数为准）", padding=10)
        adv.pack(fill="x")
        fields = [("分辨率", self.size, 12), ("视频编码", self.codec, 12), ("帧率", self.fps, 7),
                  ("视频码率 kbps", self.vbitrate, 9), ("音频码率 kbps", self.abitrate, 9), ("采样率 Hz", self.audio_rate, 9)]
        for i, (label, var, width) in enumerate(fields):
            ttk.Label(adv, text=label).grid(row=0, column=i, sticky="w", padx=3)
            ttk.Entry(adv, textvariable=var, width=width).grid(row=1, column=i, sticky="ew", padx=3)
            adv.columnconfigure(i, weight=1)
        checks = ttk.Frame(adv)
        checks.grid(row=2, column=0, columnspan=6, sticky="w", pady=(9, 0))
        ttk.Checkbutton(checks, text="立体声", variable=self.stereo).pack(side="left", padx=(0, 13))
        ttk.Checkbutton(checks, text="二遍编码（体积更准）", variable=self.two_pass).pack(side="left", padx=(0, 13))
        ttk.Checkbutton(checks, text="去隔行", variable=self.deinterlace).pack(side="left", padx=(0, 13))
        ttk.Checkbutton(checks, text="音量标准化", variable=self.normalize).pack(side="left", padx=(0, 13))
        ttk.Checkbutton(checks, text="覆盖同名文件", variable=self.overwrite).pack(side="left")

        out = ttk.Frame(root)
        out.pack(fill="x", pady=(10, 5))
        ttk.Label(out, text="更改输出目录").pack(side="left")
        ttk.Entry(out, textvariable=self.outdir).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(out, text="选择…", command=self._choose_out).pack(side="left")
        self._apply_preset()

    def _sync_outdir_display(self, *_args) -> None:
        """Show a compact home-relative path without changing the actual output path."""
        value = self.outdir.get()
        try:
            path = Path(value).expanduser()
            home = Path.home()
            self.outdir_display.set(str(Path("~") / path.relative_to(home)))
        except (ValueError, TypeError):
            self.outdir_display.set(value)

    def _apply_preset(self) -> None:
        d = DEVICES[self.device.get()]
        vm, am = QUALITIES[self.quality.get()]
        if d != self.applied_device:
            if d.codec == "h263":
                self.previous_scale = self.scale_mode.get()
                self.scale_mode.set(SCALE_MODES[4])
            elif self.applied_device and self.applied_device.codec == "h263":
                self.scale_mode.set(self.previous_scale)
            self.applied_device = d
            self.size.set(d.size)
            self.codec.set(d.codec)
            self.fps.set(str(d.fps))
            self.audio_rate.set(str(d.audio_rate))
            self.note.configure(text=d.note)
        self.vbitrate.set(str(round(d.vbitrate * vm)))
        self.abitrate.set(str(round(d.abitrate * am)))
        self._refresh()

    def _add(self) -> None:
        names = filedialog.askopenfilenames(title="选择视频", filetypes=[("视频文件", "*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.m4v *.mpg *.mpeg *.ts *.mts *.3gp"), ("所有文件", "*")])
        for name in names:
            p = Path(name)
            if p not in self.files:
                self.files.append(p)
        self._refresh()

    def _add_folder(self) -> None:
        name = filedialog.askdirectory(title="选择包含视频的文件夹")
        if not name:
            return
        found = [p for p in Path(name).rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
        for p in sorted(found):
            if p not in self.files:
                self.files.append(p)
        self._refresh()
        if not found:
            messagebox.showinfo("没有找到视频", "所选文件夹中没有找到支持的视频文件。")

    def _remove(self) -> None:
        for i in reversed(self.listbox.curselection()):
            del self.files[i]
        self._refresh()

    def _clear(self) -> None:
        self.files.clear(); self._refresh()

    def _refresh(self) -> None:
        self.listbox.delete(0, "end")
        for p in self.files:
            self.listbox.insert("end", str(p))
        if self.files and not self.running:
            try:
                vb, ab = int(self.vbitrate.get()), int(self.abitrate.get())
                self.status.set(f"已添加 {len(self.files)} 个视频；按有声视频粗估每小时约 {(vb + ab) * 3600 / 8000:.0f} MB")
            except ValueError:
                self.status.set(f"已添加 {len(self.files)} 个视频")

    def _choose_out(self) -> None:
        d = filedialog.askdirectory(initialdir=self.outdir.get())
        if d: self.outdir.set(d)

    def _open_out(self, path: Path | None = None) -> None:
        path = path or Path(self.outdir.get())
        path.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            messagebox.showerror("无法打开文件夹", f"输出目录是：\n{path}\n\n{e}")

    def _validate(self) -> tuple[int, int, int, int]:
        if not self.files:
            raise ValueError("请先添加至少一个视频")
        self.ffmpeg, self.ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
        if not self.ffmpeg or not self.ffprobe:
            missing = [name for name, path in (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe)) if not path]
            raise ValueError(f"找不到 {'、'.join(missing)}。请安装工具或将其放到程序同一文件夹。")
        try:
            w, h = map(int, self.size.get().lower().split("x")); fps = int(self.fps.get())
            vb, ab, ar = int(self.vbitrate.get()), int(self.abitrate.get()), int(self.audio_rate.get())
        except Exception: raise ValueError("详细参数格式不正确，请检查分辨率和数字项")
        if min(w, h, fps, vb, ab, ar) <= 0 or w % 2 or h % 2: raise ValueError("分辨率须为正偶数，所有数值须大于 0")
        if self.codec.get() not in {"mpeg4", "libx264", "h263"}: raise ValueError("视频编码仅支持 mpeg4、libx264 或 h263")
        return vb, ab, ar, fps

    def _start(self) -> None:
        try:
            vb, ab, _, _ = self._validate()
            if not self.outdir.get().strip():
                raise ValueError("请填写输出目录")
            folder = Path(self.outdir.get()).absolute()
            parent = next((path for path in (folder, *folder.parents) if path.exists()), folder)
            if not parent.is_dir() or not os.access(parent, os.W_OK):
                raise ValueError("输出路径不是可写目录，请重新选择")
            clips = plan_outputs(self.files, folder, self.codec.get(), self.overwrite.get())
            video = self._video_args()
        except (ValueError, OSError, RuntimeError) as e:
            messagebox.showerror("无法预检", str(e))
            return

        dialog = tk.Toplevel(self)
        dialog.title("批量转换预检")
        dialog.transient(self)
        dialog.geometry("960x480")
        dialog.minsize(620, 360)
        dialog.grab_set()
        panel = ttk.Frame(dialog, padding=12)
        panel.pack(fill="both", expand=True)
        summary = ttk.Label(panel, text=f"正在检查 0/{len(clips)}…", font=("sans", 11, "bold"))
        summary.pack(anchor="w")
        ttk.Label(panel, text=f"{self.codec.get()} · {self.fps.get()} fps · 视频 {vb} / 音频 {ab} kbps"
                  " · 按时长和码率粗估，未计封装开销，实际大小可能不同").pack(anchor="w", pady=(4, 10))
        actions = ttk.Frame(panel)
        actions.pack(side="bottom", fill="x", pady=(8, 0))
        detail = ttk.Label(panel, wraplength=580, justify="left")
        detail.pack(side="bottom", fill="x", pady=(6, 0))
        table = ttk.Frame(panel)
        table.pack(fill="both", expand=True)
        columns = [("输入文件", 155), ("原始尺寸 / 音频", 125), ("时长", 75), ("输出尺寸", 90),
                   ("估算 MB", 80), ("输出文件", 195), ("检查结果", 175)]
        tree = ttk.Treeview(table, columns=[c for c, _ in columns], show="headings", selectmode="browse")
        for name, width in columns:
            tree.heading(name, text=name)
            tree.column(name, width=width, minwidth=width)
        tree.tag_configure("error", foreground="#ac2525")
        tree.tag_configure("conflict", foreground="#975200")
        vertical = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)

        def show_detail(_event=None):
            if tree.selection():
                clip = clips[int(tree.selection()[0])]
                detail.configure(text=f"输入：{clip.source}\n输出：{clip.output}\n{clip.error or clip.note or '新建文件'}")

        tree.bind("<<TreeviewSelect>>", show_detail)
        for i, clip in enumerate(clips):
            tree.insert("", "end", iid=str(i), values=(clip.source.name, "—", "—", "—", "—", clip.output.name, "等待检查"))
        tree.selection_set("0")
        tree.focus("0")
        tree.focus_set()
        stop = threading.Event()
        results = queue.Queue()

        def close():
            stop.set()
            dialog.destroy()

        def convert():
            replacements = sum(c.original_stat is not None for c in clips)
            if replacements and not messagebox.askyesno(
                "确认覆盖", f"将覆盖 {replacements} 个已有文件。返回并取消勾选“覆盖同名文件”可保留原文件。\n继续吗？",
                parent=dialog, default="no",
            ):
                return
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                messagebox.showerror("无法创建输出目录", str(e), parent=dialog)
                return
            close()
            self._begin_conversion(clips, video)

        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Escape>", lambda _event: close())
        ttk.Button(actions, text="返回调整 (Esc)", command=close).pack(side="left")
        confirm = ttk.Button(actions, text="开始转换", command=convert, state="disabled")
        confirm.pack(side="right")

        filters = video[video.index("-vf") + 1]

        def check():
            for i, clip in enumerate(clips):
                if stop.is_set():
                    return
                try:
                    inspect_clip(clip, self.ffprobe, self.ffmpeg, filters, vb, ab)
                except subprocess.TimeoutExpired:
                    clip.error = "读取超时，请检查文件后重试"
                except (OSError, ValueError, TypeError, OverflowError, AttributeError) as e:
                    clip.error = str(e)
                results.put(i)

        def update():
            for _ in range(50):
                if results.empty():
                    break
                i = results.get_nowait()
                clip = clips[i]
                size = f"≈{clip.size_mb:.2f}" if clip.size_mb is not None else "—"
                duration = self._clock(clip.duration) if clip.duration >= 1 else ("< 1 秒" if clip.duration else "—")
                tree.item(str(i), values=(clip.source.name, clip.original, duration, clip.geometry, size,
                          clip.output.name, clip.error or clip.note or "通过"),
                          tags=("error" if clip.error else "conflict" if clip.note else "ok",))
                show_detail()
                summary.configure(text=f"正在检查 {i + 1}/{len(clips)}…")
                if i + 1 == len(clips):
                    failed = [i for i, item in enumerate(clips) if item.error]
                    if failed:
                        tree.selection_set(str(failed[0]))
                        tree.focus(str(failed[0]))
                        tree.see(str(failed[0]))
                        summary.configure(text=f"{len(failed)} 个文件未通过，请返回调整参数或移除这些文件")
                    else:
                        total = sum(c.size_mb for c in clips)
                        summary.configure(text=f"{len(clips)} 个文件 · 预计约 {total:.2f} MB"
                                          f" · 自动改名 {sum(bool(c.note) and c.original_stat is None for c in clips)} 个"
                                          f" · 将覆盖 {sum(c.original_stat is not None for c in clips)} 个")
                        confirm.configure(state="normal")
                    return
            dialog.after(80, update)

        threading.Thread(target=check, daemon=True).start()
        dialog.after(80, update)

    def _begin_conversion(self, clips: list[Clip], video: list[str]) -> None:
        self.running = True; self.cancelled = False; self.progress.set(0); self.started_at = time.monotonic()
        self.progress_text.set(f"准备转换，共 {len(clips)} 个文件…")
        self.start_btn.configure(state="disabled"); self.cancel_btn.configure(state="normal")
        audio = ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", f"{self.abitrate.get()}k",
                 "-ar", self.audio_rate.get(), "-ac", "2" if self.stereo.get() else "1"]
        if self.normalize.get():
            audio += ["-af", "loudnorm=I=-16:TP=-2:LRA=11"]
        self.batch_folder = clips[0].output.parent
        self.batch_count = len(clips)
        threading.Thread(target=self._worker, args=(clips, video, audio, self.two_pass.get()), daemon=True).start()

    def _video_args(self) -> list[str]:
        w, h = self.size.get().lower().split("x")
        mode = self.scale_mode.get()
        # FFmpeg 默认先应用手机/相机的旋转元数据。这里再允许用户把真正的竖屏画面转为横屏。
        prefix = ""
        if self.portrait_mode.get() == PORTRAIT_MODES[1]:
            prefix = "transpose=clock:passthrough=landscape,"
        # 先将非方形像素转换成实际显示比例，防止 DVD/老 AVI 等来源被压扁或拉宽。
        prefix += "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,"
        if mode == SCALE_MODES[0]:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
        elif mode == SCALE_MODES[1]:
            edge = max(int(w), int(h))
            vf = f"scale='if(gte(iw,ih),{edge},-2)':'if(gte(iw,ih),-2,{edge})',setsar=1"
        elif mode == SCALE_MODES[2]:
            vf = f"scale={w}:-2,setsar=1"
        elif mode == SCALE_MODES[3]:
            vf = f"scale=-2:{h},setsar=1"
        elif mode == SCALE_MODES[4]:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        elif mode == SCALE_MODES[5]:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
        elif mode == SCALE_MODES[6]:
            vf = f"scale={w}:{h},setsar=1"
        else:
            # 老式编码器要求偶数尺寸；只在必要时向下取整 1 像素。
            vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
        vf = prefix + vf
        if self.deinterlace.get(): vf = "yadif," + vf
        codec = self.codec.get(); args = ["-vf", vf, "-r", self.fps.get(), "-pix_fmt", "yuv420p", "-c:v", codec]
        if codec == "mpeg4": args += ["-profile:v", "0", "-level", "3", "-bf", "0"]
        elif codec == "libx264":
            # 320×240 及按高度生成的约 426×240 使用 Level 2.1；宽屏机型使用 Level 3.0。
            level = "2.1" if int(h) <= 240 else "3.0"
            args += ["-profile:v", "baseline", "-level", level,
                     "-x264-params", "bframes=0:ref=1:cabac=0:weightp=0",
                     "-g", str(int(self.fps.get()) * 2)]
        else: args += ["-g", str(int(self.fps.get()) * 2)]
        vb = self.vbitrate.get()
        peak = round(int(vb) * 1.25)
        # 一秒 GOP 限制花屏传播；适度峰值避免舞蹈/粒子等复杂画面突然糊成块。
        if codec == "mpeg4":
            qmax = {"极省空间": 24, "省空间": 20, "均衡（推荐）": 16, "高质量": 13, "最高质量": 11}[self.quality.get()]
            args += ["-g", self.fps.get(), "-mbd", "rd", "-trellis", "1", "-qmin", "2", "-qmax", str(qmax), "-qcomp", "0.65"]
        args += ["-b:v", f"{vb}k", "-maxrate", f"{peak}k", "-bufsize", f"{peak * 2}k", "-fps_mode", "cfr"]
        return args

    def _run(self, cmd: list[str], duration: float, base: float, span: float,
             file_no: int, total: int, stage: str) -> None:
        popen_extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, errors="replace", **popen_extra)
        assert self.proc.stdout
        speed = ""
        for line in self.proc.stdout:
            if self.cancelled: break
            line = line.strip()
            if line.startswith("speed="):
                speed = line.split("=", 1)[1]
            if line.startswith("out_time_ms="):
                try:
                    current = min(1, int(line.split("=", 1)[1]) / 1_000_000 / duration)
                    self.events.put(("progress", (base + current * span, file_no, total, stage, current * 100, speed)))
                except (ValueError, ZeroDivisionError): pass
        if self.cancelled and self.proc.poll() is None: self.proc.terminate()
        code = self.proc.wait()
        self.proc.stdout.close()
        if code and not self.cancelled: raise RuntimeError(f"FFmpeg 转换失败（退出码 {code}）")

    def _worker(self, clips: list[Clip], video: list[str], audio: list[str], use_two: bool) -> None:
        try:
            total = len(clips)
            for idx, clip in enumerate(clips):
                if self.cancelled:
                    break
                src, out, duration = clip.source, clip.output, clip.duration
                self.events.put(("status", f"正在处理 {idx + 1}/{total}：{src.name}"))
                common = [self.ffmpeg, "-hide_banner", "-nostdin", "-protocol_whitelist", "file,pipe",
                          "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1", *video]
                base, unit = idx * 100 / total, 100 / total
                with tempfile.TemporaryDirectory(dir=out.parent, prefix=".nokia-") as temp:
                    pass_args = ["-passlogfile", str(Path(temp) / "pass")]
                    if use_two:
                        cmd1 = common + ["-y", "-pass", "1", *pass_args, "-an", "-f", "null", os.devnull,
                                         "-progress", "pipe:1", "-nostats"]
                        check_source(clip)
                        self._run(cmd1, duration, base, unit * .45, idx + 1, total, "第一遍：分析画面")
                    if self.cancelled:
                        break
                    # Publish only completed files. Some FFmpeg builds exit 0 even when -n refuses a name.
                    target = Path(temp) / out.name
                    mux = ["-movflags", "+faststart"]
                    if out.suffix.lower() == ".mp4":
                        mux += ["-brand", "mp42"]
                    mux += ["-metadata", "comment=Converted for Nokia", "-progress", "pipe:1", "-nostats", str(target)]
                    cmd2 = common + ["-n"] + (["-pass", "2", *pass_args] if use_two else []) + audio + mux
                    check_source(clip)
                    self._run(cmd2, duration, base + (unit * .45 if use_two else 0), unit * (.55 if use_two else 1),
                              idx + 1, total, "第二遍：生成视频" if use_two else "正在生成视频")
                    if self.cancelled:
                        break
                    check_source(clip)
                    if not target.is_file() or target.stat().st_size == 0:
                        raise RuntimeError(f"未生成有效文件（缺失或为空），未保存：{out.name}")
                    if clip.original_stat is not None:
                        current = out.lstat()
                        if not same_file_version(current, clip.original_stat) or current.st_nlink != 1:
                            raise RuntimeError(f"预检后目标文件已变化，请重新预检：{out}")
                        target.replace(out)
                    elif os.name == "nt":
                        target.rename(out)  # Windows rename refuses existing destinations.
                    else:
                        try:
                            os.link(target, out)
                        except OSError as e:
                            if e.errno not in {errno.EPERM, errno.ENOTSUP, errno.ENOSYS}:
                                raise
                            if not sys.platform.startswith("linux"):
                                raise OSError("此文件系统不支持安全保存，请更换输出目录") from e
                            if self.cancelled:
                                break
                            check_source(clip)
                            rename_new_linux(target, out)
            self.events.put(("done", self.cancelled))
        except Exception as e: self.events.put(("error", str(e)))

    def _poll(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "progress":
                    percent, file_no, total, stage, stage_percent, speed = value
                    self.progress.set(percent)
                    elapsed = max(0, time.monotonic() - self.started_at)
                    eta = elapsed * (100 - percent) / percent if percent > 0.1 else 0
                    speed_text = f" · 速度 {speed}" if speed and speed != "N/A" else ""
                    eta_text = self._clock(eta) if percent > 0.1 else "计算中"
                    self.progress_text.set(
                        f"总进度 {percent:.1f}% · 文件 {file_no}/{total} · {stage} {stage_percent:.0f}%"
                        f"{speed_text} · 已用 {self._clock(elapsed)} · 约剩 {eta_text}"
                    )
                elif kind == "status": self.status.set(value)
                elif kind == "done":
                    self.running = False; self.start_btn.configure(state="normal"); self.cancel_btn.configure(state="disabled")
                    self.status.set("已取消" if value else "转换完成")
                    self.progress_text.set("转换已取消" if value else f"总进度 100% · 全部 {self.batch_count} 个文件已完成")
                    if not value:
                        self.progress.set(100)
                        if messagebox.askyesno("转换完成", f"视频已保存到：\n{self.batch_folder}\n\n现在打开输出文件夹吗？"):
                            self._open_out(self.batch_folder)
                elif kind == "error":
                    self.running = False; self.start_btn.configure(state="normal"); self.cancel_btn.configure(state="disabled")
                    self.status.set("转换失败"); messagebox.showerror("转换失败", value)
                    self.progress_text.set("转换失败，请查看提示")
        except queue.Empty: pass
        self.after(100, self._poll)

    @staticmethod
    def _clock(seconds: float) -> str:
        seconds = max(0, int(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"

    def _cancel(self) -> None:
        self.cancelled = True; self.status.set("正在取消…")
        if self.proc and self.proc.poll() is None: self.proc.terminate()

    def _close(self) -> None:
        if self.running and not messagebox.askyesno("退出", "转换仍在进行，确定退出吗？"): return
        self._cancel(); self.destroy()


def cli() -> int:
    """无图形环境时提供可用的 E72 均衡转换后备。"""
    import argparse
    parser = argparse.ArgumentParser(description="诺基亚 E72 视频转换器")
    parser.add_argument("inputs", nargs="+", help="输入视频")
    parser.add_argument("-o", "--output-dir", default="Nokia", help="输出目录")
    parser.add_argument("-q", "--quality", choices=["tiny", "small", "balanced", "high", "best"], default="balanced")
    args = parser.parse_args()
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        print("找不到 FFmpeg。请安装 FFmpeg，或将 ffmpeg.exe 放在程序目录。", file=sys.stderr)
        return 2
    rates = {"tiny": (230, 48), "small": (320, 56), "balanced": (420, 64), "high": (570, 72), "best": (735, 83)}
    vb, ab = rates[args.quality]; outdir = Path(args.output_dir); outdir.mkdir(parents=True, exist_ok=True)
    for name in args.inputs:
        src = Path(name); out = outdir / f"{src.stem}_NOKIA.mp4"
        cmd = [ffmpeg, "-hide_banner", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
               "-vf", "scale=320:240:force_original_aspect_ratio=decrease,pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1",
               "-r", "25", "-pix_fmt", "yuv420p", "-c:v", "mpeg4", "-profile:v", "0", "-level", "3",
               "-bf", "0", "-g", "50", "-b:v", f"{vb}k", "-maxrate", f"{vb}k", "-bufsize", f"{vb*2}k",
               "-c:a", "aac", "-profile:a", "aac_low", "-b:a", f"{ab}k", "-ar", "44100", "-ac", "2",
               "-movflags", "+faststart", str(out)]
        print(f"转换：{src} -> {out}")
        if subprocess.run(cmd).returncode: return 1
    return 0


if __name__ == "__main__":
    if tk is None:
        import sys
        if len(sys.argv) == 1:
            print("缺少 Tk 图形库。Fedora 请安装 python3-tkinter；也可使用命令行：\n"
                  "python3 nokia_video_converter.py 视频.mp4 -o 输出目录", file=sys.stderr)
            raise SystemExit(2)
        raise SystemExit(cli())
    NokiaConverter().mainloop()
