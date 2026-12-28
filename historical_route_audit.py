"""Bounded read-only historical audit of one Elite Dangerous travel-and-trade task.
A journal outcome match is NOT an autonomous execution receipt or Task completion.
Uses explicit exact identities and the existing strict Task parser. No game inputs,
live observations, external services, or restore/resume mechanism.
"""
from dataclasses import dataclass,asdict
from pathlib import Path
from datetime import datetime,timezone,timedelta
from math import isfinite
import argparse,hashlib,json,re
from elite_task_plan import Task,parse_task
from trade_snapshot_adapter import Cursor,read_events,timestamp,Rejected
from jump_runtime_adapter import JournalContext,apply_records,resolve_fuel_bound
from jump_validation_lab import System

def need(ok,message):
    if not ok:raise Rejected(message)

@dataclass(frozen=True)
class Identity:
    origin:System
    origin_station:str
    origin_market:int
    target:System
    target_body:int
    ship_id:int

def _positive_int(x):return type(x) is int and x>0
def _finite(x):return type(x) in (int,float) and abs(x)<=10**12 and isfinite(x)

def read_jump_trace(path, *, local_date, utc_offset_hours, origin, target, jump_record):
    """Recognize a bounded real app log's exact guard+stop sequence; no claim of action source from journal alone."""
    p=Path(path); need(p.stat().st_size<=2_000_000,"control log too large")
    need(type(utc_offset_hours) is int and -12<=utc_offset_hours<=14,"invalid UTC offset")
    day=datetime.fromisoformat(local_date).replace(tzinfo=timezone(timedelta(hours=utc_offset_hours)))
    patterns=[
        re.compile(r'Gated jump preflight: '+re.escape(origin.name)+r' -> '+re.escape(target.name)+r', fuel=([0-9.]+)/([0-9.]+), max=([0-9.]+)$'),
        re.compile(r'Gated jump authorized once: '+re.escape(target.name)+r'$'),
        re.compile(r'Gated jump: charging confirmed; throttle set$'),
        re.compile(r'FSD Assist trapped generic:Gated jump stopped: unsafe_game_state$')]
    raw=p.read_bytes(); need(len(raw)<=2_000_000,"control log too large")
    found=[]; matches=[]
    for n,line in enumerate(raw.decode("utf-8-sig",errors="strict").splitlines(),1):
        m=re.match(r'(\d\d):(\d\d):(\d\d)\.(\d{3})\s+[A-Z]+\s+(.*)',line)
        if not m:continue
        if m[5].startswith("Gated jump authorized once: ") and m[5]!="Gated jump authorized once: "+target.name:
            found=[];continue
        for i,pat in enumerate(patterns):
            hit=pat.fullmatch(m[5])
            if not hit:continue
            if i==0:found=[]
            if i!=len(found):found=[];continue
            when=day.replace(hour=int(m[1]),minute=int(m[2]),second=int(m[3]),microsecond=int(m[4])*1000).timestamp()
            found.append((when,n,hit.groups()))
            if len(found)==4:
                t=[x[0] for x in found]
                if t==sorted(t) and t[0]<=t[1]<=t[2]<=t[3]<jump_record.time<=t[1]+90:
                    fuel,cap,maxfuel=map(float,found[0][2])
                    matches.append({"classification":"guarded_runtime_issued_safety_stopped","log_file":p.name,
                        "log_sha256":hashlib.sha256(raw).hexdigest(),"start_identity":jump_record.identity,
                        "origin":asdict(origin),"target":asdict(target),
                        "line_numbers":[x[1] for x in found],
                        "stage_times_utc":[datetime.fromtimestamp(z,timezone.utc).isoformat() for z in t],
                        "initial_fuel_tons":fuel,"capacity_tons":cap,"maxfuel_tons":maxfuel,
                        "automatic_resume":False})
    return matches[0] if len(matches)==1 else None

