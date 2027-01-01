"""Exercise the member CLI with a fake Host and a separate credential-free CDN."""

from email.message import Message
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
import tarfile
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

from proofmesh_client import cli, network, olean, stdio
from proofmesh_client.olean import archive


HOST = "https://host.invalid"
GRANT = HOST + olean.API + "/demo-1/grant"
CDN = "https://objects.githubusercontent.com/file?sig=private-ticket"
PUBLIC = "https://github.com/ProofMesh-org/pmev-packs-pilot/releases/download/v1/"
REDIRECT = "https://release-assets.githubusercontent.com/file?sig=temporary-secret"
COMPILER = "leanprover/lean4:v4.36.0"
MODULE = "Lesson/A.olean"
TOKEN = "pmt_example_only"


def shard(*entries):
    buf = BytesIO()
    with tarfile.open(mode="w:gz", fileobj=buf, format=tarfile.GNU_FORMAT) as output:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            if isinstance(content, bytes):
                info.size = len(content)
                output.addfile(info, BytesIO(content))
            else:
                info.type = content.encode("ascii")
                info.linkname = "other"
                output.addfile(info)
    return buf.getvalue()


def response(data):
    reply = BytesIO(data)
    reply.status = 200
    return reply


class Cache:
    def __init__(self, root):
        self.root = root
        self.lean = root / archive.LEAN
        (root / "lean-toolchain").write_bytes(COMPILER.encode() + b"\n")
        (root / "lake-manifest.json").write_bytes(b"{}")
        self.snapshot = {
            "snapshot_id": "demo-1", "task_id": "T", "project_id": "p", "scope_kind": "task",
            "merge_version": 5, "toolchain": COMPILER, "slice": "allowlist",
            "lake_manifest_sha256": sha256(b"{}").hexdigest(), "env_fingerprint_sha256": "1" * 64,
            "module_count": 1, "visibility": "private", "access_policy": "planners_only",
        }
        self.rows = [self.snapshot]
        self.changes = {}
        self.renewals = []
        self.calls = []
        self.errors = {}
        self.files(shard((MODULE, b"new")))

    def files(self, *blobs, modules=None, layout="single-olean-v1", manifest=True):
        self.assets = [
            {"asset_id": i, "asset_name": f"part-{i:04}.olean.tar.gz", "size_bytes": len(data),
             "sha256": sha256(data).hexdigest(), "url": CDN + str(i)}
            for i, data in enumerate(blobs, 1)
        ]
        self.blobs = {a["url"]: data for a, data in zip(self.assets, blobs)}
        self.snapshot["total_bytes"] = sum(map(len, blobs))
        modules = {MODULE: b"new"} if modules is None else modules
        self.snapshot["module_count"] = len(modules)
        if manifest:
            s = self.snapshot
            doc = {k: s[k] for k in ("task_id", "merge_version", "lake_manifest_sha256",
                                      "env_fingerprint_sha256", "slice", "module_count")}
            doc.update(schema_version=1, lean_toolchain=s["toolchain"],
                       shards=[{k: a[k] for k in ("asset_name", "size_bytes", "sha256")} for a in self.assets],
                       modules=[dict(path=path, size_bytes=len(data),
                                     module_name=path.removesuffix(".olean").replace("/", "."),
                                     olean_sha256=sha256(data).hexdigest()) for path, data in modules.items()])
            if layout is not None:
                doc["artifact_layout"] = layout
            self.set_manifest(doc)

    def set_manifest(self, doc):
        if self.assets[-1]["asset_name"] == olean.MANIFEST:
            self.snapshot["total_bytes"] -= self.assets.pop()["size_bytes"]
        raw = json.dumps(doc).encode()
        self.assets.append(dict(asset_id=len(self.assets) + 1, asset_name=olean.MANIFEST,
                                size_bytes=len(raw), sha256=sha256(raw).hexdigest(), url=CDN + "-manifest"))
        self.blobs[self.assets[-1]["url"]] = raw
        self.snapshot["total_bytes"] += len(raw)

    def rotate(self):
        assets = []
        for old in self.assets:
            url = old["url"] + f"-renewal-{len(self.renewals)}"
            self.blobs[url] = self.blobs[old["url"]]
            assets.append(dict(old, url=url))
        self.renewals.append(dict(self.snapshot, assets=assets))
        return assets

    def use_url(self, asset, url):
        self.blobs[url] = self.blobs[asset["url"]]
        asset["url"] = url

    def public_base(self):
        self.snapshot.update(slice="base", task_id=None, project_id=None, scope_kind="base", visibility="public")
        self.files(shard((MODULE, b"new")))
        for asset in self.assets:
            self.use_url(asset, PUBLIC + asset["asset_name"])

    def request(self, opener, req, timeout):
        url = req.full_url
        self.calls.append(url)
        assert any(isinstance(handler, stdio.NoRedirect) for handler in opener.handlers)
        if url.startswith(HOST + "/"):
            assert req.get_header("Authorization") == "Bearer " + TOKEN
        else:
            assert all(key.lower() != "authorization" for key, _ in req.header_items())
            assert TOKEN not in url
        if url in self.errors:
            status, headers = self.errors[url]
            raise HTTPError(url, status, "secret-message", headers, BytesIO(b"secret-body"))
        if req.get_method() == "POST":
            assert url == HOST + olean.API + "/" + self.snapshot["snapshot_id"] + "/grant"
            assert json.loads(req.data) == {}
            if self.calls.count(url) > 1 and self.renewals:
                grant = self.renewals.pop(0)
                if isinstance(grant, int):
                    raise HTTPError(url, grant, "secret-message", {"Retry-After": "37"}, BytesIO(b"secret-body"))
                return response(json.dumps(grant).encode())
            return response(json.dumps(dict(self.snapshot, assets=self.assets, **self.changes)).encode())
        if url.startswith(HOST + olean.API):
            return response(json.dumps({"snapshots": self.rows}).encode())
        return response(self.blobs[url])

    def pull(self, *options, task=True):
        return cli.main(["olean", "pull", "--into", str(self.root), *(["--task", "T"] if task else []), *options])


