import itertools,random,unittest
from fractions import Fraction
from type9_hourly_rate_planner import compare,Timing,marginal_line_break_even
from type9_mixed_fill_planner import Candidate
from trade_validation_lab import Rejected


def c(name,buy,margin,cap):return Candidate(name,name,buy,buy+margin,cap,cap,cap)


class RatePlannerTests(unittest.TestCase):
    def test_palladium_overhead_example(self):
        candidates=(c('silver',4194,36014,784),c('palladium',53650-48294,48294,12))
        result=compare(candidates,784,100_000_000,Timing(3000,120))
        self.assertEqual(result.rate_best.quantities,(('silver',784),))
        self.assertEqual(result.gross_best.quantities,(('palladium',12),('silver',772)))
        self.assertEqual(result.gross_best.gross_margin-result.rate_best.gross_margin,147360)
        self.assertEqual(marginal_line_break_even(147360,120,30_000_000),(False,Fraction(1_000_000)))
    def test_zero_time_selects_gross(self):
        result=compare((c('gold',5025,45609,262),c('silver',4194,36014,784)),784,10_000_000,Timing(3000,0))
        self.assertEqual(result.rate_best,result.gross_best)
        self.assertEqual(result.rate_best.quantities,(('gold',262),('silver',522)))
    def test_substantial_margin_worth_extra_line(self):
        result=compare((c('gold',5025,45609,262),c('silver',4194,36014,784)),784,10_000_000,Timing(3000,120))
        self.assertEqual(result.rate_best.quantities,(('gold',262),('silver',522)))
    def test_budget_binding_three_matches_bruteforce(self):
        rng=random.Random(301)
        names=('gold','silver','gallite')
        for _ in range(50):
            cs=tuple(c(name,rng.randint(1,8),rng.randint(1,15),rng.randint(1,5)) for name in names)
            cap=rng.randint(1,7);budget=rng.randint(max(x.buy for x in cs),20);t=Timing(100,30,1,1)
            r=compare(cs,cap,budget,t)
            feasible=[]
            for qs in itertools.product(*(range(x.cap+1) for x in cs)):
                n=sum(q>0 for q in qs)
                if n and sum(qs)<=cap and sum(q*x.buy for q,x in zip(qs,cs))<=budget:
                    feasible.append(Fraction((sum(q*x.margin for q,x in zip(qs,cs))-1-n)*3600,100+30*n))
            self.assertEqual(r.rate_best.credits_per_hour,max(feasible))
    def test_four_affordable_and_budget_binding_rejected(self):
        cs=tuple(c(name,10,margin,3) for name,margin in zip(('gold','silver','gallite','palladium'),(15,14,13,12)))
        self.assertEqual(compare(cs,12,120,Timing(100,0)).rate_best.tons,12)
        with self.assertRaisesRegex(Rejected,'four-commodity'):compare(cs,12,60,Timing(100,5))
    def test_invalid_times_and_caps(self):
        cs=(c('gold',1,2,1),)
        for t in (Timing(0,1),Timing(1,-1),Timing(1,1,per_line_expense=-1),Timing(True,1)):
            with self.assertRaises(Rejected):compare(cs,10,10,t)
        with self.assertRaises(Rejected):compare((Candidate('gold','gold',1,2,2,1,5),),10,10,Timing(1,1))
    def test_no_positive_net_refuses(self):
        with self.assertRaisesRegex(Rejected,'skip cycle'):compare((c('gold',1,2,1),),3,3,Timing(100,20,3))
    def test_same_rate_not_improvement(self):
        self.assertEqual(marginal_line_break_even(1_000_000,120,30_000_000),(False,Fraction(1_000_000)))
        self.assertEqual(marginal_line_break_even(1_000_001,120,30_000_000),(True,Fraction(1_000_000)))

if __name__=='__main__':unittest.main()
