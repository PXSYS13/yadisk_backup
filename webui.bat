@echo off
chcp 65001 >nul 2>&1
title Yandex.Disk Backup
REM cmd cannot work in a network folder (\\server\share): pushd gives it a temporary drive letter
cd /d "%~dp0" 2>nul || pushd "%~dp0"
if not exist "webui.py" goto :nofiles
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "VENV_REBUILT="
REM Started together with Windows: work quietly, without opening the page in the browser
if /i "%~1"=="--no-browser" set "YADISK_NO_BROWSER=1"

REM Portable mode: the .portable marker keeps the uv cache, managed Python and virtual
REM environments inside the app folder, so the folder can be moved between computers without re-downloading.
if exist ".portable" (
    set "UV_CACHE_DIR=%~dp0.uv\cache"
    set "UV_PYTHON_INSTALL_DIR=%~dp0.uv\python"
    set "UV_PYTHON_PREFERENCE=only-managed"
    set "UV_PROJECT_ENVIRONMENT=%~dp0.uv\venv-windows"

    REM Relocate venv on drive letter change so uv reuses it without recreation
    if exist "%~dp0.uv\venv-windows\pyvenv.cfg" (
        for /d %%D in ("%~dp0.uv\python\cpython-*") do (
            if exist "%%D\python.exe" (
                (for /f "usebackq delims=" %%L in ("%~dp0.uv\venv-windows\pyvenv.cfg") do (
                    echo %%L | findstr /b /c:"home = " >nul && (echo home = %%D) || (echo %%L)
                )) > "%~dp0.uv\venv-windows\pyvenv.cfg.tmp" 2>nul
                if exist "%~dp0.uv\venv-windows\pyvenv.cfg.tmp" move /y "%~dp0.uv\venv-windows\pyvenv.cfg.tmp" "%~dp0.uv\venv-windows\pyvenv.cfg" >nul 2>&1
            )
        )
    )
)

REM uv version and SHA-256 of its official Windows archives (github.com/astral-sh/uv/releases).
REM uv.exe is unpacked into the .uv folder next to this file, only if the archive matches.
REM Nothing downloaded is run as a script; PATH and the registry are not touched.
set "UV_VERSION=0.13.4"
set "UV_ZIP_SHA256_X64=ccec7508a07d9933d7cb1261880633efcf1f30d6e6eddab21823f1dae6f23225"
set "UV_ZIP_SHA256_ARM64=c4bc5a9534b2bb6a12fe29ea748445e1a6f9cb7bb275211c4fb74c52ecf317a5"
set "UV_ZIP_SHA256_X86=b450f623b34bf85322bbc656d5879915acd818dc5b05fc2d33e343da26799e37"

echo ============================================================
echo   Yandex.Disk Backup
echo ============================================================
echo.

REM uv manages Python and all dependencies (pyproject.toml + uv.lock); --no-dev skips test tools.
REM Use the uv already on this computer, else the one in .uv, else download it once.
REM Paths below are relative to this folder (cd above): curl and tar get no non-ASCII names.
set "UV=uv"
if exist ".portable" if exist ".uv\uv.exe" (
    set "UV=.uv\uv.exe"
    goto :yadisk_run
)
where uv >nul 2>&1
if not errorlevel 1 if not exist ".portable" goto :yadisk_run
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if exist "%UV%" if not exist ".portable" goto :yadisk_run
set "UV=.uv\uv.exe"
if exist "%UV%" goto :yadisk_run

echo [setup] uv not found. Downloading uv %UV_VERSION% into the .uv folder - runs ONLY ONCE...
echo.
REM curl and tar come with Windows 10 since version 1803
where curl.exe >nul 2>&1
if errorlevel 1 goto :uvold
where tar.exe >nul 2>&1
if errorlevel 1 goto :uvold
set "UV_ARCH=x86_64"
set "UV_ZIP_SHA256=%UV_ZIP_SHA256_X64%"
if /i "%PROCESSOR_ARCHITECTURE%"=="x86" if not defined PROCESSOR_ARCHITEW6432 set "UV_ARCH=i686"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "UV_ARCH=aarch64"
if /i "%PROCESSOR_ARCHITEW6432%"=="ARM64" set "UV_ARCH=aarch64"
if "%UV_ARCH%"=="i686" set "UV_ZIP_SHA256=%UV_ZIP_SHA256_X86%"
if "%UV_ARCH%"=="aarch64" set "UV_ZIP_SHA256=%UV_ZIP_SHA256_ARM64%"
set "UV_ZIP=.uv\uv-%UV_VERSION%.zip"
set "UV_ZIP_URL=https://github.com/astral-sh/uv/releases/download/%UV_VERSION%/uv-%UV_ARCH%-pc-windows-msvc.zip"
if not exist .uv mkdir .uv
curl.exe --fail --location --retry 3 --progress-bar --output "%UV_ZIP%" "%UV_ZIP_URL%"
if errorlevel 1 goto :uvfail
powershell -NoProfile -Command "if ((Get-FileHash -Algorithm SHA256 -LiteralPath $env:UV_ZIP).Hash -ne $env:UV_ZIP_SHA256) { exit 1 }"
if errorlevel 1 goto :uvbad
tar -xf "%UV_ZIP%" -C .uv uv.exe
if errorlevel 1 goto :uvfail
del "%UV_ZIP%" >nul 2>&1
if not exist "%UV%" goto :uvfail
echo.
echo [OK] uv installed.
echo.

