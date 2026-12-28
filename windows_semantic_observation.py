"""Separate visual-only stable status benchmark. No live call at import."""
from pathlib import Path
import sys,time,math
from dataclasses import replace
from copy import deepcopy
from datetime import datetime
from windows_visual_observation import _ObservationCore,ObservationSession,BenchmarkSample
from windows_quantity_adapter import require,DOCKED,MAIN,UNSAFE_FLAGS,UNSAFE_FLAGS2
from trade_snapshot_adapter import quote_from_market
from semantic_context import semantic_status,SemanticVisualMatch,_observe_semantic_pair

# Narrow visual-only observation policy, not transaction state freshness.
# A whole-second game event string and filesystem write time are measured
# independently, not interchangeable clocks. No timestamp is altered.
VISUAL_MTIME_NEGATIVE_TOLERANCE_SECONDS=.5

def exact_event_epoch(raw):
    try:
        dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
        require(dt.tzinfo is not None,'visual_event_timezone_missing')
        value=dt.timestamp()
        require(math.isfinite(value),'visual_event_timestamp_nonfinite')
        return value
    except (AttributeError,TypeError,ValueError,OverflowError,OSError) as exc:
        raise ValueError('invalid_exact_visual_event_timestamp') from exc

def visual_mtime_offsets(status,cargo,status_mtime,cargo_mtime,dock_stamp,now):
    st=exact_event_epoch(status.get('timestamp'));ct=exact_event_epoch(cargo.get('timestamp'))
    require(0<=ct<=st and dock_stamp<=st<=now,'exact_visual_event_predock_future_or_reordered')
    require(all(type(mt) in (float,int) and math.isfinite(mt) and mt<=now
                for mt in (status_mtime,cargo_mtime)) and status_mtime>=dock_stamp,
            'exact_visual_mtime_predock_or_future')
    offsets=(status_mtime-st,cargo_mtime-ct)
    require(all(delta>=-VISUAL_MTIME_NEGATIVE_TOLERANCE_SECONDS for delta in offsets),
            'snapshot_mtime_predates_authentic_timestamp_beyond_visual_tolerance')
    return offsets

class _SemanticObservationCore(_ObservationCore):
    """No executable proof path; inherited attest/run/_pending refuse."""
    def __init__(self,**kwargs):
        super().__init__(**kwargs)
        self.semantic_anchor=None
        self.semantic_mtime_offsets=None

    def _fresh_evidence(self):
        self._journal()
        # Existing complete-line SnapshotReader establishes journal context;
        # additionally read each current file through the stable-file adapter.
        e=self.snapshot_reader.evidence(None);self._identity(e)
        files=('Market.json','Cargo.json','Status.json')
        first=tuple(self.stable_reader(self.directory/name) for name in files)
        self._journal()
        second=tuple(self.stable_reader(self.directory/name) for name in files)
        require(first==second,'market_status_or_cargo_changed_during_evidence')
        self._journal()
        market,cargo,status=(p[0] for p in second)
        require(market==e.market_json and cargo==e.cargo_json,'market_or_cargo_changed_during_journal_read')
        # Status may have a newer authentic timestamp than first read; never
        # substitute a timestamp or old snapshot; final stable live data used.
        e=replace(e,market_json=market,cargo_json=cargo,status_json=status)
        self._identity(e)
        flags=status.get('Flags');f2=status.get('Flags2')
        require(type(flags) is int and type(f2) is int and flags&DOCKED and flags&MAIN
                and not flags&UNSAFE_FLAGS and not f2&UNSAFE_FLAGS2
                and type(status.get('GuiFocus')) is int and status['GuiFocus']==5,
                'current_market_gui_or_safe_docked_ship_not_verified')
        now=self._clock().wall
        # Stable file mtime is independent of JSON event time. No future writes or
        # market/status files predating the confirmed visit. Cargo may predate
        # the dock when inventory was unchanged; existing count proof remains.
        require(all(type(p[1]) in (int,float) and math.isfinite(p[1]) and p[1]<=now for p in second)
                and second[0][1]>=e.market_record.time and second[2][1]>=self.dock.dock_stamp,
                'snapshot_mtime_predates_visit_or_future')
        # Do not let integer timestamp parsing hide a fractional future or
        # differently ordered Market/Docked event. No Market mtime tolerance.
        dock_epoch=exact_event_epoch(e.dock_record.data.get('timestamp'))
        market_epoch=exact_event_epoch(e.market_record.data.get('timestamp'))
        require(dock_epoch<=market_epoch<=now and
                exact_event_epoch(market.get('timestamp'))==market_epoch and second[0][1]>=market_epoch,
                'exact_market_event_or_mtime_invalid')
        quote_from_market(market,e.context,self.order.commodity,now,self.max_age)
        semantic_status(status,cargo,e.context,self.dock.dock_stamp,now)
        offsets=visual_mtime_offsets(status,cargo,second[2][1],second[1][1],dock_epoch,now)
        # All three payloads and original mtimes must remain identical through
        # preflight and both independently sampled contexts, with unchanged
        # journal anchor and current display corroboration. No timestamp remint.
        if self.semantic_anchor is None:self.semantic_anchor=deepcopy(second)
        else:require(second==self.semantic_anchor,'stable_semantic_snapshot_changed_during_visual_benchmark')
        self.semantic_mtime_offsets=offsets
        return e

    def report_mtime_offsets(self,result):
        if result.visual_match and self.semantic_mtime_offsets is not None:
            st,ct=self.semantic_mtime_offsets
            return replace(result,status_mtime_minus_event_seconds=st,cargo_mtime_minus_event_seconds=ct)
        return result

class SemanticObservationSession(ObservationSession):
    """Read-only measurement; keeps direct OCR instance across independent samples."""
    def sample(self,*,zero_cal,max_age=15,**adapter_kwargs):
        stages={}
        counts={'initial_ocr':0,'fresh_station_ocr':0,'capture':0}
        started=time.perf_counter()
        def timed(name,fn,*args):
            t=time.perf_counter()
            try:return fn(*args)
            finally:stages[name]=stages.get(name,0)+(time.perf_counter()-t)
        def counted(name,fn,*args):
            counts[name]+=1
            return timed(name,fn,*args)
        try:
            a=_SemanticObservationCore(**adapter_kwargs)
            timed('preflight',a.prepare,max_age)
            result=_observe_semantic_pair(a.order,profile_id=a.scope.profile_id,zero_cal=zero_cal,
                reader=lambda im:counted('initial_ocr',self.reader,im),
                station_reader=lambda im:counted('fresh_station_ocr',self.station_reader,im),
                capture=lambda:counted('capture',a.capture),
                attest=lambda rec:timed('independent_context',a.visual_context,rec),
                clock=lambda:a._clock().wall,max_age=max_age)
            result=a.report_mtime_offsets(result)
        except Exception as exc:
            result=SemanticVisualMatch(False,str(exc))
        return BenchmarkSample(result,time.perf_counter()-started,dict(stages),counts['capture'],
                               counts['initial_ocr'],counts['fresh_station_ocr'])
