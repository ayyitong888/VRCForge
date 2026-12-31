"""Exercise the bit-packing journals at the real lock-release boundary in child processes."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from test_wardrobe_scanner_runtime import ROOT, _method


def _transaction(source, name):
    cls = _method(source, "private sealed class " + name)
    # Stop fixture setup after the actual lock and journal have been made. Unity asset
    # restoration is outside this crash window. Use the same on-disk restored markers.
    prefix = cls[:cls.index("internal bool Prepared")]
    prepare = _method(cls, "internal void Prepare()").split('WriteJournal("preparing", false);')[0]
    prepare += 'WriteJournal("preparing", false); prepared = restored = true; WriteJournal("restored", true); }'
    release = _method(cls, "private void ReleaseLock()")
    release = release[:-1] + 'if (stopAt == GetType().Name) Environment.Exit(82); }'
    methods = [
        _method(cls, "internal static " + name + " Plan("), prepare,
        _method(cls, "internal void Complete()"), release, _method(cls, "private void WriteJournal("),
        "bool VerifyClosedTerminal() => completed;",
    ]
    if name == "CacheTransaction":
        methods.extend([_method(cls, "internal static void RequireSafeDirectory("),
                        _method(cls, "internal static void RequireSafeOwnedTreeForDeletion(")])
    return prefix + "\n".join(methods) + "}"


@pytest.fixture(scope="module")
def packing_executable(tmp_path_factory):
    folder = tmp_path_factory.mktemp("packing-journal")
    dotnet = Path(shutil.which("dotnet") or "dotnet").resolve()
    sdk = dotnet.parent
    compilers = sorted((sdk / "sdk").glob("8.*/Roslyn/bincore/csc.dll"))
    refs = sorted((sdk / "packs/Microsoft.NETCore.App.Ref").glob("8.*/ref/net8.0"))
    if not compilers or not refs:
        pytest.skip("Requires .NET SDK 8")
    json_lib = compilers[-1].parents[2] / "Newtonsoft.Json.dll"
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/ParameterBitPackingTool.cs").read_text(encoding="utf-8-sig")
    common = source[source.index("private const string ResultSchema"):source.index("private static readonly string[] ProtectedProjectRoots")]
    common += "\n".join(_method(source, sig) for sig in (
        "private sealed class ParameterBitPackingException", "private sealed class CreatedAssetFolder",
        "private sealed class AuxiliaryGeneratedSnapshot", "private sealed class FileIdentity",
        "private static void Require(",
    ))
    common += source[source.index("private static void RequireStableRegularFile("):source.index("private static FileIdentity CaptureIdentity(")]
    code = r"""
using System;
using System.IO;
using System.Linq;
using System.Text;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
class Probe {
    class TreeSnapshot { public int EntryCount; public long TotalBytes; public bool Exists; public string Digest, ContentDigest; }
    static string CurrentProjectPath() => Directory.GetCurrentDirectory();
    static FileIdentity CaptureIdentity(string path, bool directory) => new FileIdentity {
        NumberOfLinks = 1, IsReparsePoint = (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0 };
    static string stopAt;
    public static int Main(string[] args) {
        stopAt = args[0];
        try {
            var cache = CacheTransaction.Plan(new TreeSnapshot());
            var aux = AuxiliaryGeneratedTransaction.Plan(new AuxiliaryGeneratedSnapshot {Tree=new TreeSnapshot()});
            cache.Prepare();
            aux.Prepare();
            aux.Complete();
            cache.Complete();
            Console.WriteLine("closed");
            return 0;
        } catch (Exception e) { Console.WriteLine(e.Message); return 90; }
    }
""" + common + _transaction(source, "CacheTransaction") + _transaction(source, "AuxiliaryGeneratedTransaction") + "}"
    cs = folder / "Probe.cs"
    cs.write_text(code, encoding="utf8")
    dll = folder / "Probe.dll"
    compiler = [str(dotnet), str(compilers[-1]), "-nologo", "-target:exe", "-nostdlib+", f"-out:{dll}",
                f"-r:{json_lib}", *[f"-r:{ref}" for ref in refs[-1].glob("*.dll")], str(cs)]
    result = subprocess.run(compiler, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    shutil.copy2(json_lib, folder / json_lib.name)
    dll.with_suffix(".runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {
        "tfm": "net8.0", "framework": {"name": "Microsoft.NETCore.App", "version": "8.0.0"}}}))
    return [str(dotnet), str(dll)]


@pytest.mark.parametrize("stop,flag", [
    ("CacheTransaction", "cacheRestored"),
    ("AuxiliaryGeneratedTransaction", "restoreVerified"),
])
def test_restart_after_verified_restore(packing_executable, tmp_path, stop, flag):
    (tmp_path / "Library").mkdir()
    def run(where):
        return subprocess.run([*packing_executable, where], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    crash = run(stop)
    assert crash.returncode == 82, crash.stdout + crash.stderr
    root = tmp_path / "Library/VRCForge/transactions"
    assert not list(root.glob("*.lock"))
    journals = {p: json.loads(p.read_text()) for p in root.glob("*/journal.json")}
    path, journal = next((p, row) for p, row in journals.items() if flag in row)
    print(stop, [(p.parent.name, row["state"], row.get("cacheRestored"), row.get("restoreVerified")) for p, row in journals.items()])
    assert journal["state"] == "closing" and journal[flag] is True
    for patch in ({flag: False}, {"state": "restoring"}, {"journalId": "other"}, {"schema": "other"}):
        path.write_text(json.dumps({**journal, **patch}))
        blocked = run("resume")
        assert blocked.returncode == 90 and "unfinished" in blocked.stdout, blocked.stdout
    path.write_text(json.dumps(journal))
    resumed = run("resume")
    print("resume", resumed.returncode, resumed.stdout)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
