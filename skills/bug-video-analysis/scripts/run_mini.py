"""Run in the configured Mac mini workspace. Transfer only one job, not a directory of recordings."""

import argparse
import json
import os
import re
import shlex
import subprocess as sp
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import media


def main():
    """Run an isolated video analysis on the configured Mac mini and retrieve the report locally."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    media.add_options(parser)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--mode", choices=["overview", "detect", "inspect"], default="detect")
    for flag in ("start", "end", "roi", "anchor", "timestamps", "max-frames"):
        parser.add_argument("--" + flag)
    args = parser.parse_args()
    profile = Path.home() / ".config/bug-video-analysis/mini.json"
    if not profile.is_file():
        parser.error("未配置 Mac mini，请查看 references/runtime.md")
    cfg = json.loads(profile.read_text())
    host, root, env = cfg["host"], cfg["root"], cfg["runtime"]
    port = str(int(cfg["port"]))
    scripts = [HERE / "analyze_video.py", HERE / "media.py"]
    job = env + "/jobs/" + uuid.uuid4().hex
    output = args.output.expanduser().resolve()
    url = media.is_url(args.video)
    remote = args.video
    sub = args.subtitle if args.text in ("auto", "captions") else None
    if not url:
        path = Path(args.video).expanduser().resolve(strict=True)
        if not path.is_file():
            parser.error("请提供一个视频文件")
        ext = path.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", path.suffix) else ".bin"
        remote = "report/media/input" + ext
        if not sub and args.text in ("auto", "captions"):
            sub = next(iter(media.sidecars(path, args.language)), None)
    if sub:
        sub = sub.expanduser().resolve(strict=True)
        if sub.suffix.lower() not in (".srt", ".vtt", ".ass", ".ssa") or not sub.is_file():
            parser.error("字幕须为本地 SRT、VTT、ASS 或 SSA 文件")
    cli = [remote, "--output", "report", "--model", str(args.model or env + "/models/ggml-tiny.bin")]
    for name in ("mode", "text", "language", "start", "end", "roi", "anchor", "timestamps", "max_frames"):
        value = getattr(args, name)
        if value is not None:
            cli.append("--" + name.replace("_", "-") + "=" + value)
    if sub:
        cli.extend(["--subtitle", "subtitle" + sub.suffix.lower()])
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    os.chdir(Path(cfg["workdir"]).expanduser())
    q = shlex.quote

    def ssh(cmd, data=""):
        sp.run(
            ["ssh", "-p", port, host, "cd " + q(root) + " && umask 077 && " + cmd],
            input=data,
            text=True,
            check=True,
        )

    def send(files, target):
        sp.run(["scp", "-q", "-P", port, *files, host + ":" + job + "/" + target], check=True)

    ssh("mkdir -p " + q(env + "/jobs") + " && mkdir " + q(job))
    try:
        send(scripts, "")
        if not url:
            ssh("mkdir -p " + q(job + "/report/media"))
            send([path], remote)
        if sub:
            send([sub], cli[-1])
        # URLs and user-controlled CLI options stay off the SSH command line.
        code = "import sys,json,runpy;sys.argv=['analyze_video.py']+json.load(sys.stdin);runpy.run_path(sys.argv[0],run_name='__main__')"
        ssh(
            "cd "
            + q(job)
            + " && export PATH="
            + q(env + "/runtime/bin")
            + ':"$PATH" && python -B -c '
            + q(code),
            json.dumps(cli),
        )
        exclude = [] if url else ["--exclude", "/media/input" + ext]
        sp.run(
            [
                "rsync",
                "-rt",
                *exclude,
                "-e",
                "ssh -p " + port,
                host + ":" + job + "/report/",
                str(output) + "/",
            ],
            check=True,
        )
        if not url:
            (output / "media" / ("input" + ext)).symlink_to(path)
        print(output / "report.html")
    finally:
        ssh(q(env + "/runtime/bin/python") + " -IB -c " + q("import shutil;shutil.rmtree(" + repr(job) + ")"))

    if args.migrate_watch:
        from migrate_watch import after_success

        after_success()


if __name__ == "__main__":
    main()
