from dataclasses import replace
import unittest
from trade_menu_traversal import *


def goal(side="buy"):
    balance=212401058 if side=="buy" else 212400859
    price=199 if side=="buy" else 180
    order=Order("synthetic-"+side,"Anandini","Hennepin Terminal",3226702336,
                side,"basicmedicines",1,price,price if side=="buy" else 0,1000000)
    return Goal(order,price,100,balance,0 if side=="buy" else 1)


def obs(g,t,**updates):
    values=dict(frame_id=f"fixture-{t}",captured_at=t,window_id=1234,
                foreground_verified=True,docked=True,gui_focus=5,market=g.order.market,
                station=g.order.station,system=g.order.system,balance=g.balance,
                cargo_count=g.cargo_count,capacity=50,screen="list",focus="tab",
                active_tab=g.order.side,focused_tab=g.order.side,tab_verified=True)
    values.update(updates)
    return Observation(**values)


def row(g,t,index,item,**updates):
    return obs(g,t,focus="row",row_index=index,row_commodity=item,
               detail_commodity=item,row_verified=True,**updates)


def dialog(g,t,qty,focus,**updates):
    return obs(g,t,screen="dialog",focus=focus,dialog_verified=True,dialog_side=g.order.side,
               dialog_commodity="basicmedicines",quantity=qty,
               quantity_max=50 if g.order.side=="buy" else 1,
               unit_price=g.quote_unit,total=g.quote_unit*qty,
               action_selected=(focus=="confirmation"),action_enabled=(qty>0),**updates)


