# bug-video-analysis

从手机或桌面录屏中定位短暂闪烁、界面跳变和疑似停顿。按解码帧的显示时间戳扫描，输出带时间轴的 HTML 报告、帧索引和异常前后对照图。可在指定时间窗内导出局部连续帧。

## 按需使用

让支持 Skills 的助手读取 [SKILL.md](skills/bug-video-analysis/SKILL.md) 并下载完整 Skill。首次下载后可选择全局安装或仅本次使用。分析本地视频无需账号或外部 API Key。

也可在终端下载并运行安装提示。

```bash
git clone --depth 1 --branch v1.0.0 https://github.com/somethingforheheda/bug-video-analysis.git
cd bug-video-analysis/skills/bug-video-analysis
python3 -IB scripts/install_global.py
```

安装到 `~/.agents/skills/bug-video-analysis`，已配置 Claude Code 时另建指向同一目录的链接。安装器不会覆盖已有目录或安装系统依赖。选择仅本次使用时，从下载目录运行即可。

## 分析录屏

使用 Python 3.12、FFmpeg 6+ 和 ffprobe。以下命令在上面的 Skill 目录执行。依赖和远程运行说明见 [运行环境](skills/bug-video-analysis/references/runtime.md)。

```bash
python3 -m venv "$HOME/.venvs/bug-video-analysis"
source "$HOME/.venvs/bug-video-analysis/bin/activate"
python -m pip install -r requirements.txt
python -B scripts/analyze_video.py /path/to/video.mp4 --mode detect --output report
python -B scripts/analyze_video.py /path/to/video.mp4 --mode inspect --start 1.2 --end 1.8 --roi 20,30,300,120 --output details
```

打开 `report/report.html` 查看候选事件，结合前后帧确认。时间以首个可解码视频帧为零。变帧率、录屏丢帧、正常转场和主动停手都可能产生类似现象。原片需保留在原位置。

- 本地处理只读已有文字字幕。授权视频链接下载需另装 `yt-dlp`。可选的语音识别使用已有本地模型。
- 命令行默认不迁移旧版。使用 Skill 的全局迁移流程时，`--migrate-watch` 在成功交付后将已识别的旧版 watch 入口备份到 `~/.local/share/bug-video-analysis/backups/`。保留旧版时省略该参数。
- 不要公开内部录屏、语音、字幕、生成的报告或个人连接配置。

## 测试

在已准备分析依赖的机器上，从 Skill 目录执行 `python -B -m unittest discover -s tests`。测试使用临时目录和合成数据。
