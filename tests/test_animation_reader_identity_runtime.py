from pathlib import Path
import sys,subprocess,json,os
sys.path.insert(0,'tests')
from test_parameter_writer_runtime import SCENE, identity_sources
from test_wardrobe_avatar_identity_runtime import _public
def read_source(relative):
    ref=os.environ.get('VRCFORGE_ANIMATION_READER_GIT_REF')
    return subprocess.check_output(['git','show',f'{ref}:{relative}'],text=True,encoding='utf8') if ref else Path(relative).read_text(encoding='utf-8-sig')

def test_animation_reader_selectors_reject_ambiguous_avatar_and_fx(tmp_path):
    folder=tmp_path
    classes = [identity_sources(os.environ.get("VRCFORGE_ANIMATION_READER_GIT_REF"))]
    scan=read_source("Assets/VRCForge/Editor/Avatar/ComponentTools.cs")
    assert "AvatarAuthoringCrudCore.ResolveAvatarDescriptor(" in scan
    classes.append('static class Fx {'+_public(scan,'private static AnimatorController ResolveFxController')+'}')
    module=read_source("Assets/VRCForge/Editor/Avatar/AvatarModule.cs")
    bindings=read_source("Assets/VRCForge/Editor/AssetTools.cs")
    assert "AvatarServices.ResolveDescriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor" in module
    assert "AvatarServices.FxController = component => AvatarAuthoringCrudCore.GetFxController" in module
    assert "AvatarServices.ResolveDescriptor(avatarPath)" in bindings and "AvatarServices.FxController(descriptor)" in bindings
    shared=read_source('Assets/VRCForge/Editor/Avatar/UnityAvatarAuthoringCrud.cs')
    classes.append('static partial class AvatarAuthoringCrudCore {' + _public(shared, 'internal static AnimatorController GetFxController') + '}')
    program = 'using UnityEditor.Animations;\n' + SCENE + r'''
    namespace UnityEditor.Animations{public class RuntimeAnimatorController{} public class AnimatorController:RuntimeAnimatorController{public string name;}}
    namespace VRC.SDK3.Avatars.Components{public partial class VRCAvatarDescriptor{public enum AnimLayerType{FX} public class CustomAnimLayer{public AnimLayerType type=AnimLayerType.FX;public RuntimeAnimatorController animatorController;} public CustomAnimLayer[] baseAnimationLayers;}}
    '''+ '\n'.join(classes)+r'''
    class Probe {
     static void Run(string name,Func<string,Component> resolve,Func<Component,AnimatorController> fx,bool required){
     foreach(var item in new[]{("empty-many","",new[]{"Root/A","Root/B"}),("duplicate-leaf","Avatar",new[]{"A/Avatar","B/Avatar"}),("duplicate-full","Root/Avatar",new[]{"Root/Avatar","Root/Avatar"})}){
     Resources.Items.Clear();foreach(var p in item.Item3)Resources.Items.Add(Avatar(p));try{resolve(item.Item2);throw new Exception(name+" accepted "+item.Item1);}catch(InvalidOperationException e){if(!e.Message.Contains(item.Item1=="duplicate-leaf" ? "not found" : "ambiguous"))throw;Console.WriteLine(name+" "+item.Item1+" REJECTED");}}
     Resources.Items.Clear();var d=Avatar("Unique");Resources.Items.Add(d);((VRC.SDK3.Avatars.Components.VRCAvatarDescriptor)d).baseAnimationLayers=new[]{new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer{animatorController=new AnimatorController{name="first"}},new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer{animatorController=new AnimatorController{name="second"}}};try{fx(d);throw new Exception(name+" accepted duplicate FX");}catch(InvalidOperationException e){if(!e.Message.Contains("FX layer is ambiguous"))throw;Console.WriteLine(name+" duplicate-FX REJECTED");}
     var avatar=(VRC.SDK3.Avatars.Components.VRCAvatarDescriptor)d;
     avatar.baseAnimationLayers=new[]{avatar.baseAnimationLayers[0]};
     if(resolve("")!=d || resolve("Unique")!=d || fx(d).name!="first") throw new Exception("unique selection regressed");
     Console.WriteLine("UNIQUE_PRESERVED "+name);
     avatar.baseAnimationLayers=new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer[0];
     if(required){try{fx(d);throw new Exception("missing FX accepted");}catch(InvalidOperationException e){if(e.Message!="No FX AnimatorController found on the avatar.")throw;}}
     else if(fx(d)!=null)throw new Exception("Optional scan invented an FX controller");
     Console.WriteLine("NO_FX_PRESERVED "+name);
     }
     static int Main(){Run("scan_fx_animator",AvatarAuthoringCrudCore.ResolveAvatarDescriptor,d=>Fx.ResolveFxController((VRCAvatarDescriptor)d,true),true);Run("scan_fx_optional",AvatarAuthoringCrudCore.ResolveAvatarDescriptor,d=>Fx.ResolveFxController((VRCAvatarDescriptor)d,false),false);Run("scan_animation_bindings",AvatarAuthoringCrudCore.ResolveAvatarDescriptor,d=>AvatarAuthoringCrudCore.GetFxController((VRCAvatarDescriptor)d)??throw new InvalidOperationException("No FX AnimatorController found on the avatar."),true);return 0;}
    }
    '''
    (folder/'Program.cs').write_text(program,encoding='utf8');(folder/'probe.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>netcoreapp3.1</TargetFramework></PropertyGroup></Project>',encoding='utf8')
    r=subprocess.run(['dotnet','run','--project',str(folder/'probe.csproj'),'--nologo'],text=True,capture_output=True,timeout=45)
    assert r.returncode==0,r.stdout+r.stderr
    for reader in ("scan_fx_animator", "scan_fx_optional", "scan_animation_bindings"):
        for case in ("empty-many", "duplicate-leaf", "duplicate-full", "duplicate-FX"):
            assert f"{reader} {case} REJECTED" in r.stdout, r.stdout + r.stderr
        assert f"UNIQUE_PRESERVED {reader}" in r.stdout, r.stdout + r.stderr
        assert f"NO_FX_PRESERVED {reader}" in r.stdout, r.stdout + r.stderr
