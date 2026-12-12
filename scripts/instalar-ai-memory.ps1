<#
.SYNOPSIS
  Installs and configures ai-memory for the AI Cockpit (Story 4.1). Idempotent: running it again
  on a machine that is already set up changes nothing and says so.

.DESCRIPTION
  1. Installs ai-memory (official installer, user scope, WITHOUT touching the user PATH) if the
     .exe is missing.
  2. Runs `ai-memory init` (creates config.toml and the auth token) only if either is missing.
  3. Makes config.toml carry the summary provider decided by the owner: Groq openai/gpt-oss-120b
     via openai-compat, with Gemini gemini-3.6-flash as [[llm_fallbacks]], and
     consolidate_on_session_end = true (without it every session page is a heuristic one that
     cuts the prompt at ~80 characters, and what was agreed in a chat is not kept). Edits only the lines
     that differ, writes UTF-8 WITHOUT BOM, validates the TOML (when python is on PATH) before
     replacing the file, and backs up config.toml only when it actually changes.
  4. Checks that ~\.secrets\groq.key (required) and gemini.key (fallback) exist. The keys are
     never printed and never written to config.toml: `python -m cockpit memory start` injects
     them into the server process only (LLM_API_KEY / GEMINI_API_KEY).
  5. Checks the port from config.toml (bind): free, or answering /healthz = ai-memory; anything
     else = error.

  It never runs `ai-memory setup`, `install-hooks` or `install-mcp` (Story 4.2).

.PARAMETER DataDir     ai-memory data folder (default %LOCALAPPDATA%\ai-memory).
.PARAMETER ExePath     ai-memory.exe (default %LOCALAPPDATA%\Programs\ai-memory\ai-memory.exe).
.PARAMETER SecretsDir  folder with groq.key / gemini.key (default ~\.secrets).
.PARAMETER NoInstall   do not download the installer; a missing .exe is an error.
#>
[CmdletBinding()]
param(
    [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'ai-memory'),
    [string]$ExePath = (Join-Path $env:LOCALAPPDATA 'Programs\ai-memory\ai-memory.exe'),
    [string]$SecretsDir = (Join-Path $env:USERPROFILE '.secrets'),
    [switch]$NoInstall
)

$ErrorActionPreference = 'Stop'
$InstallerUrl = 'https://github.com/akitaonrails/ai-memory/releases/latest/download/install.ps1'
$DefaultPort = 49374
$Changes = New-Object System.Collections.Generic.List[string]
$Problems = New-Object System.Collections.Generic.List[string]
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Say([string]$Message) { Write-Host "ai-memory: $Message" }

function Test-KeyFile([string]$Name) {
    $path = Join-Path $SecretsDir $Name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    $text = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8).Trim()
    return ($text.Length -gt 0 -and $text -notmatch '\s')
}

# ---------------------------------------------------------------- 1. install
if (Test-Path -LiteralPath $ExePath -PathType Leaf) {
    Say "already installed ($(& $ExePath --version))"
} elseif ($NoInstall) {
    throw "ai-memory.exe not found at $ExePath and -NoInstall was given"
} else {
    Say "installing from $InstallerUrl (user PATH untouched)"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $previous = $env:AI_MEMORY_NO_MODIFY_PATH
    $env:AI_MEMORY_NO_MODIFY_PATH = '1'
    try {
        Invoke-Expression (Invoke-RestMethod -Uri $InstallerUrl -UseBasicParsing)
    } finally {
        $env:AI_MEMORY_NO_MODIFY_PATH = $previous
    }
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
        throw "the installer finished but $ExePath does not exist"
    }
    $Changes.Add('installed ai-memory')
}

# ---------------------------------------------------------------- 2. init
$ConfigPath = Join-Path $DataDir 'config.toml'
$TokenPath = Join-Path $DataDir 'auth-tokens\default'
if (-not ((Test-Path -LiteralPath $ConfigPath) -and (Test-Path -LiteralPath $TokenPath))) {
    Say 'running `init` (config.toml / auth token missing)'
    & $ExePath --data-dir $DataDir init | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "ai-memory init failed (exit $LASTEXITCODE)" }
    $Changes.Add('ran init')
}

# ---------------------------------------------------------------- 3. summary provider
$Wanted = [ordered]@{
    'llm_provider'              = '"openai-compat"'
    'llm_model'                 = '"openai/gpt-oss-120b"'
    'llm_base_url'              = '"https://api.groq.com/openai/v1"'
    # Without this the session page stays a heuristic one (prompt cut at ~80 chars) and an
    # LLM summary only happens on PreCompact; with it, every SessionEnd queues the summary.
    'consolidate_on_session_end' = 'true'
}
$FallbackWanted = [ordered]@{
    'provider'    = 'gemini'
    'model'       = 'gemini-3.6-flash'
    'api_key_env' = 'GEMINI_API_KEY'
}

$bytes = [System.IO.File]::ReadAllBytes($ConfigPath)
$hadBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
$original = [System.IO.File]::ReadAllText($ConfigPath, $Utf8NoBom)
if ($hadBom) { $original = $original.TrimStart([char]0xFEFF) }
$nl = if ($original.Contains("`r`n")) { "`r`n" } else { "`n" }
$text = $original
$edits = New-Object System.Collections.Generic.List[string]

