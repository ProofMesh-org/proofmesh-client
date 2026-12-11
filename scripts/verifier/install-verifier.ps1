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
$checksumFile = "$file.sha256"
try {
    $asset = "verifier-windows-" + $arch.ToLowerInvariant() + ".exe"
    $base = 'https://github.com/ProofMesh-org/proofmesh-client/releases/download/__TAG__'
    Invoke-WebRequest -UseBasicParsing -Uri "$base/verifier-checksums.sha256" -OutFile $checksumFile
    $pattern = '^([a-fA-F0-9]{64})\s+' + [regex]::Escape($asset) + '$'
    $rows = @(Get-Content -LiteralPath $checksumFile | Where-Object { $_ -match $pattern })
    if ($rows.Count -ne 1) { throw "Missing or ambiguous verifier checksum for $asset." }
    $expected = ($rows[0] -split '\s+')[0]
    Invoke-WebRequest -UseBasicParsing -Uri "$base/$asset" -OutFile $file
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $expected) {
        throw 'Verifier checksum verification failed.'
    }
    $arguments = @($TeamUrl)
    if ($Status) { $arguments += "--status" }
    & $file @arguments
    if ($LASTEXITCODE -ne 0) { throw "Verifier setup exited with code $LASTEXITCODE." }
} finally {
    if (Test-Path -LiteralPath $checksumFile) { Remove-Item -LiteralPath $checksumFile }
    if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
}
