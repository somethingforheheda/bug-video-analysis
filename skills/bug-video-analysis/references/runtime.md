# 运行环境

## 分析端

Python 3.12、FFmpeg 6+（含 ffprobe）、NumPy 和 Pillow。可复用已有环境，缺包时在允许处理录屏的机器上使用独立虚拟环境。命令中的 `SKILL_DIR` 指向本 Skill 目录。

```bash
python3 -m venv "$HOME/.venvs/bug-video-analysis"
source "$HOME/.venvs/bug-video-analysis/bin/activate"
python -m pip install -r "$SKILL_DIR/requirements.txt"
ffmpeg -version
ffprobe -version
```

- 仅下载网址时需 `yt-dlp`，可执行 `python -m pip install yt-dlp`。站点授权或格式不支持时请用户提供原始录屏。
- 仅离线转写需要 `pywhispercpp` 和已有多语 ggml 模型。用户需要时执行 `python -m pip install pywhispercpp`，用 `--model /绝对路径/ggml-tiny.bin` 指定模型，或设置 `BUG_VIDEO_MODEL`。可加 `--language en` 或 `--language auto`。不自动下载模型，不使用云端兜底。图片字幕和压制在画面中的文字需靠读图复核。

## Mac mini 入口

仅在获准把录屏送至该机器处理时使用。自备 SSH 权限、scp、rsync。按本机配置从指定工作目录调用，路径使用绝对路径。

```bash
python3 -IB "$SKILL_DIR/scripts/run_mini.py" "$VIDEO" --mode detect --output "$OUT"
```

本机 `~/.config/bug-video-analysis/mini.json` 仅保存连接位置，不存密码或密钥。按实际授权路径填写，不将个人配置提交到仓库。

```json
{
  "host": "user@mini",
  "port": 22,
  "workdir": "/本机/SSH启动目录",
  "root": "/远端/个人工作目录",
  "runtime": "/远端/个人工作目录/bug-video-analysis"
}
```

远端在 `runtime` 指定目录下准备 `runtime/bin/python` 虚拟环境及上述工具。可选模型默认在该目录的 `models/ggml-tiny.bin`，也可传远端 `--model` 路径。远端任务按次隔离，传输分析代码、所选录屏和匹配字幕，取回结果后清理本次远端目录。报告内的本地原片为符号链接，移动报告需保留引用。环境不可用时说明阻塞，遵守指定运行环境限制。