@pytest.fixture
def cache(monkeypatch, tmp_path):
    cache = Cache(tmp_path)
    monkeypatch.setenv("PROOFMESH_URL", HOST)
    monkeypatch.setenv("PROOFMESH_PROXY", "direct")
    monkeypatch.setenv("PROOFMESH_TOKEN", TOKEN)
    monkeypatch.setattr(network, "open_request", cache.request)
    yield cache
    assert all(p.name.endswith("-download") for p in tmp_path.glob(".pm-olean-*"))


def test_list_uses_credentials_filters_and_table(cache, capsys, tmp_path, monkeypatch):
    token = tmp_path / "member.token"
    token.write_text(TOKEN, encoding="ascii")
    token.chmod(0o600)
    monkeypatch.delenv("PROOFMESH_TOKEN")
    cache.snapshot["task_id"] = "a&b ?"
    assert cli.main(["olean", "list", "--task", "a&b ?", "--project", "p", "--token-file", str(token)]) == 0
    assert len(cache.calls) == 1
    assert parse_qs(urlsplit(cache.calls[0]).query) == {"task_id": ["a&b ?"], "project_id": ["p"]}
    text = capsys.readouterr().out
    assert f"demo-1\t5\t{COMPILER}\t1\t{cache.snapshot['total_bytes']}\tallowlist" in text
    assert TOKEN not in text


def test_host_does_not_redirect(fake_host, monkeypatch, capsys):
    monkeypatch.setenv("PROOFMESH_TOKEN", TOKEN)
    with fake_host as host:
        host.get_results[olean.API] = (302, {}, "application/json", {"Location": host.origin + "/api/health"})
        assert cli.main(["olean", "list", "--url", host.origin, "--proxy", "direct"]) == 1
        assert [r[1] for r in host.requests] == [olean.API]
    assert "302" in capsys.readouterr().err


