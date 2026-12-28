"""Read-only ledger for the specific Type-9 Havilland/Witt game route.

Journal receipts only; no projections and no automated trading. A completed
round requires an exact return dock, empty confirmed cargo, and return refuel
receipt. Unsupported events fail closed rather than hide possible cash flows.
"""
from dataclasses import dataclass,asdict
from pathlib import Path
from fractions import Fraction
import json
from trade_snapshot_adapter import Record,initial_cursor,read_events,read_json,integer,item_name,timestamp
from type9_mixed_fill_planner import HAV,WITT,require
from trade_validation_lab import Rejected

BENIGN={'Music','ReceiveText','Scanned','Scan','FSSSignalDiscovered','ShipLocker','StartJump',
        'SupercruiseEntry','SupercruiseDestinationDrop','SupercruiseExit','DockingRequested','DockingGranted'}
GOODS={'gold','silver','gallite','palladium'}

@dataclass(frozen=True)
class Receipt:
    identity:str
    at:int
    action:str
    market:int
    item:str
    count:int
    price:int
    amount:int
    fuel_tons:float=0.0
    repair_items:tuple[str,...]=()

@dataclass(frozen=True)
class Round:
    start:int
    end:int
    purchase_cost:int
    sales:int
    refuel:int
    repair:int
    net:int
    return_dock_receipt:str
    receipts:tuple[Receipt,...]

    @property
    def seconds(self):return self.end-self.start
    @property
    def credits_per_hour(self):return Fraction(self.net*3600,self.seconds)

@dataclass(frozen=True)
class Audit:
    baseline:int
    completed:tuple[Round,...]
    pending_stage:str
    pending_receipts:tuple[Receipt,...]
    pending_cargo:tuple[tuple[str,int,int],...]
    pending_cargo_basis:int
    pending_realized_margin:int
    pending_expenses:int
    pending_refuel:int
    pending_repair:int
    pending_cash_delta:int
    expected_balance:int
    last_confirmed_complete_balance:int
    pending_cargo_confirmation:bool
    last_finance_at:int

    @property
    def completed_net(self):return sum(r.net for r in self.completed)
    @property
    def completed_seconds(self):return sum(r.seconds for r in self.completed)
    @property
    def completed_hourly(self):
        return Fraction(self.completed_net*3600,self.completed_seconds) if self.completed_seconds else None


def _market(d,expected,system=True):
    require(d.get('MarketID')==expected.market and d.get('StationName')==expected.station
            and (not system or d.get('StarSystem')==expected.system),'wrong station identity')
    require(d.get('Taxi',False) is False and d.get('Multicrew',False) is False,'not own ship')


