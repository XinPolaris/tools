@echo off
setlocal

where adb >nul 2>nul
if errorlevel 1 (
    echo ERROR: adb was not found in PATH.
    exit /b 1
)

echo Waiting for device...
adb wait-for-device
if errorlevel 1 goto :failed

for /f %%i in ('adb shell "date +%%Y%%m%%d_%%H%%M%%S"') do set "TIMESTAMP=%%i"
if not defined TIMESTAMP (
    echo ERROR: Failed to generate timestamp.
    exit /b 1
)

set "FILE_NAME=output_%TIMESTAMP%.wav"
set "DEVICE_FILE=/tmp/%FILE_NAME%"
set "LOCAL_FILE=%~dp0%FILE_NAME%"
set "RECORD_SECONDS=10"

echo Recording %RECORD_SECONDS% seconds to %DEVICE_FILE%...
echo Recording will stop automatically.
adb shell "arecord -D default -f S16_LE -r 16000 -c 8 -d %RECORD_SECONDS% %DEVICE_FILE% & record_pid=$!; remaining=%RECORD_SECONDS%; while [ $remaining -gt 0 ] && kill -0 $record_pid 2>/dev/null; do echo Recording... $remaining seconds remaining.; sleep 1; remaining=$((remaining - 1)); done; if kill -0 $record_pid 2>/dev/null; then echo Waiting for recording to finish...; fi; wait $record_pid"
if errorlevel 1 goto :failed

echo Pulling recording to "%LOCAL_FILE%"...
adb pull "%DEVICE_FILE%" "%LOCAL_FILE%"
if errorlevel 1 goto :failed

echo Recording completed: "%LOCAL_FILE%"
exit /b 0

:failed
echo ERROR: Recording failed.
exit /b 1