def test_restore_multiple_shards_and_gnu_names(cache):
    mod = ("Demo/" * 24) + "X.olean"
    cache.files(shard((MODULE, b"new")), shard((mod, b"more")), modules={MODULE: b"new", mod: b"more"})
    cache.rows.insert(0, dict(cache.snapshot, snapshot_id="older", merge_version=4))
    target = cache.lean / MODULE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    assert cache.pull("--slice", "allowlist") == 0
    assert target.read_bytes() == b"new"
    assert (cache.lean / mod).read_bytes() == b"more"
    assert len(cache.calls) == 5


@pytest.mark.parametrize("status", [401, 403, 410, 618])
def test_expired_private_redirect_resumes_from_failed_shard(cache, capsys, status):
    cache.files(shard((MODULE, b"new")), shard(("Lesson/B.olean", b"more")),
                modules={MODULE: b"new", "Lesson/B.olean": b"more"})
    first, second, _ = cache.assets
    cache.errors[second["url"]] = (302, {"Location": REDIRECT})
    cache.errors[REDIRECT] = (status, {})
    renewed = cache.rotate()
    _, next_second, next_third = renewed
    renewed.reverse()
    assert cache.pull() == 0
    assert cache.calls[1:] == [GRANT, first["url"], second["url"], REDIRECT, GRANT,
                               next_second["url"], next_third["url"]]
    assert (cache.lean / MODULE).read_bytes() == b"new"
    assert (cache.lean / "Lesson/B.olean").read_bytes() == b"more"
    out, err = capsys.readouterr()
    assert all(s not in out + err for s in (TOKEN, "secret", "private-ticket"))


def test_multiple_expirations_but_only_one_retry_per_asset(cache, capsys):
    first = cache.assets[0]["url"]
    a, b = cache.rotate()
    _, second = cache.rotate()
    for url in (first, b["url"], second["url"]):
        cache.errors[url] = (403, {})
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT, first, GRANT, a["url"], b["url"], GRANT, second["url"]]
    assert not cache.lean.exists()
    err = capsys.readouterr().err
    assert "403" in err and "secret" not in err and "private-ticket" not in err


@pytest.mark.parametrize("fault", ["asset_id", "asset_name", "sha256", "sizes", "snapshot", "url", "body"])
def test_reject_changed_renewal_before_install(cache, fault):
    target = cache.lean / MODULE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    first, second = cache.assets
    cache.errors[second["url"]] = (403, {})
    done, pending = cache.rotate()
    if fault == "asset_id":
        done["asset_id"] = 11
    elif fault == "asset_name":
        done["asset_name"] = "renamed.olean.tar.gz"
    elif fault == "sha256":
        done["sha256"] = "0" * 64
    elif fault == "sizes":
        done["size_bytes"] += 1
        pending["size_bytes"] -= 1
    elif fault == "snapshot":
        cache.renewals[0]["snapshot_id"] = "different"
    elif fault == "url":
        pending["url"] = "https://other.invalid/file"
    else:
        cache.blobs[pending["url"]] = b"x" * pending["size_bytes"]
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT, first["url"], second["url"], GRANT] + (
        [pending["url"]] if fault == "body" else [])
    assert target.read_bytes() == b"old"
    assert sorted(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_host_denial_on_renewal_terminates_pull(cache, capsys, status):
    url = cache.assets[0]["url"]
    cache.errors[url] = (403, {})
    cache.renewals.append(status)
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT, url, GRANT]
    assert not cache.lean.exists()
    err = capsys.readouterr().err
    assert f"Host HTTP {status}" in err and "secret" not in err and TOKEN not in err
    if status == 429:
        assert "37 秒" in err


@pytest.mark.parametrize(("visibility", "status", "headers"), [
    ("public", 403, {}), ("private", 429, {"Retry-After": "37"}),
    ("private", 403, {"Retry-After": "37"}), ("private", 403, {"X-RateLimit-Remaining": "0"}),
    ("private", 502, {}),
])
def test_no_renewal_for_public_or_unrelated_failure(cache, capsys, visibility, status, headers):
    if visibility == "public":
        cache.public_base()
    url = cache.assets[0]["url"]
    cache.errors[url] = (status, headers)
    assert cache.pull("--snapshot", "demo-1", task=visibility == "private") == 1
    assert cache.calls[1:] == [GRANT, url]
    if headers:
        err = capsys.readouterr().err
        assert "请求受限" in err
        if "Retry-After" in headers:
            assert "37 秒" in err