def audit(records,start_identity,baseline):
    require(type(baseline) is int and baseline>=0,'explicit confirmed starting balance required')
    records=tuple(records); require(0<len(records)<=50000,'bounded record list required')
    hits=[i for i,r in enumerate(records) if r.identity==start_identity]
    require(len(hits)==1,'start receipt missing/ambiguous'); idx=hits[0]
    require(len({r.identity for r in records})==len(records),'duplicate journal identity')
    require(all(b.sequence==a.sequence+1 and b.time>=a.time for a,b in zip(records,records[1:])),
            'journal sequence/time gap')
    prior=records[:idx]
    docks=[r for r in prior if r.data['event'] in ('Docked','Location','Undocked')]
    ships=[r for r in prior if r.data['event'] in ('Loadout','ShipyardSwap','ShipyardBuy','ShipyardNew')]
    require(docks and docks[-1].data['event'] in ('Docked','Location') and ships and ships[-1].data['event']=='Loadout',
            'start dock/loadout not established')
    _market(docks[-1].data,HAV)
    if docks[-1].data['event']=='Location':require(docks[-1].data.get('Docked') is True,'not docked')
    loadout=ships[-1].data
    require((loadout.get('Ship'),loadout.get('ShipID'),loadout.get('CargoCapacity'))==('type9',6,784),'wrong ship')
    require(records[idx].data['event']=='MarketBuy','start must be first purchase receipt')
    # Baseline explicitly attested empty and account balance before first Buy.
    stage='source_loading'; start=records[idx].time; completed=[]; receipts=[]; lots={}; waiting=None
    purchases=sales=expense=sold_basis=refuel_cost=repair_cost=0; last_finance=start; returned=''; cash=baseline
    for r in records[idx:]:
        d=r.data; e=d['event']; t=r.time
        count=sum(q for q,p in lots.values())
        if e in BENIGN:continue
        if e=='Cargo':
            require(d.get('Vessel')=='Ship' and integer(d.get('Count'),'cargo count')==count,'cargo reconciliation mismatch')
            if waiting is not None:
                require(0<=t-waiting<=5,'cargo acknowledgement too late')
                waiting=None
            continue
        require(waiting is None,'prior trade not acknowledged by Cargo journal event')
        if e=='Market':
            require(stage in ('source_loading','destination_selling','return_docked'), 'market while in transit')
            _market(d,WITT if stage=='destination_selling' else HAV);continue
        if e=='MarketBuy':
            require(stage=='source_loading' and d.get('MarketID')==HAV.market,'wrong purchase market/stage')
            name=item_name(d.get('Type')); q=integer(d.get('Count'),'count');p=integer(d.get('BuyPrice'),'price');amt=integer(d.get('TotalCost'),'total')
            require(name in GOODS and name not in lots and q>0 and p>0 and q*p==amt and count+q<=784 and amt<=cash,'invalid purchase receipt')
            lots[name]=(q,p);purchases+=amt;cash-=amt;waiting=t;last_finance=t
            receipts.append(Receipt(r.identity,t,'buy',HAV.market,name,q,p,amt));continue
        if e=='MarketSell':
            require(stage=='destination_selling' and d.get('MarketID')==WITT.market,'wrong sale market/stage')
            name=item_name(d.get('Type')); q=integer(d.get('Count'),'count');p=integer(d.get('SellPrice'),'price');amt=integer(d.get('TotalSale'),'total'); avg=integer(d.get('AvgPricePaid'),'basis')
            require(name in lots and q>0 and p>0 and q<=lots[name][0] and avg==lots[name][1] and amt==q*p,'invalid sale receipt or purchase basis')
            remaining=lots[name][0]-q;sold_basis+=q*avg
            if remaining:lots[name]=(remaining,avg)
            else:del lots[name]
            sales+=amt;cash+=amt;waiting=t;last_finance=t
            receipts.append(Receipt(r.identity,t,'sell',WITT.market,name,q,p,amt));continue
        if e=='Undocked':
            if stage=='source_loading':
                _market(d,HAV,False);require(count>0,'empty outbound cargo');stage='outbound'
            elif stage=='destination_selling':
                _market(d,WITT,False);require(not lots,'destination departure with unsold cargo');stage='returning'
            else:raise Rejected('unexpected undock')
            continue
        if e=='Docked':
            if stage=='outbound':_market(d,WITT);stage='destination_selling'
            elif stage=='returning':_market(d,HAV);stage='return_docked';returned=r.identity
            else:raise Rejected('unexpected dock')
            continue
        if e in ('Repair','RepairAll'):
            require(stage in ('source_loading','destination_selling','return_docked'),'repair not at route dock')
            expected={'timestamp','event','Cost'} | ({'Items'} if e=='Repair' else set())
            require(set(d)==expected,'unsupported repair receipt schema')
            raw=d.get('Items',[])
            require(type(raw) is list and (e=='RepairAll' or 0<len(raw)<=100)
                    and all(type(item) is str and 0<len(item)<=256 for item in raw),'invalid repair item list')
            amt=integer(d.get('Cost'),'repair cost');require(amt<=cash,'repair exceeds balance')
            expense+=amt;repair_cost+=amt;cash-=amt;last_finance=t
            receipts.append(Receipt(r.identity,t,'repair_all' if e=='RepairAll' else 'repair',
                                    WITT.market if stage=='destination_selling' else HAV.market,'',0,0,amt,0.0,tuple(raw)))
            continue
        if e=='RefuelAll':
            require(stage in ('source_loading','destination_selling','return_docked'),'refuel not at route dock')
            amt=integer(d.get('Cost'),'refuel cost'); fuel=d.get('Amount')
            require(type(fuel) in (float,int) and 0<=fuel<=64 and amt<=cash,'invalid refuel amount')
            expense+=amt;refuel_cost+=amt;cash-=amt;last_finance=t
            receipts.append(Receipt(r.identity,t,'refuel',WITT.market if stage=='destination_selling' else HAV.market,'',0,0,amt,float(fuel)))
            if stage=='return_docked':
                require(not lots and sold_basis==purchases and t>start and returned and purchases>0,'return settlement incomplete')
                completed.append(Round(start,t,purchases,sales,refuel_cost,repair_cost,sales-purchases-expense,returned,tuple(receipts)))
                start=t;stage='source_loading';purchases=sales=expense=sold_basis=refuel_cost=repair_cost=0;receipts=[];returned=''
            continue
        raise Rejected('unsupported event in receipt ledger: '+e)
    basis=sum(q*p for q,p in lots.values()); confirmed=baseline+sum(r.net for r in completed)
    require(cash==confirmed+sales-purchases-expense and basis==purchases-sold_basis,'cash/cargo accounting mismatch')
    if not receipts and stage=='source_loading':stage='awaiting_next_purchase'
    return Audit(baseline,tuple(completed),stage,tuple(receipts),tuple(sorted((i,q,p) for i,(q,p) in lots.items())),
                 basis,sales-sold_basis,expense,refuel_cost,repair_cost,sales-purchases-expense,cash,confirmed,waiting is not None,last_finance)


