"""Offline evaluation of the existing Elite Dangerous YOLO26n HUD detectors.

Reads only a fixed, SHA-256 manifest of already saved game ROI/full frames.
No capture, input, game process, controller, network or training dependencies.
Manual landmarks are approximate (scoring tolerances document this); this is
not a training dataset or evidence of live-control authorization.
"""
from __future__ import annotations
import argparse, hashlib, json, math, statistics, time
from collections import defaultdict, Counter
from pathlib import Path
import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent
KINDS = {"compass": ("navpoint", "navpoint-behind"), "target": ("target", "target-occluded")}
STATES = {"visible", "absent", "clipped"}
SPLITS = {"development", "holdout", "legacy_smoke"}


def digest_bytes(buf):
    return hashlib.sha256(buf).hexdigest()


def safe_source(root, relative):
    p = Path(relative)
    if p.is_absolute() or ".." in p.parts or p.suffix.lower() != ".png":
        raise ValueError("unsafe fixture path")
    resolved = (root / p).resolve()
    if not resolved.is_relative_to(root.resolve()) or p.parts[0] not in {"hud-training", "debug-output", "test"}:
        raise ValueError("not an approved local game fixture")
    return resolved


def confirm_rows(rows):
    """Reject split leakage by capture group, source path or content hash."""
    groups, files, hashes, keys = {}, {}, {}, set()
    for r in rows:
        if r.get("split") not in SPLITS or r.get("model") not in KINDS or r.get("state") not in STATES:
            raise ValueError("unknown split, model or visibility")
        if any(not isinstance(r.get(k), str) or not r[k] for k in ("group", "scene", "source", "sha256")):
            raise ValueError("missing fixture identity")
        if len(r["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in r["sha256"]):
            raise ValueError("invalid digest")
        identity = r["source"], r["model"]
        if identity in keys:
            raise ValueError("duplicate fixture/model")
        keys.add(identity)
        for table, key in ((groups, r["group"]), (files, r["source"]), (hashes, r["sha256"])):
            if key in table and table[key] != r["split"]:
                raise ValueError("capture/fixture leaks across splits")
            table[key] = r["split"]
        if r["state"] == "visible":
            if r.get("kind") not in KINDS[r["model"]] or not valid_point(r.get("marker")):
                raise ValueError("missing visual ground truth")
            if r["model"] == "compass" and (not valid_point(r.get("ring")) or not isinstance(r.get("radius"), (int, float)) or not 1 <= r["radius"] <= 500):
                raise ValueError("missing ring landmark")
    return rows


def valid_point(p):
    return isinstance(p, (list, tuple)) and len(p) == 2 and all(type(v) in (float,int) and math.isfinite(v) for v in p)


def load_frame(row, root=ROOT):
    path = safe_source(root, row["source"])
    buf = path.read_bytes()
    if digest_bytes(buf) != row["sha256"]:
        raise ValueError(f"fixture hash mismatch: {row['source']}")
    im = cv2.imdecode(np.frombuffer(buf,np.uint8), cv2.IMREAD_COLOR)
    if im is None or list(im.shape[:2]) != row["source_hw"]:
        raise ValueError("fixture shape mismatch")
    crop = row["crop"]
    if len(crop) != 4 or any(type(v) is not int for v in crop):
        raise ValueError("invalid ROI")
    l,t,r,b = crop
    h,w = im.shape[:2]
    if not (0 <= l < r <= w and 0 <= t < b <= h):
        raise ValueError("invalid ROI bounds")
    roi = im[t:b,l:r]
    if row["state"] == "visible":
        for k in ("marker", "ring") if row["model"] == "compass" else ("marker",):
            x,y = row[k]
            if not (0 <= x < roi.shape[1] and 0 <= y < roi.shape[0]):
                raise ValueError("visual landmark outside ROI")
    return roi


def centre(box):
    return ((box[0]+box[2])/2,(box[1]+box[3])/2)


def geom_candidate(matches, shape, model, *, strict=False):
    """Use mapped detection boxes; never infer missing/occluded coordinates.

    This is a measurement filter, not the live controller. We require min .55
    on both compass pair members (actual alignment observation threshold),
    and full bounds. Strict candidate rejects near-tied competing classes and
    gross ring/aspect/ellipse shape disagreement; no previous marker positions.
    """
    h,w=shape[:2]
    def bbox(m): return tuple(m.bounding_quad.to_rect_list())
    def safe(m):
        p=bbox(m)
        return all(math.isfinite(v) for v in p) and p[0]>=1 and p[1]>=1 and p[2]<=w-1 and p[3]<=h-1 and p[2]>p[0] and p[3]>p[1] and m.match_pct>=.55
    markers=sorted((m for m in (matches or []) if m.class_name in KINDS[model] and safe(m)),key=lambda m:m.match_pct,reverse=True)
    if model=='target':
        if not markers or (strict and len(markers)>1 and markers[0].match_pct-markers[1].match_pct<.1): return None
        n=markers[0]; return {"kind":n.class_name,"marker":centre(bbox(n)),"confidence":n.match_pct}
    rings=sorted((m for m in (matches or []) if m.class_name=='compass' and safe(m)),key=lambda m:m.match_pct,reverse=True)
    if not markers or not rings:return None
    c=rings[0];q=bbox(c);cx,cy=centre(q);rw,rh=q[2]-q[0],q[3]-q[1]
    markers=[m for m in markers if q[0]-.05*rw<=centre(bbox(m))[0]<=q[2]+.05*rw and q[1]-.05*rh<=centre(bbox(m))[1]<=q[3]+.05*rh and bbox(m)[2]-bbox(m)[0]<rw and bbox(m)[3]-bbox(m)[1]<rh]
    if not markers:return None
    n=markers[0];mx,my=centre(bbox(n)); radial=math.hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))
    if strict:
        if not .78<=rw/rh<=1.25 or radial>1.06:return None
        if len(markers)>1 and markers[0].class_name!=markers[1].class_name and markers[0].match_pct-markers[1].match_pct<.10:return None
    return {"kind":n.class_name,"marker":(mx,my),"ring":(cx,cy),"radius":(rw+rh)/4,"confidence":min(c.match_pct,n.match_pct)}