def test_public_release_and_redirect_never_receive_member_header(cache, capsys):
    cache.public_base()
    cache.rows.append(dict(cache.snapshot, snapshot_id="private", merge_version=6,
                           task_id="T", scope_kind="task", visibility="private"))
    url = cache.assets[0]["url"]
    cache.blobs[REDIRECT] = cache.blobs[url]
    cache.errors[url] = (302, {"Location": REDIRECT})
    assert cache.pull("--slice", "base", task=False) == 0
    assert cache.calls[-3:] == [url, REDIRECT, cache.assets[-1]["url"]]
    out, err = capsys.readouterr()
    assert all(s not in out + err for s in (TOKEN, "temporary-secret", PUBLIC))


@pytest.mark.parametrize("bad", [
    "http://objects.githubusercontent.com/file", "https://objects.githubusercontent.com.invalid/file",
    "https://other@github.com/a/b/releases/download/v1/test", "https://github.com/other/path",
    "https://objects.githubusercontent.com:8443/a", "file:///tmp/cache", "https://elsewhere.invalid/a",
])
def test_reject_untrusted_initial_and_redirect_targets(cache, bad):
    url = cache.assets[0]["url"]
    cache.assets[0]["url"] = bad
    assert cache.pull() == 1
    cache.assets[0]["url"] = url
    cache.errors[url] = (307, {"Location": bad})
    assert cache.pull() == 1
    assert bad not in cache.calls
    assert not cache.lean.exists()


@pytest.mark.parametrize(("status", "hint"), [(401, "登录"), (403, "权限"), (429, "37 秒"), (503, "缓存仓")])
def test_grant_failure_once_without_leaking_details(cache, capsys, status, hint):
    cache.errors[HOST + olean.API + "/demo-1/grant"] = (status, {"Retry-After": "37"})
    assert cache.pull() == 1
    assert len(cache.calls) == 2
    err = capsys.readouterr().err
    assert str(status) in err and hint in err
    assert TOKEN not in err and "secret" not in err


@pytest.mark.parametrize("filename", ["lean-toolchain", "lake-manifest.json"])
def test_fingerprint_before_grant_and_download_only_override(cache, capsys, filename):
    (cache.root / filename).write_bytes(b"different")
    assert cache.pull() == 1
    assert len(cache.calls) == 1
    err = capsys.readouterr().err
    assert COMPILER in err and cache.snapshot["lake_manifest_sha256"] in err
    assert cache.pull("--force-toolchain") == 0
    assert not (cache.root / ".lake").exists()
    [folder] = cache.root.glob(".pm-olean-*-download")
    assert (folder / "part-0001.olean.tar.gz").read_bytes() == cache.blobs[cache.assets[0]["url"]]


@pytest.mark.parametrize("fault", ["missing", "ambiguous", "unscoped", "drift", "duplicate", "unfiltered"])
def test_refuse_inconsistent_snapshot_selection(cache, fault):
    if fault == "missing":
        cache.rows = []
    elif fault == "ambiguous":
        cache.rows.append(dict(cache.snapshot, snapshot_id="duplicate-version"))
    elif fault == "drift":
        cache.changes["task_id"] = "wrong"
    elif fault == "duplicate":
        cache.rows.append(cache.snapshot)
    elif fault == "unfiltered":
        cache.snapshot["task_id"] = "Z"
    assert cache.pull(task=fault != "unscoped") == 1
    assert all(url.startswith(HOST) for url in cache.calls)


