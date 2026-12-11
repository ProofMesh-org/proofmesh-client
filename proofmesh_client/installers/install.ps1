#requires -Version 5.1
param(
    [string]$Clients = 'auto',
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$Uninstall,
    [string]$Role,
    [ValidateSet("docker", "direct")] [string]$VerifierMode
)
$ErrorActionPreference = 'Stop'
$origin = '__ORIGIN__'
if ($env:OS -ne 'Windows_NT') { throw 'Use install.sh on macOS, Linux or WSL.' }
$python = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
$pyArgs = @('-3')
if (-not $python) {
    $python = Get-Command python.exe -CommandType Application
    $pyArgs = @()
}
& $python.Source @pyArgs -c 'import sys; sys.exit(sys.version_info < (3,11))'
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ required.' }
$archive = Join-Path ([IO.Path]::GetTempPath()) ("proofmesh-" + [guid]::NewGuid().ToString('N') + ".pyz")
$setupArgs = @('--clients', $Clients)
if ($Yes) { $setupArgs += '--yes' }
if ($DryRun) { $setupArgs += '--dry-run' }
if ($Uninstall) { $setupArgs += '--uninstall' }
if ($VerifierMode) { $setupArgs += @('--verifier-mode', $VerifierMode) }
if ($Role) { $setupArgs += @('--role', $Role) }
try {
    Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 120 -Uri "$origin/client.pyz" -OutFile $archive
    $digest = (Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 120 -Uri "$origin/client.pyz.sha256").Content.Trim()
    $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $digest.ToLowerInvariant()) { throw "client.pyz checksum mismatch; aborting install." }
    & $python.Source @pyArgs -X utf8 -I $archive install $origin @setupArgs
    if ($LASTEXITCODE -ne 0) { throw "ProofMesh setup exited with code $LASTEXITCODE." }
} finally {
    if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive }
}


