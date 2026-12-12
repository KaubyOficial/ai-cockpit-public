<#
  AI Cockpit: cria os atalhos do desktop em qualquer PC com o repositorio.

  "AI Cockpit.lnk"        abre o cockpit sem terminal, na janela propria (ja no ar = so traz a janela para a frente)
  "Parar AI Cockpit.lnk"  para o servidor e o FCC/ai-memory que o cockpit subiu

  Os dois apontam para scripts\oculto.vbs (via wscript.exe: nao pisca console) e usam o icone do
  proprio repo (scripts\ai-cockpit.ico). Idempotente: rodar de novo sobrescreve os dois e nao
  toca em mais nada do desktop. PowerShell 5.1; nao mexe no PATH nem no registro.

  Uso:
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\criar-atalho.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\criar-atalho.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  [switch]$Uninstall,
  [string]$DesktopPath
)

$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $here
if (-not $DesktopPath) { $DesktopPath = [Environment]::GetFolderPath('Desktop') }

$openName = 'AI Cockpit.lnk'
$stopName = 'Parar AI Cockpit.lnk'

if ($Uninstall) {
  foreach ($name in @($openName, $stopName)) {
    $lnk = Join-Path $DesktopPath $name
    if (Test-Path $lnk) { Remove-Item $lnk -Force; "removido: $name" }
  }
  return
}

$wscript = Join-Path $env:WINDIR 'System32\wscript.exe'
$vbs = Join-Path $here 'oculto.vbs'
$icon = Join-Path $here 'ai-cockpit.ico'
foreach ($needed in @($wscript, $vbs, $icon)) {
  if (-not (Test-Path $needed)) { throw "Arquivo nao encontrado: $needed" }
}

$shell = New-Object -ComObject WScript.Shell

function New-CockpitShortcut {
  param([string]$Name, [string]$Action, [string]$Description)
  $sc = $shell.CreateShortcut((Join-Path $DesktopPath $Name))
  $sc.TargetPath = $wscript
  # The repo path can contain spaces: quote the .vbs.
  $sc.Arguments = '"' + $vbs + '" ' + $Action
  $sc.WorkingDirectory = $root
  $sc.IconLocation = "$icon,0"
  $sc.Description = $Description
  $sc.WindowStyle = 7
  $sc.Save()
  "criado: $Name  ->  oculto.vbs $Action"
}

New-CockpitShortcut -Name $openName -Action 'open' -Description 'AI Cockpit - abre em http://127.0.0.1:5297 (janela propria)'
New-CockpitShortcut -Name $stopName -Action 'down' -Description 'Para o AI Cockpit e o FCC/ai-memory que ele subiu'
