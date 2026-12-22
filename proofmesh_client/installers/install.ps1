#requires -Version 5.1
param([switch]$Direct, [switch]$Reauthorize, [Parameter(ValueFromRemainingArguments=$true)][string[]]$Roles)
$ErrorActionPreference = 'Stop'
$origin = '__ORIGIN__'
$artifacts = $origin
if ($origin.StartsWith('__')) {
    $origin = 'https://proofmesh.goldbach.tech'
    $artifacts = 'https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist'
}
$python = $null; $opts = @()
foreach ($c in @(,@('py.exe','-3.14'),@('py.exe','-3.13'),@('py.exe','-3.12'),@('py.exe','-3.11'),@('py.exe','-3'),@('python.exe'))) {
    $cmd = Get-Command $c[0] -CommandType Application -ErrorAction SilentlyContinue
    $a = @($c | Select-Object -Skip 1)
    if ($cmd) { & $cmd.Source @a -c 'import sys; sys.exit(sys.version_info < (3,11))' 2>$null; if ($LASTEXITCODE -eq 0) { $python = $cmd.Source; $opts = $a; break } }
}
if (!$python) { throw 'Python 3.11+ required.' }
$dir = Join-Path $env:LOCALAPPDATA 'ProofMesh\v3'
[IO.Directory]::CreateDirectory($dir) | Out-Null
$tmp = Join-Path $dir ('.client-' + [IO.Path]::GetRandomFileName())
try {
    'import gzip,hashlib,pathlib,sys,urllib.request as u; R=type("R",(u.HTTPRedirectHandler,),{"redirect_request":lambda *a:(_ for _ in ()).throw(RuntimeError("redirect"))}); o=u.build_opener(R); f=lambda p:(lambda r:(lambda b:gzip.decompress(b) if r.headers.get("Content-Encoding","").lower()=="gzip" else b)(r.read()))(o.open(u.Request(sys.argv[1]+"/"+p,headers={"Accept-Encoding":"gzip"}),timeout=120)); d=f("client.pyz"); pathlib.Path(sys.argv[2]).write_bytes(d); sys.exit(0 if hashlib.sha256(d).hexdigest()==f("client.pyz.sha256").decode().strip() else "client.pyz checksum mismatch")' | & $python @opts -I - $artifacts $tmp
    if ($LASTEXITCODE) { throw 'client.pyz checksum mismatch' }
    if ($Reauthorize) { $Roles = @($Roles) + '--reauthorize' }
    if ($Direct) { $Roles = @($Roles) + '--direct' }
    & $python @opts -I -X utf8 $tmp login --publish --url $origin --install @Roles
    if ($LASTEXITCODE) { throw "ProofMesh exited with code $LASTEXITCODE." }
} finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }
