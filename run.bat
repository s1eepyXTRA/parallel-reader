@echo off
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
    echo uv not found. Install it from https://docs.astral.sh/uv/
    pause
    exit /b 1
)
if not exist data mkdir data
rem The environment lives on a short path: Windows cannot load the OCR DLL from deep folders.
set "UV_PROJECT_ENVIRONMENT=%LOCALAPPDATA%\ParallelReader\venv"
if exist "%UV_PROJECT_ENVIRONMENT%\Scripts\python.exe" goto installed
echo First launch: downloading components, this can take a few minutes.
echo The app will open in your browser when it is ready.
goto run
:installed
rem Already installed, so nothing to watch: continue in a minimized window.
if defined PARALLEL_MINIMIZED goto run
set PARALLEL_MINIMIZED=1
start "Parallel Reader" /min cmd /c "%~f0"
exit /b
:run
echo Parallel Reader is running. Closing this window stops the app.
uv run --python 3.12 python -m app 2>>data\launch.log
if errorlevel 1 (
    echo The app stopped with an error. Details: data\launch.log and data\app.log
    pause
)
