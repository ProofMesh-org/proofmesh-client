#requires -Version 5.1
param([switch]$Direct, [switch]$Reauthorize, [switch]$AutoUpgrade, [switch]$NoAutoUpgrade, [Parameter(ValueFromRemainingArguments=$true)][string[]]$Roles)
$ErrorActionPreference = 'Stop'
$origin = '__ORIGIN__'
$artifacts = $origin
if ($origin.StartsWith('__')) {
    $origin = 'https://proofmesh.goldbach.tech'
    $artifacts = 'https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist'
}
$python = $null; $opts = @()
foreach ($c in @(@('py.exe'),@('py.exe','-3.14'),@('py.exe','-3.13'),@('py.exe','-3.12'),@('py.exe','-3.11'),@('py.exe','-3'),@('python.exe'))) {
    $cmd = Get-Command $c[0] -CommandType Application -TotalCount 1 -ErrorAction SilentlyContinue
    if (!$cmd) { continue }
    $a = @($c | Select-Object -Skip 1)
    try {
        & $cmd.Source @a -c 'import sys; sys.exit(sys.version_info < (3,11))' 2>$null
    } catch [System.Management.Automation.RemoteException] {
        # Windows PowerShell 5.1 can turn a missing runtime on stderr into a terminating error.
        continue
    }
    if ($LASTEXITCODE -eq 0) { $python = $cmd.Source; $opts = $a; break }
}
if (!$python) { throw 'Python 3.11+ required.' }
$dir = Join-Path $env:LOCALAPPDATA 'ProofMesh\v3'
[IO.Directory]::CreateDirectory($dir) | Out-Null
$tmp = Join-Path $dir ('.client-' + [IO.Path]::GetRandomFileName())
try {
    'import gzip,hashlib,os,pathlib,sys,urllib.error as e,urllib.request as u
R=type("R",(u.HTTPRedirectHandler,),{"redirect_request":lambda *a:(_ for _ in ()).throw(RuntimeError("redirect"))})
class Proxy(u.ProxyHandler):
    def proxy_open(self,req,proxy,scheme):
        if proxy.lstrip().lower().startswith("https://"):
            if req.host and u.proxy_bypass(req.host): return None
            sys.exit("HTTPS proxies are unsupported. Use PROOFMESH_PROXY=direct or a trusted HTTP proxy.")
        return super().proxy_open(req,proxy,scheme)
def fetch(direct,t):
    o=u.build_opener(Proxy({} if direct else None),R)
    def get(p):
        with o.open(u.Request(sys.argv[1]+"/"+p,headers={"Accept-Encoding":"gzip"}),timeout=t) as r:
            b=r.read()
            return gzip.decompress(b) if r.headers.get("Content-Encoding","").lower()=="gzip" else b
    return get("client.pyz"),get("client.pyz.sha256")
force=os.environ.get("PROOFMESH_PROXY","").strip().lower()=="direct"
try: d,s=fetch(force,120 if force or not u.getproxies() else 20)
except e.HTTPError: raise
except OSError as x:
    if force or not u.getproxies(): raise
    print(f"[ProofMesh] proxy download failed ({x}), retrying direct...",file=sys.stderr)
    d,s=fetch(True,120)
pathlib.Path(sys.argv[2]).write_bytes(d)
sys.exit(0 if hashlib.sha256(d).hexdigest()==s.decode().strip() else "client.pyz checksum mismatch")' | & $python @opts -I - $artifacts $tmp
    if ($LASTEXITCODE) { throw 'client.pyz download or checksum failed' }
    if ($Reauthorize) { $Roles = @($Roles) + '--reauthorize' }
    if ($Direct) { $Roles = @($Roles) + '--direct' }
    if ($AutoUpgrade -and $NoAutoUpgrade) { throw 'Cannot specify both -AutoUpgrade and -NoAutoUpgrade.' }
    if ($AutoUpgrade) { $Roles = @($Roles) + '--auto-upgrade' }
    if ($NoAutoUpgrade) { $Roles = @($Roles) + '--no-auto-upgrade' }
    & $python @opts -I -X utf8 $tmp login --publish --url $origin --install @Roles
    if ($LASTEXITCODE) { throw "ProofMesh exited with code $LASTEXITCODE." }
} finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } }
