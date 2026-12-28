"""Offline exact credits/hour comparison of bounded commodity baskets.

Inputs are caller-provided verified local candidate quotes (not outside quotes),
explicit time estimates, and budget. No trading authority or live game input.
"""
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from type9_mixed_fill_planner import Candidate, optimize, require
from trade_validation_lab import Rejected


@dataclass(frozen=True)
class Timing:
    # Fixed journey and station overhead, excluding per-commodity actions.
    fixed_seconds: int
    # Measured or explicitly estimated seconds for one buy+sell pair per line.
    per_line_seconds: int
    fixed_expense: int = 0
    per_line_expense: int = 0
    # Known independent other-leg gross margin for comparison, otherwise zero.
    other_leg_margin: int = 0


@dataclass(frozen=True)
class RatePlan:
    quantities: tuple[tuple[str,int],...]
    tons: int
    cost: int
    gross_margin: int
    net_projected: int
    seconds: int

    @property
    def credits_per_hour(self):
        return Fraction(self.net_projected*3600,self.seconds)


@dataclass(frozen=True)
class Comparison:
    rate_best: RatePlan
    gross_best: RatePlan
    alternatives: tuple[RatePlan,...]


def _check(candidates,capacity,budget,timing):
    require(isinstance(timing,Timing) and all(type(x) is int for x in vars(timing).values()),
            'explicit integer timing/expense inputs required')
    require(timing.fixed_seconds>0 and timing.per_line_seconds>=0 and timing.fixed_expense>=0
            and timing.per_line_expense>=0 and timing.other_leg_margin>=0,'invalid time or cost')
    require(type(capacity) is int and 1<=capacity<=784 and type(budget) is int and budget>0,
            'invalid capacity or spendable budget')
    require(1<=len(candidates)<=4 and len({c.item for c in candidates})==len(candidates),
            'one to four distinct verified local candidates required')
    for c in candidates:
        require(isinstance(c,Candidate) and c.item in ('gold','silver','gallite','palladium')
                and all(type(x) is int for x in (c.buy,c.sell,c.cap,c.source_stock,c.dest_demand))
                and c.buy>0 and c.sell>c.buy and 0<c.cap<=min(c.source_stock,c.dest_demand),
                'invalid or unchecked local candidate')


def _maximum_margin(subset,capacity,budget):
    ordered=sorted(subset,key=lambda c:(-c.margin,c.buy,c.item)); free=capacity; greedy=[]
    for c in ordered:
        q=min(c.cap,free); greedy.append((c,q)); free-=q
    if sum(c.buy*q for c,q in greedy)<=budget:return tuple(greedy)
    if len(ordered)<=3:return optimize(ordered,capacity,budget)[1]
    # Existing exact solver is bounded to three. Never silently approximate a
    # budget-binding 4-commodity feasible set and claim optimal hourly rate.
    raise Rejected('budget binds four-commodity comparison; exact solve unavailable')


def compare(candidates,capacity,budget,timing):
    """Enumerate all nonempty commodity supports; their maximum gross profit
    fill gives the exact maximum rate at a fixed per-support duration. Any
    zero quantities returned by the inner optimizer reduce actual support.
    This cannot omit a better plan: every positive support appears in the
    enumeration, and its own profit maximizer has no larger support.
    """
    candidates=tuple(candidates);_check(candidates,capacity,budget,timing); plans={}
    for n in range(1,len(candidates)+1):
        for subset in combinations(candidates,n):
            quantities=_maximum_margin(subset,capacity,budget)
            quantities=tuple((c,q) for c,q in quantities if q)
            if not quantities:continue
            key=tuple(sorted((c.item,q) for c,q in quantities)); tons=sum(q for c,q in quantities)
            cost=sum(c.buy*q for c,q in quantities);margin=sum(c.margin*q for c,q in quantities)
            count=len(quantities);seconds=timing.fixed_seconds+count*timing.per_line_seconds
            net=margin+timing.other_leg_margin-timing.fixed_expense-count*timing.per_line_expense
            require(tons<=capacity and cost<=budget and all(0<q<=c.cap for c,q in quantities),
                    'optimizer invariant failed')
            plans[key]=RatePlan(key,tons,cost,margin,net,seconds)
    require(plans,'no affordable positive quantity')
    def by_rate(p):return (p.credits_per_hour,p.net_projected,-p.seconds,p.tons,-p.cost,p.quantities)
    alternatives=tuple(sorted(plans.values(),key=by_rate,reverse=True))
    gross=max(alternatives,key=lambda p:(p.gross_margin,p.credits_per_hour,p.tons,-p.cost,p.quantities))
    require(alternatives[0].net_projected>0,'no positive projected net rate; skip cycle')
    return Comparison(alternatives[0],gross,alternatives)


def marginal_line_break_even(profit,seconds,baseline_credits_per_hour):
    """Strictly improves rate if added net profit exceeds time opportunity cost.
    Equal rate is not improvement. Replacement margin/fees must be subtracted
    from profit; this function is not itself a trade recommendation.
    """
    require(type(profit) is int and type(seconds) is int and seconds>=0
            and type(baseline_credits_per_hour) is int and baseline_credits_per_hour>=0,
            'invalid incremental inputs')
    required=Fraction(baseline_credits_per_hour*seconds,3600)
    return profit>required,required
