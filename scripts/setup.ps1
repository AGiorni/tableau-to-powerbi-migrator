<#
.SYNOPSIS
    Set up t2pbi on this Windows machine: its prerequisites, Python packages, Power BI tools,
    TMDL validator, supervisor UI and settings (.env). Safe to run again: it skips what is done.

.DESCRIPTION
    Start it from the repository's folder:

        powershell -ExecutionPolicy Bypass -File scripts\setup.ps1

    (-ExecutionPolicy Bypass runs this one script without changing the machine's policy.)

    1. Checks Python 3.11+, Node.js 20.19+ or 22.12+, the .NET 8 SDK and runtime, git and Power BI
       Desktop. For each that is missing it asks before installing it with winget; winget shows
       each package's own agreements. Then open a new terminal and run this script again.
    2. Creates .venv and installs t2pbi into it.
    3. Installs Microsoft's pinned Power BI tools (npm ci in tools\).
    4. Builds the TMDL validator (dotnet publish).
    5. Builds the supervisor UI's page (npm ci and npm run build in ui\).
    6. Creates .env from .env.example and asks for your Azure OpenAI deployment. Your key is
       never shown. It asks whether you accept the Authoring MCP server's EULA, and writes it only
       if you type yes.
    7. Runs t2pbi check: what this machine has and lacks to run t2pbi.

.PARAMETER NonInteractive
    Ask nothing and install no prerequisite; for CI. Stops if Python, Node.js or .NET is missing.

.PARAMETER Install
    Install each missing prerequisite with winget without asking first.

.PARAMETER Force
    Redo every step, even those that look done.
#>
[CmdletBinding()]
param(
    [switch]$NonInteractive,
    [switch]$Install,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
$EnvFile = Join-Path $Root '.env'
$EulaUrl = 'https://go.microsoft.com/fwlink/?LinkId=2381247'
# The dotnet CLI can hang after a command on a background workload check without these.
$env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = '1'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'

function Write-Step([string]$text) { Write-Host ''; Write-Host "== $text" -ForegroundColor Cyan }
function Write-Done([string]$text) { Write-Host "   ok: $text" -ForegroundColor Green }
function Write-Note([string]$text) { Write-Host "   $text" -ForegroundColor Yellow }

# A command's output, or $null when it isn't installed or fails. Never throws.
function Get-Output([string]$exe, [string[]]$arguments) {
    $ErrorActionPreference = 'Continue'
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $null }
    try {
        $out = & $exe @arguments 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        return ($out | Out-String).Trim()
    } catch {
        return $null
    }
}

# npm.cmd, never plain npm: in PowerShell that is npm.ps1, which re-reads the text of the line that
# called it. Called as "& $exe @arguments" it cut "& $" off that text, so npm read "exe ci" and ran
# "npm exec ci", a package from the registry (found 2026-12-16).
$Npm = 'npm.cmd'

# Run a build command in a folder; stop the script if it fails.
function Invoke-Native([string]$folder, [string]$exe, [string[]]$arguments) {
    Push-Location $folder
    try {
        & $exe @arguments
        if ($LASTEXITCODE -ne 0) { throw "$exe $($arguments -join ' ') failed (exit code $LASTEXITCODE) in $folder" }
    } finally {
        Pop-Location
    }
}

# Whether $output exists and is newer than every input: a file, a wildcard, or a folder (all its
# files). Only folders are searched below: -Recurse on a file name searches every subfolder for it.
function Test-UpToDate([string]$output, [string[]]$inputs) {
    if ($Force -or -not (Test-Path $output)) { return $false }
    $built = (Get-Item $output).LastWriteTimeUtc
    foreach ($path in $inputs) {
        if (Test-Path $path -PathType Container) {
            $items = Get-ChildItem -Path $path -File -Recurse
        } else {
            $items = Get-ChildItem -Path $path -File -ErrorAction SilentlyContinue
        }
        foreach ($item in $items) {
            if ($item.LastWriteTimeUtc -gt $built) { return $false }
        }
    }
    return $true
}

function Read-YesNo([string]$question) {
    $answer = Read-Host "$question [y/N]"
    return $answer -match '^(y|yes)$'
}

# ------------------------------------------------------------------------------------------------
# 1. Prerequisites
# ------------------------------------------------------------------------------------------------

function Find-Python {
    foreach ($candidate in @('py -3.13', 'py -3.12', 'py -3.11', 'python', 'python3')) {
        $parts = $candidate -split ' '
        $arguments = @($parts | Select-Object -Skip 1) + @('-c', 'import sys; print(sys.version_info >= (3, 11), sys.executable)')
        $out = Get-Output $parts[0] $arguments
        if ($out -match '^True (.+)$') { return $Matches[1].Trim() }
    }
    return $null
}

function Test-Node {
    $out = Get-Output 'node' @('--version')
    if ($out -notmatch '^v(\d+)\.(\d+)') { return $false }
    $major = [int]$Matches[1]; $minor = [int]$Matches[2]
    # Microsoft's tools need 20; the UI's build (Vite) needs 20.19+ or 22.12+.
    return ($major -eq 20 -and $minor -ge 19) -or ($major -eq 22 -and $minor -ge 12) -or $major -gt 22
}

function Test-DotNet {
    # The validator targets .NET 8: any SDK from 8 on builds it, and it runs on the 8 runtime.
    $sdks = Get-Output 'dotnet' @('--list-sdks')
    $runtimes = Get-Output 'dotnet' @('--list-runtimes')
    if (-not $sdks -or -not $runtimes) { return $false }
    $sdkOk = @($sdks -split "`n" | Where-Object { $_ -match '^(\d+)\.' -and [int]$Matches[1] -ge 8 }).Count -gt 0
    return $sdkOk -and ($runtimes -match '(?m)^Microsoft\.NETCore\.App 8\.')
}

function Test-Desktop {
    $classic = Join-Path $env:ProgramFiles 'Microsoft Power BI Desktop\bin\PBIDesktop.exe'
    if (Test-Path $classic) { return $true }
    try {
        return [bool](Get-AppxPackage -Name 'Microsoft.MicrosoftPowerBIDesktop' -ErrorAction Stop)
    } catch {
        return $false
    }
}

# ------------------------------------------------------------------------------------------------
# Settings (.env)
# ------------------------------------------------------------------------------------------------

$Utf8 = New-Object System.Text.UTF8Encoding $false

function Get-Setting([string]$key) {
    foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
        if ($line -match "^\s*$([regex]::Escape($key))\s*=(.*)$") { return $Matches[1].Trim() }
    }
    return ''
}

