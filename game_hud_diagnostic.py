"""Read-only Elite Dangerous client HUD diagnostics, never sends game inputs.
One frame per explicit --live request; only the foreground game client bounds.
Uses same MSS capture and OCR class as EDAPGui but never its monitor fallback,
focus methods, clickable UI helpers or active autopilot object.
"""
from dataclasses import dataclass
import argparse
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import uuid
from docking_evidence_adapter import distance_km, row_text

ROOT=Path(__file__).resolve().parent
TITLE="Elite - Dangerous (CLIENT)"
PROCESS="elitedangerous64.exe"
MAX_PIXELS=16_777_216
ROLES=frozenset(("target","speed","distance","sca_action","sca_active","tab","selected_station","action","disengage"))

class CaptureError(RuntimeError): pass

@dataclass(frozen=True)
class Window:
    hwnd:int
    pid:int
    title:str
    process:str
    foreground:bool
    visible:bool
    minimized:bool
    rect:tuple[int,int,int,int]


def validate_window(w):
    if not w.hwnd or not w.pid or w.title!=TITLE or w.process.casefold()!=PROCESS:
        raise CaptureError("exact Elite Dangerous client process not confirmed")
    if not w.foreground or not w.visible or w.minimized: raise CaptureError("game must already be visible and in foreground")
    left,top,right,bottom=w.rect
    width,height=right-left,bottom-top
    if width<=0 or height<=0 or width*height>MAX_PIXELS: raise CaptureError("invalid or excessive game client bounds")
    return {"left":left,"top":top,"width":width,"height":height}


def guarded_frame(window_reader,grabber):
    before=window_reader(); box=validate_window(before)
    t=time.monotonic(); img=grabber(box); after=window_reader()
    validate_window(after)
    if before!=after: raise CaptureError("game window changed during capture; discard frame")
    if getattr(img,"shape",None) is None or img.shape[:2]!=(box["height"],box["width"]):
        raise CaptureError("unexpected frame geometry")
    # Black/blank frames from unsupported fullscreen capture cannot be trusted.
    if not img.size or int(img.max())-int(img.min())<2: raise CaptureError("blank game frame")
    return img,t,before


def windows_reader():
    import win32gui,win32process,psutil
    h=win32gui.FindWindow(None,TITLE)
    if not h: raise CaptureError("game window not found")
    _,pid=win32process.GetWindowThreadProcessId(h)
    try: name=psutil.Process(pid).name()
    except (psutil.Error,OSError): raise CaptureError("cannot confirm game executable")
    l,t,r,b=win32gui.GetClientRect(h)
    x1,y1=win32gui.ClientToScreen(h,(l,t)); x2,y2=win32gui.ClientToScreen(h,(r,b))
    return Window(h,pid,win32gui.GetWindowText(h),name,win32gui.GetForegroundWindow()==h,
                  bool(win32gui.IsWindowVisible(h)),bool(win32gui.IsIconic(h)),(x1,y1,x2,y2))


def live_frame():
    import ctypes
    import mss,numpy as np
    # Standalone diagnostic process only; no focus/window geometry changes.
    try: ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError,OSError): pass
    def grab(box):
        with mss.mss() as s:
            desktop=s.monitors[0]; l,t,r,b=box["left"],box["top"],box["left"]+box["width"],box["top"]+box["height"]
            if l<desktop["left"] or t<desktop["top"] or r>desktop["left"]+desktop["width"] or b>desktop["top"]+desktop["height"]:
                raise CaptureError("game client partly outside desktop")
            return np.array(s.grab(box))  # BGRA; do not capture whole desktop
    return guarded_frame(windows_reader,grab)


def parse_roi(spec):
    try:
        role,coords=spec.split("=",1); rect=tuple(float(v) for v in coords.split(","))
    except (ValueError,TypeError): raise argparse.ArgumentTypeError("ROI: role=left,top,right,bottom (0..1)")
    if role not in ROLES or len(rect)!=4 or not all(math.isfinite(x) and 0<=x<=1 for x in rect) or not (rect[0]<rect[2] and rect[1]<rect[3]):
        raise argparse.ArgumentTypeError("invalid role/normalized rectangle")
    return role,rect


