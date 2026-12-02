param([ValidateSet('US','SG','JP','HK')][string]$SampleRegion = 'US', [switch]$All, [switch]$Diagnostics)
$ErrorActionPreference = 'Stop'
# Memory extraction and direct sync both need an administrator context; fail
# with guidance instead of auto-elevating (no elevation logic in repo code).
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run from an administrator terminal; this launcher never auto-elevates.'
}
$taskCore = @(Get-CimInstance Win32_Process -Filter "Name='AtlasCore_amd64.exe'" | Where-Object {
    $_.ExecutablePath -eq 'C:\Program Files (x86)\wmsxwd\AtlasCore_amd64.exe'
})
if ($taskCore.Count -ne 1) { throw 'Expected exactly one running source1 AtlasCore. Keep source1 App open.' }
$python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe'
if ($Diagnostics) {
    # Legacy explicit single-sample diagnostics; writes only to the extraction dir.
    & $python "$PSScriptRoot\extract_source1_readonly.py" --pid $taskCore[0].ProcessId --sample-region $SampleRegion
} else {
    # Default and -All: direct source1 Feishu sync from all in-memory nodes;
    # no snapshot, measurement or report files are written locally.
    & $python "$PSScriptRoot\source1_independent.py" --pid $taskCore[0].ProcessId
}
exit $LASTEXITCODE
