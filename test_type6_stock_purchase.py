"""Offline exact receipt-to-Loadout proof tests, no live game actions."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from jump_runtime_adapter import (JournalContext, apply_records, resolve_fuel_bound, loadout_from_event, STOCK_4A_ITEM)
from trade_snapshot_adapter import Rejected

def event(name, **kwargs):
    return dict(event=name, **kwargs)

def purchase(**kwargs):
    d=event('ModuleBuy',Ship='type6',ShipID=12,Slot='FrameShiftDrive',
            BuyItem='$int_hyperdrive_overcharge_size4_class5_name;',BuyPrice=1883794,
            StoredItem='$int_hyperdrive_size4_class1_name;')
    return dict(d,**kwargs)

def loadout(**kwargs):
    return dict(event('Loadout',Ship='type6',ShipID=12,FuelCapacity={'Main':16},
                Modules=[dict(Slot='FrameShiftDrive',Item=STOCK_4A_ITEM,Value=19381)]),**kwargs)

def run(*events, context=None, times=None):
    ctx=context or JournalContext()
    if times is None:times=[i*30 for i in range(len(events))]
    return apply_records(ctx,[SimpleNamespace(sequence=ctx.sequence+i+1,time=1000+t,data=d)
                              for i,(d,t) in enumerate(zip(events,times))])

class ExactType6ProofTest(unittest.TestCase):
    def fresh(self):return run(event('LoadGame',Ship='type6',ShipID=12))
    def test_exact_purchase_and_loadout(self):
        c=run(purchase(), loadout(),context=self.fresh())
        b=resolve_fuel_bound(c.loadout)
        self.assertEqual(b.value,3.2)
        self.assertIn('d0f20ca17805588d77c1978fff99a01280dc2d22',b.source)
        self.assertEqual(c.loadout.stock_purchase.sequence,2)
        self.assertEqual(c.loadout.stock_purchase.loadout_sequence,3)
        self.assertEqual(resolve_fuel_bound(run(loadout(),context=c).loadout).value,3.2)
    def test_no_receipt_means_unknown(self):
        with self.assertRaises(Rejected):resolve_fuel_bound(loadout_from_event(loadout()))
    def test_wrong_purchase(self):
        for d in (purchase(BuyPrice=19381), purchase(ShipID=99), purchase(BuyItem='$int_hyperdrive_size4_class5_name;'), purchase(StoredItem='unknown')):
            with self.subTest(d=d):
                with self.assertRaises(Rejected):resolve_fuel_bound(run(d,loadout(),context=self.fresh()).loadout)
    def test_install_timeout(self):
        with self.assertRaises(Rejected):resolve_fuel_bound(run(purchase(),loadout(),context=self.fresh(),times=[0,121]).loadout)
    def test_engineering_even_empty_is_not_a_stock_confirmation(self):
        for engineering in ({},{'BlueprintName':'FSD_LongRange'}):
            d=loadout();d['Modules'][0]['Engineering']=engineering
            with self.assertRaises(Rejected):resolve_fuel_bound(run(purchase(),d,context=self.fresh()).loadout)
    def test_change_invalidates_proof(self):
        for e in ('ModuleBuy','ModuleSwap','EngineerCraft','ModuleStore','ShipyardSwap','Shutdown','Resurrect','LoadGame'):
            c=run(purchase(),loadout(),context=self.fresh())
            changed=event(e,ShipID=12)
            c=run(changed,loadout(),context=c)
            with self.assertRaises(Rejected):resolve_fuel_bound(c.loadout)
    def test_other_ship_or_changed_fingerprint_rejected(self):
        c=run(purchase(),loadout(),context=self.fresh())
        for info in (replace(c.loadout,ship_id=13),replace(c.loadout,fsd_fingerprint='other'),replace(c.loadout,fsd_value=1932096)):
            with self.assertRaises(Rejected):resolve_fuel_bound(info)
if __name__=='__main__':unittest.main()
