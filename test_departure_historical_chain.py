"""Offline prior-dock shipyard chain regression for departure baseline."""
import unittest
from dataclasses import replace
from departure_task_runtime import read_baseline,DepartureTarget,Stage,System,Rejected
from trade_snapshot_adapter import Batch
import test_departure_task_runtime as fixture

OTHER=System('Other system',123456);OTHER_NAME='Other Station';OTHER_MARKET=987654
T=DepartureTarget(OTHER,OTHER_NAME,OTHER_MARKET,12,'type6',fixture.T.current,'DEMO-T6')
ST=Stage('fly_to_system',T.next_system.name)

def final_dock(**fields):
    d=dict(StarSystem=OTHER.name,SystemAddress=OTHER.address,StationName=OTHER_NAME,MarketID=OTHER_MARKET,Taxi=False,Multicrew=False)
    return fixture.r(fixture.WALL-2,'Docked',**dict(d,**fields))

def chain(events=None):
    original=fixture.session()
    more=fixture.batch(original.cursor,events or [
        fixture.r(fixture.WALL-4,'Undocked',StationName=fixture.T.station,MarketID=fixture.T.market_id),
        fixture.r(fixture.WALL-3,'FSDJump',StarSystem=OTHER.name,SystemAddress=OTHER.address),
        final_dock()])
    return replace(more,records=original.records+more.records)

class HistoricalDepartureTests(unittest.TestCase):
    def test_purchase_at_prior_station_then_exact_destination(self):
        b=read_baseline(T,ST,chain());self.assertEqual(b.ship_id,12);self.assertEqual(b.location_kind,'Docked')
        self.assertEqual(b.target.current,OTHER)
    def test_final_station_wrong(self):
        with self.assertRaises(Rejected):read_baseline(T,ST,chain([final_dock(MarketID=OTHER_MARKET+1)]))
    def test_prior_wrong_purchase_market(self):
        b=chain();rows=list(b.records);i=next(i for i,r in enumerate(rows) if r.data['event']=='ShipyardBuy')
        rows[i]=replace(rows[i],data=dict(rows[i].data,MarketID=OTHER_MARKET))
        with self.assertRaises(Rejected):read_baseline(T,ST,replace(b,records=tuple(rows)))
    def test_prior_module_wrong_market(self):
        b=chain();rows=list(b.records);i=next(i for i,r in enumerate(rows) if r.data['event']=='ModuleBuy')
        rows[i]=replace(rows[i],data=dict(rows[i].data,MarketID=OTHER_MARKET))
        with self.assertRaises(Rejected):read_baseline(T,ST,replace(b,records=tuple(rows)))
    def test_ship_purchase_new_market_mismatch(self):
        b=chain();rows=list(b.records);i=next(i for i,r in enumerate(rows) if r.data['event']=='ShipyardNew')
        rows[i]=replace(rows[i],data=dict(rows[i].data,MarketID=OTHER_MARKET))
        with self.assertRaises(Rejected):read_baseline(T,ST,replace(b,records=tuple(rows)))
    def test_missing_dock_or_invalid_taxi(self):
        with self.assertRaises(Rejected):read_baseline(T,ST,chain([final_dock(Taxi=True)]))

if __name__=='__main__':unittest.main()
