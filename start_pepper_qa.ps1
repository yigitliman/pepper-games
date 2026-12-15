# start_pepper_qa.ps1 -- one-click start of the "Ask Pepper" Q&A game.
#
#   1. checks the saved settings (HCTL_BASE_URL, HCTL_TOKEN, PEPPER_SSH_PASSWORD)
#   2. turns on the "Pepper" Windows hotspot
#   3. waits until Pepper shows up on the hotspot network (its IP may change)
#   4. starts the Q&A game; close the window or press Ctrl+C to stop it
#
# No secrets live in this file: they are read from your Windows user
# environment variables (set them once with setx, see README.md).

param(
    [ValidateSet('en', 'de')] [string]$Lang = '',
    [int]$WaitSeconds = 300
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# settings saved with setx are only visible to new processes; read them
# straight from the user registry so this works even in an old window
foreach ($n in 'HCTL_BASE_URL', 'HCTL_TOKEN', 'PEPPER_SSH_PASSWORD') {
    $v = [Environment]::GetEnvironmentVariable($n, 'User')
    if ($v) { Set-Item "env:$n" $v }
    if (-not (Get-Item "env:$n" -ErrorAction SilentlyContinue)) {
        throw "$n is not set. Save it once with:  setx $n `"...`"  (ask a lab member)"
    }
}

$python = "$env:USERPROFILE\AppData\Local\miniconda3\envs\pepper\python.exe"
if (-not (Test-Path $python)) { throw "Python env not found at $python (see SETUP.md)." }
$lib = Get-ChildItem -Path "$root\sdk" -Recurse -Directory -Filter 'lib' -ErrorAction SilentlyContinue |
       Where-Object { Test-Path (Join-Path $_.FullName 'qi\__init__.py') } |
       Select-Object -First 1 -ExpandProperty FullName
if (-not $lib) { throw "pynaoqi SDK not found under $root\sdk (see README.md)." }
$env:PYTHONPATH = $lib
$env:PATH = "$lib;$env:PATH"
$env:PYTHONUNBUFFERED = '1'

if (-not $Lang) {
    $answer = Read-Host 'Language: [1] English  [2] Deutsch  (Enter = English)'
    $Lang = if ($answer -eq '2') { 'de' } else { 'en' }
}

Write-Host '1/3  Turning on the "Pepper" hotspot ...' -ForegroundColor Cyan
& powershell -NoProfile -ExecutionPolicy Bypass -File "$root\start_pepper_hotspot.ps1"

Write-Host '2/3  Looking for Pepper (switch it on if it is off) ...' -ForegroundColor Cyan
function Find-Pepper {
    $pings = 2..254 | ForEach-Object {
        $ip = "192.168.137.$_"
        $c = New-Object Net.Sockets.TcpClient
        @{ ip = $ip; c = $c; t = $c.ConnectAsync($ip, 9559) }
    }
    Start-Sleep -Milliseconds 800
    $hit = $pings | Where-Object { $_.t.IsCompleted -and -not $_.t.IsFaulted -and $_.c.Connected } |
           Select-Object -First 1
    $pings | ForEach-Object { $_.c.Close() }
    if ($hit) { return $hit.ip }
}
$deadline = (Get-Date).AddSeconds($WaitSeconds)
$ip = $null
while (-not $ip -and (Get-Date) -lt $deadline) {
    $ip = Find-Pepper
    if (-not $ip) { Write-Host '     not on the network yet, retrying ...'; Start-Sleep -Seconds 5 }
}
if (-not $ip) { throw "Pepper did not join the hotspot within $WaitSeconds s. Is it switched on?" }
Write-Host "     found Pepper at $ip" -ForegroundColor Green

Write-Host "3/3  Starting the Q&A game ($Lang). Close this window or press Ctrl+C to stop." -ForegroundColor Cyan
& $python -W ignore "$root\pepper_qa_game.py" -ip $ip -l $Lang -r 0
