"""Read-only per-ship Elite Dangerous HUD ROI calibration evidence.
Separate from motion alignment calibration and production OCR settings. No live
capture, no game input, no settings write, no controller authorization.
"""
from __future__ import annotations
import argparse,hashlib,json,math,re,xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from PIL import Image

ROOT=Path(__file__).resolve().parent
PROFILE_FILE=ROOT/'ship-hud-profiles.json'
ROLES={'compass','target','radar','dock_station','dock_menu','dock_services','warning'}
MAX_FILE=64*1024
HEX=re.compile(r'^[0-9a-f]{64}$')
FRAMENAME=re.compile(r'^hud-diagnostic-[a-f0-9]{32}\.png$')
LAYOUT_KEYS={'width','height','fov','fullscreen','stereoscopic','gamma','disable_gui_effects','disable_camera_shake','head_bob','aa','ssaa','resolution_setting','upscaling_quality','gui_colour_quality','override_sha256','language'}


def require(ok,message):
    if not ok:raise ValueError(message)


def sha(buf):return hashlib.sha256(buf).hexdigest()


def canonical(obj):return json.dumps(obj,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()


def load_xml(p):
    data=p.read_bytes();require(len(data)<=MAX_FILE,'graphics config too large')
    # These are local config files, no external DTD/entity should appear.
    require(b'<!DOCTYPE' not in data.upper() and b'<!ENTITY' not in data.upper(),'unsupported XML declaration')
    return ET.fromstring(data),data


def field(root,name):
    values=root.findall(name);require(len(values)==1 and values[0].text is not None,'missing or duplicate '+name)
    return values[0].text.strip()


def read_graphics_layout(directory,language):
    """Explicit read-only snapshot of relevant on-disk graphics fields.
    Caller independently proves actual saved client dimensions and active ship.
    Texture quality/FPS may change without reusing a different FOV/AA/HUD palette;
    fresh visual verification is still necessary when visual quality changes.
    """
    p=Path(directory);settings,_=load_xml(p/'Settings.xml');display,_=load_xml(p/'DisplaySettings.xml');custom,_=load_xml(p/'Custom.4.5.fxcfg');_,override=load_xml(p/'GraphicsConfigurationOverride.xml')
    require(field(settings,'PresetName')=='Custom' and custom.attrib.get('PresetName')=='Custom','active custom profile not recorded')
    out=dict(width=int(field(display,'ScreenWidth')),height=int(field(display,'ScreenHeight')),fov=field(settings,'FOV'),fullscreen=field(display,'FullScreen'),stereoscopic=field(settings,'StereoscopicMode'),gamma=field(settings,'GammaOffset'),disable_gui_effects=field(settings,'DisableGuiEffects'),disable_camera_shake=field(settings,'DisableCameraShake'),head_bob=field(settings,'HeadBobScale'),aa=field(custom,'AAMode'),ssaa=field(custom,'SSAAMultiplier'),resolution_setting=field(custom,'ResolutionSetting'),upscaling_quality=field(custom,'UpscalingQuality'),gui_colour_quality=field(custom,'GUIColourQuality'),override_sha256=sha(override),language=language)
    validate_layout(out);return out


def validate_layout(layout):
    require(isinstance(layout,dict) and set(layout)==LAYOUT_KEYS,'layout evidence fields missing/extra')
    require(type(layout['width']) is int and type(layout['height']) is int and 320<=layout['width']<=7680 and 240<=layout['height']<=4320,'unsupported frame geometry')
    for key in ('fov','gamma','head_bob','ssaa'):
        require(isinstance(layout[key],str),'exact decimal layout value required')
        n=float(layout[key]);require(math.isfinite(n),'nonfinite layout value')
    require(0<float(layout['fov'])<180 and float(layout['ssaa'])>0,'invalid FOV/render scale')
    for key in ('fullscreen','stereoscopic','aa','resolution_setting','upscaling_quality','gui_colour_quality'):
        require(isinstance(layout[key],str) and layout[key].isdigit(),'invalid exact layout enum')
    for key in ('disable_gui_effects','disable_camera_shake'):
        require(layout[key] in ('true','false'),'invalid configured Boolean')
    require(isinstance(layout['override_sha256'],str) and HEX.fullmatch(layout['override_sha256']),'missing HUD override digest')
    require(isinstance(layout['language'],str) and 1<=len(layout['language'])<=30,'missing locale')
    return layout


def ship_key(ship):
    require(isinstance(ship,dict) and set(ship)=={'type','id','ident'},'ship evidence fields')
    require(isinstance(ship['type'],str) and 1<=len(ship['type'])<=80 and ship['type']==ship['type'].casefold(),'exact game ship type')
    require(type(ship['id']) is int and ship['id']>=0,'exact ship ID required')
    require(isinstance(ship['ident'],str) and 1<=len(ship['ident'])<=32,'exact ship identification required')
    return ship['type'],ship['id'],ship['ident']


def layout_id(layout):return sha(canonical(validate_layout(layout)))


def profile_id(ship,layout):return sha(canonical([ship_key(ship),layout_id(layout)]))


def rect(value,width,height):
    require(isinstance(value,(tuple,list)) and len(value)==4 and all(type(x) is int for x in value),'exact pixel rectangle required')
    l,t,r,b=value;require(0<=l<r<=width and 0<=t<b<=height,'ROI outside native frame')
    return tuple(value)


def contains(outer,inner,margin=0):
    return outer[0]+margin<=inner[0] and outer[1]+margin<=inner[1] and outer[2]-margin>=inner[2] and outer[3]-margin>=inner[3]


def select_profile(root,ship,layout):
    """Match exact ship and exact layout. Never rescale or fall back to another ship."""
    pid=profile_id(ship,layout);require(root.get('schema_version')==1,'profile schema')
    matches=[p for p in root.get('profiles',[]) if p.get('profile_id')==pid]
    require(len(matches)<=1,'duplicate profile')
    if not matches:return None
    p=matches[0];validate_profile(p);require(p['ship']==ship and p['layout']==layout,'profile identity mismatch')
    return p


def validate_profile(profile):
    width,height=profile['layout']['width'],profile['layout']['height']
    require(profile['profile_id']==profile_id(profile['ship'],profile['layout']),'profile fingerprint mismatch')
    require(isinstance(profile['regions'],dict),'region map required')
    for role,info in profile['regions'].items():
        require(role in ROLES and info.get('status') in ('proposed','observed','legacy_reference'),'invalid ROI role/status')
        rect(info['rect'],width,height)
    require(isinstance(profile['fixtures'],list),'fixture list required')
    seen=set()
    for fixture in profile['fixtures']:
        require(fixture.get('source') not in seen,'duplicate profile fixture');seen.add(fixture.get('source'))
        require(fixture['profile_id']==profile['profile_id'],'fixture assigned to wrong ship/layout')
        require(fixture['source_hw']==[height,width],'fixture native shape mismatch')
    return profile


def verify_fixture(profile,fixture,root=ROOT):
    """SHA-pinned source and manually reviewed landmarks; no automatic labels.
    Anchor boxes are absolute native pixel coordinates, right/bottom exclusive.
    Negative reviews never establish that a positive ROI works.
    """
    validate_profile(profile);width,height=profile['layout']['width'],profile['layout']['height']
    require(fixture.get('profile_id')==profile['profile_id'],'fixture profile mismatch')
    relative=Path(fixture['source']);require(not relative.is_absolute() and len(relative.parts)==2 and relative.parts[0]=='debug-output' and FRAMENAME.fullmatch(relative.name),'not a saved game-only diagnostic frame')
    p=(root/relative).resolve();require(p.is_relative_to((root/'debug-output').resolve()),'fixture path escape')
    data=p.read_bytes();require(sha(data)==fixture['sha256'],'fixture digest mismatch')
    with Image.open(p) as im:require(im.size==(width,height),'fixture actual geometry mismatch');im.verify()
    require(isinstance(fixture.get('group'),str) and bool(fixture['group']),'missing capture group')
    require(fixture.get('review')=='manual-root','manual visual review required')
    context=fixture['context'];require(context.get('mode') in ('docked','normal','supercruise','menu','transition') and type(context.get('gui_focus')) is int and context['gui_focus']>=0,'explicit game context required')
    results={}
    for role,landmark in fixture['landmarks'].items():
        require(role in ROLES,'unknown landmark role')
        state=landmark['state'];require(state in ('visible','absent','unknown','clipped'),'unknown observation state')
        region=profile['regions'].get(role)
        if state!='visible':
            require('box' not in landmark,'nonvisible landmark must not fabricate coordinates')
            results[role]={'state':state,'roi_present':region is not None,'verified_containment':False}
            continue
        if role in ('compass','target','radar','warning'):
            require(context['mode'] in ('normal','supercruise') and context['gui_focus']==0,'positive flight landmark outside verified cockpit')
        elif role in ('dock_station','dock_menu','dock_services'):
            require(context['mode']=='docked' and context['gui_focus']==0,'positive dock landmark outside verified docked cockpit')
        box=rect(landmark['box'],width,height);margin=16 if role in ('compass','target','radar') else 4
        # Marker is a separate manual, not inference-derived, coordinate.
        if 'marker' in landmark:
            x,y=landmark['marker'];require(type(x) in (int,float) and type(y) in (int,float) and math.isfinite(x) and math.isfinite(y) and box[0]<=x<=box[2] and box[1]<=y<=box[3],'marker outside reviewed landmark')
            kinds={'compass':{'navpoint','navpoint-behind'},'target':{'target','target-occluded'}}
            require(role in kinds and landmark.get('marker_kind') in kinds[role],'manual marker class required')
        else:require('marker_kind' not in landmark,'marker class without coordinates')
        coverage=region is not None and contains(rect(region['rect'],width,height),box,margin)
        results[role]={'state':state,'roi_present':region is not None,'verified_containment':bool(coverage),'margin_px':margin,'box':box,'marker_reviewed':'marker' in landmark}
    return results


def coverage_report(profile,root=ROOT):
    """Offline geometric coverage only; NEVER provides action permission."""
    rows=[];groups=defaultdict(set);negative_groups=defaultdict(set);positives=defaultdict(int);negative=defaultdict(int);markers=defaultdict(int);misses=defaultdict(int)
    for f in profile['fixtures']:
        data=verify_fixture(profile,f,root)
        rows.append({'source':f['source'],'group':f['group'],'mode':f['context']['mode'],'roles':data})
        for role,info in data.items():
            if info['state']=='visible':
                groups[role].add(f['group']);positives[role]+=1;misses[role]+=not info['verified_containment'];markers[role]+=info.get('marker_reviewed',False)
            elif info['state']=='absent':negative[role]+=1;negative_groups[role].add(f['group'])
    summary={r:{'positive_frames':positives[r],'independent_positive_groups':len(groups[r]),'absent_frames':negative[r],'independent_negative_groups':len(negative_groups[r]),'manually_reviewed_markers':markers[r],'containment_failures':misses[r],'offline_geometry_only':True,'needs_more_evidence':positives[r]<3 or len(groups[r])<2 or len(negative_groups[r])<2 or bool(misses[r]) or (r in ('target','compass') and markers[r]<3)} for r in sorted(set(profile['regions'])|set(positives)|set(negative))}
    return {'profile_id':profile['profile_id'],'ship':profile['ship'],'status':profile['status'],'summary':summary,'rows':rows,'navigation_authorized':False}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--profiles',type=Path,default=PROFILE_FILE);p.add_argument('--type',required=True);p.add_argument('--id',required=True,type=int);p.add_argument('--ident',required=True);p.add_argument('--graphics',required=True,type=Path);p.add_argument('--language',required=True);a=p.parse_args(argv)
    layout=read_graphics_layout(a.graphics,a.language);profiles=json.loads(a.profiles.read_text(encoding='utf-8-sig'));profile=select_profile(profiles,{'type':a.type,'id':a.id,'ident':a.ident},layout)
    result=coverage_report(profile) if profile else {'status':'no_exact_profile','navigation_authorized':False}
    print(json.dumps(result,ensure_ascii=True,indent=2));return 0 if profile else 1

if __name__=='__main__':raise SystemExit(main())
