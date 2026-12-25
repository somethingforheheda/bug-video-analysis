"""Authorized URL input, timed text and offline speech for bug-video-analysis."""

import json
import os
import re
import subprocess as sp
from pathlib import Path
from urllib.parse import urlsplit


def add_options(parser):
    """Register video input, text extraction and optional migration arguments on the CLI parser."""
    parser.add_argument(
        "--migrate-watch",
        action="store_true",
        help="报告成功交付后备份并移除本机旧版 watch 全局入口",
    )
    parser.add_argument("video", help="video file or authorized HTTP(S) URL")
    parser.add_argument(
        "--text",
        choices=["off", "auto", "captions", "speech"],
        default="captions",
        help="默认只提取现有字幕，auto/speech 可选离线转写",
    )
    parser.add_argument("--subtitle", type=Path, help="explicit SRT/VTT/ASS file")
    parser.add_argument("--language", default="zh", help="Whisper language code or auto")
    parser.add_argument("--model", type=Path, default=os.getenv("BUG_VIDEO_MODEL"))


def is_url(source):
    """Distinguish local paths from HTTP(S) URLs and reject unsupported schemes or embedded credentials."""
    url = urlsplit(source)
    if not url.scheme:
        return False
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ValueError("仅支持本地文件或无内嵌账号的 HTTP(S) 链接")
    return True


def resolve_video(args, output):
    """Return the resolved local video path, downloading a single URL into the report directory if needed."""
    if not is_url(args.video):
        return Path(args.video).expanduser().resolve(strict=True)
    folder = output.resolve() / "media"
    folder.mkdir(parents=True)
    cmd = [
        "yt-dlp",
        "--ignore-config",
        "--no-playlist",
        "--no-cache-dir",
        "--no-progress",
        "--restrict-filenames",
        "--max-downloads",
        "1",
        "-o",
        "input.%(ext)s",
        "--format",
        "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "--merge-output-format",
        "mp4",
        "--print",
        "after_move:filepath",
        "--batch-file",
        "-",
    ]
    subs = []
    if args.text in ("auto", "captions") and not args.subtitle:
        langs = ["zh", "en"] if args.language == "auto" else [args.language, "zh", "en"]
        subs = [
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            ",".join(dict.fromkeys(re.escape(x) + ".*" for x in langs)),
            "--sub-format",
            "vtt/srt/best",
        ]
    if "\n" in args.video or "\r" in args.video:
        raise ValueError("请只提供一个链接")
    for flags in [subs, []] if subs else [[]]:
        proc = sp.run(
            cmd + flags, check=False, cwd=folder, text=True, input=args.video + "\n", capture_output=True
        )
        for line in proc.stdout.splitlines():
            file = Path(line).resolve()
            if file.parent == folder and file.is_file():
                return file
    raise RuntimeError("下载失败，请检查授权、地址和 yt-dlp 支持情况，或提供本地视频")


def sidecars(path, lang):
    """List matching sidecar subtitles, preferring the exact stem and then the requested language."""
    # Only accept exact stem or a language suffix, not another clip with a common prefix.
    candidates = []
    for f in path.parent.iterdir():
        if f.suffix.lower() not in (".srt", ".vtt", ".ass", ".ssa") or not f.is_file():
            continue
        suffix = f.stem[len(path.stem) :]
        if f.stem.startswith(path.stem) and (
            not suffix or re.fullmatch(r"\.[a-zA-Z]{2,3}([-_][\w-]+)?", suffix)
        ):
            priority = 0 if not suffix else 1 if suffix.lower().startswith("." + lang) else 2
            candidates.append((priority, f))
    return [f for _, f in sorted(candidates)]


def stamp(ms):
    """Format elapsed milliseconds as an SRT timestamp."""
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def parse_srt(data, offset):
    """Yield SRT cues as start and end milliseconds relative to the supplied offset, followed by text."""

    def ms(v):
        h, m, s, frac = map(int, re.split("[:,]", v))
        return ((h * 60 + m) * 60 + s) * 1000 + frac - offset

    for block in re.split(r"\n\s*\n", data.replace("\r", "").strip()):
        lines = block.splitlines()
        if len(lines) < 3 or " --> " not in lines[1]:
            continue
        start, end = lines[1].split(" --> ")
        text = re.sub(r"</?[ibu]>|</?font[^>]*>|\{\\[^}]*\}", "", "\n".join(lines[2:])).strip()
        if text:
            yield ms(start), ms(end.split()[0]), text


def clip(cues, lo, hi):
    """Keep nonempty cues overlapping the selected interval and clamp their times to its bounds."""
    return [
        {"start_ms": max(lo, a), "end_ms": min(hi, b), "text": t}
        for a, b, t in cues
        if max(lo, a) < min(hi, b) and t.strip()
    ]


