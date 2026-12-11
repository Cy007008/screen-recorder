@echo off
chcp 65001 >nul
rem 双击即可启动录屏软件
cd /d "%~dp0"

rem 首次运行自动安装核心依赖
python -c "import mss, numpy, cv2, imageio_ffmpeg, keyboard" >nul 2>&1
if errorlevel 1 (
    echo 正在安装依赖...
    pip install -r "%~dp0requirements.txt"
)

rem 音频（WASAPI 回环）：安装到本地 vendor/ 目录，避免系统目录权限问题
if not exist "%~dp0vendor\_portaudiowpatch.cp312-win_amd64.pyd" (
    echo 正在安装音频采集库（可选，用于录制声音）...
    pip install --target "%~dp0vendor" pyaudiowpatch >nul 2>&1
    if errorlevel 1 (
        echo [提示] 音频库安装失败，声音录制将不可用（视频仍正常）。可手动执行：pip install pyaudiowpatch
    )
)

start "" pythonw "%~dp0screen_recorder.py"
exit
