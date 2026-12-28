@echo off
rem Stops the hidden HomePod streamer and its tray icon, started by "HomePod output - start in background.vbs".
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(python|uv)' -and $_.CommandLine -match 'homepod_stream\.py.*--follow|homepod_tray\.pyw' }; if ($p) { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; 'Stopped the HomePod streamer and its tray icon.' } else { 'The HomePod streamer was not running.' }"
pause
