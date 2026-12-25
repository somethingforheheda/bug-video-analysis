"""UI recording triage. Python 3.12, NumPy, Pillow, FFmpeg 6+.
Local inference. Zero-based source frames, half-open windows, elapsed presentation time.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import media
import numpy as np
from PIL import Image, ImageDraw


def probe(path):
    """Return stream metadata, frame PTS in seconds, elapsed milliseconds and end time in milliseconds."""
    fields = "frame=best_effort_timestamp_time,pkt_duration_time,duration_time"
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-select_streams",
            "v:0",
            "-show_frames",
            "-show_streams",
            "-show_entries",
            fields,
            "-of",
            "json",
            str(path),
        ],
        check=True,
        stdout=subprocess.PIPE,
    )
    info = json.loads(r.stdout)
    frames = info.get("frames", [])
    if not frames:
        raise ValueError("No decoded frames")
    s = {
        k: v
        for k, v in info["streams"][0].items()
        if k
        in (
            "width",
            "height",
            "codec_name",
            "avg_frame_rate",
            "duration",
            "nb_frames",
            "start_time",
            "side_data_list",
        )
    }
    if any(abs(item.get("rotation", 0)) % 180 == 90 for item in s.get("side_data_list", [])):
        s["width"], s["height"] = s["height"], s["width"]
    raw = np.array([float(f["best_effort_timestamp_time"]) for f in frames])
    if not np.isfinite(raw).all() or (np.diff(raw) < 0).any():
        raise ValueError("Missing or non-monotonic presentation timestamps")
    t = (raw - raw[0]) * 1000
    dt = np.diff(t)
    typical = float(np.median(dt[dt > 0])) if np.any(dt > 0) else 33.333
    last = float(frames[-1].get("duration_time") or frames[-1].get("pkt_duration_time") or 0) * 1000
    if last <= 0:
        last = max(0, float(s.get("duration", 0)) * 1000 - t[-1]) or typical
    return s, raw, t, float(t[-1] + last)


def window(t, start, end):
    """Return frame indices in the half-open interval [start, end) specified in seconds."""
    if not 0 <= start < end:
        raise ValueError("Expected 0 <= start < end")
    ids = np.flatnonzero((t >= start * 1000 - 1e-6) & (t < end * 1000 - 1e-6))
    if not len(ids):
        raise ValueError("No frame in requested interval")
    return ids


def decode(path, ids, roi, size=None):
    """Yield RGB frames for the requested indices, cropped to the ROI and optionally resized."""
    x, y, w, h = roi
    select = (
        f"between(n,{ids[0]},{ids[-1]})"
        if len(ids) == ids[-1] - ids[0] + 1
        else "+".join(f"eq(n,{i})" for i in ids)
    )
    vf = [f"select='{select}'", "format=rgb24", f"crop={w}:{h}:{x}:{y}:exact=1"]
    if size:
        w, h = size
        vf.append(f"scale={w}:{h}:flags=area")
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "file,pipe",
        "-filter_threads",
        "2",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-vf",
        ",".join(vf),
        "-fps_mode",
        "passthrough",
        "-enc_time_base",
        "1:1000000",
        "-frames:v",
        str(len(ids)),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as p:
        for i in ids:
            block = p.stdout.read(w * h * 3)
            if len(block) != w * h * 3:
                raise ValueError(f"Short decode at source frame {i}")
            yield np.frombuffer(block, dtype=np.uint8).reshape(h, w, 3)
        if p.stdout.read(1) or p.wait():
            raise ValueError("Frame count or decoder error")


def grid(delta):
    """Average absolute channel changes in each cell of a 6 by 6 grid, in row-major order."""
    h, w = delta.shape[:2]
    return delta.reshape(6, h // 6, 6, w // 6, 3).mean((1, 3, 4)).ravel()


def diff(a, b):
    """Return absolute channel differences without unsigned pixel wraparound."""
    return np.abs(a.astype(np.int16) - b)


def change(a):
    """Compute per-cell changes from the preceding frame, using zeros for the first frame."""
    d = np.zeros((len(a), 36))
    for i in range(1, len(a)):
        d[i] = grid(diff(a[i], a[i - 1]))
    return d


def regions(cells):
    """Map changed grid cells to region labels and one-based positions in a 3 by 3 grid."""
    rr = sorted({(int(i) // 12) * 3 + (int(i) % 6) // 2 + 1 for i in cells})
    if len(rr) > 7:
        return "全屏", "123456789"
    names = ["左上", "上中", "右上", "左中", "中心", "右中", "左下", "下中", "右下"]
    return "、".join(names[i - 1] for i in rr), "".join(map(str, rr))


def spans(mask):
    """Yield start and exclusive end indices of consecutive true runs in a mask."""
    return zip(
        np.flatnonzero(np.diff(np.r_[False, mask, False].astype(int)) == 1),
        np.flatnonzero(np.diff(np.r_[False, mask, False].astype(int)) == -1),
    )


def components(mask):
    """Four-connected support prevents pooling disjoint changes across the screen."""
    left = set(zip(*np.where(mask)))
    while left:
        seed = min(left)
        left.remove(seed)
        queue = [seed]
        for y, x in queue:
            for v in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if v in left:
                    left.remove(v)
                    queue.append(v)
        yield queue


def nested_pause(e, events):
    """Check whether a flash covers the same region for the entire candidate pause."""
    if e["type"] != "stutter" or not e.get("boxes"):
        return False
    x, y, w, h = e["boxes"][0]
    for flash in events:
        if flash["type"] != "flash" or flash["first"] > e["first"] or flash["last"] < e["last"]:
            continue
        for a, b, c, d in flash.get("boxes", []):
            overlap = max(0, min(x + w, a + c) - max(x, a)) * max(0, min(y + h, b + d) - max(y, b))
            if overlap >= 0.7 * min(w * h, c * d):
                return True
    return False


def localize(a, t, ids, coarse, events):
    """Find paired opposite edges in fixed 6px tiles, then test stability within the pulse."""
    n, H, W = a.shape[:3]
    rows, cols = H // 6, W // 6
    if n < 3 or min(rows, cols) < 3:
        return events

    def reduce(z):
        return z.reshape(rows, 6, cols, 6, 3).mean((1, 3))

    means = np.empty((n, rows, cols, 3), dtype=np.float32)
    for k in range(n):
        means[k] = reduce(a[k])
    delta = np.diff(means, axis=0, prepend=means[:1])
    edge = np.abs(delta).max(axis=3)

    def loc(box):
        x, y, w, h = box
        tiles = [
            r * 6 + c
            for r in range(6)
            for c in range(6)
            if x < (c + 1) * W / 6 and x + w > c * W / 6 and y < (r + 1) * H / 6 and y + h > r * H / 6
        ]
        return regions(tiles)

    def scale_box(b):
        x, y, w, h = b
        return [round(x / W, 5), round(y / H, 5), round(w / W, 5), round(h / H, 5)]

    # A stationary high-contrast boundary can change curvature without much area changing.
    # Compare both ends of the *same* horizontal boundary against its center.
    def boundary(k):
        line = means[k].mean(2)
        mid = line[:, max(1, cols // 5) : cols - cols // 5].mean(1)
        pos = int(np.argmax(np.abs(np.diff(mid)))) + 1
        if pos < 2 or pos > rows - 3 or abs(mid[pos] - mid[pos - 1]) < 60:
            return None
        y = pos * 6
        strip = a[k, y - 6 : y + 6].mean(2)
        level = (mid[pos + 1] + mid[pos - 2]) / 2
        mask = strip > level if mid[pos] > mid[pos - 1] else strip < level
        midrow = mask[:, W // 4 : 3 * W // 4].mean(1) > 0.92
        if not midrow.any():
            return None
        j = int(midrow.argmax())
        if j + 2 >= len(mask):
            return None
        pad = max(2, min(5, W // 60))
        rim = mask[j : j + 2]
        if min(rim[:, pad * 2 : pad * 4].mean(), rim[:, -pad * 4 : -pad * 2].mean()) < 0.8:
            return None
        # Fractional edge coverage on antialiased corners.
        band = strip[j : j + 2]
        plateau = band[:, W // 4 : 3 * W // 4].mean()
        departure = np.clip(
            (plateau - band) / (plateau - mid[pos - 2] if abs(plateau - mid[pos - 2]) > 40 else 255), 0, 1
        )
        return (y - 6 + j, departure[:, :pad].mean(), departure[:, -pad:].mean())

    edges = [boundary(i) for i in range(n)]
    for i in range(2, n - 1):
        q = edges[i - 2 : i + 2]
        if not all(q) or len({b[0] for b in q}) > 1:
            continue
        depths = np.array(q)[:, 1:]
        if (np.min(depths[:2]) >= 0.31 and np.max(depths[2:]) < 0.14) or (
            np.max(depths[:2]) < 0.14 and np.min(depths[2:]) >= 0.35
        ):
            y = q[1][0]
            pair = [(0, y - 6, 12, 12), (W - 12, y - 6, 12, 12)]
            cells = "".join(sorted(set("".join(loc(z)[1] for z in pair))))
            events.append(
                {
                    "type": "layout",
                    "first": int(ids[i]),
                    "last": int(ids[i]),
                    "peak": int(ids[i]),
                    "start_ms": round(t[i]),
                    "end_ms": round(t[i + 1]),
                    "region": "横向边界左右端",
                    "cells": cells,
                    "boxes": list(map(scale_box, pair)),
                    "confidence": "medium",
                    "evidence": "边界位置稳定，左右两端同时切换轮廓，前后各保持至少两帧",
                    "uncertainty": "可能是内容加载切换，需确认预期形态，仅记录变化点",
                }
            )
    # Tile occupancy gates reject text noise and horizontal scene wipes.
    active = edge >= 14
    minimum = max(3, int(rows * cols * 0.002))
    candidates = []
    for i in np.where(active.sum((1, 2)) >= minimum)[0]:
        if active[i].mean() > 0.58:
            continue
        for j in range(i + 1, min(n, i + 17)):
            if t[j] - t[i] > 320:
                break
            common = active[i] & active[j]
            if common.sum() < minimum or active[j].mean() > 0.58:
                continue
            contrast = np.minimum(edge[i], edge[j])
            returned = np.abs(means[j] - means[i - 1]).max(2)
            inside = np.abs(means[(i + j - 1) // 2] - means[i - 1]).max(2)
            good = common & (returned <= np.maximum(5, 0.63 * contrast)) & (inside > contrast * 0.6)
            if j > i + 1:
                good &= np.max(edge[i + 1 : j], axis=0) < np.maximum(5, contrast * 0.38)
            if good.sum() < minimum:
                continue
            for component in components(good):
                if len(component) < minimum:
                    continue
                yy, xx = np.array(component).T
                w, h = int(np.ptp(xx)) + 1, int(np.ptp(yy)) + 1
                if min(w, h) < 2 or len(component) < w * h * 0.42 or max(w / cols, h / rows) > 0.85:
                    continue
                u = delta[i, yy, xx]
                peak = float(np.median(contrast[yy, xx]))
                # Coherent chromatic displacement, not alternating scrolling text edges.
                if np.abs(u.mean(0)).max() < peak * 0.53:
                    continue
                box = (int(xx.min()) * 6, int(yy.min()) * 6, w * 6, h * 6)
                candidates.append((len(component) * peak, i, j, box, peak))
    for _, i, j, box, peak in sorted(candidates, reverse=True):
        label, cells = loc(box)
        match = next(
            (
                e
                for e in events
                if e["type"] == "flash"
                and t[i] < e["end_ms"] + 20
                and t[j] > e["start_ms"] - 20
                and set(cells) & set(e["cells"])
            ),
            None,
        )
        if match:
            if not match.get("boxes") and len(match["cells"]) < 7:
                match.update(boxes=[scale_box(box)])
            continue
        events.append(
            {
                "type": "flash",
                "first": int(ids[i]),
                "last": int(ids[j - 1]),
                "peak": int(ids[i]),
                "start_ms": round(t[i]),
                "end_ms": round(t[j]),
                "region": label,
                "cells": cells,
                "boxes": [scale_box(box)],
                "confidence": "medium",
                "evidence": f"同一局部区域出现反向颜色突变，持续 {j - i} 帧，边缘强度 {peak:.1f}/255",
                "uncertainty": "局部控件或交互反馈也会闪现，需核对前后画面",
            }
        )
    # Support local pauses smaller than a coarse 3x3 cell.
    # Look for a stationary island with active surroundings and moving flanks.
    frozen = edge < 0.55
    run = np.zeros((rows, cols), dtype=int)
    for j in range(1, n - 2):
        run = np.where(frozen[j - 1], run + 1, 0)
        if (edge[j] > 1).mean() > 0.015:
            mask = (run >= 2) & (edge[j] > 1.4)
            for count in np.unique(run[mask]):
                i = j - count
                if i < 4 or not 85 <= t[j] - t[i] <= 1350 or np.diff(t[i - 1 : j + 1]).max() > 80:
                    continue
                if coarse[i:j].mean() < 0.18:
                    continue
                if any(
                    e["type"] == "stutter" and e["start_ms"] < t[j] and e["end_ms"] > t[i] for e in events
                ):
                    continue
                area = (
                    mask
                    & (run == count)
                    & (edge[i - 1] > 1.4)
                    & (edge[i - 3 : i].mean(0) > 1.6)
                    & (edge[j : j + 3].mean(0) > 1.6)
                )
                if area.sum() < max(6, minimum):
                    continue
                for comp in sorted(components(area), key=len, reverse=True):
                    if len(comp) < max(6, minimum):
                        break
                    yy, xx = np.array(comp).T
                    w, h = int(np.ptp(xx)) + 1, int(np.ptp(yy)) + 1
                    if min(w, h) < 2 or w * h > rows * cols * 0.68 or len(comp) < 0.44 * w * h:
                        continue
                    box = (int(xx.min()) * 6, int(yy.min()) * 6, w * 6, h * 6)
                    name, cells = loc(box)
                    events.append(
                        {
                            "type": "stutter",
                            "first": int(ids[i]),
                            "last": int(ids[j - 1]),
                            "peak": int(ids[i]),
                            "start_ms": round(t[i]),
                            "end_ms": round(t[j]),
                            "region": name,
                            "cells": cells,
                            "confidence": "medium",
                            "boxes": [scale_box(box)],
                            "evidence": f"连续 {count} 帧局部运动停住，外围仍动；停顿两侧该区均有运动",
                            "uncertainty": "可能是独立滚动区域的正常停手",
                        }
                    )
                    break
    # A transient overlay can itself appear stationary. Keep the flash and
    # suppress only the enclosed pause on the same patch, not motion elsewhere.
    events = [e for e in events if not nested_pause(e, events)]
    # Fold a train of alternating regional flashes into one reviewable episode.
    folded = []
    for e in sorted(events, key=lambda x: x["start_ms"]):
        if e["type"] == "flash" and folded:
            prev = folded[-1]
            near = e["start_ms"] - prev["end_ms"] < 240
            if (
                prev["type"] == "flash"
                and near
                and set(prev["cells"]) & set(e["cells"])
                and max(e["end_ms"] - e["start_ms"], prev["end_ms"] - prev["start_ms"]) >= 180
            ):
                prev["end_ms"] = max(prev["end_ms"], e["end_ms"])
                prev["last"] = max(prev["last"], e["last"])
                prev["pulses"] = prev.get("pulses", 1) + 1
                continue
        folded.append(e)
    for e in folded:
        if "pulses" in e:
            e["evidence"] += f"，邻近区域共 {e['pulses']} 段反复变化"
    return folded


def crop_rect(box, shape):
    """Convert a normalized box to padded pixel bounds clipped to the image."""
    W, H = shape
    x, y, w, h = box
    dx = max(0.03, w * 0.28)
    dy = max(0.025, h * 0.28)
    return (
        max(0, int((x - dx) * W)),
        max(0, int((y - dy) * H)),
        min(W, math.ceil((x + w + dx) * W)),
        min(H, math.ceil((y + h + dy) * H)),
    )


def add_crops(target, keys, detail, number, pts, ids):
    """Stack original-resolution detail below the context strip, with per-frame labels."""
    if (number, keys[0]) not in detail:
        return
    with Image.open(target) as im:
        original = im.convert("RGB")
    width = original.width // len(keys)
    pieces = [detail[number, k] for k in keys]
    height = max(max(p.height for p in row) for row in pieces) + 22
    out = Image.new("RGB", (original.width, original.height + height * len(pieces[0])), "#112639")
    out.paste(original)
    draw = ImageDraw.Draw(out)
    for x, row in enumerate(pieces):
        for y, p in enumerate(row):
            top = original.height + y * height
            out.paste(p, (x * width, top + 19))
            draw.text((x * width + 4, top + 2), f"ROI {y + 1} / #{ids[keys[x]]}", fill="#94ecc5")
    out.save(target, quality=95)


def detect(a, t, end, d, indices):
    """All measurements use adjacent decoded frames. Scores are heuristics, not probabilities."""
    n = len(t)
    dt = np.diff(t)
    if n < 3:
        return [], []
    cadence = np.median(dt[dt > 0]) if np.any(dt > 0) else 33
    events = []
    gaps = []

    def add(kind, i, j, cells, level, why, unclear, peak=None):
        area, codes = regions(cells)
        events.append(
            {
                "type": kind,
                "start_ms": round(t[i]),
                "end_ms": round(t[j] if j < n else end),
                "region": area,
                "cells": codes,
                "confidence": level,
                "evidence": why,
                "uncertainty": unclear,
                "first": int(indices[i]),
                "last": int(indices[j - 1]),
                "peak": int(indices[i if peak is None else peak]),
            }
        )

    for i in np.where((dt > max(80, 2.45 * cadence)) | (dt <= 0))[0]:
        gaps.append(
            {
                "frame": int(indices[i]),
                "start_ms": round(t[i]),
                "end_ms": round(t[i + 1]),
                "delta_ms": round(dt[i], 2),
            }
        )
        # A gap on a static frame is a timing observation only.
        prev = d[max(0, i - 4) : i + 1].mean(1)
        if sum(prev > 1.4) >= 2 and d[i + 1].mean() > max(6, np.median(prev) * 1.65):
            add(
                "jump",
                i,
                i + 1,
                np.where(d[i + 1] > max(4, d[i + 1].max() * 0.48))[0],
                "medium",
                f"运动段出现 {dt[i]:.1f} ms 时间间隔，之后画面大幅位移",
                "可能为变帧率、录屏缺帧或动画步幅变化，无法归因应用",
            )
    # Short A-B-A excursions; require both edges at the same tiles and a return to A.
    spikes = []
    for i in range(1, n - 1):
        if d[i].max() < 5:
            continue
        for j in range(i + 1, min(n, i + 32)):
            if t[j] - t[i] > 380:
                break
            edge = np.minimum(d[i], d[j])
            if edge.max() < 5:
                continue
            back = grid(diff(a[j], a[i - 1]))
            mid = grid(diff(a[(i + j - 1) // 2], a[i - 1]))
            ok = (edge >= 5) & (back < edge * 0.49) & (mid > edge * 0.55)
            if not ok.any():
                continue
            if j > i + 1 and np.mean(edge[ok]) < 13:
                continue
            if ok.sum() < 2 and edge.max() < 18:
                continue
            if j > i + 1 and np.mean(d[i + 1 : j, ok]) > np.mean(edge[ok]) * 0.52:
                continue
            strength = float(np.mean(edge[ok]))
            spikes.append((i, j, set(np.flatnonzero(ok)), strength))
            break
    merged = []
    for i, j, c, v in spikes:
        if merged and t[i] - t[merged[-1][1]] <= 320 and c & merged[-1][2]:
            z = merged[-1]
            z[1] = max(z[1], j)
            z[2] |= c
            z[4] += 1
            if v > z[3]:
                z[3] = v
                z[5] = i
        else:
            merged.append([i, j, c, v, 1, i])
    for i, j, c, v, hits, p in merged:
        if v < 9 and hits == 1 and len(c) < 5:
            continue
        if len(c) < 18 and (d[i] > 40).sum() > 28:
            continue
        frame = a[p]
        label = ""
        if frame.std() < 13:
            label = "白色" if frame.mean() > 228 else "黑色" if frame.mean() < 27 else "灰色"
        add(
            "flash",
            i,
            j,
            c,
            "high" if v > 40 else "medium",
            f"{label}突变后返回近似原画，{hits} 个返回边缘，局部差值 {v:.1f}/255",
            "遮罩、闪动光标、滤镜交互也可能产生类似变化",
            p,
        )
    # Pause only if motion existed on both sides, in the same area.
    tile = d.reshape(n, 3, 2, 3, 2).mean((2, 4)).reshape(n, 9)
    signals = np.column_stack([d.mean(1), tile])
    pauses = []
    for k, sig in enumerate(signals.T):
        for i, j in spans(sig < 0.19 if k == 0 else sig < 0.13):
            if i < 3 or j >= n - 1 or not 85 <= t[j] - t[i] <= 1800:
                continue
            left = sig[max(i - 6, 1) : i]
            right = sig[j : min(n, j + 6)]
            if min(left[-1], right[0]) < 0.38:
                continue
            if min(np.mean(left > 0.42), np.mean(right > 0.42)) < 0.5:
                continue
            if max(np.diff(t[i - 1 : j + 1])) > max(80, cadence * 2.45):
                continue
            if k == 0:
                c = set(np.flatnonzero((d[i - 2 : i].mean(0) > 0.32) & (d[j : j + 2].mean(0) > 0.32)))
                if not c:
                    continue
            else:
                if d[i:j].mean() < 0.16:
                    continue
                c = set(
                    np.arange(36)
                    .reshape(6, 6)[
                        (k - 1) // 3 * 2 : (k - 1) // 3 * 2 + 2, (k - 1) % 3 * 2 : (k - 1) % 3 * 2 + 2
                    ]
                    .ravel()
                )
            pauses.append((i, j, c, k))
    unified = []
    for i, j, c, k in sorted(pauses, key=lambda z: z[3]):
        for u in unified:
            if min(j, u[1]) - max(i, u[0]) >= 0.6 * min(j - i, u[1] - u[0]):
                u[2] |= c
                break
        else:
            unified.append([i, j, set(c), k])
    for i, j, c, k in unified:
        add(
            "stutter",
            i,
            j,
            c,
            "medium" if k else "high",
            ("局部停滞，其他区域仍有变化" if k else "运动中近似重复帧") + f"，{j - i} 帧后继续变化",
            "缺少触控和线程记录，无法排除主动停手、录屏重复或播放暂停",
        )
    # Sharp changes of apparent motion rate inside a moving run, not isolated cuts.
    velocity = d.mean(1) / np.maximum(np.r_[cadence, dt], 1)
    top = []
    for i in range(4, n - 3):
        s = np.r_[velocity[i - 3 : i], velocity[i + 1 : i + 4]]
        baseline = np.median(s)
        if (
            baseline > 0.035
            and velocity[i] > 5 * baseline
            and 5 < d[i].mean() < 45
            and not any(e["start_ms"] - 180 < t[i] < e["end_ms"] + 180 for e in events)
        ):
            top.append((float(velocity[i] / baseline), i))
    for ratio, i in sorted(top, reverse=True)[:3]:
        if not any(e["start_ms"] - 200 < t[i] < e["end_ms"] + 200 for e in events):
            add(
                "jump",
                i,
                i + 1,
                np.where(d[i] > 3)[0],
                "low",
                f"单位时间画面变化为邻近运动段的 {ratio:.1f} 倍",
                "变化率并非真实速度，可能是手势、惯性或切换",
            )
    events = localize(a, t, indices, d, events)
    for e in events:
        e["duration_ms"] = e["end_ms"] - e["start_ms"]
    return sorted(events, key=lambda e: e["start_ms"]), gaps


def pick(a, t, d, limit, cues):
    """Select overview frames within budget, reserving slots for requested timestamps."""
    selected = set()
    for v in cues:
        if v * 1000 < t[0] - 0.5 or v * 1000 > t[-1] + 0.5:
            raise ValueError("timestamp outside selected frames")
        selected.add(int(np.argmin(abs(t - v * 1000))))
    if len(selected) > limit:
        raise ValueError("more cues than frame budget")

    def maybe(i):
        if len(selected) < limit and all(
            np.abs(a[i].astype("int16") - a[j]).mean() > 1.45 for j in selected if abs(t[j] - t[i]) < 850
        ):
            selected.add(int(i))

    maybe(0)
    if limit > 1:
        maybe(len(t) - 1)
    for i in d.mean(1).argsort()[::-1][: limit // 2]:
        if d[i].mean() > 7:
            maybe(i)
    for ms in np.linspace(t[0], t[-1], limit):
        maybe(int(np.argmin(abs(t - ms))))
    return sorted(selected)


def sheet(imgs, labels, out, cols):
    """Save a labeled contact sheet with the requested number of columns."""
    w, h = imgs[0].size
    cols = min(cols, len(imgs))
    paper = Image.new("RGB", (cols * w, math.ceil(len(imgs) / cols) * (h + 19)), "#112639")
    draw = ImageDraw.Draw(paper)
    for i, (im, lab) in enumerate(zip(imgs, labels)):
        x = w * (i % cols)
        y = (h + 19) * (i // cols)
        paper.paste(im, (x, y + 19))
        draw.text((x + 4, y + 2), lab, fill="#ddfcf7")
    paper.save(out, quality=82)


def render(r, data, p):
    """Write the interactive HTML report with playback links to events and text cues."""
    esc = html.escape
    url = quote(os.path.relpath(p, r).replace(os.sep, "/"), safe="/")
    duration = data["duration_ms"]
    curve = data["change"]
    maxval = max(1, max(v for t, v in curve))
    line = " ".join(f"{t / duration * 1000:.2f},{96 - v / maxval * 88:.2f}" for t, v in curve)
    types = {"flash": "闪变", "stutter": "停顿", "jump": "跳变", "layout": "轮廓切换"}
    cards = ""
    marks = ""
    for e in data["events"]:
        label = types[e["type"]]
        c = {"flash": "#e46726", "jump": "#7365cc", "layout": "#b43676", "stutter": "#c32b52"}[e["type"]]
        marks += f'<rect x="{1000 * e["start_ms"] / duration}" width="{max(2, e["duration_ms"] / duration * 1000)}" y="0" height="100" fill="{c}" opacity=".4"/>'
        cards += f"""<article><button onclick="seek({e["start_ms"]})">▶ {label} · {e["start_ms"]}–{e["end_ms"]} ms</button>
        <b>{e["region"]} · {e["confidence"]}</b><p>{e["evidence"]}。{e["uncertainty"]}。</p>
        <a href="{e["sheet"]}"><img loading="lazy" src="{e["sheet"]}"></a></article>"""
    gaps = " ".join(
        f"""<button onclick="seek({g["start_ms"]})">{g["start_ms"]} ms · Δ {g["delta_ms"]} ms</button>"""
        for g in data["gaps"]
    )
    video = esc(data["video"])
    track = data["text_track"]
    transcript = "<h2>文字 · " + esc(track["source"]) + "</h2>" + esc(" ".join(track["notes"]))
    if track["cues"]:
        transcript += '<p><a href="transcript.srt">SRT 字幕</a> · <a href="transcript.txt">文字稿</a></p>'
        transcript += "".join(
            f"""<div><button onclick="seek({c["start_ms"]})">▶ {media.stamp(c["start_ms"])}</button>{esc(c["text"])}</div>"""
            for c in track["cues"]
        )
    (r / "report.html").write_text(
        f"""<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{video} · Bug Video Analysis</title>
