"""Read-only verified game journal timing partition; no Status, game input or live action."""
from collections import defaultdict
from statistics import median
from type9_round_trip_audit import audit
from type9_mixed_fill_planner import HAV, WITT, require
from trade_snapshot_adapter import initial_cursor, read_events, timestamp

SERVICES={"RefuelAll","RepairAll","Repair"}

def event(r):return r.data["event"]
def span(a,b):
    require(a.time<=b.time,"nonmonotonic event interval")
    return b.time-a.time
def one(items,kind):
    rows=[r for r in items if event(r)==kind]
    require(len(rows)==1,"missing/ambiguous "+kind)
    return rows[0]

def analyze(records, start_identity, baseline, *, end_at, expected_rounds, expected_balance):
    rows=tuple(r for r in records if r.time<=end_at)
    ledger=audit(rows,start_identity,baseline)
    require(len(ledger.completed)==expected_rounds and ledger.expected_balance==expected_balance
            and ledger.pending_stage=="awaiting_next_purchase" and ledger.completed[-1].end==end_at,
            "settlement does not match explicit expected record scope")
    index=next(i for i,r in enumerate(rows) if r.identity==start_identity)
    market=[r for r in rows[:index] if event(r)=="Market"]
    require(market and market[-1].data.get("MarketID")==HAV.market,"missing exact initial Market")
    source=market[-1]
    require(all(event(r) not in {"Docked","Undocked","Location"} for r in rows if source.sequence<r.sequence<rows[index].sequence),"initial Market not same dock")
    rs=tuple(r for r in rows if r.sequence>=source.sequence)
    undocks=[r for r in rs if event(r)=="Undocked"]
    docks=[r for r in rs if event(r)=="Docked"]
    require(len(undocks)==len(docks)==2*expected_rounds,"wrong leg count")
    result=[];metrics=defaultdict(list)
    for i,(u,d) in enumerate(zip(undocks,docks)):
        prev=docks[i-1] if i else None
        origin=HAV if i%2==0 else WITT
        dest=WITT if i%2==0 else HAV
        require(u.data.get("MarketID")==origin.market and d.data.get("MarketID")==dest.market,"wrong leg identity")
        pre=[r for r in rs if (prev is None or prev.sequence<r.sequence) and r.sequence<u.sequence]
        m=one(pre,"Market")
        require(m.data.get("MarketID")==origin.market,"wrong market")
        trades=[r for r in pre if event(r)==("MarketBuy" if i%2==0 else "MarketSell")]
        require(len(trades)==2 and m.sequence<trades[0].sequence<trades[1].sequence,"expected two exact journal transactions")
        ack=[r for r in pre if event(r)=="Cargo" and r.sequence>trades[-1].sequence]
        require(ack and span(trades[-1],ack[0])<=5,"missing last exact cargo ack")
        flying=[r for r in rs if u.sequence<r.sequence<d.sequence]
        en=one(flying,"SupercruiseEntry");ex=one(flying,"SupercruiseExit")
        rq=one(flying,"DockingRequested");gr=one(flying,"DockingGranted")
        require(rq.data.get("MarketID")==dest.market and gr.data.get("MarketID")==dest.market,"wrong docking mark")
        require(u.sequence<en.sequence<ex.sequence<rq.sequence<gr.sequence<d.sequence,"wrong leg event order")
        launches=[r for r in flying if r.sequence<en.sequence and event(r)=="Music" and r.data.get("MusicTrack")=="DockingComputer"]
        ends=[r for r in flying if r.sequence<en.sequence and event(r)=="Music" and r.data.get("MusicTrack")=="NoTrack"]
        require(len(launches)==len(ends)==1 and launches[0].sequence<ends[0].sequence and launches[0].time==u.time,"missing unambiguous native launch music proxy")
        native=ends[0]
        vals={"market_to_first_receipt":span(m,trades[0]),"between_receipts":span(trades[0],trades[-1]),
              "last_cargo_ack":span(trades[-1],ack[0]),"post_trade_to_undock":span(ack[0],u),
              "native_undock_music_proxy":span(u,native),"post_native_to_sc":span(native,en),
              "sc_total_unpartitioned":span(en,ex),"normal_approach":span(ex,rq),
              "request_to_grant":span(rq,gr),"grant_to_docked":span(gr,d)}
        if prev is not None:
            service=[r for r in pre if event(r) in SERVICES and r.sequence<m.sequence]
            require(service,"missing service interval")
            vals["docked_to_last_service"]=span(prev,service[-1]);vals["last_service_to_market"]=span(service[-1],m)
        require(sum(vals.values())==span(prev or m,d),"phase partition not exact")
        result.append({"leg":i+1,"origin":origin.station,"destination":dest.station,
                       "sc_entry_epoch":en.time,"sc_exit_epoch":ex.time,"seconds":vals})
        for k,v in vals.items():metrics[k].append(v)
    last_service=[r for r in rs if r.sequence>docks[-1].sequence and event(r)=="RefuelAll"]
    require(len(last_service)==1 and last_service[0].time==end_at,"final refuel missing")
    metrics["docked_to_last_service"].append(span(docks[-1],last_service[0]))
    total=span(source,last_service[0])
    require(sum(sum(x) for x in metrics.values())==total,"unpartitioned elapsed time")
    return {"scope":{"rounds":expected_rounds,"balance":ledger.expected_balance,"net":ledger.completed_net,
                     "market_to_final_refuel_seconds":total,"ledger_first_buy_to_final_refuel_seconds":ledger.completed_seconds},
            "legs":result,
            "phases":{k:{"n":len(v),"total_s":sum(v),"median_s":median(v),"min_s":min(v),"max_s":max(v)}
                      for k,v in sorted(metrics.items(),key=lambda x:-sum(x[1]))}}

if __name__=="__main__":
    import argparse,json
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--journal-directory",required=True);p.add_argument("--start",required=True)
    p.add_argument("--baseline",required=True,type=int);p.add_argument("--end",required=True)
    p.add_argument("--rounds",required=True,type=int);p.add_argument("--expected-balance",required=True,type=int)
    args=p.parse_args()
    b=read_events(args.journal_directory,initial_cursor(args.journal_directory),max_records=50000)
    require(not b.capped and not b.pending_line,"journal read capped/incomplete")
    print(json.dumps(analyze(b.records,args.start,args.baseline,end_at=timestamp(args.end),expected_rounds=args.rounds,
                             expected_balance=args.expected_balance),indent=2))
