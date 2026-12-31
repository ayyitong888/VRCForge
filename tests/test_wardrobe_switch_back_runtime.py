"""Execute the native wardrobe writer's missing-curve planner against in-memory clips."""
from test_wardrobe_scanner_runtime import ROOT, STUBS, _method, _run_probe


def test_wardrobe_writer_completes_only_unbound_activation_curves(tmp_path):
    writer = (ROOT / "Assets/VRCForge/Editor/Avatar/WardrobeOutfitWriter.cs").read_text(encoding="utf-8-sig")
    methods = _method(writer, "private static IEnumerable<string> ReadClipOnObjects")
    methods += _method(writer, "private static Dictionary<string, Dictionary<string, bool>> PlanExistingClipChanges")
    program = STUBS + "class Probe {" + methods + r"""
static void Check(bool ok,string label) { if(!ok) throw new Exception(label); }
public static void Main() {
 var changing=new AnimationClip();
 changing.toggles["Shirt1"]=new[]{new Keyframe(0,1),new Keyframe(.3f,0)};
 changing.toggles["Shirt2"]=new[]{new Keyframe(0,0),new Keyframe(.3f,1)};
 changing.toggles["Pulse"]=new[]{new Keyframe(0,0),new Keyframe(.1f,1),new Keyframe(.3f,0)};
 changing.toggles["Held"]=new[]{new Keyframe(0,0),new Keyframe(.3f,0)};
 var steady=new AnimationClip(); steady.toggles["Dress"]=new[]{new Keyframe(0,1)};
 Check(ReadClipOnObjects(changing).OrderBy(path=>path).SequenceEqual(new[]{"Pulse","Shirt1","Shirt2"}),"derive exclusions from every ON key, including those ending OFF");
 changing.name="Assets/Old.anim"; steady.name="Assets/Default.anim";
 AssetDatabase.clips.Add(changing.name,changing); AssetDatabase.clips.Add(steady.name,steady);
 var restore=new Dictionary<string,bool>{{"Dress",true},{"Shirt1",false},{"New",false}};
 var skipped=new List<object>();
 var embedded=new AnimationClip{name="Assets/Model.fbx"};
 var patches=PlanExistingClipChanges(new[]{changing,steady,embedded},restore,skipped);
 Check(skipped.Count==1 && ((dynamic)skipped[0]).clipPath==embedded.name && !patches.ContainsKey(embedded.name),
       "embedded clip is disclosed without making it a write target");
 Check(patches[steady.name].Count==2 && !patches[steady.name]["New"] && !patches[steady.name]["Shirt1"] &&
       patches[changing.name].Count==2 && patches[changing.name]["Dress"] && !patches[changing.name]["New"],
       "preserve existing author bindings and restore missing defaults in every old option");
 Check(PlanExistingClipChanges(new[]{steady},new Dictionary<string,bool>{{"Dress",false}},skipped).Count==0,
       "already bound clip is excluded from the write footprint");
 }
}
"""
    _run_probe(tmp_path, program)
