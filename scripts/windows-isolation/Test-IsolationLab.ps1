[CmdletBinding()]
param(
    [Parameter(Mandatory)][Guid]$LabId,
    [Parameter(Mandatory)][string]$OwnerSid,
    [Parameter(Mandatory)][string]$ControllerSid,
    [Parameter(Mandatory)][string]$ExecutorSid,
    [Parameter(Mandatory)][string]$ModelSid
)
. (Join-Path $PSScriptRoot 'Isolation.Common.ps1')
Assert-Administrator
$root = Get-LabRoot $LabId
$roles = Get-LabRoles $OwnerSid $ControllerSid $ExecutorSid $ModelSid
$layout = Get-LabLayout
Write-Output "Plan: read the ownership marker and compare directory ACLs under $root."
Assert-LabMarker $root $LabId
$traverse = @{ Owner='ReadAndExecute'; Controller='ReadAndExecute'; Executor='ReadAndExecute'; Model='ReadAndExecute' }
$expected = @{
    $root = (Get-LabAclSignature (New-LabAcl $roles $traverse -Root))
}
foreach ($name in $layout.Keys) {
    $expected[(Join-Path $root $name)] = Get-LabAclSignature (New-LabAcl $roles $layout[$name])
}
foreach ($path in $expected.Keys) {
    Assert-LabDirectory $path
    if ((Get-LabAclSignature (Get-Acl -LiteralPath $path)) -cne $expected[$path]) {
        throw "Lab directory ACL differs from plan: $path"
    }
}
Write-Output 'Directory ACLs match. Effective rights and separate-SID IPC require the documented runtime checks.'
