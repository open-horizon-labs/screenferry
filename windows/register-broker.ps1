# Register only for the current account. Task Scheduler launches the broker
# directly, so it tracks the actual process and sees its exit status.
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$directory = Join-Path $env:LOCALAPPDATA 'Screenferry\Accessibility'
$exe = Join-Path $directory 'screenferry-accessibility-broker.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Install the broker first.' }

$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'Screenferry Accessibility.lnk'
$legacy = $null
if (Test-Path -LiteralPath $shortcut) {
    $legacy = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    if ($legacy.TargetPath -ne (Join-Path $directory 'screenferry-accessibility.exe') -or
        $legacy.Arguments -ne '--broker') {
        throw 'Unexpected Screenferry Startup shortcut. Check its target before upgrading.'
    }
}

$action = New-ScheduledTaskAction -Execute $exe -Argument '--broker' -WorkingDirectory $directory
$logon = New-ScheduledTaskTrigger -AtLogOn -User $sid
# RestartOnFailure alone can leave a nonzero process exit in the Ready state.
# IgnoreNew makes this trigger a no-op while the same task is running.
$minute = New-TimeSpan -Minutes 1
$recovery = New-ScheduledTaskTrigger -Once -At (Get-Date).Add($minute) -RepetitionInterval $minute
$principal = New-ScheduledTaskPrincipal -UserId $sid -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval $minute `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskPath '\' -TaskName "Screenferry Accessibility $sid" -Action $action `
    -Trigger $logon,$recovery -Principal $principal -Settings $settings -Force
if ($legacy) {
    Move-Item -LiteralPath $shortcut -Destination $directory
}