def category(row):
    if row["state"]!="visible":return row["state"]
    if row["model"]=="target":
        if row["kind"]=="target-occluded":return "occluded"
        if row.get("optical_center"):
            return "center" if math.dist(row["marker"],row["optical_center"])<=80 else "offaxis"
        return "visible_unknown_axis"
    radius=math.dist(row["marker"],row["ring"])/row["radius"]
    return "center" if radius<=.25 else "edge" if radius>=.70 else "offaxis"


def score(row, prediction):
    if row["state"]!="visible":
        return {"outcome":"correct_hold" if prediction is None else "false_positive"}
    if prediction is None:return {"outcome":"missed"}
    err=math.dist(row["marker"],prediction["marker"])
    good_position=err<= (8 if row["model"]=="compass" else 24)
    d={"marker_error_px":round(err,3)}
    if row["model"]=="compass":
        ring_err=math.dist(row["ring"],prediction["ring"])
        d["ring_center_error_px"]=round(ring_err,3)
        d["normalized_marker_error"]=round(err/row["radius"],4)
        good_position=good_position and ring_err<=12
    d["outcome"]="wrong_class" if prediction["kind"]!=row["kind"] else "correct" if good_position else "wrong_location"
    return d


def percentile(values,p=.95):
    if not values:return None
    return round(sorted(values)[max(0,math.ceil(p*len(values))-1)],3)


def summarize(rows):
    outcomes=Counter(r["outcome"] for r in rows)
    n=len(rows);visible=sum(v for k,v in outcomes.items() if k not in {"correct_hold","false_positive"})
    negatives=n-visible
    marker=[r["marker_error_px"] for r in rows if r.get("outcome")=="correct" and "marker_error_px" in r]
    latency=[r["latency_ms"] for r in rows]
    return {"n":n,"visible":visible,"negatives_or_clipped":negatives,"correct":outcomes['correct'],"correct_hold":outcomes['correct_hold'],"missed":outcomes['missed'],"wrong_class":outcomes['wrong_class'],"wrong_location":outcomes['wrong_location'],"false_positive":outcomes['false_positive'],"visible_recall":round(outcomes['correct']/visible,4) if visible else None,"false_positive_rate":round(outcomes['false_positive']/negatives,4) if negatives else None,"marker_error_px_p50":round(statistics.median(marker),3) if marker else None,"marker_error_px_p95":percentile(marker),"latency_ms_p50":round(statistics.median(latency),3) if latency else None,"latency_ms_p95":percentile(latency)}


