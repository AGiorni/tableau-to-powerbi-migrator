<#
.SYNOPSIS
Create a git worktree of this repository for a second Claude Code session, with the gitignored
things it needs to run: its own virtual environment, .env, the local corpus and the Power BI tools.

.DESCRIPTION
A worktree is a second folder on its own branch, sharing this repository's history. Only tracked
files appear in it, so this script adds the rest:

- its own .venv: an editable install (pip install -e) points at the folder it ran in, so a shared
  environment would make the worktree's tests import the main checkout's code;
- a copy of .env (copied, not linked: the worktree can't change yours);
- copies of samples/local (the gitignored corpus) and of the built tools (tools/node_modules,
  tools/tmdl-validate/bin/publish). Copies rather than links: removing a worktree that holds
  directory links can delete what they point to.

It also keeps .claude/settings.local.json out of git in every worktree (.git/info/exclude is shared).

.EXAMPLE
.\scripts\setup_worktree.ps1 -Path ..\t2pbi-firstpass -Branch firstpass/loop
.\scripts\setup_worktree.ps1 -Path ..\t2pbi-firstpass -Remove     # the branch and its commits stay
#>
param(
    [Parameter(Mandatory)][string]$Path,
    [string]$Branch,
    [string]$From = "main",
    [string]$Extras = "dev,extract,trace",
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (git -C $PSScriptRoot rev-parse --show-toplevel)).Path

if ($Remove) {
    git -C $repo worktree remove --force $Path
    if ($LASTEXITCODE) { throw "git worktree remove failed" }
    Write-Host "Removed $Path. Its branch and commits are still in the repository (git branch -a)."
    return
}
if (-not $Branch) { throw "-Branch is required to create a worktree" }
if (Test-Path $Path) { throw "$Path already exists" }

git -C $repo worktree add $Path -b $Branch $From
if ($LASTEXITCODE) { throw "git worktree add failed" }
$target = (Resolve-Path $Path).Path

# 1. Its own virtual environment, on the same Python as the main checkout's.
$pythonHome = (Get-Content "$repo\.venv\pyvenv.cfg" | Where-Object { $_ -match '^home\s*=' }) -replace '^home\s*=\s*', ''
& "$pythonHome\python.exe" -m venv "$target\.venv"
& "$target\.venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -e "$target[$Extras]"
if ($LASTEXITCODE) { throw "pip install failed" }

# 2. Settings and secrets.
if (Test-Path "$repo\.env") { Copy-Item "$repo\.env" "$target\.env" }

# 3. The corpus and the built tools, copied.
foreach ($dir in "samples\local", "tools\node_modules", "tools\tmdl-validate\bin\publish") {
    if (Test-Path "$repo\$dir") {
        robocopy "$repo\$dir" "$target\$dir" /E /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "copying $dir failed (robocopy $LASTEXITCODE)" }
    }
}
$global:LASTEXITCODE = 0

# 4. Per-session Claude Code settings stay out of git, in every worktree.
$exclude = Join-Path (git -C $repo rev-parse --git-common-dir | Resolve-Path) "info\exclude"
if (-not (Select-String -Path $exclude -SimpleMatch ".claude/settings.local.json" -Quiet)) {
    Add-Content $exclude ".claude/settings.local.json"
}

Write-Host "Worktree ready: $target on branch $Branch (from $From)."
Write-Host "Open that folder in its own VS Code window to start its Claude Code session there."
