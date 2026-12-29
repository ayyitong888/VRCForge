"""Production wardrobe-specific layer/state identity regression; no Unity writes."""
from pathlib import Path
import sys,os,json,subprocess
sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_wardrobe_scanner_runtime import STUBS,_method

def test_outfit_part_layer_state_identity(tmp_path):
    root=Path(__file__).resolve().parents[1];ref=os.environ.get('VRCFORGE_OUTFIT_SELECTION_GIT_REF');s=subprocess.check_output(['git','show',ref+':Assets/VRCForge/Editor/Avatar/WardrobeOutfitPartWriter.cs'],cwd=root,text=True) if ref else (root/'Assets/VRCForge/Editor/Avatar/WardrobeOutfitPartWriter.cs').read_text(encoding='utf-8-sig')
    selected='\n'.join(_method(s,x) for x in ['private static int FindWardrobeLayerIndex','private static bool LayerHasEquals','private static void CollectStatesByName'])
    program=STUBS+'class AnimatorController {public AnimatorControllerLayer[] layers;} class AnimatorControllerLayer {public AnimatorStateMachine stateMachine;} class Probe {'+selected+r'''
    static bool Reject(Action a){try{a();return false;}catch(InvalidOperationException){return true;}}
    public static void Main(){var first=new AnimatorState{name="Same"};var second=new AnimatorState{name="Same"};var m1=new AnimatorStateMachine{states=new[]{new ChildAnimatorState{state=first}},anyStateTransitions=new[]{new AnimatorStateTransition{destinationState=first,conditions=new[]{new AnimatorCondition{mode=AnimatorConditionMode.Equals,parameter="Clothes",threshold=1}}}}};var m2=new AnimatorStateMachine{states=new[]{new ChildAnimatorState{state=second}},anyStateTransitions=m1.anyStateTransitions};var controller=new AnimatorController{layers=new[]{new AnimatorControllerLayer{stateMachine=m1},new AnimatorControllerLayer{stateMachine=m2}}};if(!Reject(()=>FindWardrobeLayerIndex(controller,"Clothes")))throw new Exception("ambiguous wardrobe layer accepted");controller.layers=new[]{controller.layers[1]};if(FindWardrobeLayerIndex(controller,"Clothes")!=0||FindWardrobeLayerIndex(controller,"Other")!=-1)throw new Exception("unique/missing layer regressed");m1.stateMachines=new[]{new ChildAnimatorStateMachine{stateMachine=m2}};var states=new Dictionary<string,AnimatorState>();if(!Reject(()=>CollectStatesByName(m1,states)))throw new Exception("duplicate state names accepted");second.name="Unique";states.Clear();CollectStatesByName(m1,states);if(states.Count!=2||states["Unique"]!=second)throw new Exception("unique nested state regressed");CollectStatesByName(m1,states);if(states.Count!=2)throw new Exception("same instance revisit regressed");Console.WriteLine("PASS ambiguous layer/state rejected; unique/missing layer, unique nested state, same instance revisit preserved");}}
    
    '''
    p=tmp_path/'selection';p.mkdir(exist_ok=True);cs=p/'Probe.cs';cs.write_text(program);base=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'dotnet';c=sorted((base/'sdk').glob('*/Roslyn/bincore/csc.dll'))[-1];refs=sorted((base/'packs/Microsoft.NETCore.App.Ref').glob('*/ref/netcoreapp3.1'))[-1];dll=p/'Probe.dll';r=subprocess.run(['dotnet',str(c),'-nologo','-target:exe','-nostdlib+',f'-out:{dll}']+[f'-r:{x}' for x in refs.glob('*.dll')]+[str(cs)],capture_output=True,text=True);print(r.stdout,r.stderr);assert r.returncode==0
    (p/'Probe.runtimeconfig.json').write_text(json.dumps({'runtimeOptions':{'tfm':'netcoreapp3.1','framework':{'name':'Microsoft.NETCore.App','version':'3.1.0'}}}));r=subprocess.run(['dotnet',str(dll)],capture_output=True,text=True);print(r.stdout,r.stderr);assert r.returncode==0


def test_setup_avatar_identity(tmp_path):
    from test_constraint_conversion_scope_runtime import run
    from test_curve_fx_authoring_runtime_contract import method
    from test_parameter_writer_runtime import SCENE, SELECTION_CASES, editor_source, identity_sources

    ref = os.environ.get('VRCFORGE_OUTFIT_SELECTION_GIT_REF')
    source = editor_source('Avatar/SetupOutfitTool.cs', ref)
    methods = '\n'.join(method(source, 'private static ' + name) for name in (
        'Component ResolveAvatarDescriptor', 'Type FindType', 'bool IsSceneComponent',
        'string GetTransformPath', 'Transform ResolveOutfitTransform',
    ))
    run(tmp_path, SCENE + identity_sources(ref) + SELECTION_CASES + 'class Setup {' + methods + r'''
    static void RejectOutfit(Transform root, string path) {
        try { ResolveOutfitTransform(root, path); }
        catch (ArgumentException) { return; }
        throw new Exception("Inexact or ambiguous outfit accepted");
    }
    static void Main() {
        Selection.Check(ResolveAvatarDescriptor);
        foreach (var path in new[] {"One/A", "One/Avatar", "Root/Avatar"}) {
            var avatar = Avatar(path);
            Resources.Items = new List<VRCAvatarDescriptor> { avatar };
            if (ResolveAvatarDescriptor("") != avatar || ResolveAvatarDescriptor(path) != avatar)
                throw new Exception("Unique avatar regressed");
        }
        var root = Resources.Items.Single().transform;
        var outfit = Add("Outfit", root);
        if (ResolveOutfitTransform(root, "Outfit") != outfit ||
            ResolveOutfitTransform(root, "Root/Avatar/Outfit") != outfit)
            throw new Exception("Relative or full outfit selection changed");
        RejectOutfit(root, "outfit");
        Add("Outfit", root);
        RejectOutfit(root, "Outfit");
        var spaced = Add("Part ", root);
        Add("Part", root);
        if (ResolveOutfitTransform(root, "Part ") != spaced)
            throw new Exception("Outfit path selected the unspaced sibling");
    }
}
''')
