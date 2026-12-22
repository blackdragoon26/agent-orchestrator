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

# Runs for as long as sharing is on.
Set-Content "$dir\on.ps1" -Encoding UTF8 (@'
Enable-LocalUser fleet-gpu
Restart-Service sshd
cmd /c "`"$env:ProgramFiles\gpu-share\gpu-share.exe`" -name MACHINE -dir `"$env:ProgramFiles\gpu-share\tailnet`" > `"$env:ProgramFiles\gpu-share\log.txt`" 2>&1"
'@ -replace 'MACHINE', $Machine)

# Stopping the service leaves open sessions and their commands running, so end those too.
Set-Content "$dir\off.ps1" -Encoding UTF8 @'
Get-Process gpu-share -ErrorAction SilentlyContinue | Stop-Process -Force
Disable-LocalUser fleet-gpu
Stop-Service sshd -Force
Get-CimInstance Win32_Process -Filter "Name='sshd.exe' or Name='sshd-session.exe'" |
    ForEach-Object { taskkill /f /t /pid $_.ProcessId }
Get-Process -IncludeUserName | Where-Object { $_.UserName -like '*\fleet-gpu' } | Stop-Process -Force
Start-Sleep 1   # its log is free to delete only once it is gone
Remove-Item "$env:ProgramFiles\gpu-share\log.txt" -ErrorAction SilentlyContinue
'@

Set-Content "$dir\window.ps1" -Encoding UTF8 @'
param([string]$Name)
$mutex = New-Object Threading.Mutex($false, 'Local\gpu-share')
try { $mine = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $mine = $true }
if (-not $mine) { exit }
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -Name Power -Namespace Share -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint flags);'
$log = "$env:ProgramFiles\gpu-share\log.txt"
$clicked = Get-Date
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
    if (-not (Test-Path $log) -or (Get-Item $log).LastWriteTime -lt $clicked) { return }
    $text = (Get-Content $log -ErrorAction SilentlyContinue) -join "`n"
    if ($text -match '(?m) online$') {
        $title.Text = 'GPU is ON - keep this open'; $title.ForeColor = 'Green'; $info.LinkArea = '0,0'
        $info.Text = "$Name can use this laptop only while this window is open. You can minimize it. Closing it turns the GPU off."
        $timer.Stop()
    } elseif ($text -match 'https://login\.tailscale\.com/\S+') {
        $script:link = $Matches[0]
        $title.Text = 'Login needed'; $title.ForeColor = 'DarkOrange'
        $info.Text = "Click here to log in, or send this to ${Name}: $script:link"
        $info.LinkArea = New-Object Windows.Forms.LinkArea 0, $info.Text.Length
    }
})
$timer.Start()
try { [Windows.Forms.Application]::Run($form) }
finally { schtasks /run /tn gpu-share-off | Out-Null }
'@

# Tasks, so the icon needs no administrator prompt.
$who = New-ScheduledTaskPrincipal -UserId (whoami) -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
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
