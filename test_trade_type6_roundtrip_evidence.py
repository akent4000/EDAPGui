"""Regression of recorded Type-6 transaction data; no live game operations.

Before timestamp not preserved in the user-visible fixture, so the test
explicitly uses a synthetic preceding second. Recorded event/snapshot
timestamps, amounts, prices, balances and cargo are exact.
"""
import unittest
from datetime import datetime
from trade_snapshot_adapter import Record,JournalState,reconcile_after,timestamp
from trade_validation_lab import Plan,Replay,State

MARKET=3226702336
ITEM="basicmedicines"

def record(ts,event,**d):
    return {"timestamp":"2026-12-27T"+ts+"Z","event":event,**d}

class RecordedType6RoundtripTests(unittest.TestCase):
    def test_recorded_buy_and_sell_two_second_lag(self):
        cases=[
            ("buy","21:40:29","21:40:31",199,212401058,212400859,{}, {ITEM:1}),
            ("sell","21:42:39","21:42:41",180,212400859,212401039,{ITEM:1}, {}),
        ]
        for n,(side,evtime,ct,price,before,after,beforecargo,aftercargo) in enumerate(cases):
            with self.subTest(side=side):
                event=record(evtime,"MarketBuy" if side=="buy" else "MarketSell",MarketID=MARKET,
                             Type=ITEM,Count=1,**({"BuyPrice":price,"TotalCost":price}
                             if side=="buy" else {"SellPrice":price,"TotalSale":price,"AvgPricePaid":199}))
                event_t=timestamp(event["timestamp"])
                baseline=State(event_t-1,MARKET,True,50,before,beforecargo)
                plan=Plan(side,MARKET,ITEM,1,price,baseline,True)
                status=record(evtime,"Status",Flags=151060493,GuiFocus=5,Cargo=sum(aftercargo.values()),Balance=after)
                cargo=record(ct,"Cargo",Vessel="Ship",Count=sum(aftercargo.values()),
                             Inventory=[{"Name":k,"Count":v,"Stolen":0} for k,v in aftercargo.items()])
                result=reconcile_after(plan,[Record("Journal.recorded-fixture.log",0,n+1,event)],
                    status,cargo,JournalState(MARKET,True,50,6,n+1,event_t-60),
                    timestamp(cargo["timestamp"]),Replay())
                self.assertEqual((result.status,result.quantity),("reconciled",1))
        self.assertEqual(212401058-212401039,19)

if __name__=="__main__":unittest.main()
