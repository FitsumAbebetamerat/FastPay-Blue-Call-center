# FastPay Blue: Windows set-up. Started by "Install FastPay Blue.bat" (double-click).
# Installs what is missing (WSL and Ubuntu 24.04), then runs installer/fastpay-blue.sh inside Ubuntu, which installs
# everything else (Python packages, nginx, Asterisk 24) and the FastPay Blue contact center itself.
# Safe to run again: finished steps are skipped. If Windows needs a restart, set-up carries on by itself after it.
param([switch]$Resume)
$ErrorActionPreference = 'Stop'
$Distro = 'Ubuntu-24.04'
$Root = Split-Path -Parent $PSScriptRoot                     # the unpacked package folder
$LogDir = Join-Path $env:LOCALAPPDATA 'FastPayBlue'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir 'setup.log'
Start-Transcript -Path $Log -Append | Out-Null

function Say($t) { Write-Host "==> $t" -ForegroundColor Green }
function Warn($t) { Write-Host "!!  $t" -ForegroundColor Yellow }
function Fail($t) {
  Write-Host ""
  Write-Host "ERROR: $t" -ForegroundColor Red
  Write-Host "Details are in $Log . Send that file to whoever helps you." -ForegroundColor Red
  Stop-Transcript | Out-Null; Read-Host "Press Enter to close"; exit 1
}
function IsAdmin { ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
$env:WSL_UTF8 = '1'                                         # wsl.exe's own messages in UTF-8, like Ubuntu's
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Wsl([string[]]$a) { $o = & wsl.exe @a 2>&1 | Out-String; return @{ Code = $LASTEXITCODE; Out = $o } }
function DistroReady { (Wsl @('-d', $Distro, '-u', 'root', '--', 'true')).Code -eq 0 }

Write-Host ""
Write-Host "  FastPay Blue contact center - set-up for Windows" -ForegroundColor Cyan
Write-Host "  ------------------------------------------------"
Write-Host "  First time: about 40-60 minutes (most of it builds the phone server). Keep the laptop on and connected."
Write-Host ""

# ---- 0. Windows version and administrator rights
$build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber
if ($build -lt 19041) { Fail "Windows 10 version 2004 (build 19041) or newer, or Windows 11, is needed. This PC has build $build." }
if (-not (IsAdmin)) {
  Say "Asking for administrator rights (needed once, to install WSL)..."
  $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`"" + $(if ($Resume) { ' -Resume' } else { '' })
  try { Start-Process powershell.exe -Verb RunAs -ArgumentList $argList } catch { Fail "Administrator rights were refused. Ask IT to run 'Install FastPay Blue.bat' as administrator." }
  Stop-Transcript | Out-Null; exit 0
}
if (-not (Test-Path (Join-Path $Root 'installer\fastpay-blue.sh'))) { Fail "The package is incomplete: installer\fastpay-blue.sh is missing next to this file. Unzip the whole package and try again." }
$free = [math]::Round((Get-PSDrive -Name $env:SystemDrive.TrimEnd(':')).Free / 1GB)
if ($free -lt 15) { Fail "At least 15 GB of free disk space is needed on $env:SystemDrive (there is $free GB)." }

# ---- 1. WSL (Windows Subsystem for Linux)
Say "1/5  Checking WSL (Windows Subsystem for Linux)"
$status = Wsl @('--status')
if ($status.Code -ne 0 -or $status.Out -match 'not installed|nicht installiert') {
  Say "     Installing WSL. Windows will ask for a restart; set-up carries on by itself afterwards."
  $r = Wsl @('--install', '--no-distribution')
  if ($r.Code -ne 0) {
    Write-Host $r.Out
    Fail "WSL could not be installed. Virtualization may be switched off in the BIOS/UEFI settings, or blocked by company policy (ask IT)."
  }
  # carry on after the restart
  Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'FastPayBlueSetup' `
    -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Resume"
  Write-Host ""
  Warn "Restart Windows now. After you sign in again, FastPay Blue set-up continues by itself."
  Stop-Transcript | Out-Null
  if ((Read-Host "Restart now? (Y/N)") -match '^[Yy]') { Restart-Computer -Force }
  exit 0
}
Wsl @('--update') | Out-Null   # newest WSL, fixes many networking issues

# ---- 2. Ubuntu 24.04 inside WSL
Say "2/5  Checking Ubuntu 24.04 inside WSL"
if (-not (DistroReady)) {
  Say "     Installing Ubuntu 24.04 (download about 1 GB)..."
  $r = Wsl @('--install', '-d', $Distro, '--no-launch')
  if ($r.Code -ne 0 -and -not (DistroReady)) { Write-Host $r.Out; Fail "Ubuntu 24.04 could not be installed. Check the internet connection, or ask IT whether the Microsoft Store / WSL downloads are blocked." }
  if (-not (DistroReady)) {
    # older WSL: the Ubuntu app needs a first start; set it up with only the root account (no questions)
    $exe = Get-Command 'ubuntu2404.exe' -ErrorAction SilentlyContinue
    if ($exe) { & $exe.Source install --root | Out-Null }
  }
  if (-not (DistroReady)) { Fail "Ubuntu 24.04 was installed but doesn't start. Restart Windows and run 'Install FastPay Blue.bat' again." }
}
$v = (Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-c', '. /etc/os-release; echo $VERSION_ID')).Out.Trim()
Say "     Ubuntu $v is ready"

# ---- 3. FastPay Blue inside Ubuntu (installs Python packages, nginx, Asterisk 24...)
Say "3/5  Installing FastPay Blue inside Ubuntu (first time 40-60 minutes; progress is shown below)"
$wslRoot = (Wsl @('-d', $Distro, '-u', 'root', '--', 'wslpath', '-a', $Root)).Out.Trim()
# copy the package into Ubuntu's own disk (fast, and safe from Windows line endings), then run the installer
$cmd = "set -e; rm -rf /root/fastpay-package; mkdir -p /root/fastpay-package; cp -a '$wslRoot/.' /root/fastpay-package/; " +
       "find /root/fastpay-package -type f \( -name '*.sh' -o -name '*.conf' -o -name '*.py' -o -name '*.env*' \) -exec sed -i 's/\r$//' {} +; " +
       "bash /root/fastpay-package/installer/fastpay-blue.sh install"
& wsl.exe -d $Distro -u root -- bash -c $cmd
if ($LASTEXITCODE -ne 0) { Fail "The FastPay Blue installer inside Ubuntu stopped (see the messages above)." }

# ---- 4. Shortcuts
Say "4/5  Adding 'FastPay Blue' to the desktop and Start menu"
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'))) {
  $lnk = $shell.CreateShortcut((Join-Path $dir 'FastPay Blue.lnk'))
  $lnk.TargetPath = Join-Path $Root 'Start FastPay Blue.bat'
  $lnk.WorkingDirectory = $Root
  $lnk.Description = 'Start the FastPay Blue contact center'
  $lnk.IconLocation = "$env:SystemRoot\System32\shell32.dll,43"
  $lnk.Save()
}

# ---- 5. Done
Say "5/5  Set-up finished"
$pw = (Wsl @('-d', $Distro, '-u', 'root', '--', 'bash', '-c', "sed -n 's/^CC_DEMO_PASSWORD=//p' /etc/fastpay-blue/app.env")).Out.Trim()
Write-Host ""
Write-Host "  To start FastPay Blue: double-click 'FastPay Blue' on the desktop." -ForegroundColor Cyan
Write-Host "  Then open http://localhost:8080 and sign in as agent, supervisor, manager, compliance or admin."
Write-Host "  Demo password: $pw" -ForegroundColor Cyan
Write-Host ""
Stop-Transcript | Out-Null
if ((Read-Host "Start FastPay Blue now? (Y/N)") -match '^[Yy]') { Start-Process (Join-Path $Root 'Start FastPay Blue.bat') }
