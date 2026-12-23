@echo off
rem ============================================================================
rem  ExamGuard Rover - start the server and open the dashboard
rem
rem    start.bat          ask: real car or simulator
rem    start.bat real     real car (Pico 2 W over Wi-Fi, port 8080)
rem    start.bat sim      virtual car, no hardware needed
rem
rem  First run: creates .venv and installs requirements-local.txt (a few minutes).
rem  Dashboard: http://localhost:8000   -   Ctrl+C stops the server.
rem ============================================================================
setlocal EnableExtensions DisableDelayedExpansion
title ExamGuard Rover - server
cd /d "%~dp0"
set "PYTHONUTF8=1"

echo.
echo  ============================================================
echo   ExamGuard Rover - server
echo  ============================================================
echo.

rem ---------------------------------------------------------------- Python
call :find_venv
if defined VPY goto :have_venv
call :find_python
if errorlevel 1 goto :fail
echo Creating the Python environment in .venv ...
%PY% -m venv .venv
if errorlevel 1 goto :fail
call :find_venv
if not defined VPY goto :fail
:have_venv

rem Install packages on the first run, or when the requirements have changed
fc /b requirements-local.txt ".venv\requirements.installed" >nul 2>&1
if errorlevel 1 goto :install
"%VPY%" -c "import fastapi, uvicorn, sklearn, numpy, joblib" >nul 2>&1
if not errorlevel 1 goto :deps_ok
:install
echo Installing the server packages (first run only, this takes a few minutes) ...
"%VPY%" -m pip install --disable-pip-version-check --upgrade pip >nul 2>&1
"%VPY%" -m pip install --disable-pip-version-check -r requirements-local.txt
if errorlevel 1 goto :pip_fail
copy /y requirements-local.txt ".venv\requirements.installed" >nul
:deps_ok
echo Packages ready.

rem ------------------------------------------------------------------ Mode
set "MODE=%~1"
if /i "%MODE%"=="sim" goto :mode_sim
if /i "%MODE%"=="--sim" goto :mode_sim
if /i "%MODE%"=="real" goto :mode_real
echo.
echo   [1] Real car   (Pico 2 W over Wi-Fi)
echo   [2] Simulator  (virtual car, no hardware)
echo.
choice /c 12 /n /m "Choose 1 or 2: "
if errorlevel 2 goto :mode_sim

:mode_real
set "RUN_ARGS="
echo.
echo Mode: real car
call :check_car_settings
if errorlevel 1 exit /b 1
call :check_firewall
goto :mode_done

:mode_sim
set "RUN_ARGS=--sim"
echo.
echo Mode: simulator (no hardware)
:mode_done

rem ------------------------------------------------------------ Port check
netstat -ano -p tcp | findstr /r /c:":8000 .*LISTENING" >nul
if errorlevel 1 goto :port_ok
echo.
echo [warning] Port 8000 is already in use - is the server already running in
echo           another window? Close it first, then run start.bat again.
pause
exit /b 1
:port_ok

rem ----------------------------------------------------------------- Run
rem Open the dashboard as soon as the server answers (waits up to 60 s)
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 60; $i++) { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 http://localhost:8000 | Out-Null; break } catch { Start-Sleep -Seconds 1 } }; Start-Process 'http://localhost:8000'"

echo.
echo Dashboard: http://localhost:8000   (opens in your browser)
echo Press Ctrl+C to stop the server.
echo.
"%VPY%" server\run.py %RUN_ARGS%
echo.
echo Server stopped.
pause
exit /b 0

rem ============================================================== helpers
:check_car_settings
rem Warn when the car was set up for a different laptop IP address
set "LAN_IP="
set "CAR_IP="
"%VPY%" -c "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('8.8.8.8', 80)); print(s.getsockname()[0])" > "%TEMP%\eg_ip.txt" 2>nul
set /p LAN_IP=<"%TEMP%\eg_ip.txt"
if not exist "firmware\secrets.py" (
    echo [note] The car has not been set up yet: run setup_pico.bat with the Pico plugged in.
    exit /b 0
)
"%VPY%" -c "import runpy; print(runpy.run_path('firmware/secrets.py').get('SERVER_IP', ''))" > "%TEMP%\eg_sip.txt" 2>nul
set /p CAR_IP=<"%TEMP%\eg_sip.txt"
if not defined LAN_IP exit /b 0
if "%CAR_IP%"=="%LAN_IP%" (
    echo Laptop IP %LAN_IP% matches the car's settings.
    exit /b 0
)
echo.
echo [warning] This laptop's IP is %LAN_IP%, but the car is set to reach %CAR_IP%.
echo           The car will not connect. Plug the Pico in and run setup_pico.bat
echo           to update it, then start the server again.
echo.
choice /c YN /m "Start the server anyway"
if errorlevel 2 exit /b 1
exit /b 0

:check_firewall
rem The car connects to this laptop on TCP 8080: allow it through Windows Firewall
netsh advfirewall firewall show rule name="ExamGuard car link (TCP 8080)" >nul 2>&1
if not errorlevel 1 exit /b 0
net session >nul 2>&1
if errorlevel 1 (
    echo [note] If Windows Firewall asks about Python, click "Allow" so the car can
    echo        connect. Or right-click start.bat, "Run as administrator", once.
    exit /b 0
)
netsh advfirewall firewall add rule name="ExamGuard car link (TCP 8080)" dir=in action=allow protocol=TCP localport=8080 profile=private,public >nul
if not errorlevel 1 echo Firewall rule added: incoming TCP 8080 allowed for the car.
exit /b 0

:find_venv
set "VPY="
if exist ".venv\Scripts\python.exe" set "VPY=%CD%\.venv\Scripts\python.exe"
if not defined VPY if exist ".venv\bin\python.exe" set "VPY=%CD%\.venv\bin\python.exe"
exit /b 0

:find_python
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 && set "PY=py -3"
if defined PY exit /b 0
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 && set "PY=python"
if defined PY exit /b 0
echo [error] Python 3.12 or newer was not found.
echo         Install it from https://www.python.org/downloads/
echo         and tick "Add python.exe to PATH" during the install.
exit /b 1

:pip_fail
echo.
echo [error] Installing the packages failed - see the message above.
echo         Check the internet connection and run start.bat again.
pause
exit /b 1

:fail
echo.
echo [error] Start-up stopped - see the message above.
pause
exit /b 1
