' Starts the HomePod streamer hidden, in follow mode: it stays idle until the
' Windows sound output below is selected, streams while it is, and stops when
' you pick another output. While it streams, that output's Windows volume slider
' and mute button control the HomePod. Messages go to homepod_stream.log next to this file.
'
' The output is given by its id, so renaming it in Windows Sound settings
' (for example to "HomePod") does not break this. Ids: uv run homepod_stream.py --list

Const OUTPUT_ID = "{0.0.0.00000000}.{ca2a741f-dc94-4ab1-a914-e79af03d70b1}"  ' shown in Windows as "HomePod" (the Realtek Digital Output, renamed)

' The delay, buffer and maximum volume are tuned live on the panel page,
' http://127.0.0.1:8765/ ("HomePod output - tuning panel" opens it; this PC only),
' and kept in homepod_settings.json. Measured on this HomePod mini: head start 250
' with buffer 50 gives about 0.59 s of delay with no dropouts; 200 with 40 gives
' about 0.48 s with an occasional short one.
Const PANEL_PORT = 8765

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
shell.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
shell.Run "cmd /c uv run homepod_stream.py --follow """ & OUTPUT_ID & """ --panel " & PANEL_PORT & _
          " >> homepod_stream.log 2>&1", 0, False

' The tray icon (taskbar corner): right-click it to switch between the YouTube and
' Music delay presets. It exits by itself if one is already there.
shell.Run "cmd /c uv run homepod_tray.pyw " & PANEL_PORT, 0, False
