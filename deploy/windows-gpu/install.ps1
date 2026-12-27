# Makes the desktop icon that turns GPU sharing on and off (docs/gpu-runner.md).
# The Tailscale app is not needed: the icon runs its own small copy (tailnet/main.go).
# Build gpu-share.exe first and put it next to this file, with a file keys.pub that
# holds the public ssh keys to let in, one per line. Then run once on the Windows
# machine, as administrator:
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Name "Sam"
# After this, ssh is off until the icon's window is open, also after a restart. It
# only lets in the standard user "fleet-gpu", which this creates, and only with a key.
#   -Linux          also installs WSL, for container jobs. It only runs while the window
#                   is open. Without this switch an earlier -Linux stays as it is.
#   -Remove Linux   takes WSL and everything of the container jobs away again
#   -Remove All     takes away all that this script ever made, and that user
param([string]$Name, [string]$Machine = 'gpu-laptop', [switch]$Linux,
      [ValidateSet('Linux', 'All')][string]$Remove)
$ErrorActionPreference = 'Stop'
$user = 'fleet-gpu'
$dir = Join-Path $env:ProgramFiles 'gpu-share'   # only administrators can write here
$ssh = "$env:ProgramData\ssh"
$hide = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
$desktop = [Environment]::GetFolderPath('Desktop')
$wslUrl = 'https://github.com/microsoft/WSL/releases/download/3.0.5/wsl.3.0.5.0.x64.msi'
$wslSum = '2313efc5873e3f8552f42e77f950fabd913c0289078fa89d2100f3421a525eaa'

