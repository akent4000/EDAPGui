"""Read-only recovery classification for a single verified-dock trade snapshot.
Never initializes, repairs, acquires a write lease or resumes execution.
"""
from dataclasses import dataclass,asdict
from copy import deepcopy
from pathlib import Path
import hashlib,json,os
from route_registry_candidate import Registry,Owner,TradeStore,stable_bytes,json_object,require
from trade_task_orchestrator import Phase
from trade_snapshot_adapter import Rejected

def canonical(v):return json.dumps(v,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def sha(v):return hashlib.sha256(v).hexdigest()
def digest_obj(v):return sha(canonical(v))
def exact_keys(v,keys):return type(v) is dict and set(v)==set(keys.split())
def int_nonnegative(n):return type(n) is int and n>=0
def is_sha(v):return type(v) is str and len(v)==64 and all(c in '0123456789abcdef' for c in v)

@dataclass(frozen=True)
class Diagnostic:
    verdict:str
    detail:str
    manifest_revision:int|None=None
    checkpoint_revision:int|None=None
    ledger_phase:str|None=None
    receipt_identity:str|None=None
    authorizes_input:bool=False
    automatic_resume:bool=False

def cursor(v):
    require(exact_keys(v,'file offset sequence anchor') and type(v['file']) is str and bool(v['file']) and
            int_nonnegative(v['offset']) and int_nonnegative(v['sequence']) and type(v['anchor']) is str and bool(v['anchor']), 'invalid cursor schema')
    return v

def stage_for(order):
    return dict(kind=order.side,system=order.system,station=order.station,market=order.market,commodity=order.commodity,amount=order.amount,unit_price=order.price_limit,budget=order.budget if order.side=='buy' else None)

def same_json(a,b):return canonical(a)==canonical(b)
def clear_locks(reg):
    require(not os.path.lexists(reg.lock),'registry lock present; no consistent recovery read')
    # inspect() itself refuses unknown filenames including ledger lock files.


def classify(root):
    """Explicit directory of durable artifacts. No external-state verification.
    Any unsupported/schema/corruption/concurrent mutation returns terminal refusal.
    A coherent digest chain is not a signature or evidence of game execution.
    """
    try:
        reg=Registry(Path(root));clear_locks(reg)
        manifest_raw=stable_bytes(reg.path);s=reg._read()
        require(same_json(json_object(manifest_raw),s),'manifest changed while decoding')
        if s['state']!='reconciled' or s['pending_write'] is not None:
            # Terminal verdict only; do not infer absent action from a partial universe.
            clear_locks(reg);require(stable_bytes(reg.path)==manifest_raw,'manifest changed during refusal')
            if s['state']!='reconciled':return Diagnostic('migration_required','registry has no reconciled manifest')
            return Diagnostic('uncertain_write','write intent remains; independent reconciliation required')
        require(s['review'] is None,'prior review lease present')
        entries=reg.inspect();require(same_json([asdict(e) for e in entries],s['inventory']),'manifest ledger roster mismatch')
        require(len(entries)<=1 and len(s['used_routes'])==1 and len(s['used_orders'])==len(entries)==len(s['used_tokens']),'unsupported historical, missing, or multiple ledger roster')
        route=s['route'];require(route is not None,'no owned route checkpoint to classify')
        p=reg.root/'route-checkpoint.json';raw=stable_bytes(p);v=json_object(raw)
        require(exact_keys(v,'revision checkpoint') and canonical(v)==raw and int_nonnegative(v['revision']),'invalid canonical checkpoint envelope')
        rev=v['revision'];mr=route['checkpoint_revision'];c=v['checkpoint']
        require(exact_keys(c,'schema_version task_digest phase reason index total started cursor route pending_jump arrivals unconfirmed_arrival station pending_trade trade_commits departure_handoff supervised_recovery all_jumps_guarded_mode autonomous_route_verified pending_stages automatic_resume dock_origin dock_admission'),'unsupported checkpoint schema')
        require(type(c['schema_version']) is int and c['schema_version']==1 and c['task_digest']==route['task_digest'] and c['automatic_resume'] is False and c['autonomous_route_verified'] is False and
                type(c['total']) is int and c['total']==1 and c['route'] is None and c['pending_jump'] is None and c['station'] is None and c['pending_trade'] is None and c['departure_handoff'] is None and c['unconfirmed_arrival'] is None and c['arrivals']==[] and c['supervised_recovery'] is False and c['all_jumps_guarded_mode'] is False and c['reason']=='','unsupported or inconsistent one-trade dock checkpoint')
        o=c['dock_origin'];a=c['dock_admission'];cur=cursor(c['cursor'])
        require(exact_keys(o,'system system_address station market ship_id service_policy') and exact_keys(a,'task_digest stage_index owner_digest admitted_revision scope cursor origin loadout_identity state_digest capacity cargo_inventory balance fuel service_policy observed_at wall_time authorizes_input'),'missing exact dock admission')
        owner=Owner(s['id'],route['route_id'],route['owner_nonce'],route['coordinator_epoch'])
        require(a['owner_digest']==digest_obj(asdict(owner)) and a['task_digest']==c['task_digest'] and type(a['stage_index']) is int and a['stage_index']==0 and type(a['admitted_revision']) is int and a['admitted_revision']==1 and a['authorizes_input'] is False and a['service_policy']==o['service_policy']=='trade_only_no_service_claim' and is_sha(a['state_digest']),'admission owner/task/revision mismatch')
        require(type(a['capacity']) is int and a['capacity']>0 and int_nonnegative(a['balance']) and
                type(a['cargo_inventory']) is list and all(type(pair) is list and len(pair)==2 and type(pair[0]) is str and pair[0] and int_nonnegative(pair[1]) for pair in a['cargo_inventory']) and
                len({pair[0] for pair in a['cargo_inventory']})==len(a['cargo_inventory']) and sum(pair[1] for pair in a['cargo_inventory'])<=a['capacity'],'invalid admitted cargo/account identity')
        origin=a['origin'];scope=a['scope'];ad=cursor(a['cursor'])
        require(exact_keys(origin,'system system_address station market dock_file dock_sequence dock_record provenance dock_identity') and exact_keys(scope,'session_identity hwnd pid ship_id') and origin['provenance']=='verified_dock_origin_trade_only_no_service_claim' and all(same_json(origin[k],o[k]) for k in ('system','system_address','station','market')) and same_json(scope['ship_id'],o['ship_id']) and origin['dock_file']==ad['file'] and type(origin['dock_sequence']) is int and 0<origin['dock_sequence']<=ad['sequence'],'admission scope/location mismatch')
        require(all(type(o[k]) is int and o[k]>0 for k in ('market','system_address','ship_id')) and all(type(scope[k]) is int and scope[k]>0 for k in ('hwnd','pid')) and all(type(o[k]) is str and o[k] for k in ('system','station')),'invalid scope')
        def identity(v,max_sequence,max_offset):
            require(type(v) is str,'invalid event identity')
            ff,oo,ss=v.rsplit(':',2);offset,seq=int(oo),int(ss)
            require(v==f'{ff}:{offset}:{seq}' and ff==ad['file'] and 0<=offset<max_offset and 0<seq<=max_sequence,'event identity outside saved cursor')
            return offset,seq
        dockoffset,dockseq=identity(origin['dock_identity'],ad['sequence'],ad['offset']);load_offset,load_seq=identity(a['loadout_identity'],ad['sequence'],ad['offset']);sess_offset,sess_seq=identity(scope['session_identity'],ad['sequence'],ad['offset'])
        require(dockseq==origin['dock_sequence'] and sess_seq<load_seq<dockseq and sess_offset<load_offset<dockoffset,'dock/session event order mismatch')
        record=origin['dock_record'];require(type(record) is dict and record.get('event')=='Docked' and all(same_json(record.get(k),o[v]) for k,v in (('MarketID','market'),('StarSystem','system'),('StationName','station'),('SystemAddress','system_address'))),'dock event content mismatch')
        reserved=route['last_reserved_revision'];actual_digest=sha(raw);phase=None;receipt=None
        # All nine crash cases start after durable admission revision 1.
        require(rev in (1,2) and mr in (1,2),'unsupported route checkpoint revision')
        if not entries:
            require(reserved==0 and rev==mr==1 and actual_digest==route['checkpoint_digest'] and c['phase']=='trade_ready' and type(c['index']) is int and c['index']==0 and c['trade_commits']==[] and len(c['pending_stages'])==1 and same_json(cur,ad) and s['active'] is None,'missing or contradictory transaction state')
            stage=c['pending_stages'][0]
            require(exact_keys(stage,'kind system station market commodity amount unit_price budget') and stage['kind'] in ('buy','sell') and all(same_json(stage[k],o[k]) for k in ('system','station','market')),'admitted stage mismatch')
            verdict='re_review_required';detail='admission durable; no transaction ledger in this exact roster; no restart permission'
        else:
            ent=entries[0];lp=reg.ledgers/ent.filename;ledger=TradeStore(lp).load();t=ledger.task;order=t.order;phase=t.phase.value
            require(sha(stable_bytes(lp))==ent.sha256 and (ent.order_id,ent.token,ent.revision,ent.phase,ent.event_id)==(order.order_id,t.token,t.revision,phase,t.event_id) and order.order_id==c['task_digest'][:32]+':0' and reserved==1 and all(same_json(getattr(order,k),o[k]) for k in ('system','station','market')),'ledger route/order/token mapping mismatch')
            require(same_json(t.context.ship_id,o['ship_id']) and same_json(t.context.market,o['market']) and t.context.docked is True and t.baseline.file==ad['file'] and t.baseline.sequence>ad['sequence'] and t.baseline.offset>ad['offset'],'ledger baseline scope mismatch')
            require(same_json(t.plan.before.capacity,a['capacity']) and same_json(t.plan.before.credits,a['balance']) and same_json(t.plan.before.cargo,dict(a['cargo_inventory'])) and same_json(t.context.capacity,a['capacity']),'ledger baseline account differs from admitted facts')
            stage=stage_for(order)
            if rev==1:
                require(mr==1 and actual_digest==route['checkpoint_digest'] and c['phase']=='trade_ready' and type(c['index']) is int and c['index']==0 and c['trade_commits']==[] and same_json(c['pending_stages'],[stage]) and same_json(cur,ad),'admitted route checkpoint or stage mismatch')
                require(ent.filename=='order-0-'+actual_digest+'.json','ledger filename does not bind admitted checkpoint')
                if t.phase==Phase.PREPARED:verdict,detail='re_review_required','prepared ledger durable; no durable issuance; no automatic retry'
                elif t.phase==Phase.COMMITTED:verdict,detail='committed_checkpoint_stale','ledger receipt durable; route has not adopted it';receipt=t.event_id
                else:verdict,detail='unknown_external_action','issued/waiting/blocked state does not establish whether external action occurred'
            else:
                require(t.phase==Phase.COMMITTED and c['phase']=='complete' and type(c['index']) is int and c['index']==1 and c['pending_stages']==[] and type(c['trade_commits']) is list and len(c['trade_commits'])==1,'route completion without matching durable receipt')
                commit=c['trade_commits'][0]
                require(exact_keys(commit,'index task cursor') and type(commit['index']) is int and commit['index']==0 and same_json(commit['task'],asdict(t)) and same_json(commit['cursor'],cur),'route receipt differs from exact durable ledger')
                event_offset,event_seq=identity(t.event_id,cur['sequence'],cur['offset'])
                require(cur['file']==ad['file'] and t.baseline.sequence<event_seq<=cur['sequence'] and t.baseline.offset<=event_offset<cur['offset'],'receipt cursor predates baseline')
                # Reconstruct the prior bytes for comparison only (never persisted).
                prior=deepcopy(v);prior['revision']=1;prior['checkpoint'].update(phase='trade_ready',index=0,cursor=ad,pending_stages=[stage],trade_commits=[])
                prior_digest=digest_obj(prior);require(ent.filename=='order-0-'+prior_digest+'.json','receipt does not bind reconstructed admitted checkpoint')
                if mr==1:
                    require(prior_digest==route['checkpoint_digest'],'manifest does not bind prior checkpoint')
                    verdict,detail='checkpoint_manifest_mismatch','receipt and new file coherent; manifest remains at old exact checkpoint'
                else:
                    require(actual_digest==route['checkpoint_digest'],'manifest final checkpoint digest mismatch')
                    verdict,detail='both_durable','receipt and exact route checkpoint/manifest coherent; external reconciliation still required'
                receipt=t.event_id
            if t.phase==Phase.COMMITTED:
                # For stale checkpoint, event must still follow the issued baseline.
                ff,oo,ss=t.event_id.rsplit(':',2);eo,es=int(oo),int(ss)
                require(t.event_id==f'{ff}:{eo}:{es}' and ff==ad['file'] and eo>=t.baseline.offset and es>t.baseline.sequence and t.actual_quantity==order.amount,'committed receipt identity mismatch')
        clear_locks(reg)
        require(stable_bytes(reg.path)==manifest_raw and stable_bytes(p)==raw and reg.inspect()==entries,'durable artifacts changed during read')
        clear_locks(reg)
        require(stable_bytes(reg.path)==manifest_raw and stable_bytes(p)==raw,'durable artifacts changed after roster check')
        return Diagnostic(verdict,detail,mr,rev,phase,receipt)
    except (Rejected,OSError,ValueError,TypeError,KeyError,AttributeError,IndexError,OverflowError) as exc:
        return Diagnostic('inconsistent_or_unsupported',str(exc))

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='Offline durable recovery diagnosis; never resumes or authorizes input.')
    parser.add_argument('--snapshot-dir',required=True,type=Path,help='explicit copied artifact directory')
    args=parser.parse_args()
    print(json.dumps(asdict(classify(args.snapshot_dir)),sort_keys=True,ensure_ascii=False))