"""Offline regression tests for the GUI conversion plan. Run with python -m unittest."""
import errno
import os
import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import nokia_video_converter as converter


class BatchProtectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "clip.mp4"
        self.source.write_bytes(b"source")
        self.output = self.folder / "clip_NOKIA.mp4"
        self.app = object.__new__(converter.NokiaConverter)
        self.app.events = queue.Queue()
        self.app.ffmpeg = "ffmpeg"
        self.app.cancelled = False

    def inspect(self, change_at=None):
        clip = converter.plan_outputs([self.source], self.folder, "mpeg4", True)[0]

        def probe(command, **kwargs):
            if command[0] == change_at:
                self.source.write_bytes(b"changed during inspection")
            return subprocess.CompletedProcess(
                command, 0, stdout=b'{"streams":[{"codec_type":"video"}],"format":{"duration":"2"}}',
                stderr=b"[Parsed_showinfo_4 @ 0] n: 0 s:320x180 ",
            )

        with patch.object(subprocess, "run", side_effect=probe):
            converter.inspect_clip(clip, "ffprobe", "ffmpeg", "scale=320:180", 500, 64)
        return clip

    def convert(self, clip, two_pass=False):
        self.app._worker([clip], [], [], two_pass)
        self.assertFalse(list(self.folder.glob(".nokia-*")))
        return list(self.app.events.queue)[-1]

    def test_missing_or_empty_output_preserves_original(self):
        self.output.write_bytes(b"previous")
        clip = self.inspect()
        for empty in (False, True):
            with self.subTest(empty=empty):
                def run(command, *args):
                    if empty:
                        Path(command[-1]).touch()

                self.app._run = run
                kind, reason = self.convert(clip)
                self.assertEqual(kind, "error")
                self.assertIn("缺失或为空", reason)
                self.assertEqual(self.output.read_bytes(), b"previous")

    def test_s40_default_and_manual_settings(self):
        app = self.app
        app.applied_device = None
        app.note = Mock()
        app._refresh = Mock()
        for field in ("device", "quality", "size", "scale_mode", "codec", "fps", "audio_rate", "vbitrate", "abitrate"):
            var = Mock()
            var.set.side_effect = lambda value, var=var: setattr(var.get, "return_value", value)
            setattr(app, field, var)
        regular = next(iter(converter.DEVICES))
        s40 = next(name for name, d in converter.DEVICES.items() if d.codec == "h263")
        app.quality.set("均衡（推荐）")
        app.device.set(regular)
        app.scale_mode.set(converter.SCALE_MODES[2])
        app._apply_preset()
        app.device.set(s40)
        app._apply_preset()
        self.assertEqual((app.size.get(), app.scale_mode.get()), ("176x144", converter.SCALE_MODES[4]))
        app.size.set("352x288")
        app.scale_mode.set(converter.SCALE_MODES[5])
        app.quality.set("高质量")
        app._apply_preset()
        self.assertEqual((app.size.get(), app.scale_mode.get()), ("352x288", converter.SCALE_MODES[5]))
        self.assertEqual(app.vbitrate.get(), "297")
        app.device.set(regular)
        app._apply_preset()
        self.assertEqual((app.size.get(), app.scale_mode.get()), ("320x240", converter.SCALE_MODES[2]))

    def test_unsupported_s40_preview(self):
        clip = converter.plan_outputs([self.source], self.folder, "h263", False)[0]
        metadata = Mock(returncode=0, stdout=b'{"streams":[{"codec_type":"video"}],"format":{"duration":"2"}}')
        frame = Mock(returncode=0, stderr=b"[Parsed_showinfo_4 @ 0] n: 0 s:320x240 ")
        with patch.object(subprocess, "run", side_effect=[metadata, frame]), self.assertRaisesRegex(ValueError, "H.263"):
            converter.inspect_clip(clip, "ffprobe", "ffmpeg", "scale=320:240", 220, 48)
        self.assertFalse(clip.output.exists())

    def test_reject_changes_during_inspection(self):
        for tool in ("ffprobe", "ffmpeg"):
            with self.subTest(tool=tool), self.assertRaisesRegex(ValueError, "重新预检"):
                self.source.write_bytes(b"source")
                self.inspect(tool)

    def test_source_replaced_at_each_pass_boundary(self):
        self.output.write_bytes(b"original")
        for stage in (0, 1, 2):
            with self.subTest(stage=stage):
                clip = self.inspect()
                calls = []

                def replace():
                    # Same size and modification time, different file identity.
                    other = self.folder / "other.mp4"
                    other.write_bytes(b"second")
                    stamp = self.source.stat().st_mtime_ns
                    os.utime(other, ns=(stamp, stamp))
                    other.replace(self.source)

                def run(command, *args):
                    calls.append(command)
                    if len(calls) == 2:
                        Path(command[-1]).write_bytes(b"converted")
                    if stage == len(calls):
                        replace()

                self.app._run = run
                if stage == 0:
                    replace()
                kind, reason = self.convert(clip, two_pass=True)
                self.assertEqual(kind, "error")
                self.assertIn("重新预检", reason)
                self.assertEqual(len(calls), stage)
                self.assertEqual(self.output.read_bytes(), b"original")

    def test_no_hard_links(self):
        clip = self.inspect()

        def run(command, *args):
            Path(command[-1]).write_bytes(b"encoded")

        self.app._run = run
        for problem in ("cancel", "full", "occupied"):
            with self.subTest(problem=problem):
                self.app.cancelled = False

                def link(*args):
                    if problem == "cancel":
                        self.app.cancelled = True
                    if problem == "occupied":
                        self.output.write_bytes(b"another writer")
                    raise OSError(errno.EPERM, "no hard links")

                code = errno.EEXIST if problem == "occupied" else errno.ENOSPC
                libc = Mock()
                libc.renameat2.return_value = -1
                with (patch.object(converter, "os", Mock(wraps=os, name="posix", link=link)) as system,
                      patch.object(sys, "platform", "linux"),
                      patch("ctypes.CDLL", return_value=libc), patch("ctypes.get_errno", return_value=code)):
                    system.name = "posix"
                    system.path = os.path
                    kind, result = self.convert(clip)
                if problem == "cancel":
                    self.assertEqual((kind, result), ("done", True))
                    libc.renameat2.assert_not_called()
                else:
                    self.assertEqual(kind, "error")
                    libc.renameat2.assert_called_once()
                    self.assertEqual(libc.renameat2.call_args.args[-1], 1)
                if problem == "occupied":
                    self.assertEqual(self.output.read_bytes(), b"another writer")
                else:
                    self.assertFalse(self.output.exists())

    def test_linux_rename_arguments(self):
        libc = Mock()
        libc.renameat2.return_value = 0
        with patch("ctypes.CDLL", return_value=libc):
            converter.rename_new_linux(self.source, self.output)
        libc.renameat2.assert_called_once_with(-100, os.fsencode(self.source), -100, os.fsencode(self.output), 1)

    def test_publish_new_file_and_refuse_late_conflict(self):
        clip = self.inspect()

        def run(command, *args):
            Path(command[-1]).write_bytes(b"encoded")

        self.app._run = run
        self.assertEqual(self.convert(clip), ("done", False))
        self.assertEqual(self.output.read_bytes(), b"encoded")
        self.output.write_bytes(b"new owner")
        self.assertEqual(self.convert(clip)[0], "error")
        self.assertEqual(self.output.read_bytes(), b"new owner")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux renameat2")
    def test_linux_publish_is_exclusive(self):
        try:
            converter.rename_new_linux(self.source, self.output)
        except OSError as e:
            # Some mounted Windows shares lack RENAME_NOREPLACE. The source must remain in place.
            self.assertIn(e.errno, {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP})
            self.assertFalse(self.output.exists())
            self.assertEqual(self.source.read_bytes(), b"source")
            self.assertIn("安全改名", str(e))
            return
        self.source.write_bytes(b"new")
        with self.assertRaises(FileExistsError):
            converter.rename_new_linux(self.source, self.output)
        self.assertEqual(self.output.read_bytes(), b"source")
