# Create the current user's autoCode desktop shortcut.
# Usage (from the full folder):
#   powershell -ExecutionPolicy Bypass -File scripts\create_shortcut.ps1
# Optional:
#   -Name "autoCode" -DesktopPath "D:\somewhere"

param(
    [string]$Name = "autoCode",
    [string]$DesktopPath = [Environment]::GetFolderPath("Desktop")
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot "launch_autocode.vbs"
$icon = Join-Path $root "assets\autocode.ico"
$wscript = Join-Path $env:SystemRoot "System32\wscript.exe"

if (-not (Test-Path -LiteralPath $launcher)) {
    throw "Missing launcher: $launcher"
}
if (-not (Test-Path -LiteralPath $icon)) {
    throw "Missing icon: $icon`nRun: .venv\Scripts\python.exe scripts\make_icon.py"
}
if (-not (Test-Path -LiteralPath $wscript)) {
    throw "Missing Windows Script Host: $wscript"
}
if ([string]::IsNullOrWhiteSpace($DesktopPath)) {
    $DesktopPath = [Environment]::GetFolderPath("UserProfile") + "\Desktop"
}
if (-not (Test-Path -LiteralPath $DesktopPath)) {
    New-Item -ItemType Directory -Force -Path $DesktopPath | Out-Null
}

$shortcutPath = Join-Path $DesktopPath ($Name + ".lnk")
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $wscript
$shortcut.Arguments = '"' + $launcher + '"'
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = "$icon,0"
$shortcut.Description = "autoCode - programming problem workbench"
$shortcut.WindowStyle = 1
$shortcut.Save()

$check = $shell.CreateShortcut($shortcutPath)
Write-Output "shortcut: $shortcutPath"
Write-Output "target:  $($check.TargetPath)"
Write-Output "args:    $($check.Arguments)"
Write-Output "workdir: $($check.WorkingDirectory)"
Write-Output "icon:    $($check.IconLocation)"
