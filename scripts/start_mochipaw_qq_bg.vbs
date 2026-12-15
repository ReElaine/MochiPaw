Option Explicit

Dim fso, shell, scriptDir, repoDir, venvScripts, pyExe, cfgPath, firstArg, rc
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

cfgPath = "config.yaml"
If WScript.Arguments.Count >= 1 Then
    firstArg = Trim(WScript.Arguments(0))
    If (LCase(firstArg) = "-c" Or LCase(firstArg) = "--config") And WScript.Arguments.Count >= 2 Then
        cfgPath = Trim(WScript.Arguments(1))
    ElseIf firstArg <> "" Then
        cfgPath = firstArg
    End If
End If
cfgPath = Replace(cfgPath, """", "")
If cfgPath = "" Then
    cfgPath = "config.yaml"
End If

shell.CurrentDirectory = repoDir
shell.Environment("Process")("MOCHIPAW_BACKGROUND") = "1"

' Sync AGY plugin quietly if backend=agy and agy_plugin_sync=true (non-fatal if skipped/warning)
shell.Run """" & pyExe & """ -m mochipaw install-agy-plugin -c """ & cfgPath & """ --only-when-agy", 0, True

' Run outer supervisor + worker hidden in Session 1 (zero console popup, zero QuickEdit freeze)
rc = shell.Run("""" & pyExe & """ -m mochipaw acp-qq -c """ & cfgPath & """", 0, True)
WScript.Quit rc