@pytest.mark.parametrize("fault", ["sha256", "truncated", "extra", "name", "asset_id", "module_count", "url"])
def test_tamper_fails_and_cleans_partial_download(cache, fault, capsys):
    cache.files(shard((MODULE, b"new")), shard(("Lesson/B.olean", b"more")),
                modules={MODULE: b"new", "Lesson/B.olean": b"more"})
    asset = cache.assets[1]
    url = asset["url"]
    if fault == "sha256":
        asset["sha256"] = "a" * 64
    elif fault == "truncated":
        cache.blobs[url] = cache.blobs[url][:-1]
    elif fault == "extra":
        cache.blobs[url] += b"x"
    elif fault == "name":
        asset["asset_name"] = "../a.olean.tar.gz"
    elif fault == "asset_id":
        asset["asset_id"] = 1
    elif fault == "module_count":
        cache.snapshot["module_count"] = 3
    else:
        cache.errors[url] = (403, {})
    assert cache.pull() == 1
    assert not cache.lean.exists()
    assert "private-ticket" not in capsys.readouterr().err


@pytest.mark.parametrize("name", [
    "../bad.olean", "/bad.olean", "C:/bad.olean", "a/../bad.olean", r"a\bad.olean",
    "a/./bad.olean", "x.olean:stream", "a/NUL.olean", "a/COM1.olean", "a/bad.lean",
    "a/Bad.olean.exe", "a/Other.ir", "a/Audit.olean", "lesson/a.olean", "a/.hidden.olean",
])
def test_bad_tar_name_or_orphan_rejects_whole_install(cache, name):
    cache.files(shard((MODULE, b"new"), (name, b"bad")))
    assert cache.pull() == 1
    assert not cache.lean.exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE, tarfile.DIRTYPE])
def test_special_tar_members_rejected(cache, kind):
    cache.files(shard((MODULE, kind.decode("ascii"))))
    assert cache.pull() == 1
    assert not cache.lean.exists()


@pytest.mark.parametrize("option", [{"manifest": False}, {"layout": None}])
def test_old_snapshot_only_allowed_for_download(cache, capsys, option):
    cache.files(shard((MODULE, b"new")), **option)
    assert cache.pull() == 1
    assert "清单" in capsys.readouterr().err
    if option == {"manifest": False}:
        assert cache.calls[1:] == [GRANT]
    assert cache.pull("--force-toolchain") == 0
    assert not (cache.root / ".lake").exists()
    [folder] = cache.root.glob(".pm-olean-*-download")
    assert (folder / "part-0001.olean.tar.gz").read_bytes() == cache.blobs[cache.assets[0]["url"]]


@pytest.mark.parametrize("options", [[], ["--force-toolchain"]])
def test_unknown_layout_rejected(cache, capsys, options):
    cache.files(shard((MODULE, b"new")), layout="other-layout")
    assert cache.pull(*options) == 1
    assert "single-olean-v1" in capsys.readouterr().err
    assert not (cache.root / ".lake").exists()
    assert not list(cache.root.glob(".pm-olean-*-download"))


@pytest.mark.parametrize("suffix", [".olean.server", ".olean.private", ".ir", ".ir.sig", ".ir.private", ".ir.server"])
def test_v1_refuses_extra_companion_in_archive(cache, capsys, suffix):
    cache.files(shard((MODULE, b"new")), shard(("Lesson/A" + suffix, b"unexpected")))
    assert cache.pull() == 1
    assert "只支持单文件" in capsys.readouterr().err
    assert not (cache.root / ".lake").exists()


@pytest.mark.parametrize("name", ["A.olean.server", "A.olean.private", "A.ir", "A.ir.sig",
                                   "A.ir.private", "A.ir.server", "a.OLEAN.SERVER", "a.Ir.SIG"])
def test_companion_on_last_module_blocks_entire_batch(cache, capsys, monkeypatch, name):
    modules = {"New/B.olean": b"x", "Lesson/C.olean": b"y", MODULE: b"new"}
    cache.files(shard(*modules.items()), modules=modules)
    (cache.lean / "Lesson").mkdir(parents=True)
    (cache.lean / "Lesson/C.olean").write_bytes(b"old")
    sidecar = cache.lean / "Lesson" / name
    sidecar.write_bytes(b"old companion")
    before = set(cache.root.rglob("*"))
    monkeypatch.setattr(os, "replace", lambda *_: pytest.fail("replaced file before preflight"))
    monkeypatch.setattr(os, "link", lambda *_: pytest.fail("created backup before preflight"))
    assert cache.pull() == 1
    assert "配套产物" in capsys.readouterr().err
    assert set(cache.root.rglob("*")) == before
    assert (cache.lean / "Lesson/C.olean").read_bytes() == b"old"
    assert sidecar.read_bytes() == b"old companion"