class MenuTests(unittest.TestCase):
    def assert_action(self,state,ob,action):
        r=step(state,ob,ob.captured_at)
        self.assertIsNotNone(r.proposal,r.state.detail)
        self.assertEqual(r.proposal.action,action)
        self.assertEqual(r.state.phase,Phase.WAIT_NAVIGATION)
        return r.state

    def test_exact_buy_workflow(self):
        g=goal();s=start(g,100,1234)
        s=self.assert_action(s,obs(g,100),Action.ENTER_ROWS)
        s=self.assert_action(s,row(g,101,0,"basicmedicines"),Action.OPEN_DIALOG)
        s=self.assert_action(s,dialog(g,102,0,"quantity"),Action.INCREMENT_QUANTITY)
        s=self.assert_action(s,dialog(g,103,1,"quantity"),Action.FOCUS_CONFIRM)
        r=step(s,dialog(g,104,1,"confirmation"),104)
        self.assertTrue(r.ready_transaction)
        self.assertIsNone(r.proposal)
        self.assertEqual(r.state.steps,4)

    def test_exact_sell_workflow_eight_independent_rows(self):
        g=goal("sell");s=start(g,100,1234)
        s=self.assert_action(s,obs(g,100,active_tab="buy",focused_tab="sell"),Action.SELECT_TAB)
        s=self.assert_action(s,obs(g,101),Action.ENTER_ROWS)
        for i in range(8):
            s=self.assert_action(s,row(g,102+i,i,"unknown_other_verified_symbol_"+str(i)),Action.NEXT_ROW)
        s=self.assert_action(s,row(g,110,8,"basicmedicines"),Action.OPEN_DIALOG)
        r=step(s,dialog(g,111,1,"confirmation"),111)
        self.assertTrue(r.ready_transaction)
        self.assertIsNone(r.proposal)
        self.assertEqual((r.state.steps,r.state.row_steps),(11,8))

    def test_row_detail_mismatch_no_proposal(self):
        g=goal();s=start(g,100,1234)
        o=replace(row(g,100,0,"basicmedicines"),detail_commodity="wine")
        result=step(s,o,100)
        self.assertEqual(result.state.phase,Phase.BLOCKED)
        self.assertIsNone(result.proposal)

    def test_duplicate_frame_pending_no_repeat(self):
        g=goal();s=start(g,100,1234);o=obs(g,100)
        first=step(s,o,100)
        same=step(first.state,o,100.1)
        self.assertIsNone(same.proposal)
        self.assertEqual(first.state.pending,same.state.pending)
        stale_copy=step(s,o,100)
        self.assertEqual(first.proposal.token,stale_copy.proposal.token)

    def test_bad_row_transition_blocks(self):
        g=goal("sell");s=start(g,100,1234)
        s=self.assert_action(s,row(g,100,0,"other"),Action.NEXT_ROW)
        r=step(s,row(g,101,2,"basicmedicines"),101)
        self.assertEqual(r.state.phase,Phase.BLOCKED)

    def test_wrong_tab_focus_no_guess(self):
        g=goal("sell");s=start(g,100,1234)
        r=step(s,obs(g,100,active_tab="buy",focused_tab=None),100)
        self.assertIsNone(r.proposal)
        self.assertEqual(r.state.phase,Phase.BLOCKED)

    def test_actual_tab_focus_activation_sequence(self):
        g=goal("sell");s=start(g,100,1234)
        start_row=replace(row(g,100,0,"basicmedicines"),active_tab="buy",focused_tab="buy")
        s=self.assert_action(s,start_row,Action.RETURN_TAB_FOCUS)
        s=self.assert_action(s,obs(g,101,active_tab="buy",focused_tab="buy"),Action.FOCUS_SELL_TAB)
        s=self.assert_action(s,obs(g,102,active_tab="buy",focused_tab="sell"),Action.SELECT_TAB)
        s=self.assert_action(s,obs(g,103,active_tab="sell",focused_tab="sell"),Action.ENTER_ROWS)
        self.assertEqual(s.steps,4)

    def test_sell_to_buy_focus_up(self):
        g=goal();s=start(g,100,1234)
        s=self.assert_action(s,obs(g,100,active_tab="sell",focused_tab="sell"),Action.FOCUS_BUY_TAB)
        s=self.assert_action(s,obs(g,101,active_tab="sell",focused_tab="buy"),Action.SELECT_TAB)
        s=self.assert_action(s,obs(g,102),Action.ENTER_ROWS)
        self.assertEqual(s.steps,3)

    def test_focus_move_must_not_activate_table(self):
        g=goal("sell");s=start(g,100,1234)
        s=self.assert_action(s,obs(g,100,active_tab="buy",focused_tab="buy"),Action.FOCUS_SELL_TAB)
        result=step(s,obs(g,101,active_tab="sell",focused_tab="sell"),101)
        self.assertEqual(result.state.phase,Phase.BLOCKED)
        self.assertIsNone(result.proposal)

    def test_stale_and_unknown_wait_deadline_block(self):
        g=goal();s=start(g,100,1234)
        self.assertIsNone(step(s,obs(g,100),103).proposal)
        self.assertIsNone(step(s,obs(g,104,screen="unknown"),104).proposal)
        self.assertEqual(step(s,obs(g,161),161).state.phase,Phase.BLOCKED)

    def test_context_and_cargo_changed(self):
        g=goal();s=start(g,100,1234)
        for changes in ({"foreground_verified":False},{"cargo_count":1},{"balance":1},
                        {"window_id":2},{"market":3},{"docked":False}):
            r=step(s,obs(g,100,**changes),100)
            self.assertEqual(r.state.phase,Phase.BLOCKED)
            self.assertIsNone(r.proposal)

    def test_dialog_mismatch_or_wrong_qty_blocks(self):
        g=goal();s=start(g,100,1234)
        for changes in ({"total":200},{"dialog_commodity":"wine"},{"dialog_verified":False},
                        {"quantity":2},{"action_enabled":False}):
            o=replace(dialog(g,100,1,"confirmation"),**changes)
            r=step(s,o,100)
            self.assertEqual(r.state.phase,Phase.BLOCKED)
            self.assertIsNone(r.proposal)

    def test_budget_and_unproven_amount(self):
        g=goal()
        with self.assertRaises(Rejected):start(replace(g,order=replace(g.order,amount=2,budget=398)),100,1234)
        with self.assertRaises(Rejected):start(replace(g,quote_unit=200),100,1234)

    def test_row_bound(self):
        g=replace(goal("sell"),max_rows=1)
        s=start(g,100,1234)
        s=self.assert_action(s,row(g,100,0,"other"),Action.NEXT_ROW)
        r=step(s,row(g,101,1,"different"),101)
        self.assertEqual(r.state.phase,Phase.BLOCKED)
        self.assertIsNone(r.proposal)

    def test_terminal_never_emits_confirmation(self):
        g=goal("sell");s=start(g,100,1234)
        r=step(s,dialog(g,100,1,"confirmation"),100)
        self.assertTrue(r.ready_transaction)
        self.assertIsNone(step(r.state,dialog(g,101,1,"confirmation"),101).proposal)


if __name__=="__main__":unittest.main()