def audit(records,task,identity,start,end,*,trace=None):
    need(isinstance(task,Task) and task.cycles==1 and tuple(x.kind for x in task.stages)==
         ('fly_to_system','fly_to_station','dock','buy','sell'),"expected one exact travel, dock, buy, sell task")
    need(isinstance(identity,Identity) and identity.origin!=identity.target and _positive_int(identity.ship_id)
         and _positive_int(identity.origin_market) and _positive_int(identity.target_body),"invalid replay identities")
    need(type(start) is int and type(end) is int and 0<end-start<=task.max_seconds,"invalid replay time budget")
    sys_stage,stn,dock,buy,sell=task.stages
    need(sys_stage.system==identity.target.name and buy.commodity==sell.commodity and buy.amount==sell.amount,
        "task mismatches target or roundtrip commodity")
    need(0<len(records)<=10000,"invalid record count")
    seq=0;last=0;prior=[];window=[];files=set();off=-1
    for r in records:
        if r.time>end:break
        need(r.sequence==seq+1 and r.time>=last and r.offset>=0,"noncontiguous journal")
        if r.file in files:need(r.offset>off,"journal offsets moved backwards")
        else:need(len(files)==0,"replay requires one bounded journal file")
        files.add(r.file);off=r.offset;seq=r.sequence;last=r.time
        (prior if r.time<start else window).append(r)
    need(bool(prior) and bool(window),"replay requires session prefix and observation window")
    ctx=apply_records(JournalContext(),prior)
    need(ctx.session_active and ctx.current==identity.origin and ctx.loadout is not None
         and ctx.loadout.ship_id==identity.ship_id,"unverified prior session/current ship")
    bound=resolve_fuel_bound(ctx.loadout)
    need(ctx.loadout.fuel_capacity>=task.min_fuel,"task fuel reserve exceeds capacity")
    expected=['NavRouteClear','NavRoute','Undocked','StartJump','NavRouteClear','FSDJump',
              'SupercruiseDestinationDrop','SupercruiseExit','DockingRequested','DockingGranted','Docked',
              'RefuelAll','Market','MarketBuy','Cargo','MarketSell','Cargo']
    observed={};milestones=[];i=0;target_seen=False
    def mark(r,classification='journal_only_supervised_or_unknown',**kwargs):
        milestones.append({"event":r.data['event'],"identity":r.identity,"utc":r.data['timestamp'],
            "classification":classification,**kwargs})
    conflict={'LoadGame','Shutdown','Died','Resurrect','Location','CarrierJump','ShipyardNew','ShipyardSwap','ShipyardBuy',
        'Loadout','ModuleBuy','ModuleSell','ModuleSwap','EngineerCraft','ModuleStore','ModuleRetrieve','MassModuleStore',
        'Interdicted','Interdiction','EscapeInterdiction','DockingDenied','DockingCancelled','DockingTimeout','SupercruiseEntry',
        'Repair','RepairAll','RestockVehicle','Rearm','RefuelPartial'}
    for r in window:
        d=r.data;k=d['event'];need(k not in conflict,"intervening conflicting event: "+k)
        if k=='FSDTarget':
            need(i<4 and System.from_event(d,'Name')==identity.target and type(d.get('RemainingJumpsInRoute')) is int
                and d['RemainingJumpsInRoute']==1,"conflicting/non-direct FSDTarget")
            target_seen=True;mark(r);continue
        if k not in expected:continue
        need(i<len(expected) and k==expected[i],"unexpected ordered event: "+k)
        if i==0:
            need(ctx.direct_retention is not None and ctx.direct_retention.target==identity.target,"no exact prior one-hop target")
        elif i==1:
            need(ctx.direct_retention.target_stamp<=observed['NavRouteClear0'].time<=r.time<=ctx.direct_retention.target_stamp+180,"route replot outside window")
        elif k=='Undocked':
            need(d.get('StationName')==identity.origin_station and d.get('MarketID')==identity.origin_market
                and not d.get('Taxi') and not d.get('Multicrew'),"origin station mismatch")
        elif k=='StartJump':
            need(target_seen and d.get('JumpType')=='Hyperspace' and not d.get('Taxi') and not d.get('Multicrew')
                 and System.from_event(d)==identity.target,"wrong hyperspace start")
            if trace:
                need(trace.get("classification")=="guarded_runtime_issued_safety_stopped" and trace.get("start_identity")==r.identity
                    and trace.get("origin")==asdict(identity.origin) and trace.get("target")==asdict(identity.target),"control trace identity mismatch")
        elif k=='FSDJump':
            need(System.from_event(d)==identity.target and not d.get('Taxi') and not d.get('Multicrew'),"wrong hyperspace arrival")
            used=d.get('FuelUsed');level=d.get('FuelLevel')
            need(_finite(used) and _finite(level) and 0<used<=bound.value and task.min_fuel<=level<=ctx.loadout.fuel_capacity,
                "jump fuel mismatch")
            if trace:
                need(abs(trace['capacity_tons']-ctx.loadout.fuel_capacity)<.001 and abs(trace['maxfuel_tons']-bound.value)<.001
                    and -.001<=trace['initial_fuel_tons']-used-level<=.25,"guarded jump fuel delta mismatch")
        elif k=='SupercruiseDestinationDrop':
            need(d.get('Type')==stn.station and d.get('MarketID')==stn.market and type(d.get('Threat')) is int and d['Threat']==0,
                 "station drop identity mismatch")
        elif k=='SupercruiseExit':
            need(System.from_event(d)==identity.target and d.get('Body')==stn.station and d.get('BodyID')==identity.target_body
                and d.get('BodyType')=='Station' and not d.get('Taxi') and not d.get('Multicrew'),"station exit identity mismatch")
        elif k in ('DockingRequested','DockingGranted','Docked','Market'):
            need(d.get('StationName')==stn.station and d.get('MarketID')==stn.market,"station/market identity mismatch")
            if k=='DockingGranted':need(_positive_int(d.get('LandingPad')),"invalid landing pad")
            if k=='Docked':need(System.from_event(d)==identity.target and not d.get('Taxi') and not d.get('Multicrew'),"wrong docking system")
            if k=='Market':need(d.get('StarSystem')==identity.target.name,"wrong market system")
        elif k=='RefuelAll':
            need(type(d.get('Cost')) is int and d['Cost']>=0 and _finite(d.get('Amount')) and 0<d['Amount']<=ctx.loadout.fuel_capacity,
                 "invalid refuel event")
        elif k=='MarketBuy':
            need(d.get('MarketID')==buy.market and d.get('Type')==buy.commodity and d.get('Count')==buy.amount and
                 _positive_int(d.get('BuyPrice')) and d['BuyPrice']<=buy.unit_price and d.get('TotalCost')==buy.amount*d['BuyPrice']
                 and d['TotalCost']<=buy.budget,"buy fill mismatch")
        elif k=='MarketSell':
            need(d.get('MarketID')==sell.market and d.get('Type')==sell.commodity and d.get('Count')==sell.amount and
                 _positive_int(d.get('SellPrice')) and d['SellPrice']>=sell.unit_price and d.get('TotalSale')==sell.amount*d['SellPrice'],
                 "sell fill mismatch")
        elif k=='Cargo':
            need(d.get('Vessel')=='Ship' and type(d.get('Count')) is int and
                d['Count']==(buy.amount if i==14 else 0),"post-trade aggregate cargo mismatch")
        observed[k+str(i)]=r
        classification='guarded_runtime_issued_safety_stopped' if trace and k in ('StartJump','FSDJump') else 'journal_only_supervised_or_unknown'
        mark(r,classification);i+=1
    need(i==len(expected),"incomplete journal milestone chain")
    bought=observed['MarketBuy13'].data;sold=observed['MarketSell15'].data;fuel=observed['FSDJump5'].data;refuel=observed['RefuelAll11'].data
    blockers=['no historical fresh HUD/alignment/resource/quote/credit/price-budget evidence for live RouteTask authorization (aggregate Cargo count alone is not exact starting inventory)',
              'journal proves refuel but not repair/rearm completion or verified zero-cost service skips',
              'arrival after safety stop is not safe postarrival clearance',
              'journal events cannot distinguish operator/native automation for station/docking/service/trade',
              'no single runtime route executor receipt; historical task is not a resumption token']
    out={"status":"historical_journal_outcome_matches_task","task_digest":task.digest,"autonomous_route_verified":False,
         "runtime_route_completion":False,"automatic_resume":False,"ship_id":identity.ship_id,
         "origin":asdict(identity.origin),"target":asdict(identity.target),"station":stn.station,"market_id":stn.market,
         "body_id":identity.target_body,"pad":observed['DockingGranted9'].data['LandingPad'],
         "fuel_bound":bound.value,"fuel_used":fuel['FuelUsed'],"arrival_fuel":fuel['FuelLevel'],
         "refuel_cost_cr":refuel['Cost'],"refuel_amount_tons":refuel['Amount'],"buy_cost_cr":bought['TotalCost'],
         "sell_proceeds_cr":sold['TotalSale'],"realized_trade_delta_cr":sold['TotalSale']-bought['TotalCost'],
         "net_after_observed_refuel_cr":sold['TotalSale']-bought['TotalCost']-refuel['Cost'],
         "chronological_milestones":milestones,"control_trace":trace,"remaining_blockers":blockers}
    out["audit_digest"]=hashlib.sha256(json.dumps(out,sort_keys=True,allow_nan=False).encode()).hexdigest()
    return out

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--journal-dir',type=Path,required=True);p.add_argument('--journal-file',required=True)
    p.add_argument('--task',type=Path,required=True);p.add_argument('--identity',type=Path,required=True)
    p.add_argument('--start-utc',required=True);p.add_argument('--end-utc',required=True)
    p.add_argument('--jump-log',type=Path);p.add_argument('--log-date');p.add_argument('--utc-offset-hours',type=int)
    a=p.parse_args(argv)
    try:
        need(re.fullmatch(r'Journal\.[0-9T.-]+\.log',a.journal_file) is not None,"invalid exact journal basename")
        need(a.task.stat().st_size<=1_000_000 and a.identity.stat().st_size<=4096,"oversized task/identity")
        t=parse_task(a.task.read_text(encoding='utf-8-sig'));d=json.loads(a.identity.read_text(encoding='utf-8-sig'))
        identity=Identity(System(**d['origin']),d['origin_station'],d['origin_market'],System(**d['target']),d['target_body'],d['ship_id'])
        start=timestamp(a.start_utc);end=timestamp(a.end_utc)
        b=read_events(a.journal_dir,Cursor(a.journal_file),max_records=10000)
        need(not b.pending_line and not b.capped,"incomplete/capped journal")
        trace=None
        if a.jump_log:
            jumps=[r for r in b.records if start<=r.time<=end and r.data['event']=='StartJump']
            need(len(jumps)==1 and a.log_date and a.utc_offset_hours is not None,"jump trace requires one exact start and timezone")
            trace=read_jump_trace(a.jump_log,local_date=a.log_date,utc_offset_hours=a.utc_offset_hours,origin=identity.origin,target=identity.target,jump_record=jumps[0])
            need(trace is not None,"control trace not verified")
        report=audit(b.records,t,identity,start,end,trace=trace)
        print(json.dumps(report,indent=2,ensure_ascii=True,allow_nan=False));return 0
    except (ValueError,TypeError,KeyError,OSError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc),"automatic_resume":False}));return 2

if __name__=="__main__":raise SystemExit(main())
