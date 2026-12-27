' Starts the touchpad failure detector (touchpad-watch.ps1) without any window.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & dir & "\touchpad-watch.ps1"""
sh.Run cmd, 0, False
