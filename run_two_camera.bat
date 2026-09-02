@echo off
setlocal
set "RIG_PYTHON=C:\Users\sippylab\anaconda3\envs\rig\python.exe"

if not exist "%RIG_PYTHON%" (
    echo The rig Python was not found:
    echo   %RIG_PYTHON%
    echo Activate the rig environment and run: python -m two_camera
    pause
    exit /b 1
)

cd /d "%~dp0"
"%RIG_PYTHON%" -m two_camera %*
if errorlevel 1 (
    echo.
    echo The recorder exited with an error.
    pause
)

