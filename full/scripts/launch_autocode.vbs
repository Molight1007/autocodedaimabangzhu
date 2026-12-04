Option Explicit

' Silent launcher used by the desktop shortcut.
' Prefer the existing virtualenv; if it is missing or broken, fall back to the
' full setup batch (hidden) so first-run dependency repair still works.

Dim fso, shell, env, scriptDir, rootDir
Dim pythonw, python, entry, launchBat, rc

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
rootDir = fso.GetParentFolderName(scriptDir)
pythonw = rootDir & "\.venv\Scripts\pythonw.exe"
python = rootDir & "\.venv\Scripts\python.exe"
entry = rootDir & "\run_desktop.pyw"
' U+542F U+52A8 = "启动"; keep this file ASCII so Windows Script Host reads it reliably.
launchBat = rootDir & "\" & ChrW(21551) & ChrW(21160) & ".bat"

If Not fso.FileExists(entry) Then
    MsgBox "run_desktop.pyw was not found. Please keep scripts\ and run_desktop.pyw together.", vbCritical, "autoCode"
    WScript.Quit 1
End If

shell.CurrentDirectory = rootDir

If fso.FileExists(pythonw) And fso.FileExists(python) Then
    rc = shell.Run(Quote(python) & " -c " & Quote("import webview, psutil, pymupdf, docx"), 0, True)
    If rc = 0 Then
        shell.Run Quote(pythonw) & " " & Quote(entry), 0, False
        WScript.Quit 0
    End If
End If

' Missing or unhealthy virtualenv: let the setup batch create/repair it with no
' console window. AUTOCODE_SILENT suppresses its "pause" prompts so we can
' report a failed setup instead of leaving a hidden, stuck console behind.
If fso.FileExists(launchBat) Then
    Set env = shell.Environment("PROCESS")
    env("AUTOCODE_SILENT") = "1"
    shell.Popup "autoCode is preparing its Python environment. This may take a few minutes.", 3, "autoCode", 64
    rc = shell.Run(Quote(launchBat), 0, True)
    If rc = 0 Then
        WScript.Quit 0
    End If
    MsgBox "autoCode could not prepare its Python environment." & vbCrLf & _
           "Run the setup batch in the full folder to see the error.", vbCritical, "autoCode"
    WScript.Quit rc
End If

MsgBox "The setup batch was not found. The autoCode folder may be incomplete.", vbCritical, "autoCode"
WScript.Quit 1

Function Quote(value)
    Quote = Chr(34) & value & Chr(34)
End Function
