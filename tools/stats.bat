@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
cd /d "%~dp0.."
REM Portable mode: if webui.bat created .portable, use the same uv cache and Python in the app folder
if exist ".portable" (
    set "UV_CACHE_DIR=%~dp0..\.uv\cache"
    set "UV_PYTHON_INSTALL_DIR=%~dp0..\.uv\python"
    set "UV_PYTHON_PREFERENCE=only-managed"
    set "UV_PROJECT_ENVIRONMENT=%~dp0..\.uv\venv-windows"

    REM Relocate venv on drive letter change so uv reuses it without recreation
    if exist "%~dp0..\.uv\venv-windows\pyvenv.cfg" (
        for /d %%D in ("%~dp0..\.uv\python\cpython-*") do (
            if exist "%%D\python.exe" (
                (for /f "usebackq delims=" %%L in ("%~dp0..\.uv\venv-windows\pyvenv.cfg") do (
                    echo %%L | findstr /b /c:"home = " >nul && (echo home = %%D) || (echo %%L)
                )) > "%~dp0..\.uv\venv-windows\pyvenv.cfg.tmp" 2>nul
                if exist "%~dp0..\.uv\venv-windows\pyvenv.cfg.tmp" move /y "%~dp0..\.uv\venv-windows\pyvenv.cfg.tmp" "%~dp0..\.uv\venv-windows\pyvenv.cfg" >nul 2>&1
            )
        )
    )
)
REM The same uv as webui.bat: installed on this computer, or the one it put into .uv
set "UV=uv"
if exist ".portable" if exist ".uv\uv.exe" (
    set "UV=.uv\uv.exe"
    goto :run
)
where uv >nul 2>&1
if not errorlevel 1 goto :run
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if exist "%UV%" goto :run
set "UV=.uv\uv.exe"
if exist "%UV%" goto :run
echo [!] uv not found. Run webui.bat once - it installs uv automatically.
pause
exit /b 1

:run
"%UV%" run --no-dev core\main.py stats
echo.
pause