def speech(path, args, base, lo, hi, notes):
    """Transcribe the selected audio locally and return cues aligned to the video timeline."""
    import numpy as np

    if not args.model or not args.model.is_file():
        notes.append("缺少本地 Whisper 模型，未进行语音识别。")
        return []
    try:
        from pywhispercpp.model import Model
    except ImportError:
        notes.append("未安装 pywhispercpp，已跳过语音转写。")
        return []
    # Decode relative to the first displayed video PTS. Insert silence for delayed audio.
    start = (base + lo) / 1000
    af = f"atrim=start={start}:end={(base + hi) / 1000},asetpts=PTS-({start})/TB,aresample=16000:async=1:first_pts=0"
    audio = ffmpeg(path, "0:a:0", "-af", af, "-ac", "1", "-f", "f32le")
    pcm = np.frombuffer(audio, dtype="<f4").copy()
    if not pcm.size or np.max(np.abs(pcm)) < 0.001:
        notes.append("区间内无有效音频。")
        return []
    model = Model(
        str(args.model.resolve(strict=True)),
        n_threads=4,
        context_params={"use_gpu": False},
        redirect_whispercpp_logs_to=None,
        print_progress=False,
        print_realtime=False,
    )
    segments = model.transcribe(pcm, language=args.language)
    return clip(((lo + s.t0 * 10, lo + s.t1 * 10, s.text.strip()) for s in segments), lo, hi)


def ffmpeg(path, stream, *options):
    """Return FFmpeg output bytes for one local stream while preserving source timestamps."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-copyts",
        "-i",
        str(path),
        "-map",
        stream,
        *options,
        "pipe:1",
    ]
    return sp.run(cmd, capture_output=True, check=True).stdout


def extract(path, args, base, lo, hi, notes):
    """Return the text source and timed cues for the selected interval according to the requested mode."""
    streams = json.loads(
        sp.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-show_entries",
                "stream=index,codec_type:stream_tags=language",
                "-of",
                "json",
                str(path),
            ]
        )
    )["streams"]
    if args.text != "speech":
        preferred = {"zh": ("zho", "chi"), "en": ("eng",)}.get(args.language, ())

        def rank(s):
            lang = s.get("tags", {}).get("language", "")
            return not (lang.startswith(args.language) or lang in preferred)

        subs = sorted((s for s in streams if s["codec_type"] == "subtitle"), key=rank)
        external = [args.subtitle.resolve(strict=True)] if args.subtitle else sidecars(path, args.language)
        label = "网站字幕" if is_url(args.video) and not args.subtitle else "外挂字幕"
        inputs = [(f, "0:s:0", 0, label) for f in external]
        if not args.subtitle:
            inputs += [(path, "0:" + str(s["index"]), base, "内嵌字幕") for s in subs]
        for f, stream, offset, source in inputs:
            try:
                data = ffmpeg(f, stream, "-f", "srt").decode("utf-8-sig")
                cues = clip(parse_srt(data, offset), lo, hi)
            except (sp.CalledProcessError, ValueError):
                notes.append(source + "解析失败，可能为图像字幕。")
                continue
            if cues:
                return source, cues
        notes.append("选中区间没有可用文字字幕。")
        if args.text == "captions":
            return "无", []
    if not any(s["codec_type"] == "audio" for s in streams):
        notes.append("视频无音轨。")
        return "无", []
    cues = speech(path, args, base, lo, hi, notes)
    if not cues:
        return "无", []
    notes.append("语音由本地模型识别，文字和分段时间需核实。")
    return "本地 Whisper", cues


def text_track(output, path, args, first_pts, stop):
    """Write available subtitle and text files and return the cues, source and diagnostic notes."""
    notes = []
    if args.text == "off":
        return {"source": "关闭", "cues": [], "notes": []}
    lo, hi = round(args.start * 1000), round(min(args.end * 1000, stop))
    try:
        source, cues = extract(path, args, round(first_pts * 1000), lo, hi, notes)
    except (OSError, ImportError, sp.SubprocessError, RuntimeError, ValueError) as err:
        notes.append(f"文字轨处理失败（{type(err).__name__}），保留画面分析。")
        source, cues = "失败", []
    if cues:
        blocks, lines = [], []
        for i, c in enumerate(cues, 1):
            a, b, t = stamp(c["start_ms"]), stamp(c["end_ms"]), c["text"]
            blocks.append(f"{i}\n{a} --> {b}\n{t}\n")
            lines.append(f"[{a}] {t}\n")
        (output / "transcript.srt").write_text("\n".join(blocks), encoding="utf8")
        (output / "transcript.txt").write_text("".join(lines), encoding="utf8")
    return {"source": source, "cues": cues, "notes": notes}