<style>body{{font:16px/1.6 system-ui;background:#f2f6f8;color:#112639;max-width:1100px;padding:18px;margin:auto}}video{{background:#112639;width:100%;max-height:48vh}}article,section{{padding:18px;margin:12px 0;border-radius:16px;background:white}}button{{font:inherit;margin:4px 10px 4px 0;background:#126865;color:white;padding:6px 12px;border:0;border-radius:7px;cursor:pointer}}img{{max-width:100%}}svg{{width:100%;height:120px;background:#edf6f7}}small{{color:#536376}}</style>
<small>Bug Video Analysis / {data["mode"].upper()}</small><h1>{video}</h1>
{data["metadata"]["width"]} × {data["metadata"]["height"]} · {duration} ms · 解码 {data["decoded"]} 帧 · 选区 {data["window_frames"]} 帧 · {len(data["events"])} 个候选
<video id="player" src="{url}" controls muted playsinline></video>
<section><b>平均像素变化 · 点击曲线定位</b><svg viewBox="0 0 1000 100" preserveAspectRatio="none" onclick="seek(event.offsetX/this.clientWidth*{duration})">{marks}<polyline stroke="#117677" stroke-width="1.8" fill="none" points="{line}"/></svg>
0 — {duration} ms · 峰值 {maxval:.1f} / 255　<a href="frames.tsv">帧索引</a> · <a href="report.json">JSON</a>
<p>{esc("；".join(data["limitations"]))}</p></section>
<h2>时序异常间隔 · {len(data["gaps"])}</h2>{gaps or "无记录"}<h2>候选事件</h2>{cards or "未列出候选，不代表画面正常。"}
<section>{transcript}</section><h2>画面索引</h2><a href="overview/contact.jpg"><img src="overview/contact.jpg"></a>
<script>function seek(ms){{const v=document.getElementById('player');v.pause();v.currentTime=ms/1000;v.scrollIntoView({{block:'center'}})}}</script></html>""",
        encoding="utf8",
    )


def main():
    """Analyze the requested video interval and write frame evidence, timestamps and reports."""
    parser = argparse.ArgumentParser(description=__doc__)
    media.add_options(parser)
    parser.add_argument("--mode", choices=["overview", "detect", "inspect"], default="detect")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--end", type=float, default=float("inf"))
    parser.add_argument("--roi", help="display pixels x,y,width,height")
    parser.add_argument("--timestamps", default="", help="comma separated elapsed seconds")
    parser.add_argument("--max-frames", type=int, default=12, help="overview image budget")
    parser.add_argument("--anchor", help="elapsed seconds=ISO wall time with UTC offset, only if evidenced")
    args = parser.parse_args()
    start = time.perf_counter()
    if args.max_frames < 1:
        parser.error("budget must be positive")
    r = args.output or Path("results") / ("download" if media.is_url(args.video) else Path(args.video).stem)
    if (r / "report.json").exists():
        parser.error("existing report, choose a fresh --output")
    p = media.resolve_video(args, r)
    s, pts, full, stop = probe(p)
    ids = window(full, args.start, args.end)
    t = full[ids]
    end = full[ids[-1] + 1] if ids[-1] + 1 < len(full) else stop
    roi = list(map(int, args.roi.split(","))) if args.roi else [0, 0, s["width"], s["height"]]
    x, y, w, h = roi
    if min(x, y) < 0 or min(w, h) < 1 or x + w > s["width"] or y + h > s["height"]:
        parser.error("invalid ROI")
    origin = None
    if args.anchor:
        sec, stamp = args.anchor.split("=", 1)
        origin = datetime.fromisoformat(stamp) - timedelta(seconds=float(sec))
        if origin.utcoffset() is None or not 0 <= float(sec) * 1000 < stop:
            parser.error("invalid time anchor")
    for sub in ("frames", "overview", "anomalies"):
        (r / sub).mkdir(parents=True, exist_ok=True)
    factor = min(1, 252 / max(w, h))
    size = tuple(max(6, round(v * factor / 6) * 6) for v in (w, h))
    a = np.empty((len(t), size[1], size[0], 3), dtype=np.uint8)
    for k, f in enumerate(decode(p, ids, roi, size)):
        a[k] = f
    d = change(a)
    events, gaps = detect(a, t, end, d, ids) if args.mode != "overview" else ([], [])
    key = pick(a, t, d, args.max_frames, [float(x) for x in args.timestamps.split(",") if x])
    sheets = {}
    for no, e in enumerate(events):
        i = e["first"] - ids[0]
        j = e["last"] - ids[0]
        m = e["peak"] - ids[0]
        picks = [max(0, i - 2), max(0, i - 1), m, j, min(len(t) - 1, j + 1), min(len(t) - 1, j + 2)]
        if e["type"] == "stutter":
            picks[2] = (i + j) // 2
        if e.get("pulses"):
            picks = [max(i - 1, 0), i, min(i + 1, j), max(i, j - 1), j, min(len(t) - 1, j + 1)]
        sheets[no] = sorted(set(map(int, picks)))
        e["frames"] = [int(ids[k]) for k in sheets[no]]
        e["sheet"] = f"anomalies/event_{no + 1:02}.jpg"
    needed = set(key).union(*sheets.values())
    images = {}
    names = {}
    detail = {}
    # A second pass needs full resolution only for selected evidence.
    indices = list(range(len(ids))) if args.mode == "inspect" else sorted(needed)
    for k, f in zip(indices, decode(p, ids[indices], roi), strict=True):
        im = Image.fromarray(f)
        if args.mode == "inspect":
            name = f"frames/frame_{ids[k]:06}.png"
            im.save(r / name, compress_level=2)
            names[k] = name
        if k in needed:
            if k in key:
                name = f"overview/{ids[k]:06}.jpg"
                copy = im.copy()
                copy.thumbnail((512, 720))
                copy.save(r / name, quality=82)
                names.setdefault(k, name)
            for no, keys in sheets.items():
                if k in keys and events[no].get("boxes"):
                    detail[no, k] = []
                    for box in events[no]["boxes"]:
                        piece = im.crop(crop_rect(box, im.size))
                        scale = min(242 / piece.width, 180 / piece.height, 5)
                        piece = piece.resize(
                            (max(1, round(scale * piece.width)), max(1, round(scale * piece.height)))
                        )
                        detail[no, k].append(piece)
            im.thumbnail((206, 282))
            images[k] = im

    def board(keys, file, cols):
        sheet([images[k] for k in keys], [f"#{ids[k]}  {t[k]:.1f}ms" for k in keys], r / file, cols)

    board(key, "overview/contact.jpg", 4)
    for i, keys in sheets.items():
        board(keys, events[i]["sheet"], 6)
        add_crops(r / events[i]["sheet"], keys, detail, i, t, ids)
    with (r / "frames.tsv").open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out, delimiter="\t", lineterminator="\n")
        writer.writerow(
            ["frame", "pts_seconds", "elapsed_ms", "delta_ms", "mean_change", "wall_time", "file"]
        )
        for k, i in enumerate(ids):
            wall = (
                (origin + timedelta(milliseconds=t[k])).isoformat(timespec="milliseconds") if origin else ""
            )
            writer.writerow(
                [
                    i,
                    f"{pts[i]:.6f}",
                    f"{t[k]:.3f}",
                    round(t[k] - full[i - 1], 3) if i else "",
                    round(d[k].mean(), 4),
                    wall,
                    names.get(k, ""),
                ]
            )
    if args.mode == "inspect" and len(list((r / "frames").glob("*.png"))) != len(t):
        raise ValueError("Incomplete PNG sequence")
    limitations = [
        "时间基于首个可解码帧。画面异常不证明主线程阻塞，PTS 间隔也可能源于变帧率或采集。",
        "候选来自缩略网格，细小控件、持续布局错误、无触控参考的停顿可能漏检。",
    ]
    if s.get("nb_frames") and int(s["nb_frames"]) != len(full):
        limitations.append(f"容器声明 {s['nb_frames']} 帧，以实际解码数为准。")
    report = {
        "mode": args.mode,
        "video": p.name,
        "metadata": s,
        "duration_ms": round(stop),
        "decoded": len(full),
        "window_frames": len(t),
        "roi": roi,
        "anchor": args.anchor,
        "overview": [int(ids[k]) for k in key],
        "events": events,
        "gaps": gaps,
        "change": [[round(f, 3), round(v, 4)] for f, v in zip(t, d.mean(1))],
        "limitations": limitations,
    }
    report["text_track"] = media.text_track(r, p, args, float(pts[0]), stop)
    render(r, report, p)
    report["analysis_time_ms"] = round((time.perf_counter() - start) * 1000)
    (r / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=lambda z: z.item()), encoding="utf8"
    )
    print(
        p.name,
        args.mode,
        report["text_track"]["source"],
        len(ids),
        "frames",
        len(events),
        "candidates",
        r / "report.html",
    )

    if args.migrate_watch:
        from migrate_watch import after_success

        after_success()


if __name__ == "__main__":
    main()
