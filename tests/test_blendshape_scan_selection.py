"""Public schema and registered-handler regression for exact blendshape reads."""
from types import SimpleNamespace
import jsonschema
import pytest
from backend.host import composition as server
import backend.unity.tuning as tuning
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS

TOOL='vrcforge_scan_blendshapes'
PATH='Scene/Avatar'

@pytest.fixture
def scan(monkeypatch):
    renderers=[{'rendererPath':f'{PATH}/{name}','rendererName':name,'meshName':f'{name}Mesh',
        'blendshapes':[{'name':shape,'index':i,'currentWeight':weight,'normalizedWeight':weight/100} for i,(shape,weight) in enumerate(shapes)]}
        for name,shapes in [('Face',[('Smile',12)]),('Body',[('HideChest',100),('Breast',42)]),('bra',[('Fit',67)]),('Dress',[('Hem',8)])]]
    export={'generatedAtUtc':'fixture-time','summary':{'rendererCount':4,'blendshapeCount':5},
        'avatars':[{'avatarPath':PATH,'avatarName':'Avatar','renderers':renderers}]}
    selected=SimpleNamespace(avatar_name='Avatar',avatar_path=PATH)
    monkeypatch.setattr(tuning,'load_dashboard_settings',lambda request:SimpleNamespace())
    monkeypatch.setattr(tuning.unity_results,'load_dashboard_export_payload',lambda settings,request:(export,'unit-test',False))
    monkeypatch.setattr(tuning,'resolve_avatar_selection',lambda payload,avatar:selected)
    monkeypatch.setattr(tuning,'remember_loaded_avatar',lambda *args:None)
    monkeypatch.setattr(tuning,'serialize_selected_avatar',lambda avatar:{'avatarPath':PATH,'rendererCount':4,'blendshapeCount':5})
    def invoke(**params):
        jsonschema.validate(params,UNITY_READ_TOOL_INPUT_SCHEMAS[TOOL])
        return server.AGENT_GATEWAY._tools[TOOL].handler(params)
    return invoke,export


@pytest.mark.parametrize("playing, source", [(None, "scene_play_state_unknown"), (False, "editor_scene"), (True, "runtime")])
def test_scan_retains_observed_identity_without_inventing_author_defaults(scan, playing, source):
    invoke, export = scan
    if playing is not None:
        export["isPlaying"] = playing
    identity = {"scenePath": "Assets/Room.unity", "globalObjectId": "object-2"}
    export["avatars"][0].update(identity)
    result = invoke(avatarPath=PATH, scope="all", nonZeroOnly=True, rendererPaths=[PATH + "/Body"])
    for row in (result["selectedAvatar"], tuning.serialize_avatar_list(export)[0]):
        assert {key: row[key] for key in identity} == identity
    assert result["weightSource"] == source and result["generatedAtUtc"] == "fixture-time"
    assert "author_prefab_blendshape_defaults" not in result


def test_parameter_scan_keeps_raw_candidate_but_never_resolves_a_different_path(tmp_path, monkeypatch):
    from backend.unity import outfits
    from backend.common.values import McpResult
    raw = tmp_path / "raw.json"
    monkeypatch.setattr(outfits.unity_results, "build_dashboard_artifact_path", lambda *_: raw)
    observed = {"avatarPath": "Room/item", "scenePath": "Assets/Room.unity", "globalObjectId": "old"}
    monkeypatch.setattr(outfits, "invoke_unity_mcp", lambda *_: McpResult(
        exit_code=0, stdout="ok", stderr="", payload={"data": observed}))
    with pytest.raises(RuntimeError, match="Room/Item.*Room/item.*Assets/Room.unity.*old"):
        outfits.scan_avatar_parameters_direct(None, "Room/Item")
    assert "Room/item" in raw.read_text(encoding="utf-8-sig")
    assert outfits.scan_avatar_parameters_direct(None, "/Room/item/")["avatarPath"] == "Room/item"

