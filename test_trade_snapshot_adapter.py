import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from trade_snapshot_adapter import *
from trade_validation_lab import plan_trade


def iso(n):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(n, timezone.utc).isoformat()


def row(n, event, **keys):
    return {"timestamp": iso(n), "event": event, **keys}


def write(path, data, append=False):
    with path.open("ab" if append else "wb") as file:
        file.write((json.dumps(data)+"\n").encode())


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.ctx = JournalState(3226702336, True, 784, 6, 0, 100)
        self.market = row(100, "Market", MarketID=3226702336,
            Items=[dict(Name="$silver_name;", BuyPrice=0, SellPrice=47646, Stock=0, Demand=742)])
        self.status = row(100, "Status", Cargo=784.0, Balance=181528067, Flags=1)
        self.cargo = row(90, "Cargo", Vessel="Ship", Count=784, Inventory=[dict(Name="silver", Count=784, Stolen=0)])
        self.state = state_from_snapshots(self.status, self.cargo, self.ctx, 100)
        self.plan = plan_trade(self.state, quote_from_market(self.market, self.ctx, "silver", 100), "sell", 784, 47646, 100)
        self.sale = Record("Journal.test.log", 50, 2,
            row(101, "MarketSell", MarketID=3226702336, Type="silver", Count=784,
                SellPrice=47646, TotalSale=37354464))
        self.wage = Record("Journal.test.log", 0, 1, row(101, "NpcCrewPaidWage", Amount=4087964))
        self.after_status = row(102,"Status",Cargo=0,Balance=181528067+37354464-4087964,Flags=1)
        self.after_cargo = row(101,"Cargo",Vessel="Ship",Count=0,Inventory=[])

    def test_exact_sale_and_same_timestamp_wage(self):
        outcome = reconcile_after(self.plan,[self.wage,self.sale],self.after_status,self.after_cargo,self.ctx,102,Replay())
        self.assertEqual((outcome.status,outcome.quantity),("reconciled",784))

    def test_same_second_status_with_exact_deltas(self):
        result = reconcile_after(self.plan,[self.sale,self.wage],dict(self.after_status,timestamp=iso(101)),self.after_cargo,self.ctx,102,Replay())
        self.assertEqual(result.status,"reconciled")

    def test_journal_confirmed_two_second_cargo_lag(self):
        status=dict(self.after_status,timestamp=iso(101))
        cargo=dict(self.after_cargo,timestamp=iso(103))
        result=reconcile_after(self.plan,[self.wage,self.sale],status,cargo,self.ctx,103,Replay())
        self.assertEqual(result.status,"reconciled")
        with self.assertRaises(Rejected):
            state_from_snapshots(status,cargo,self.ctx,103)
        result=reconcile_after(self.plan,[self.wage,self.sale],status,dict(cargo,timestamp=iso(104)),self.ctx,104,Replay())
        self.assertEqual(result.status,"unconfirmed")
        with self.assertRaises(Rejected):
            state_from_snapshots(status,cargo,self.ctx,103,journal_confirmed_post_lag=2)

    def test_no_wage_and_wrong_balance(self):
        result = reconcile_after(self.plan,[self.sale],self.after_status,self.after_cargo,self.ctx,102,Replay())
        self.assertEqual(result.status,"unconfirmed")
        self.assertIn("credit delta",result.detail)

    def test_ambiguous_wage_and_multiple_trades(self):
        for records in ([self.sale,self.sale],[self.sale,Record("j",0,3,row(103,"NpcCrewPaidWage",Amount=1))]):
            self.assertEqual(reconcile_after(self.plan,records,self.after_status,self.after_cargo,self.ctx,102,Replay()).status,"unconfirmed")

    def test_bad_snapshot_and_old_cargo(self):
        with self.assertRaises(Rejected):
            state_from_snapshots(dict(self.status, Cargo=0),self.cargo,self.ctx,100)
        result = reconcile_after(self.plan,[self.sale,self.wage],self.after_status,dict(self.after_cargo,timestamp=iso(99)),self.ctx,102,Replay())
        self.assertEqual(result.status,"unconfirmed")

    def test_market_requires_journal_match(self):
        with self.assertRaises(Rejected):
            quote_from_market(dict(self.market, MarketID=1), self.ctx, "silver", 100)
        with self.assertRaises(Rejected):
            quote_from_market(self.market,self.ctx,"silver",200)

    def test_incomplete_cursor_and_rotation(self):
        with TemporaryDirectory() as td:
            d=Path(td); p=d/"Journal.01.log"; write(p,row(100,"LoadGame",ShipID=6))
            cursor=initial_cursor(d)
            partial=(json.dumps(row(101,"Loadout",ShipID=6,CargoCapacity=784))+"\n").encode()
            with p.open("ab") as f: f.write(partial[:12])
            batch=read_events(d,cursor)
            self.assertEqual(len(batch.records),1); self.assertTrue(batch.pending_line)
            with p.open("ab") as f: f.write(partial[12:])
            second=read_events(d,batch.cursor)
            self.assertEqual([r.sequence for r in second.records],[2])
            p2=d/"Journal.02.log"; write(p2,row(102,"Docked",MarketID=3226702336))
            third=read_events(d,second.cursor)
            self.assertEqual([r.sequence for r in third.records],[3])
            self.assertEqual(third.cursor.file,p2.name)
            context=JournalState()
            update_context(context,batch.records+second.records+third.records)
            self.assertEqual((context.capacity,context.market,context.docked),(784,3226702336,True))
            self.assertFalse(read_events(d,third.cursor).records)

    def test_rotated_partial_blocks(self):
        with TemporaryDirectory() as td:
            d=Path(td); p=d/"Journal.01.log"; p.write_bytes(b'{"timestamp"')
            cursor=initial_cursor(d)
            write(d/"Journal.02.log",row(101,"Market"))
            with self.assertRaises(Rejected): read_events(d,cursor)

    def test_rewritten_cursor_blocks(self):
        with TemporaryDirectory() as td:
            d=Path(td); p=d/"Journal.01.log"; write(p,row(100,"Docked",MarketID=1))
            batch=read_events(d,initial_cursor(d))
            write(p,row(100,"Docked",MarketID=2))
            with self.assertRaises(Rejected): read_events(d,batch.cursor)

    def test_cap_and_read_json(self):
        with TemporaryDirectory() as td:
            d=Path(td); p=d/"Journal.01.log"; write(p,row(100,"Docked",MarketID=1))
            write(p,row(101,"Market",MarketID=1),append=True)
            batch=read_events(d,initial_cursor(d),max_records=1)
            self.assertTrue(batch.capped)
            self.assertEqual(len(read_events(d,batch.cursor).records),1)
            file=d/"Status.json"; file.write_text(json.dumps(self.status))
            self.assertEqual(read_json(file),self.status)
            file.write_text("{")
            with self.assertRaises(Rejected): read_json(file)


if __name__=="__main__":
    unittest.main()