def crop(img,rect):
    h,w=img.shape[:2]; l,t,r,b=rect
    result=img[round(t*h):round(b*h),round(l*w):round(r*w)]
    if result.size==0: raise CaptureError("empty ROI")
    return result


def speed_mps(tokens):
    # Strictly parse only explicit m/s units, never infer from a speed bar.
    s=row_text(tokens)
    m=re.fullmatch(r"(\d{1,6}(?:[.,]\d{1,3})?)\s*(m/s|\u043c/\u0441)",s)
    return float(m.group(1).replace(",",".")) if m else None


def diagnose(ocr,frame,rois):
    out={}
    for role,rect in rois:
        if role in out: raise CaptureError("duplicate ROI role")
        tokens=ocr.image_simple_ocr(crop(frame,rect),name="hud-diagnostic-"+role)
        out[role]={"roi":rect,"tokens":tokens,"verified":False}
        if role=="distance": out[role]["candidate_km"]=distance_km(tokens)
        if role=="speed": out[role]["candidate_mps"]=speed_mps(tokens)
    return out


def status_snapshot():
    # Read only status fields relevant to this game task (no credentials).
    p=Path.home()/"Saved Games"/"Frontier Developments"/"Elite Dangerous"/"Status.json"
    try:
        with p.open("rb") as f: raw=f.read(65537)
        if len(raw)>65536: return {"error":"oversized Status.json"}
        d=json.loads(raw); flags=d.get("Flags"); f2=d.get("Flags2")
        return {"timestamp":d.get("timestamp"),"Flags":flags,"Flags2":f2,"GuiFocus":d.get("GuiFocus"),
                "Destination":d.get("Destination"),"supercruise":bool(flags&(1<<4)) if type(flags) is int else None,
                "native_sca_active":bool(f2&(1<<21)) if type(f2) is int else None}
    except (OSError,ValueError,AttributeError): return {"error":"Status.json unavailable or being updated"}


def record(frame):
    import cv2
    root=ROOT/"debug-output"
    root.mkdir(exist_ok=True)
    path=root/("hud-diagnostic-"+uuid.uuid4().hex+".png")
    if not cv2.imwrite(str(path),frame): raise CaptureError("failed to save game client screenshot")
    return str(path)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True); g.add_argument("--live",action="store_true"); g.add_argument("--fixture",type=Path)
    p.add_argument("--save",action="store_true",help="save only captured client frame to debug-output")
    p.add_argument("--roi",action="append",type=parse_roi,default=[])
    p.add_argument("--ocr-lang",choices=("en","ru"),default="ru")
    a=p.parse_args(argv)
    if not a.save and not a.roi: p.error("provide --save or one or more --roi")
    if len(a.roi)>len(ROLES) or len({r for r,_ in a.roi})!=len(a.roi): p.error("too many or duplicate ROI roles")
    try:
        if a.live:
            prior=status_snapshot(); frame,t,w=live_frame(); after=status_snapshot()
            result={"mode":"live","captured_monotonic":t,"window":w.__dict__,"status_before":prior,"status_after":after}
        else:
            import cv2
            frame=cv2.imread(str(a.fixture),cv2.IMREAD_UNCHANGED)
            if frame is None or not frame.size: raise CaptureError("fixture unavailable")
            if len(frame.shape)!=3 or frame.shape[2] not in (3,4): raise CaptureError("unsupported fixture image format")
            if frame.shape[2]==3: frame=cv2.cvtColor(frame,cv2.COLOR_BGR2BGRA)
            result={"mode":"fixture"}
        if a.save: result["image"]=record(frame)
        if a.roi:
            # This existing OCR class can be CPU-heavy. Explicit option only.
            from types import SimpleNamespace
            from OCR import OCR
            reader=OCR(SimpleNamespace(config={"OCRLanguage":a.ocr_lang,"OCRMobile":True},debug_ocr=False),None)
            result["ocr"]=diagnose(reader,frame,a.roi)
        result["note"]="Diagnostic candidates only; inspect frame/selected highlight and require fresh status + exact station before any action."
        print(json.dumps(result,ensure_ascii=True)); return 0
    except (CaptureError,OSError,ImportError) as e:
        print(json.dumps({"error":str(e)},ensure_ascii=True),file=sys.stderr); return 1

if __name__=="__main__": raise SystemExit(main())
