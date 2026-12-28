"""Mocked actual UI handlers; never connects to or operates the game."""
import ast,pathlib,types,unittest,logging
from EDAP_data import FlagsInMainShip,FlagsHardpointsDeployed

def methods():
    p=ast.parse(pathlib.Path('EDAPGui.py').read_text(encoding='utf-8'))
    names={'cli_start','cli_stop'}
    nodes=[n for n in ast.walk(p) if isinstance(n,ast.FunctionDef) and n.name in names]
    scope={'logger':logging.getLogger('cli_gui_mock')};exec(compile(ast.Module(body=nodes,type_ignores=[]),'mocked_cli','exec'),scope);return scope
class CliGuiTests(unittest.TestCase):
    def make(self):
        data={'running':False,'other_assists':False,'game_foreground':True,'gui_focus':0,'flags':FlagsInMainShip,'flags2':0,'destination':{'Body':0,'Name':'Test star'}}
        events=[];cfg={'RealtimeAlignment':True,'RealtimeAlignmentTestOnly':True,'RealtimeSmooth':True,'RealtimeDualAxis':True}
        var=types.SimpleNamespace(set=lambda v:events.append(('checkbox',v)))
        ap=types.SimpleNamespace(config=cfg,keys=types.SimpleNamespace(activate_window=False),_rt_cli_mode=None,fsd_assist_enabled=False)
        ui=types.SimpleNamespace(ed_ap=ap,FSD_A_running=False,cli_status=lambda:data,checkboxvar={'FSD Route Assist':var},check_cb=lambda n:events.append(('callback',n)))
        return ui,data,events
    def test_explicit_start_modes(self):
        for mode in ('align','jump'):
            ui,d,e=self.make();r=methods()['cli_start'](ui,mode)
            self.assertTrue(r['accepted']);self.assertEqual(ui.ed_ap._rt_cli_mode,mode);self.assertEqual(e,[('checkbox',1),('callback','FSD Route Assist')])
    def test_focus_active_assist_and_state_gate(self):
        for changes in ({'game_foreground':False},{'gui_focus':1},{'running':True},{'other_assists':True},{'flags':FlagsInMainShip|FlagsHardpointsDeployed},{'destination':{'Body':1,'Name':'Local station'}}):
            ui,d,e=self.make();d.update(changes);r=methods()['cli_start'](ui,'jump');self.assertFalse(r['accepted']);self.assertEqual(e,[])
    def test_cannot_start_legacy_or_focus_stealing_mode(self):
        ui,d,e=self.make();ui.ed_ap.keys.activate_window=True;self.assertFalse(methods()['cli_start'](ui,'jump')['accepted']);self.assertEqual(e,[])
        ui,d,e=self.make();ui.ed_ap.config['RealtimeAlignmentTestOnly']=False;self.assertFalse(methods()['cli_start'](ui,'jump')['accepted']);self.assertEqual(e,[])
    def test_stop_only_cli_mode(self):
        ui,d,e=self.make();self.assertFalse(methods()['cli_stop'](ui)['accepted']);self.assertEqual(e,[])
        ui.ed_ap._rt_cli_mode='jump';ui.ed_ap.fsd_assist_enabled=True;ui.FSD_A_running=True;self.assertTrue(methods()['cli_stop'](ui)['accepted']);self.assertEqual(e,[('checkbox',0),('callback','FSD Route Assist')])