:yadisk_run
if exist ".venv" if not exist ".venv\Scripts\python.exe" if not exist ".venv\python.exe" rmdir /s /q ".venv"
set "YADISK_RESTART_CODE=75"
set "PY_VER=3.13"
if exist ".python-version" set /p PY_VER=<".python-version"
set "PY_VER=%PY_VER: =%"
set "RUN_PY=%PY_VER%"
echo [*] Starting via uv (first run downloads Python and dependencies, 1-2 min)...
echo.
"%UV%" sync --frozen --no-dev --extra people --python "%PY_VER%"
if errorlevel 1 (
    echo.
    echo [!] Trying compatible People Sorter set for older systems...
    echo.
    "%UV%" sync --frozen --no-dev --extra people-legacy --python 3.12
    if not errorlevel 1 (
        set "RUN_PY=3.12"
    ) else (
        echo.
        echo [!] People Sorter dependencies are unavailable on this system - starting backup without it...
        echo.
        "%UV%" sync --frozen --no-dev --python "%PY_VER%"
        if errorlevel 1 goto :yadisk_failed
    )
)
(
    "%UV%" run --no-sync --no-dev --python "%RUN_PY%" webui.py
    if errorlevel 75 if not errorlevel 76 (
        echo.
        echo [*] Update installed, restarting...
        echo.
        goto :yadisk_run
    )
    if errorlevel 1 goto :yadisk_failed
    goto :yadisk_stopped
)

:yadisk_failed
REM uv does not repair every damaged .venv. If its Python does not start, build .venv again and
REM retry - once per launch, so this never loops. There is nothing of yours in .venv.
if defined VENV_REBUILT goto :yadisk_stopped
if not exist ".venv" goto :yadisk_stopped
REM An empty python.exe (power went off during the installation) must not be started:
REM Windows would cover the whole screen with an error window
for %%F in (".venv\Scripts\python.exe") do if "%%~zF"=="0" goto :venv_rebuild
".venv\Scripts\python.exe" -I -c "import sys; sys.exit(sys.prefix == sys.base_prefix)" >nul 2>&1
if %errorlevel% equ 0 goto :yadisk_stopped
:venv_rebuild
set "VENV_REBUILT=1"
echo.
echo [!] The .venv folder is damaged - rebuilding it. Your files and settings are not touched...
echo.
rd /s /q ".venv" >nul 2>&1
goto :yadisk_run

:nofiles
REM Started right inside the ZIP window: Windows unpacks only this one file
echo.
echo [!] The program files are not here. Unpack the whole archive into a folder
echo     and run webui.bat from that folder.
echo.
pause
exit /b 1

:uvbad
del "%UV_ZIP%" >nul 2>&1
echo.
echo [!] The downloaded uv archive does not match the expected checksum - not using it.
echo     Run this file again later, or install uv manually:
echo     https://docs.astral.sh/uv/getting-started/installation/
echo.
pause
exit /b 1

:uvold
echo.
echo [!] This Windows is too old to download uv by itself (no curl or tar: Windows 10 before 1803).
echo     Install uv manually and run this file again:
echo     https://docs.astral.sh/uv/getting-started/installation/
echo.
start "" "https://docs.astral.sh/uv/getting-started/installation/"
pause
exit /b 1

:uvfail
del "%UV_ZIP%" >nul 2>&1
echo.
echo [!] Could not install uv automatically.
echo     Check the internet connection and run this file again, or install uv manually:
echo     https://docs.astral.sh/uv/getting-started/installation/
echo.
start "" "https://docs.astral.sh/uv/getting-started/installation/"
pause
exit /b 1

:yadisk_stopped
echo.
echo ============================================================
echo   Server stopped.
echo ============================================================
REM Give back the temporary drive letter, if there was one
popd
pause