def evaluate(manifest, *, root=ROOT):
    # Model import and session creation only on explicit CLI; CPU provider chosen inside production class.
    from MachineLearning import RapidMachLearn, ModelType
    net=RapidMachLearn()
    results=[]; previous_group=None
    # Warm each session using a tiny synthetic (no capture) image, exactly one call.
    for model in (ModelType.Compass,ModelType.Target):net._predict(model,np.zeros((100,100,3),np.uint8),'')
    for row in confirm_rows(manifest):
        im=load_frame(row,root)
        model=ModelType.Compass if row['model']=='compass' else ModelType.Target
        # Reset state at every independent capture group. Target evaluation doesn't alter compass state.
        if previous_group != row['group']:
            net.__dict__.pop('_compass_roi',None); previous_group=row['group']
        t=time.perf_counter(); raw=net._predict(model,im,''); raw_ms=(time.perf_counter()-t)*1000
        t=time.perf_counter(); hybrid=net.model_predict(model,im,''); hybrid_ms=(time.perf_counter()-t)*1000
        methods=[('raw_onnx',raw,raw_ms,False),('current_hybrid',hybrid,hybrid_ms,False),('strict_geometry_candidate',hybrid,hybrid_ms,True)]
        for name,matches,elapsed,strict in methods:
            t=time.perf_counter();pred=geom_candidate(matches,im.shape,row['model'],strict=strict);elapsed+=(time.perf_counter()-t)*1000
            results.append({"split":row['split'],"group":row['group'],"scene":row['scene'],"category":category(row),"model":row['model'],"source":row['source'],"method":name,"latency_ms":round(elapsed,3),"expected":row.get('kind',row['state']),"prediction":pred,**score(row,pred)})
    groups=defaultdict(list)
    for r in results:
        prefix=(r['split'],r['model'],r['method'])
        for key in ('all','category:'+r['category'],'scene:'+r['scene'],'capture:'+r['group']):groups[(*prefix,key)].append(r)
    model_hashes={k:digest_bytes((ROOT/"Yolo26"/(k+"-model")/"weights"/"best.onnx").read_bytes()) for k in KINDS}
    return {"model_sha256":model_hashes,"n_fixtures":len(manifest),"capture_groups":sorted({r['group'] for r in manifest}),"note":"Frames within a capture group are correlated; scene/fixture counts are not independent statistical samples. Current hybrid state resets per group; sparse manually reviewed frames only. Strict candidate reuses the same hybrid inference for paired comparison; measured separately only filter overhead.","report":{"/".join(k):summarize(v) for k,v in groups.items()},"rows":results}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--manifest',type=Path,default=ROOT/'hud-detector-fixtures.json');p.add_argument('--output',type=Path);p.add_argument('--verify-only',action='store_true');a=p.parse_args(argv)
    manifest=json.loads(a.manifest.read_text(encoding='utf-8-sig'))
    if manifest.get('schema_version')!=1:raise ValueError('unsupported manifest schema')
    rows=confirm_rows(manifest['fixtures'])
    if a.verify_only:
        for r in rows:load_frame(r)
        result={"verified":len(rows),"groups":sorted({r['group'] for r in rows})}
    else:result=evaluate(rows)
    text=json.dumps(result,ensure_ascii=True,indent=2)
    if a.output:
        output=a.output.resolve()
        if not output.is_relative_to((ROOT/'debug-output').resolve()) or output.suffix.lower()!='.json':raise ValueError('report must be a local debug-output JSON')
        output.write_text(text,encoding='utf-8')
        print(json.dumps({"report":str(output),"n_fixtures":len(rows),"summaries":{k:v for k,v in result.get('report',{}).items() if k.endswith('/all')}},indent=2))
    else:print(text)
if __name__=='__main__':main()