def test_public_all_scope_and_exact_multiple_renderers(scan):
    invoke,export=scan
    result=invoke(avatarPath=PATH,scope='all',rendererPaths=[f'{PATH}/Body',f'{PATH}/bra',f'{PATH}/Dress'])
    assert result['filterScope']=='all'
    assert [(row['rendererName'],row['blendshapeName'],row['currentWeight']) for row in result['blendshapes']]==[
        ('Body','HideChest',100),('Body','Breast',42),('bra','Fit',67),('Dress','Hem',8)]
    assert all(row['rendererPath']==f"{PATH}/{row['rendererName']}" for row in result['blendshapes'])
    assert result['rendererPaths']==[f'{PATH}/Body',f'{PATH}/bra',f'{PATH}/Dress']
    assert [row['rendererName'] for row in result['avatars'][0]['renderers']]==['Body','bra','Dress']
    assert result['summary']=={'avatarCount':1,'rendererCount':3,'blendshapeCount':4}
    assert result['sourceSummary']=={'rendererCount':4,'blendshapeCount':5}
    assert result['summaryScope']=='selection_inventory'
    assert result['selectedAvatar']['scope']=='renderer_selection_inventory'
    assert result['selectedAvatar']['rendererCount']==3
    assert result['selectedAvatar']['blendshapeCount']==4
    assert result['sourceSelectedAvatar']['scope']=='avatar_inventory'
    assert result['sourceSelectedAvatar']['rendererCount']==4
    assert result['sourceSelectedAvatar']['blendshapeCount']==5
    assert len(export['avatars'][0]['renderers'])==4, 'Do not mutate cached export'

def test_default_face_preserves_original_inventory(scan):
    invoke,export=scan
    result=invoke(avatarPath=PATH)
    assert result['filterScope']=='face'
    assert [row['blendshapeName'] for row in result['blendshapes']]==['Smile']
    assert result['avatars']==export['avatars']

def test_all_without_renderer_filter_returns_every_shape(scan):
    result=scan[0](scope='all')
    assert len(result['blendshapes'])==5

def test_exact_shape_names_intersect_renderer_selection_and_scope(scan):
    invoke, export = scan
    result = invoke(avatarPath=PATH, scope='all', rendererPaths=[f'{PATH}/Body'],
                    blendshapeNames=['Breast', 'Smile'])
    assert result['blendshapeNames'] == ['Breast', 'Smile']
    assert result['matchStatus'] == 'matched'
    assert [(row['blendshapeName'], row['currentWeight']) for row in result['blendshapes']] == [('Breast', 42)]
    assert [shape['name'] for shape in result['avatars'][0]['renderers'][0]['blendshapes']] == ['Breast']
    assert result['summary'] == {'avatarCount': 1, 'rendererCount': 1, 'blendshapeCount': 1}
    assert result['sourceSelectedAvatar']['blendshapeCount'] == 5
    assert len(export['avatars'][0]['renderers'][1]['blendshapes']) == 2

    for params in ({'scope': 'all', 'blendshapeNames': ['breast']},
                   {'scope': 'face', 'blendshapeNames': ['Breast']}):
        no_match = invoke(avatarPath=PATH, **params)
        assert no_match['matchStatus'] == 'no_matches'
        assert no_match['blendshapes'] == []
        assert no_match['avatars'][0]['renderers'] == []
        assert no_match['summary']['blendshapeCount'] == 0

def test_static_face_scope_separates_expression_tracking_and_unknown(scan):
    invoke,export=scan
    renderer=export['avatars'][0]['renderers'][0]
    renderer['blendshapes']=[
        {'name':'----------FACEOPTION----------','index':0,'currentWeight':0,'normalizedWeight':0},
        {'name':'jaw_wide','index':1,'currentWeight':0,'normalizedWeight':0},
        {'name':'custom_cheek','index':2,'currentWeight':0,'normalizedWeight':0},
        {'name':'----------Expression----------','index':3,'currentWeight':0,'normalizedWeight':0},
        {'name':'smile','index':4,'currentWeight':0,'normalizedWeight':0},
        {'name':'vrc.v_aa','index':5,'currentWeight':0,'normalizedWeight':0},
    ]
    original=[dict(shape) for shape in renderer['blendshapes']]

    result=invoke(avatarPath=PATH,scope='face_static',rendererPaths=[f'{PATH}/Face'])

    assert [row['blendshapeName'] for row in result['blendshapes']]==['jaw_wide']
    assert result['blendshapes'][0]['usageCategory']=='static_shape'
    assert result['blendshapes'][0]['authorSection']=='FACEOPTION'
    assert result['blendshapes'][0]['classificationSource']=='author_section_and_blendshape_name'
    assert result['blendshapes'][0]['classificationConfidence']=='medium'
    assert [row['blendshapeName'] for row in result['unknownBlendshapes']]==['custom_cheek']
    assert result['classificationSummary']=={'static_shape':1,'expression':1,'tracking':1,'unknown':1}
    assert [shape['name'] for shape in result['avatars'][0]['renderers'][0]['blendshapes']]==['jaw_wide']
    assert [shape['name'] for shape in renderer['blendshapes']]==[shape['name'] for shape in original]

    selected = invoke(avatarPath=PATH, scope='face_static', blendshapeNames=['jaw_wide'])
    assert [row['blendshapeName'] for row in selected['blendshapes']] == ['jaw_wide']
    assert selected['blendshapes'][0]['authorSection'] == 'FACEOPTION'
    assert selected['unknownBlendshapes'] == []

