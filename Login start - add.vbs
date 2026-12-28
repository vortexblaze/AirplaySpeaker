' Adds a shortcut to your Startup folder so the hidden HomePod streamer starts
' each time you log in. It points at the start file in this folder, so run it
' again if you ever move the folder.

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)

Set lnk = shell.CreateShortcut(shell.SpecialFolders("Startup") & "\HomePod output.lnk")
lnk.TargetPath = "wscript.exe"
lnk.Arguments = """" & here & "\HomePod output - start in background.vbs"""
lnk.WorkingDirectory = here
lnk.Description = "Stream PC sound to the HomePod while its output is selected"
lnk.Save

WScript.Echo "Added login shortcut: " & lnk.FullName
WScript.Echo "It runs: " & lnk.TargetPath & " " & lnk.Arguments
