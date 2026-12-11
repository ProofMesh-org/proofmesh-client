#requires -Version 5.1
param([Parameter(Mandatory)][string]$TeamUrl, [switch]$Status)
$ErrorActionPreference = 'Stop'
docker compose version | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Docker Compose v2 is required.' }
docker info | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Start Docker Desktop in Linux containers mode, then retry.' }
$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($arch -notin @('ARM64','AMD64')) { throw "Unsupported architecture: $arch" }
$file = Join-Path ([IO.Path]::GetTempPath()) ("proofmesh-verifier-" + [guid]::NewGuid() + ".exe")
try {
    $asset = "verifier-windows-" + $arch.ToLowerInvariant() + ".exe"
    Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/ProofMesh-org/proofmesh-client/releases/download/__TAG__/$asset" -OutFile $file
    $arguments = @($TeamUrl)
    if ($Status) { $arguments += "--status" }
    & $file @arguments
    if ($LASTEXITCODE -ne 0) { throw "Verifier setup exited with code $LASTEXITCODE." }
} finally {
    if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
}
