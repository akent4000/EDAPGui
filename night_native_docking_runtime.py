"""Native EDAPGui docking adapter. Exact Type9/Havilland profile only.
No movement towards station without commissioned clearance evidence.
"""
import json,time,math
from pathlib import Path
from night_docking_guard import *
from native_docking_entry_candidate import RequestEvidence
from contacts_range_preview import inspect as inspect_contacts
from game_hud_diagnostic import live_frame,windows_reader,validate_window
from cockpit_range_preview import inspect_cockpit
from trade_snapshot_adapter import initial_cursor,read_events,timestamp,read_json
from live_hud_profile import resolve_profile

from EDAP_data import FlagsInMainShip,FlagsDocked,FlagsLanded,FlagsSupercruise,FlagsFsdCharging,FlagsFsdJump,FlagsIsInDanger,FlagsBeingInterdicted,FlagsHasLatLong,FlagsFlightAssistOff,Flags2GlideMode,Flags2OnFoot,Flags2InTaxi,Flags2InMulticrew
import cv2

STATION=Station("Pegasi Sector ID-G a12-3","Havilland's Inheritance",4262249475)
DEST={"Name":STATION.name,"System":58129697753944,"Body":21}
PROFILE='b72387a4da7cfe10dbb138dc460f3c0532f273ae73689317e3b7b84fa818c32e'
BLOCK=FlagsDocked|FlagsLanded|FlagsSupercruise|FlagsFsdCharging|FlagsFsdJump|FlagsIsInDanger|FlagsBeingInterdicted|FlagsHasLatLong|FlagsFlightAssistOff
BLOCK2=Flags2GlideMode|Flags2OnFoot|Flags2InTaxi|Flags2InMulticrew

def require(ok,why):
    if not ok:raise DockingStop(why)

