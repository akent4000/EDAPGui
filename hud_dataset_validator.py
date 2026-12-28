"""Read-only validation of manually reviewed, cropped Elite Dangerous HUD datasets.
No capture, training, game input, or network. Input: manifest.jsonl, two standard
YOLO dataset trees. Audit session leakage, labels, geometry and coverage.
"""
import argparse
import hashlib
import json
from collections import Counter
from math import hypot, isfinite
from pathlib import Path
from PIL import Image

CLASSES={'compass':('compass','navpoint','navpoint-behind'),'target':('target','target-occluded')}
SPLITS=('train','val','test')
CONDITIONS={'normal','edge','center','glare','dim','weak','occluded','negative','partial','front','behind'}


def contained(root,relative):
    p=Path(relative)
    if p.is_absolute() or '..' in p.parts:raise ValueError('path escape')
    f=(root/p).resolve()
    if not f.is_relative_to(root.resolve()) or not f.is_file():raise ValueError('file missing or outside root')
    return f


def parse_labels(path):
    labels=[]
    for number,line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(),1):
        if not line.strip():continue
        parts=line.split()
        if len(parts)!=5:raise ValueError(f'line {number}: expected class cx cy w h')
        try:cid=int(parts[0]);x,y,w,h=map(float,parts[1:])
        except ValueError as exc:raise ValueError(f'line {number}: invalid numeric fields') from exc
        if not all(isfinite(a) for a in (x,y,w,h)) or min(w,h)<=0 or x-w/2<-.00001 or x+w/2>1.00001 or y-h/2<-.00001 or y+h/2>1.00001:
            raise ValueError(f'line {number}: box must be normalized inside crop')
        labels.append((cid,x,y,w,h))
    if len(set(labels))!=len(labels):raise ValueError('duplicate label')
    return labels


