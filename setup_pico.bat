@echo off
rem ============================================================================
rem  ExamGuard Rover - one-click Pico 2 W setup
rem
rem  1. Creates the Python environment (.venv) and installs mpremote
rem  2. Asks how the car connects:
rem       online  nothing to type here: Wi-Fi is set from a phone afterwards
rem       laptop  asks for the Wi-Fi and this laptop's IP -> firmware\secrets.py
rem  3. Installs MicroPython if the Pico is in BOOTSEL mode (needs a .uf2)
rem  4. Copies the firmware to the Pico and restarts it
rem
rem  Online: needed once per car. Laptop: again when the Wi-Fi or laptop IP changes.
rem ============================================================================
setlocal EnableExtensions DisableDelayedExpansion
title ExamGuard Rover - Pico setup
cd /d "%~dp0"

echo.
echo  ============================================================
echo   ExamGuard Rover - Pico 2 W setup
echo  ============================================================
echo.

rem ---------------------------------------------------------------- 1. Python
call :find_venv
if defined VPY goto :have_venv
call :find_python
if errorlevel 1 goto :fail
echo [1/4] Creating the Python environment in .venv ...
%PY% -m venv .venv
if errorlevel 1 goto :fail
call :find_venv
if not defined VPY goto :fail
:have_venv
echo [1/4] Python environment: %VPY%

"%VPY%" -m pip show -q mpremote >nul 2>&1
if not errorlevel 1 goto :have_mpremote
echo       Installing mpremote (talks to the Pico over USB) ...
"%VPY%" -m pip install --disable-pip-version-check -q mpremote
if errorlevel 1 goto :fail
:have_mpremote

rem ------------------------------------------------------- 2. Wi-Fi settings
echo.
echo [2/4] How should the car connect?
echo       [1] Online dashboard (recommended) - no laptop needed after this setup
echo       [2] This laptop - works without internet, needs start.bat running
choice /c 12 /n /m "      Choose 1 or 2: "
if errorlevel 2 goto :laptop_wifi
set "ONLINE=1"
goto :settings_done

:laptop_wifi
set "ONLINE="
echo.
echo       Wi-Fi settings
set "LAN_IP="
"%VPY%" -c "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('8.8.8.8', 80)); print(s.getsockname()[0])" > "%TEMP%\eg_ip.txt" 2>nul
set /p LAN_IP=<"%TEMP%\eg_ip.txt"
if defined LAN_IP (
    echo       This laptop's IP address: %LAN_IP%
) else (
    echo       Could not detect this laptop's IP address - is Wi-Fi connected?
)

set "WIFI_SSID="
set "WIFI_PASSWORD="
set "SERVER_IP=%LAN_IP%"
if not exist "firmware\secrets.py" goto :ask_wifi

rem Existing settings: show them and offer to keep them
set "OLD_SSID="
set "OLD_IP="
"%VPY%" -c "import runpy; print(runpy.run_path('firmware/secrets.py').get('WIFI_SSID', ''))" > "%TEMP%\eg_ssid.txt" 2>nul
"%VPY%" -c "import runpy; print(runpy.run_path('firmware/secrets.py').get('SERVER_IP', ''))" > "%TEMP%\eg_sip.txt" 2>nul
set /p OLD_SSID=<"%TEMP%\eg_ssid.txt"
set /p OLD_IP=<"%TEMP%\eg_sip.txt"
echo.
echo       Saved settings (firmware\secrets.py):
echo         Wi-Fi network : %OLD_SSID%
echo         Server IP     : %OLD_IP%
choice /c YN /m "      Keep these settings"
if errorlevel 2 (
    set "WIFI_SSID=%OLD_SSID%"
    goto :ask_wifi
)
if not defined LAN_IP goto :settings_done
if "%OLD_IP%"=="%LAN_IP%" goto :settings_done
echo.
echo       The car is set to reach %OLD_IP%, but this laptop is now %LAN_IP%.
choice /c YN /m "      Update the car to %LAN_IP%"
if errorlevel 2 goto :settings_done
"%VPY%" -c "import os, re; p='firmware/secrets.py'; s=open(p, encoding='utf-8').read(); s=re.sub(r'(?m)^SERVER_IP\s*=.*$', 'SERVER_IP = %%r' %% os.environ['LAN_IP'], s); open(p, 'w', encoding='utf-8').write(s)"
if errorlevel 1 goto :fail
echo       Updated SERVER_IP to %LAN_IP%.
goto :settings_done

:ask_wifi
echo.
echo       The Wi-Fi must be 2.4 GHz and the same network this laptop is on.
:ask_ssid
if defined WIFI_SSID (
    set /p "WIFI_SSID=      Wi-Fi name [%WIFI_SSID%]: "
) else (
    set /p "WIFI_SSID=      Wi-Fi name: "
)
if not defined WIFI_SSID goto :ask_ssid
set /p "WIFI_PASSWORD=      Wi-Fi password: "
if defined LAN_IP (
    set /p "SERVER_IP=      Laptop IP [%LAN_IP%]: "
) else (
    set /p "SERVER_IP=      Laptop IP (run ipconfig to find it): "
)
if not defined SERVER_IP goto :ask_wifi
"%VPY%" -c "import os; e=os.environ; open('firmware/secrets.py', 'w', encoding='utf-8').write('# Created by setup_pico.bat (git-ignored). Run setup_pico.bat again to change.\nWIFI_SSID = %%r\nWIFI_PASSWORD = %%r\nSERVER_IP = %%r\n' %% (e['WIFI_SSID'], e.get('WIFI_PASSWORD', ''), e['SERVER_IP']))"
if errorlevel 1 goto :fail
echo       Saved firmware\secrets.py
:settings_done

