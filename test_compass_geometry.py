import unittest, math
from compass_geometry import compass_error
class GeometryTests(unittest.TestCase):
    def test_rim_continuous(self):
        x=y=2**-.5
        for behind in (False,True):
            p,q=compass_error(x,y,behind)
            self.assertAlmostEqual(math.hypot(p,q),90,places=5)
            self.assertAlmostEqual(p,q)
    def test_behind_to_rim_to_front(self):
        values=[math.hypot(*compass_error(x,.2,b)) for x,b in ((.1,True),(.5,True),(.98,True),(.98,False),(.5,False),(.1,False))]
        self.assertEqual(values,sorted(values,reverse=True))
    def test_cardinal_signs_and_center(self):
        self.assertEqual(compass_error(0,0,False),(0,0))
        self.assertEqual(compass_error(0,0,True),(0,180))
        p,q=compass_error(-.25,.25,False)
        self.assertGreater(p,0);self.assertLess(q,0)
    def test_over_rim_clamp_keeps_direction(self):
        p,q=compass_error(.9,.6,False)
        self.assertAlmostEqual(math.hypot(p,q),90)
        self.assertAlmostEqual(q/p,1.5)
