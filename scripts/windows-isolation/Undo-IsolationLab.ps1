[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][Guid]$LabId,
    [switch]$WorkersStopped,
    [switch]$Apply
)
. (Join-Path $PSScriptRoot 'Isolation.Common.ps1')
$root = Get-LabRoot $LabId
$retired = Get-LabRoot $LabId -Retired
Write-Output "Plan: retire $root by renaming it to $retired. No recursive deletion or ACL reset."
if (-not $Apply) { return }
Assert-Administrator
if (-not $WorkersStopped) { throw 'Stop all lab workers and explicitly confirm before retirement.' }
Assert-LabMarker $root $LabId
if (Test-Path -LiteralPath $retired) { throw 'Retired path already exists.' }
if ($PSCmdlet.ShouldProcess($root, 'Retire lab, preserving ACLs and all contents')) {
    [IO.Directory]::Move($root, $retired)
}
