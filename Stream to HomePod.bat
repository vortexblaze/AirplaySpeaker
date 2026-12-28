@echo off
rem Double-click to send this PC's sound to the HomePod. Close the window to stop.
rem Extra options go after the script name, e.g.  --name Kitchen --volume 30
title PC audio to HomePod
cd /d "%~dp0"
uv run homepod_stream.py %*
pause