rem ------------------------------------------------------- 3. Find the Pico
echo.
echo [3/4] Looking for the Pico ...
:detect_pico
"%VPY%" -m mpremote connect list > "%TEMP%\eg_ports.txt" 2>nul
findstr /i "2e8a:" "%TEMP%\eg_ports.txt" >nul
if not errorlevel 1 goto :pico_ready

set "BOOT_DRIVE="
for %%D in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do if exist "%%D:\INFO_UF2.TXT" set "BOOT_DRIVE=%%D:"
if defined BOOT_DRIVE goto :flash_micropython

echo.
echo       No Pico found. Check that:
echo         - the USB cable carries data (many charge-only cables do not)
echo         - MicroPython is installed. If it is not, hold the BOOTSEL button
echo           while plugging the Pico in; it then appears as a drive.
echo         - Thonny or another program is not holding the Pico's port open
choice /c RQ /m "      [R]etry or [Q]uit"
if errorlevel 2 goto :quit
goto :detect_pico

:flash_micropython
echo       Pico found in BOOTSEL mode on %BOOT_DRIVE% - MicroPython needs installing.
findstr /i "RP2350" "%BOOT_DRIVE%\INFO_UF2.TXT" >nul
if errorlevel 1 echo       [warning] This board is not an RP2350. The project needs a Pico 2 W.
set "UF2="
for %%F in ("firmware\*.uf2") do set "UF2=%%~fF"
if defined UF2 goto :copy_uf2
echo.
echo       No MicroPython file (.uf2) in the firmware folder.
echo       Opening the download page: get the latest "RPI_PICO2_W" .uf2 release,
echo       save it into the firmware folder, then come back here.
start "" "https://micropython.org/download/RPI_PICO2_W/"
pause
goto :detect_pico

:copy_uf2
echo %UF2% | findstr /i "PICO2_W" >nul
if errorlevel 1 echo       [warning] %UF2% does not look like the RPI_PICO2_W build.
echo       Installing %UF2% ...
copy /y "%UF2%" "%BOOT_DRIVE%\" >nul
if errorlevel 1 goto :fail
echo       Waiting for the Pico to restart with MicroPython ...
set /a WAITED=0
:wait_reboot
timeout /t 2 /nobreak >nul
set /a WAITED+=2
"%VPY%" -m mpremote connect list > "%TEMP%\eg_ports.txt" 2>nul
findstr /i "2e8a:" "%TEMP%\eg_ports.txt" >nul
if not errorlevel 1 goto :pico_ready
if %WAITED% lss 30 goto :wait_reboot
echo       The Pico did not come back. Unplug it, plug it in again (without BOOTSEL).
pause
goto :detect_pico

:pico_ready
for /f "tokens=1" %%P in ('findstr /i "2e8a:" "%TEMP%\eg_ports.txt"') do set "PICO_PORT=%%P"
echo       Pico with MicroPython found on %PICO_PORT%

rem ------------------------------------------------------ 4. Copy firmware
echo.
echo [4/4] Copying the firmware to the Pico ...
set /a TRY=0
:upload
set /a TRY+=1
if not defined ONLINE goto :upload_laptop
rem secrets.py on the Pico would switch it to laptop mode (your copy in firmware\ stays)
"%VPY%" -m mpremote connect %PICO_PORT% rm :secrets.py >nul 2>&1
"%VPY%" -m mpremote connect %PICO_PORT% cp firmware\main.py :main.py
if not errorlevel 1 goto :uploaded
goto :upload_retry
:upload_laptop
"%VPY%" -m mpremote connect %PICO_PORT% cp firmware\secrets.py :secrets.py + cp firmware\main.py :main.py
if not errorlevel 1 goto :uploaded
:upload_retry
if %TRY% geq 4 goto :upload_failed
echo       The Pico did not answer (its watchdog may be restarting it). Retrying ...
timeout /t 3 /nobreak >nul
goto :upload
:uploaded
"%VPY%" -m mpremote connect %PICO_PORT% reset >nul 2>&1

if not defined ONLINE goto :done_laptop
echo.
echo  ============================================================
echo   Done. This computer is no longer needed.
echo.
echo   1. Wait until the car's yellow light blinks.
echo   2. On your phone, join the Wi-Fi "ExamGuard-Setup"
echo      (password: examguard). A setup page opens.
echo   3. Copy the car code, pick your Wi-Fi, press Connect.
echo   4. When the light is green, open the dashboard and paste the code:
echo      https://examguard-rover.vercel.app
echo  ============================================================
echo.
pause
exit /b 0

:done_laptop
echo.
echo  ============================================================
echo   Done. The car now restarts and connects to the laptop.
echo.
echo   Next: run start.bat and choose "Real car".
echo.
echo   Quick check: hold a magnet to the hall sensor - the red LED
echo   must light. If it lights only WITHOUT a magnet, set
echo   HALL_ACTIVE_LEVEL = 0 in firmware\main.py and run this again.
echo  ============================================================
echo.
pause
exit /b 0

:upload_failed
echo.
echo [error] Could not copy the files to the Pico.
echo         Close Thonny (it keeps the port open), unplug and replug the Pico,
echo         then run setup_pico.bat again.
pause
exit /b 1

rem ============================================================== helpers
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

:fail
echo.
echo [error] Setup stopped - see the message above.
pause
exit /b 1

:quit
exit /b 1
