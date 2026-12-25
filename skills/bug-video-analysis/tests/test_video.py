"""Run with python -B -m unittest discover -s tests on the analysis host."""

import argparse
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import analyze_video as analyzer
import media
import migrate_watch
import run_mini


class Migration(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name).resolve()
        self.watch = self.home / ".agents/skills/watch"
        (self.watch / "scripts").mkdir(parents=True)
        (self.watch / "scripts/watch.py").touch()
        (self.watch / "SKILL.md").write_text(
            "---\nname: watch\nrepository: https://github.com/bradautomates/claude-video\n---\n"
        )
        self.link = self.home / ".claude/skills/watch"
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to("../../.agents/skills/watch")

    def run_migration(self, apply):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            migrate_watch.migrate(self.home, apply)
        return log.getvalue()

    def test_preview_archive_and_repeat(self):
        self.assertIn("已识别", self.run_migration(False))
        self.assertTrue(self.link.is_dir())
        self.assertFalse((self.home / ".local").exists())
        self.run_migration(True)
        self.assertFalse(self.watch.exists())
        self.assertFalse(self.link.is_symlink())
        copies = list((self.home / ".local").glob("share/bug-video-analysis/backups/*"))
        self.assertEqual(len(copies), 1)
        self.assertTrue((copies[0] / ".claude/skills/watch/scripts/watch.py").is_file())
        self.assertEqual(self.run_migration(True), "")

    def test_unrelated_skill_is_untouched(self):
        (self.watch / "SKILL.md").write_text("---\nname: watch\n---\n")
        self.run_migration(True)
        self.assertTrue(self.link.is_dir())
        self.assertTrue(self.watch.is_dir())

    def test_external_link_target_is_untouched(self):
        target = self.home / "elsewhere"
        self.watch.rename(target)
        self.watch.symlink_to(target)
        self.run_migration(True)
        self.assertTrue((target / "scripts/watch.py").exists())
        self.assertFalse(self.watch.is_symlink())

    def automatic(self):
        with (
            patch.object(Path, "home", return_value=self.home),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            migrate_watch.after_success()
        return log.getvalue()

    def test_automatic_notifies_once_and_skips_independent_copies(self):
        alias = self.home / ".hermes/skills/watch"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.watch)
        other = self.home / ".codex/skills/watch"
        shutil.copytree(self.watch, other)
        message = self.automatic()
        self.assertEqual(len(message.splitlines()), 1)
        self.assertIn("移除 3 个", message)
        self.assertIn("备份", message)
        self.assertTrue(other.is_dir())
        self.assertFalse(alias.is_symlink())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(self.watch.exists())
        self.assertEqual(self.automatic(), "")

    def test_denied_move_restores_alias_and_preserves_report(self):
        rename = Path.rename

        def deny_primary(path, target):
            if path == self.watch:
                raise PermissionError("test")
            return rename(path, target)

        with patch.object(Path, "rename", deny_primary):
            self.assertIn("未完成迁移", self.automatic())
        self.assertTrue(self.link.is_symlink())
        self.assertTrue(self.link.is_dir())
        self.assertTrue(self.watch.is_dir())

    def test_mini_migrates_only_on_client_after_download(self):
        profile = self.home / ".config/bug-video-analysis/mini.json"
        profile.parent.mkdir(parents=True)
        profile.write_text('{"host":"mini","port":22,"root":"/root","runtime":"/opt/video","workdir":"/"}')
        output = self.home / "report"
        argv = [
            "run_mini.py",
            "https://example.invalid/video.mp4",
            "--output",
            str(output),
            "--migrate-watch",
        ]

        def transport(cmd, **kwargs):
            self.assertTrue(self.watch.is_dir())
            if cmd[0] == "ssh" and kwargs["input"]:
                self.assertNotIn("--migrate-watch", kwargs["input"])
            if cmd[0] == "rsync":
                (output / "report.json").write_text("{}")
                (output / "report.html").touch()

        with (
            patch.object(Path, "home", return_value=self.home),
            patch.object(sys, "argv", argv),
            patch.object(run_mini.os, "chdir"),
            patch.object(run_mini.sp, "run", side_effect=transport),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            run_mini.main()
        self.assertIn("移除 2 个", log.getvalue())
        self.assertTrue((output / "report.html").exists())
        self.assertFalse(self.watch.exists())

    def test_failed_analysis_does_not_migrate(self):
        argv = [
            "analyze_video.py",
            str(self.home / "missing.mp4"),
            "--output",
            str(self.home / "report"),
            "--migrate-watch",
        ]
        with (
            patch.object(Path, "home", return_value=self.home),
            patch.object(sys, "argv", argv),
            self.assertRaises(FileNotFoundError),
        ):
            analyzer.main()
        self.assertTrue(self.link.is_dir())


class Analysis(unittest.TestCase):
    def options(self, *flags):
        parser = argparse.ArgumentParser()
        media.add_options(parser)
        return parser.parse_args(["input.mp4", *flags])

    def test_default_never_calls_speech(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(media.sp, "check_output", return_value=b'{"streams":[{"codec_type":"audio"}]}'),
            patch.object(media, "speech") as speech,
        ):
            _, cues = media.extract(Path(folder) / "input.mp4", self.options(), 0, 0, 500, [])
            self.assertFalse(cues)
            speech.assert_not_called()

    def test_missing_whisper_is_optional(self):
        with tempfile.NamedTemporaryFile() as model, patch.dict(sys.modules, {"pywhispercpp.model": None}):
            notes = []
            args = self.options("--text", "auto", "--model", model.name)
            self.assertEqual(media.speech(None, args, 0, 0, 500, notes), [])
            self.assertIn("pywhispercpp", str(notes))

    def test_vfr_flash_uses_source_timestamps(self):
        frames = np.full((60, 60, 60, 3), 73, dtype=np.uint8)
        frames[15] = 255
        t = np.arange(60) * 16.7
        t[16:] += 9
        events, _ = analyzer.detect(frames, t, t[-1] + 16.7, analyzer.change(frames), np.arange(60))
        self.assertEqual([(e["type"], e["first"], e["last"]) for e in events], [("flash", 15, 15)])
        self.assertEqual(events[0]["end_ms"], round(t[16]))