def read_current(directory,start_identity,baseline):
    p=Path(directory); first=initial_cursor(p); batch=read_events(p,first,max_records=50000)
    require(not batch.capped and not batch.pending_line,'journal read capped/incomplete')
    result=audit(batch.records,start_identity,baseline)
    # Status is not a same-time snapshot unless it is newer than the last
    # finance event and journal tail did not change during the read.
    status=read_json(p/'Status.json');tail=read_events(p,batch.cursor,max_records=1)
    stable=not tail.records and not tail.capped and not tail.pending_line and tail.cursor==batch.cursor
    require(stable,'journal changed during ledger read; retry later')
    check={'status_at':timestamp(status.get('timestamp')),'balance':integer(status.get('Balance'),'status balance')}
    check['balance_matches']=check['status_at']>=result.last_finance_at and check['balance']==result.expected_balance
    return result,check


def main():
    import argparse
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--journal-directory',required=True);p.add_argument('--start-identity',required=True);p.add_argument('--baseline',required=True,type=int);a=p.parse_args()
    try:
        report,check=read_current(a.journal_directory,a.start_identity,a.baseline)
        output=asdict(report);output['completed_net']=report.completed_net;output['completed_seconds']=report.completed_seconds
        output['completed_credits_per_hour']=round(report.completed_hourly,2) if report.completed_hourly is not None else None
        if output['completed_credits_per_hour'] is not None:output['completed_credits_per_hour']=float(output['completed_credits_per_hour'])
        for entry,r in zip(output['completed'],report.completed):entry['seconds']=r.seconds;entry['credits_per_hour']=float(round(r.credits_per_hour,2))
        output['status_check']=check;print(json.dumps(output,indent=2,ensure_ascii=True));return 0
    except (Rejected,OSError,ValueError,TypeError) as e:
        print(json.dumps({'status':'rejected_audit','reason':str(e)}));return 2

if __name__=='__main__':raise SystemExit(main())
