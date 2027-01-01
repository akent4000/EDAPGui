from __future__ import annotations

import json
from os import environ, listdir
import os
from os.path import getmtime, isfile, join
from time import sleep
from typing import Any, final
from xml.etree.ElementTree import parse

import win32gui
import xmltodict

from Screen import set_focus_elite_window
from directinput import *
from EDlogger import logger

"""
Description:  Pulls the keybindings for specific controls from the ED Key Bindings file, this class also
  has method for sending a key to the display that has focus (so must have ED with focus)

Constraints:  This file will use the latest modified *.binds file
"""



# Map physical keys from the Russian JCUKEN keyboard to standard DirectInput codes.
_RU_KEY_ALIASES = {'Key_\u0439': 'Key_Q', 'Key_\u0446': 'Key_W', 'Key_\u0443': 'Key_E', 'Key_\u043a': 'Key_R', 'Key_\u0435': 'Key_T', 'Key_\u043d': 'Key_Y', 'Key_\u0433': 'Key_U', 'Key_\u0448': 'Key_I', 'Key_\u0449': 'Key_O', 'Key_\u0437': 'Key_P', 'Key_\u0445': 'Key_LeftBracket', 'Key_\u044a': 'Key_RightBracket', 'Key_\u0444': 'Key_A', 'Key_\u044b': 'Key_S', 'Key_\u0432': 'Key_D', 'Key_\u0430': 'Key_F', 'Key_\u043f': 'Key_G', 'Key_\u0440': 'Key_H', 'Key_\u043e': 'Key_J', 'Key_\u043b': 'Key_K', 'Key_\u0434': 'Key_L', 'Key_\u0436': 'Key_SemiColon', 'Key_\u044d': 'Key_Apostrophe', 'Key_\u044f': 'Key_Z', 'Key_\u0447': 'Key_X', 'Key_\u0441': 'Key_C', 'Key_\u043c': 'Key_V', 'Key_\u0438': 'Key_B', 'Key_\u0442': 'Key_N', 'Key_\u044c': 'Key_M', 'Key_\u0431': 'Key_Comma', 'Key_\u044e': 'Key_Period', 'Key_\u0451': 'Key_Grave', 'Key_\u0419': 'Key_Q', 'Key_\u0426': 'Key_W', 'Key_\u0423': 'Key_E', 'Key_\u041a': 'Key_R', 'Key_\u0415': 'Key_T', 'Key_\u041d': 'Key_Y', 'Key_\u0413': 'Key_U', 'Key_\u0428': 'Key_I', 'Key_\u0429': 'Key_O', 'Key_\u0417': 'Key_P', 'Key_\u0425': 'Key_LeftBracket', 'Key_\u042a': 'Key_RightBracket', 'Key_\u0424': 'Key_A', 'Key_\u042b': 'Key_S', 'Key_\u0412': 'Key_D', 'Key_\u0410': 'Key_F', 'Key_\u041f': 'Key_G', 'Key_\u0420': 'Key_H', 'Key_\u041e': 'Key_J', 'Key_\u041b': 'Key_K', 'Key_\u0414': 'Key_L', 'Key_\u0416': 'Key_SemiColon', 'Key_\u042d': 'Key_Apostrophe', 'Key_\u042f': 'Key_Z', 'Key_\u0427': 'Key_X', 'Key_\u0421': 'Key_C', 'Key_\u041c': 'Key_V', 'Key_\u0418': 'Key_B', 'Key_\u0422': 'Key_N', 'Key_\u042c': 'Key_M', 'Key_\u0411': 'Key_Comma', 'Key_\u042e': 'Key_Period', 'Key_\u0401': 'Key_Grave'}

def _binding_scan_code(key, layout):
    if layout.casefold().startswith("ru"):
        key = _RU_KEY_ALIASES.get(key, key)
    return SCANCODE[key]