foreach ($key in $Wanted.Keys) {
    $line = '{0} = {1}' -f $key, $Wanted[$key]
    $pattern = '(?m)^' + [regex]::Escape($key) + '[ \t]*=[^\r\n]*'
    $found = [regex]::Match($text, $pattern)
    if ($found.Success) {
        if ($found.Value -ne $line) {
            $text = $text.Remove($found.Index, $found.Length).Insert($found.Index, $line)
            $edits.Add("set $key")
        }
    } else {
        $anchor = [regex]::Match($text, '(?m)^language[ \t]*=[^\r\n]*(\r?\n)?')
        if ($anchor.Success) {
            $at = $anchor.Index + $anchor.Length
            $lead = if ($anchor.Groups[1].Success) { '' } else { $nl }
            $text = $text.Insert($at, $lead + $line + $nl)
        } else {
            $text = $line + $nl + $text
        }
        $edits.Add("added $key")
    }
}

$hasFallback = $false
$blocks = [regex]::Matches($text, '(?m)^\[\[llm_fallbacks\]\][^\r\n]*\r?\n(?<body>(?:(?!\[)[^\r\n]*\r?\n?)*)')
foreach ($block in $blocks) {
    $all = $true
    foreach ($key in $FallbackWanted.Keys) {
        $own = '(?m)^[ \t]*' + [regex]::Escape($key) + '[ \t]*=[ \t]*"' + [regex]::Escape($FallbackWanted[$key]) + '"'
        if (-not [regex]::IsMatch($block.Groups['body'].Value, $own)) { $all = $false; break }
    }
    if ($all) { $hasFallback = $true; break }
}
if (-not $hasFallback) {
    if (-not $text.EndsWith("`n")) { $text += $nl }
    $text += $nl + '[[llm_fallbacks]]' + $nl
    foreach ($key in $FallbackWanted.Keys) {
        $text += ('{0,-11} = "{1}"' -f $key, $FallbackWanted[$key]) + $nl
    }
    $edits.Add('added [[llm_fallbacks]] gemini')
}

if ($hadBom) { $edits.Add('removed BOM') }

if ($edits.Count -gt 0) {
    $python = Get-Command python -ErrorAction SilentlyContinue
    $temp = $ConfigPath + '.new'
    [System.IO.File]::WriteAllText($temp, $text, $Utf8NoBom)
    if ($python) {
        & $python.Source -c "import sys, tomllib; tomllib.load(open(sys.argv[1], 'rb'))" $temp 2>$null
        if ($LASTEXITCODE -ne 0) {
            Remove-Item -LiteralPath $temp -Force
            throw 'the edited config.toml is not valid TOML; nothing was changed'
        }
    } else {
        Say 'python not found: TOML validation skipped'
    }
    $backup = '{0}.bak-installer-{1}' -f $ConfigPath, (Get-Date -Format 'yyyyMMdd-HHmmss')
    Copy-Item -LiteralPath $ConfigPath -Destination $backup
    Move-Item -LiteralPath $temp -Destination $ConfigPath -Force
    Say ("config.toml updated ({0}); backup: {1}" -f ($edits -join ', '), (Split-Path $backup -Leaf))
    $Changes.Add('updated config.toml')
} else {
    Say 'config.toml already has the summary provider'
}

# ---------------------------------------------------------------- 4. keys (never printed)
if (Test-KeyFile 'groq.key') { Say 'groq.key present (summary key)' }
else { $Problems.Add("missing or invalid $(Join-Path $SecretsDir 'groq.key'): the summary has no key") }
if (Test-KeyFile 'gemini.key') { Say 'gemini.key present (fallback key)' }
else { Say "WARNING: no usable gemini.key in ${SecretsDir}: summary without Gemini fallback" }

# ---------------------------------------------------------------- 5. port
$port = $DefaultPort
$bind = [regex]::Match($text, '(?m)^bind[ \t]*=[ \t]*"(?<host>[^":]+):(?<port>\d+)"')
if ($bind.Success) { $port = [int]$bind.Groups['port'].Value }
$listening = $false
$client = New-Object System.Net.Sockets.TcpClient
try {
    $task = $client.ConnectAsync('127.0.0.1', $port)
    $listening = ($task.Wait(1500) -and $client.Connected)
} catch { $listening = $false } finally { $client.Close() }
if (-not $listening) {
    Say "port $port free (server not running; start with: python -m cockpit memory start)"
} else {
    $answered = $false
    try {
        $request = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$port/healthz")
        $request.Proxy = $null
        $request.Timeout = 3000
        $response = $request.GetResponse()
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        $answered = ($reader.ReadToEnd() -match '"status"\s*:\s*"ok"')
        $reader.Close(); $response.Close()
    } catch { $answered = $false }
    if ($answered) { Say "port $port answering /healthz (server already running)" }
    else { $Problems.Add("port $port is in use by something that is not ai-memory (no /healthz ok)") }
}

# ---------------------------------------------------------------- result
if ($Problems.Count -gt 0) {
    foreach ($problem in $Problems) { Write-Host "ai-memory: ERROR: $problem" }
    exit 1
}
if ($Changes.Count -eq 0) { Say 'nothing to do (already installed and configured)' }
else { Say ('done: ' + ($Changes -join '; ')) }
exit 0