@pytest.mark.parametrize("dangling", [False, True])
def test_linked_companion_never_followed(cache, capsys, dangling):
    external = cache.root / "outside"
    if not dangling:
        external.write_bytes(b"outside")
    link = cache.lean / "Lesson/A.olean.server"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(external)
    except OSError:
        pytest.skip("creating symlinks requires platform support")
    assert cache.pull() == 1
    assert "配套产物" in capsys.readouterr().err
    assert link.is_symlink() and not (cache.lean / MODULE).exists()
    assert not external.exists() if dangling else external.read_bytes() == b"outside"


def test_other_module_and_unrelated_files_survive(cache):
    for name in ("Other/A.olean.server", "Lesson/AA.ir", "Lesson/A.ir.backup", "Lesson/B.olean.private"):
        path = cache.lean / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")
    assert cache.pull() == 0
    assert (cache.lean / MODULE).read_bytes() == b"new"
    assert sorted(p.read_bytes() for p in cache.lean.rglob("*") if p.is_file()) == [b"keep"] * 4 + [b"new"]


def test_linked_destination_rejected(cache, tmp_path):
    outside = tmp_path / "external"
    outside.mkdir()
    try:
        (tmp_path / ".lake").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks requires platform support")
    assert cache.pull() == 1
    assert not list(outside.iterdir())


def test_install_error_restores_previous_files(cache, monkeypatch):
    modules = {MODULE: b"new", "Other/B.olean": b"more", "Lesson/C.olean": b"error"}
    cache.files(shard(*modules.items()), modules=modules)
    target = cache.lean / MODULE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    replace = os.replace
    attempted = []

    def fail_last(src, dst):
        attempted.append(dst.name)
        if dst.name == "C.olean":
            raise OSError("simulated")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_last)
    assert cache.pull() == 1
    assert attempted == ["A.olean", "B.olean", "C.olean", "A.olean"]
    assert target.read_bytes() == b"old"
    assert not (cache.lean / "Other").exists()


@pytest.mark.parametrize("fault", [None, "module", "digest", "shard", "task", "env"])
def test_v1_manifest_checked_when_registered(cache, fault):
    manifest = json.loads(cache.blobs[cache.assets[-1]["url"]])
    if fault == "module":
        manifest["modules"][0]["module_name"] = None
    elif fault == "digest":
        manifest["modules"][0]["olean_sha256"] = "e" * 64
    elif fault == "shard":
        manifest["shards"][0]["size_bytes"] += 1
    elif fault == "task":
        manifest["task_id"] = "unrelated"
    elif fault == "env":
        manifest["env_fingerprint_sha256"] = "f" * 64
    cache.set_manifest(manifest)
    assert cache.pull() == int(fault is not None)
    assert (cache.lean / MODULE).exists() == (fault is None)


def test_project_changed_during_download(cache, monkeypatch):
    fetch = olean.download

    def change_during_pull(*args):
        fetch(*args)
        (cache.root / "lake-manifest.json").write_bytes(b"changed")

    monkeypatch.setattr(olean, "download", change_during_pull)
    assert cache.pull() == 1
    assert not cache.lean.exists()


def test_redirect_loop_bounded_and_redacted(cache, capsys):
    url = cache.assets[0]["url"]
    cache.errors[url] = (302, {"Location": url})
    assert cache.pull() == 1
    assert cache.calls.count(url) == 5
    assert "private-ticket" not in capsys.readouterr().err


def test_proxy_failure_redacts_userinfo(cache, capsys):
    assert cache.pull("--proxy", "socks5://u:example-value@localhost:9999") == 1
    assert "example-value" not in capsys.readouterr().err
    assert not cache.calls


def test_expansion_limit_before_destination(cache, monkeypatch):
    monkeypatch.setattr(archive, "MAX_EXPANDED", 2048)
    cache.files(shard((MODULE, b"A" * 4096)), modules={MODULE: b"A" * 4096})
    assert cache.snapshot["total_bytes"] < 2048
    assert cache.pull() == 1
    assert not cache.lean.exists()


