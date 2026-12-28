"""Independent local read-only audit of a deferred Elite Dangerous jump receipt.
No GUI, capture, input, automatic retry, launch, or continuation. One bounded read.
"""
from pathlib import Path
from dataclasses import asdict
import argparse,json
from issued_jump_reconciliation import DeferredJumpReceipt,read_deferred_once
from trade_snapshot_adapter import Rejected

PREFIX='Gated jump deferred read-only receipt: '
MAX_LOG=8*1024*1024

def _read(path,cap):
    with path.open('rb') as f:raw=f.read(cap+1)
    if len(raw)>cap:raise Rejected('receipt/log too large')
    return raw.decode('utf-8-sig')

def extract_log_receipt(path,line=None):
    rows=_read(path,MAX_LOG).splitlines()
    matches=[]
    for n,row in enumerate(rows,1):
        if line is not None and n!=line:continue
        pos=row.find(PREFIX)
        if pos<0:continue
        matches.append((n,DeferredJumpReceipt.from_dict(json.loads(row[pos+len(PREFIX):]))))
    if len(matches)!=1:raise Rejected('select exactly one deferred receipt log line')
    return matches[0]

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    source=p.add_mutually_exclusive_group(required=True)
    source.add_argument('--receipt',type=Path);source.add_argument('--log',type=Path)
    p.add_argument('--line',type=int);p.add_argument('--journal-dir',type=Path,required=True)
    a=p.parse_args(argv)
    try:
        if a.line is not None and (a.log is None or a.line<=0):raise Rejected('--line requires positive log line number')
        if a.log:
            line,receipt=extract_log_receipt(a.log,a.line)
        else:
            line=None;receipt=DeferredJumpReceipt.from_dict(json.loads(_read(a.receipt,64*1024)))
        r=read_deferred_once(receipt,a.journal_dir)
        print(json.dumps({**asdict(r),'mode':'read_only_deferred_single_read','receipt_log_line':line,
                          'receipt_digest':receipt.to_dict()['receipt_digest'],'automatic_resume':False},indent=2,allow_nan=False))
        return 0 if r.status=='arrived_but_safety_stop' else 1
    except (OSError,ValueError,TypeError,KeyError) as exc:
        print(json.dumps({'status':'rejected','reason':str(exc),'automatic_resume':False}));return 2

if __name__=='__main__':raise SystemExit(main())
