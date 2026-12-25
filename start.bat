@echo off
rem Starts the app. The first run downloads everything it needs (Python, Tesseract
rem and the Python packages) into the .runtime folder next to this script. Nothing
rem is installed anywhere else, so deleting this folder removes the app completely.
setlocal
cd /d "%~dp0"

set "RUNTIME=%~dp0.runtime"
set "ENV_DIR=%RUNTIME%\env"
set "PY=%ENV_DIR%\python.exe"

rem micromamba is a single-file downloader for ready-made programs. To update it,
rem change the version and copy the new checksum from its release page.
set "MAMBA=%RUNTIME%\micromamba.exe"
set "MAMBA_URL=https://github.com/mamba-org/micromamba-releases/releases/download/2.10.0-1/micromamba-win-64.exe"
set "MAMBA_SUM=6435d25936a58e4c23c83429f5e9d925405929725a10107aa2c6b38527eadb79"

rem Ignore any other Python setup on this computer.
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"

rem Each step leaves a copy of the list it installed, so an interrupted setup or a
rem changed list makes it run again.
fc /b environment.yml "%ENV_DIR%\.installed-environment.yml" >nul 2>&1
if errorlevel 1 call :install_programs
if errorlevel 1 goto :fail

set "PATH=%ENV_DIR%;%ENV_DIR%\Library\bin;%ENV_DIR%\Scripts;%PATH%"

fc /b requirements.txt "%ENV_DIR%\.installed-requirements.txt" >nul 2>&1
if errorlevel 1 call :install_packages
if errorlevel 1 goto :fail

echo [run] Starting the app - your browser will open shortly.
echo       Close this window (or press Ctrl+C) to stop the server.
rem Keep this on one line: an update replaces this file while the app is running, and
rem Windows would carry on reading the new file from the middle.
"%PY%" app.py && exit /b 0
goto :fail


:install_programs
setlocal
echo [setup] First run: downloading Python and Tesseract (about 300 MB).
echo         This happens only once and needs an internet connection.
rem Clear whatever an interrupted or outdated setup left behind.
if exist "%ENV_DIR%" rmdir /s /q "%ENV_DIR%"
if exist "%RUNTIME%\downloads" rmdir /s /q "%RUNTIME%\downloads"
if not exist "%RUNTIME%\home" mkdir "%RUNTIME%\home"
if exist "%MAMBA%" del /q "%MAMBA%"
curl.exe -fL --retry 3 --progress-bar -o "%MAMBA%" "%MAMBA_URL%"
if errorlevel 1 exit /b 1
if not exist "%MAMBA%" exit /b 1
certutil -hashfile "%MAMBA%" SHA256 | find /i "%MAMBA_SUM%" >nul
if errorlevel 1 echo [ERROR] The downloaded setup tool is damaged.& exit /b 1
rem The home folder points into .runtime because micromamba keeps notes there.
set "USERPROFILE=%RUNTIME%\home"
set "HOME=%RUNTIME%\home"
set "MAMBA_ROOT_PREFIX=%RUNTIME%\downloads"
"%MAMBA%" create --yes --no-rc --override-channels --channel conda-forge --prefix "%ENV_DIR%" --file environment.yml
if errorlevel 1 exit /b 1
copy /y environment.yml "%ENV_DIR%\.installed-environment.yml" >nul
del /q "%MAMBA%"
rmdir /s /q "%RUNTIME%\downloads"
rmdir /s /q "%RUNTIME%\home"
exit /b 0


:install_packages
setlocal
echo [setup] Installing the Python packages ...
set "UV_CACHE_DIR=%RUNTIME%\downloads"
"%ENV_DIR%\Library\bin\uv.exe" pip install --no-config --python "%PY%" -r requirements.txt
if errorlevel 1 exit /b 1
copy /y requirements.txt "%ENV_DIR%\.installed-requirements.txt" >nul
rmdir /s /q "%RUNTIME%\downloads"
exit /b 0


:fail
echo.
echo [ERROR] Startup failed. See the messages above.
echo         If this was the first run, check your internet connection.
echo         To start over, delete the .runtime folder and run this again.
pause
exit /b 1
