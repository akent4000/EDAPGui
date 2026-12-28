"""Synthetic-only regression extension for public multicycle harness.

No duplicate executor or simulation implementation. All mutations affect
invented observations supplied to the original pure validators only.
"""
import copy
from dataclasses import replace
from unittest import TestCase, main
from unittest.mock import patch

import synthetic_multicycle_sim as sim
from route_task_orchestrator import RouteTask
from jump_validation_lab import System

CYCLES=sim.MAX_CYCLES
LEGS=2*CYCLES

def prefix_copies():
    """Each prefix is independently generated and serialized by the published simulator."""
    return [sim.simulate(CYCLES,stop_after=k) for k in range(LEGS+1)]

def mutate_market(e,kind):
    if kind=="stale_market":
        return replace(e,market_json=dict(e.market_json,timestamp=sim.stamp(-100)))
    if kind=="stale_status":
        return replace(e,status_json=dict(e.status_json,timestamp=sim.stamp(-100)))
    if kind=="cargo_mismatch":
        return replace(e,status_json=dict(e.status_json,Cargo=e.status_json["Cargo"]+1))
    if kind=="insufficient_stock":
        return replace(e,market_json=dict(e.market_json,
            Items=[dict(e.market_json["Items"][0],Stock=1)]))
    raise AssertionError("unknown fixture mutation")