def audit(root,*,min_train=100,min_val=20,min_test=20,min_edge=20):
    root=Path(root);errors=[];warnings=[];coverage=Counter();sessions={};frames={};digests={};paths=set();ids=set();rows=0
    manifest=root/'manifest.jsonl'
    if not manifest.is_file():return {'rows':0,'errors':['manifest.jsonl missing'],'warnings':[],'coverage':{}}
    for number,line in enumerate(manifest.read_text(encoding='utf-8-sig').splitlines(),1):
        if not line.strip():continue
        prefix=f'row {number}: '
        try:
            m=json.loads(line);rows+=1
            if not isinstance(m,dict) or m.get('schema_version')!=1:raise ValueError('schema_version must equal 1')
            model=m['model'];split=m['split'];session=m['session'];frame=m['source_frame'];ident=m['id'];conditions=m['conditions']
            for k,v in [('session',session),('source_frame',frame),('id',ident)]:
                if not isinstance(v,str) or not v.strip() or '/' in v or '\\' in v or v in ('.','..'):raise ValueError(f'invalid {k}')
            if model not in CLASSES or split not in SPLITS:raise ValueError('invalid model/split')
            if m.get('label_status')!='reviewed':raise ValueError('labels must be manually reviewed')
            if not isinstance(conditions,list) or not conditions or not all(isinstance(c,str) and c in CONDITIONS for c in conditions) or len(conditions)!=len(set(conditions)):raise ValueError('invalid conditions')
            key=(model,ident)
            if key in ids:raise ValueError('duplicate id within model')
            ids.add(key)
            if session in sessions and sessions[session]!=split:raise ValueError('capture session leaks across data splits')
            sessions[session]=split
            fk=(session,frame)
            if fk in frames and frames[fk]!=split:raise ValueError('source frame leaks across data splits')
            frames[fk]=split
            expected_image=Path(model)/'images'/split
            image_rel=Path(m['image']);label_rel=Path(m['label'])
            if image_rel.parent!=expected_image or image_rel.stem!=ident or image_rel.suffix.lower() not in ('.png','.jpg','.jpeg'):raise ValueError('image must use model/images/split/id.png|jpg')
            if label_rel!=Path(model)/'labels'/split/(ident+'.txt'):raise ValueError('label must use model/labels/split/id.txt')
            image=contained(root,image_rel);label=contained(root,label_rel)
            if image in paths:raise ValueError('duplicate image path')
            paths.add(image)
            with Image.open(image) as im:
                width,height=im.size;im.verify()
            if min(width,height)<16 or [width,height]!=m.get('crop_size'):raise ValueError('invalid crop size or metadata mismatch')
            digest=hashlib.sha256(image.read_bytes()).hexdigest()
            if digest in digests and digests[digest]!=split:raise ValueError('exact image duplicate leaks across splits')
            if digest in digests:warnings.append(prefix+'duplicate image in same split')
            digests[digest]=split
            boxes=parse_labels(label);counts=Counter(b[0] for b in boxes)
            if any(cid<0 or cid>=len(CLASSES[model]) for cid in counts):raise ValueError('class id outside bundled model mapping')
            if model=='compass':
                n=counts[1]+counts[2]
                if counts[0]>1 or n>1 or (n and counts[0]!=1):raise ValueError('compass requires at most one ring and one classified marker')
                if 'negative' in conditions and n:raise ValueError('negative compass crop cannot contain a visible marker')
                if not n and 'negative' not in conditions:raise ValueError('marker absence must be explicitly labelled negative')
                if n:
                    c=next(b for b in boxes if b[0]==0);q=next(b for b in boxes if b[0] in (1,2))
                    if q[3]>=c[3] or q[4]>=c[4]:raise ValueError('marker box is larger than compass ring')
                    r=hypot((q[1]-c[1])/(c[3]/2),(q[2]-c[2])/(c[4]/2))
                    if r>1.18:raise ValueError('marker center outside ring geometry; review crop/annotation')
                    if 'edge' in conditions and r<.70:raise ValueError('edge tag inconsistent with marker radius')
                    if 'center' in conditions and r>.25:raise ValueError('center tag inconsistent with marker radius')
                    if ('front' in conditions and q[0]!=1) or ('behind' in conditions and q[0]!=2):raise ValueError('front/behind tag class mismatch')
                    if r>=.70:coverage[(model,split,'edge_geometry')]+=1
            else:
                if len(boxes)>1:raise ValueError('label only the active HUD destination, not unrelated icons')
                if ('negative' in conditions)!= (not boxes):raise ValueError('negative target tag inconsistent with labels')
                if boxes and ('occluded' in conditions)!=(boxes[0][0]==1):raise ValueError('occluded target tag class mismatch')
            for cid in counts:coverage[(model,split,CLASSES[model][cid])]+=1
            for cond in conditions:coverage[(model,split,cond)]+=1
            coverage[(model,split,'images')]+=1
        except (ValueError,TypeError,KeyError,OSError) as exc:errors.append(prefix+str(exc))
    for model,names in CLASSES.items():
        for split,min_count in [('train',min_train),('val',min_val),('test',min_test)]:
            for name in names:
                actual=coverage[(model,split,name)]
                if actual<min_count:warnings.append(f'{model}/{split}/{name}: {actual} < suggested {min_count}')
            if model=='compass' and coverage[(model,split,'edge_geometry')]<min_edge:
                warnings.append(f'{model}/{split}/edge: {coverage[(model,split,"edge_geometry")]} < suggested {min_edge}')
            if coverage[(model,split,'negative')]<max(3,min_count//4):warnings.append(f'{model}/{split}: insufficient negative crops')
    return {'rows':rows,'errors':errors,'warnings':warnings,'coverage':{'/'.join(k):v for k,v in sorted(coverage.items()) if v}}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('root');p.add_argument('--strict',action='store_true',help='fail on coverage warnings as well as schema errors');args=p.parse_args()
    result=audit(args.root);print(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(1 if result['errors'] or (args.strict and result['warnings']) else 0)