def test_truncated_gzip_fails_even_if_transport_hash_matches(cache):
    cache.files(shard((MODULE, b"new"))[:-5])
    assert cache.pull() == 1
    assert not cache.lean.exists()


def test_private_grant_and_renewal_accept_both_signed_asset_hosts(cache, capsys):
    # Host consumes GitHub's 302 before returning its Location as assets[].url.
    first, manifest = cache.assets
    cache.use_url(first, REDIRECT)
    cache.errors[manifest["url"]] = (403, {})
    _, fresh = cache.rotate()
    cache.use_url(fresh, REDIRECT + "-renewed")
    assert cache.pull() == 0
    assert cache.calls[1:] == [GRANT, REDIRECT, manifest["url"], GRANT, fresh["url"]]
    assert (cache.lean / MODULE).read_bytes() == b"new"
    output = capsys.readouterr()
    assert all(secret not in output.out + output.err for secret in (TOKEN, "secret", "private-ticket"))


@pytest.mark.parametrize("suffix", [
    ":443/file?sig=x", "/file", "/file?", "/?sig=x", "//file?sig=x", "/%2fother?sig=x",
    "/file?sig=x#fragment", "/a/../file?sig=x", ".invalid/file?sig=x", "@other.invalid/file?sig=x",
    "/file?sig=" + "x" * 8192,
])
@pytest.mark.parametrize("domain", ["objects.githubusercontent.com", "release-assets.githubusercontent.com"])
def test_cdn_checks_apply_before_first_download_and_after_redirect(cache, domain, suffix, capsys):
    bad = "https://" + domain + suffix
    asset = cache.assets[-1]
    good = asset["url"]
    asset["url"] = bad
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT]
    asset["url"] = good
    first = cache.assets[0]["url"]
    cache.errors[first] = (302, {"Location": bad})
    assert cache.pull() == 1
    assert cache.calls[-2:] == [GRANT, first]
    assert not cache.lean.exists()
    assert "sig=" not in capsys.readouterr().err


@pytest.mark.parametrize("bad", [
    CDN, PUBLIC + "wrong.olean.tar.gz", PUBLIC.replace("pmev-packs-pilot", "wrong") + "part-0001.olean.tar.gz",
    PUBLIC.replace("/v1/", "/../") + "part-0001.olean.tar.gz",
])
def test_public_grant_binds_release_asset_name_and_repo(cache, bad):
    cache.public_base()
    cache.assets[0]["url"] = bad
    assert cache.pull("--slice", "base", task=False) == 1
    assert cache.calls[1:] == [GRANT]


def test_private_grant_cannot_downgrade_to_public_url(cache):
    cache.assets[0]["url"] = PUBLIC + cache.assets[0]["asset_name"]
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT]


@pytest.mark.parametrize("change", [
    {"scope_kind": "project"}, {"scope_kind": "base"}, {"visibility": "public"},
    {"access_policy": "open"}, {"access_policy": "project_members", "project_id": None},
    {"merge_version": 2**31}, {"project_id": "p\n"}, {"project_id": "测" * 171},
])
def test_snapshot_must_match_host_scope_and_policy_before_grant(cache, change):
    cache.snapshot.update(change)
    assert cache.pull() == 1
    assert len(cache.calls) == 1
    assert not cache.lean.exists()


def test_project_only_selects_standalone_project_not_higher_task_version(cache):
    cache.snapshot.update(scope_kind="project", task_id=None, access_policy="project_members")
    cache.rows.append(dict(cache.snapshot, snapshot_id="other", scope_kind="task", task_id="T", merge_version=7))
    assert cache.pull("--project", "p", task=False) == 0
    assert cache.calls[0] == HOST + olean.API + "?project_id=p"
    assert cache.calls[1] == GRANT
    assert (cache.lean / MODULE).read_bytes() == b"new"


