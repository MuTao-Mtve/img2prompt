# Harden the workspace ACL: keep only the current user, SYSTEM and Administrators.
# Preview mode is the default; pass -Apply to actually modify ACLs.
#
# Usage (normal PowerShell, no admin required):
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\harden_acl.ps1 -Path D:\img2prompt
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\harden_acl.ps1 -Path D:\img2prompt -Apply
#
# The script uses .NET ACL APIs to set explicit FullControl ACEs on every
# directory and file, disables inheritance and drops other principals. It also
# tries to save the old ACL with icacls /save first (for reference only).

param(
    [Parameter(Mandatory = $true)]
    [string]$Path,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'

$full = (Resolve-Path -LiteralPath $Path).Path.TrimEnd('\')
if ($full -match '^[A-Za-z]:$') {
    throw "Refusing to modify a drive root: $full"
}
if (-not (Test-Path -LiteralPath $full -PathType Container)) {
    throw "Not a directory: $full"
}

Write-Host "Workspace: $full"
Write-Host "Keeping: $($env:USERNAME) (full control), SYSTEM, Administrators."
Write-Host ''

if (-not $Apply) {
    Write-Host 'Preview only (nothing changed). Re-run with -Apply to set the ACLs.'
    exit 0
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = Join-Path $env:TEMP ("img2prompt-acl-backup-$stamp.txt")
& icacls $full /save $backup /T /C /Q | Out-Null
if (Test-Path -LiteralPath $backup) {
    Write-Host "Old ACL reference backup: $backup"
} else {
    Write-Host 'Warning: icacls /save did not produce a backup; continuing.'
}

$code = @'
using System;
using System.IO;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Collections.Generic;

public static class AclFix
{
    private static FileSystemAccessRule Rule(IdentityReference id, bool container)
    {
        InheritanceFlags flags = container
            ? (InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit)
            : InheritanceFlags.None;
        return new FileSystemAccessRule(id, FileSystemRights.FullControl, flags,
            PropagationFlags.None, AccessControlType.Allow);
    }

    private static void SetDir(string path, IdentityReference user, IdentityReference system, IdentityReference admins)
    {
        var security = new DirectorySecurity();
        security.SetAccessRuleProtection(true, false);
        security.AddAccessRule(Rule(user, true));
        security.AddAccessRule(Rule(system, true));
        security.AddAccessRule(Rule(admins, true));
        Directory.SetAccessControl(path, security);
    }

    private static void SetFile(string path, IdentityReference user, IdentityReference system, IdentityReference admins)
    {
        var security = new FileSecurity();
        security.SetAccessRuleProtection(true, false);
        security.AddAccessRule(Rule(user, false));
        security.AddAccessRule(Rule(system, false));
        security.AddAccessRule(Rule(admins, false));
        File.SetAccessControl(path, security);
    }

    public static string Fix(string root)
    {
        var user = WindowsIdentity.GetCurrent().User;
        var system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
        var admins = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
        int files = 0, dirs = 0, errors = 0;
        var stack = new Stack<string>();
        stack.Push(root);
        while (stack.Count > 0)
        {
            string dir = stack.Pop();
            try { SetDir(dir, user, system, admins); dirs++; }
            catch { errors++; continue; }
            try
            {
                foreach (string sub in Directory.EnumerateDirectories(dir))
                {
                    try
                    {
                        FileAttributes attrs = File.GetAttributes(sub);
                        if ((attrs & FileAttributes.ReparsePoint) != 0) continue;
                        stack.Push(sub);
                    }
                    catch { errors++; }
                }
                foreach (string file in Directory.EnumerateFiles(dir))
                {
                    try { SetFile(file, user, system, admins); files++; }
                    catch { errors++; }
                }
            }
            catch { errors++; }
        }
        return string.Format("dirs={0} files={1} errors={2}", dirs, files, errors);
    }
}
'@

Add-Type -TypeDefinition $code -Language CSharp
$result = [AclFix]::Fix($full)
Write-Host "ACL applied: $result"
