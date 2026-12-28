"""One-shot local game GUI evidence; never sends input or accepts a file proof."""
from dataclasses import dataclass
import hashlib,time
from historical_station_evidence import (current_visit,historical_identity,build_locked_ui,verify_historical_station_target)
from station_align_evidence import _identity
from trade_snapshot_adapter import Rejected
from game_hud_diagnostic import validate_window

@dataclass(frozen=True)
class Receipt:
    ui:object
    historical:object
    pid:int

class HistoricalStationBridge:
    def __init__(self):self.pending=None
    def clear(self):self.pending=None
    def prepare(self,directory,destination,*,capture,window_reader,inspect,ocr,clock=time.monotonic):
        self.clear()
        identity=_identity(destination)
        visit=current_visit(directory,identity)
        h=historical_identity(directory,visit.system,identity[1],identity[2],before=visit.location_time)
        frame,t,w=capture();validate_window(w)
        # Actual exact game capture is BGRA, Type6 recognizer expects BGR.
        import cv2
        if frame.shape!=(1600,2560,4):raise Rejected('unverified Type6 frame geometry')
        img=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR)
        result=inspect(img,ocr,identity[2])
        if result.get('frame_id')!=hashlib.sha256(img.tobytes()).hexdigest():raise Rejected('station frame digest mismatch')
        after=window_reader();validate_window(after)
        if after!=w:raise Rejected('game window changed during station recognition')
        ui=build_locked_ui(directory,destination,result,captured_at=t,game_hwnd=w.hwnd,foreground_hwnd=after.hwnd,now=clock())
        if (ui.system,ui.session_time,ui.location_time)!=(visit.system,visit.session_time,visit.location_time):raise Rejected('station visit changed during capture')
        self.pending=Receipt(ui,h,w.pid)
        return {'accepted':True,'mode':'read_only_station_proof','destination':identity[2],'system':identity[0],'body':identity[1], 'market_id':h.market_id,'frame_sha256':ui.frame_sha256,'confidence':ui.confidence,'expires_in':max(0.,15-(clock()-t))}
    def consume(self,directory,destination,*,window_reader,clock=time.monotonic):
        receipt=self.pending;self.clear() # one shot even on rejection
        if receipt is None:raise Rejected('fresh prepared historical station evidence missing')
        w=window_reader();validate_window(w)
        if w.pid!=receipt.pid or w.hwnd!=receipt.ui.game_hwnd:raise Rejected('game instance changed')
        proof=verify_historical_station_target(directory,destination,foreground=w.foreground,ui=receipt.ui,game_hwnd=w.hwnd,foreground_hwnd=w.hwnd,now=clock())
        if proof.historical!=receipt.historical:raise Rejected('historical station changed since capture')
        if window_reader()!=w:raise Rejected('foreground changed during station verification')
        return proof
