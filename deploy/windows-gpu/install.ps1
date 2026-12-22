# Makes the desktop icon that turns GPU sharing on and off (docs/gpu-runner.md).
# Run once on the Windows machine, as administrator:
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Name "Sam"
# After this, ssh is off until the icon's window is open, also after a restart.
param([Parameter(Mandatory)][string]$Name)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:ProgramFiles 'gpu-share'   # only administrators can write here
New-Item -ItemType Directory -Force $dir | Out-Null

Set-Content "$dir\on.ps1" -Encoding UTF8 @'
Start-Service sshd
# With Tailscale, reconnect it too, so the icon is the only thing to click.
$tailscale = "$env:ProgramFiles\Tailscale\tailscale.exe"
if (Test-Path $tailscale) {
    Start-Service Tailscale
    & $tailscale up --timeout=30s
}
'@

# Stopping the service leaves open sessions and their commands running, so end those too.
Set-Content "$dir\off.ps1" -Encoding UTF8 @'
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
    Where-Object { $_.CommandLine -like '*.fleet-gpu-run\run.cmd*' } |
    ForEach-Object { taskkill /f /t /pid $_.ProcessId }
Get-CimInstance Win32_Process -Filter "Name='sshd.exe' or Name='sshd-session.exe'" |
    ForEach-Object { taskkill /f /t /pid $_.ProcessId }
Stop-Service sshd -Force
'@

Set-Content "$dir\window.ps1" -Encoding UTF8 @'
param([string]$Name)
$mutex = New-Object Threading.Mutex($false, 'Local\gpu-share')
try { $mine = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $mine = $true }
if (-not $mine) { exit }
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -Name Power -Namespace Share -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint flags);'
schtasks /run /tn gpu-share-on | Out-Null
[Share.Power]::SetThreadExecutionState([uint32]2147483649) | Out-Null   # stay awake
$form = New-Object Windows.Forms.Form -Property @{
    Text = "GPU for $Name"; ClientSize = '440,130'; StartPosition = 'CenterScreen'
    FormBorderStyle = 'FixedSingle'; MaximizeBox = $false; BackColor = 'White' }
$form.Controls.Add((New-Object Windows.Forms.Label -Property @{
    Text = 'GPU is ON - keep this open'; ForeColor = 'Green'; Location = '20,20'; AutoSize = $true
    Font = (New-Object Drawing.Font('Segoe UI', 18, [Drawing.FontStyle]::Bold)) }))
$form.Controls.Add((New-Object Windows.Forms.Label -Property @{
    Text = "$Name can use this laptop only while this window is open. You can minimize it. Closing it turns the GPU off."
    Location = '22,75'; Size = '400,45'; Font = (New-Object Drawing.Font('Segoe UI', 10)) }))
try { [Windows.Forms.Application]::Run($form) }
finally { schtasks /run /tn gpu-share-off | Out-Null }
'@

# Tasks, so the icon needs no administrator prompt.
$who = New-ScheduledTaskPrincipal -UserId (whoami) -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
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
"Done: the icon 'GPU for $Name' is on the desktop."