class NativeDocking:
    def __init__(self,ap):
        self.ap=ap
        self.journal=Path(ap.jn.current_log).parent
        self.status_path=self.journal/"Status.json"
        self.frame_seq=0
        # Avoid profile resolution or capture on any unreviewed route/ship.
        self.window=windows_reader();validate_window(self.window)
        status=self.status(0)
        ship=ap.jn.ship_state()
        require(ship.get("type")=="type9" and status.get("Destination")==DEST and ship.get("body")==STATION.name
                and ship.get("sc_exit_body_type")=="Station","unsupported docking profile or wrong exit; manual handoff")
        graphics=Path.home()/"AppData/Local/Frontier Developments/Elite Dangerous/Options/Graphics"
        require(resolve_profile(self.journal,graphics,(1600,2560))==PROFILE,"unsupported graphics/HUD profile; manual handoff")
        batch=read_events(self.journal,initial_cursor(self.journal))
        require(not batch.capped and not batch.pending_line,"journal scope unavailable")
        self.cursor=batch.cursor
        entries=[r for r in batch.records if r.data.get("event") in ("SupercruiseExit","SupercruiseEntry","FSDJump","LoadGame","Docked","Undocked","Died","Shutdown")]
        require(entries and entries[-1].data.get("event")=="SupercruiseExit","no current station exit")
        exit_rec=entries[-1]
        earlier=[r for r in batch.records if r.sequence<exit_rec.sequence and r.data.get("event") in ("SupercruiseDestinationDrop","SupercruiseEntry","FSDJump")]
        require(earlier and earlier[-1].data.get("event")=="SupercruiseDestinationDrop","no exact current drop")
        self.drop,self.exit=earlier[-1].data,exit_rec.data
        require(self.drop.get("MarketID")==STATION.market_id and self.drop.get("Type")==STATION.name and self.drop.get("Threat")==0
                and self.exit.get("BodyType")=="Station" and self.exit.get("BodyID")==DEST["Body"] and self.exit.get("Body")==STATION.name
                and self.exit.get("SystemAddress")==DEST["System"] and self.exit.get("StarSystem")==STATION.system
                and self.exit.get("Taxi") is False and self.exit.get("Multicrew") is False,"wrong station exit")
        # No new request since exit, even if previous request was denied.
        require(not any(r.sequence>exit_rec.sequence and r.data.get("event") in ("DockingRequested","DockingDenied","DockingGranted","DockingCancelled") for r in batch.records),"previous docking transaction requires reconciliation")
        from paddleocr import TextRecognition
        model_dir=Path.home()/'.paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec'
        require(model_dir.is_dir(),"local reviewed OCR model unavailable")
        self.model=TextRecognition(model_name='cyrillic_PP-OCRv5_mobile_rec',model_dir=str(model_dir),enable_mkldnn=True)
        # One local direct OCR model; no full-frame detection.
        require(getattr(ap.keys,"activate_window",False) is False,"automatic focus takeover not allowed")

    def status(self,focus):
        # Direct bounded snapshot; do not call cached/tail loop for this guard.
        a=self.status_path.stat().st_mtime_ns
        d=read_json(self.status_path)
        b=self.status_path.stat().st_mtime_ns
        f=d.get("Flags");f2=d.get("Flags2")
        require(a==b and 0<=time.time()-a/1e9<=3 and 0<=time.time()-timestamp(d.get("timestamp"))<=3,
                "status stale or torn")
        require(type(f) is int and bool(f&FlagsInMainShip) and not f&BLOCK and type(f2) is int and not f2&BLOCK2
                and d.get("Destination")==DEST and d.get("GuiFocus")==focus,"unsafe status or wrong target/focus")
        return d

    def check_window(self):
        w=windows_reader();validate_window(w)
        require(w==self.window,"foreground or game window changed")

    def read(self,cursor):return read_events(self.journal,cursor,max_records=500)
    def tail(self):
        batch=self.read(self.cursor)
        require(not batch.capped and not batch.pending_line and batch.cursor.file==self.cursor.file,"journal unsettled")
        # Allow incidental normal-space telemetry; any navigation/docking lifecycle invalidates.
        require(not any(r.data.get("event") in ("SupercruiseEntry","SupercruiseExit","FSDJump","LoadGame","Docked","Undocked","Died","Shutdown","DockingRequested","DockingDenied","DockingGranted","DockingCancelled") for r in batch.records),"docking scope changed")
        self.cursor=batch.cursor
        return self.cursor

    def frame(self,focus):
        self.check_window()
        d=self.status(focus)
        img,at,w=live_frame()
        require(w==self.window,"window changed")
        require(img.shape[:2]==(1600,2560),"wrong frame geometry")
        img=cv2.cvtColor(img,cv2.COLOR_BGRA2BGR) if img.shape[2]==4 else img
        return img,at,d

    def observe_range(self):
        img,at,s=self.frame(0)
        # Exact journal+Status scopes were independently verified. Two fresh
        # cockpit reads and a third separate Contacts HUD reading bind range.
        r=inspect_cockpit(img,self.model,STATION.name)
        self.check_window();self.status(0);self.tail()
        self.frame_seq+=1
        return RangeSample(STATION,at,self.frame_seq,r.get("distance_km"),r.get("speed_mps"),r.get("verified") is True,True)

    def prepare(self):
        # Existing panel navigation, but no final select. Check current context
        # before each bounded navigation step. Final action selected by OCR only.
        self.check_window();self.status(0)
        require(self.ap.nav_panel.show_contacts_tab() is True,"contacts unavailable")
        self.check_window();self.status(2)
        for key,kw in (("UI_Down",{}),("UI_Up",{"hold":2}),("UI_Right",{})):
            self.check_window();self.status(2);self.ap.keys.send(key,**kw)
        return True

    def observe_request(self):
        img,at,_=self.frame(2)
        r=inspect_contacts(img,self.model,STATION.name)
        self.check_window();self.status(2)
        return RequestEvidence(STATION,at,r.get("range_km"),r.get("verified") is True,r.get("verified") is True,True,True)

    def submit(self,q,tail):
        self.check_window();self.status(2)
        require(self.tail()==tail and 0<=time.monotonic()-q.captured_at<=.5,"last proof expired/changed")
        self.ap.keys.send("UI_Select")  # exactly one request; verify journal regardless of returned value
        return True

    def run(self):
        self.check_window();self.status(0);self.ap.set_throttle_0()
        gate=RangeGate(STATION)
        deadline=time.monotonic()+25
        while time.monotonic()<deadline:
            r=self.observe_range()
            if gate.consume(r,time.monotonic()):break
            if r.verified and finite_number(r.distance_km) and r.distance_km>7.5:raise DockingStop("outside 7.5 km; no blind forward motion; manual handoff")
            time.sleep(.1)
        else:raise DockingStop("distance/speed unverified; manual handoff")
        self.prepare()
        q=self.observe_request()
        require(q.selected_exact_request and q.exact_range_target and finite_number(q.distance_km) and 0<q.distance_km<=7.5 and 0<=time.monotonic()-q.captured_at<=.5,"final contact or range unavailable")
        tail=self.tail();self.submit(q,tail)
        wait_request_receipt(self.read,tail,STATION,time.monotonic,time.sleep,self.log)
        # Native docking computer now owns movement. No further inputs.
        value=self.ap.config.get("WaitForAutoDockTimer",240)
        timeout=min(300,max(5,value)) if type(value) is int else 240
        deadline=time.monotonic()+timeout
        dock_cursor=tail
        docked=None
        previous=None
        while time.monotonic()<deadline:
            self.check_window()
            batch=self.read(dock_cursor)
            require(not batch.capped and not batch.pending_line and batch.cursor.file==dock_cursor.file,"dock journal unsettled")
            dock_cursor=batch.cursor
            for record in batch.records:
                e=record.data;k=e.get("event")
                if k in ("DockingRequested","DockingGranted","DockingCancelled","DockingDenied","Docked"):
                    require(normalized(e.get("StationName",""))==normalized(STATION.name) and e.get("MarketID")==STATION.market_id,"unexpected dock station")
                    if k!=previous:self.log("Native docking queue: "+k);previous=k
                if k in ("DockingCancelled","DockingDenied","Undocked","SupercruiseEntry","SupercruiseExit","FSDJump","Died","Shutdown"):
                    raise DockingStop("docking interrupted: "+k)
                if k=="Docked":
                    require(e.get("StarSystem")==STATION.system and e.get("SystemAddress")==DEST["System"] and e.get("Taxi") is False and e.get("Multicrew") is False,"wrong docked context")
                    docked=record
            if docked is not None:
                d=read_json(self.status_path)
                flag=d.get("Flags")
                if type(flag) is int and flag&FlagsDocked and flag&FlagsInMainShip and not flag&(FlagsSupercruise|FlagsLanded|FlagsFsdCharging|FlagsFsdJump) and timestamp(d.get("timestamp"))>=docked.time:
                    self.check_window()
                    return docked.data
            time.sleep(.5)
        self.log("Native docking queue timeout; no new request or recovery")
        raise DockingStop("dock_timeout")
    def log(self,message):
        self.ap.ap_ckb("log",message)

