"""Check installation in a temporary home without touching user settings."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_global


class InstallGlobal(unittest.TestCase):
    """Exercise explicit consent, shared discovery and conflict handling."""

    def setUp(self):
        """Prepare an empty user directory."""
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name).resolve()
        self.alias = self.home / ".claude/skills/bug-video-analysis"

    def test_decline(self):
        """Declining the prompt leaves the entire home unchanged."""
        with (
            patch.object(sys, "argv", ["install_global.py"]),
            patch.object(Path, "home", return_value=self.home),
            patch("builtins.input", return_value="n"),
        ):
            install_global.main()
        self.assertFalse(list(self.home.iterdir()))

    def test_install(self):
        """Both discovery paths resolve to the same complete copy."""
        self.alias.parent.mkdir(parents=True)
        dest = install_global.install(self.home)
        self.assertTrue((dest / "scripts/media.py").is_file())
        self.assertTrue((dest / "SKILL.md").samefile(self.alias / "SKILL.md"))
        with self.assertRaises(FileExistsError):
            install_global.install(self.home)

    def test_collision(self):
        """A pre-existing alias must be preserved."""
        self.alias.parent.mkdir(parents=True)
        self.alias.symlink_to("missing")
        with self.assertRaises(FileExistsError):
            install_global.install(self.home)
        self.assertTrue(self.alias.is_symlink())
        self.assertFalse((self.home / ".agents").exists())
