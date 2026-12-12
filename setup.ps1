<#
.SYNOPSIS
  Prepara o AI Cockpit neste PC Idempotente: rodar de novo num PC já pronto não
  muda nada e termina com a conferência (o `doctor`).

.DESCRIPTION
  1. Acha o Python 3.14 (PATH ou `py -3.14`). Sem ele, diz o que falta e para.
  2. Instala o free-claude-code 6.19.3 por `uv tool install --python 3.14` SE faltar e o `uv`
     existir. Não roda o instalador oficial (ele instala 11 agentes e mexe no PATH/atalhos) e
     não instala o próprio uv: sem uv, o doctor mostra o ✘ com a ação.
  3. Instala/confere o ai-memory pelo scripts\instalar-ai-memory.ps1 (idempotente). Nunca roda
     `ai-memory setup` nem `install-hooks`: os hooks são feitos à mão, em cada PC.
  4. Termina com `python -m cockpit doctor --setup`: lista ✔/✘ com a ação de cada ✘ (Python,
     claude, codex, ..\packages\ai_fallback, FCC, ai-memory, chaves de ~\.secrets). Sai com
     código 1 se sobrar algum ✘ obrigatório.

  Não mexe no PATH, não usa pip, não toca em ~\.claude, ~\.codex nem ~\.fcc. Nunca imprime chave:
  o doctor só diz presente/ausente. As chaves são suas (nunca por Drive nem e-mail): um
  arquivo por chave em ~\.secrets\<id>.key; a lista exata sai no fim da conferência.

  Windows PowerShell 5.1: este arquivo é salvo com BOM UTF-8 (sem BOM o 5.1 lê como ANSI e
  quebra os acentos). Não usar && || ?: ?? aqui.

.PARAMETER NoInstall  Só confere: não instala FCC nem ai-memory (um ai-memory ausente vira ✘).
#>
[CmdletBinding()]
param(
    [switch]$NoInstall
)

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
$FccVersion = '6.19.3'   # igual a FCC_VERSION em cockpit\setupcheck.py (um teste confere)
$UserHome = [Environment]::GetFolderPath('UserProfile')

function Say([string]$Message) { Write-Host "setup: $Message" }

function Find-Python {
    # Devolve o caminho de um Python 3.14; senão o primeiro python achado; senão $null.
    $first = $null
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        $first = $cmd.Source
        $version = & $cmd.Source -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $version -eq '3.14') { return $cmd.Source }
    }
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) {
        $path = & $launcher.Source -3.14 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $path) { return ($path | Select-Object -First 1) }
    }
    return $first
}

function Find-Tool([string]$Name) {
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $local = Join-Path $UserHome ".local\bin\$Name.exe"
    if (Test-Path -LiteralPath $local -PathType Leaf) { return $local }
    return $null
}

# Saída em UTF-8 só durante este script (acentos e ✔/✘ iguais em todas as linhas); volta ao fim.
$oldEncoding = $null
try {
    $oldEncoding = [Console]::OutputEncoding
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch { $oldEncoding = $null }

$code = 1
Push-Location $Root
try {
    # ------------------------------------------------------------ 1. Python
    $python = Find-Python
    if (-not $python) {
        Say 'ERRO: Python não encontrado. Instale o Python 3.14 (python.org) e rode o setup.ps1 de novo.'
        exit 1
    }
    Say "Python: $python"

    # ------------------------------------------------------------ 2. free-claude-code
    if (Find-Tool 'fcc-server') {
        Say 'free-claude-code já instalado; nada a fazer.'
    } elseif ($NoInstall) {
        Say 'free-claude-code ausente (-NoInstall: não instalo).'
    } else {
        $uv = Find-Tool 'uv'
        if (-not $uv) {
            Say 'free-claude-code ausente e o uv não foi encontrado: instale o uv (https://docs.astral.sh/uv/) e rode de novo.'
        } else {
            Say "instalando free-claude-code $FccVersion com o uv (sem o instalador oficial, sem mexer no PATH)"
            & $uv tool install --python 3.14 "free-claude-code==$FccVersion"
            if ($LASTEXITCODE -ne 0) {
                Say "ERRO: o uv terminou com código $LASTEXITCODE; se for 'No interpreter found', atualize o uv (uv self update) e rode de novo."
            }
        }
    }

    # ------------------------------------------------------------ 3. ai-memory
    $memoryScript = Join-Path $Root 'scripts\instalar-ai-memory.ps1'
    if (Test-Path -LiteralPath $memoryScript -PathType Leaf) {
        $shell = (Get-Process -Id $PID).Path
        $memoryArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $memoryScript)
        if ($NoInstall) { $memoryArgs += '-NoInstall' }
        & $shell @memoryArgs
        if ($LASTEXITCODE -ne 0) {
            Say "ai-memory: o script terminou com código $LASTEXITCODE (veja a mensagem acima e o doctor abaixo)."
        }
    } else {
        Say "ERRO: falta $memoryScript (o clone está incompleto?)."
    }

    # ------------------------------------------------------------ 4. doctor
    Write-Host ''
    $oldBytecode = $env:PYTHONDONTWRITEBYTECODE
    $env:PYTHONDONTWRITEBYTECODE = '1'
    try {
        & $python -m cockpit doctor --setup
        $code = $LASTEXITCODE
    } finally {
        $env:PYTHONDONTWRITEBYTECODE = $oldBytecode
    }
} finally {
    Pop-Location
    if ($oldEncoding) { try { [Console]::OutputEncoding = $oldEncoding } catch { } }
}
exit $code
