# Only the two Windows desktop ad services. MuMuNxSVC runs the VM.
param([Parameter(Mandatory)][ValidateSet('block', 'restore')][string]$Action)

$ErrorActionPreference = 'Stop'
# Only use built-in Windows modules in the elevated process.
$env:PSModulePath = "$PSHOME\Modules"
$services = @('MuMuNxService', 'MuMuPlayerService')
$root = [Microsoft.Win32.Registry]::LocalMachine
$ifeo = 'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options'
$stub = [IO.Path]::Combine([Environment]::SystemDirectory, 'systray.exe')
$owner = 'MAA-PRTS.MuMuAds'

function Test-Managed($key) {
    $mark = $key.GetValue($owner)
    return $mark -is [int] -and $mark -in 1, 2
}

function Test-Blocked($key) {
    return $key.GetValue('Debugger') -eq $stub -and $key.GetValueKind('Debugger') -eq 'String'
}

# Keep the ownership marker until deletion is verified, so a failed cleanup can be retried.
function Remove-StartRules($keys) {
    $removed = @()
    try {
        foreach ($key in $keys) {
            if ((Test-Managed $key) -and (Test-Blocked $key)) {
                $key.DeleteValue('Debugger')
                if (Test-Blocked $key) { throw 'Debugger still present' }
                $removed += $key
            }
        }
    } catch {
        # If the second removal fails, put back only what this call deleted.
        foreach ($key in $removed) {
            if ((Test-Managed $key) -and $null -eq $key.GetValue('Debugger')) {
                $key.SetValue('Debugger', $stub)
            }
        }
        throw
    }
    foreach ($key in $keys) {
        if (Test-Managed $key) {
            $key.DeleteValue($owner)
            if (Test-Managed $key) { throw 'Marker still present' }
        }
    }
}

function Add-StartRules($keys) {
    $added = @()
    try {
        foreach ($key in $keys) {
            # Recheck after UAC. Never replace a pre-existing debugger, even an empty value.
            if (Test-Blocked $key) { continue }
            if ($null -ne $key.GetValue('Debugger') -or $null -ne $key.GetValue($owner)) {
                throw 'Conflicting rule'
            }
            $key.SetValue($owner, 1)
            if (!(Test-Managed $key)) { throw 'Missing marker' }
            if ($null -ne $key.GetValue('Debugger')) {
                # A different tool changed it between the two writes. It is not ours to undo.
                $key.DeleteValue($owner)
                throw 'Debugger changed'
            }
            $added += $key
            $key.SetValue('Debugger', $stub)
        }
        foreach ($key in $keys) {
            if (!(Test-Blocked $key)) { throw 'Missing start rule' }
        }
    } catch {
        foreach ($key in $added) {
            try { Remove-StartRules @($key) } catch { }
        }
        throw
    }
    return $added
}

# Paths are data only. Never execute the uninstall string or accept a path from the UI.
function Find-ServiceFiles {
    $dirs = @()
    foreach ($p in Get-Process -Name ($services + 'MuMuNxMain' + 'MuMuPlayer') -ErrorAction SilentlyContinue) {
        if ($p.Path) { $dirs += [IO.Path]::GetDirectoryName($p.Path) }
    }
    $uninstall = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'
    foreach ($app in 'MuMuPlayer-15.0','MuMuPlayer-12.0','MuMuPlayer','MuMuPlayerGlobal-15.0','MuMuPlayerGlobal-12.0','YXArkNights-12.0') {
        $key = $root.OpenSubKey("$uninstall\$app")
        if (!$key) { continue }
        try {
            $dir = $key.GetValue('InstallLocation')
            if (!$dir -and $key.GetValue('UninstallString') -match '^"?([A-Z]:\\[^"]+?)\\uninstall\.exe(?:"|\s|$)') {
                $dir = $Matches[1]
            }
            if ($dir) { $dirs += "$dir\nx_main", "$dir\shell" }
        } finally { $key.Dispose() }
    }
    foreach ($dir in $dirs) {
        if ($dir -notmatch '^[A-Z]:\\' -or $dir.Contains('%')) { continue }
        foreach ($name in $services) {
            $file = [IO.Path]::Combine($dir, "$name.exe")
            if ([IO.File]::Exists($file)) { [IO.Path]::GetFullPath($file) }
        }
    }
}

function Get-OwnFirewallRules {
    $pattern = '^' + [regex]::Escape($owner) + '\.[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$'
    Get-NetFirewallRule -PolicyStore PersistentStore -Name "$owner.*" |
        Where-Object { $_.Group -eq $owner -and $_.Name -match $pattern }
}

function Add-FirewallRules($keys) {
    $paths = @(Find-ServiceFiles | Sort-Object -Unique)
    if (!$paths.Count) { return $false }
    # Do not require a running firewall for restore if it was unavailable from the start.
    $null = Get-OwnFirewallRules
    # Mark before adding. Restore must still work if one of the IFEO keys is removed.
    foreach ($key in $keys) {
        $key.SetValue($owner, 2)
        if ($key.GetValue($owner) -ne 2) { return $false }
    }
    $ok = $true
    foreach ($path in $paths) {
        try {
            New-NetFirewallRule -Name "$owner.$([guid]::NewGuid())" -Group $owner `
                -DisplayName 'MAA-PRTS - MuMu desktop ads' -Program $path -Direction Outbound -Action Block | Out-Null
        } catch { $ok = $false }
    }
    $count = @(Get-OwnFirewallRules).Count
    if (!$count) {
        foreach ($key in $keys) { $key.SetValue($owner, 1) }
    }
    return $ok -and $count -ge $paths.Count
}

function Stop-AdServices {
    Get-Process -Name $services -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 10; $i++) {
        if (!(Get-Process -Name $services -ErrorAction SilentlyContinue)) { return $true }
        Start-Sleep -Milliseconds 300
    }
    return $false
}

function Invoke-AdRules($Action, $keys) {
    if ($Action -eq 'restore') {
        if ($keys | Where-Object { (Test-Managed $_) -and $_.GetValue($owner) -eq 2 }) {
            try {
                foreach ($rule in @(Get-OwnFirewallRules)) {
                    Remove-NetFirewallRule -InputObject $rule
                }
                if (Get-OwnFirewallRules) { return 21 }
            } catch { return 21 }
        }
        Remove-StartRules $keys
        return 0
    }
    $added = @(Add-StartRules $keys)
    if (!$added.Count) { return 23 }
    try { $firewall = Add-FirewallRules $added } catch { $firewall = $false }
    if (Stop-AdServices) {
        if ($firewall) { return 0 }
        return 10
    }
    if ($firewall) { return 11 }
    return 12
}

# Serialise across multiple MAA-PRTS windows, including the time after a window is closed.
$mutex = [Threading.Mutex]::new($false, "Global\$owner")
if (!$mutex.WaitOne(0)) { exit 20 }
$keys = @()
try {
    if ($Action -eq 'block' -and ![IO.File]::Exists($stub)) { exit 22 }
    foreach ($name in $services) {
        $path = "$ifeo\$name.exe"
        if ($Action -eq 'block') {
            $keys += $root.CreateSubKey($path)
        } else {
            $key = $root.OpenSubKey($path, $true)
            if ($key) { $keys += $key }
        }
    }
    exit (Invoke-AdRules $Action $keys)
} finally {
    foreach ($key in $keys) { $key.Dispose() }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
