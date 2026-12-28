"""Decode EDMC-SpanshTools v1.1.2 Exact Plotter JSON as read-only candidates."""
import argparse
import hashlib
import json
import math
from pathlib import Path
from trade_route_planner import strict_loads, require, parse_inputs

def _id(value):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value)<=20:
        value=int(value)
    require(type(value) is int and 0<value<2**64-1,"missing/invalid SystemAddress")
    return value

def _real(value, name):
    require(type(value) in (float,int) and 0<=value<=10**7 and math.isfinite(value),f"invalid {name}")
    return value

def _same_endpoint(endpoint, system):
    return (type(endpoint) is str and endpoint.casefold()==system["name"].casefold()) or (
        (type(endpoint) is int or (type(endpoint) is str and endpoint.isascii() and endpoint.isdigit())) and _id(endpoint)==system["system_address"])

def parse_candidate(raw, evidence=None):
    payload=strict_loads(raw)
    require(isinstance(payload,dict) and payload.get("status")=="ok" and payload.get("state")=="completed",
            "expected completed SpanshTools JSON")
    params,res=payload.get("parameters"),payload.get("result")
    require(isinstance(params,dict) and isinstance(res, dict) and isinstance(params.get("algorithm"),str)
            and not any(k in params for k in ("efficiency","calculate_starting_fuel","body_types","use_mapping_value")),
            "only Exact Plotter is supported")
    jumps=res.get("jumps")
    require(isinstance(jumps,list) and 2<=len(jumps)<=256,"missing or oversized jump path")
    path=[]
    for i,j in enumerate(jumps):
        require(isinstance(j,dict),"invalid jump row")
        name=j.get("name")
        require(type(name) is str and 0<len(name)<=128 and not any(ord(ch)<32 for ch in name),"invalid system name")
        require("has_neutron" in j and type(j["has_neutron"]) is bool and not j["has_neutron"],
                "neutron status missing or neutron route is unsupported")
        require("must_refuel" in j and type(j["must_refuel"]) is bool,"refuel evidence unknown")
        distance=_real(j.get("distance"),"jump distance")
        require((i==0 and distance==0) or (i>0 and distance>0),"invalid jump order/distance")
        system={"system_address":_id(j.get("id64")),"name":name,
                "distance_mly_upper":math.ceil(distance*1000),"must_refuel":j["must_refuel"],
                "fuel_used_tons":_real(j.get("fuel_used"),"fuel used"),
                "fuel_in_tank_tons":_real(j.get("fuel_in_tank"),"fuel in tank")}
        path.append(system)
    require(len({x["system_address"] for x in path})==len(path),"repeated system")
    require(_same_endpoint(params.get("source"),path[0]) and _same_endpoint(params.get("destination"),path[-1]),
            "route endpoint mismatch")
    result={"format":"edap-spanshtools-exact-v1","source_version":"1.1.2",
            "status":"candidate_only","system_path":path,"matching_evidence_paths":[],
            "authority":"advisory_only_never_live_execution",
            "requires":["independent dock/market IDs, pads, stock/demand/prices and timestamps",
                        "independent exact directed hop distances, laden jump range, fuel/refuel feasibility",
                        "independent travel/dwell/expenses evidence"]}
    if evidence is not None:
        inp=parse_inputs(evidence)
        for proof in inp.paths:
            expected=[(proof.hops[0].from_address,proof.hops[0].from_system.casefold())]+[(h.to_address,h.to_system.casefold()) for h in proof.hops]
            actual=[(x["system_address"],x["name"].casefold()) for x in path]
            if proof.verified and expected==actual and len(proof.hops)==len(path)-1 and all(
                    x["distance_mly_upper"]<=h.distance_mly<=inp.ship.laden_range_mly for x,h in zip(path[1:],proof.hops)):
                result["matching_evidence_paths"].append({"origin_market":proof.origin_market,"destination_market":proof.destination_market})
    result["candidate_digest"]=hashlib.sha256(json.dumps(result,sort_keys=True,allow_nan=False).encode()).hexdigest()
    return result

def _read(path):
    with path.open("rb") as f: data=f.read(4*1024*1024+1)
    require(len(data)<=4*1024*1024,"oversized input")
    return data.decode("utf-8-sig")

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route",type=Path,required=True)
    parser.add_argument("--evidence",type=Path)
    args=parser.parse_args(argv)
    try: result=parse_candidate(_read(args.route),_read(args.evidence) if args.evidence else None)
    except (ValueError,TypeError,OSError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc)}));return 2
    print(json.dumps(result,indent=2));return 0

if __name__=="__main__":
    raise SystemExit(main())
