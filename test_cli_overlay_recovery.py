"""Mocked tests of exact patched GUI/overlay source; no native window creation,
no game input, no EDAPGui/ED_AP/EDlogger import or live process interaction.
"""
import ast,types,unittest,logging,threading
from pathlib import Path
from unittest.mock import Mock

ROOT=Path(__file__).parent
class WinError(Exception):
    def __init__(self,code=1400):super().__init__(code,'GetWindowRect','Invalid window handle');self.winerror=code

def methods_file(name,cls,names):
    tree=ast.parse((ROOT/name).read_text(encoding='utf-8-sig'))
    node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name==cls)
    methods=[n for n in node.body if isinstance(n,ast.FunctionDef) and n.name in names]
    return methods

def overlay_class(gui):
    tree=ast.parse((ROOT/'Overlay.py').read_text(encoding='utf-8-sig'))
    vector=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Vector')
    target=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Overlay')
    names={'_invalid_handle','_GetTargetWindowRect','_hide_target_overlay','overlay_paint','overlay_quit'}
    target.body=[n for n in target.body if isinstance(n,ast.FunctionDef) and n.name in names]
    scope={'win32gui':gui,'win32con':types.SimpleNamespace(SW_HIDE=0,SW_SHOWNOACTIVATE=4,RDW_INVALIDATE=1,RDW_ERASE=4,WM_CLOSE=16),'pywintypes':types.SimpleNamespace(error=WinError)}
    exec(compile(ast.Module(body=[vector,target],type_ignores=[]),'mock_overlay','exec'),scope)
    return scope['Overlay'],scope['Vector']

class TestOverlay(unittest.TestCase):
    def make(self):
        g=Mock();g.IsWindow.side_effect=lambda h:h in (100,20);g.GetWindowText.return_value='Elite - Dangerous (CLIENT)';g.FindWindow.return_value=0;g.IsIconic.return_value=False;g.GetWindowRect.return_value=(10,20,110,220)
        O,V=overlay_class(g);o=O();o.parent='Elite - Dangerous (CLIENT)';o.hWindow=100;o.tHwnd=20;o.targetRect=V(10,20,100,200);o._closed=False;o._target_visible=True;o._close_lock=threading.Lock();o._native_hwnd=100
        return g,o,V
    def test_destroyed_target_hides(self):
        g,o,_=self.make();g.IsWindow.side_effect=lambda h:h==100
        self.assertFalse(o.overlay_paint());self.assertIsNone(o.tHwnd);g.ShowWindow.assert_called_once_with(100,0);g.RedrawWindow.assert_not_called()
    def test_race_invalid_target_rect(self):
        g,o,_=self.make();g.GetWindowRect.side_effect=WinError()
        self.assertFalse(o.overlay_paint());self.assertIsNone(o.tHwnd);g.RedrawWindow.assert_not_called()
    def test_reacquire_exact_new_game_window(self):
        g,o,_=self.make();g.IsWindow.side_effect=lambda h:h in (100,30);g.FindWindow.return_value=30
        self.assertTrue(o.overlay_paint());self.assertEqual(o.tHwnd,30);g.FindWindow.assert_called_once_with(None,o.parent);g.RedrawWindow.assert_called_once()
    def test_reused_handle_wrong_title(self):
        g,o,_=self.make();g.GetWindowText.side_effect=lambda h:'Other app' if h==20 else o.parent;g.IsWindow.side_effect=lambda h:h in (100,20,30);g.FindWindow.return_value=30
        self.assertTrue(o.overlay_paint());self.assertEqual(o.tHwnd,30);g.GetWindowRect.assert_called_once_with(30)
    def test_minimized_hides_and_resume_shows_without_activation(self):
        g,o,_=self.make();g.IsIconic.return_value=True;self.assertFalse(o.overlay_paint())
        g.IsIconic.return_value=False;self.assertTrue(o.overlay_paint());g.ShowWindow.assert_any_call(100,4)
    def test_geometry_same_sum_moves(self):
        g,o,V=self.make();self.assertNotEqual(V(10,20,100,200),V(20,10,100,200));g.GetWindowRect.return_value=(20,10,120,210)
        self.assertTrue(o.overlay_paint());g.MoveWindow.assert_called_once_with(100,20,10,100,200,True);g.GetWindowRect.assert_called_once()
    def test_overlay_window_missing(self):
        g,o,_=self.make();g.IsWindow.side_effect=lambda h:h==20;self.assertFalse(o.overlay_paint());g.RedrawWindow.assert_not_called()
    def test_redraw_destroyed_race(self):
        g,o,_=self.make();g.RedrawWindow.side_effect=WinError();self.assertFalse(o.overlay_paint());self.assertIsNone(o.hWindow)
    def test_move_destroyed_race(self):
        g,o,_=self.make();g.GetWindowRect.return_value=(20,10,120,210);g.MoveWindow.side_effect=WinError();self.assertFalse(o.overlay_paint());g.RedrawWindow.assert_not_called()
    def test_unrelated_error_not_silently_masked(self):
        g,o,_=self.make();g.GetWindowRect.side_effect=WinError(5)
        with self.assertRaises(WinError):o.overlay_paint()
    def test_quit_when_handle_already_destroyed(self):
        g,o,_=self.make();g.IsWindow.side_effect=lambda h:h==20;o.overlay_quit();self.assertTrue(o._closed);g.PostMessage.assert_not_called()
    def test_fullscreen_debug_overlay_without_parent_still_draws(self):
        g,o,_=self.make();o.parent='';o.tHwnd=None;self.assertTrue(o.overlay_paint());g.RedrawWindow.assert_called_once();g.FindWindow.assert_not_called()


