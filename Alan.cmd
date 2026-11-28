@echo off
rem Alan's launcher -- desktop without the PowerShell tax.
rem
rem This used to hand off to scripts\run.ps1, which meant every `alan` paid
rem ~0.5s for a PowerShell process plus its sidecar bookkeeping before Python
rem even started. The chat prompt should draw in the next moment, not the
rem next few seconds, so the fast door is cmd itself: set the environment,
rem run Python, exit. scripts\run.ps1 remains the full console launcher, and
rem `voice` still routes through it because that flow must wait for its model.
setlocal

set "ALAN_HOME=%~dp0"
if "%ALAN_HOME:~-1%"=="\" set "ALAN_HOME=%ALAN_HOME:~0,-1%"

rem Self-contained Python environment: nothing is read from a host Python
rem install. Ollama uses the verified host install on 11434 and its model
rem store so the configured qwen3.5/qwen3-vl models are available after a
rem restart; the bundled fallback is only started on that same port.
set "PYTHONPATH=%ALAN_HOME%\src"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "OLLAMA_MODELS=%USERPROFILE%\.ollama\models"
set "OLLAMA_HOST=127.0.0.1:11434"
set "PATH=%ALAN_HOME%\env\python;%ALAN_HOME%\env\python\Scripts;%PATH%"

if /i "%~1"=="voice" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%ALAN_HOME%\scripts\run.ps1" %*
    exit /b %ERRORLEVEL%
)

rem A bare launch / double-click opens the desktop UI. Pass "chat" or any
rem other command explicitly to use Alan's command-line interface.
if "%~1"=="" (
    if exist "%ALAN_HOME%\.venv\Scripts\python.exe" (
        "%ALAN_HOME%\.venv\Scripts\python.exe" -c "import PySide6" >nul 2>&1
        if errorlevel 1 (
            echo Alan Desktop needs PySide6. Install requirements.txt in .venv.
            exit /b 1
        )
        "%ALAN_HOME%\.venv\Scripts\python.exe" "%ALAN_HOME%\run_desktop.py"
    ) else if exist "%ALAN_HOME%\env\python\python.exe" (
        "%ALAN_HOME%\env\python\python.exe" -c "import PySide6" >nul 2>&1
        if errorlevel 1 (
            echo Alan Desktop needs PySide6. Install requirements.txt in env\python.
            exit /b 1
        )
        "%ALAN_HOME%\env\python\python.exe" "%ALAN_HOME%\run_desktop.py"
    ) else (
        echo Alan Desktop needs a Python environment. Create .venv and install requirements.txt.
        exit /b 1
    )
) else (
    "%ALAN_HOME%\env\python\python.exe" -m alan %*
)
exit /b %ERRORLEVEL%
