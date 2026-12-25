"""Archive recognized claude-video entries outside Skill discovery. Never delete their contents."""

import argparse
import re
import tempfile
from pathlib import Path

GLOBAL_ROOTS = (".agents/skills", ".claude/skills")
OTHER_ROOTS = (".codex/skills", ".comate/skills", ".hermes/skills", ".openmausbot/imported-skills")


def is_legacy(folder):
    """Check the script and manifest for the original claude-video watch skill."""
    manifest = folder / "SKILL.md"
    if not manifest.is_file() or not (folder / "scripts/watch.py").is_file():
        return False
    header = manifest.read_text(encoding="utf8", errors="replace").split("---", 2)
    if len(header) != 3 or header[0].strip():
        return False
    return bool(
        re.search(r"""^name:\s*['"]?watch['"]?\s*$""", header[1], re.MULTILINE)
        and re.search(
            r"""^(?:homepage|repository):\s*['"]?https://github\.com/bradautomates/claude-video/?['"]?\s*$""",
            header[1],
            re.MULTILINE,
        )
    )


def migrate(home, apply=False, *, automatic=False):
    """Preview or archive recognized watch entries, restoring moved entries if a move fails."""
    found = []
    for root in GLOBAL_ROOTS + OTHER_ROOTS:
        folder = home / root / "watch"
        # Leave independent copies in other apps alone.
        if automatic and root in OTHER_ROOTS and (not folder.is_symlink() or folder.resolve() not in found):
            continue
        if not folder.exists() and not folder.is_symlink():
            continue
        if folder.parent.resolve() != folder.parent or not is_legacy(folder):
            if not automatic:
                print("保留未识别或重定向的安装目录", folder)
            continue
        found.append(folder)
    if not found or not apply:
        for folder in found:
            print("已识别旧版", folder)
        return

    base = home / ".local/share/bug-video-analysis/backups"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(dir=base, prefix="watch-"))
    moved = []
    try:
        for folder in sorted(found, key=lambda p: not p.is_symlink()):
            target = backup / folder.relative_to(home)
            target.parent.mkdir(parents=True, exist_ok=True)
            folder.rename(target)
            moved.append((folder, target))
    except OSError:
        for folder, target in reversed(moved):
            target.rename(folder)
        raise
    print(f"已切换至全局 bug-video-analysis，移除 {len(moved)} 个全局 watch 入口。备份位于 {backup}")


def after_success():
    """Run only on the invoking workstation, after the new report is available."""
    try:
        migrate(Path.home().resolve(), apply=True, automatic=True)
    except (OSError, RuntimeError) as exc:
        print(f"录屏报告已生成，旧版 watch 未完成迁移（{exc}）。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="备份并移除当前用户已识别的旧版入口")
    migrate(Path.home().resolve(), parser.parse_args().apply)
