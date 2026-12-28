# FastCC: Windows set-up. Started by "Install FastCC.bat" (double-click).
# Installs what is missing (WSL and Ubuntu 24.04), then runs installer/fastpay-blue.sh inside Ubuntu, which installs
# everything else (Python packages, nginx, Asterisk 24) and the FastCC contact center itself.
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
  Stop-Transcript | Out-Null; exit 1
}
trap {
  Write-Host ""
  Write-Host "UNEXPECTED ERROR: $($_.Exception.Message)" -ForegroundColor Red
  Write-Host "  at line $($_.InvocationInfo.ScriptLineNumber): $($_.InvocationInfo.Line.Trim())" -ForegroundColor Red
  Write-Host "Details are in $Log . Please send that file." -ForegroundColor Red
  try { Stop-Transcript | Out-Null } catch {}
  exit 1
}
function IsAdmin { ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
$env:WSL_UTF8 = '1'                                         # wsl.exe's own messages in UTF-8, like Ubuntu's
[Console]::OutputEncoding = [Text.Encoding]::UTF8
# Run wsl.exe quietly and read what it says. Never waits forever: a hidden prompt (e.g. "Press any key to install")
# would otherwise hang set-up, so anything over the time limit is stopped.
function Wsl([string[]]$a, [int]$TimeoutSec = 120) {
  if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return @{ Code = 9009; Out = 'wsl.exe not found' } }
  $out = [IO.Path]::GetTempFileName(); $err = [IO.Path]::GetTempFileName()
  $argStr = ($a | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }) -join ' '
  try {
    $p = Start-Process -FilePath 'wsl.exe' -ArgumentList $argStr -NoNewWindow -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $null = $p.Handle                                          # makes ExitCode available afterwards
    if (-not $p.WaitForExit($TimeoutSec * 1000)) { try { $p.Kill() } catch {}; return @{ Code = 1460; Out = "wsl $argStr took longer than $TimeoutSec s" } }
    $p.WaitForExit()
    $o = "$(Get-Content $out -Raw -Encoding UTF8)$(Get-Content $err -Raw -Encoding UTF8)" -replace "`0", ''
    return @{ Code = $p.ExitCode; Out = $o.Trim() }
  } finally { Remove-Item $out, $err -Force -ErrorAction SilentlyContinue }
}
# Run wsl.exe in this window, so its progress and any question it asks are visible.
function WslVisible([string[]]$a) {
  $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & wsl.exe @a; return $LASTEXITCODE } finally { $ErrorActionPreference = $prev }
}
function DistroReady { (Wsl @('-d', $Distro, '-u', 'root', '-e', 'true')).Code -eq 0 }

Write-Host ""
Write-Host "  FastCC contact center - set-up for Windows" -ForegroundColor Cyan
Write-Host "  ------------------------------------------------"
Write-Host "  First time: about 40-60 minutes (most of it builds the phone server). Keep the laptop on and connected."
Write-Host ""

# ---- 0. Windows version and administrator rights
$build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber
if ($build -lt 19041) { Fail "Windows 10 version 2004 (build 19041) or newer, or Windows 11, is needed. This PC has build $build." }
if (-not (IsAdmin)) { Fail "Administrator rights are needed. Right-click 'Install FastCC.bat' and choose 'Run as administrator'." }
Say "Running as administrator"
if (-not (Test-Path (Join-Path $Root 'installer\fastpay-blue.sh'))) { Fail "The package is incomplete: installer\fastpay-blue.sh is missing next to this file. Unzip the whole package and try again." }
$free = [math]::Round((Get-PSDrive -Name $env:SystemDrive.TrimEnd(':')).Free / 1GB)
if ($free -lt 15) { Fail "At least 15 GB of free disk space is needed on $env:SystemDrive (there is $free GB)." }

# ---- 1. WSL (Windows Subsystem for Linux)
Say "1/5  Checking WSL (Windows Subsystem for Linux)"
function WslInstalled {
  if ((Wsl @('--version') 30).Code -eq 0) { return $true }          # WSL from the Store (current Windows 10/11)
  $f = Get-WindowsOptionalFeature -Online -FeatureName Microsoft-Windows-Subsystem-Linux -ErrorAction SilentlyContinue
  $v = Get-WindowsOptionalFeature -Online -FeatureName VirtualMachinePlatform -ErrorAction SilentlyContinue
  return ($f -and $f.State -eq 'Enabled' -and $v -and $v.State -eq 'Enabled')
}
if (WslInstalled) { Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'FastPayBlueSetup' -ErrorAction SilentlyContinue }
if (-not (WslInstalled)) {
  Say "     Installing WSL. Windows will ask for a restart; set-up carries on by itself afterwards."
  Warn "If Windows asks you to 'Press any key to install', press a key (not Esc). Click Yes if Windows asks for permission."
  $code = WslVisible @('--install', '--no-distribution')
  if ($code -ne 0 -and -not (WslInstalled)) {
    Warn "Trying the Windows features route instead..."
    $f1 = Start-Process dism.exe -ArgumentList '/online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart' -Wait -PassThru -NoNewWindow
    $f2 = Start-Process dism.exe -ArgumentList '/online /enable-feature /featurename:VirtualMachinePlatform /all /norestart' -Wait -PassThru -NoNewWindow
    if (@(0, 3010) -notcontains $f1.ExitCode -or @(0, 3010) -notcontains $f2.ExitCode) {
      Fail "WSL could not be switched on. Virtualization may be off in the BIOS/UEFI settings, or blocked by company policy (ask IT)."
    }
  }
  # carry on after the restart
  Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'FastPayBlueSetup' `
    -Value "cmd.exe /c `"`"$(Join-Path $Root 'Install FastCC.bat')`"`""
  Write-Host ""
  Warn "Restart Windows now. After you sign in again, FastCC set-up continues by itself."
  Stop-Transcript | Out-Null
  if ((Read-Host "Restart now? (Y/N)") -match '^[Yy]') { Restart-Computer -Force }
  exit 3
}
$null = Wsl @('--set-default-version', '2')
Say "     Updating WSL (a few minutes at most)"
$null = Wsl @('--update') 300   # newest WSL, fixes many networking issues

