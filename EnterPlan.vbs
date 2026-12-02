Set objShell = CreateObject("WScript.Shell")

Dim baseDir
baseDir = "D:\Antigravity\Racunovodstvo"

' Zaženi strežnik prek BAT skripte (cmd nastavi imenik + skrit zagon)
objShell.Run "cmd /c """ & baseDir & "\start_server.bat""", 0, False

' Cakaj dokler server ne poslusa na portu 8000 (max 30 sekund)
Dim i, serverReady
serverReady = False
For i = 1 To 30
    WScript.Sleep 1000
    Dim result
    result = objShell.Run("cmd /c netstat -ano | findstr :8000 | findstr LISTENING > nul", 0, True)
    If result = 0 Then
        serverReady = True
        Exit For
    End If
Next

' Odpri brskalnik
objShell.Run "http://127.0.0.1:8000"

Set objShell = Nothing
