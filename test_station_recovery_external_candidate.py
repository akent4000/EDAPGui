import unittest,json
from datetime import datetime,timezone
from dataclasses import replace
from station_recovery_external_candidate import *
from station_task_orchestrator import TaskTarget
from docking_evidence_adapter import Cursor as TaskCursor,LocaleEvidence
from trade_snapshot_adapter import Record
from jump_validation_lab import System
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2SupercruiseAssistActive
from station_reentry_recommendation import EXPIRED_REASON

SYS=System("Synthetic System",123);NAME="Synthetic Station"
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def build():
    rr=tuple(Record("fixture",i*100,i,dict(timestamp=stamp(t),event=kind,**d)) for i,(t,kind,d) in enumerate((
        (900,"LoadGame",{}),(901,"Location",dict(SystemAddress=123,StarSystem=SYS.name)),
        (902,"Loadout",dict(ShipID=6,Ship="type9")),
        (903,"FSSSignalDiscovered",dict(IsStation=True,SignalName=NAME,SystemAddress=123,SignalType="StationOrbis"))
    ),1))
    proof=StationProof(SYS,21,NAME,"StationOrbis",rr[-1].identity,903,900,901)
    scope=Identity(123,21,NAME,canonical_digest(proof),6,11,"a"*64)
    task=StationTask(TaskTarget(SYS,NAME,21,55),LocaleEvidence("en","Request Docking",True))
    task.cursor=TaskCursor("fixture",4);task.pending=Token(1,"align_station_test_only",task.cursor,SYS,NAME,21,90)
    task.phase=Phase.UNCERTAIN
    stop=Stop("run1",scope,"Status.json incomplete during recent write","align",EXPIRED_REASON,4.005,100.,1000.,
              "c"*64,999_000_000_000,"d"*64,True,True,True,True)
    receipt=ReleaseProof(stop,task.pending,22,(),False,False,False,True)
    cursor=Cursor("fixture",500,4,"fake-anchor");batch=Batch(rr,cursor)
    w=Window(11,22,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,2560,1600))
    def sample(i,flags2=0):
        raw=json.dumps(dict(event="Status",timestamp=stamp(1000+i),Flags=FlagsInMainShip|FlagsSupercruise,
                            Flags2=flags2,GuiFocus=0,Destination=dict(System=123,Body=21,Name=NAME))).encode()
        meta=(100,len(raw),int((1000+i+.1)*1e9))
        pixels=("actual fixture"+str(i)).encode()
        vis=VisualProof(sha(pixels),100+i+.15,w,scope.layout_id,30.,True,"WARN_CENTER",.8,True)
        return Sample(StableStatus(raw,meta,meta,meta,100+i+.1),batch,cursor,proof,w,w,pixels,vis,
                      True,False,False,100+i+.2,1000+i+.2)
    return task,receipt,sample
class ExternalRecoveryTests(unittest.TestCase):
    def make(self):
        t,r,s=build();return t,r,s,ExternalRecovery(t,r,automation_authorized=True)
    def eval(self,e,s,now=102.21):
        d=e.evaluate(s,now_mono=now,next_run_id="new-run")
        self.assertFalse(d.authorizes_input)
        return d
    def test_exact_fresh_candidate_does_not_change_old_task(self):
        t,r,s,e=self.make();before=t.checkpoint()
        self.assertEqual(self.eval(e,(s(1),s(2))).state,"new_preflight_candidate")
        self.assertEqual(t.checkpoint(),before)
        self.assertEqual(self.eval(e,(s(1),s(2))).state,"terminal_hold")
    def test_torn_status_only_read_again(self):
        t,r,s,e=self.make()
        a=s(1);broken=replace(a,status=replace(a.status,path_now=(100,len(a.status.raw),0)))
        self.assertEqual(self.eval(e,(broken,s(2))).state,"observe_only")
        self.assertEqual(self.eval(e,(s(1),s(2))).state,"new_preflight_candidate")
    def test_native_sca_never_retargets_or_aligns(self):
        t,r,s,e=self.make()
        self.assertEqual(self.eval(e,(s(1,Flags2SupercruiseAssistActive),s(2,Flags2SupercruiseAssistActive))).state,"observe_native_sca_only")
        self.assertEqual(self.eval(e,(s(1),s(2))).state,"terminal_hold")
    def test_unjoined_watchdog_rejected(self):
        t,r,s=build()
        with self.assertRaises(Rejected):ExternalRecovery(t,replace(r,watchdog_alive=True),automation_authorized=True)
    def test_other_assist_rejected(self):
        t,r,s,e=self.make()
        self.assertEqual(self.eval(e,(s(1),replace(s(2),other_assists=True))).state,"terminal_hold")
    def test_wrong_window_rejected(self):
        t,r,s,e=self.make();b=s(2)
        self.assertEqual(self.eval(e,(s(1),replace(b,after_window=replace(b.after_window,pid=33)))).state,"terminal_hold")
    def test_changed_journal_rejected(self):
        t,r,s,e=self.make();b=s(2)
        self.assertEqual(self.eval(e,(s(1),replace(b,journal_after=replace(b.journal_after,sequence=5)))).state,"terminal_hold")
    def test_visual_replayed_bytes_rejected(self):
        t,r,s,e=self.make()
        self.assertEqual(self.eval(e,(s(1),replace(s(2),frame_pixels=s(1).frame_pixels))).state,"terminal_hold")
    def test_deadline(self):
        t,r,s,e=self.make()
        self.assertEqual(self.eval(e,(s(1),s(2)),107).state,"terminal_hold")
if __name__=="__main__":unittest.main()
