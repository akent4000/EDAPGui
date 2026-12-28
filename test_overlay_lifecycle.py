"""Exercise methods compiled from exact Overlay.py; simulated native message queues only."""
import ast
from pathlib import Path
import threading
import types
import unittest
from unittest.mock import Mock

class WinError(Exception):
    def __init__(self,n):
        self.winerror=n
        super().__init__(n,'simulated')

def build(gui):
    tree=ast.parse((Path(__file__).parent/'Overlay.py').read_text(encoding='utf-8-sig'))
    vector=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Vector')
    overlay=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Overlay')
    names={'overlay_win32_run','overlay_quit','wndProc','_invalid_handle'}
    overlay.body=[n for n in overlay.body if isinstance(n,ast.FunctionDef) and n.name in names]
    consts={name:1<<i for i,name in enumerate(('CS_HREDRAW','CS_VREDRAW','IDC_ARROW','WHITE_BRUSH',
              'WS_EX_COMPOSITED','WS_EX_LAYERED','WS_EX_NOACTIVATE','WS_EX_TOPMOST',
              'WS_EX_TRANSPARENT','WS_DISABLED','WS_POPUP','WS_VISIBLE','SM_CXSCREEN','SM_CYSCREEN',
              'LWA_COLORKEY','LWA_ALPHA','HWND_TOPMOST','SWP_NOACTIVATE','SWP_NOMOVE','SWP_NOSIZE',
              'WM_PAINT','WM_DESTROY','WM_CLOSE'))}
    scope={'win32gui':gui,'win32api':Mock(),'win32con':types.SimpleNamespace(**consts),
           'pywintypes':types.SimpleNamespace(error=WinError)}
    exec(compile(ast.Module(body=[vector,overlay],type_ignores=[]),'exact_mock_overlay','exec'),scope)
    return scope['Overlay'],scope['win32con']

class Fixture:
    def __init__(self):
        self.g=Mock()
        O,self.c=build(self.g)
        self.o=O()
        self.o.parent='synthetic-parent-never-present'
        self.o._closed=False;self.o._close_lock=threading.Lock()
        self.o.hWindow=None;self.o._native_hwnd=None;self.o.tHwnd=None
        self.o._GetTargetWindowRect=Mock(return_value=None)
        self.o.overlay_paint=Mock()
        self.alive=True
        self.g.IsWindow.side_effect=lambda h: h==100 and self.alive
        self.g.CreateWindowEx.return_value=100
        self.g.DestroyWindow.side_effect=self.destroy
        self.g.DefWindowProc.side_effect=self.defproc
        self.queue=[]
        self.g.PostMessage.side_effect=lambda *a:self.queue.append(a)
        self.g.PumpMessages.side_effect=self.pump
    def destroy(self,h):
        assert self.alive and h==100
        self.o.wndProc(h,self.c.WM_DESTROY,0,0)
        self.alive=False
    def defproc(self,h,m,w,l):
        if m==self.c.WM_CLOSE:self.g.DestroyWindow(h)
        return 0
    def pump(self):
        for msg in self.queue:
            self.o.wndProc(*msg)
    def assert_closed(self,tc):
        tc.assertTrue(self.o._closed)
        tc.assertIsNone(self.o._native_hwnd)
        tc.assertIsNone(self.o.hWindow)
        self.g.PostQuitMessage.assert_called_once_with(0)
        self.g.DestroyWindow.assert_called_once_with(100)

class OverlayLifecycle(unittest.TestCase):
    def test_exact_bound_wndproc_destroy_no_name_error(self):
        f=Fixture();f.o._native_hwnd=f.o.hWindow=100
        self.assertEqual(f.o.wndProc(100,f.c.WM_DESTROY,0,0),0)
        f.g.PostQuitMessage.assert_called_once_with(0)
        self.assertTrue(f.o._closed);self.assertIsNone(f.o._native_hwnd)
    def test_close_during_create_skips_message_pump(self):
        f=Fixture()
        def create(*a):f.o.overlay_quit();return 100
        f.g.CreateWindowEx.side_effect=create
        f.o.overlay_win32_run()
        f.g.PumpMessages.assert_not_called();f.g.PostMessage.assert_not_called()
        f.g.SetLayeredWindowAttributes.assert_not_called()
        f.assert_closed(self)
    def test_close_after_publication_before_pump(self):
        f=Fixture()
        f.g.SetLayeredWindowAttributes.side_effect=lambda *a:f.o.overlay_quit()
        f.o.overlay_win32_run()
        f.g.PostMessage.assert_called_once_with(100,f.c.WM_CLOSE,0,0)
        f.g.PumpMessages.assert_called_once()
        f.assert_closed(self)
    def test_cosmetic_handle_lost_still_closes_native_window(self):
        f=Fixture()
        def paint():
            f.o.hWindow=None
            f.o.overlay_quit()
        f.o.overlay_paint.side_effect=paint
        f.o.overlay_win32_run()
        f.g.PostMessage.assert_called_once_with(100,f.c.WM_CLOSE,0,0)
        f.assert_closed(self)
    def test_setup_failure_still_destroys_owned_window(self):
        f=Fixture()
        f.g.SetLayeredWindowAttributes.side_effect=RuntimeError('synthetic setup failure')
        with self.assertRaises(RuntimeError):f.o.overlay_win32_run()
        f.g.PumpMessages.assert_not_called();f.assert_closed(self)
    def test_pump_return_without_destroy_closes_owner(self):
        f=Fixture()
        f.o.overlay_win32_run()
        f.assert_closed(self)
    def test_unknown_post_error_not_suppressed(self):
        f=Fixture();f.o._native_hwnd=100
        f.g.PostMessage.side_effect=WinError(5)
        with self.assertRaises(WinError):f.o.overlay_quit()
    def test_already_destroyed_post_error_ignored(self):
        f=Fixture();f.o._native_hwnd=100
        f.g.PostMessage.side_effect=WinError(1400)
        f.o.overlay_quit()
        self.assertTrue(f.o._closed)

if __name__=='__main__':unittest.main()
