"""Read-only patch generator. Writes only the staged unified diff."""
from pathlib import Path
import ast,difflib,os
ROOT=Path(os.environ.get('EDAP_SOURCE_ROOT',Path.cwd())).resolve()
OUT=Path(__file__).parent
files={
'directinput.py':{'PressKey':'press','ReleaseKey':'release'},
'MousePt.py':{'do_click':'mouse'},
'Screen.py':{'set_focus_elite_window':'edge'},
'EDKeys.py':{'send_key':'send_key','send':'send','release_all_keys':'release_all'},
'EDWayPoint.py':{'execute_trade':'require'},
'EDStationServicesInShip.py':{'buy_commodity':'require','sell_commodity':'require','sell_to_colonisation_ship':'require'},
'EDInternalStatusPanel.py':{'transfer_to_fleetcarrier':'require','transfer_from_fleetcarrier':'require'},
'ED_AP.py':{
    **{x:'enable' for x in ('set_fsd_assist','set_sc_assist','set_waypoint_assist','set_robigo_assist','set_afk_combat_assist','set_dss_assist','set_single_waypoint_assist')},
    **{x:'require' for x in ('set_throttle_0','set_throttle_50','set_throttle_75','set_throttle_100')}},
'EDAPGui.py':{
    'cli_start':'cli','cli_stop':'stop','stop_all_assists':'stop','check_cb':'checkbox',
    **{x:'require' for x in ('start_fsd','start_sc','start_waypoint','start_robigo','start_dss','start_single_waypoint_assist','tuning_align_target')}},
'station_menu_cli.py':{'main':'execute_station'},
'departure_live_once.py':{'main':'execute_departure'},
}
def transform(name,src):
    funcs=files[name]
    tree=ast.parse(src)
    lines=src.splitlines(keepends=True)
    nodes=[n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name in funcs]
    assert set(n.name for n in nodes)==set(funcs) and len(nodes)==len(funcs),(name,nodes)
    for n in sorted(nodes,key=lambda x:x.lineno,reverse=True):
        kind=funcs[n.name];body=n.body
        if ast.get_docstring(n) is not None:body=body[1:]
        first=body[0].lineno-1
        indent=' '*(n.col_offset+4)
        if kind=='edge':
            old=lines[first:n.end_lineno]
            lines[first:n.end_lineno]=[indent+'from dedicated_route_fence import legacy_edge\n',indent+'with legacy_edge():\n']+['    '+x if x.strip() else x for x in old]
        elif kind in ('press','release'):
            helper='legacy_'+kind
            last=lines[n.end_lineno-1]
            assert 'ctypes.windll.user32.SendInput(' in last
            lines[n.end_lineno-1]=indent+f'return {helper}(hexKeyCode, lambda: '+last.strip()+')\n'
            lines[first:first]=[indent+f'from dedicated_route_fence import {helper}\n']
        elif kind=='mouse':
            old=lines[first:n.end_lineno]
            assert any('self.ms.press(Button.left)' in x for x in old)
            lines[first:n.end_lineno]=[
                indent+'from dedicated_route_fence import legacy_edge\n',
                indent+'with legacy_edge():\n',
                indent+'    self.ms.position=(x, y)\n',
                indent+'    try:\n',
                indent+'        self.ms.press(Button.left)\n',
                indent+'        sleep(delay)\n',
                indent+'    finally:\n',
                indent+'        self.ms.release(Button.left)\n']
        elif kind=='send_key':
            idx=next(i for i in range(first,n.end_lineno) if lines[i].strip()=='if self.activate_window:')
            lines[idx]=indent+"if self.activate_window and type != 'Up':\n"
            lines[first:first]=[indent+'from dedicated_route_fence import require_legacy\n',
                                indent+"if type != 'Up': require_legacy()\n"]
        elif kind=='send':
            idx=next(i for i in range(first,n.end_lineno) if lines[i].strip()=='for i in range(repeat):')
            replacement="""for i in range(repeat):
    # A release-only path must never depend on focus or the mode file.
    if self.activate_window and state != 0:
        set_focus_elite_window()
        sleep(0.05)
    attempted=[]
    complete=False
    def release_binding(code):
        # Even if the optional legacy modifier delay is interrupted, key-up
        # is still attempted. The tracker suppresses unowned denied-mode ups.
        if complete and code != key['key']:
            try: sleep(self.key_mod_delay)
            finally: ReleaseKey(code)
        else:
            ReleaseKey(code)
    try:
        if state is None or state == 1:
            for mod in key['mods']:
                attempted.append(mod)
                PressKey(mod)
                sleep(self.key_mod_delay)
            attempted.append(key['key'])
            PressKey(key['key'])
        if state is None:
            if hold:
                if hold > 0.0: sleep(hold)
            elif self.key_def_hold_time > 0.0:
                sleep(self.key_def_hold_time)
        if 'hold' in key: sleep(0.1)
        complete=True
    finally:
        if state == 0:
            release_all_attempts([key['key'], *key['mods']], release_binding)
        elif state is None or not complete:
            codes=[c for c in [key['key'], *key['mods']] if c in attempted]
            release_all_attempts(codes, release_binding)
    if repeat_delay:
        sleep(repeat_delay)
    else:
        sleep(self.key_repeat_delay)
"""
            lines[idx:n.end_lineno]=[indent+x+'\n' for x in replacement.splitlines()]
            lines[first:first]=[indent+'from dedicated_route_fence import require_legacy,release_all_attempts\n',
                                indent+'if state != 0: require_legacy()\n']
        elif kind=='release_all':
            old=lines[first:n.end_lineno]
            idx=next(i for i,x in enumerate(old) if x.strip()=='for sc in modifier_scancodes:')
            lines[first:n.end_lineno]=old[:idx]+[
                indent+'from dedicated_route_fence import release_all_attempts\n',
                indent+'codes=[sc for sc in modifier_scancodes if sc is not None]\n',
                indent+'for binding in self.keys.values():\n',
                indent+"    codes.extend([binding['key'], *binding['mods']])\n",
                indent+'release_all_attempts(codes, ReleaseKey)\n']
        elif kind=='require':
            lines[first:first]=[indent+'from dedicated_route_fence import require_legacy\n',indent+'require_legacy()\n']
        elif kind=='enable':
            lines[first:first]=[indent+'from dedicated_route_fence import require_legacy,manual_takeover\n',
                                indent+'if enable: require_legacy()\n',indent+'else: manual_takeover()\n']
        elif kind=='cli':
            lines[first:first]=[indent+'from dedicated_route_fence import legacy_allowed\n',indent+"if not legacy_allowed():return {'accepted':False,'reason':'dedicated_or_unknown_mode'}\n"]
        elif kind=='stop':
            lines[first:first]=[indent+'from dedicated_route_fence import manual_takeover\n',indent+'manual_takeover()\n']
        elif kind=='checkbox':
            fields=('FSD Route Assist','Supercruise Assist','Waypoint Assist','Robigo Assist','AFK Combat Assist','DSS Assist','Single Waypoint Assist')
            lines[first:first]=[indent+'from dedicated_route_fence import legacy_allowed\n',
                indent+f'if field in {fields!r} and self.checkboxvar[field].get()==1 and not legacy_allowed():\n',
                indent+'    self.checkboxvar[field].set(0)\n',indent+"    self.log_msg('Dedicated/unknown mode: legacy assist denied')\n",indent+'    return\n']
        else:
            needle=";a=p.parse_args(argv)" if kind=='execute_station' else "args=a.parse_args();"
            idx=next(i for i in range(first,n.end_lineno) if needle in lines[i])
            arg='a' if kind=='execute_station' else 'args'
            lines[idx+1:idx+1]=[indent+'from dedicated_route_fence import require_legacy\n',indent+f'if {arg}.execute: require_legacy()\n']
    result=''.join(lines)
    ast.parse(result)
    return result

def main():
    diff=[]
    for name in files:
        src=(ROOT/name).read_text(encoding='utf-8-sig')
        new=transform(name,src)
        diff.extend(difflib.unified_diff(src.splitlines(keepends=True),new.splitlines(keepends=True),'a/'+name,'b/'+name))
    (OUT/'legacy_denial.patch').write_text(''.join(diff),encoding='utf-8',newline='\n')
if __name__=='__main__':main()