def stop_for_unsupported_handoff(ap):
    """Only stop normal-space own ship when source freshness and scope are
    proven. Never interfere with ADC, supercruise, another window or taxi."""
    try:
        w=windows_reader();validate_window(w)
        p=Path(ap.jn.current_log).parent/"Status.json"
        a=p.stat().st_mtime_ns;d=read_json(p);b=p.stat().st_mtime_ns
        f=d.get("Flags");f2=d.get("Flags2")
        if (a==b and 0<=time.time()-a/1e9<=3 and 0<=time.time()-timestamp(d.get("timestamp"))<=3
                and type(f) is int and f&FlagsInMainShip and not f&BLOCK and type(f2) is int and not f2&BLOCK2
                and d.get("GuiFocus")==0 and ap.jn.ship_state().get("status")=="in_space"
                and windows_reader()==w):
            ap.set_throttle_0()
    except Exception as error:
        if type(error).__name__=="EDAP_Interrupt":raise
        return

def run_native_dock(ap):
    # If admission cannot prove this profile, retain the native AP's ability to
    # safely stop in normal space instead of leaving the arrival throttle on.
    try:
        runner=NativeDocking(ap)
    except Exception as error:
        if type(error).__name__=="EDAP_Interrupt":raise
        stop_for_unsupported_handoff(ap)
        raise DockingStop("docking admission handoff: "+str(error)) from error
    return runner.run()


