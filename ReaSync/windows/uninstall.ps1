# ReaSync uninstaller (Settings > Apps, or Start menu > ReaSync > Uninstall ReaSync).
# Your projects and session folders (your audio) are never touched.
$ErrorActionPreference = 'SilentlyContinue'
$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process -FilePath powershell.exe -Verb RunAs -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"')
    exit
}
Add-Type -AssemblyName System.Windows.Forms
$ok = [System.Windows.Forms.MessageBox]::Show("Remove ReaSync from this computer?`n`nYour projects and session folders (your audio) are kept.",
                                              'Uninstall ReaSync', 'YesNo', 'Question')
if ($ok -ne 'Yes') { exit }
$dest = Split-Path -Parent $PSCommandPath
$info = $null
try { $info = Get-Content -Raw -LiteralPath (Join-Path $dest 'install.json') | ConvertFrom-Json } catch {}

# stop the launcher / bridge
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -like '*reasync_*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-Process -Name ReaSync -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -like (Join-Path $dest '*') } | Stop-Process -Force

# shortcuts and the Settings > Apps entry
Remove-Item -LiteralPath (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\ReaSync') -Recurse -Force
Remove-Item -LiteralPath (Join-Path $env:Public 'Desktop\ReaSync.lnk') -Force
Remove-Item -LiteralPath 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ReaSync' -Recurse -Force

# REAPER: the stand-in scripts (the actions stay in the list but do nothing harmful)
if ($info -and $info.res) {
    Remove-Item -LiteralPath (Join-Path $info.res 'Scripts\ReaSync') -Recurse -Force
    $wipe = [System.Windows.Forms.MessageBox]::Show("Also delete your ReaSync settings, logs and project list?`n`n(Session folders with your audio are kept either way.)",
                                                    'Uninstall ReaSync', 'YesNo', 'Question')
    if ($wipe -eq 'Yes') { Remove-Item -LiteralPath (Join-Path $info.res 'ReaSync') -Recurse -Force }
}

# the program folder (after this script has finished)
Start-Process -FilePath cmd.exe -WindowStyle Hidden -ArgumentList ('/c timeout /t 2 /nobreak >nul & rmdir /s /q "' + $dest + '"')
[System.Windows.Forms.MessageBox]::Show('ReaSync has been removed.', 'Uninstall ReaSync', 'OK', 'Information') | Out-Null
