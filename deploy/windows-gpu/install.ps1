# Makes the desktop icon that turns GPU sharing on and off (docs/gpu-runner.md).
# The Tailscale app is not needed: the icon runs its own small copy (tailnet/main.go).
# Build gpu-share.exe first and put it next to this file, with a file keys.pub that
# holds the public ssh keys to let in, one per line. Then run once on the Windows
# machine, as administrator:
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Name "Sam"
# After this, ssh is off until the icon's window is open, also after a restart. It
# only lets in the standard user "fleet-gpu", which this creates, and only with a key.
param([Parameter(Mandatory)][string]$Name, [string]$Machine = 'gpu-laptop')
$ErrorActionPreference = 'Stop'
$user = 'fleet-gpu'
$keys = @(Get-Content "$PSScriptRoot\keys.pub" | Where-Object { $_.Trim() })
if (-not $keys -or ($keys -notmatch '^(ssh|ecdsa|sk)-\S+ [A-Za-z0-9+/=]+( |$)')) {
    throw 'keys.pub must hold public ssh keys only, one per line'
}
$dir = Join-Path $env:ProgramFiles 'gpu-share'   # only administrators can write here
New-Item -ItemType Directory -Force $dir, "$dir\tailnet" | Out-Null
# Locks (see switch.ps1). The user that runs tasks may not open them, or a task could
# pretend that the window is open. "OpenOrCreate" fails while the window holds its lock.
try { foreach ($f in 'window', 'switch') { [IO.File]::Open("$dir\$f.lock", 'OpenOrCreate', 'ReadWrite', 'None').Dispose() } }
catch { throw "Close the window 'GPU for $Name' first" }
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls "$dir\switch.lock" /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
icacls "$dir\window.lock" /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' "*${me}:R" | Out-Null
# The tailnet login is kept here, for administrators only.
icacls "$dir\tailnet" /inheritance:r /grant '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null
Get-Process gpu-share -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 1
Copy-Item -Force "$PSScriptRoot\gpu-share.exe" "$dir\gpu-share.exe"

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
$hide = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
if (-not (Test-Path $hide)) { New-Item -Force $hide | Out-Null }
New-ItemProperty $hide -Name $user -Value 0 -PropertyType DWord -Force | Out-Null   # not on the sign-in screen

# The user cannot change its own keys.
$ssh = "$env:ProgramData\ssh"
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

# Runs for as long as sharing is on.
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
Start-Sleep 1   # its log is free to delete only once it is gone
Remove-Item "$PSScriptRoot\log.txt" -ErrorAction SilentlyContinue
$turn.Dispose()
exit 0
'@

Set-Content "$dir\window.ps1" -Encoding UTF8 @'
param([string]$Name)
$lock = $null   # tried for two seconds: "on" and "off" look at it for a moment
for ($i = 0; -not $lock -and $i -lt 20; $i++) {
    try { $lock = [IO.File]::Open("$PSScriptRoot\window.lock", 'Open', 'Read', 'None') } catch { Start-Sleep -Milliseconds 100 }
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
$who = New-ScheduledTaskPrincipal -UserId (whoami) -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
foreach ($t in 'on', 'off') {
    $run = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$dir\$t.ps1`""
    Register-ScheduledTask -TaskName "gpu-share-$t" -Action $run -Principal $who -Settings $set -Force | Out-Null
}
Set-Service sshd -StartupType Manual

$link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) "GPU for $Name.lnk"))
$link.TargetPath = 'conhost.exe'
$link.Arguments = "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$dir\window.ps1`" -Name `"$Name`""
$link.IconLocation = "$env:SystemRoot\System32\imageres.dll,104"
$link.Save()
"Done: the icon 'GPU for $Name' is on the desktop. If its window is open, close it and click the icon again."
& "$dir\off.ps1" | Out-Null   # an ssh server that still has the old settings must not stay on
