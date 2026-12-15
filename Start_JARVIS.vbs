' Start_JARVIS.vbs — тихий лаунчер J.A.R.V.I.S.
'
' Що робить:
'   1) створює на Робочому столі ярлик "J.A.R.V.I.S..lnk"
'      (ціль: .venv\Scripts\pythonw.exe windows_agent.py);
'   2) запускає агента без вікна консолі (через pythonw.exe).
'
' Запуск: подвійний клік по файлу або через `wscript Start_JARVIS.vbs`.
' Немає жодного виводу в консоль — все тихо.

Option Explicit

Dim fso, shell, baseDir, venvPy, scriptPath, desktop, lnkPath, lnk

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

' --- Шляхи ---
baseDir    = fso.GetParentFolderName(WScript.ScriptFullName)
venvPy     = fso.BuildPath(baseDir, ".venv\Scripts\pythonw.exe")
scriptPath = fso.BuildPath(baseDir, "windows_agent.py")
desktop    = shell.SpecialFolders("Desktop")
lnkPath    = fso.BuildPath(desktop, "J.A.R.V.I.S..lnk")

' --- Ярлик на Робочому столі (створюється, якщо ще немає) ---
If Not fso.FileExists(lnkPath) Then
    Set lnk = shell.CreateShortcut(lnkPath)
    lnk.TargetPath       = venvPy
    lnk.Arguments        = """windows_agent.py"""
    lnk.WorkingDirectory = baseDir
    lnk.IconLocation     = "%SystemRoot%\System32\shell32.dll,21"
    lnk.Description      = "J.A.R.V.I.S. — Windows AI Agent"
    lnk.WindowStyle      = 7
    lnk.Save
End If

' --- Перевірка середовища ---
If Not fso.FileExists(venvPy) Then
    MsgBox "Не знайдено Python у віртуальному середовищі:" & vbCrLf & venvPy, _
           vbExclamation, "J.A.R.V.I.S."
    WScript.Quit 1
End If

If Not fso.FileExists(scriptPath) Then
    MsgBox "Не знайдено windows_agent.py у теці:" & vbCrLf & baseDir, _
           vbExclamation, "J.A.R.V.I.S."
    WScript.Quit 1
End If

' --- Тихий запуск (0 = hidden, False = не чекати завершення) ---
shell.CurrentDirectory = baseDir
shell.Run """" & venvPy & """ ""windows_agent.py""", 0, False
