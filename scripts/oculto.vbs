' AI Cockpit: roda `python -m cockpit open|up|down --hidden` SEM janela de console.
'
' abrir.cmd, parar.cmd, os atalhos do desktop e a entrada ai-cockpit do launch.ps1 apontam para ca
' (via wscript.exe): e o jeito
' confiavel no Windows de rodar um comando sem nem o piscar do console. Se o Python nao abre ou
' morre antes de falar, aparece uma janela dizendo isso: nada falha calado.
'
' Uso: wscript.exe oculto.vbs open    (abre o cockpit na janela propria, Edge --app; ja no ar = so
'                                      abre/traz a janela; sem Edge = navegador padrao + aviso)
'      wscript.exe oculto.vbs up      (abre o cockpit no navegador padrao)
'      wscript.exe oculto.vbs down    (para o servidor e o FCC/ai-memory que o cockpit subiu)
'      wscript.exe oculto.vbs         (sem argumento = open)
'
'
' Codigo de saida do `python -m cockpit`: 0 ok; 3 falhou e o proprio cockpit ja mostrou a janela;
' qualquer outro = falhou sem conseguir falar (Python ausente, import quebrado).

Option Explicit

Dim shell, fso, root, action, rc, cmd
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))

If WScript.Arguments.Count < 1 Then
  action = "open"
Else
  action = LCase(WScript.Arguments(0))
End If
If action <> "open" And action <> "up" And action <> "down" Then
  MsgBox "Acao desconhecida: " & action & vbCrLf & "Use 'open', 'up' ou 'down'.", vbCritical, "AI Cockpit"
  WScript.Quit 1
End If

shell.CurrentDirectory = root
cmd = "python -m cockpit " & action & " --hidden"

On Error Resume Next
' 0 = janela escondida; True = espera (o `up` termina assim que a porta responde).
rc = shell.Run(cmd, 0, True)
If Err.Number <> 0 Then
  MsgBox "Nao consegui executar o Python (" & Err.Description & ")." & vbCrLf & vbCrLf & _
         "Confira com:  python -m cockpit doctor --setup", vbCritical, "AI Cockpit"
  WScript.Quit 1
End If
On Error GoTo 0

If rc <> 0 And rc <> 3 Then
  MsgBox "O comando terminou com codigo " & rc & " sem explicar." & vbCrLf & vbCrLf & _
         "Comando: " & cmd & vbCrLf & "Pasta: " & root & vbCrLf & vbCrLf & _
         "Rode no terminal para ver o erro, ou:  python -m cockpit doctor --setup", vbCritical, "AI Cockpit"
  WScript.Quit rc
End If
WScript.Quit rc
