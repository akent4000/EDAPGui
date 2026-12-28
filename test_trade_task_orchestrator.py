import unittest
from dataclasses import replace
from datetime import datetime,timezone
from trade_task_orchestrator import *


def row(t,event,**d):
    return {"timestamp":datetime.fromtimestamp(t,timezone.utc).isoformat(),"event":event,**d}


H=(3226702336,"Hennepin Terminal","Anandini")
V=(4262249475,"Havilland's Inheritance","Pegasi Sector ID-G a12-3")
F="Journal.synthetic.log"


def fixture(where=H,side="buy",item="waterpurifiers",unit=212,qty=784):
    market,station,system=where
    order=Order("synthetic-order",system,station,market,side,item,qty,unit,qty*unit if side=="buy" else 0,1_000_000)
    dock=Record(F,0,1,row(90,"Docked",MarketID=market,StationName=station,StarSystem=system))
    opened=Record(F,100,2,row(100,"Market",MarketID=market,StationName=station,StarSystem=system))
    ctx=JournalState(market,True,784,6,2,100)
    cursor=Cursor(F,200,2,"synthetic-anchor")
    mq=row(100,"Market",MarketID=market,StationName=station,StarSystem=system,
           Items=[{"Name":f"${item}_name;","BuyPrice":unit if side=="buy" else 0,
                   "SellPrice":unit if side=="sell" else 0,"Stock":784 if side=="buy" else 0,"Demand":1}])
    inventory=[] if side=="buy" else [{"Name":item,"Count":qty,"Stolen":0}]
    cargo=row(99,"Cargo",Vessel="Ship",Inventory=inventory,Count=0 if side=="buy" else qty)
    status=row(100,"Status",Cargo=cargo["Count"],Balance=184940864,Flags=1)
    preview=Preview("test-frame",100,market,side,item,qty,unit,qty*unit,True,True)
    return order,Evidence(mq,status,cargo,ctx,cursor,dock,opened,preview)


def after(task,*,amount=None,price=None,wage=0):
    order=task.order
    amount=order.amount if amount is None else amount
    price=task.unit_price if price is None else price
    side=order.side
    total=amount*price
    records=[]
    if wage:
        records.append(Record(F,200,3,row(101,"NpcCrewPaidWage",Amount=wage)))
    records.append(Record(F,300 if wage else 200,4 if wage else 3,row(101,"MarketBuy" if side=="buy" else "MarketSell",
        MarketID=order.market,Type=order.commodity,Count=amount,**(
        {"BuyPrice":price,"TotalCost":total} if side=="buy" else {"SellPrice":price,"TotalSale":total}))))
    batch=Batch(tuple(records),Cursor(F,400 if wage else 300,2+len(records),"synthetic-after"))
    before=task.plan.before
    sign=1 if side=="buy" else -1
    count=before.cargo.get(order.commodity,0)+sign*amount
    cargo=row(101,"Cargo",Vessel="Ship",Count=count,
              Inventory=[{"Name":order.commodity,"Count":count,"Stolen":0}] if count else [])
    status=row(102,"Status",Flags=1,Cargo=count,Balance=before.credits-sign*total-wage)
    return batch,status,cargo