class ExtendedMatrix(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prefixes=prefix_copies()

    def guard_flags(self,r):
        self.assertIs(r["synthetic_only"],True)
        self.assertIs(r["authorizes_input"],False)
        self.assertIs(r["automatic_resume"],False)

    def verify_partial(self,r,k,extra,confirmed,reason):
        self.guard_flags(r)
        self.assertEqual(r["completed_legs"],k-1)
        self.assertEqual(r["completed_cycles"],(k-1)//2)
        self.assertEqual(r["stopped"]["leg"],k)
        self.assertTrue(r["stopped"]["unknown_requires_review"])
        self.assertIn(reason,r["stopped"]["reason"])
        self.assertIsNone(r["last_completed_boundary"])
        self.assertEqual(r["effect_count"],k-1+extra)
        self.assertEqual(r["effect_count"],r["unique_effects"])
        self.assertEqual(r["confirmed_trades"],k-1+confirmed)
        self.assertEqual([x["leg"] for x in r["current_effects"]],list(range(1,k+extra)))
        prefix=self.prefixes[k-1]
        self.assertEqual(r["current_effects"][:k-1],prefix["current_effects"])
        journal=r["current_journal"]
        self.assertEqual(journal[:len(prefix["current_journal"])],prefix["current_journal"])
        self.assertEqual([x["sequence"] for x in journal],list(range(1,len(journal)+1)))
        self.assertEqual(len({(x["file"],x["offset"],x["sequence"]) for x in journal}),len(journal))
        self.assertEqual(len({x["file"] for x in journal}),1)

    def test_existing_faults_each_16_leg_direct_and_after_adjacent_restart(self):
        # 5 faults * 16 legs * 2 entry paths = 160 independently evaluated
        # complete deterministic virtual runs, including buy and sell legs.
        reasons={
            "duplicate_trade_receipt":"multiple possible trade events",
            "wrong_market_receipt":"market journal event differs",
            "unexpected_service":"unexpected_transaction",
            "wrong_undocked":"duplicate or wrong undocked event",
            "missing_trade_receipt":"transaction evidence deadline",
        }
        for k in range(1,LEGS+1):
            prefix=self.prefixes[k-1]
            raw=sim.js(prefix["last_completed_boundary"])
            for fault,reason in reasons.items():
                with self.subTest(leg=k,fault=fault):
                    before=copy.deepcopy(prefix)
                    direct=sim.simulate(CYCLES,fault=fault,fault_leg=k)
                    resumed=sim.simulate(CYCLES,fault=fault,fault_leg=k,checkpoint_text=raw)
                    self.assertEqual(resumed,direct)
                    self.assertEqual(prefix,before)
                    extra=int(fault!="unexpected_service")
                    confirmed=int(fault=="wrong_undocked")
                    self.verify_partial(direct,k,extra,confirmed,reason)
                    if extra:
                        price=100 if k%2 else 135
                        gross=(-1 if k%2 else 1)*sim.AMOUNT*price
                        self.assertEqual(direct["credits"],prefix["credits"]-6+gross)
                        self.assertEqual(direct["cargo"],prefix["cargo"]+(sim.AMOUNT if k%2 else -sim.AMOUNT))
                        self.assertEqual(direct["fuel"],sim.FUEL_CAPACITY)
                    else:
                        self.assertEqual(direct["credits"],prefix["credits"])
                        self.assertEqual(direct["cargo"],prefix["cargo"])
                        self.assertEqual(direct["fuel"],sim.FUEL_CAPACITY-1)

    def test_multi_restart_chain_then_fault_or_success(self):
        # Two non-adjacent restart hops and a fault beyond those boundaries.
        at3=self.prefixes[3]
        at8=sim.simulate(CYCLES,checkpoint_text=sim.js(at3["last_completed_boundary"]),stop_after=8)
        at12=sim.simulate(CYCLES,checkpoint_text=sim.js(at8["last_completed_boundary"]),stop_after=12)
        self.assertEqual(at12,self.prefixes[12])
        final=sim.simulate(CYCLES,checkpoint_text=sim.js(at12["last_completed_boundary"]))
        self.assertEqual(final,self.prefixes[-1])
        self.assertEqual(final["effect_count"],LEGS)
        for fault in sim.FAULTS:
            with self.subTest(fault=fault):
                resumed=sim.simulate(CYCLES,checkpoint_text=sim.js(at12["last_completed_boundary"]),
                                     fault=fault,fault_leg=16)
                direct=sim.simulate(CYCLES,fault=fault,fault_leg=16)
                self.assertEqual(resumed,direct)
        # A fault outside the requested resumed interval must not be silently ignored.
        for k in (3,8,12,16):
            raw=sim.js(self.prefixes[k]["last_completed_boundary"])
            with self.assertRaises(sim.SimulationStopped):
                sim.simulate(CYCLES,checkpoint_text=raw,fault=sim.FAULTS[0],fault_leg=k)
        with self.assertRaises(sim.SimulationStopped):
            sim.simulate(CYCLES,stop_after=3,fault=sim.FAULTS[0],fault_leg=4)

    def test_new_market_evidence_faults_through_actual_pretrade_gate(self):
        # Keep the actual RouteTask authorization and trade validators intact;
        # intercept ONLY the supplied artificial evidence and only on target leg.
        original=RouteTask.authorize_trade
        conditions={"stale_market":"market snapshot not confirmed",
                    "stale_status":"stale or reordered status/cargo snapshots",
                    "cargo_mismatch":"cargo count disagreement",
                    "insufficient_stock":"exact amount unavailable within limits"}
        for k in (1,2,7,8,15,16): # both sides at beginning/middle/end
            for kind,reason in conditions.items():
                if kind=="insufficient_stock" and k%2==0:
                    continue # displayed sell demand is deliberately not a stock cap
                with self.subTest(leg=k,kind=kind):
                    calls=[]
                    def amended(self,e,r,batch,now,*,wall_time,foreground):
                        if e.preview.frame_id=="virtual-market-"+str(k-1):
                            calls.append(e.preview.side)
                            e=mutate_market(e,kind)
                        return original(self,e,r,batch,now,wall_time=wall_time,foreground=foreground)
                    prefix=self.prefixes[k-1]
                    with patch.object(RouteTask,"authorize_trade",amended):
                        direct=sim.simulate(CYCLES)
                        resumed=sim.simulate(CYCLES,checkpoint_text=sim.js(prefix["last_completed_boundary"]))
                    self.assertEqual(calls,["buy" if k%2 else "sell"]*2)
                    self.verify_partial(direct,k,0,0,reason)
                    self.assertEqual(direct,resumed)
                    # Normal verified servicing happened, but the corrupt pretrade
                    # evidence prevented all claim/effect/cargo changes.
                    self.assertEqual(direct["credits"],prefix["credits"]-6)
                    self.assertEqual(direct["cargo"],prefix["cargo"])
                    self.assertEqual(direct["fuel"],sim.FUEL_CAPACITY)

    def test_wrong_target_reaches_actual_jump_validator(self):
        original=RouteTask.authorize_jump
        for k in (1,2,9,16):
            with self.subTest(leg=k):
                s=sim.resume_from_checkpoint(sim.js(self.prefixes[k-1]["last_completed_boundary"]))
                calls=[]
                def altered(self,e,r,proof,now,*,mode="guarded_runtime"):
                    calls.append(True)
                    wrong=System("Synthetic Wrong Destination",90003)
                    return original(self,replace(e,observation=replace(e.observation,target=wrong)),
                                    r,proof,now,mode=mode)
                with patch.object(RouteTask,"authorize_jump",altered):
                    self.assertFalse(s.leg())
                self.assertEqual(calls,[True])
                r=s.report()
                self.verify_partial(r,k,0,0,"target")
                self.assertEqual(r["current_effects"],self.prefixes[k-1]["current_effects"])
                with self.assertRaises(sim.SimulationStopped):
                    s.leg()

    def test_coherent_alternative_virtual_resource_baseline(self):
        # Noncanonical initial fixtures (not restart checkpoints). The balance
        # or fuel and synthetic boundary match each other; a real pure reserve
        # gate must reject, not the harness's boundary-drift check.
        for attr,value,reason in (
            ("fuel",5,"fuel_budget"),
            ("credits",390,"exact amount unavailable within limits"),
        ):
            with self.subTest(resource=attr):
                s=sim.Simulator(1)
                setattr(s,attr,value)
                s.next_boundary[attr]=value
                self.assertFalse(s.leg())
                out=s.report()
                self.guard_flags(out)
                self.assertIn(reason,out["stopped"]["reason"])
                self.assertEqual(out["effect_count"],0)
                self.assertEqual(out["confirmed_trades"],0)
                self.assertEqual(out["completed_legs"],0)
                self.assertEqual(out["cargo"],0)
                self.assertIsNone(out["last_completed_boundary"])
                self.assertEqual(len(s.tokens),0)
                self.assertEqual(len(s.receipts),0)

if __name__=="__main__":
    main()