# ---- 2. Ubuntu 24.04 inside WSL
Say "2/5  Checking Ubuntu 24.04 inside WSL"
# Reuse an Ubuntu that is already there (e.g. from 'wsl --install'), if it is a version FastCC supports
function UbuntuVersion($d) {
  $r = Wsl @('-d', $d, '-u', 'root', '-e', 'bash', '-c', '. /etc/os-release; echo $ID $VERSION_ID') 60
  if ($r.Code -eq 0) { return $r.Out.Trim() } else { return '' }
}
foreach ($d in @('Ubuntu-24.04', 'Ubuntu', 'Ubuntu-22.04')) {
  $ver = UbuntuVersion $d
  if ($ver -match '^ubuntu (24\.04|22\.04)$') { $Distro = $d; Say "     Using the Ubuntu already installed: $d ($ver)"; break }
  elseif ($ver) { Say "     Found $d ($ver), not a supported version (22.04 or 24.04); FastCC will use its own Ubuntu 24.04" }
}
if (-not (DistroReady)) {
  Say "     Installing Ubuntu 24.04 (download about 1 GB)..."
  $code = WslVisible @('--install', '-d', $Distro, '--no-launch')
  if ($code -ne 0 -and -not (DistroReady)) { Fail "Ubuntu 24.04 could not be installed. Check the internet connection, or ask IT whether the Microsoft Store / WSL downloads are blocked." }
  if (-not (DistroReady)) {
    # older WSL: the Ubuntu app needs a first start; set it up with only the root account (no questions)
    $exe = Get-Command 'ubuntu2404.exe' -ErrorAction SilentlyContinue
    if ($exe) { & $exe.Source install --root | Out-Null }
  }
  if (-not (DistroReady)) { Fail "Ubuntu 24.04 was installed but doesn't start. Restart Windows and run 'Install FastCC.bat' again." }
}
Set-Content -Path (Join-Path $LogDir 'distro.txt') -Value $Distro -Encoding ASCII -NoNewline   # used by Start/Stop
$v = (Wsl @('-d', $Distro, '-u', 'root', '-e', 'bash', '-c', '. /etc/os-release; echo $VERSION_ID')).Out.Trim()
Say "     Ubuntu $v is ready"

# ---- 3. FastCC inside Ubuntu (installs Python packages, nginx, Asterisk 24...)
Say "3/5  Installing FastCC inside Ubuntu (first time 40-60 minutes; progress is shown below)"
$wslRoot = (Wsl @('-d', $Distro, '-u', 'root', '-e', 'wslpath', '-a', $Root)).Out.Trim()
# copy the package into Ubuntu's own disk (fast, and safe from Windows line endings), then run the installer
$cmd = "set -e; rm -rf /root/fastpay-package; mkdir -p /root/fastpay-package; cp -a '$wslRoot/.' /root/fastpay-package/; " +
       "find /root/fastpay-package -type f \( -name '*.sh' -o -name '*.conf' -o -name '*.py' -o -name '*.env*' \) -exec sed -i 's/\r$//' {} +; " +
       "bash /root/fastpay-package/installer/fastpay-blue.sh install"
& wsl.exe -d $Distro -u root -e bash -c $cmd
if ($LASTEXITCODE -ne 0) { Fail "The FastCC installer inside Ubuntu stopped (see the messages above)." }

# ---- 4. Shortcuts
Say "4/5  Adding 'FastCC' to the desktop and Start menu"
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'))) {
  foreach ($old in @('Fast Blue CC.lnk', 'FastPay Blue.lnk')) { Remove-Item -LiteralPath (Join-Path $dir $old) -ErrorAction SilentlyContinue }   # renamed to FastCC
  $lnk = $shell.CreateShortcut((Join-Path $dir 'FastCC.lnk'))
  $lnk.TargetPath = Join-Path $Root 'Start FastCC.bat'
  $lnk.WorkingDirectory = $Root
  $lnk.Description = 'Start the FastCC contact center'
  $lnk.IconLocation = "$env:SystemRoot\System32\shell32.dll,43"
  $lnk.Save()
}

# ---- 5. Done
Say "5/5  Set-up finished"
$pw = (Wsl @('-d', $Distro, '-u', 'root', '-e', 'bash', '-c', "sed -n 's/^CC_DEMO_PASSWORD=//p' /etc/fastpay-blue/app.env")).Out.Trim()
Write-Host ""
Write-Host "  To start FastCC: double-click 'FastCC' on the desktop." -ForegroundColor Cyan
Write-Host "  Then open http://localhost:8080 and sign in as agent, supervisor, manager, compliance or admin."
Write-Host "  Demo password: $pw" -ForegroundColor Cyan
Write-Host ""
Stop-Transcript | Out-Null
if ((Read-Host "Start FastCC now? (Y/N)") -match '^[Yy]') { Start-Process (Join-Path $Root 'Start FastCC.bat') }
