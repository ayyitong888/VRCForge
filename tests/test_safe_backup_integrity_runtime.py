"""Production restore class with Unity/path-boundary doubles, real file I/O."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
LONG_ASSET = "Assets/FacialTracking_AvatarXX/Animation/Binary/Animator_cf600331d188874428d4edc2927781cc/v2BrowInnerUp_False_0_Positive_cf600331d188874428d4edc2927781cc.anim"


@pytest.mark.parametrize('damaged', [False, True])
def test_restore_rejects_damaged_backup_before_writing(tmp_path, damaged, failure_mode=None, long_flat=False, external_backup=None):
    source = (ROOT / 'Assets/VRCForge/Editor/PrefabTools.cs').read_text(encoding='utf-8')
    stubs = r'''
namespace UnityEngine {public static class Application {public static string dataPath;}}
namespace UnityEditor {public static class AssetDatabase {public static System.Action OnRefresh;public static void Refresh(){OnRefresh?.Invoke();}}}
namespace VRCForge.Core.MCP {
class VRCForgeInputAttribute:System.Attribute {public VRCForgeInputAttribute(string text){} public bool IsRequired{get;set;}}
}
namespace VRCForge.Editor {
class VRCForgeOutputPathGuard {public static string ResolveManagedProjectPath(string path,string fallback,string scope,string label)=>System.IO.Path.GetFullPath(System.IO.Path.Combine(System.IO.Directory.GetParent(UnityEngine.Application.dataPath).FullName,string.IsNullOrWhiteSpace(path)?fallback:path));}
class VRCForgeToolResult { public static object FailedWithException(string code,string message,System.Exception exception,object payload=null)=>FailedWithCode(code,message,payload); public static object FailedWithException(string message,System.Exception exception,object payload=null)=>Failed(message,payload); public bool Success;public string Message;public object Payload;public static object Completed(string m,object p)=>new VRCForgeToolResult{Success=true,Message=m,Payload=p};public static object Failed(string m,object p=null)=>new VRCForgeToolResult{Success=false,Message=m,Payload=p};public static object FailedWithCode(string c,string m,object p=null)=>Failed(m,p);}
class Probe {
static string Hash(byte[] bytes){using(var h=System.Security.Cryptography.SHA256.Create())return System.BitConverter.ToString(h.ComputeHash(bytes)).Replace("-","").ToLowerInvariant();}
static void Main(string[] args){
var root=args[0];var damaged=args[1]=="True";UnityEngine.Application.dataPath=System.IO.Path.Combine(root,"Assets");System.IO.Directory.CreateDirectory(UnityEngine.Application.dataPath);
var target=System.IO.Path.Combine(root,"Assets/file.asset");var original=System.Text.Encoding.UTF8.GetBytes("original");System.IO.File.WriteAllBytes(target,original);
var backup=System.IO.Path.Combine(root,"Library/VRCForge/Backups/test");System.IO.Directory.CreateDirectory(backup);
System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"file.asset"),damaged?"damaged":"original");
var manifest=Newtonsoft.Json.Linq.JObject.FromObject(new{type="vrcforge_safe_backup",backup_id="test",project_identity=new{project_root_hash=Hash(System.Text.Encoding.UTF8.GetBytes(root.Replace("\\","/").ToLowerInvariant()))},files=new[]{new{project_relative_path="Assets/file.asset",backup_relative_path="file.asset",sha256=Hash(original)}}});
System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"backup.json"),manifest.ToString());
foreach(var confirm in new[]{false,true}){
var r=(VRCForgeToolResult)PrefabTools.HandleCommand(Newtonsoft.Json.Linq.JObject.FromObject(new{backupPath=backup,preview=!confirm,refreshAssets=false}));
if(r.Success==damaged)throw new System.Exception("wrong integrity outcome: "+r.Message);
if(System.IO.File.ReadAllText(target)!="original")throw new System.Exception("restore corrupted target");
}
}}
}
'''
    if long_flat:
        stubs = stubs.replace(
            'var target=System.IO.Path.Combine(root,"Assets/file.asset");var original=System.Text.Encoding.UTF8.GetBytes("original");System.IO.File.WriteAllBytes(target,original);',
            'var target=System.IO.Path.Combine(root,@"' + LONG_ASSET.replace('/', '\\') + '");System.IO.Directory.CreateDirectory(System.IO.Path.GetDirectoryName(target));var original=System.Text.Encoding.UTF8.GetBytes("original-long-animation");System.IO.File.WriteAllBytes(target,original);',
        )
    if external_backup:
        stubs = stubs.replace(
            'var target=System.IO.Path.Combine(root,@"' + LONG_ASSET.replace('/', '\\') + '");System.IO.Directory.CreateDirectory(System.IO.Path.GetDirectoryName(target));var original=System.Text.Encoding.UTF8.GetBytes("original-long-animation");System.IO.File.WriteAllBytes(target,original);',
            'var target=System.IO.Path.Combine(root,@"' + LONG_ASSET.replace('/', '\\') + '");var original=System.Text.Encoding.UTF8.GetBytes("animation-data");',
        )
        start = stubs.index('var backup=System.IO.Path.Combine(root,"Library/VRCForge/Backups/test");')
        end = stubs.index('foreach(var confirm', start)
        stubs = stubs[:start] + 'var backup=args[2];\n' + stubs[end:]
        stubs = stubs.replace('System.IO.File.WriteAllText(target,"mutated-after-backup");', '')
        stubs = stubs.replace(
            'preview=!confirm,refreshAssets=false',
            'preview=!confirm,refreshAssets=false,allowOverwriteChanged=true',
        ).replace('!="original-long-animation"', '!="animation-data"')
        stubs = stubs.replace(
            'System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"file.asset"),damaged?"damaged":"original");',
            'System.IO.Directory.CreateDirectory(System.IO.Path.Combine(backup,"files"));System.IO.File.WriteAllBytes(System.IO.Path.Combine(backup,"files/00000000"),damaged?System.Text.Encoding.UTF8.GetBytes("damaged"):original);',
        )
        stubs = stubs.replace(
            'project_relative_path="Assets/file.asset",backup_relative_path="file.asset"',
            'project_relative_path=@"' + LONG_ASSET.replace('/', '\\') + '",backup_relative_path="files/00000000"',
        )
        stubs = stubs.replace(
            'foreach(var confirm in new[]{false,true}){',
            'System.IO.File.WriteAllText(target,"mutated-after-backup");foreach(var confirm in new[]{false,true}){',
        ).replace(
            'if(System.IO.File.ReadAllText(target)!="original")throw new System.Exception("restore corrupted target");',
            'if(confirm && System.IO.File.ReadAllText(target)!="animation-data")throw new System.Exception("production restore did not read flat backup path");',
        )
    if failure_mode == 'locked':
        stubs = stubs.replace('damaged?"damaged":"original"', '"replacement"')
        stubs = stubs.replace('sha256=Hash(original)}}', 'sha256=Hash(System.Text.Encoding.UTF8.GetBytes("replacement"))}}')
        stubs = stubs.replace('System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"backup.json"),manifest.ToString());', r'''
var second=System.IO.Path.Combine(root,"Assets/second.asset");System.IO.File.WriteAllText(second,"second-original");
System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"second.asset"),"second-replacement");
((Newtonsoft.Json.Linq.JArray)manifest["files"]).Add(Newtonsoft.Json.Linq.JObject.FromObject(new{project_relative_path="Assets/second.asset",backup_relative_path="second.asset",sha256=Hash(System.Text.Encoding.UTF8.GetBytes("second-replacement"))}));
System.IO.File.WriteAllText(System.IO.Path.Combine(backup,"backup.json"),manifest.ToString());
using var locked=new System.IO.FileStream(second,System.IO.FileMode.Open,System.IO.FileAccess.Read,System.IO.FileShare.Read);
''')
        stubs = stubs.replace('new[]{false,true}', 'new[]{true}')
        stubs = stubs.replace('preview=!confirm,refreshAssets=false', 'preview=!confirm,refreshAssets=false,allowOverwriteChanged=true')
        stubs = stubs.replace('if(r.Success==damaged)', 'if(r.Success)')
        stubs = stubs.replace('if(System.IO.File.ReadAllText(target)', 'if(Newtonsoft.Json.Linq.JObject.FromObject(r.Payload).Value<string>("commitState")!="rolled_back")throw new System.Exception("missing verified rollback receipt");\nif(System.IO.File.ReadAllText(target)')
        stubs = stubs.replace('if(System.IO.File.ReadAllText(target)!="original")', 'if(System.IO.Directory.GetDirectories(backup,".restore-*").Length!=0 || System.IO.File.ReadAllText(second)!="second-original" || System.IO.File.ReadAllText(target)!="original")')
    if failure_mode == 'foreign_after_refresh':
        start = stubs.index('foreach(var confirm')
        end = stubs.index('\n}}', start)
        stubs = stubs[:start] + r'''
System.IO.File.Delete(target);
UnityEditor.AssetDatabase.OnRefresh = () => {
    if (System.IO.File.ReadAllText(target) != "original") throw new System.Exception("fixture did not observe restored bytes");
    System.IO.File.WriteAllText(target, "foreign concurrent write");
    throw new System.IO.IOException("synthetic native refresh failure");
};
var result = (VRCForgeToolResult)PrefabTools.HandleCommand(Newtonsoft.Json.Linq.JObject.FromObject(new {backupPath=backup,preview=false,refreshAssets=true}));
if (result.Success) throw new System.Exception("refresh failure was not reported");
if (!System.IO.File.Exists(target) || System.IO.File.ReadAllText(target) != "foreign concurrent write")
    throw new System.Exception("Rollback deleted foreign bytes written after our copy");
var payload = Newtonsoft.Json.Linq.JObject.FromObject(result.Payload);
if (payload.Value<string>("commitState") == "rolled_back") throw new System.Exception("rollback incorrectly claimed completion");
''' + stubs[end:]
    base = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'dotnet'
    compiler = sorted((base / 'sdk').glob('*/Roslyn/bincore/csc.dll'))[-1]
    refs = sorted((base / 'packs/Microsoft.NETCore.App.Ref').glob('*/ref/netcoreapp3.1'))[-1]
    newtonsoft = compiler.parents[2] / 'Newtonsoft.Json.dll'
    dotnet = shutil.which('dotnet')
    (tmp_path / 'Probe.cs').write_text(source + stubs, encoding='utf-8')
    dll = tmp_path / 'Probe.dll'
    command = [dotnet, str(compiler), '-nologo', '-target:exe', '-nostdlib+', f'-out:{dll}', f'-r:{newtonsoft}'] + [f'-r:{p}' for p in refs.glob('*.dll')] + [str(tmp_path / 'Probe.cs'), str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs")]
    built = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stdout + built.stderr
    shutil.copy2(newtonsoft, tmp_path / 'Newtonsoft.Json.dll')
    (tmp_path / 'Probe.runtimeconfig.json').write_text(json.dumps({'runtimeOptions': {'tfm': 'netcoreapp3.1', 'framework': {'name': 'Microsoft.NETCore.App', 'version': '3.1.0'}}}), encoding='utf-8')
    ran = subprocess.run([dotnet, str(dll), str(tmp_path), str(damaged), str(external_backup or "")], capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_later_os_write_failure_restores_earlier_file(tmp_path):
    test_restore_rejects_damaged_backup_before_writing(tmp_path, False, failure_mode='locked')


def test_restore_failure_preserves_foreign_write_at_new_target(tmp_path):
    test_restore_rejects_damaged_backup_before_writing(tmp_path, False, failure_mode='foreign_after_refresh')
