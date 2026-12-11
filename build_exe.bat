@echo off
setlocal
chcp 65001 >nul
rem ====================================================================
rem  一键打包 exe（PyInstaller）
rem  产物：dist\screen_recorder\screen_recorder.exe（绿色单文件）
rem  随包内置：ffmpeg（imageio-ffmpeg 自带）+ 音频库（本地 vendor，可选）
rem ====================================================================
cd /d "%~dp0"
set "OUT=dist\screen_recorder"

echo [1/5] 检查 Python 与 PyInstaller ...
python --version >nul 2>&1 || (echo 未找到 python & pause & exit /b 1)
python -m PyInstaller --version >nul 2>&1 || python -m pip install --quiet pyinstaller

echo [2/5] 安装音频采集库（可选，用于录系统声）...
python -c "import pyaudiowpatch" >nul 2>&1
if errorlevel 1 (
    echo 安装 pyaudiowpatch 到本地 vendor ...
    python -m pip install --quiet --target "%~dp0vendor" pyaudiowpatch 2>nul
)

echo [3/5] 定位内置 ffmpeg ...
python -c "import imageio_ffmpeg,os; print(os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe()))" > _ffmpeg_dir.txt 2>nul
set "FFM_DIR="
if exist "_ffmpeg_dir.txt" (
    set /a _i=0
    for /f "delims=" do set "FFM_DIR=%%~npi" in ('set /p=<_ffmpeg_dir.txt') 2>nul
    rem 上面 for 的 %%~npi 会把值当路径取父目录，改直接用 set /p
    set /a _i=0
    set "FFM_DIR="
    set /p FFM_DIR=<_ffmpeg_dir.txt
    if not "%FFM_DIR%"=="" if exist "%FFM_DIR%" (
        echo   内置 ffmpeg 目录：%FFM_DIR%
    ) else (
        echo   [提示] 找不到内置 ffmpeg，运行 exe 的机器需 ffmpeg 在 PATH
    )
)
del _ffmpeg_dir.txt 2>nul

echo [4/5] 组装参数 ...
set "VENDOR_ARGS="
if exist "vendor" set "VENDOR_ARGS=--add-data "vendor;vendor""
set "FFM_ARGS="
if not "%FFM_DIR%"=="" if exist "%FFM_DIR%" (
    set "FFM_ARGS=--add-data "%FFM_DIR%;binaries""
)

echo [5/5] 开始 PyInstaller 打包 ...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name screen_recorder ^
    --hidden-import tkinter ^
    --hidden-import tkinter.ttk ^
    --hidden-import mss ^
    --collect-all imageio_ffmpeg ^
    --collect-all mss ^
    %VENDOR_ARGS% %FFM_ARGS% ^
    screen_recorder.py

if errorlevel 1 (
    echo [失败] 打包出错，见上方日志。
    pause
    exit /b 1
)

rem 整理输出
if exist "%OUT%" rmdir /s /q "%OUT%"
if exist "dist\screen_recorder.exe" (
    mkdir "%OUT%" 2>nul
    copy /y "dist\screen_recorder.exe" "%OUT%\screen_recorder.exe" >nul
    copy /y "README.md" "%OUT%\README.txt" >nul
)
echo.
echo ====================================================
echo  完成！可执行文件：%OUT%\screen_recorder.exe
echo  - 单文件绿色版，可拷到其它 Windows 机器直接运行
echo  - 已内置 ffmpeg 与音频库，无需再装 Python 依赖
echo  - 运行后在 exe 所在目录生成 outputs 存录屏（请保持可写）
echo  - 首次运行若被 SmartScreen 拦截，点"仍要运行"
echo ====================================================
pause