function Set-Setting([string]$key, [string]$value) {
    $lines = [System.Collections.Generic.List[string]]([System.IO.File]::ReadAllLines($EnvFile))
    $pattern = "^\s*$([regex]::Escape($key))\s*="
    $index = -1
    for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match $pattern) { $index = $i; break } }
    if ($index -ge 0) { $lines[$index] = "$key=$value" } else { $lines.Add("$key=$value") }
    [System.IO.File]::WriteAllLines($EnvFile, $lines, $Utf8)
}

function Read-Secret([string]$prompt) {
    $secure = Read-Host $prompt -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

# ------------------------------------------------------------------------------------------------
# The steps
# ------------------------------------------------------------------------------------------------

function Invoke-Setup {
    Write-Step 'Prerequisites'
    if ($env:OS -ne 'Windows_NT') { throw 't2pbi runs on Windows: every run opens its project in Power BI Desktop.' }

    $python = $null
    if (Test-Path $VenvPython) { $python = $VenvPython } else { $python = Find-Python }

    # Each: what it is, whether it's here, its winget id, and whether the rest of setup needs it.
    $prerequisites = @(
        @{ Name = 'Python 3.11 or later'; Ok = [bool]$python; Id = 'Python.Python.3.13'; Build = $true },
        @{ Name = 'Node.js 20.19+ or 22.12+'; Ok = (Test-Node); Id = 'OpenJS.NodeJS.LTS'; Build = $true },
        @{ Name = '.NET 8 SDK and runtime'; Ok = (Test-DotNet); Id = 'Microsoft.DotNet.SDK.8'; Build = $true },
        @{ Name = 'git'; Ok = [bool](Get-Output 'git' @('--version')); Id = 'Git.Git'; Build = $false },
        @{ Name = 'Power BI Desktop'; Ok = (Test-Desktop); Id = 'Microsoft.PowerBI'; Build = $false }
    )
    foreach ($p in $prerequisites) {
        if ($p.Ok) { Write-Done $p.Name } else { Write-Note "missing: $($p.Name)   (winget install --id $($p.Id) --exact --source winget)" }
    }

    $missing = @($prerequisites | Where-Object { -not $_.Ok })
    $installed = 0
    if ($missing.Count -gt 0 -and -not $NonInteractive) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Write-Note 'winget is not available here: install the missing pieces by hand, then run this script again.'
        } else {
            foreach ($p in $missing) {
                if ($Install -or (Read-YesNo "Install $($p.Name) with winget now?")) {
                    & winget install --id $p.Id --exact --source winget
                    if ($LASTEXITCODE -eq 0) { $installed++ } else { Write-Note "winget could not install $($p.Name) (exit code $LASTEXITCODE)." }
                }
            }
        }
    }
    if ($installed -gt 0) {
        Write-Host ''
        Write-Host 'Installed. Open a new terminal (so the new tools are on PATH) and run this script again.' -ForegroundColor Cyan
        return
    }
    $blocking = @($missing | Where-Object { $_.Build })
    if ($blocking.Count -gt 0) {
        throw "Setup needs $(($blocking | ForEach-Object { $_.Name }) -join ', '): install it, then run this script again."
    }

    # ------------------------------------------------------------------------------------------------
    # 2-5. Python packages, Power BI tools, TMDL validator, supervisor UI
    # ------------------------------------------------------------------------------------------------

    Write-Step 'Python packages (.venv)'
    if (-not (Test-Path $VenvPython)) {
        & $python -m venv $Venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create $Venv" }
    }
    $t2pbi = Join-Path $Venv 'Scripts\t2pbi.exe'
    # Done when installed since pyproject.toml last changed, with the extras setup adds.
    $extras = Get-Output $VenvPython @('-c', 'import fastapi, uvicorn, markdown_it, pytest, ruff; print(1)')
    if ((Test-UpToDate $t2pbi @((Join-Path $Root 'pyproject.toml'))) -and $extras) {
        Write-Done 'installed'
    } else {
        & $VenvPython -m pip install --disable-pip-version-check -e '.[dev,ui,extract]'
        if ($LASTEXITCODE -ne 0) {
            # Tableau's Hyper API (the extract extra) has no wheel for every Python version.
            Write-Note "Tableau's Hyper API could not be installed: --use-packaged-data won't work. Installing the rest."
            & $VenvPython -m pip install --disable-pip-version-check -e '.[dev,ui]'
            if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
        }
        Write-Done 'installed'
    }

    Write-Step "Microsoft's Power BI tools (tools\)"
    $tools = Join-Path $Root 'tools'
    if (Test-UpToDate (Join-Path $tools 'node_modules\.package-lock.json') @((Join-Path $tools 'package-lock.json'))) {
        Write-Done 'installed'
    } else {
        Invoke-Native $tools $Npm @('ci')
        Write-Done 'installed'
    }

    Write-Step 'TMDL validator (.NET)'
    $validator = Join-Path $tools 'tmdl-validate'
    $sources = @((Join-Path $validator '*.cs'), (Join-Path $validator '*.csproj'))
    if (Test-UpToDate (Join-Path $validator 'bin\publish\tmdl-validate.dll') $sources) {
        Write-Done 'built'
    } else {
        Invoke-Native $Root 'dotnet' @('publish', 'tools/tmdl-validate', '-c', 'Release', '-o', 'tools/tmdl-validate/bin/publish')
        Write-Done 'built'
    }

    Write-Step "The supervisor UI's page (ui\)"
    $ui = Join-Path $Root 'ui'
    if (-not (Test-UpToDate (Join-Path $ui 'node_modules\.package-lock.json') @((Join-Path $ui 'package-lock.json')))) {
        Invoke-Native $ui $Npm @('ci')
    }
    $uiSources = @((Join-Path $ui 'src'), (Join-Path $ui 'index.html'), (Join-Path $ui 'package-lock.json'),
                   (Join-Path $ui 'vite.config.ts'), (Join-Path $ui 'tsconfig.json'))
    if (Test-UpToDate (Join-Path $ui 'dist\index.html') $uiSources) {
        Write-Done 'built'
    } else {
        Invoke-Native $ui $Npm @('run', 'build')
        Write-Done 'built'
    }

    # ------------------------------------------------------------------------------------------------
    # 6. Settings (.env)
    # ------------------------------------------------------------------------------------------------

    Write-Step 'Settings (.env)'
    if (-not (Test-Path $EnvFile)) {
        Copy-Item (Join-Path $Root '.env.example') $EnvFile
        Write-Done 'created .env from .env.example'
    } else {
        Write-Done '.env is there'
    }

    if ($NonInteractive) {
        Write-Note 'Not asking for settings (-NonInteractive): fill in .env by hand.'
    } else {
        $askedEndpoint = $false
        if (-not (Get-Setting 'T2PBI_AZURE_OPENAI_ENDPOINT')) {
            Write-Host '   Your Azure OpenAI endpoint (Azure portal > your resource > Keys and Endpoint),'
            $value = Read-Host '   e.g. https://my-resource.openai.azure.com/'
            if ($value) { Set-Setting 'T2PBI_AZURE_OPENAI_ENDPOINT' $value.Trim(); $askedEndpoint = $true }
        }
        if (-not (Get-Setting 'T2PBI_AZURE_OPENAI_DEPLOYMENT')) {
            $value = Read-Host "   Your deployment's name (Foundry portal > Deployments; not the model's name)"
            if ($value) { Set-Setting 'T2PBI_AZURE_OPENAI_DEPLOYMENT' $value.Trim() }
        }
        if ($askedEndpoint) {
            $key = Read-Secret '   Its API key (hidden; leave empty to sign in with az login instead)'
            if ($key) { Set-Setting 'T2PBI_AZURE_OPENAI_API_KEY' $key.Trim() }
            $key = $null
            if (Read-YesNo '   Is it a reasoning model (o-series, gpt-5 family or later)?') {
                # They take only their own temperature, and tool calls only on the Responses API.
                Set-Setting 'T2PBI_AZURE_OPENAI_TEMPERATURE' 'default'
                Set-Setting 'T2PBI_AZURE_OPENAI_RESPONSES_API' 'true'
                if (-not (Get-Setting 'T2PBI_AZURE_OPENAI_API_VERSION')) { Set-Setting 'T2PBI_AZURE_OPENAI_API_VERSION' '2025-03-01-preview' }
            }
            Write-Host "   The model's prices per 1M tokens let a run have a budget (see .env.example). Empty skips."
            foreach ($price in @(@('T2PBI_PRICE_INPUT', 'input'), @('T2PBI_PRICE_CACHED_INPUT', 'cached input'), @('T2PBI_PRICE_OUTPUT', 'output'))) {
                $value = Read-Host "   Price per 1M $($price[1]) tokens"
                if ($value) { Set-Setting $price[0] $value.Trim() }
            }
        }
        if ((Get-Setting 'PBI_MODELING_MCP_ACCEPT_EULA') -ne 'true') {
            Write-Host ''
            Write-Host "   t2pbi refreshes data and checks DAX through Microsoft's Power BI Authoring MCP server."
            Write-Host "   It starts only if you accept its EULA. Read it first: $EulaUrl"
            $answer = Read-Host '   Do you accept it? Type yes to accept'
            if ($answer -eq 'yes') {
                Set-Setting 'PBI_MODELING_MCP_ACCEPT_EULA' 'true'
                Write-Done 'accepted (PBI_MODELING_MCP_ACCEPT_EULA=true in .env)'
            } else {
                Write-Note 'Not accepted: t2pbi cannot run until you set PBI_MODELING_MCP_ACCEPT_EULA=true in .env.'
            }
        }
        Write-Done 'saved to .env (nothing shown)'
    }

    # ------------------------------------------------------------------------------------------------
    # 7. What this machine has, and what next
    # ------------------------------------------------------------------------------------------------

    Write-Step 't2pbi check'
    $checkArgs = @('check')
    if ($NonInteractive) { $checkArgs += '--offline' }
    & $t2pbi @checkArgs
    $ready = $LASTEXITCODE -eq 0

    Write-Host ''
    if ($ready) {
        Write-Host 'Next:' -ForegroundColor Cyan
        Write-Host '  1. Open Power BI Desktop once, sign in, and close it.'
        Write-Host '  2. Start the supervisor UI:   .venv\Scripts\t2pbi ui'
        Write-Host '  3. New migration: workbook samples\Book1\Book1.twb, screenshots samples\Book1\screenshots,'
        Write-Host '     refine on, a budget of 3.'
    } else {
        Write-Host 'Setup is done, but t2pbi check found something missing (above). Fix it and run this script again.' -ForegroundColor Yellow
    }
    return
}

# Run from the repository's folder; the caller's folder is restored however the script ends.
# Its output isn't captured: npm, pip and dotnet print as they go.
Push-Location $Root
try {
    Invoke-Setup
} finally {
    Pop-Location
}
exit 0
