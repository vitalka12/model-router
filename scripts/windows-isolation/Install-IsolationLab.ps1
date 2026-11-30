[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][Guid]$LabId,
    [Parameter(Mandatory)][string]$OwnerSid,
    [Parameter(Mandatory)][string]$ControllerSid,
    [Parameter(Mandatory)][string]$ExecutorSid,
    [Parameter(Mandatory)][string]$ModelSid,
    [switch]$Apply
)
. (Join-Path $PSScriptRoot 'Isolation.Common.ps1')
$root = Get-LabRoot $LabId
$roles = Get-LabRoles $OwnerSid $ControllerSid $ExecutorSid $ModelSid
$layout = Get-LabLayout
if ((Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath (Get-LabRoot $LabId -Retired))) {
    throw 'Lab or retired destination already exists. No changes made.'
}
Write-Output "Plan: create only $root and $($layout.Count) empty directories with explicit ACLs."
$roles.GetEnumerator() | Format-Table -AutoSize | Out-Host
$layout.GetEnumerator() | Format-Table -AutoSize | Out-Host
if (-not $Apply) { return }
Assert-Administrator
if (-not $PSCmdlet.ShouldProcess($root, 'Create empty isolation lab')) { return }
# Create the empty root atomically with protected security, failing on collisions.
$traverse = @{ Owner='ReadAndExecute'; Controller='ReadAndExecute'; Executor='ReadAndExecute'; Model='ReadAndExecute' }
$rootAcl = New-LabAcl $roles $traverse -Root
Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class ModelRouterLabDirectory {
    [StructLayout(LayoutKind.Sequential)]
    struct Attributes {
        public int Length;
        public IntPtr SecurityDescriptor;
        public int InheritHandle;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateDirectory(string path, ref Attributes attributes);
    public static void Create(string path, byte[] descriptor) {
        var pinned = GCHandle.Alloc(descriptor, GCHandleType.Pinned);
        try {
            var attrs = new Attributes();
            attrs.Length = Marshal.SizeOf(typeof(Attributes));
            attrs.SecurityDescriptor = pinned.AddrOfPinnedObject();
            if (!CreateDirectory(path, ref attrs)) throw new Win32Exception(Marshal.GetLastWin32Error());
        } finally { pinned.Free(); }
    }
}
"@
[ModelRouterLabDirectory]::Create($root, $rootAcl.GetSecurityDescriptorBinaryForm())
[IO.File]::WriteAllText((Join-Path $root 'lab-id'), $LabId.ToString('N'))
foreach ($name in $layout.Keys) {
    $null = [IO.Directory]::CreateDirectory((Join-Path $root $name), (New-LabAcl $roles $layout[$name]))
}