@final
class EDKeys:

    def __init__(self, cb):
        self.ap_ckb = cb
        self.key_mod_delay = 0.01  # Delay for key modifiers to ensure modifier is detected before/after the key
        self.key_def_hold_time = 0.2  # Default hold time for a key press
        self.key_repeat_delay = 0.1  # Delay between key press repeats
        self.activate_window = False

        self.keys_to_obtain = [
            'YawLeftButton',
            'YawRightButton',
            'RollLeftButton',
            'RollRightButton',
            'PitchUpButton',
            'PitchDownButton',
            'SetSpeedZero',
            'SetSpeed50',
            'SetSpeed75',
            'SetSpeed100',
            'HyperSuperCombination',
            'SelectTarget',
            'DeployHeatSink',
            'UIFocus',
            'UI_Up',
            'UI_Down',
            'UI_Left',
            'UI_Right',
            'UI_Select',
            'UI_Back',
            'CycleNextPanel',
            'HeadLookReset',
            'PrimaryFire',
            'SecondaryFire',
            'ExplorationFSSEnter',
            'ExplorationFSSQuit',
            'MouseReset',
            'DeployHardpointToggle',
            'IncreaseEnginesPower',
            'IncreaseWeaponsPower',
            'IncreaseSystemsPower',
            'ResetPowerDistribution',
            'GalaxyMapOpen',
            'CamZoomIn',  # Gal map zoom in
            'SystemMapOpen',
            'UseBoostJuice',
            'Supercruise',
            'UpThrustButton',
            'LandingGearToggle',
            'TargetNextRouteSystem',  # Target next system in route
            'CamTranslateForward',
            'CamTranslateRight',
            'OrderAggressiveBehaviour',
        ]
        self.keys = self.get_bindings()
        self.bindings = self.get_bindings_dict()

        self.missing_keys = []
        # We want to log the keyboard name instead of just the key number so we build a reverse dictionary
        # so we can look up the name also
        self.reversed_dict = {value: key for key, value in SCANCODE.items()}

        # dump config to log
        for key in self.keys_to_obtain:
            try:
                # lookup the keyname in the SCANCODE reverse dictionary and output that key name
                keyname = self.reversed_dict.get(self.keys[key]['key'], "Key not found")
                keymod = " "
                # if key modifier, then look up that modifier name also
                if len(self.keys[key]['mods']) != 0:
                    keymod = self.reversed_dict.get(self.keys[key]['mods'][0], " ")

                logger.info('\tget_bindings_<{}>={} Key: <{}> Mod: <{}>'.format(key, self.keys[key], keyname, keymod))
                if key not in self.keys:
                    self.ap_ckb('log',
                                f"WARNING: \tget_bindings_<{key}>= does not have a valid keyboard keybind {keyname}.")
                    logger.warning(
                        "\tget_bindings_<{}>= does not have a valid keyboard keybind {}".format(key, keyname).upper())
                    self.missing_keys.append(key)
            except Exception as e:
                self.ap_ckb('log', f"WARNING: \tget_bindings_<{key}>= does not have a valid keyboard keybind.")
                logger.warning("\tget_bindings_<{}>= does not have a valid keyboard keybind.".format(key).upper())
                self.missing_keys.append(key)

        # Check if the hotkeys are used in ED
        binding_name = self.check_hotkey_in_bindings('Key_End')
        if binding_name != "":
            warn_text = (f"Hotkey 'Key_End' is used in the ED keybindings for '{binding_name}'. Recommend changing in"
                         f" ED to another key to avoid EDAP accidentally being triggered.")
            self.ap_ckb('log', f"WARNING: {warn_text}")
            logger.warning(f"{warn_text}")

        binding_name = self.check_hotkey_in_bindings('Key_Insert')
        if binding_name != "":
            warn_text = (f"Hotkey 'Key_Insert' is used in the ED keybindings for '{binding_name}'. Recommend changing in"
                         f" ED to another key to avoid EDAP accidentally being triggered.")
            self.ap_ckb('log', f"WARNING: {warn_text}")
            logger.warning(f"{warn_text}")

        binding_name = self.check_hotkey_in_bindings('Key_PageUp')
        if binding_name != "":
            warn_text = (f"Hotkey 'Key_PageUp' is used in the ED keybindings for '{binding_name}'. Recommend changing in"
                         f" ED to another key to avoid EDAP accidentally being triggered.")
            self.ap_ckb('log', f"WARNING: {warn_text}")
            logger.warning(f"{warn_text}")

        binding_name = self.check_hotkey_in_bindings('Key_Home')
        if binding_name != "":
            warn_text = (f"Hotkey 'Key_Home' is used in the ED keybindings for '{binding_name}'. Recommend changing in"
                         f" ED to another key to avoid EDAP accidentally being triggered.")
            self.ap_ckb('log', f"WARNING: {warn_text}")
            logger.warning(f"{warn_text}")

    def get_bindings(self) -> dict[str, Any]:
        """Returns a dict struct with the direct input equivalent of the necessary elite keybindings"""
        direct_input_keys = {}
        latest_bindings = self.get_latest_keybinds()
        if not latest_bindings:
            return {}
        bindings_tree = parse(latest_bindings)
        bindings_root = bindings_tree.getroot()
        keyboard_layout = bindings_root.findtext("KeyboardLayout", default="")

        for item in bindings_root:
            if item.tag in self.keys_to_obtain:
                key = None
                mods = []
                hold = None
                # Check primary
                if item[0].attrib['Device'].strip() == "Keyboard":
                    key = item[0].attrib['Key']
                    for modifier in item[0]:
                        if modifier.tag == "Modifier":
                            mods.append(modifier.attrib['Key'])
                        elif modifier.tag == "Hold":
                            hold = True
                # Check secondary (and prefer secondary)
                if item[1].attrib['Device'].strip() == "Keyboard":
                    key = item[1].attrib['Key']
                    mods = []
                    hold = None
                    for modifier in item[1]:
                        if modifier.tag == "Modifier":
                            mods.append(modifier.attrib['Key'])
                        elif modifier.tag == "Hold":
                            hold = True
                # Prepare final binding
                binding: None | dict[str, Any] = None
                try:
                    if key is not None:
                        binding = {}
                        binding['key'] = _binding_scan_code(key, keyboard_layout)
                        binding['mods'] = []
                        for mod in mods:
                            binding['mods'].append(_binding_scan_code(mod, keyboard_layout))
                        if hold is not None:
                            binding['hold'] = True
                except KeyError:
                    print("Unrecognised key '" + (
                        json.dumps(binding) if binding else '?') + "' for bind '" + item.tag + "'")
                if binding is not None:
                    direct_input_keys[item.tag] = binding

        if len(list(direct_input_keys.keys())) < 1:
            return {}
        else:
            return direct_input_keys

    def get_bindings_dict(self) -> dict[str, Any]:
        """Returns a dict of all the elite keybindings.
        @return: A dictionary of the keybinds file.
        Example:
        {
        'Root': {
            'YawLeftButton': {
                'Primary': {
                    '@Device': 'Keyboard',
                    '@Key': 'Key_A'
                },
                'Secondary': {
                    '@Device': '{NoDevice}',
                    '@Key': ''
                }
            }
        }
        }
        """
        latest_bindings = self.get_latest_keybinds()
        if not latest_bindings:
            return {}

        try:
            with open(latest_bindings, 'r', encoding='utf-8-sig') as file:
                my_xml = file.read()
                my_dict = xmltodict.parse(my_xml)
                return my_dict

        except OSError as e:
            logger.error(f"OS Error reading Elite Dangerous bindings file: {latest_bindings}.")
            raise Exception(f"OS Error reading Elite Dangerous bindings file: {latest_bindings}.")

    def check_hotkey_in_bindings(self, key_name: str) -> str:
        """ Check for the action keys. """
        ret = []
        for key, value in self.bindings.get('Root', {}).items():
            if type(value) is dict:
                primary = value.get('Primary', None)
                if primary is not None:
                    if primary['@Key'] == key_name:
                        ret.append(f"{key} (Primary)")
                secondary = value.get('Secondary', None)
                if secondary is not None:
                    if secondary['@Key'] == key_name:
                        ret.append(f"{key} (Secondary)")
        return " and ".join(ret)

    # Note:  this routine will grab the *.binds file which is the latest modified
    def get_latest_keybinds(self):
        path_bindings = environ['LOCALAPPDATA'] + "\Frontier Developments\Elite Dangerous\Options\Bindings"
        try:
            list_of_bindings = [join(path_bindings, f) for f in listdir(path_bindings) if
                                isfile(join(path_bindings, f)) and f.endswith('.binds')]
        except FileNotFoundError as e:
            return None

        if not list_of_bindings:
            return None
        latest_bindings = max(list_of_bindings, key=getmtime)
        logger.info(f'Latest keybindings file:{latest_bindings}')
        return latest_bindings

    def _emit_key_event(self, action: str, binding: str, key_name: str, hold=None, repeat: int = 1) -> None:
        cb = getattr(self, "on_key_event", None)
        if cb is not None:
            try:
                cb(action, binding, key_name, hold, repeat)
            except Exception:
                pass

    def send_key(self, type, key):
        # Focus Elite window if configured
        if self.activate_window:
            set_focus_elite_window()
            sleep(0.05)

        key_name = self.reversed_dict.get(key, str(key))
        if type == 'Up':
            ReleaseKey(key)
            self._emit_key_event("up", f"Scan({key})", key_name, None, 1)
        else:
            self._emit_key_event("down", f"Scan({key})", key_name, None, 1)
            PressKey(key)

    def send(self, key_binding, hold=None, repeat=1, repeat_delay=None, state=None):
        """ Send a key based on the defined keybind
        @param key_binding: The key bind name (i.e. UseBoostJuice).
        @param hold: The time to hold the key down in seconds.
        @param repeat: Number of times to repeat the key.
        @param repeat_delay: Time delay in seconds between repeats. If None, uses the default repeat delay.
        @param state: Key state:
            None - press and release (default).
            1 - press (but don't release).
            0 - release (a previous press state).
        """
        key = self.keys.get(key_binding)
        if key is None:
            logger.warning('SEND=NONE !!!!!!!!')
            self.ap_ckb('log', f"WARNING: Unable to retrieve keybinding for {key_binding}.")
            raise Exception(
                f"Unable to retrieve keybinding for {key_binding}. Advise user to check game settings for keyboard bindings.")

        key_name = self.reversed_dict.get(key['key'], "Key not found")
        logger.debug('\tsend=' + key_binding + ',key:' + str(key) + ',key_name:' + key_name + ',hold:' + str(
            hold) + ',repeat:' + str(
            repeat) + ',repeat_delay:' + str(repeat_delay) + ',state:' + str(state))

        for i in range(repeat):
            # Focus Elite window if configured.
            if self.activate_window:
                set_focus_elite_window()
                sleep(0.05)

            if state is None or state == 1:
                if i == 0:
                    self._emit_key_event("down" if state == 1 else "tap_down", key_binding, key_name, hold, repeat)
                for mod in key['mods']:
                    PressKey(mod)
                    sleep(self.key_mod_delay)

                PressKey(key['key'])

            if state is None:
                if hold:
                    if hold > 0.0:
                        sleep(hold)
                else:
                    if self.key_def_hold_time > 0.0:
                        sleep(self.key_def_hold_time)

            if 'hold' in key:
                sleep(0.1)

            if state is None or state == 0:
                ReleaseKey(key['key'])

                for mod in key['mods']:
                    sleep(self.key_mod_delay)
                    ReleaseKey(mod)
                if state == 0 or i + 1 == repeat:
                    self._emit_key_event("up" if state == 0 else "tap_up", key_binding, key_name, hold, repeat)

            if repeat_delay:
                sleep(repeat_delay)
            else:
                sleep(self.key_repeat_delay)

    def release_all_keys(self):
        """Release all modifier keys and any currently tracked key presses to prevent stuck keys.
        Called on stop/interrupt to ensure no keys remain held down."""
        modifier_scancodes = [
            SCANCODE.get("Key_LeftShift"),
            SCANCODE.get("Key_RightShift"),
            SCANCODE.get("Key_LeftControl"),
            SCANCODE.get("Key_RightControl"),
            SCANCODE.get("Key_LeftAlt"),
            SCANCODE.get("Key_RightAlt"),
        ]
        for sc in modifier_scancodes:
            if sc is not None:
                ReleaseKey(sc)

        for binding in self.keys.values():
            ReleaseKey(binding['key'])
            for mod in binding['mods']:
                ReleaseKey(mod)
        self._emit_key_event("release_all", "", "", None, 1)

    def get_collisions(self, key_name: str) -> list[str]:
        """ Get key name collisions (keys used for more than one binding).
        @param key_name: The key name (i.e. UI_Up, UI_Down).
        """
        key = self.keys.get(key_name)
        collisions = []
        for k, v in self.keys.items():
            if key == v:
                collisions.append(k)
        return collisions
