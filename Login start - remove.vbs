' Removes the Startup shortcut added by "Login start - add.vbs".
' The streamer itself is not stopped; use "HomePod output - stop background.bat" for that.

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
path = shell.SpecialFolders("Startup") & "\HomePod output.lnk"

If fso.FileExists(path) Then
    fso.DeleteFile path
    WScript.Echo "Removed login shortcut: " & path
Else
    WScript.Echo "No login shortcut found."
End If
