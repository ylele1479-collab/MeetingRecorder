# 会议自动录制（MeetingRecorder）

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)
![Windows](https://img.shields.io/badge/Windows-10%2F11-blue)
![License: MIT](https://img.shields.io/badge/License-MIT-green)

Windows 下的腾讯会议自动录屏小工具：**当腾讯会议出现可见窗口时自动全屏录制，关闭窗口后自动停止并封装成 MP4**，同时录下系统内部声音（对方发言、电脑播放的声音）和自己的麦克风声音。

> **合规前置声明：仅在已获会议方明确同意、并会告知所有参会人的前提下使用。** 用于个人复盘与资料存档，不得用于未经告知的秘密录音，请遵守《民法典》隐私权、《个人信息保护法》及所在平台服务条款。

## 一眼看懂

### 采集与合成架构

![采集与合成架构](docs/architecture.png)

### 从打开腾讯会议到自动出片

![生命周期](docs/workflow.png)

## 功能特性

- **与腾讯会议窗口绑定**：进程存在 **且** 存在可见窗口（含最小化）才录制；托盘退出后残留的后台进程不会触发录制，关闭窗口约 2 秒后自动停止封装
- **无窗口、无托盘、无悬浮提示**：不调用腾讯会议官方录制功能，投屏/屏幕共享时不会出现「正在录制」横幅
- **全屏不黑屏**：FFmpeg `ddagrab`（DXGI Desktop Duplication）+ D3D11 硬件设备 + `hwdownload`，可抓取硬件加速画面
- **双路音频独立采集**：WASAPI 共享模式 loopback（系统混音）+ 麦克风，`amix` 混音后封装为 AAC 192k
- **单实例保护**：命名 Mutex 防止重复启动产生第二个守护进程
- **零第三方音频库**：ctypes 直调 Windows Core Audio API，仅依赖 `imageio-ffmpeg` 与 `psutil`
- **独立 exe**：提供 PyInstaller 打包的单文件无窗口 `MeetingRecorder.exe`，内置 ffmpeg，无需安装 Python

## 系统要求

- Windows 10 / 11（x64，需 D3D11 / DXGI 支持）
- 若运行源码版：Python 3.10+

## 使用

### 方式一：直接运行 exe（推荐）

从 [Releases](https://github.com/ylele1479-collab/MeetingRecorder/releases) 下载 `MeetingRecorder.exe`，双击即后台静默运行（无窗口、无托盘）。可选把 `meeting_recorder.env` 放在同目录自定义路径。

自检：

```powershell
.\MeetingRecorder.exe --selftest
```

### 方式二：运行 Python 源码

```powershell
python -m pip install imageio-ffmpeg psutil
pythonw.exe meeting_recorder.py
```

控制台模式（可看输出）：

```powershell
python.exe meeting_recorder.py
```

也可双击 `run.bat`（自动 `chcp 65001`）。运行前建议先自检：

```powershell
python.exe meeting_recorder.py --selftest
```

自检会做 1 秒抓屏与 5 秒双路音频采集，并打印 `[video] OK` / `[loopback] OK` / `[microphone] OK`。

### 命令行参数

| 参数 | 说明 |
|---|---|
| 无参数 | 守护模式：检测到腾讯会议可见窗口即录，关窗自动封装 |
| `--selftest` | 自检抓屏与双路音频采集 |
| `--stop` | 优雅停止守护并封装当前录制 |
| `--manual` | 跳过窗口检测，立即录制 |
| `--strict` | 仅在存在非大厅标题的可见会中窗口时录制 |

### 环境变量 / 配置文件

三种方式等效，优先级：**真实环境变量 > `meeting_recorder.env` > 默认值**。配置文件为 UTF-8，每行 `KEY=VALUE`，放在 `meeting_recorder.py` 或 `MeetingRecorder.exe` 同目录。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MEETING_RECORDER_OUT_DIR` | `%USERPROFILE%\Videos\屏幕录制` | 录像输出目录 |
| `MEETING_RECORDER_CACHE_DIR` | `%LOCALAPPDATA%\MeetingRecorder` | 日志、临时音视频与停止标记目录 |
| `MEETING_RECORDER_TAG` | `飞书` | 文件名尾部标注，例如 `屏幕录制 2026-12-31 150140 飞书.mp4` |

示例 `meeting_recorder.env`：

```ini
MEETING_RECORDER_CACHE_DIR=D:\MeetingRecorderCache
MEETING_RECORDER_TAG=飞书
```

## 技术实现

- **触发**：`wemeetapp.exe` / `wemeet.exe` 进程存在且 `EnumWindows` 找到可见窗口（`IsWindowVisible`，不排除 `IsIconic`，避免最小化误停）；1 秒轮询，启动 1 次去抖、停止 2 次去抖
- **视频**：`-init_hw_device d3d11va=hw -filter_hw_device hw -f lavfi -i ddagrab=framerate=30:draw_mouse=1 -vf hwdownload,format=bgra -c:v libx264 -preset veryfast -threads 4 -crf 23 -pix_fmt yuv420p`
  - `ddagrab` 输出 D3D11 硬件帧，必须初始化 D3D11 设备并 `hwdownload`，否则报 `Impossible to convert between ... d3d11 / yuv420p`
  - 无 NVIDIA CUDA 驱动的机器无法使用 `h264_nvenc`，因此固定使用 `libx264` 软编（限 4 线程）
- **音频**：ctypes 直调 WASAPI 共享模式，`eRender + AUDCLNT_STREAMFLAGS_LOOPBACK` 抓系统混音、`eCapture` 抓麦克风，均写为 IEEE float WAV（格式标签 3）
- **合成**：`[1:a]volume=1.0[a1];[2:a]volume=1.0[a2];[a1][a2]amix=inputs=2:duration=longest:normalize=0[a]`，视频流 `-c:v copy`，音频 `AAC 192k`，完成后清理临时文件
- **打包**：`PyInstaller --onefile --noconsole --collect-binaries imageio_ffmpeg --icon assets/icon.ico`，内置 `ffmpeg.exe`，详见 `build.bat`

## 已知限制（如实保留，不做规避）

- **Windows 麦克风指示**：按[微软官方文档](https://support.microsoft.com/zh-cn/help/4468232/)，应用使用麦克风时任务栏通知区域会显示麦克风图标。这是系统级隐私指示，任何程序打开麦克风都会触发，本软件不做任何屏蔽或绕过。
- **窗口判定**：打开腾讯会议客户端窗口（即使未入会）也会触发录制；只共享腾讯会议窗口时，任务栏不在共享画面内。
- **默认输出设备**：系统回环抓的是默认播放设备；若会议音频走耳机等其他设备，请先将它设为默认输出。
- **磁盘占用**：2560×1600 / 30fps 约 0.8–0.9 GB/小时，请按需清理录像目录。

## 合规与告知义务

本软件**不**注入或 hook 腾讯会议、**不**调用其官方录制、**不**屏蔽 Windows 麦克风指示、**不**修改系统隐私设置。

使用前请确保：
1. 你是会议主持/责任人，或已获得会议方明确同意；
2. 已向所有参会人明确告知本次会议将被录制；
3. 录音资料仅用于约定用途，妥善保管，不对外传播。

## 卸载

1. 执行 `MeetingRecorder.exe --stop`（或 `python.exe meeting_recorder.py --stop`），确认后台进程已退出
2. 若配置过开机自启，删除对应的快捷方式或启动项
3. 删除本目录及 `MEETING_RECORDER_CACHE_DIR` 缓存目录（录像成品按需自行保留）

## License

MIT © 2026 ylele1479-collab
