#requires -Version 5.1
param([switch]$Direct, [Parameter(ValueFromRemainingArguments=$true)][string[]]$Roles)
$ErrorActionPreference = 'Stop'
$origin = '__ORIGIN__'
$python = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
$opts = @('-3')
if (!$python) { $python = Get-Command python.exe -CommandType Application; $opts = @() }
& $python.Source @opts -c 'import sys; sys.exit(sys.version_info < (3,11))'
if ($LASTEXITCODE) { throw 'Python 3.11+ required.' }
$dir = Join-Path $env:LOCALAPPDATA 'ProofMesh\v3'
[IO.Directory]::CreateDirectory($dir) | Out-Null
$tmp = Join-Path $dir ([IO.Path]::GetRandomFileName())
$target = Join-Path $dir 'client.pyz'
try {
    Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri "$origin/client.pyz" -OutFile $tmp
    $digest = (Invoke-RestMethod -MaximumRedirection 0 -Uri "$origin/client.pyz.sha256").Trim()
    if ((Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash -ne $digest) { throw 'client.pyz checksum mismatch' }
    if ([IO.File]::Exists($target)) { [IO.File]::Replace($tmp, $target, $null) }
    else { [IO.File]::Move($tmp, $target) }
} finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }
if ($Direct) { $Roles = @($Roles) + '--direct' }
& $python.Source @opts -I -X utf8 $target login --url $origin --install @Roles
if ($LASTEXITCODE) { throw "ProofMesh exited with code $LASTEXITCODE." }
