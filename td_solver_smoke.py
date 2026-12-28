"""Optional exact TD 13.2.4 API smoke: synthetic SQLite, no galaxy dataset/network.

Run with the separately provisioned 3.12 TD lab venv. No game inputs,
filesystem database, local market reads or external route requests.
"""
import os
for name in ("OMP_NUM_THREADS","OPENBLAS_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"):
    os.environ[name]="1"

from datetime import datetime, timezone
from importlib.metadata import version
import json
import socket
import time
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from tradedangerous.db.orm_models import Base, Category, Item, Station, StationItem, System
from tradedangerous.planner.resolver import ResolvedEndpoint
from tradedangerous.planner.run_result import ResolvedStation
from tradedangerous.planner.run_request import RunRequest
from tradedangerous.planner.run_route import plan_route
from td_candidate_adapter import TD_VERSION, adapt, export_run_result
from test_trade_route_planner import fixture
from test_td_candidate_adapter import mappings


def synthetic_solver():
    if version("tradedangerous")!=TD_VERSION:
        raise RuntimeError("unsupported installed TD version")
    evidence=fixture()
    stamp=int(time.time())
    now=datetime.fromtimestamp(stamp,timezone.utc)
    evidence["as_of"]=evidence["ship"]["observed_at"]=stamp
    for m in evidence["markets"]:m["observed_at"]=stamp
    for p in evidence["paths"]:p["observed_at"]=stamp
    # Deliberately different TD IDs and authoritative fixture MarketIDs/addresses.
    refs=mappings()
    ids={101:501,202:502}
    items={"waterpurifiers":301,"silver":302}
    engine=create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([System(system_id=2011,name="System A",pos_x=0,pos_y=0,pos_z=0,modified=now),
                         System(system_id=2012,name="System B",pos_x=5,pos_y=0,pos_z=0,modified=now),
                         Category(category_id=1,name="Chemicals"),Category(category_id=2,name="Metals"),
                         Category(category_id=3,name="Minerals")])
        session.add_all([Item(item_id=301,name="Water Purifiers",category_id=1),
                         Item(item_id=302,name="Silver",category_id=2)])
        session.add_all([Station(station_id=501,name="Dock A",system_id=2011,market="Y",max_pad_size="L",
                                 planetary="N",type_id=2,ls_from_star=100,modified=now),
                         Station(station_id=502,name="Dock B",system_id=2012,market="Y",max_pad_size="L",
                                 planetary="N",type_id=2,ls_from_star=200,modified=now)])
        for m in evidence["markets"]:
            for q in m["quotes"]:
                session.add(StationItem(station_id=ids[m["market"]],item_id=items[q["commodity"]],
                             demand_price=q["sell"],demand_units=q["demand"],demand_level=2,
                             supply_price=q["buy"],supply_units=q["stock"],supply_level=2,
                             modified=now,from_live=1))
        session.commit()

        def endpoint(sid,mid,sysname,station,x,ls,option):
            st=ResolvedStation(station_id=mid,name=station,dbname=sysname+"/"+station,
                    system_id=sid,system_name=sysname,x=x,y=0,z=0,ls_from_star=ls,
                    market="Y",black_market="N",max_pad_size="L",planetary="N",
                    fleet_carrier="N",settlement="N",type_id=2,modified=now,data_age_days=0.0)
            return ResolvedEndpoint(original_text=st.dbname,option_name=option,station=st)
        a=endpoint(2011,501,"System A","Dock A",0,100,"--from")
        b=endpoint(2012,502,"System B","Dock B",5,200,"--to")
        common=dict(capacity_units=90,starting_credits=1_000_000,insurance_reserve=100_000,
                    from_text=a.original_text,from_endpoint=a,max_jumps_per_hop=1,max_ly_per_jump=10.0,
                    age_days=1.0,min_supply=2,min_demand=2,pad_size="L",progress=False,
                    planetary_filter=("N",),fleet_carrier_filter=("N",),settlement_filter=("N",),routes=1)
        requests=[("one_way",RunRequest(**common,to_text=b.original_text,to_endpoint=b,hops=1)),
                  ("round_trip",RunRequest(**common,hops=2,loop=True))]
        results={}
        for name,request in requests:
            start=time.perf_counter()
            result=plan_route(session,request)
            elapsed=time.perf_counter()-start
            raw=export_run_result(result)
            report=adapt(raw,json.dumps(evidence),json.dumps(refs))
            assert report["status"]=="fixture_proposals",report
            p=report["ranked"][0]["proposal"]
            assert p["kind"]==name,p
            results[name]={"actual_td_solver_seconds":round(elapsed,4),
                    "actual_td_routes":len(result.routes),"actual_td_lines":[
                        [{"item":c.item_name,"quantity":c.quantity,
                          "raw_demand":c.destination_demand_units,"effective_demand":c.effective_destination_demand_units}
                         for c in h.cargo.lines] for h in result.routes[0].hops],
                    "verified_projection_amounts":[l["amount"] for l in p["legs"]],
                    "forecast_profit_fixture_only":p["estimated_net_profit_cr"],
                    "task_digest":p["task_digest"],"adapter_status":report["status"]}
    engine.dispose()
    return results


def main():
    # SQLite memory fixture only. Assert no accidental socket connections.
    def deny(*args,**kwargs):
        raise AssertionError("network not permitted in fixture")
    with patch.object(socket.socket,"connect",deny),patch.object(socket.socket,"connect_ex",deny),patch("socket.create_connection",deny):
        results=synthetic_solver()
    print(json.dumps({"status":"synthetic_solver_api_verified","version":TD_VERSION,
                      "mode":"fixture_only_not_live","results":results},indent=2))


if __name__=="__main__":
    main()