@pytest.mark.parametrize("field,value", [("--task", "测" * 171), ("--project", "p\x7f"), ("--task", "")])
def test_invalid_filter_never_leaves_client(cache, field, value):
    assert cli.main(["olean", "list", field, value]) == 1
    assert not cache.calls


@pytest.mark.parametrize("bad", ["part-0002.olean.tar.gz", "part-01.olean.tar.gz", "other.olean.tar.gz"])
def test_v1_requires_contiguous_exporter_shards_before_download(cache, bad):
    cache.assets[0]["asset_name"] = bad
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT]


@pytest.mark.parametrize("where", ["list", "grant", "cdn"])
def test_offline_is_bounded_and_redacted(cache, monkeypatch, where, capsys):
    at = {"list": 1, "grant": 2, "cdn": 3}[where]

    def disconnected(opener, request, timeout):
        if len(cache.calls) + 1 == at:
            cache.calls.append(request.full_url)
            raise URLError(f"offline {TOKEN} {request.full_url} secret")
        return cache.request(opener, request, timeout)

    monkeypatch.setattr(network, "open_request", disconnected)
    assert cache.pull() == 1
    assert len(cache.calls) == at
    assert not cache.lean.exists()
    text = capsys.readouterr().err
    assert "网络" in text
    assert not any(secret in text for secret in ("secret", TOKEN, "private-ticket"))


@pytest.mark.parametrize(("status", "code", "hint"), [
    (400, "invalid_olean_filter", "筛选"), (400, "invalid_olean_snapshot", "快照"),
    (403, "olean_cache_forbidden", "权限"), (404, "olean_cache_not_found", "快照"),
    (429, "olean_quota_exhausted", "37 秒"), (502, "olean_cache_upstream", "换签"),
    (503, "olean_cache_unconfigured", "缓存仓"), (503, "olean_cache_storage", "存储"),
])
def test_host_error_codes_are_actionable_without_reflecting_bodies(cache, monkeypatch, status, code, hint, capsys):
    def reject(opener, request, timeout):
        payload = json.dumps({"error": code, "message": "secret " + TOKEN}).encode()
        cache.calls.append(request.full_url)
        raise HTTPError(request.full_url, status, "secret", {"Retry-After": "37"}, BytesIO(payload))

    monkeypatch.setattr(network, "open_request", reject)
    assert cache.pull() == 1
    assert len(cache.calls) == 1
    err = capsys.readouterr().err
    assert f"Host HTTP {status}" in err and hint in err
    assert "secret" not in err and TOKEN not in err and "重定向" not in err


def test_zip_disguised_as_valid_shard_never_extracts(cache):
    blob = BytesIO()
    with zipfile.ZipFile(blob, "w") as payload:
        payload.writestr("../outside.olean", b"unsafe")
    cache.files(blob.getvalue())
    assert cache.pull() == 1
    assert not cache.lean.exists() and not (cache.root / "outside.olean").exists()


def test_reject_nonzero_tar_padding_even_with_valid_hash(cache, capsys):
    raw = bytearray(gzip.decompress(shard((MODULE, b"new"))))
    raw[tarfile.BLOCKSIZE + len(b"new")] = 1
    cache.files(gzip.compress(raw))
    assert cache.pull() == 1
    assert "填充" in capsys.readouterr().err
    assert not cache.lean.exists()


def test_multiple_location_headers_do_not_choose_a_redirect(cache):
    headers = Message()
    headers["Location"] = REDIRECT
    headers["Location"] = "https://unrelated.invalid/file"
    first = cache.assets[0]["url"]
    cache.errors[first] = (302, headers)
    assert cache.pull() == 1
    assert cache.calls[1:] == [GRANT, first]
    assert not cache.lean.exists()


@pytest.mark.parametrize("field", ["schema_version", "module_count", "merge_version"])
def test_manifest_booleans_are_not_version_or_count(cache, field):
    cache.snapshot["merge_version"] = 1
    cache.files(shard((MODULE, b"new")))
    manifest = json.loads(cache.blobs[cache.assets[-1]["url"]])
    manifest[field] = True
    cache.set_manifest(manifest)
    assert cache.pull() == 1
    assert not cache.lean.exists()
