# ReaSync setup (runs elevated, started by the ReaSync launcher).
# Installs to Program Files, adds Start menu + desktop shortcuts and an entry in
# Settings > Apps (with an uninstaller), and points REAPER's ReaSync actions at the install.
param([string]$Config)
$ErrorActionPreference = 'Stop'
$c = Get-Content -Raw -LiteralPath $Config | ConvertFrom-Json
$result = @{ ok = $false; error = ''; dest = '' }
$utf8 = New-Object System.Text.UTF8Encoding($false)   # no BOM (REAPER reads these files)
try {
    $dest = Join-Path $env:ProgramFiles 'ReaSync'
    $result.dest = $dest
    New-Item -ItemType Directory -Force -Path $dest | Out-Null

    # 1. the program files
    foreach ($f in $c.files) {
        $src = Join-Path $c.source $f
        if (Test-Path -LiteralPath $src) {
            $to = Join-Path $dest $f
            if ($f -like '*.exe' -and (Test-Path -LiteralPath $to)) {   # (a running program can be renamed, not overwritten)
                Remove-Item -LiteralPath ($to + '.old') -Force -ErrorAction SilentlyContinue
                Move-Item -LiteralPath $to -Destination ($to + '.old') -Force
            }
            Copy-Item -LiteralPath $src -Destination $to -Force
        }
    }
    [System.IO.File]::WriteAllText((Join-Path $dest 'uninstall.ps1'), [string]$c.uninstall, $utf8)
    $info = @{ version = $c.version; pythonw = $c.pythonw; python = $c.python; res = $c.res; installed = (Get-Date).ToString('s') }
    [System.IO.File]::WriteAllText((Join-Path $dest 'install.json'), ($info | ConvertTo-Json), $utf8)

    # 2. REAPER: small stand-ins in REAPER's Scripts folder run the installed scripts
    if ($c.res -and (Test-Path -LiteralPath $c.res)) {
        $sd = Join-Path $c.res 'Scripts\ReaSync'
        New-Item -ItemType Directory -Force -Path $sd | Out-Null
        foreach ($old in (Get-ChildItem -LiteralPath $sd -File -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $old.FullName -Force -ErrorAction SilentlyContinue   # the old copy
        }
        foreach ($s in @('ReaSync.lua', 'ReaSync - Toggle rehearsal on selected tracks.lua',
                         'ReaSync - Undo my last change.lua', 'ReaSync - Redo my last change.lua')) {
            $stub = "-- ReaSync is installed in Program Files: this runs it from there.`r`n" +
                    "dofile([[" + (Join-Path $dest $s) + "]])`r`n"
            [System.IO.File]::WriteAllText((Join-Path $sd $s), $stub, $utf8)
        }
        # the Actions list (only while REAPER is closed)
        $kb = Join-Path $c.res 'reaper-kb.ini'
        if (-not (Get-Process -Name reaper -ErrorAction SilentlyContinue)) {
            $lines = @()
            if (Test-Path -LiteralPath $kb) { $lines = @(Get-Content -LiteralPath $kb -Encoding UTF8) }
            $add = @()
            $want = @(
                @('RS_ReaSync_main', 'SCR 4 0 RS_ReaSync_main "Custom: ReaSync.lua" "ReaSync\ReaSync.lua"'),
                @('RS_ReaSync_rehearsal', 'SCR 4 0 RS_ReaSync_rehearsal "Custom: ReaSync - Toggle rehearsal on selected tracks.lua" "ReaSync\ReaSync - Toggle rehearsal on selected tracks.lua"'),
                @('RS_ReaSync_undo ', 'SCR 4 0 RS_ReaSync_undo "Custom: ReaSync - Undo my last change.lua" "ReaSync\ReaSync - Undo my last change.lua"'),
                @('RS_ReaSync_redo ', 'SCR 4 0 RS_ReaSync_redo "Custom: ReaSync - Redo my last change.lua" "ReaSync\ReaSync - Redo my last change.lua"'))
            foreach ($w in $want) {
                if (-not ($lines | Where-Object { $_.Contains($w[0]) })) { $add += $w[1] }
            }
            # Ctrl+Z stays REAPER's own (older versions bound it to ReaSync's undo: take that out)
            $before = $lines.Count
            $lines = @($lines | Where-Object { $_ -notmatch '^KEY .*_RS_ReaSync_(undo|redo)' })
            if ($add.Count -gt 0 -or $lines.Count -ne $before) {
                [System.IO.File]::WriteAllLines($kb, [string[]]($lines + $add), $utf8)
            }
            $result.kb = 'ok'
        } else {
            $result.kb = 'reaper running'
        }
    }

    # 3. shortcuts: Start menu (everyone) and desktop
    $ws = New-Object -ComObject WScript.Shell
    function New-Shortcut([string]$Path, [string]$Target, [string]$Arguments, [string]$Description) {
        $s = $ws.CreateShortcut($Path)
        $s.TargetPath = $Target
        $s.Arguments = $Arguments
        $s.WorkingDirectory = $dest
        $s.IconLocation = (Join-Path $dest 'reasync.ico') + ',0'
        $s.Description = $Description
        $s.Save()
    }
    $launcher = '"' + (Join-Path $dest 'reasync_launcher.py') + '"'
    $app, $appArgs = $c.pythonw, $launcher
    $exe = Join-Path $dest 'ReaSync.exe'
    if (Test-Path -LiteralPath $exe) { $app, $appArgs = $exe, '' }   # the launcher window (it finds Python in install.json)
    $sm = Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\ReaSync'
    New-Item -ItemType Directory -Force -Path $sm | Out-Null
    New-Shortcut (Join-Path $sm 'ReaSync.lnk') $app $appArgs 'Live-sync REAPER projects with your friends'
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    New-Shortcut (Join-Path $sm 'Uninstall ReaSync.lnk') $ps ('-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"') 'Remove ReaSync'
    $readme = $ws.CreateShortcut((Join-Path $sm 'ReaSync help.lnk'))
    $readme.TargetPath = Join-Path $dest 'README.md'
    $readme.Save()
    New-Shortcut (Join-Path $env:Public 'Desktop\ReaSync.lnk') $app $appArgs 'Live-sync REAPER projects with your friends'
    # the old desktop shortcut (to ReaSync.bat) would start an old copy
    if ($c.user_desktop) {
        $oldlnk = Join-Path $c.user_desktop 'ReaSync.lnk'
        if (Test-Path -LiteralPath $oldlnk) {
            $t = $ws.CreateShortcut($oldlnk).TargetPath
            if ($t -like '*ReaSync.bat') { Remove-Item -LiteralPath $oldlnk -Force -ErrorAction SilentlyContinue }
        }
    }

    # 4. Settings > Apps (Add or remove programs)
    $key = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ReaSync'
    New-Item -Path $key -Force | Out-Null
    $kb_size = [int](((Get-ChildItem -LiteralPath $dest -Recurse -File | Measure-Object -Property Length -Sum).Sum) / 1024)
    New-ItemProperty -Path $key -Name DisplayName -Value 'ReaSync' -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name DisplayVersion -Value ([string]$c.version) -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name Publisher -Value 'ReaSync' -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name DisplayIcon -Value (Join-Path $dest 'reasync.ico') -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name InstallLocation -Value $dest -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name UninstallString -Value ('"' + $ps + '" -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"') -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name NoModify -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -Path $key -Name NoRepair -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -Path $key -Name EstimatedSize -Value $kb_size -PropertyType DWord -Force | Out-Null

    $result.ok = $true
} catch {
    $result.error = $_.Exception.Message
}
[System.IO.File]::WriteAllText([string]$c.result, ($result | ConvertTo-Json), $utf8)
if ($result.ok) { exit 0 } else { exit 1 }
