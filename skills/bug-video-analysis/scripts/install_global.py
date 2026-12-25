"""Install this downloaded skill for the current user after confirmation."""

import argparse
import shutil
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent


def install(home, source=SOURCE):
    """Copy the complete skill without replacing existing installations or dangling links."""
    dest = home / ".agents/skills/bug-video-analysis"
    alias = home / ".claude/skills/bug-video-analysis"
    for item in ("SKILL.md", "scripts/analyze_video.py", "scripts/media.py", "requirements.txt"):
        if not (source / item).is_file():
            raise FileNotFoundError(f"下载不完整，缺少 {item}")
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"已存在 {dest}，未覆盖。")
    link_claude = (home / ".claude").is_dir() and alias.parent.resolve() != dest.parent.resolve()
    if link_claude and (alias.exists() or alias.is_symlink()):
        raise FileExistsError(f"已存在 {alias}，未覆盖。")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    if link_claude:
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(dest, target_is_directory=True)
    return dest


def main():
    """Prompt once in a terminal or accept a choice already made in chat."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yes", action="store_true", help="用户已在对话中选择全局安装")
    args = parser.parse_args()
    if not args.yes:
        answer = input("安装到当前用户的全局 Skills 目录，供其他项目复用？[y/N] ")
        if answer.strip().lower() not in ("y", "yes", "是"):
            print("仅本次使用，未修改全局目录。")
            return
    try:
        dest = install(Path.home())
    except OSError as exc:
        parser.exit(1, f"安装未完成：{exc}\n")
    print(f"已安装到 {dest}。当前会话可直接读取 SKILL.md，新会话可自动发现。")


if __name__ == "__main__":
    main()