function Test-Closed {
    foreach ($f in 'window', 'switch') {
        if (Test-Path "$dir\$f.lock") {
            try { [IO.File]::Open("$dir\$f.lock", 'Open', 'ReadWrite', 'None').Dispose() }
            catch { throw 'Close the GPU window first, and wait a few seconds' }
        }
    }
}
function Remove-Linux {
    if (-not (Test-Path "$dir\linux.txt")) { return }   # this script did not install WSL
    $product = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Lxss\MSI' -ErrorAction SilentlyContinue).ProductCode
    if ($product) {
        $code = (Start-Process msiexec.exe "/x $product /qn /norestart SKIPMSIX=1" -Wait -PassThru).ExitCode
        if ($code -notin 0, 3010) { throw "WSL could not be removed (msiexec exit code $code)" }
    }
    # WSL's own uninstaller leaves its virtual network behind.
    Get-HnsNetwork -ErrorAction SilentlyContinue | Where-Object Name -like 'WSL*' | Remove-HnsNetwork
    # rd takes a link away without following it: that user could have made one.
    # Without a job yet there is nothing here, and rd and del then write to stderr. That
    # would stop this script: so the redirect is cmd's own, and each runs only when there
    # is something to take away.
    $linuxDir = "$env:SystemDrive\Users\$user\.fleet-gpu-linux"
    if (Test-Path $linuxDir) { cmd /c "rd /s /q `"$linuxDir`" 2>nul" }
    $wslCfg = "$env:SystemDrive\Users\$user\.wslconfig"
    if (Test-Path $wslCfg) { cmd /c "del /q `"$wslCfg`" 2>nul" }
    Remove-Item "$dir\linux.txt"
    'WSL and the container jobs are gone.'
}
if ($Remove) {
    Test-Closed
    if (Test-Path "$dir\off.ps1") { & "$dir\off.ps1" | Out-Null }
    Remove-Linux
    if ($Remove -eq 'Linux') { return }
    foreach ($t in 'on', 'off') { Unregister-ScheduledTask "gpu-share-$t" -Confirm:$false -ErrorAction SilentlyContinue }
    Remove-Item "$desktop\GPU for *.lnk"
    if (Get-LocalUser $user -ErrorAction SilentlyContinue) {
        $sid = (Get-LocalUser $user).SID.Value
        Get-CimInstance Win32_UserProfile -Filter "SID='$sid'" | Remove-CimInstance
        Remove-LocalUser $user
    }
    Remove-ItemProperty $hide -Name $user -ErrorAction SilentlyContinue
    Remove-Item "$ssh\fleet_gpu_keys" -Force -ErrorAction SilentlyContinue
    if (Test-Path "$ssh\sshd_config.before-gpu-share") {
        Move-Item -Force "$ssh\sshd_config.before-gpu-share" "$ssh\sshd_config"
    }
    Remove-Item -Recurse -Force $dir
    'All gone. ssh is off. Windows'' own OpenSSH Server is still installed: Settings, Optional features.'
    return
}

if (-not $Name) {   # again on the same machine: keep the name on the icon
    $Name = (Get-Item "$desktop\GPU for *.lnk" -ErrorAction SilentlyContinue | Select-Object -First 1).BaseName -replace '^GPU for '
    if (-not $Name) { throw 'Give -Name, the name to show on the icon' }
}
# Later runs may leave keys.pub and gpu-share.exe out: then the ones from before stay.
$from = "$PSScriptRoot\keys.pub", "$ssh\fleet_gpu_keys" | Where-Object { Test-Path $_ } | Select-Object -First 1
$keys = @(if ($from) { Get-Content $from | Where-Object { $_.Trim() } })
if (-not $keys -or ($keys -notmatch '^(ssh|ecdsa|sk)-\S+ [A-Za-z0-9+/=]+( |$)')) {
    throw 'keys.pub must hold public ssh keys only, one per line'
}
if (-not (Test-Path "$PSScriptRoot\gpu-share.exe") -and -not (Test-Path "$dir\gpu-share.exe")) {
    throw 'gpu-share.exe must be next to this file'
}
New-Item -ItemType Directory -Force $dir, "$dir\tailnet" | Out-Null
# Locks (see switch.ps1). The user that runs tasks may not open them, or a task could
# pretend that the window is open. "OpenOrCreate" fails while the window holds its lock.
# The icon's owner needs to write: Windows lets others read past the lock of a mere reader.
try { foreach ($f in 'window', 'switch') { [IO.File]::Open("$dir\$f.lock", 'OpenOrCreate', 'ReadWrite', 'None').Dispose() } }
catch { throw "Close the window 'GPU for $Name' first" }
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls "$dir\switch.lock" /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
icacls "$dir\window.lock" /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' "*${me}:M" | Out-Null
# The tailnet login is kept here, for administrators only.
icacls "$dir\tailnet" /inheritance:r /grant '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null
Get-Process gpu-share -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 1
# A copy of this script stays here too, where only administrators can change it.
if ($PSScriptRoot -ne $dir) {
    foreach ($f in 'gpu-share.exe', 'install.ps1') {
        if (Test-Path "$PSScriptRoot\$f") { Copy-Item -Force "$PSScriptRoot\$f" "$dir\$f" }
    }
}

# Tasks run as this user: no administrator, no way into the other users' home folders.
# Its password is random and never shown, so nobody can sign in with it.
$random = New-Object byte[] 24
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($random)
$password = ConvertTo-SecureString ([Convert]::ToBase64String($random) + 'aA1!') -AsPlainText -Force
if (-not (Get-LocalUser $user -ErrorAction SilentlyContinue)) {
    New-LocalUser $user -Password $password -Description 'Runs GPU tasks for the fleet' | Out-Null
}
Set-LocalUser $user -Password $password -PasswordNeverExpires $true -UserMayChangePassword $false
Add-LocalGroupMember -SID S-1-5-32-545 -Member $user -ErrorAction SilentlyContinue      # Users
Remove-LocalGroupMember -SID S-1-5-32-544 -Member $user -ErrorAction SilentlyContinue   # Administrators
if (-not (Test-Path $hide)) { New-Item -Force $hide | Out-Null }
New-ItemProperty $hide -Name $user -Value 0 -PropertyType DWord -Force | Out-Null   # not on the sign-in screen

# The user cannot change its own keys.
if (-not (Test-Path "$ssh\ssh_host_ed25519_key")) { Start-Service sshd; Stop-Service sshd }   # makes the host keys
Set-Content "$ssh\fleet_gpu_keys" -Encoding ascii -Value $keys
icacls "$ssh\fleet_gpu_keys" /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
icacls "$ssh\fleet_gpu_keys" /setowner '*S-1-5-32-544' | Out-Null

# ssh answers only to this machine itself; gpu-share.exe is the one way in.
if ((Test-Path "$ssh\sshd_config") -and -not (Test-Path "$ssh\sshd_config.before-gpu-share")) {
    Copy-Item "$ssh\sshd_config" "$ssh\sshd_config.before-gpu-share"
}
Set-Content "$ssh\sshd_config" -Encoding ascii -Value @"
ListenAddress 127.0.0.1
AllowUsers $user
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile __PROGRAMDATA__/ssh/fleet_gpu_keys
AllowTcpForwarding no
Subsystem sftp sftp-server.exe
"@
& "$env:SystemRoot\System32\OpenSSH\sshd.exe" -t
if ($LASTEXITCODE) { throw 'sshd does not accept its new settings' }

# WSL, for that user's container jobs only. Its service would start with Windows, and its
# installer shows it in the start menu and the Explorer; nobody else here should notice it.
if ($Linux) {
    $own = Get-ChildItem Registry::HKEY_USERS -ErrorAction SilentlyContinue | Where-Object {
        $_.PSChildName -ne (Get-LocalUser $user).SID.Value -and
        (Get-ChildItem "Registry::$($_.Name)\Software\Microsoft\Windows\CurrentVersion\Lxss" -ErrorAction SilentlyContinue |
            Where-Object { $_.GetValue('DistributionName') }) }
    if ($own -or ((Test-Path "$env:ProgramFiles\WSL\wslservice.exe") -and -not (Test-Path "$dir\linux.txt"))) {
        throw 'WSL is here already. This would turn it off with the window and -Remove would take it away, so it stops here.'
    }
    if (-not (Test-Path "$env:ProgramFiles\WSL\wslservice.exe")) {
        $msi = "$dir\wsl.msi"
        curl.exe -L --fail -o $msi $wslUrl
        if ((Get-FileHash $msi).Hash -ne $wslSum) { Remove-Item $msi; throw 'The WSL download is not the expected file' }
        # From here on it is this script's own, for off.ps1 and -Remove.
        Set-Content "$dir\linux.txt" 'install.ps1 installed WSL'
        $code = (Start-Process msiexec.exe "/i `"$msi`" /qn /norestart SKIPMSIX=1" -Wait -PassThru).ExitCode
        Remove-Item $msi
        if ($code -notin 0, 3010) { throw "WSL could not be installed (msiexec exit code $code)" }
        if ($code -eq 3010) { 'Windows has to restart once before container jobs work.' }
    }
    $menu = "$env:ProgramData\Microsoft\Windows\Start Menu\Programs"
    Remove-Item "$menu\WSL.lnk", "$menu\WSL Settings.lnk" -ErrorAction SilentlyContinue
    Remove-Item 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Desktop\NameSpace\{B2B4A4D1-2754-4140-A2EB-9A76D9D7CDC6}' -ErrorAction SilentlyContinue
    if ((Get-CimInstance Win32_OptionalFeature -Filter "Name='VirtualMachinePlatform'").InstallState -ne 1) {
        Enable-WindowsOptionalFeature -Online -NoRestart -FeatureName VirtualMachinePlatform | Out-Null
        'Windows has to restart once before container jobs work.'
    }
}

# The window keeps window.lock open. Windows ends that with the window, even if it is
# killed. Turning on and off take turns, and each looks at the window first:
# an "on" that comes late does nothing, and an old "off" leaves a new window alone.
Set-Content "$dir\switch.ps1" -Encoding UTF8 @'
function Test-Window {
    try { [IO.File]::Open("$PSScriptRoot\window.lock", 'Open', 'Read', 'Read').Dispose(); $false }
    catch [IO.FileNotFoundException] { $false }
    catch [IO.IOException] { $true }
    catch { $false }
}
function Enter-Turn {
    while ($true) {
        try { $script:turn = [IO.File]::Open("$PSScriptRoot\switch.lock", 'OpenOrCreate', 'ReadWrite', 'None'); return }
        catch { Start-Sleep -Milliseconds 200 }
    }
}
'@

# Runs for as long as sharing is on, as SYSTEM: signing out ends the window but not this,
# so it still turns everything off.
Set-Content "$dir\on.ps1" -Encoding UTF8 (@'
. "$PSScriptRoot\switch.ps1"
$share = $null
# Ends only after an "off" that really ran. "off" does nothing while a window is open:
# then a new one opened just now, or gpu-share.exe ended by itself and starts again.
do {
    if (-not $share -or $share.HasExited) {
        Enter-Turn
        try {
            if (Test-Window) {
                Enable-LocalUser fleet-gpu
                if (Test-Path "$PSScriptRoot\linux.txt") { Set-Service WSLService -StartupType Manual }
                Restart-Service sshd
                $share = Start-Process cmd.exe "/d /s /c `"`"$PSScriptRoot\gpu-share.exe`" -name MACHINE -dir `"$PSScriptRoot\tailnet`" > `"$PSScriptRoot\log.txt`" 2>&1`"" -NoNewWindow -PassThru
            }
        } finally { $turn.Dispose() }
    }
    while ($share -and -not $share.HasExited -and (Test-Window)) { Start-Sleep 1 }
    & "$PSScriptRoot\off.ps1"
    $open = $LASTEXITCODE
    if ($open) { Start-Sleep 2 }
} while ($open)
'@ -replace 'MACHINE', $Machine)

