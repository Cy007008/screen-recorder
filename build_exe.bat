@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
rem ============================================================
rem  One-click PyInstaller build -> single-file Windows exe
rem  Output: dist\screen_recorder\screen_recorder.exe
rem  Bundles: built-in ffmpeg (imageio-ffmpeg) + audio lib (vendor, optional)
rem  Usage: double-click, or run "build_exe.bat" in this folder
rem ============================================================
cd /d "%~dp0"
set "OUT=dist\screen_recorder"

echo [1/5] Checking Python and PyInstaller ...
python --version >nul 2>&1 || (echo Python not found. & pause & exit /b 1)
python -m PyInstaller --version >nul 2>&1 || python -m pip install --quiet pyinstaller

echo [2/5] Installing audio capture library (optional, for system sound) ...
python -c "import pyaudiowpatch" >nul 2>&1
if errorlevel 1 (
    echo Installing pyaudiowpatch into local vendor dir ...
    python -m pip install --quiet --target "%~dp0vendor" pyaudiowpatch 2>nul
)

echo [3/5] Locating built-in ffmpeg ...
rem Let python emit the exact --add-data arg (avoids batch path-parsing bugs)
python -c "import imageio_ffmpeg,os; d=os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe()); print('--add-data '+d+';binaries')" > _ffmpeg_arg.txt 2>nul
set "FFM_ARG="
if exist "_ffmpeg_arg.txt" (
    set /p FFM_ARG=<_ffmpeg_arg.txt
)
del _ffmpeg_arg.txt 2>nul
if defined FFM_ARG (
    echo   Built-in ffmpeg arg: %FFM_ARG%
) else (
    echo   [WARN] built-in ffmpeg not found; target machine needs ffmpeg on PATH
)

echo [4/5] Assembling arguments ...
set "VENDOR_ARGS="
if exist "vendor" (
    set "VENDOR_ARGS=--add-data vendor;vendor"
    echo   Audio lib dir: vendor (will be bundled)
)

echo [5/5] Running PyInstaller ...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name screen_recorder ^
    --hidden-import tkinter ^
    --hidden-import tkinter.ttk ^
    --hidden-import mss ^
    --collect-all imageio_ffmpeg ^
    --collect-all mss ^
    %VENDOR_ARGS% %FFM_ARG% ^
    screen_recorder.py

if errorlevel 1 (
    echo [FAIL] build error, see log above.
    pause
    exit /b 1
)

rem Organize output into a clean folder
if exist "%OUT%" rmdir /s /q "%OUT%"
if exist "dist\screen_recorder.exe" (
    mkdir "%OUT%" 2>nul
    copy /y "dist\screen_recorder.exe" "%OUT%\screen_recorder.exe" >nul
    copy /y "README.md" "%OUT%\README.txt" >nul
)

echo.
echo ============================================================
echo  Done! Executable: %OUT%\screen_recorder.exe
echo  - Single-file portable build; copy to other Windows machines
echo  - ffmpeg and audio lib are bundled; no Python install needed
echo  - On run it creates "outputs" next to the exe (keep it writable)
echo  - If SmartScreen warns on first run, click "Run anyway"
echo ============================================================
rem Only pause in interactive (non-CI) sessions
if not defined CI pause
