# MP4 录屏软件（Windows 屏幕 + 声音录制）

基于 Python + Tkinter 的 Windows 屏幕录制工具，输出 **H.264 MP4**。支持录制**系统声音 / 麦克风 / 两者混音**，并带**实时电平指示**。内置 FFmpeg，无需额外安装编码器。

## 特性

| 功能 | 说明 |
| --- | --- |
| 录制区域 | 全部屏幕 / 主显示器 / 自定义区域（拖拽框选） |
| 帧率 | 10 / 15 / 24 / 30 / 60 fps |
| 画质 | 低 / 中 / 高（对应 x264 CRF 30 / 23 / 18，`aq-mode=2` 对屏幕文字更友好） |
| 缩放 | 100% / 75% / 50% / 33%（缩小可降低文件体积） |
| **声音源** | `system` 系统声（WASAPI 回环）/ `mic` 麦克风 / `both` 两者混音（单条 AAC 音轨） |
| **设备选择** | 可选具体麦克风 / 系统回环设备，读不出数据时自动回退默认麦克风 |
| **实时电平** | 录制中右下角悬浮指示器显示音频电平条（越高越偏红） |
| 倒计时 | 0~10 秒，开始录制前自动预留切换时间 |
| 快捷键 | **F9** 全局开始/停止（Windows 需管理员注册全局钩子，失败不影响按钮） |
| 悬浮指示器 | 录制中显示在右下角：红点 + 计时 + 电平条 + 停止按钮 |

## 安装与运行（Windows）

前置：已安装 **Python 3.8+**，并把 `python` / `pip` 加入 `PATH`。

```bat
:: 双击 start.bat 即可（首次运行自动安装依赖 + 音频库）
start.bat
```

或手动：

```bat
pip install -r requirements.txt
:: 可选：安装 WASAPI 回环音频库（用于录制声音；装不到会自动降级为纯视频）
pip install pyaudiowpatch
python screen_recorder.py
```

> 音频库 `pyaudiowpatch` 装到本地 `vendor/` 目录即可（`start.bat` 会这么做），避免系统目录权限问题。
> 仓库**不提交** `vendor/` 里的预编译 `.pyd`（二进制随 Python 版本/平台漂移），首次运行自动安装。

## 使用说明

1. 选择**录制区域**与参数（帧率 / 画质 / 缩放 / 倒计时）。
2. 勾选「**录制声音**」并选择声音源：
   - `system`：录应用里播放的声音（WASAPI 回环）；
   - `mic`：录麦克风（默认输入设备，可在下拉里换）；
   - `both`：两者混音（统一立体声后逐采样相加限幅）。
3. 点「**● 开始录制**」，主窗最小化，右下角弹出悬浮指示器，倒计时后自动开始。
4. 录制中右下角会显示**实时电平条**——电平在跳就说明录到声音了。
5. 点指示器上的「**■ 停止 (F9)**」结束，弹窗显示时长、大小、是否含声音，并可一键打开所在文件夹。

默认保存到 `outputs/`（界面内可改，写入 `config.json` 持久保存），文件名 `录屏_年月日_时分秒.mp4`。

## 录制原理

```
画面   mss (BGRA→RGB)         -> rawvideo 管道  ┐  实时写"无声"临时 MP4
声音   pyaudiowpatch(WASAPI)  -> 读线程 + 队列   ┘  完整 PCM 临时文件
                                                      ↓ 停止后
        ffmpeg 合并：视频 -c:v copy（不重编码） + 音频 AAC  ->  最终 MP4
```

- 画面：`mss` 抓帧按墙钟补帧写 rawvideo 管道，`libx264`（`yuv420p`、`+faststart`、`aq-mode=2`）；
- 声音：`pyaudiowpatch` 用 **WASAPI 回环 / 麦克风**采集（按所选设备原生采样率），各源由读线程写入有界队列，逐块归一化到立体声、混音、限幅，落到完整 PCM 文件；读不出补静音，绝不卡死；
- 两步合成：先录"无声"视频 + 完整 PCM，停止后再用 ffmpeg 合并（视频直接 copy、音频编 AAC、`-shortest` 对齐），避免"边写边读"导致 ffmpeg 读不到后写入的数据；
- 用 `imageio-ffmpeg` 自带的 `ffmpeg.exe` 保证 H.264 编码可用。

## 关于"系统声音"的重要说明

- 系统声靠 **WASAPI 回环设备**采集。正常带真实声卡驱动的 Windows 桌面能录到系统声；
- 若某台机器（如使用 ToDesk/向日葵等**虚拟声卡**的环境）回环设备读不出数据，`system`/`both` 会自动只用麦克风那路，**不会卡死、不会崩溃**；
- 想稳，就选 **`mic`**（只要有可用麦克风即可）；想录系统声就选 `system`/`both`，但依赖机器的真实音频驱动。

## 已知限制 / 常见问题

- **没声音**：优先选 `mic`（或确认已勾"录制声音"）。`system` 在个别虚拟声卡/回环读不出时会静音，属环境特性而非 bug；选不到有声设备时程序会自动回退默认麦克风并提示。
- **文件偏大**：调低画质、开缩放、或降帧率；静态内容可把预设从 `medium` 改慢。
- **快捷键不生效**：`keyboard` 在 Windows 需管理员权限钩全局热键；用按钮，或右键以管理员身份运行 `start.bat`。
- **跨平台**：目前面向 Windows（WASAPI、Tkinter、mss）。Linux/macOS 可改音频后端但需验证。

## 项目结构

```
screen_recorder.py   # 主程序：GUI + 录制引擎 + 多源音频 + 两步合成
start.bat            # Windows 双击启动（自动装依赖 + 音频库）
build_exe.bat        # 本地一键打包 exe（PyInstaller）
.github/workflows/   # GitHub Actions：自动构建 Windows exe 发布
requirements.txt     # Python 依赖
LICENSE              # MIT 许可
vendor/              # 本地安装的 pyaudiowpatch（首次运行自动获得，不入库）
outputs/             # 默认输出目录（入库时忽略）
config.json          # 运行参数持久化（入库时忽略）
```

## 打包成 exe（两种途径）

### 1）本地一键打包
已装 Python 时，直接双击 `build_exe.bat`（或命令行运行）：
- 自动装 `pyinstaller` 与可选的 `pyaudiowpatch`；
- 把内置 ffmpeg 与音频库一起打进单文件 exe；
- 产物在 `dist\screen_recorder\screen_recorder.exe`（绿色单文件，可拷到其它 Windows 机器直接运行）。

> 单文件 exe 首次运行会解压到临时目录，启动比源码慢几秒属正常；运行后会在 exe 所在目录生成 `outputs/`。

### 2）GitHub Actions 自动构建（无需本地装 Python）
仓库内置 `.github/workflows/build-windows.yml`，在 **Windows** 上自动：装依赖 → PyInstaller 打单文件 exe → 打成 zip 作为 Release 附件（推 `v*` tag 触发，也可在 Actions 里手动跑 `main`）。

- **下载预构建 exe**：到 [Releases](../../releases) 下载 `screen_recorder-windows-amd64.zip`，解压即用；
- **手动触发**：进仓库 → `Actions` → `build-windows` → 选 `main` → `Run workflow`，跑完到 `Artifacts` 下载；
- **SmartScreen**：GitHub 上的 exe 未经代码签名，首次运行可能被拦，点"仍要运行"即可。

## 许可

见 [LICENSE](LICENSE)（MIT）。