def test_static_face_unknown_preview_is_bounded(scan):
    invoke,export=scan
    renderer=export['avatars'][0]['renderers'][0]
    renderer['blendshapes']=[
        {'name':f'custom_cheek_{i}','index':i,'currentWeight':0,'normalizedWeight':0}
        for i in range(12)
    ]
    result=invoke(avatarPath=PATH,scope='face_static')
    assert result['blendshapes']==[]
    assert len(result['unknownBlendshapes'])==10
    assert result['unknownPreview']=={
        'total':12,'returned':10,'hasMore':True,'nextRequest':{'scope':'face_unknown'}
    }
    full=invoke(avatarPath=PATH,scope='face_unknown')
    assert len(full['blendshapes'])==12
    assert len(full['unknownBlendshapes'])==12
    assert full['unknownPreview']=={
        'total':12,'returned':12,'hasMore':False,'nextRequest':None
    }

def test_unknown_face_scope_is_an_explicit_review_surface(scan):
    invoke,export=scan
    renderer=export['avatars'][0]['renderers'][0]
    renderer['blendshapes']=[{'name':'custom_cheek','index':0,'currentWeight':0,'normalizedWeight':0}]
    result=invoke(avatarPath=PATH,scope='face_unknown')
    assert [row['blendshapeName'] for row in result['blendshapes']]==['custom_cheek']
    assert result['blendshapes'][0]['usageCategory']=='unknown'
    assert result['classificationSummary']['unknown']==1
    assert 'classificationSummary' in result

def test_exact_selection_retains_explicit_face_filter(scan):
    result=scan[0](scope='face',rendererPaths=[f'{PATH}/Body'])
    assert result['blendshapes']==[]
    assert result['summary']=={'avatarCount':1,'rendererCount':1,'blendshapeCount':2}
    assert result['summaryScope']=='selection_inventory'
    assert result['filterNote']=='Face-related blendshapes are shown; this includes expression controls and is not a static sculpt filter.'

def test_mixed_renderer_inventory_preserves_matches(scan):
    invoke, export = scan
    avatar = export["avatars"][0]
    avatar["excludedRenderers"] = [
        {"rendererPath": "Shoes", "status": "no_blendshapes"},
        {"rendererPath": "MissingMesh", "status": "not_exported"},
    ]
    result = invoke(scope="all", rendererPaths=["Shoes", "MissingMesh", "Absent", f"{PATH}/Body"])
    assert [row["status"] for row in result["rendererIssues"]] == ["no_blendshapes", "not_exported", "not_found"]
    assert len(result["blendshapes"]) == 2
    assert result["summary"]["rendererCount"] == 1


def test_unknown_renderer_reports_real_candidates_and_can_be_corrected(scan):
    invoke, export = scan
    renderers = export['avatars'][0]['renderers']
    renderers[0]['rendererPath'] = f'{PATH}/Outfit/Outer'
    export['avatars'].append({'avatarPath': 'OtherAvatar', 'renderers': [
        {'rendererPath': 'OtherAvatar/Outfit/Pants'},
    ]})
    result = invoke(scope='all', rendererPaths=[f'{PATH}/Outfit/Pants'])
    assert not result["blendshapes"]
    issue, = result["rendererIssues"]
    assert issue["status"] == "not_exported"  # No complete inventory from this export.
    assert f'{PATH}/Outfit/Outer' in issue["suggestions"]
    assert 'OtherAvatar' not in str(issue)
    corrected = invoke(scope='all', rendererPaths=[f'{PATH}/Outfit/Outer'])
    assert corrected['rendererPaths'] == [f'{PATH}/Outfit/Outer']
    assert len(renderers) == 4

@pytest.mark.parametrize('params',[{'scope':'body'},{'rendererPaths':[]},{'rendererPaths':['x','x']},
    {'rendererPaths':['']},{'rendererPaths':[' ']},{'rendererPaths':[42]},
    {'rendererPaths':[str(i) for i in range(33)]},{'filterScope':'all'},
    {'blendshapeNames': []}, {'blendshapeNames': ['Smile', 'Smile']}, {'blendshapeNames': [' ']},
    {'blendshapeNames': [42]}, {'blendshapeNames': [str(i) for i in range(33)]}])
def test_public_invalid_selection_rejected(params):
    with pytest.raises(jsonschema.ValidationError):jsonschema.validate(params,UNITY_READ_TOOL_INPUT_SCHEMAS[TOOL])
