Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-LabRoot([Guid]$LabId, [switch]$Retired) {
    if ($LabId -eq [Guid]::Empty) { throw 'Use a unique, nonempty lab GUID.' }
    $base = Get-Item -LiteralPath ([Environment]::GetFolderPath('CommonApplicationData'))
    if ($base.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'ProgramData is a reparse point.' }
    $prefix = if ($Retired) { 'MODEL-ROUTER-RETIRED-' } else { 'MODEL-ROUTER-ISO-' }
    Join-Path $base.FullName ($prefix + $LabId.ToString('N'))
}

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'An elevated administrator is required for this operation.'
    }
}

function Get-LabRoles([string]$Owner, [string]$Controller, [string]$Executor, [string]$Model) {
    $roles = [ordered]@{ Owner=$Owner; Controller=$Controller; Executor=$Executor; Model=$Model }
    foreach ($name in @($roles.Keys)) {
        $sid = New-Object Security.Principal.SecurityIdentifier($roles[$name])
        if ($sid.Value -notmatch '^S-1-5-21-(\d+-){3}[1-9]\d*$' -or
            $sid.Value -match '-(500|501|502)$') { throw "Invalid dedicated account SID for $name." }
        $null = $sid.Translate([Security.Principal.NTAccount])
        $roles[$name] = $sid.Value
    }
    if (@($roles.Values | Select-Object -Unique).Count -ne 4) { throw 'Use four distinct SIDs.' }
    return $roles
}

function Get-LabLayout {
    [ordered]@{
        'runtime' = @{ Owner='ReadAndExecute'; Controller='ReadAndExecute'; Executor='ReadAndExecute' }
        'model-runtime' = @{ Model='ReadAndExecute' }
        'config' = @{ Owner='ReadAndExecute'; Controller='ReadAndExecute'; Executor='ReadAndExecute' }
        'finance' = @{ Controller='Modify' }
        'model-data' = @{ Model='Modify' }
        'launch-owner' = @{ Owner='ReadAndExecute' }
        'launch-controller' = @{ Controller='ReadAndExecute' }
        'launch-executor' = @{ Executor='ReadAndExecute' }
        'launch-model' = @{ Model='ReadAndExecute' }
        'vault' = @{ Executor='Modify' }
        'memory-private' = @{ Controller='Modify' }
        'memory-published' = @{ Controller='Modify'; Model='ReadAndExecute' }
    }
}

function New-LabAcl($Roles, $Permissions, [switch]$Root) {
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $administrators = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $acl.SetOwner($administrators)
    $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    $propagation = [Security.AccessControl.PropagationFlags]::None
    $allow = [Security.AccessControl.AccessControlType]::Allow
    foreach ($value in @('S-1-5-18', 'S-1-5-32-544')) {
        $sid = New-Object Security.Principal.SecurityIdentifier($value)
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $sid, 'FullControl', $inherit, $propagation, $allow)))
    }
    foreach ($name in ($Permissions.Keys | Sort-Object)) {
        $sid = New-Object Security.Principal.SecurityIdentifier($Roles[$name])
        $flags = if ($Root) { [Security.AccessControl.InheritanceFlags]::None } else { $inherit }
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $sid, $Permissions[$name], $flags, $propagation, $allow)))
    }
    return $acl
}

function Assert-LabDirectory([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected a regular lab directory: $Path"
    }
}

function Assert-LabMarker([string]$Root, [Guid]$LabId) {
    Assert-LabDirectory $Root
    $marker = Get-Item -LiteralPath (Join-Path $Root 'lab-id') -Force
    if ($marker.PSIsContainer -or ($marker.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $marker.Length -ne 32 -or [IO.File]::ReadAllText($marker.FullName) -cne $LabId.ToString('N')) {
        throw 'Missing or invalid lab ownership marker.'
    }
}

function Get-LabAclSignature($Acl) {
    $sidType = [Security.Principal.SecurityIdentifier]
    $rules = @($Acl.GetAccessRules($true, $true, $sidType) | ForEach-Object {
        '{0}:{1}:{2}:{3}:{4}:{5}' -f $_.IdentityReference.Value, [int]$_.FileSystemRights,
            [int]$_.InheritanceFlags, [int]$_.PropagationFlags, [int]$_.AccessControlType, $_.IsInherited
    } | Sort-Object)
    return ('{0}:{1}:{2}' -f $Acl.GetOwner($sidType).Value, $Acl.AreAccessRulesProtected, ($rules -join ';'))
}