def gui_class():
    methods=methods_file('EDAPGui.py','APGui',{'cli_start','cli_stop','_cli_restore_fsd_controls','check_cb','start_fsd','stop_fsd'})
    cls=ast.ClassDef(name='MockGui',bases=[],keywords=[],body=methods,decorator_list=[]);ast.fix_missing_locations(cls)
    scope={'logger':logging.getLogger('gui_mock')};exec(compile(ast.Module(body=[cls],type_ignores=[]),'mock_gui','exec'),scope);return scope['MockGui']
class Var:
    def __init__(self):self.v=0
    def set(self,v):self.v=v
    def get(self):return self.v

class TestCLI(unittest.TestCase):
    def make(self):
        from EDAP_data import FlagsInMainShip
        g=gui_class()();g.FSD_A_running=False;g.checkboxvar={'FSD Route Assist':Var()};g.lab_ck={k:Mock() for k in ('AFK Combat Assist','Supercruise Assist','Waypoint Assist','Robigo Assist','DSS Assist')}
        ap=types.SimpleNamespace(config={'RealtimeAlignment':True,'RealtimeAlignmentTestOnly':True,'RealtimeSmooth':True,'RealtimeDualAxis':True},keys=types.SimpleNamespace(activate_window=False),fsd_assist_enabled=False,vce=types.SimpleNamespace(say=Mock()),set_overlay=Mock(side_effect=RuntimeError('must not call unrelated overlay')))
        ap.set_fsd_assist=lambda b:setattr(ap,'fsd_assist_enabled',b);g.ed_ap=ap;g.log_msg=Mock();g.update_statusline=Mock();g.cli_status=lambda:{'running':ap.fsd_assist_enabled or g.FSD_A_running,'other_assists':False,'game_foreground':True,'gui_focus':0,'flags':FlagsInMainShip,'flags2':0,'destination':{'Name':'Test system','Body':0}}
        return g,ap
    def test_cli_start_only_fsd_no_overlay_side_effect(self):
        g,a=self.make();r=g.cli_start('align');self.assertTrue(r['accepted']);self.assertTrue(a.fsd_assist_enabled);a.set_overlay.assert_not_called()
    def test_cli_start_notification_failure_reports_accepted(self):
        g,a=self.make();a.vce.say.side_effect=RuntimeError('voice offline');r=g.cli_start('align');self.assertTrue(r['accepted']);self.assertTrue(r['running']);self.assertTrue(a.fsd_assist_enabled);self.assertEqual(r['warning'],'start_notification_failed')
    def test_prestart_failure_restores_widgets(self):
        g,a=self.make();g.lab_ck['Waypoint Assist'].config.side_effect=RuntimeError('widget invalid');r=g.cli_start('align');self.assertFalse(r['accepted']);self.assertFalse(a.fsd_assist_enabled);self.assertEqual(g.checkboxvar['FSD Route Assist'].get(),0);self.assertIsNone(a._rt_cli_mode);self.assertEqual(a._rt_cli_result,'start_failed');g.lab_ck['AFK Combat Assist'].config.assert_any_call(state='active')
    def test_set_engine_failure_rollback(self):
        g,a=self.make();a.set_fsd_assist=Mock(side_effect=RuntimeError('failed before start'));r=g.cli_start('align');self.assertFalse(r['accepted']);self.assertFalse(g.FSD_A_running);self.assertFalse(a.fsd_assist_enabled)
    def test_cli_completed_before_response_accurate(self):
        g,a=self.make()
        def finish(_):a._rt_cli_mode=None;a._rt_cli_result='foreground_not_ready';raise RuntimeError('notification')
        g.check_cb=finish;r=g.cli_start('align');self.assertTrue(r['accepted']);self.assertFalse(r['running']);self.assertEqual(r['last_result'],'foreground_not_ready')
    def test_cli_stop_no_overlay(self):
        g,a=self.make();self.assertTrue(g.cli_start('align')['accepted']);self.assertTrue(g.cli_stop()['accepted']);self.assertFalse(a.fsd_assist_enabled);a.set_overlay.assert_not_called()
    def test_cli_stop_notification_failure_reports_stop(self):
        g,a=self.make();g.cli_start('align');a.vce.say.side_effect=RuntimeError('voice');r=g.cli_stop();self.assertTrue(r['accepted']);self.assertFalse(a.fsd_assist_enabled);self.assertEqual(g.checkboxvar['FSD Route Assist'].get(),0)
    def test_engine_stop_callback_survives_cosmetic_failure(self):
        g,a=self.make();g.cli_start('align');a.fsd_assist_enabled=False;g.checkboxvar['FSD Route Assist'].set(0)
        a.vce.say.side_effect=RuntimeError('audio gone');g.check_cb('FSD Route Assist')
        self.assertFalse(g.FSD_A_running);self.assertFalse(a.fsd_assist_enabled);g.lab_ck['DSS Assist'].config.assert_any_call(state='active')
    def test_cli_stop_failure_reports_running(self):
        g,a=self.make();g.cli_start('align');a.set_fsd_assist=Mock(side_effect=RuntimeError('interrupt failed'));r=g.cli_stop();self.assertFalse(r['accepted']);self.assertTrue(r['running']);self.assertTrue(a.fsd_assist_enabled)
    def test_cli_stop_engine_enabled_gui_flag_false(self):
        g,a=self.make();a.fsd_assist_enabled=True;a._rt_cli_mode='align';g.FSD_A_running=False;r=g.cli_stop();self.assertTrue(r['accepted']);self.assertFalse(a.fsd_assist_enabled)

if __name__=='__main__':unittest.main()