class OrchestratorTests(unittest.TestCase):
    def issue(self,*args,**kw):
        order,evidence=fixture(*args,**kw)
        return claim(prepare(order,evidence,100),evidence,100)

    def test_exact_buy_commit(self):
        task=self.issue()
        result=observe(task,*after(task),102)
        self.assertEqual((result.phase,result.actual_quantity),(Phase.COMMITTED,784))
        self.assertTrue(result.event_id)

    def test_sale_low_demand_and_npc_wage(self):
        task=self.issue(V,"sell","waterpurifiers",811)
        self.assertTrue(task.plan.demand_warning)
        result=observe(task,*after(task,wage=56353),102)
        self.assertEqual(result.phase,Phase.COMMITTED)

    def test_actual_pattern_status_then_two_second_cargo(self):
        for where,side,item,price in ((H,"buy","basicmedicines",199),(H,"sell","basicmedicines",180)):
            task=self.issue(where,side,item,price,qty=1)
            b,s,c=after(task)
            s["timestamp"]=row(101,"Status")["timestamp"]
            c["timestamp"]=row(103,"Cargo")["timestamp"]
            self.assertEqual(observe(task,b,s,c,103).phase,Phase.COMMITTED)
            c["timestamp"]=row(104,"Cargo")["timestamp"]
            self.assertEqual(observe(task,b,s,c,104).phase,Phase.WAITING)

    def test_no_repeat_claim(self):
        order,evidence=fixture()
        prepared=prepare(order,evidence,100)
        issued=claim(prepared,evidence,100)
        with self.assertRaises(Rejected):claim(issued,evidence,100)
        with self.assertRaises(Rejected):claim(prepared,evidence,100,consumed_tokens={issued.token})

    def test_preview_mismatch_and_stale(self):
        o,e=fixture()
        for p in (replace(e.preview,amount=783),replace(e.preview,commodity="silver"),
                  replace(e.preview,unit_price=211),replace(e.preview,captured_at=90),
                  replace(e.preview,exact_labels_verified=False)):
            with self.assertRaises(Rejected):prepare(o,replace(e,preview=p),100)

    def test_wrong_market_or_stale_quote(self):
        o,e=fixture()
        for bad in (replace(e,market_json={**e.market_json,"StationName":"wrong"}),
                    replace(e,context=replace(e.context,market_open_time=90)),
                    replace(e,market_record=replace(e.market_record,data={**e.market_record.data,"StarSystem":"wrong"}))):
            with self.assertRaises(Rejected):prepare(o,bad,100)

    def test_capacity_budget_and_stock(self):
        o,e=fixture()
        with self.assertRaises(Rejected):prepare(replace(o,budget=1),e,100)
        with self.assertRaises(Rejected):prepare(o,replace(e,context=replace(e.context,capacity=783)),100)
        data={**e.market_json,"Items":[{**e.market_json["Items"][0],"Stock":783}]}
        with self.assertRaises(Rejected):prepare(o,replace(e,market_json=data),100)

    def test_moved_journal_before_claim(self):
        o,e=fixture()
        prepared=prepare(o,e,100)
        with self.assertRaises(Rejected):
            claim(prepared,replace(e,cursor=replace(e.cursor,sequence=3)),100)

    def test_partial_price_wrong_balance_block(self):
        task=self.issue()
        for b,s,c in (after(task,amount=100),after(task,price=211)):
            self.assertEqual(observe(task,b,s,c,102).phase,Phase.BLOCKED)
        b,s,c=after(task)
        self.assertEqual(observe(task,b,{**s,"Balance":0},c,102).phase,Phase.BLOCKED)

    def test_wait_new_snapshot_then_commit(self):
        task=self.issue()
        b,s,c=after(task)
        old={**c,"timestamp":row(99,"Cargo")["timestamp"]}
        waiting_task=observe(task,b,s,old,102)
        self.assertEqual(waiting_task.phase,Phase.WAITING)
        self.assertEqual(observe(waiting_task,b,s,c,103).phase,Phase.COMMITTED)
        with self.assertRaises(Rejected):
            observe(blocked(task,"uncertain"),b,s,c,103)

    def test_no_event_until_timeout_no_retry(self):
        task=self.issue()
        empty=Batch((),task.baseline)
        result=observe(task,empty,{}, {},101)
        self.assertEqual(result.phase,Phase.WAITING)
        self.assertEqual(observe(result,empty,{}, {},121).phase,Phase.BLOCKED)

    def test_invalid_cursor_and_multiple_events(self):
        task=self.issue()
        b,s,c=after(task)
        for bad in (replace(b,cursor=replace(b.cursor,file="Journal.changed.log")),
                    replace(b,cursor=replace(b.cursor,sequence=9)),
                    replace(b,records=b.records+(replace(b.records[0],sequence=4,offset=300),),
                            cursor=replace(b.cursor,sequence=4,offset=400))):
            self.assertEqual(observe(task,bad,s,c,102).phase,Phase.BLOCKED)
        self.assertEqual(observe(task,replace(b,pending_line=True),s,c,102).phase,Phase.WAITING)

    def test_issued_checkpoint_tamper_blocks(self):
        task=self.issue()
        b,s,c=after(task)
        changed=replace(task,plan=replace(task.plan,before=replace(task.plan.before,credits=1)))
        self.assertIn("integrity",observe(changed,b,s,c,102).detail)

    def test_duplicate_event_ledger(self):
        task=self.issue()
        b,s,c=after(task)
        self.assertEqual(observe(task,b,s,c,102,seen_events={b.records[0].identity}).phase,Phase.BLOCKED)


if __name__=="__main__":
    unittest.main()
