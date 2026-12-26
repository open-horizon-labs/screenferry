# Run from a non-elevated PowerShell on the signed-in Windows desktop.
param([string]$Package, [switch]$AtSignIn)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
    -not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) {
    throw 'Install from a normal, non-elevated desktop terminal, not an SSH session.'
}

$directory = Join-Path $env:LOCALAPPDATA 'Screenferry\Accessibility'
$project = Join-Path $PSScriptRoot 'Screenferry.Accessibility.csproj'
if ($Package) {
    foreach ($file in 'screenferry-accessibility.exe', 'screenferry-accessibility-broker.exe') {
        if (!(Test-Path -LiteralPath (Join-Path $Package $file) -PathType Leaf)) {
            throw "Missing $file. Use a current Screenferry Windows publish directory."
        }
    }
    New-Item -Path $directory -ItemType Directory -Force | Out-Null
    Get-ChildItem -LiteralPath $Package | Copy-Item -Destination $directory -Recurse -Force
} else {
    & dotnet publish $project -c Release --no-self-contained -o $directory
    if ($LASTEXITCODE -ne 0) { throw 'Publish failed. Install the .NET 10 SDK and stop any running broker before updating.' }
}

$key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
try {
    $path = $key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    if (($path -split ';') -notcontains $directory) {
        $newPath = ($directory + ';' + $path).TrimEnd(';')
        $key.SetValue('Path', $newPath, [Microsoft.Win32.RegistryValueKind]::ExpandString)
    }
} finally { $key.Dispose() }
if (($env:Path -split ';') -notcontains $directory) { $env:Path = "$directory;$env:Path" }

$exe = Join-Path $directory 'screenferry-accessibility-broker.exe'
$taskName = "Screenferry Accessibility $($identity.User.Value)"
$shortcutPath = Join-Path ([Environment]::GetFolderPath('Startup')) 'Screenferry Accessibility.lnk'
# Preserve a previous opt-in when upgrading.
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction SilentlyContinue
if (!$AtSignIn -and $existing -and !$existing.Settings.Enabled) {
    Write-Host 'Updated the broker. Automatic startup remains disabled.'
    return
}
if ($AtSignIn -or $existing -or (Test-Path -LiteralPath $shortcutPath)) {
    $task = & "$PSScriptRoot\register-broker.ps1"
    Start-ScheduledTask -InputObject $task
    Start-Sleep -Milliseconds 1200
    if ((Get-ScheduledTask -TaskPath '\' -TaskName $taskName).State -ne 'Running') {
        throw 'Desktop broker did not start. Unlock the desktop and check Task Scheduler.'
    }
    Write-Host "Desktop broker started. To stop: Disable-ScheduledTask -TaskName '$taskName' | Stop-ScheduledTask"
} else {
    $broker = Start-Process -FilePath $exe -ArgumentList '--broker' -PassThru
    if ($broker.WaitForExit(1200)) { throw 'Desktop broker exited. Unlock the desktop and check for a running instance.' }
    Write-Host "Desktop broker started. To stop: Stop-Process -Id $($broker.Id)"
    Write-Host "To start it again in an unlocked desktop terminal: & '$exe' --broker"
}
Write-Host 'Use a fresh SSH connection.'
