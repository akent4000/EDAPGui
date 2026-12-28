"""Read-only live native SCA approach observer for the Type-6 trial."""
from pathlib import Path
import time,json
from jump_runtime_adapter import _latest_session_cursor,_stable_json,TransientSnapshot
from trade_snapshot_adapter import read_events
from station_approach_sequence import StationApproach,ApproachTarget,FlightObservation,Phase
from docking_evidence_adapter import Cursor,LocaleEvidence
from game_hud_diagnostic import windows_reader,validate_window
from EDAP_data import FlagsSupercruise,Flags2SupercruiseAssistActive
DIR=Path.home()/'Saved Games'/'Frontier Developments'/'Elite Dangerous'
TARGETS={'hennepin':(ApproachTarget('Anandini',5581209342674,'Hennepin Terminal',3226702336),13),'havilland':(ApproachTarget('Pegasi Sector ID-G a12-3',58129697753944,"Havilland's Inheritance",4262249475),21)}
TARGETS['witt']=(ApproachTarget('Pegasi Sector ID-G a12-3',58129697753944,'Witt Town',4316768771),22)
TARGET,TARGET_BODY=TARGETS['hennepin']
SHIP_ID,SHIP_TYPE=12,'type6'
def context(b):
    ld=[r.data for r in b.records if r.data.get('event')=='Loadout'][-1]
    j=[r.data for r in b.records if r.data.get('event') in ('Location','FSDJump','CarrierJump')][-1]
    if ld.get('ShipID')!=SHIP_ID or ld.get('Ship')!=SHIP_TYPE or j.get('SystemAddress')!=TARGET.address:raise ValueError('wrong active test ship/system')
    modules={x.get('Item'):x for x in ld.get('Modules',[])}
    sca=modules.get('int_supercruiseassist') or modules.get('int_supercruiseassist_size1_class1')
    adc=modules.get('int_dockingcomputer_advanced')
    if not sca or sca.get('On') is not True or not adc or adc.get('On') is not True:raise ValueError('SCA/ADC not verified')
    return {'cur_star_system':j['StarSystem'],'has_supercruise_assist':True,'has_adv_dock_comp':True}
def status(base):
    w=windows_reader();validate_window(w)
    for i in range(3):
        try:s,_=_stable_json(DIR/'Status.json');break
        except TransientSnapshot:
            if i==2:raise
            time.sleep(.05)
    d=s.get('Destination') or {}
    s=dict(s,Destination_System=d.get('System'),Destination_Body=d.get('Body'),Destination_Name=d.get('Name'))
    ship=dict(base,status='in_supercruise' if s['Flags']&FlagsSupercruise else 'in_space')
    return FlightObservation(s,ship,time.monotonic(),True)
def main():
    import argparse
    global TARGET,TARGET_BODY,SHIP_ID,SHIP_TYPE
    p=argparse.ArgumentParser();p.add_argument('--target',choices=TARGETS,default='hennepin');args=p.parse_args();TARGET,TARGET_BODY=TARGETS[args.target]
    if args.target=='witt':SHIP_ID,SHIP_TYPE=6,'type9'
    b=read_events(DIR,_latest_session_cursor(DIR));base=context(b); c=b.cursor
    o=status(base)
    if not o.status.get('Flags2',0)&Flags2SupercruiseAssistActive or o.status['Destination_Body']!=TARGET_BODY:raise ValueError('native SCA not currently active for exact target')
    a=StationApproach(TARGET,LocaleEvidence('ru','',False),approach_seconds=600)
    if not a.begin(o,Cursor(c.file,c.sequence),time.monotonic()):raise ValueError(a.reason)
    print(json.dumps({'phase':a.phase.value,'target':TARGET.station}),flush=True)
    while a.phase not in (Phase.COMPLETE,Phase.FAILED,Phase.WAIT_DOCK_EVIDENCE):
        now=time.monotonic()
        b=read_events(DIR,c)
        if b.pending_line or b.capped:raise ValueError('unverified journal tail')
        for r in b.records:
            a.event(Cursor(r.file,r.sequence),r.data,now)
            if r.data.get('event') in ('SupercruiseDestinationDrop','SupercruiseExit','Interdicted','HeatDamage','HullDamage'):
                print(json.dumps({'event':r.data,'phase':a.phase.value}),flush=True)
        c=b.cursor
        o=status(base)
        a.observe(o,time.monotonic())
        if a.phase in (Phase.FAILED,Phase.WAIT_DOCK_EVIDENCE):break
        time.sleep(.5)
    print(json.dumps({'phase':a.phase.value,'reason':a.reason,'market_id':a.drop_market_id,'cursor':a.cursor.__dict__}),flush=True)
if __name__=='__main__':main()
