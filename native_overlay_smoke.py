"""Run only isolated, invisible synthetic native overlays in bounded owned children."""
import json
import subprocess
import sys
import time
from pathlib import Path

def child(mode):
    import threading
    import uuid
    import win32gui
    from Overlay import Overlay
    parent='EDAP synthetic missing parent '+uuid.uuid4().hex
    assert win32gui.FindWindow(None,parent)==0
    entered=threading.Event()
    release=threading.Event()
    errors=[]
    threading.excepthook=lambda a:errors.append(str(a.exc_type.__name__)+': '+str(a.exc_value))
    original=win32gui.CreateWindowEx
    if mode=='early':
        def gated(*a,**kw):
            entered.set()
            assert release.wait(3)
            return original(*a,**kw)
        win32gui.CreateWindowEx=gated
    start=time.monotonic()
    overlay=Overlay(parent,elite=0)
    try:
        if mode=='early':
            assert entered.wait(3),'native startup did not reach creation'
            overlay.overlay_quit()
            release.set()
        else:
            deadline=time.monotonic()+3
            while not overlay._native_hwnd and time.monotonic()<deadline and overlay.overlay_thr.is_alive():
                time.sleep(.005)
            hwnd=overlay._native_hwnd
            assert hwnd and win32gui.IsWindow(hwnd),'native window missing'
            assert not win32gui.IsWindowVisible(hwnd),'synthetic overlay unexpectedly visible'
            overlay.overlay_quit()
        overlay.overlay_thr.join(3)
        overlay._overlay_update_thread.join(2)
        assert not overlay.overlay_thr.is_alive(),'native message pump hung'
        assert not overlay._overlay_update_thread.is_alive(),'cleanup thread hung'
        assert overlay._closed and overlay.hWindow is None and overlay._native_hwnd is None
        assert not errors,errors
        print(json.dumps({'mode':mode,'elapsed_ms':round((time.monotonic()-start)*1000),
                          'native_worker_stopped':True,'cleanup_worker_stopped':True}),flush=True)
    finally:
        release.set()
        win32gui.CreateWindowEx=original
        overlay.overlay_quit()

def main():
    if len(sys.argv)==2:
        assert sys.argv[1] in ('early','published')
        child(sys.argv[1])
        return
    results=[]
    for mode in ('early','published'):
        p=subprocess.run([sys.executable,'-B',__file__,mode],cwd=str(Path(__file__).parent),
                         capture_output=True,text=True,timeout=12,check=True)
        results.append(json.loads(p.stdout.strip()))
        assert not p.stderr.strip(),p.stderr
    print(json.dumps(results))

if __name__=='__main__':main()