# Stopping the service leaves open sessions and their commands running, so end those too.
Set-Content "$dir\off.ps1" -Encoding UTF8 @'
. "$PSScriptRoot\switch.ps1"
Enter-Turn
if (Test-Window) { $turn.Dispose(); exit 1 }
Get-Process gpu-share -ErrorAction SilentlyContinue | Stop-Process -Force
Disable-LocalUser fleet-gpu
Stop-Service sshd -Force
Get-CimInstance Win32_Process -Filter "Name='sshd.exe' or Name='sshd-session.exe'" |
    ForEach-Object { taskkill /f /t /pid $_.ProcessId }
Get-Process -IncludeUserName | Where-Object { $_.UserName -like '*\fleet-gpu' } | Stop-Process -Force
# Linux started over ssh runs on until its service stops. Disabled, nothing can start it.
if (Test-Path "$PSScriptRoot\linux.txt") {
    Set-Service WSLService -StartupType Disabled
    Stop-Service WSLService -Force
    Get-Process wslservice -ErrorAction SilentlyContinue | Stop-Process -Force
    # What a job that was cut off left behind. Only these names: that user owns the folder.
    foreach ($f in 'job\fleet-job.vhdx', 'by-hand') {
        Remove-Item "$env:SystemDrive\Users\fleet-gpu\.fleet-gpu-linux\$f" -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep 1   # its log is free to delete only once it is gone
Remove-Item "$PSScriptRoot\log.txt" -ErrorAction SilentlyContinue
$turn.Dispose()
exit 0
'@

Set-Content "$dir\window.ps1" -Encoding UTF8 @'
param([string]$Name)
$lock = $null   # tried for two seconds: "on" and "off" look at it for a moment
for ($i = 0; -not $lock -and $i -lt 20; $i++) {
    try { $lock = [IO.File]::Open("$PSScriptRoot\window.lock", 'Open', 'ReadWrite', 'None') } catch { Start-Sleep -Milliseconds 100 }
}
if (-not $lock) { exit }   # already open
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -Name Power -Namespace Share -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint flags);'
$log = "$env:ProgramFiles\gpu-share\log.txt"
$ticks = 0
schtasks /run /tn gpu-share-on | Out-Null
[Share.Power]::SetThreadExecutionState([uint32]2147483649) | Out-Null   # stay awake
$form = New-Object Windows.Forms.Form -Property @{
    Text = "GPU for $Name"; ClientSize = '440,130'; StartPosition = 'CenterScreen'
    FormBorderStyle = 'FixedSingle'; MaximizeBox = $false; BackColor = 'White' }
$title = New-Object Windows.Forms.Label -Property @{
    Text = 'Starting...'; ForeColor = 'Gray'; Location = '20,20'; AutoSize = $true
    Font = (New-Object Drawing.Font('Segoe UI', 18, [Drawing.FontStyle]::Bold)) }
$info = New-Object Windows.Forms.LinkLabel -Property @{
    Text = ''; LinkArea = '0,0'; Location = '22,75'; Size = '400,45'
    Font = (New-Object Drawing.Font('Segoe UI', 10)) }
$info.Add_LinkClicked({ if ($script:link) { Start-Process $script:link } })
$form.Controls.AddRange(@($title, $info))
$timer = New-Object Windows.Forms.Timer -Property @{ Interval = 1000 }
$timer.Add_Tick({
    # An old log means nothing without the program that writes it.
    $text = ''
    if (Get-Process gpu-share -ErrorAction SilentlyContinue) {
        $text = (Get-Content $log -ErrorAction SilentlyContinue) -join "`n"
    }
    if ($text -match '(?m) online$') {
        $title.Text = 'GPU is ON - keep this open'; $title.ForeColor = 'Green'; $info.LinkArea = '0,0'
        $info.Text = "$Name can use this laptop only while this window is open. You can minimize it. Closing it turns the GPU off."
    } elseif ($text -match 'https://login\.tailscale\.com/\S+') {
        $script:link = $Matches[0]
        $title.Text = 'Login needed'; $title.ForeColor = 'DarkOrange'
        $info.Text = "Click here to log in, or send this to ${Name}: $script:link"
        $info.LinkArea = New-Object Windows.Forms.LinkArea 0, $info.Text.Length
    } else {
        $title.Text = 'Starting...'; $title.ForeColor = 'Gray'; $info.LinkArea = '0,0'; $info.Text = ''
        # Asks again, in case the last window was still turning off. Does nothing while "on" runs.
        if (++$script:ticks % 10 -eq 0) { schtasks /run /tn gpu-share-on | Out-Null }
    }
})
$timer.Start()
try { [Windows.Forms.Application]::Run($form) }
finally { $lock.Dispose(); schtasks /run /tn gpu-share-off | Out-Null }   # no longer open, then off
'@

# Tasks, so the icon needs no administrator prompt.
$who = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$tasks = New-Object -ComObject Schedule.Service
$tasks.Connect()
foreach ($t in 'on', 'off') {
    # SYSTEM has no screen, so nothing needs hiding.
    $run = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$dir\$t.ps1`""
    Register-ScheduledTask -TaskName "gpu-share-$t" -Action $run -Principal $who -Settings $set -Force | Out-Null
    # The person with the icon may start it, and nothing more.
    $task = $tasks.GetFolder('\').GetTask("gpu-share-$t")
    $task.SetSecurityDescriptor($task.GetSecurityDescriptor(4) + "(A;;GRGX;;;$me)", 0)
}
Set-Service sshd -StartupType Manual

$link = (New-Object -ComObject WScript.Shell).CreateShortcut("$desktop\GPU for $Name.lnk")
$link.TargetPath = 'conhost.exe'
$link.Arguments = "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$dir\window.ps1`" -Name `"$Name`""
$link.IconLocation = "$env:SystemRoot\System32\imageres.dll,104"
$link.Save()
"Done: the icon 'GPU for $Name' is on the desktop. If its window is open, close it and click the icon again."
& "$dir\off.ps1" | Out-Null   # an ssh server that still has the old settings must not stay on
