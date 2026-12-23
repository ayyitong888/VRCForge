from pathlib import Path
import sys,subprocess,json,os
sys.path.insert(0,'tests')
from test_wardrobe_avatar_identity_runtime import _extract,_public
def read_source(relative):
    ref=os.environ.get('VRCFORGE_ANIMATION_READER_GIT_REF')
    return subprocess.check_output(['git','show',f'{ref}:{relative}'],text=True,encoding='utf8') if ref else Path(relative).read_text(encoding='utf-8-sig')

def test_animation_reader_selectors_reject_ambiguous_avatar_and_fx(tmp_path):
    folder=tmp_path
    component = read_source("Assets/VRCForge/Editor/Generic/UnityComponentCrud.cs")
    classes = ["static class ComponentCrudCore {" + _extract(component, "internal static string NormalizePath") + "}"]
    for name,file in [('Fx','Avatar/ComponentTools.cs')]:
     source=read_source('Assets/VRCForge/Editor/'+file)
     methods=[_public(source,'private static '+sig) for sig in ['Component ResolveAvatarDescriptor','AnimatorController ResolveFxController','Type FindType','bool IsSceneObject','string GetTransformPath','string NormalizePath','object GetMemberValue']]
     classes.append('static class '+name+' {'+'\n'.join(methods)+'}')
    module=read_source("Assets/VRCForge/Editor/Avatar/AvatarModule.cs")
    bindings=read_source("Assets/VRCForge/Editor/AssetTools.cs")
    assert "AvatarServices.ResolveDescriptor = AvatarAuthoringCrudCore.ResolveAvatarDescriptor" in module
    assert "AvatarServices.FxController = component => AvatarAuthoringCrudCore.GetFxController" in module
    assert "AvatarServices.ResolveDescriptor(avatarPath)" in bindings and "AvatarServices.FxController(descriptor)" in bindings
    shared=read_source('Assets/VRCForge/Editor/Avatar/UnityAvatarAuthoringCrud.cs')
    classes.append('static class AvatarAuthoringCrudCore {'+'\n'.join(_public(shared,'internal static '+sig) for sig in ['VRC.SDK3.Avatars.Components.VRCAvatarDescriptor ResolveAvatarDescriptor'.replace('VRC.SDK3.Avatars.Components.',''),'string GetTransformPath','string NormalizePath','AnimatorController GetFxController'])+'}')
    program=r'''using VRC.SDK3.Avatars.Components;
    using System;using System.Collections;using System.Collections.Generic;using System.Linq;using System.Globalization;
    using UnityEngine;using UnityEditor;using UnityEditor.Animations;
    namespace UnityEngine {
     public class Object{} public class Scene{public bool isLoaded=true;public bool IsValid()=>true;}
     public class GameObject:Object{public Scene scene=new Scene();public string name;}
     public class Transform:Object{public string name;public Transform parent;}
     public class Component:Object{public GameObject gameObject;public Transform transform;public string name=>gameObject.name;}
     public static class Resources{public static List<Component> Items=new List<Component>();public static T[] FindObjectsOfTypeAll<T>()=>Items.OfType<T>().ToArray();public static Object[] FindObjectsOfTypeAll(Type type)=>Items.Where(type.IsInstanceOfType).Cast<Object>().ToArray();}
    }
    namespace UnityEditor {public static class EditorUtility{public static bool IsPersistent(object item)=>false;}}
    namespace UnityEditor.Animations{public class RuntimeAnimatorController{} public class AnimatorController:RuntimeAnimatorController{public string name;}}
    namespace VRC.SDK3.Avatars.Components{public class VRCAvatarDescriptor:Component{public enum AnimLayerType{FX} public class CustomAnimLayer{public AnimLayerType type=AnimLayerType.FX;public RuntimeAnimatorController animatorController;} public CustomAnimLayer[] baseAnimationLayers;}}
    '''+ '\n'.join(classes)+r'''
    class Probe {
     static Component Avatar(string path){Transform t=null;foreach(var part in path.Split('/')) t=new Transform{name=part,parent=t};var d=new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor{transform=t,gameObject=new GameObject{name=t.name}};Resources.Items.Add(d);return d;}
     static void Run(string name,Func<string,Component> resolve,Func<Component,AnimatorController> fx,bool required){
     foreach(var item in new[]{("empty-many","",new[]{"Root/A","Root/B"}),("duplicate-leaf","Avatar",new[]{"A/Avatar","B/Avatar"}),("duplicate-full","Root/Avatar",new[]{"Root/Avatar","Root/Avatar"})}){
     Resources.Items.Clear();foreach(var p in item.Item3)Avatar(p);try{resolve(item.Item2);throw new Exception(name+" accepted "+item.Item1);}catch(InvalidOperationException e){if(!e.Message.Contains("ambiguous"))throw;Console.WriteLine(name+" "+item.Item1+" REJECTED");}}
     Resources.Items.Clear();var d=Avatar("Unique");((VRC.SDK3.Avatars.Components.VRCAvatarDescriptor)d).baseAnimationLayers=new[]{new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer{animatorController=new AnimatorController{name="first"}},new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer{animatorController=new AnimatorController{name="second"}}};try{fx(d);throw new Exception(name+" accepted duplicate FX");}catch(InvalidOperationException e){if(!e.Message.Contains("FX layer is ambiguous"))throw;Console.WriteLine(name+" duplicate-FX REJECTED");}
     var avatar=(VRC.SDK3.Avatars.Components.VRCAvatarDescriptor)d;
     avatar.baseAnimationLayers=new[]{avatar.baseAnimationLayers[0]};
     if(resolve("")!=d || resolve("Unique")!=d || fx(d).name!="first") throw new Exception("unique selection regressed");
     Console.WriteLine("UNIQUE_PRESERVED "+name);
     avatar.baseAnimationLayers=new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer[0];
     if(required){try{fx(d);throw new Exception("missing FX accepted");}catch(InvalidOperationException e){if(e.Message!="No FX AnimatorController found on the avatar.")throw;}}
     else if(fx(d)!=null)throw new Exception("Optional scan invented an FX controller");
     Console.WriteLine("NO_FX_PRESERVED "+name);
     }
     static int Main(){Run("scan_fx_animator",Fx.ResolveAvatarDescriptor,d=>Fx.ResolveFxController(d,true),true);Run("scan_fx_optional",Fx.ResolveAvatarDescriptor,d=>Fx.ResolveFxController(d,false),false);Run("scan_animation_bindings",AvatarAuthoringCrudCore.ResolveAvatarDescriptor,d=>AvatarAuthoringCrudCore.GetFxController((VRCAvatarDescriptor)d)??throw new InvalidOperationException("No FX AnimatorController found on the avatar."),true);return 0;}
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
