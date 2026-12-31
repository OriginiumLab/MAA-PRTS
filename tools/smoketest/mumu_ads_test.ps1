# Load only the functions. The real entry point (HKLM, mutex) must never run in a test.
$ErrorActionPreference = 'Stop'
$source = [IO.Path]::GetFullPath('backend/core/mumu_ads.ps1')
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($source, [ref]$null, [ref]$errors)
if ($errors) { throw ($errors -join [Environment]::NewLine) }
foreach ($stmt in $ast.EndBlock.Statements) {
    if ($stmt -is [Management.Automation.Language.FunctionDefinitionAst]) {
        . ([scriptblock]::Create($stmt.Extent.Text))
    }
}
$stub = 'C:\Windows\System32\systray.exe'
$owner = 'MAA-PRTS.MuMuAds'

class FakeKey {
    [hashtable] $values = @{}
    [string] $ignoreWrite
    [string] $otherDebugger
    [bool] $ignoreDelete
    [object] GetValue([string]$name) { return $this.values[$name] }
    [string] GetValueKind([string]$name) { return 'String' }
    [void] SetValue([string]$name, [object]$value) {
        if ($name -ne $this.ignoreWrite) { $this.values[$name] = $value }
        if ($this.otherDebugger) { $this.values.Debugger = $this.otherDebugger }
    }
    [void] DeleteValue([string]$name) {
        if (!$this.ignoreDelete) { $this.values.Remove($name) }
    }
}

function Assert-True($ok, $reason) { if (!$ok) { throw $reason } }
function Find-ServiceFiles { 'D:\MuMu & Games\MuMuNxService.exe'; 'D:\old\MuMuPlayerService.exe' }
function Stop-AdServices { $script:stops++; return !$restart }
function Get-NetFirewallRule($PolicyStore, $Name) {
    if ($offline) { throw 'unavailable' }
    $script:rules.Values | Where-Object { $_.Name -like $Name }
}
function New-NetFirewallRule($Name, $Group, $DisplayName, $Program, $Direction, $Action) {
    if ($Direction -ne 'Outbound' -or $Action -ne 'Block') { throw 'unsafe firewall rule' }
    if ($failFirst -and $Program -like '*MuMuNxService.exe') { throw 'denied' }
    $script:rules[$Name] = @{ Name = $Name; Group = $Group; Program = $Program }
}
function Remove-NetFirewallRule($InputObject) {
    if (!$locked) { $script:rules.Remove($InputObject.Name) }
}

$keys = @([FakeKey]::new(), [FakeKey]::new())
$first, $second = $keys
$first.values['Keep'] = 'test'
$stops = 0
$rules = @{ foreign = @{ Name = "$owner.foreign.$([guid]::NewGuid())"; Group = $owner } }
Assert-True (!(Get-OwnFirewallRules)) 'similar rule name'
$rules.foreign.Name = "$owner.$([guid]::NewGuid())"
$rules.foreign.Group = 'other'
Assert-True (!(Get-OwnFirewallRules)) 'foreign group'
foreach ($value in $owner, 'Debugger') {
    $second.ignoreWrite = $value
    $failed = $false
    try { $null = Invoke-AdRules block $keys } catch { $failed = $true }
    Assert-True ($failed -and $first.values.Count -eq 1 -and !$second.values.Count) 'incomplete rollback'
    Assert-True (!$stops -and $rules.Count -eq 1) 'side effect after failed verification'
}
$second.ignoreWrite = ''
$second.values.Debugger = 'other'
$failed = $false
try { $null = Invoke-AdRules block $keys } catch { $failed = $true }
Assert-True ($failed -and $second.values.Debugger -eq 'other' -and $first.values.Count -eq 1) 'foreign debugger'
$second.values.Clear()

$second.otherDebugger = $stub
$failed = $false
try { $null = Invoke-AdRules block $keys } catch { $failed = $true }
Assert-True ($failed -and (Test-Blocked $second) -and !(Test-Managed $second)) 'lost concurrent rule'
$second.otherDebugger = ''
$second.values.Clear()

Assert-True ((Invoke-AdRules block $keys) -eq 0) 'block failed'
Assert-True ($rules.Count -eq 3 -and $stops -eq 1) 'wrong firewall count or service not stopped'
$locked = $true
Assert-True ((Invoke-AdRules restore $keys) -eq 21 -and (Test-Blocked $first)) 'false restore success'
$locked = $false
$second.ignoreDelete = $true
$failed = $false
try { $null = Invoke-AdRules restore $keys } catch { $failed = $true }
Assert-True ($failed -and (Test-Blocked $first) -and (Test-Blocked $second)) 'partial restore'
$second.ignoreDelete = $false
$second.values.Debugger = 'changed'
Assert-True ((Invoke-AdRules restore $keys) -eq 0) 'restore retry failed'
Assert-True ($first.values.Keep -eq 'test' -and $second.values.Debugger -eq 'changed') 'lost other settings'
Assert-True ($rules.Count -eq 1 -and $rules.foreign -and !(Test-Managed $second)) 'bad cleanup'

$second.values.Debugger = $stub
$offline = $true
$restart = $true
Assert-True ((Invoke-AdRules block $keys) -eq 12 -and $first.values[$owner] -eq 1) 'firewall fallback'
Assert-True ((Invoke-AdRules restore $keys) -eq 0 -and (Test-Blocked $second)) 'foreign block removed'
$offline = $false
$restart = $false
$failFirst = $true
Assert-True ((Invoke-AdRules block $keys) -eq 10 -and $rules.Count -eq 2) 'later path skipped'
Assert-True ((Invoke-AdRules restore $keys) -eq 0 -and $rules.Count -eq 1) 'partial firewall cleanup'
