@echo off
rem AI Cockpit: abre sem terminal, na janela propria (Edge --app, perfil data\janela). Ja no ar = so
rem abre a janela (ou traz a que ja existe para a frente); senao sobe o servidor (e o FCC e o
rem ai-memory, se a config liga) escondido, espera a porta e abre a janela. Sem Edge, abre o
rem navegador padrao e avisa.
rem Vale em qualquer PC com o repo (precisa so do Python no PATH). Duplo clique em .cmd mostra o
rem console por uma fracao de segundo (o Windows abre antes de o arquivo rodar); o atalho do desktop
rem (scripts\criar-atalho.ps1) aponta direto para o .vbs e nao pisca nada.
wscript.exe //nologo "%~dp0scripts\oculto.vbs" open
