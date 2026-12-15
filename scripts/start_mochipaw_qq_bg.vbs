Option Explicit

Dim fso, shell, scriptDir, repoDir, venvScripts, pyExe, rc
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
repoDir = fso.GetParentFolderName(scriptDir)
venvScripts = fso.BuildPath(repoDir, ".venv\Scripts")

pyExe = fso.BuildPath(venvScripts, "pythonw.exe")
If Not fso.FileExists(pyExe) Then
    pyExe = fso.BuildPath(venvScripts, "python.exe")
End If

If Not fso.FileExists(pyExe) Then
    WScript.Quit 1
End If

shell.CurrentDirectory = repoDir
shell.Environment("Process")("MOCHIPAW_BACKGROUND") = "1"

' Sync AGY plugin quietly if backend=agy (non-fatal if skipped/warning)
shell.Run """" & pyExe & """ -m mochipaw install-agy-plugin -c config.yaml --only-when-agy", 0, True

' Run outer supervisor + worker hidden in Session 1 (zero console popup, zero QuickEdit freeze)
rc = shell.Run("""" & pyExe & """ -m mochipaw acp-qq -c config.yaml", 0, True)
WScript.Quit rc
