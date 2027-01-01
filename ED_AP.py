from __future__ import annotations

import math
import traceback
from math import atan, degrees, tan, radians
import random
from string import Formatter
from tkinter import messagebox
from typing import TypedDict

import cv2

from EDAPColonizeEditor import read_json_file, write_json_file
from EDFSS import EDFSS
from EDPlayerSettings import EDPlayerSettings
from MachineLearning import MachLearn, ModelType, RapidMachLearn
from alignment_lab import AlignmentLab, Marker
from alignment_lab_candidate import AlignmentLab as DualAlignmentLab
from alignment_key_adapter import apply_pulses
from alignment_hold_adapter import KeyLeases, LeaseWatchdog
from smooth_alignment_candidate import SmoothAlignmentLab
from contextlib import nullcontext
from simple_localization import LocalizationManager

from EDAP_EDMesg_Server import EDMesgServer
from EDGalaxyMap import EDGalaxyMap
from EDGraphicsSettings import EDGraphicsSettings
from EDShipControl import EDShipControl, CompassTargetOffset
from EDStationServicesInShip import EDStationServicesInShip
from EDSystemMap import EDSystemMap
from EDlogger import logging
import Image_Templates
import Screen
import Screen_Regions
from EDWayPoint import *
from EDJournal import *
from EDKeys import *
from EDafk_combat import AFK_Combat
from EDInternalStatusPanel import EDInternalStatusPanel
from NavRouteParser import NavRouteParser
from OCR import OCR
from EDNavigationPanel import EDNavigationPanel
from Overlay import *
from StatusParser import StatusParser
from Voice import *
from Robigo import *
from TCE_Integration import TceIntegration

"""
File:EDAP.py    EDAutopilot

Description:

Note:
Ideas taken from: https://github.com/skai2/EDAutopilot

Author: sumzer0@yahoo.com
"""


# Exception class used to unroll the call tree to to stop execution
class EDAP_Interrupt(Exception):
    pass


class ScTargetAlignReturn(Enum):
    Lost = 1
    Found = 2
    Disengage = 3


class FSDAssistReturn(Enum):
    Failed = 0  # Failed to reach system
    Partial = 1  # Reached final system, but there is a local destination
    Complete = 2  # Reached final system and there is no local destination


class TargetOffset(TypedDict):
    """
    Dictionary containing target information.
    """
    roll: float
    pit: float
    yaw: float
    occ: bool


class CompassOffset(TypedDict):
    """
    Dictionary containing navigation (compass) information.
    """
    x: float
    y: float
    z: float
    roll: float
    pit: float
    yaw: float


class EDAutopilot:

    def __init__(self, cb, do_thread=True):
        self.config = {}
        self.ship_configs = {
            "Ship_Configs": {},  # Dictionary of ship types with additional settings
        }
        self._sc_sco_active_loop_thread = None
        self._sc_sco_active_loop_enable = False
        self.sc_sco_is_active = 0
        self._sc_sco_active_on_ls = 0
        self._single_waypoint_station = None
        self._single_waypoint_system = None
        self._prev_star_system = None
        self.honk_thread = None
        self.speed_demand = None  # 'Speed0', 'Speed50', 'Speed75', 'Speed100', 'SCSpeed0', 'SCSpeed50', 'SCSpeed75' or 'SCSpeed100'
        self._tce_integration = None
        self._ocr = None
        self._fss_screen = None
        self._mach_learn = None
        self._sc_disengage_active = False  # Is SC Disengage active
        self.ship_tst_roll_enabled = False
        self.ship_tst_pitch_enabled = False
        self.ship_tst_yaw_enabled = False

        # Load AP.json config
        self.load_config()

        # Load selected language
        self.locale = LocalizationManager('locales', self.config['Language'])

        # config the voice interface
        self.vce = Voice()
        self.vce.v_enabled = self.config['VoiceEnable']
        self.vce.set_voice_id(self.config['VoiceID'])
        self.vce.say("Welcome to Autopilot")

        # set log level based on config input, defaulting to warning
        logger.setLevel(logging.WARNING)
        if self.config['LogINFO']:
            logger.setLevel(logging.INFO)
        if self.config['LogDEBUG']:
            logger.setLevel(logging.DEBUG)

        # initialize all to false
        self.fsd_assist_enabled = False
        self.sc_assist_enabled = False
        self.afk_combat_assist_enabled = False
        self.waypoint_assist_enabled = False
        self.robigo_assist_enabled = False
        self.dss_assist_enabled = False
        self.single_waypoint_enabled = False

        # Create instance of each of the needed Classes
        self.scr = Screen.Screen(cb)
        self.scr.scaleX = self.config['ScreenScale']
        self.scr.scaleY = self.config['ScreenScale']

        self.gfx_settings = EDGraphicsSettings()
        # Aspect ratio greater than 1920/1080 (1.7777) seems to be the magic cutoff. At > 1920/1080 (1.7777), the FOV
        # appears to be the top of the screen. Looks like FDev made the FOV for 1920x1080 resolution height.
        if self.scr.aspect_ratio >= 1.7777:
            self.ver_fov = round(float(self.gfx_settings.fov), 4)
            logger.debug(f'Vertical FOV: {self.ver_fov} deg (-{self.ver_fov / 2} to {self.ver_fov / 2} deg).')
            self.hor_fov = round(self.ver_fov * self.scr.aspect_ratio, 4)
            logger.debug(f'Horizontal FOV: {self.hor_fov} deg (-{self.hor_fov / 2} to {self.hor_fov / 2} deg).')
        else:
            self.ver_fov = round(float(self.gfx_settings.fov) * (1.7777 / self.scr.aspect_ratio), 4)
            logger.debug(f'Vertical FOV: {self.ver_fov} deg (-{self.ver_fov / 2} to {self.ver_fov / 2}).')
            self.hor_fov = round(self.ver_fov * self.scr.aspect_ratio, 4)
            logger.debug(f'Horizontal FOV: {self.hor_fov} deg (-{self.hor_fov / 2} to {self.hor_fov / 2}).')

        self.player_settings = EDPlayerSettings(cb)

        self.templ = Image_Templates.Image_Templates(self.scr.scaleX, self.scr.scaleY)
        self.scrReg = Screen_Regions.Screen_Regions(self.scr, self.templ)
        self.jn = EDJournal(cb)
        self.keys = EDKeys(cb)
        self.afk_combat = AFK_Combat(self, self.keys, self.jn, self.vce)
        self.waypoint = EDWayPoint(self, cb, self.jn.ship_state()['odyssey'])
        self.robigo = Robigo(self)
        self.status = StatusParser()
        self.nav_route = NavRouteParser()
        self.ship_control = EDShipControl(self, self.scr, self.keys, cb)
        self.internal_panel = EDInternalStatusPanel(self, self.scr, self.keys, cb)
        self.galaxy_map = EDGalaxyMap(self, self.scr, self.keys, cb, self.jn.ship_state()['odyssey'])
        self.system_map = EDSystemMap(self, self.scr, self.keys, cb, self.jn.ship_state()['odyssey'])
        self.stn_svcs_in_ship = EDStationServicesInShip(self, self.scr, self.keys, cb)
        self.nav_panel = EDNavigationPanel(self, self.scr, self.keys, cb)

        self.mesg_server = EDMesgServer(self, cb)
        self.mesg_server.actions_port = self.config['EDMesgActionsPort']
        self.mesg_server.events_port = self.config['EDMesgEventsPort']
        if self.config['EnableEDMesg']:
            self.mesg_server.start_server()

        # Set defaults for data read from ships config
        self.yawrate = 8.0
        self.rollrate = 80.0
        self.pitchrate = 33.0
        self.sunpitchuptime = 0.0

        self.ap_ckb = cb

        self.load_ship_configs()

        self.jump_cnt = 0
        self._eta = 0
        self._str_eta = ''
        self.total_dist_jumped = 0
        self.total_jumps = 0
        self.refuel_cnt = 0
        self.current_ship_type = None
        self.current_ship_cfg = None
        self.gui_loaded = False
        # self._nav_cor_x = 0.0  # Nav Point correction to pitch
        # self._nav_cor_y = 0.0  # Nav Point correction to yaw
        self.target_align_outer_lim = 1.0  # In deg. Anything outside of this range will cause alignment.
        self.target_align_inner_lim = 0.5  # In deg. Will stop alignment when in this range.
        self.debug_show_compass_overlay = False
        self.debug_show_target_overlay = False

        # Overlay vars
        self.ap_state = "Idle"
        self.fss_detected = "nothing found"

        # Initialize the Overlay class
        self.overlay = Overlay("", elite=1)
        self.overlay.overlay_setfont(self.config['OverlayTextFont'], self.config['OverlayTextFontSize'])
        self.overlay.overlay_set_pos(self.config['OverlayTextXOffset'], self.config['OverlayTextYOffset'])
        # must be called after we initialized the objects above
        self.update_overlay()

        self.debug_overlay = False
        self.debug_ocr = False
        self.debug_images = False
        self.auto_tune_rpy = False
        self.debug_image_folder = './debug-output/images'
        if not os.path.exists(self.debug_image_folder):
            os.makedirs(self.debug_image_folder)

        # debug window
        self.cv_view = False
        self.cv_view_x = 10
        self.cv_view_y = 10

        # Load waypoints
        # TODO - Enable this at some point to auto load the previous waypoints on startup
        # self.ap_ckb('load_waypoints', self.config['WaypointFilepath'])

        # start the engine thread
        self.terminate = False  # terminate used by the thread to exit its loop
        if do_thread:
            self.ap_thread = kthread.KThread(target=self.engine_loop, name="EDAutopilot")
            self.ap_thread.start()

        # Start thread to delete old log files.
        del_log_files_thread = threading.Thread(target=delete_old_log_files, daemon=True)
        del_log_files_thread.start()

        # Process config[] settings to update classes as necessary
        self.process_config_settings()

    @property
    def tce_integration(self) -> TceIntegration:
        """ Load TCE Integration class when needed. """
        if not self._tce_integration:
            self._tce_integration = TceIntegration(self, self.ap_ckb)
        return self._tce_integration

    @property
    def mach_learn(self) -> MachLearn:
        """ Load Machine Learning class when needed. """
        if not self._mach_learn:
            self._mach_learn = MachLearn(self, self.ap_ckb)
        return self._mach_learn

    @property
    def ocr(self) -> OCR:
        """ Load OCR class when needed. """
        if not self._ocr:
            self._ocr = OCR(self, self.scr)
        return self._ocr

    @property
    def fss_screen(self) -> EDFSS:
        """ Load FSS class when needed. """
        if not self._fss_screen:
            self._fss_screen = EDFSS(self, self.ap_ckb)
        return self._fss_screen

    def update_config(self):
        # Get values from classes
        if self.keys:
            self.config['ActivateEliteEachKey'] = self.keys.activate_window
            self.config['Key_ModDelay'] = self.keys.key_mod_delay
            self.config['Key_DefHoldTime'] = self.keys.key_def_hold_time
            self.config['Key_RepeatDelay'] = self.keys.key_repeat_delay

        if self.waypoint:
            self.config['WaypointFilepath'] = self.waypoint.filename

        # Delete old settings
        self.config.pop('target_align_inertia_pitch_factor', None)
        self.config.pop('target_align_inertia_yaw_factor', None)

        write_json_file(self.config, filepath='./configs/AP.json')

    def load_config(self):
        """ Load AP.Json Config File. """
        # NOTE!!! When adding a new config value below, add the same after read_config() to set
        # a default value or an error will occur reading the new value!
        self.config = {
            "DSSButton": "Primary",  # if anything other than "Primary", it will use the Secondary Fire button for DSS
            "JumpTries": 3,  #
            "NavAlignTries": 3,  #
            "RefuelThreshold": 65,  # if fuel level get below this level, it will attempt refuel
            "FuelThreasholdAbortAP": 10,  # level at which AP will terminate, because we are not scooping well
            "WaitForAutoDockTimer": 240,  # After docking granted, wait this amount of time for us to get docked with autodocking
            "SunBrightThreshold": 125,  # The low level for brightness detection, range 0-255, want to mask out darker items
            "FuelScoopTimeOut": 35,  # number of second to wait for full tank, might mean we are not scooping well or got a small scooper
            "DockingRetries": 30,  # number of time to attempt docking
            "HotKey_StartFSD": "home",  # if going to use other keys, need to look at the python keyboard package
            "HotKey_StartSC": "ins",  # to determine other keynames, make sure these keys are not used in ED bindings
            "HotKey_StartRobigo": "pgup",  #
            "HotKey_StopAllAssists": "end",
            "Robigo_Single_Loop": False,  # True means only 1 loop will executed and then terminate the Robigo, will not perform mission processing
            "EnableRandomness": False,  # add some additional random sleep times to avoid AP detection (0-3sec at specific locations)
            "ActivateEliteEachKey": False,  # Activate Elite window before each key or group of keys
            "OverlayTextEnable": False,  # Experimental at this stage
            "OverlayTextYOffset": 400,  # offset down the screen to start place overlay text
            "OverlayTextXOffset": 50,  # offset left the screen to start place overlay text
            "OverlayTextFont": "Eurostyle",
            "OverlayTextFontSize": 14,
            "OverlayGraphicEnable": False,  # not implemented yet
            "DiscordWebhook": False,  # discord not implemented yet
            "DiscordWebhookURL": "",
            "DiscordUserID": "",
            "VoiceEnable": False,
            "VoiceID": 1,  # my Windows only have 3 defined (0-2)
            "ElwScannerEnable": False,
            "LogDEBUG": True,  # enable for debug messages
            "LogINFO": True,
            "Enable_CV_View": 0,  # Should CV View be enabled by default
            "ShipConfigFile": None,  # Ship config to load on start - deprecated
            "TargetScale": 1.0,  # Scaling of the target when a system is selected
            "ScreenScale": 1.0,  # Scaling of the target when a system is selected
            "TCEDestinationFilepath": "C:\\TCE\\DUMP\\Destination.json",  # Destination file for TCE
            "TCEInstallationPath": "C:\\TCE",
            "AutomaticLogout": False,  # Logout when we are done with the mission
            "FCDepartureTime": 5.0,  # Extra time to fly away from a Fleet Carrier
            "FCDepartureAngle": 90.0,  # Angle to pitch up when leaving a Fleet Carrier
            "OCDepartureAngle": 90.0,  # Angle to pitch up when leaving an Orbital Construction Site
            "Language": 'en',  # Language (matching ./locales/xx.json file)
            "OCRLanguage": 'en',  # Language for OCR detection (see OCR language doc in \docs)
            "OCRMobile": False,  # Use the mobile (light) version which is smaller and faster, but less accurate.
            "EnableEDMesg": False,
            "EDMesgActionsPort": 15570,
            "EDMesgEventsPort": 15571,
            "DebugOverlay": False,
            "AFKCombat_AttackAtWill": False,
            "HotkeysEnable": False,  # Enable hotkeys
            "WaypointFilepath": "",  # The previous waypoint file path
            "DebugOCR": False,  # For debug, write all OCR data to output folder
            "DebugImages": False,  # For debug, write debug images to output folder
            "Key_ModDelay": 0.01,  # Delay for key modifiers to ensure modifier is detected before/after the key
            "Key_DefHoldTime": 0.2,  # Default hold time for a key press
            "Key_RepeatDelay": 0.1,  # Delay between key press repeats
            "DisengageUseMatch": False,  # For 'Disengage' use old image match instead of OCR
            "target_align_outer_lim": 1.0,  # For test
            "target_align_inner_lim": 0.5,  # For test
            "Debug_ShowCompassOverlay": False,  # For test
            "Debug_ShowTargetOverlay": False,  # For test
            "GalMap_SystemSelectDelay": 0.5,  # Delay selecting the system when in galaxy map
            "PlanetDepartureSCOTime": 5.0,  # SCO boost time when leaving planet in secs
            "FleetCarrierMonitorCAPIDataPath": "",  # EDMC Fleet Carrier Monitor plugin data export path
            "AutoTuneRPYRates": False,  # Enable auto-tune for RPY rates.
            "RealtimeAlignment": False,
            "RealtimeAlignmentTestOnly": True,
            "RealtimeDualAxis": False,
            "RealtimeSmooth": False,
            "RealtimeTolerance": 1.0,
        }
        # NOTE!!! When adding a new config value above, add the same after read_config() to set
        # a default value or an error will occur reading the new value!

        cnf = read_json_file(filepath='./configs/AP.json')
        # if we read it then point to it, otherwise use the default table above
        if cnf is not None:
            # NOTE!!! Add default values for new entries below!
            if 'SunBrightThreshold' not in cnf:
                cnf['SunBrightThreshold'] = 125
            if 'ScreenScale' not in cnf:
                cnf['ScreenScale'] = 1.0
            if 'TCEDestinationFilepath' not in cnf:
                cnf['TCEDestinationFilepath'] = "C:\\TCE\\DUMP\\Destination.json"
            if 'TCEInstallationPath' not in cnf:
                cnf['TCEInstallationPath'] = "C:\\TCE"
            if 'AutomaticLogout' not in cnf:
                cnf['AutomaticLogout'] = False
            if 'FCDepartureTime' not in cnf:
                cnf['FCDepartureTime'] = 5.0
            if 'Language' not in cnf:
                cnf['Language'] = 'en'
            if 'OCRLanguage' not in cnf:
                cnf['OCRLanguage'] = 'en'
            if 'OCRMobile' not in cnf:
                cnf['OCRMobile'] = False
            if 'EnableEDMesg' not in cnf:
                cnf['EnableEDMesg'] = False
            if 'EDMesgActionsPort' not in cnf:
                cnf['EDMesgActionsPort'] = 15570
            if 'EDMesgEventsPort' not in cnf:
                cnf['EDMesgEventsPort'] = 15571
            if 'DebugOverlay' not in cnf:
                cnf['DebugOverlay'] = False
            if 'AFKCombat_AttackAtWill' not in cnf:
                cnf['AFKCombat_AttackAtWill'] = False
            if 'HotkeysEnable' not in cnf:
                cnf['HotkeysEnable'] = False
            if 'WaypointFilepath' not in cnf:
                cnf['WaypointFilepath'] = ""
            if 'DebugOCR' not in cnf:
                cnf['DebugOCR'] = False
            if 'DebugImages' not in cnf:
                cnf['DebugImages'] = False
            if 'Key_ModDelay' not in cnf:
                cnf['Key_ModDelay'] = 0.01
            if 'Key_DefHoldTime' not in cnf:
                cnf['Key_DefHoldTime'] = 0.2
            if 'Key_RepeatDelay' not in cnf:
                cnf['Key_RepeatDelay'] = 0.1
            if 'DisengageUseMatch' not in cnf:
                cnf['DisengageUseMatch'] = False
            if 'target_align_outer_lim' not in cnf:
                cnf['target_align_outer_lim'] = 1.0  # For test
            if 'target_align_inner_lim' not in cnf:
                cnf['target_align_inner_lim'] = 0.5  # For test
            if 'Debug_ShowCompassOverlay' not in cnf:
                cnf['Debug_ShowCompassOverlay'] = False  # For test
            if 'Debug_ShowTargetOverlay' not in cnf:
                cnf['Debug_ShowTargetOverlay'] = False  # For test
            if 'GalMap_SystemSelectDelay' not in cnf:
                cnf['GalMap_SystemSelectDelay'] = 0.5
            if 'FCDepartureAngle' not in cnf:
                cnf['FCDepartureAngle'] = 90.0
            if 'OCDepartureAngle' not in cnf:
                cnf['OCDepartureAngle'] = 90.0
            if 'PlanetDepartureSCOTime' not in cnf:
                cnf['PlanetDepartureSCOTime'] = 5.0
            if 'FleetCarrierMonitorCAPIDataPath' not in cnf:
                cnf['FleetCarrierMonitorCAPIDataPath'] = ""
            if 'AutoTuneRPYRates' not in cnf:
                cnf['AutoTuneRPYRates'] = ""
            cnf.setdefault("RealtimeAlignment", False)
            cnf.setdefault("RealtimeAlignmentTestOnly", True)
            cnf.setdefault("RealtimeDualAxis", False)
            cnf.setdefault("RealtimeSmooth", False)
            cnf.setdefault("RealtimeTolerance", 1.0)
            self.config = cnf
            logger.debug("read AP json:" + str(cnf))
        else:
            write_json_file(self.config, filepath='./configs/AP.json')

    def load_ship_configs(self):
        """
        Load all the ship configs from the ship_configs.json file.
        @return: N/A
        """
        shp_cnf = read_json_file(filepath='./configs/ship_configs.json')

        # if we read
        # it then point to it, otherwise use the default table above
        if shp_cnf is not None:
            # Add default values for new entries
            if 'Ship_Configs' not in shp_cnf:
                shp_cnf['Ship_Configs'] = dict()
            self.ship_configs = shp_cnf
            logger.debug("read Ships Config json:" + str(shp_cnf))
        else:
            write_json_file(self.ship_configs, filepath='./configs/ship_configs.json')

        # Load ship configuration with proper hierarchy
        if self.jn:
            ship = self.jn.ship_state()['type']
            if ship:
                self.load_ship_configuration(ship)

    def update_ship_configs(self):
        """ Update the user's ship configuration file."""
        # Check if a ship and not a suit (on foot)
        if self.current_ship_type in ship_size_map:
            # Ensure ship entry exists in config
            if self.current_ship_type not in self.ship_configs['Ship_Configs']:
                self.ship_configs['Ship_Configs'][self.current_ship_type] = {}
                logger.debug(f"Created new ship config entry for: {self.current_ship_type}")

            self.current_ship_cfg = self.ship_configs['Ship_Configs'][self.current_ship_type]

            self.current_ship_cfg['PitchRate'] = self.pitchrate
            self.current_ship_cfg['RollRate'] = self.rollrate
            self.current_ship_cfg['YawRate'] = self.yawrate
            self.current_ship_cfg['SunPitchUp+Time'] = self.sunpitchuptime

            write_json_file(self.ship_configs, filepath='./configs/ship_configs.json')
            logger.debug(f"Saved ship config for: {self.current_ship_type}")

    def load_ship_configuration(self, ship_type):
        """ Load ship configuration with the following priority:
            1. User's ship values from ship_configs.json file
            2. Default ship values from default_ships_cfg_sc_50.json file
            3. Hardcoded default values
        """
        self.ap_ckb('log', f"Loading ship configuration for your {ship_type}")

        # Step 1: Use hardcoded defaults
        self.rollrate = 80.0
        self.pitchrate = 33.0
        self.yawrate = 8.0
        self.sunpitchuptime = 0.0
        logger.info(f"Loaded hardcoded default configuration for {ship_type}")

        # Step 2: Try to load defaults from ship file
        if ship_type in ship_rpy_sc_50:
            ship_defaults = ship_rpy_sc_50[ship_type]
            # Use default configuration - this means it's been modified and saved to ship_configs.json
            self.rollrate = ship_defaults.get('RollRate', 80.0)
            self.pitchrate = ship_defaults.get('PitchRate', 33.0)
            self.yawrate = ship_defaults.get('YawRate', 8.0)
            self.sunpitchuptime = ship_defaults.get('SunPitchUp+Time', 0.0)
            logger.info(f"Loaded default configuration for {ship_type} from default ship cfg file")

        # Add empty entry to ship_configs for future customization
        if ship_type not in self.ship_configs['Ship_Configs']:
            self.ship_configs['Ship_Configs'][ship_type] = dict()

        # Step 3: Check if we have custom config in ship_configs.json (skip if forcing defaults)
        current_ship_cfg = self.ship_configs['Ship_Configs'][ship_type]
        # Check if the custom config has actual values (not just empty dict)
        if any(key in current_ship_cfg for key in ['RollRate', 'PitchRate', 'YawRate', 'SunPitchUp+Time']):
            # Use custom configuration - this means it's been modified and saved to ship_configs.json
            self.rollrate = current_ship_cfg.get('RollRate', 80.0)
            self.pitchrate = current_ship_cfg.get('PitchRate', 33.0)
            self.yawrate = current_ship_cfg.get('YawRate', 8.0)
            self.sunpitchuptime = current_ship_cfg.get('SunPitchUp+Time', 0.0)
            logger.info(f"Loaded your custom configuration for {ship_type} from ship_configs.json")

        for spd_dmd in ['Speed0', 'Speed50', 'Speed75', 'Speed100', 'SCSpeed0', 'SCSpeed50', 'SCSpeed75', 'SCSpeed100']:
            # Check RPY Calibration
            if spd_dmd not in current_ship_cfg:
                self.ap_ckb('log', "WARNING: Perform Roll/Pitch/Yaw Calibration on this ship.")
                current_ship_cfg[spd_dmd] = dict()

            spd_dmd_dict = current_ship_cfg[spd_dmd]
            if 'RollRate' not in spd_dmd_dict:
                self.ap_ckb('log', "WARNING: Perform Roll Calibration on this ship.")
                # Default roll rates at 5, 45 and 90 deg
                spd_dmd_dict['RollRate'] = {"5.0": self.rollrate / 2,
                                            "45.0": self.rollrate,
                                            "60.0": self.rollrate}
            if 'PitchRate' not in spd_dmd_dict:
                self.ap_ckb('log', "WARNING: Perform Pitch Calibration on this ship.")
                # Default pitch rates at 0.5, 30 and 90 deg
                spd_dmd_dict['PitchRate'] = {"0.5": self.pitchrate / 2,
                                             "30.0": self.pitchrate,
                                             "60.0": self.pitchrate}
            if 'YawRate' not in spd_dmd_dict:
                self.ap_ckb('log', "WARNING: Perform Yaw Calibration on this ship.")
                # Default yaw rates at 0.5, 30 and 90 deg
                spd_dmd_dict['YawRate'] = {"0.5": self.yawrate / 2,
                                           "30.0": self.yawrate,
                                           "60.0": self.yawrate}

    def update_overlay(self):
        """ Draw the overlay data on the ED Window """
        if self.config['OverlayTextEnable']:
            ap_mode = "Offline"
            if self.fsd_assist_enabled:
                ap_mode = "FSD Route Assist"
            elif self.robigo_assist_enabled:
                ap_mode = "Robigo Assist"
            elif self.sc_assist_enabled:
                ap_mode = "SC Assist"
            elif self.waypoint_assist_enabled:
                ap_mode = "Waypoint Assist"
            elif self.afk_combat_assist_enabled:
                ap_mode = "AFK Combat Assist"
            elif self.dss_assist_enabled:
                ap_mode = "DSS Assist"

            ship_state = self.jn.ship_state()['status']
            if ship_state is None:
                ship_state = '<init>'

            sclass = self.jn.ship_state()['star_class']
            if sclass is None:
                sclass = "<init>"

            location = self.jn.ship_state()['location']
            if location is None:
                location = "<init>"
            self.overlay.overlay_text('1', "AP MODE: "+ap_mode, 1, 1, (136, 53, 0), -1)
            self.overlay.overlay_text('2', "AP STATUS: "+self.ap_state, 2, 1, (136, 53, 0), -1)
            self.overlay.overlay_text('3', "SHIP STATUS: "+ship_state, 3, 1, (136, 53, 0), -1)
            self.overlay.overlay_text('4', "CURRENT SYSTEM: "+location+", "+sclass, 4, 1, (136, 53, 0), -1)
            self.overlay.overlay_text('5', "JUMPS: {} of {}".format(self.jump_cnt, self.total_jumps), 5, 1, (136, 53, 0), -1)
            self.overlay.overlay_text('6', "ETA (to System): "+self._str_eta, 6, 1, (136, 53, 0), -1)
            if self.config["ElwScannerEnable"]:
                self.overlay.overlay_text('7', "ELW SCANNER: "+self.fss_detected, 7, 1, (136, 53, 0), -1)
            self.overlay.overlay_paint()

    def update_ap_status(self, txt):
        self.ap_state = txt
        self.update_overlay()
        self.ap_ckb('statusline', txt)

    def process_config_settings(self):
        """ Update subclasses as necessary with config setting changes. """
        if self.keys:
            self.keys.activate_window = self.config['ActivateEliteEachKey']
            self.keys.key_mod_delay = self.config['Key_ModDelay']
            self.keys.key_def_hold_time = self.config['Key_DefHoldTime']
            self.keys.key_repeat_delay = self.config['Key_RepeatDelay']

        if self.galaxy_map:
            self.galaxy_map.SystemSelectDelay = self.config['GalMap_SystemSelectDelay']

        self.target_align_outer_lim = self.config['target_align_outer_lim']
        self.target_align_inner_lim = self.config['target_align_inner_lim']

        self.cv_view = self.config['Enable_CV_View']
        self.debug_show_compass_overlay = self.config['Debug_ShowCompassOverlay']
        self.debug_show_target_overlay = self.config['Debug_ShowTargetOverlay']
        self.debug_overlay = self.config['DebugOverlay']
        self.debug_ocr = self.config['DebugOCR']
        self.debug_images = self.config['DebugImages']
        self.auto_tune_rpy = self.config['AutoTuneRPYRates']

    def draw_match_rect(self, img, pt1, pt2, color, thick):
        """ Draws the matching rectangle within the image. """
        wid = pt2[0]-pt1[0]
        hgt = pt2[1]-pt1[1]

        if wid < 20:
            # cv2.rectangle(screen, pt, (pt[0] + compass_width, pt[1] + compass_height),  (0,0,255), 2)
            cv2.rectangle(img, (int(pt1[0]), int(pt1[1])), (int(pt2[0]), int(pt2[1])), color, thick)
        else:
            len_wid = wid/5
            len_hgt = hgt/5
            half_wid = wid/2
            half_hgt = hgt/2
            tic_len = thick-1
            # top
            cv2.line(img, (int(pt1[0]), int(pt1[1])), (int(pt1[0]+len_wid), int(pt1[1])), color, thick)
            cv2.line(img, (int(pt1[0]+(2*len_wid)), int(pt1[1])), (int(pt1[0]+(3*len_wid)), int(pt1[1])), color, 1)
            cv2.line(img, (int(pt1[0]+(4*len_wid)), int(pt1[1])), (int(pt2[0]), int(pt1[1])), color, thick)
            # top tic
            cv2.line(img, (int(pt1[0]+half_wid), int(pt1[1])), (int(pt1[0]+half_wid), int(pt1[1])-tic_len), color, thick)
            # bot
            cv2.line(img, (int(pt1[0]), int(pt2[1])), (int(pt1[0]+len_wid), int(pt2[1])), color, thick)
            cv2.line(img, (int(pt1[0]+(2*len_wid)), int(pt2[1])), (int(pt1[0]+(3*len_wid)), int(pt2[1])), color, 1)
            cv2.line(img, (int(pt1[0]+(4*len_wid)), int(pt2[1])), (int(pt2[0]), int(pt2[1])), color, thick)
            # bot tic
            cv2.line(img, (int(pt1[0]+half_wid), int(pt2[1])), (int(pt1[0]+half_wid), int(pt2[1])+tic_len), color, thick)
            # left
            cv2.line(img, (int(pt1[0]), int(pt1[1])), (int(pt1[0]), int(pt1[1]+len_hgt)), color, thick)
            cv2.line(img, (int(pt1[0]), int(pt1[1]+(2*len_hgt))), (int(pt1[0]), int(pt1[1]+(3*len_hgt))), color, 1)
            cv2.line(img, (int(pt1[0]), int(pt1[1]+(4*len_hgt))), (int(pt1[0]), int(pt2[1])), color, thick)
            # left tic
            cv2.line(img, (int(pt1[0]), int(pt1[1]+half_hgt)), (int(pt1[0]-tic_len), int(pt1[1]+half_hgt)), color, thick)
            # right
            cv2.line(img, (int(pt2[0]), int(pt1[1])), (int(pt2[0]), int(pt1[1]+len_hgt)), color, thick)
            cv2.line(img, (int(pt2[0]), int(pt1[1]+(2*len_hgt))), (int(pt2[0]), int(pt1[1]+(3*len_hgt))), color, 1)
            cv2.line(img, (int(pt2[0]), int(pt1[1]+(4*len_hgt))), (int(pt2[0]), int(pt2[1])), color, thick)
            # right tic
            cv2.line(img, (int(pt2[0]), int(pt1[1]+half_hgt)), (int(pt2[0]+tic_len), int(pt1[1]+half_hgt)), color, thick)

    def calibrate_region(self, range_low, range_high, range_step, threshold: float, reg_name: str, templ_name: str, no_overlay: bool = False):
        """ Find the best scale value in the given range of scales with the passed in threshold
        @param reg_name:
        @param range_low: Lowest scaling value (0-100%)
        @param range_high: Highest scaling value (0-100%)
        @param range_step: Scaling value step increment (0-100%) for each loop
        @param threshold: The minimum threshold to match (0.0 - 1.0)
        @param templ_name: The region name i.i 'compass' or 'target'
        @param no_overlay: Do not show overlay.
        @return:
        """
        scale = 0
        max_pick = 0
        i = range_low
        while i <= range_high:
            scale_x = float(i / 100)
            scale_y = scale_x

            # reload the templates with this scale value
            self.templ.reload_templates(scale_x, scale_y)

            # do image matching on the compass and the target
            image, (minVal, maxVal, minLoc, maxLoc), match = self.scrReg.match_template_in_region_x3(reg_name, templ_name)

            if not no_overlay:
                border = 10  # border to prevent the box from interfering with future matches
                reg_pos = self.scrReg.reg[reg_name]['rect']
                width = self.scrReg.templates.template[templ_name]['width'] + border + border
                height = self.scrReg.templates.template[templ_name]['height'] + border + border
                left = reg_pos[0] + maxLoc[0] - border
                top = reg_pos[1] + maxLoc[1] - border

                if maxVal > threshold and maxVal > max_pick:
                    # Draw box around region
                    self.overlay.overlay_rect(20, (left, top), (left + width, top + height), (0, 255, 0), 2)
                    self.overlay.overlay_floating_text(20, f'Match: {maxVal:5.4f}(%)', left, top - 25, (0, 255, 0))
                else:
                    # Draw box around region
                    self.overlay.overlay_rect(21, (left, top), (left + width, top + height), (255, 0, 0), 2)
                    self.overlay.overlay_floating_text(21, f'Match: {maxVal:5.4f}(%)', left, top - 25, (255, 0, 0))

                self.overlay.overlay_paint()

            # Check the match percentage
            if maxVal > threshold:
                if maxVal > max_pick:
                    max_pick = maxVal
                    scale = i
                    # self.ap_ckb('log', 'Cal: Found match:' + f'{max_pick:5.4f}' + "% with scale:" + f'{self.scr.scaleX:5.4f}')

            # Next range
            i = i + range_step

        return scale, max_pick

    def calibrate_target(self):
        """ Routine to find the optimal scaling values for the template images. """
        msg = 'Select OK to begin Calibration. You must be in space and have a star system targeted in center screen.'
        self.vce.say(msg)
        ans = messagebox.askokcancel('Calibration', msg)
        if not ans:
            return

        self.ap_ckb('log+vce', 'Calibration starting.')

        set_focus_elite_window()

        # Draw the target and compass regions on the screen
        key = 'target'
        targ_region = self.scrReg.reg[key]
        self.overlay.overlay_rect1('calib_target', targ_region['rect'], (0, 0, 255), 2, -1)
        self.overlay.overlay_floating_text('calib_target', key, targ_region['rect'][0], targ_region['rect'][1], (0, 0, 255), -1)
        self.overlay.overlay_paint()

        # Calibrate system target
        self.calibrate_target_worker()

        # Clean up
        self.overlay.overlay_remove_rect('calib_target')
        self.overlay.overlay_remove_floating_text('calib_target')
        self.overlay.overlay_paint()

        self.ap_ckb('log+vce', 'Calibration complete.')

    def calibrate_target_worker(self):
        """ Calibrate target and screen. """
        range_low = 50  # Minimum scale (30%)
        range_high = 200  # Maximum scale (200%)
        range_step = 1  # Scale increment to step (1%)
        scale_max = 0
        max_val = 0

        # loop through the test twice. Once over the wide scaling range at 1% increments and once over a
        # small scaling range at 0.1% increments.
        # Find out which scale factor meets the highest threshold value.
        for i in range(2):
            threshold = 0.0  # Minimum match is constant. Result will always be the highest match.
            scale, max_pick = self.calibrate_region(range_low, range_high, range_step, threshold, 'target', 'target')
            if scale != 0:
                scale_max = scale
                max_val = max_pick
                range_low = scale - 5  # Current scale - 5%
                range_high = scale + 5  # Current scale + 5%
                range_step = 0.1  # Scale increment to step (0.1%)
                if i == 1:
                    self.ap_ckb('log',
                                f'Target Cal: Best rough match: {max_val:5.4f}(%) at scale: {float(scale_max / 100):5.4f}')
                else:
                    self.ap_ckb('log',
                                f'Target Cal: Best fine match: {max_val:5.4f}(%) at scale: {float(scale_max / 100):5.4f}')

            else:
                break  # no match found with threshold

        # if we found a scaling factor that meets our criteria, then save it to the resolution.json file
        if max_val != 0:
            self.ap_ckb('log', f'Target Cal: Best match: {max_val:5.4f}(%) at scale: {self.scr.scaleX:5.4f}')
            self.scr.scaleX = float(scale_max / 100)
            self.scr.scaleY = self.scr.scaleX
            self.config['ScreenScale'] = round(self.scr.scaleX, 4)

            self.scr.write_config(
                data=None)  # None means the writer will use its own scales variable which we modified
        else:
            self.ap_ckb('log',
                        f'Target Cal: Insufficient matching to meet reliability, max % match: {max_val:5.4f}(%)')

        # reload the templates with the new (or previous value)
        self.templ.reload_templates(self.scr.scaleX, self.scr.scaleY)

    def fss_detect_elw(self, scr_reg):
        """ Go into FSS, check to see if we have a signal waveform in the Earth, Water or Ammonia zone
        if so, announce finding and log the type of world found. """
        # open fss
        self.set_throttle_0()
        sleep(0.1)
        self.keys.send('ExplorationFSSEnter')
        sleep(2.5)

        # look for a circle or signal in this region
        elw_image, (minVal, maxVal, minLoc, maxLoc), match = scr_reg.match_template_in_region('fss', 'elw')
        elw_sig_image, (minVal1, maxVal1, minLoc1, maxLoc1), match = scr_reg.match_template_in_image(elw_image, 'elw_sig')

        # Scale the regions based on the target resolution.
        region = self.fss_screen.reg['analysis']
        img = self.ocr.capture_region_pct(region)

        # Log screenshot for diagnostics/training
        f = get_timestamped_filename(f'[fss_detect_elw] {self.jn.ship_state()["cur_star_system"]}', '', 'png')
        cv2.imwrite(f'{self.debug_image_folder}/{f}', img)

        # dvide the region in thirds.  Earth, then Water, then Ammonio
        wid_div3 = scr_reg.reg['fss']['width']/3

        # Exit out of FSS, we got the images we need to process
        self.keys.send('ExplorationFSSQuit')

        # Uncomment this to show on the ED Window where the region is define.  Must run this file as an App, so uncomment out
        # the main at the bottom of file
        # self.overlay.overlay_rect('fss', (scr_reg.reg['fss']['rect'][0], scr_reg.reg['fss']['rect'][1]),
        #                (scr_reg.reg['fss']['rect'][2],  scr_reg.reg['fss']['rect'][3]), (120, 255, 0),2)
        # self.overlay.overlay_paint()

        if self.cv_view:
            elw_image_d = elw_image.copy()
            elw_image_d = cv2.cvtColor(elw_image_d, cv2.COLOR_GRAY2RGB)
            # self.draw_match_rect(elw_image_d, maxLoc, (maxLoc[0]+15,maxLoc[1]+15), (255,255,255), 1)
            self.draw_match_rect(elw_image_d, maxLoc1, (maxLoc1[0]+15, maxLoc1[1]+25), (0, 0, 255), 1)
            cv2.putText(elw_image_d, f'{maxVal1:5.2f}> .70', (1, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.30, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow('fss', elw_image_d)
            cv2.moveWindow('fss', self.cv_view_x, self.cv_view_y+100)
            cv2.waitKey(30)

        logger.info("elw detected:{0:6.2f} ".format(maxVal)+" sig:{0:6.2f}".format(maxVal1))

        # check if the circle or the signal meets probability number, if so, determine which type by its region
        # if (maxVal > 0.65 or (maxVal1 > 0.60 and maxLoc1[1] < 30) ):
        # only check for single
        if maxVal1 > 0.70 and maxLoc1[1] < 30:
            if maxLoc1[0] < wid_div3:
                sstr = "Earth"
            elif maxLoc1[0] > (wid_div3*2):
                sstr = "Water"
            else:
                sstr = "Ammonia"
            # log the entry into the elw.txt file
            f = open("elw.txt", 'a')
            f.write(self.jn.ship_state()["location"]+", Type: "+sstr +
                    ", Probabilty: {0:3.0f}% ".format((maxVal1*100)) +
                    ", Date: "+str(datetime.now())+str("\n"))
            f.close()
            self.vce.say(sstr+" like world detected ")
            self.fss_detected = sstr+" like world detected "
            logger.info(sstr+" world at: "+str(self.jn.ship_state()["location"]))
        else:
            self.fss_detected = "nothing found"

        self.set_throttle_100()

        return

    def have_destination(self, scr_reg) -> bool:
        """
        Check to see if the compass is on the screen.
        # TODO - remove this and use the status file destination. However, the status file destination does not...
        clear when the destination is unlocked, so it is possible to have the status with a destination and no...
        compass displayed. Don't know a way around this. So this is the best there is at the moment.
        """
        res = self.get_compass_target_offset()
        if res:
            return True
        else:
            return False

    def interdiction_check(self) -> bool:
        """ Checks if we are being interdicted. This can occur in SC and maybe in system jump by Thargoids
        (needs to be verified). Returns False if not interdicted, True after interdiction is detected and we
        get away. Use return result to determine the next action (continue, or do something else).
        """
        # Return if we are not being interdicted.
        if not self.status.get_flag(FlagsBeingInterdicted):
            return False

        # Interdiction detected.
        self.vce.say("Danger. Interdiction detected.")
        self.ap_ckb('log', 'Interdiction detected.')

        # Keep setting speed to zero to submit while in supercruise or system jump.
        while self.status.get_flag(FlagsSupercruise) or self.status.get_flag2(Flags2FsdHyperdriveCharging):
            self.set_throttle_0()  # Submit.
            sleep(0.5)

        # Set speed to 100%.
        self.set_throttle_100()

        # Wait for cooldown to start.
        self.status.wait_for_flag_on(FlagsFsdCooldown)

        # Boost while waiting for cooldown to complete.
        while not self.status.wait_for_flag_off(FlagsFsdCooldown, timeout=1):
            self.keys.send('UseBoostJuice')

        # Ensure we are in supercruise
        self.sc_engage(True)

        # Update journal flag.
        self.jn.ship_state()['interdicted'] = False  # reset flag
        return True

    def get_nav_offset(self, scr_reg, provider=None, frame=None) -> CompassOffset | None:
        """ Determine the x,y offset from center of the compass of the nav point.
        @return: Returns the x,y,z value as x,y in degrees (-90 to 90) and z as 1 or -1.
        {'x': x.xx, 'y': y.yy, 'z': -1.0|0.0|+1.0,'roll': r.rr, 'pit': p.pp, 'yaw': y.yy} | None
        Where 'roll' is:
           -180deg (6 o'clock anticlockwise) to
            0deg (12 o'clock) to
            180deg (6 o'clock clockwise)
        """
        full_compass_image = None
        # full_compass_image = scr_reg.capture_region(self.scr, 'compass', inv_col=False)
        capture_rect=scr_reg.reg['compass']['rect']
        if frame is None:
            full_compass_image = scr_reg.capture_region_percent(self.scr, 'compass')
        else:
            if provider is not None:
                from compass_realtime_crop import expanded_compass_rect
                capture_rect=expanded_compass_rect(capture_rect,frame.shape)
            l,t,r,b=capture_rect
            full_compass_image=frame[t:b,l:r]
        if full_compass_image is None or full_compass_image.size==0:
            return None

        # ML test
        max_val = 0.0
        compass_quad = Quad()
        # pt = [0.0, 0.0]
        n_max_val = 0.0
        n_compass_quad = Quad()
        # n_pt = [0.0, 0.0]
        b_max_val = 0.0
        b_compass_quad = Quad()
        # b_pt = [0.0, 0.0]
        full_compass_image2 = cv2.cvtColor(full_compass_image, cv2.COLOR_BGRA2BGR)
        ml_res = (provider or self.mach_learn).model_predict(ModelType.Compass, full_compass_image2, '')
        if provider is None:
            from legacy_best_detection import select_legacy_detections
            ml_res = select_legacy_detections(ml_res, full_compass_image2.shape,
                                             ('compass', 'navpoint', 'navpoint-behind'))
            if ml_res is None:
                return None
        if ml_res and len(ml_res) > 0:
            for ml in ml_res:
                if ml.class_name == 'compass':
                    max_val = ml.match_pct
                    compass_quad = ml.bounding_quad
                    # pt = [compass_quad.left, compass_quad.top]
                if ml.class_name == 'navpoint':
                    n_max_val = ml.match_pct
                    n_compass_quad = ml.bounding_quad
                    # n_pt = [n_compass_quad.left, n_compass_quad.top]
                if ml.class_name == 'navpoint-behind':
                    b_max_val = ml.match_pct
                    b_compass_quad = ml.bounding_quad
                    # b_pt = [b_compass_quad.left, b_compass_quad.top]

        # Check compass
        if max_val == 0.0:
            # Log screenshot for diagnostics/training
            if self.debug_images:
                f = get_timestamped_filename('[get_nav_offset] no_compass_match', '', 'png')
                cv2.imwrite(f'{self.debug_image_folder}/{f}', full_compass_image2)
            return None
        # Check navpoint
        if n_max_val == 0.0 and b_max_val == 0.0:
            # Log screenshot for diagnostics/training
            if self.debug_images:
                f = get_timestamped_filename('[get_nav_offset] no_navpoint_match', '', 'png')
                cv2.imwrite(f'{self.debug_image_folder}/{f}', full_compass_image2)
            return None

        # Check if the Nav Point is visible. If not, the Nav Point Behind may be visible
        if n_max_val > b_max_val:
            final_z_pct = 1.0  # Ahead
            n_compass_quad = n_compass_quad
        else:
            final_z_pct = -1.0  # Behind
            n_compass_quad = b_compass_quad

        # get wid/hgt of templates
        # c_left = scr_reg.reg['compass']['rect'][0]
        # c_top = scr_reg.reg['compass']['rect'][1]
        compass_region = Quad.from_rect(capture_rect)
        # wid = scr_reg.templates.template['navpoint']['width']
        # hgt = scr_reg.templates.template['navpoint']['height']

        # cut out the compass from the region
        # pad = 5
        # compass_image = Screen.crop_image_pix(full_compass_image, compass_quad)

        # find the nav point within the compass box
        # navpt_image, (n_minVal, n_maxVal, n_minLoc, n_maxLoc), match = scr_reg.match_template_in_image_x3(compass_image, 'navpoint')
        # navpt_image_beh, (n_minVal, n_maxVal_beh, n_minLoc, n_maxLoc_beh), match_beh = scr_reg.match_template_in_image_x3(compass_image, 'navpoint-behind')

        # n_pt = n_maxLoc
        # n_pt_beh = n_maxLoc_beh

        # compass_x_min = 0
        # compass_x_max = compass_quad.get_width() - n_compass_quad.get_width()
        # compass_y_min = 0
        # compass_y_max = compass_quad.get_height() - n_compass_quad.get_height()

        # Check if the Nav Point is visible. If not, the Nav Point Behind may be visible
        # if n_maxVal > scr_reg.navpoint_match_thresh:
        #     final_z_pct = 1.0  # Ahead
        #     n_pt = n_maxLoc
        # else:
        #     final_z_pct = -1.0  # Behind
        #     n_pt = n_maxLoc_beh

        # Reject degenerate or unrelated detections before dividing.
        if provider is not None:
            # A clipped rim shifts its inferred center and produces a false angle.
            hh,ww=full_compass_image.shape[:2]
            if compass_quad.left<1 or compass_quad.top<1 or compass_quad.right>ww-1 or compass_quad.bottom>hh-1:
                return None
            if compass_quad.width <= n_compass_quad.width or compass_quad.height <= n_compass_quad.height:
                return None
            cx=n_compass_quad.left+n_compass_quad.width/2
            cy=n_compass_quad.top+n_compass_quad.height/2
            mx=compass_quad.width*.05;my=compass_quad.height*.05
            if not (compass_quad.left-mx <= cx <= compass_quad.left+compass_quad.width+mx and compass_quad.top-my <= cy <= compass_quad.top+compass_quad.height+my):
                return None
        if provider is None:
            if compass_quad.width <= n_compass_quad.width or compass_quad.height <= n_compass_quad.height:
                return None
        # Continue calc
        final_x_pct = 2*(((n_compass_quad.left-compass_quad.left) / (compass_quad.width - n_compass_quad.width)) - 0.5)  # X as percent (-1.0 to 1.0, 0.0 in the center)
        # final_x_pct = final_x_pct - self._nav_cor_x
        final_x_pct = max(min(final_x_pct, 1.0), -1.0)

        final_y_pct = -2*(((n_compass_quad.top-compass_quad.top) / (compass_quad.height - n_compass_quad.height)) - 0.5)  # Y as percent (-1.0 to 1.0, 0.0 in the center)
        # final_y_pct = final_y_pct - self._nav_cor_y
        final_y_pct = max(min(final_y_pct, 1.0), -1.0)

        # Calc angle in degrees starting at 0 deg at 12 o'clock and increasing clockwise
        # so 3 o'clock is +90° and 9 o'clock is -90°.
        final_roll_deg = 0.0
        if final_x_pct > 0.0:
            final_roll_deg = 90 - degrees(atan(final_y_pct/final_x_pct))
        elif final_x_pct < 0.0:
            final_roll_deg = -90 - degrees(atan(final_y_pct/final_x_pct))
        elif final_y_pct < 0.0:
            final_roll_deg = 180.0

        # 'longitudinal' radius of compass at given 'latitude'
        lng_rad_at_lat = math.cos(math.asin(final_y_pct))
        lng_rad_at_lat = max(lng_rad_at_lat, 0.001)  # Prevent div by zero

        # 'Latitudinal' radius of compass at given 'longitude'
        lat_rad_at_lng = math.sin(math.acos(final_x_pct))
        lat_rad_at_lng = max(lat_rad_at_lng, 0.001)  # Prevent div by zero

        # Pitch and yaw as a % of the max as defined by the compass circle
        pit_pct = max(min(final_y_pct/lat_rad_at_lng, 1.0), -1.0)
        yaw_pct = max(min(final_x_pct/lng_rad_at_lat, 1.0), -1.0)

        if final_z_pct > 0:
            final_pit_deg = (-1 * degrees(math.acos(pit_pct))) + 90  # Y in deg (-90.0 to 90.0, 0.0 in the center)
            final_yaw_deg = (-1 * degrees(math.acos(yaw_pct))) + 90  # X in deg (-90.0 to 90.0, 0.0 in the center)
        else:
            if final_y_pct > 0:
                final_pit_deg = degrees(math.acos(pit_pct)) + 90  # Y in deg (-90.0 to 90.0, 0.0 in the center)
            else:
                final_pit_deg = degrees(math.acos(pit_pct)) - 270  # Y in deg (-90.0 to 90.0, 0.0 in the center)

            if final_x_pct > 0:
                final_yaw_deg = degrees(math.acos(yaw_pct)) + 90  # X in deg (-90.0 to 90.0, 0.0 in the center)
            else:
                final_yaw_deg = degrees(math.acos(yaw_pct)) - 270  # X in deg (-90.0 to 90.0, 0.0 in the center)

        if provider is not None:
            # A continuous radial error avoids both axes saturating at 90 degrees on the rim.
            from compass_geometry import compass_error
            final_pit_deg, final_yaw_deg = compass_error(final_x_pct, final_y_pct, final_z_pct < 0)

        result = {'x': round(final_x_pct, 4), 'y': round(final_y_pct, 4), 'z': round(final_z_pct, 2),
                  'roll': round(final_roll_deg, 2), 'pit': round(final_pit_deg, 2), 'yaw': round(final_yaw_deg, 2),
                  'confidence': min(max_val, max(n_max_val, b_max_val))}

        # Draw box around region
        if self.debug_overlay:
            border = 10  # border to prevent the box from interfering with future matches
            # left = c_left + compass_quad.left
            # top = c_top + compass_quad.top
            # Copy compass quad and offset to screen co-ords
            compass_to_screen = copy(compass_quad)
            compass_to_screen.offset(compass_region.left, compass_region.top)
            compass_with_border = copy(compass_to_screen)
            compass_with_border.inflate(border, border)
            nav_to_screen = copy(n_compass_quad)
            nav_to_screen.offset(compass_region.left, compass_region.top)

            self.overlay.overlay_rect('compass', (compass_with_border.left, compass_with_border.top), (compass_with_border.right, compass_with_border.bottom), (0, 255, 0), 2)
            self.overlay.overlay_rect('nav', (nav_to_screen.left, nav_to_screen.top), (nav_to_screen.right, nav_to_screen.bottom), (0, 255, 0), 2)
            self.overlay.overlay_floating_text('compass', f'Com: {max_val:5.2f} > {scr_reg.compass_match_thresh}', compass_with_border.left, compass_with_border.top - 85, (0, 255, 0))
            self.overlay.overlay_floating_text('nav', f'Nav: {n_max_val:5.2f} > {scr_reg.navpoint_match_thresh}', compass_with_border.left, compass_with_border.top - 65, (0, 255, 0))
            self.overlay.overlay_floating_text('nav_beh', f'NavB: {b_max_val:5.2f}', compass_with_border.left, compass_with_border.top - 45, (0, 255, 0))
            self.overlay.overlay_floating_text('compass_rpy', f'r: {round(final_roll_deg, 2)} p: {round(final_pit_deg, 2)} y: {round(final_yaw_deg, 2)}', compass_with_border.left, compass_with_border.bottom, (0, 255, 0))
            self.overlay.overlay_paint()

        if self.cv_view:
            # icompass_image_d = cv2.cvtColor(compass_image_gray, cv2.COLOR_GRAY2RGB)
            icompass_image_d = full_compass_image
            self.draw_match_rect(icompass_image_d, (compass_quad.left, compass_quad.top), (compass_quad.right, compass_quad.bottom), (0, 0, 255), 2)
            # cv2.rectangle(icompass_image_display, pt, (pt[0]+c_wid, pt[1]+c_hgt), (0, 0, 255), 2)
            # self.draw_match_rect(compass_image, n_pt, (n_pt[0] + wid, n_pt[1] + hgt), (255,255,255), 2)
            self.draw_match_rect(icompass_image_d, (n_compass_quad.left, n_compass_quad.top), (n_compass_quad.right, n_compass_quad.bottom), (0, 255, 0), 1)
            # cv2.rectangle(icompass_image_display, (pt[0]+n_pt[0]-pad, pt[1]+n_pt[1]-pad), (pt[0]+n_pt[0] + wid-pad, pt[1]+n_pt[1] + hgt-pad), (0, 0, 255), 2)

            #   dim = (int(destination_width/3), int(destination_height/3))

            #   img = cv2.resize(dst_image, dim, interpolation =cv2.INTER_AREA)
            icompass_image_d = cv2.rectangle(icompass_image_d, (0, 0), (1000, 60), (0, 0, 0), -1)
            cv2.putText(icompass_image_d, f'Compass: {max_val:5.4f} > {scr_reg.compass_match_thresh:5.2f}', (1, 10), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.putText(icompass_image_d, f'Nav Point: {n_max_val:5.4f} > {scr_reg.navpoint_match_thresh:5.2f}', (1, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            # cv2.putText(icompass_image_d, f'Result: {result}', (1, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.putText(icompass_image_d, f'x: {final_x_pct:5.2f} y: {final_y_pct:5.2f} z: {final_z_pct:5.2f}', (1, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.putText(icompass_image_d, f'r: {final_roll_deg:5.2f}deg p: {final_pit_deg:5.2f}deg y: {final_yaw_deg:5.2f}deg', (1, 55), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow('compass', icompass_image_d)
            cv2.moveWindow('compass', self.cv_view_x - 400, self.cv_view_y + 600)
            cv2.waitKey(30)

        return result

    def get_target_offset(self, scr_reg, disable_auto_cal: bool = False, provider=None, frame=None) -> TargetOffset | None:
        """ Determine how far off we are from the target being in the middle of the screen
        (in this case the specified region).
        @return: {'roll': r.rr, 'pit': p.pp, 'yaw': y.yy, 'occ': True|False}, where all are in degrees
            Where 'roll' is:
            -180deg (6 o'clock anticlockwise) to
             0deg (12 o'clock) to
             180deg (6 o'clock clockwise)
            'occ' is True if the target is occluded, else False
        """
        # Clear the overlays before grabbing image
        # if self.debug_overlay:
        #     self.overlay.overlay_remove_rect('target')
        #     self.overlay.overlay_remove_floating_text('target')
        #     self.overlay.overlay_remove_floating_text('target_rpy')
        #     self.overlay.overlay_paint()

        # dst_image_unfiltered = scr_reg.capture_region(self.scr, 'target', inv_col=False)
        if frame is None:
            dst_image_unfiltered = scr_reg.capture_region_percent(self.scr, 'target')
        else:
            l,t,r,b=scr_reg.reg['target']['rect']
            dst_image_unfiltered=frame[t:b,l:r]
        if dst_image_unfiltered is None or dst_image_unfiltered.size==0:
            return None

        # ML test
        max_val = 0.0
        maxVal_occ = 0.0
        target_quad = Quad()
        sel_pt = [0.0, 0.0]
        pt = [0.0, 0.0]
        pt_occ = [0.0, 0.0]
        target_occ_quad = Quad()
        target_image2 = cv2.cvtColor(dst_image_unfiltered, cv2.COLOR_BGRA2BGR)
        ml_res = (provider or self.mach_learn).model_predict(ModelType.Target, target_image2, '')
        if provider is None:
            from legacy_best_detection import select_legacy_detections
            ml_res = select_legacy_detections(ml_res, target_image2.shape,
                                             ('target', 'target-occluded'))
            if ml_res is None:
                return None
        if ml_res and len(ml_res) > 0:
            for ml in ml_res:
                if ml.class_name == 'target':
                    max_val = ml.match_pct
                    target_quad = ml.bounding_quad
                    pt = [target_quad.left, target_quad.top]
                if ml.class_name == 'target-occluded':
                    maxVal_occ = ml.match_pct
                    target_occ_quad = ml.bounding_quad
                    pt_occ = [target_occ_quad.left, target_occ_quad.top]

        dst_image = target_image2

        # Check if target is occluded
        tar_quad = Quad()
        occluded = False
        if max_val > 0.0 or maxVal_occ > 0.0:
            from sc_approach_guard import choose_occluded
            guarded = getattr(self, '_sc_approach_guard', None) is not None
            choose_dashed = guarded and choose_occluded(max_val, maxVal_occ, scr_reg.target_occluded_thresh)
            if guarded and not choose_dashed and max_val < scr_reg.target_thresh:
                return None
            if not choose_dashed and max_val >= maxVal_occ:
                sel_pt = pt
                sel_loc = pt
                tar_quad = target_quad
                occluded = False
            elif choose_dashed or maxVal_occ > max_val:
                sel_pt = pt_occ
                sel_loc = pt_occ
                tar_quad = target_occ_quad
                occluded = True
        else:
            if self.debug_images:
                f = get_timestamped_filename('[get_target_offset] no_target_match', '', 'png')
                cv2.imwrite(f'{self.debug_image_folder}/{f}', dst_image_unfiltered)
            return None

        target_region = Quad.from_rect(scr_reg.reg['target']['rect'])
        # destination_left = scr_reg.reg['target']['rect'][0]
        # destination_top = scr_reg.reg['target']['rect'][1]
        # destination_width = scr_reg.reg['target']['width']
        # destination_height = scr_reg.reg['target']['height']

        # width = scr_reg.templates.template['target']['width']
        # height = scr_reg.templates.template['target']['height']

        target_x_max = self.scr.screen_width - tar_quad.width
        if target_x_max<=0 or self.scr.screen_height-tar_quad.height<=0:
            return None
        target_y_max = self.scr.screen_height - tar_quad.height

        # X as percent (-1.0 to 1.0, 0.0 in the center)
        final_x_pct = 2.0*(((tar_quad.left+target_region.left) / target_x_max) - 0.5)
        final_x_pct = 100 * max(min(final_x_pct, 1.0), -1.0)

        # Y as percent (-1.0 to 1.0, 0.0 in the center)
        final_y_pct = -2.0*(((tar_quad.top+target_region.top) / target_y_max) - 0.5)
        final_y_pct = 100 * max(min(final_y_pct, 1.0), -1.0)

        final_yaw_deg = final_x_pct / 100 * (self.hor_fov / 2)  # X in deg (-90.0 to 90.0, 0.0 in the center)
        final_pit_deg = final_y_pct / 100 * (self.ver_fov / 2)  # Y in deg (-90.0 to 90.0, 0.0 in the center)
        if provider is not None:
            # Perspective projection using target center rather than bbox edges.
            x=2*(target_region.left+tar_quad.left+tar_quad.width/2)/self.scr.screen_width-1
            y=1-2*(target_region.top+tar_quad.top+tar_quad.height/2)/self.scr.screen_height
            v=tan(radians(self.ver_fov/2)); h=v*self.scr.aspect_ratio
            final_yaw_deg=degrees(atan(x*h)); final_pit_deg=degrees(atan(y*v))

        # Calc angle in degrees starting at 0 deg at 12 o'clock and increasing clockwise
        # so 3 o'clock is +90° and 9 o'clock is -90°.
        final_roll_deg = 0.0
        if final_x_pct > 0.0:
            final_roll_deg = 90 - degrees(atan(radians(final_pit_deg)/radians(final_yaw_deg)))
        elif final_x_pct < 0.0:
            final_roll_deg = -90 - degrees(atan(radians(final_pit_deg)/radians(final_yaw_deg)))
        elif final_y_pct < 0.0:
            final_roll_deg = 180.0

        # Draw box around region
        if self.debug_overlay:
            border = 10  # border to prevent the box from interfering with future matches
            # Copy compass quad and offset to screen co-ords
            target_to_screen = copy(tar_quad)
            target_to_screen.offset(target_region.left, target_region.top)
            target_with_border = copy(target_to_screen)
            target_with_border.inflate(border, border)

            self.overlay.overlay_rect('target', (target_with_border.left, target_with_border.top), (target_with_border.right, target_with_border.bottom), (0, 255, 0), 2)
            self.overlay.overlay_floating_text('target', f'Tar: {max_val:5.2f} > {scr_reg.target_thresh}', target_with_border.left, target_with_border.top - 45, (0, 255, 0))
            self.overlay.overlay_floating_text('target_occ', f'TarOcc: {maxVal_occ:5.2f} > {scr_reg.target_occluded_thresh}', target_with_border.left, target_with_border.top - 25, (0, 255, 0))
            self.overlay.overlay_floating_text('target_rpy', f'r: {round(final_roll_deg, 2)} p: {round(final_pit_deg, 2)} y: {round(final_yaw_deg, 2)}', target_with_border.left, target_with_border.top , (0, 255, 0))
            self.overlay.overlay_paint()

        if self.cv_view:
            try:
                self.draw_match_rect(dst_image, sel_pt, (sel_pt[0]+tar_quad.width, sel_pt[1]+tar_quad.height), (0, 0, 255), 2)
                dim = (int(target_region.width/2), int(target_region.height/2))

                img = cv2.resize(dst_image, dim, interpolation=cv2.INTER_AREA)
                img = cv2.rectangle(img, (0, 0), (1000, 25), (0, 0, 0), -1)
                cv2.putText(img, f'{max_val:5.4f} > {scr_reg.target_thresh:5.2f}', (1, 10), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
                cv2.putText(img, f'p: {round(final_pit_deg, 4)} y: {round(final_yaw_deg, 4)}',
                            (1, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
                cv2.imshow('target', img)
                #cv2.moveWindow('target', self.cv_view_x, self.cv_view_y+425)
            except Exception as e:
                print("exception in getdest: "+str(e))
            cv2.waitKey(30)

        # must be > x to have solid hit, otherwise we are facing wrong way (empty circle)
        # Added max_val ==0 as ML gives any match > 0
        # if max_val == 0 and max_val < scr_reg.target_thresh and maxVal_occ < scr_reg.target_occluded_thresh:
        if max_val > 0.0 or maxVal_occ > 0.0:
            result = {'roll': round(final_roll_deg, 2), 'pit': round(final_pit_deg, 2), 'yaw': round(final_yaw_deg, 2), 'occ': occluded, 'confidence': max(max_val, maxVal_occ)}
        else:
            if self.debug_images:
                f = get_timestamped_filename('[get_target_offset] no_target_match', '', 'png')
                cv2.imwrite(f'{self.debug_image_folder}/{f}', dst_image_unfiltered)
            result = None

        return result

    def get_compass_target_offset(self) -> CompassTargetOffset | None:
        # Central guard covers compass alignment, target alignment, and every
        # fresh post-pulse observation made by EDShipControl.
        off = self._get_compass_target_offset_unchecked()
        guard = getattr(self, '_sc_approach_guard', None)
        if guard is not None:
            if off is None:
                guard.stop('station marker or compass missing')
            self._sc_guard_observe(off, moving=self.speed_demand not in ('Speed0', 'SCSpeed0'))
        return off

    def _get_compass_target_offset_unchecked(self) -> CompassTargetOffset | None:
        """
        Gets the Navigation and Target offsets and determines the best match between the two.
        @return: A TypedDict representing the compass and/or target information.
        """
        # Check Target and Compass
        nav_off1 = self.get_nav_offset(self.scrReg)
        tar_off1 = self.get_target_offset(self.scrReg)
        if nav_off1 and not tar_off1:
            # Compass detected and not target
            # Try to use the compass data if the target is not visible.
            # self.ap_ckb('log', 'Found Compass only for destination offset.')

            behind = nav_off1['z'] < 0
            result = {'roll': nav_off1['roll'], 'pit': nav_off1['pit'], 'yaw': nav_off1['yaw'],
                      'tar_occ': False, 'tar_behind': behind, 'used_nav': True, 'used_tar': False}
            return result

        elif tar_off1 and not nav_off1:
            # Target detected and not compass
            # self.ap_ckb('log', 'Found Target only for destination offset.')

            occ: bool = tar_off1['occ']
            behind = False
            result = {'roll': tar_off1['roll'], 'pit': tar_off1['pit'], 'yaw': tar_off1['yaw'],
                      'tar_occ': occ, 'tar_behind': behind, 'used_nav': False, 'used_tar': True}
            return result

        elif tar_off1 and nav_off1:
            # Target and Compass detected
            # self.ap_ckb('log', 'Found Compass and Target for destination offset.')

            # See what the error is between compass and target
            roll_err = abs(nav_off1['roll'] - tar_off1['roll'])
            pit_err = abs(nav_off1['pit'] - tar_off1['pit'])
            yaw_err = abs(nav_off1['yaw'] - tar_off1['yaw'])

            # Roll is not useful as a comparison because it goes wild when at p=0, y=0.
            if pit_err > 2.0 or yaw_err > 2.0:
                self.ap_ckb('log', f'Compass-Target error p: {round(pit_err, 2)}deg y: {round(yaw_err, 2)}deg')

            # Prefer target (will be more accurate). Maybe add some additional logic to this later.
            use_target = True
            if use_target:
                occ: bool = tar_off1['occ']
                behind = nav_off1['z'] < 0
                result = {'roll': tar_off1['roll'], 'pit': tar_off1['pit'], 'yaw': tar_off1['yaw'],
                          'tar_occ': occ, 'tar_behind': behind, 'used_nav': False, 'used_tar': True}
                return result
            else:
                result = {'roll': nav_off1['roll'], 'pit': nav_off1['pit'], 'yaw': nav_off1['yaw'],
                          'tar_occ': False, 'tar_behind': False, 'used_nav': True, 'used_tar': False}
                return result

        else:
            # Neither Target nor Compass detected
            self.ap_ckb('log', 'Found neither Compass nor Target for destination offset.')
            return None

    def sc_disengage_label_up(self, scr_reg) -> bool:
        """ look for messages like "PRESS [J] TO DISENGAGE" or "SUPERCRUISE OVERCHARGE ACTIVE",
         if in this region then return true.
        The aim of this function is to return that a message is there, and then use OCR to determine
        what the message is. This will only use the high CPU usage OCR when necessary."""
        dis_image, (minVal, maxVal, minLoc, maxLoc), match = scr_reg.match_template_in_region('disengage', 'disengage')

        pt = maxLoc

        width = scr_reg.templates.template['disengage']['width']
        height = scr_reg.templates.template['disengage']['height']

        # # Draw box around region
        # reg_rect = scr_reg.reg['disengage']['rect']
        # if self.debug_overlay:
        #     abs_rect = [pt[0] + reg_rect[0], pt[1] + reg_rect[1], pt[0] + reg_rect[0] + width, pt[1] + reg_rect[1] + height]
        #     self.overlay.overlay_rect1('sc_disengage_label_up', abs_rect, (0, 255, 0), 2)
        #     self.overlay.overlay_floating_text('sc_disengage_label_up', f'Match: {maxVal:5.4f} > {scr_reg.disengage_thresh}', abs_rect[0], abs_rect[1] - 25, (0, 255, 0))
        #     self.overlay.overlay_paint()

        if self.cv_view:
            self.draw_match_rect(dis_image, pt, (pt[0] + width, pt[1] + height), (0,255,0), 2)
            dis_image = cv2.rectangle(dis_image, (0, 0), (1000, 25), (0, 0, 0), -1)
            cv2.putText(dis_image, f'{maxVal:5.4f} > {scr_reg.disengage_thresh}', (1, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow('sc_disengage_label_up', dis_image)
            cv2.moveWindow('sc_disengage_label_up', self.cv_view_x-460,self.cv_view_y+575)
            cv2.waitKey(1)

        if maxVal > scr_reg.disengage_thresh:
            return True
        else:
            return False

    def sc_disengage(self, scr_reg) -> bool:
        """ DEPRECATED - Replaced with 'sc_disengage_label_up' and 'sc_disengage_active' using OCR.
        look for the "PRESS [J] TO DISENGAGE" image, if in this region then return true
        """
        dis_image, (minVal, maxVal, minLoc, maxLoc), match = scr_reg.match_template_in_region('disengage', 'disengage')

        pt = maxLoc

        width = scr_reg.templates.template['disengage']['width']
        height = scr_reg.templates.template['disengage']['height']

        # Draw box around region
        if self.debug_overlay:
            abs_rect = scr_reg.reg['disengage']['rect']
            self.overlay.overlay_rect1('sc_disengage', abs_rect, (0, 255, 0), 2)
            self.overlay.overlay_floating_text('sc_disengage', f'Dis: {maxVal:5.4f} > {scr_reg.disengage_thresh}', abs_rect[0], abs_rect[1] - 25, (0, 255, 0))
            self.overlay.overlay_paint()

        if self.cv_view:
            self.draw_match_rect(dis_image, pt, (pt[0] + width, pt[1] + height), (0, 255, 0), 2)
            dis_image = cv2.rectangle(dis_image, (0, 0), (1000, 25), (0, 0, 0), -1)
            cv2.putText(dis_image, f'{maxVal:5.4f} > {scr_reg.disengage_thresh}', (1, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow('disengage', dis_image)
            cv2.moveWindow('disengage', self.cv_view_x-460, self.cv_view_y+575)
            cv2.waitKey(1)

        if maxVal > scr_reg.disengage_thresh:
            # logger.info("'PRESS [] TO DISENGAGE' detected. Disengaging Supercruise")
            # self.ap_ckb('log+vce', "Disengaging Supercruise")
            return True
        else:
            return False

    def sc_disengage_ocr(self, scr_reg) -> bool:
        """ look for the "SUPERCRUISE OVERCHARGE ACTIVE" text using OCR, if in this region then return true. """
        guarded_scope = getattr(self, '_sc_approach_scope', False)
        # Do we have cockpit view? If not, return
        if self.status.get_gui_focus() != GuiFocusNoFocus:
            return False

        image = self.scr.get_screen_region(scr_reg.reg['disengage']['rect'])
        # TODO delete this line when COLOR_RGB2BGR is removed from get_screen()
        image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        mask = scr_reg.capture_region_filtered(self.scr, 'disengage')
        masked_image = cv2.bitwise_and(image, image, mask=mask)
        image = masked_image

        start_time = None
        if self.debug_overlay:
            start_time = time.time()

        # OCR the selected item
        sim_match = 0.35  # Similarity match 0.0 - 1.0 for 0% - 100%)
        sim = 0.0
        ocr_textlist = self.ocr.image_simple_ocr(image, 'disengage')
        if ocr_textlist is not None:
            sim = self.ocr.string_similarity(self.locale["PRESS_TO_DISENGAGE_MSG"], str(ocr_textlist))
            logger.info(f"Disengage similarity with {str(ocr_textlist)} is {sim}")

        if sim > sim_match:
            # The SC approach owner, not the OCR monitor, may act on a
            # disengage observation. Require a stronger similarity there.
            if guarded_scope or getattr(self, '_sc_approach_scope', False):
                return sim >= .75
            self.ap_ckb('log+vce', 'Disengage Supercruise')
            self.keys.send('HyperSuperCombination')

        # Draw box around region
        if self.debug_overlay:
            elapsed_time = time.time() - start_time
            abs_rect = scr_reg.reg['disengage']['rect']
            self.overlay.overlay_rect1('sc_disengage_active', abs_rect, (0, 255, 0), 2)
            self.overlay.overlay_floating_text('sc_disengage_active', f'Diseng: {str(ocr_textlist)} ({round(elapsed_time, 4)} Secs)', abs_rect[0], abs_rect[1] - 25, (0, 255, 0))
            self.overlay.overlay_paint()

        if self.cv_view:
            image = cv2.rectangle(image, (0, 0), (1000, 30), (0, 0, 0), -1)
            cv2.putText(image, f'Text: {str(ocr_textlist)}', (1, 10), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.putText(image, f'Similarity: {sim:5.4f} > {sim_match}', (1, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow('disengage2', image)
            cv2.moveWindow('disengage2', self.cv_view_x - 460, self.cv_view_y + 650)
            cv2.waitKey(30)

        if sim > sim_match:
            return True

        return False

    def start_sco_monitoring(self):
        """ Start Supercruise Overcharge Monitoring. This starts a parallel thread used to detect SCO
        until stop_sco_monitoring if called. """
        self._sc_sco_active_loop_enable = True

        if self._sc_sco_active_loop_thread is None or not self._sc_sco_active_loop_thread.is_alive():
            self._sc_sco_active_loop_thread = threading.Thread(target=self._sc_sco_active_loop, daemon=True)
            self._sc_sco_active_loop_thread.start()

    def stop_sco_monitoring(self):
        """ Stop Supercruise Overcharge Monitoring. """
        self._sc_sco_active_loop_enable = False

    def _sc_sco_active_loop(self):
        """ A loop to determine is Supercruise Overcharge is active.
        This runs on a separate thread monitoring the status in the background. """
        while self._sc_sco_active_loop_enable:
            # deactivate if not in SC
            if not self.status.get_flag(FlagsSupercruise):
                self.stop_sco_monitoring()
                break

            start_time = time.time()

            # Try to determine if the disengage/sco text is there
            sc_sco_is_active_ls = self.sc_sco_is_active

            # Check if SCO active in flags
            self.sc_sco_is_active = self.status.get_flag2(Flags2FsdScoActive)

            if self.sc_sco_is_active and not sc_sco_is_active_ls:
                self.ap_ckb('log+vce', "Supercruise Overcharge activated")
            if sc_sco_is_active_ls and not self.sc_sco_is_active:
                self.ap_ckb('log+vce', "Supercruise Overcharge deactivated")

            # Protection if SCO is active
            if self.sc_sco_is_active:
                if self.status.get_flag(FlagsOverHeating):
                    logger.info("SCO Aborting, overheating")
                    self.ap_ckb('log+vce', "SCO Aborting, overheating")
                    self.keys.send('UseBoostJuice')
                elif self.status.get_flag(FlagsLowFuel):
                    logger.info("SCO Aborting, < 25% fuel")
                    self.ap_ckb('log+vce', "SCO Aborting, < 25% fuel")
                    self.keys.send('UseBoostJuice')
                elif self.jn.ship_state()['fuel_percent'] < self.config['FuelThreasholdAbortAP']:
                    logger.info("SCO Aborting, < users low fuel threshold")
                    self.ap_ckb('log+vce', "SCO Aborting, < users low fuel threshold")
                    self.keys.send('UseBoostJuice')

            # Check SC Disengage, but only when not in SC Overcharge
            if not self.sc_sco_is_active:
                # Enable one or the other!
                # self._sc_disengage_active = self.sc_disengage(self.scrReg)

                # if self.sc_disengage_label_up(scr_reg):
                # If active, latch active flag and let it be reset when out of SC
                if not self._sc_disengage_active:
                    detected = self.sc_disengage_ocr(self.scrReg)
                    if self._sc_sco_active_loop_enable:
                        self._sc_disengage_active = detected
            # else:
            #     self._sc_disengage_active = False

            # Sleep upto 1 sec max. If OCR takes > 1 sec, there will be no delay
            elapsed_time = time.time() - start_time
            if elapsed_time < 1.0:
                sleep(1.0 - elapsed_time)

        # Reset disengage latch, in case it was latched.
        self._sc_disengage_active = False

    def undock(self):
        """ Performs menu action to undock from Station """
        # Go to cockpit view
        self.ship_control.goto_cockpit_view()

        # Now we are on initial menu, we go up to top (which is Refuel)
        self.keys.send('UI_Up', repeat=3)

        # down to Auto Undock and Select it...
        self.keys.send('UI_Down')
        self.keys.send('UI_Down')
        self.keys.send('UI_Select')
        self.set_throttle_0(repeat=2)

        # Performs left menu ops to request docking

    def request_docking(self):
        """ Request docking from Nav Panel. """
        self.nav_panel.request_docking()

    def dock(self):
        """Guarded exact station docking; unverified profile is a handoff, never a guess."""
        from night_native_docking_runtime import run_native_dock
        from night_docking_guard import DockingStop
        try:
            run_native_dock(self)
        except DockingStop as error:
            self.ap_ckb('log', 'Docking handoff: ' + str(error))
            logger.warning('Docking handoff: %s', error)
            raise
        self.ap_ckb('log+vce', 'Docking confirmed by journal and Status')
        # Legacy menu presses were not service receipts. The separately
        # audited service stage may now qualify refuel/repair/rearm.
        self._station_services_pending = True
        self.ap_ckb('log', 'Station services pending independent confirmation')

    def is_sun_dead_ahead(self, scr_reg):
        return scr_reg.sun_percent(scr_reg.screen) > 5

    def sun_avoid(self, scr_reg, scooping: bool):
        """ Use to orient the ship to not be pointing right at the Sun
        Checks brightness in the region in front of us, if brightness exceeds a threshold
        then will pitch up until below threshold.
        @param scooping: Are we scooping this star?
        @param scr_reg:
        @return:
        """
        logger.debug('align= avoid sun')

        sleep(0.5)

        # close to core the 'sky' is very bright with close stars, if we are pitch due to a non-scoopable star
        #  which is dull red, the star field is 'brighter' than the sun, so our sun avoidance could pitch up
        #  endlessly. So we will have a fail_safe_timeout to kick us out of pitch up if we've pitch past 110 degrees,
        #  but we'll add 3 more second for pad in case the user has a higher pitch rate than the vehicle can do
        fail_safe_timeout = (120/self.pitchrate)+3
        starttime = time.time()

        # if sun in front of us, then keep pitching up until it is below us
        while self.is_sun_dead_ahead(scr_reg):
            self.keys.send('PitchUpButton', state=1)

            # check if we are being interdicted
            interdicted = self.interdiction_check()
            if interdicted:
                # Continue journey after interdiction
                self.set_throttle_0()

            # if we are pitching more than N seconds break, may be in high density area star area (close to core)
            if (time.time()-starttime) > fail_safe_timeout:
                logger.debug('sun avoid failsafe timeout')
                print("sun avoid failsafe timeout")
                break

        sleep(0.35)                 # up slightly so not to overheat when scooping
        # Some ships heat up too much and need pitch up a little further
        if self.sunpitchuptime > 0.0:
            sleep(self.sunpitchuptime)
        self.keys.send('PitchUpButton', state=0)

        # Some ships run cool so need to pitch down a little if we are scooping
        if scooping and self.sunpitchuptime < 0.0:
            self.keys.send('PitchDownButton', state=1)
            sleep(-1.0 * self.sunpitchuptime)
            self.keys.send('PitchDownButton', state=0)

    def compass_align(self, scr_reg) -> bool:
        """ Use the compass to find the nav point position when in SC or in space.  Will then perform rotation and
        pitching to put the nav point in the middle of the compass, i.e. target right in front of us.
        @return: True if aligned, else False.
        """
        if not self._is_in_supercruise_or_space():
            logger.error('align=err1, nav_align not in super or space')
            raise Exception('nav_align not in super or space')

        self.ap_ckb('log+vce', 'Compass Align')

        # try multiple times to get aligned.  If the sun is shining on console, this it will be hard to match
        # the vehicle should be positioned with the sun below us via the sun_avoid() routine after a jump
        for ii in range(self.config['NavAlignTries']):
            off = self.get_compass_target_offset()
            if off is None:
                self.ap_ckb('log', 'Unable to detect compass. Rolling to new position.')
                # Try rolling if star glare is obscuring the compass
                self.ship_control.roll_clockwise_anticlockwise(90)
                continue

            logger.debug(f"Compass position: yaw: {str(off['yaw'])} pit: {str(off['pit'])}")

            # Reduce the closeness as we are using the target instead of compass
            close = 3.0  # in degrees

            # Check if we are close enough already
            if abs(off['yaw']) < close and abs(off['pit']) < close:
                self.ap_ckb('log', 'Compass Align complete')
                return True

            # Increase the closeness as we are using the compass only
            close = 30.0  # in degrees

            # Roll if the nav point is not directly behind us, or in front of us.
            if ((((-180 + close) < off['yaw'] < (0 - close)) or
                 ((0 + close) < off['yaw'] < (180 - close))) and
                    (((-180 + close) < off['pit'] < (0 - close)) or
                     ((0 + close) < off['pit'] < (180 - close)))):

                # Increase the closeness as we are using the compass only
                close = 8.0  # in degrees

                for i in range(20):
                    # Calc roll time based on nav point location
                    if off is None:
                        self.ap_ckb('log', 'Unable to detect compass.')
                        continue
                    if abs(off['roll']) > close and (180 - abs(off['roll']) > close):
                        # Clear the overlays before moving
                        if self.debug_overlay:
                            self.overlay.overlay_remove_rect('compass')
                            self.overlay.overlay_remove_floating_text('compass')
                            self.overlay.overlay_remove_floating_text('nav')
                            self.overlay.overlay_remove_floating_text('nav_beh')
                            self.overlay.overlay_remove_floating_text('compass_rpy')
                            self.overlay.overlay_paint()

                        off = self.ship_control.roll_clockwise_anticlockwise(off['roll'], auto_tune=self.auto_tune_rpy, cur_deg=off['roll'], prior_observation=off)
                    else:
                        break

            # Reduce the closeness as we are using the target instead of compass
            close = 3.0  # in degrees

            for i in range(20):
                # Calc pitch time based on nav point location
                if off is None:
                    self.ap_ckb('log', 'Unable to detect compass.')
                    continue
                if abs(off['pit']) > close:
                    # Clear the overlays before moving
                    if self.debug_overlay:
                        self.overlay.overlay_remove_rect('compass')
                        self.overlay.overlay_remove_floating_text('compass')
                        self.overlay.overlay_remove_floating_text('nav')
                        self.overlay.overlay_remove_floating_text('nav_beh')
                        self.overlay.overlay_remove_floating_text('compass_rpy')
                        self.overlay.overlay_paint()

                    off = self.ship_control.pitch_up_down(off['pit'], auto_tune=self.auto_tune_rpy, cur_deg=off['pit'], prior_observation=off)
                else:
                    break

            for i in range(20):
                # Calc yaw time based on nav point location
                if off is None:
                    self.ap_ckb('log', 'Unable to detect compass.')
                    continue
                if abs(off['yaw']) > close:
                    # Clear the overlays before moving
                    if self.debug_overlay:
                        self.overlay.overlay_remove_rect('compass')
                        self.overlay.overlay_remove_floating_text('compass')
                        self.overlay.overlay_remove_floating_text('nav')
                        self.overlay.overlay_remove_floating_text('nav_beh')
                        self.overlay.overlay_remove_floating_text('compass_rpy')
                        self.overlay.overlay_paint()

                    off = self.ship_control.yaw_right_left(off['yaw'], auto_tune=self.auto_tune_rpy, cur_deg=off['yaw'], prior_observation=off)
                else:
                    break

            sleep(.1)
            if off is not None:
                logger.debug(f"Compass position: yaw: {str(off['yaw'])} pit: {str(off['pit'])}")

        # Not aligned
        self.ap_ckb('log+vce', 'Compass Align failed - exhausted all retries')
        return False

    def _is_in_supercruise_or_space(self) -> bool:
        """Check if the ship is in supercruise or normal space using both journal state and status.json flags.
        The status.json flags update faster than the journal reader, so we check both to avoid race conditions.
        @return: True if in SC or Space, else False.
        """
        jn_status = self.jn.ship_state()['status']
        if jn_status == 'in_supercruise' or jn_status == 'in_space':
            return True
        if self.status.get_flag(FlagsSupercruise):
            return True
        if (not self.status.get_flag(FlagsDocked) and not self.status.get_flag(FlagsLanded)
                and not self.status.get_flag(FlagsFsdJump) and not self.status.get_flag(FlagsFsdCharging)):
            return True
        return False

    def realtime_align(self, scr_reg) -> bool:
        """Bound the game-HUD alignment attempt; never start the FSD itself."""
        def clear_type9_gate():
            state=getattr(getattr(self,'_rt_models',None),'__dict__',None)
            if isinstance(state,dict) and '_type9_sc_candidate_enabled' in state:
                state['_type9_sc_candidate_enabled']=False
        clear_type9_gate()
        import win32gui
        import time as clock
        from concurrent.futures import ThreadPoolExecutor
        from EDAP_data import (FlagsDocked, FlagsLanded, FlagsFsdCharging, FlagsFsdJump,
                               FlagsIsInDanger, FlagsBeingInterdicted, FlagsOverHeating,
                               FlagsFlightAssistOff, FlagsInMainShip)
        h=win32gui.FindWindow(None, 'Elite - Dangerous (CLIENT)')
        def identity():
            data=self.status.get_cleaned_data()
            return (data.get('Destination_System'), data.get('Destination_Body'),data.get('Destination_Name'))
        original=identity()
        self._rt_last_alignment=None
        self._rt_last_abort=None
        self._rt_native_sca_handoff=False
        station_guard_failure=None
        release_probe=None  # telemetry only; never permits input
        local_station=type(original[1]) is int and original[1]>0
        local_proof=None;local_directory=None
        if local_station:
            if getattr(self,'_rt_cli_mode',None)!='align' or not self.config.get('RealtimeAlignment') or not self.config.get('RealtimeAlignmentTestOnly',True):
                self.ap_ckb('log','Local station alignment requires explicit test-only CLI align')
                return False
            from pathlib import Path
            from station_align_evidence import verify_local_station_target, station_status_state, station_handoff_probe
            from trade_snapshot_adapter import Rejected
            local_directory=Path(self.jn.current_log).parent
            selected={'System':original[0],'Body':original[1],'Name':original[2]}
            prior=getattr(self,'_rt_cli_station_proof',None)
            if prior is None or prior.identity!=original:
                self.ap_ckb('log','Local station alignment: CLI journal proof missing or changed')
                return False
            from historical_station_evidence import HistoricalStationProof,revalidate_historical_station_target
            try:
                fg=win32gui.GetForegroundWindow()
                if isinstance(prior,HistoricalStationProof):
                    local_proof=revalidate_historical_station_target(local_directory,selected,prior,foreground=bool(h and fg==h),game_hwnd=h,foreground_hwnd=fg)
                else:local_proof=verify_local_station_target(local_directory,selected,foreground=bool(h and fg==h))
            except (Rejected,OSError,ValueError,TypeError) as exc:
                self.ap_ckb('log','Local station alignment unverified: '+str(exc))
                return False
            if local_proof!=prior:
                self.ap_ckb('log','Local station journal proof changed before execution')
                return False
        blocked=FlagsDocked|FlagsLanded|FlagsFsdCharging|FlagsFsdJump|FlagsIsInDanger|FlagsBeingInterdicted|FlagsOverHeating|FlagsFlightAssistOff
        def local_active():
            return bool(h and win32gui.GetForegroundWindow()==h and self.fsd_assist_enabled and getattr(self,'_rt_cli_mode',None)=='align' and self.config.get('RealtimeAlignmentTestOnly',True))
        def finish_station(reason,leases=None,verified_alignment=False):
            nonlocal release_probe
            # This path only reads after the steering lease is closed. No
            # reacquire, throttle command, SCA toggle, or blind steering.
            if not local_station:return False
            if leases is not None:leases.close()
            # A torn Status during the final lease can precede native SCA activation
            # by several seconds. Only post-release observation is permitted.
            delayed=leases is not None and (verified_alignment or (station_guard_failure is not None and station_guard_failure.kind=='transient'))
            probe_started=clock.monotonic()
            result=station_handoff_probe(local_directory,local_proof,foreground=local_active,
                                         max_wait=4.0 if delayed else .25,await_activation=delayed)
            if delayed:
                release_probe={'reason':station_guard_failure.reason if station_guard_failure is not None else reason,
                               'kind':result.kind,'detail':result.reason,'elapsed':clock.monotonic()-probe_started}
            if result.kind=='native_sca_handoff' and local_active():
                self._rt_native_sca_handoff=True
                self.ap_ckb('log','Local station: native_sca_handoff (exact target; steering released)')
                return True
            if verified_alignment and result.kind=='align' and local_active():return True
            prior_reason=station_guard_failure.reason if station_guard_failure is not None else reason
            self.ap_ckb('log',f'Local station alignment stopped: {prior_reason}; after release: {result.kind} {result.reason}; no automatic retry')
            return False
        def context_ok():
            nonlocal station_guard_failure
            if not h or win32gui.GetForegroundWindow()!=h or not self.fsd_assist_enabled:
                return False
            if local_station:
                state=station_status_state(local_directory,local_proof,foreground=local_active())
                if state.kind!='align':
                    station_guard_failure=state
                    return False
                # Local guard already validated the fresh exact target and every
                # required flag in one raw snapshot; avoid a second cached-racy
                # parser read while the key watchdog owns leases.
                return True
            data=self.status.get_cleaned_data()
            flags=data.get('Flags',0)
            return bool(flags & FlagsInMainShip) and not flags & blocked and data.get('GuiFocus')==0 and identity()==original and bool(original[2])
        if not context_ok():
            self.ap_ckb('log','Realtime alignment: unsuitable game state')
            return finish_station('pre-throttle guard') if local_station else False
        self.set_throttle_0()
        if not context_ok():
            return finish_station('post-zero-throttle guard') if local_station else False
        if not hasattr(self,'_rt_models'):
            self._rt_models=RapidMachLearn()
        smooth=self.config.get("RealtimeSmooth",False)
        dual=self.config.get("RealtimeDualAxis",False)
        tolerance=float(self.config.get("RealtimeTolerance",1.0))
        profile=None; loaded_calibration=None; prior_rates=None; aligned=False
        if smooth:
            from alignment_calibration_store import profile_key, load_calibration, save_calibration
            from pathlib import Path
            jn=getattr(self,'jn',None)
            if jn is not None:
                ship=jn.ship_state(); status=self.status.get_cleaned_data()
                profile=profile_key(ship,status)
                prior_rates={}
                # Prefer the game's configured per-ship zero-throttle curve;
                # if unavailable, use EDAP's existing per-ship pitch/yaw defaults.
                curves=getattr(self,'current_ship_cfg',None) or {}
                mode='SCSpeed0' if status.get('Flags',0)&16 else 'Speed0'
                for axis,attribute in (('pitch','pitchrate'),('yaw','yawrate')):
                    axis_curve=curves.get(mode,{}).get(axis.title()+'Rate',{})
                    value=axis_curve.get('30.0',getattr(self,attribute,None))
                    if isinstance(value,(int,float)) and math.isfinite(value) and 1<=value<=100:
                        prior_rates[axis]=float(value)
                if profile:
                    cache_path=Path(__file__).resolve().parent/'configs'/'alignment-calibration.json'
                    loaded_calibration=load_calibration(cache_path,profile)
                    self.ap_ckb('log',f'Realtime calibration: {"learned profile" if loaded_calibration else "ship defaults"}; prior={prior_rates}')
        enable_roll=bool(self.keys.keys.get('RollLeftButton') and self.keys.keys.get('RollRightButton'))
        planner=SmoothAlignmentLab(max_bad_frames=12,enter=tolerance,exit=tolerance*.65,calibration=loaded_calibration,prior_rates=prior_rates,enable_roll=enable_roll) if smooth else (DualAlignmentLab if dual else AlignmentLab)(max_bad_frames=12)
        leased=KeyLeases(self.keys,context_ok if local_station else lambda: bool(h and win32gui.GetForegroundWindow()==h and self.fsd_assist_enabled)) if smooth else None
        manager=LeaseWatchdog(leased) if smooth else nullcontext()
        self.ap_ckb('log','Realtime alignment start (bounded pulses)')
        deadline=clock.monotonic()+70
        # Both ONNX sessions use the identical immutable captured frame. They
        # are independent and can run concurrently in the normal non-debug mode.
        parallel=bool(smooth and getattr(self._rt_models,'sessions',None) and not getattr(self,'debug_overlay',False) and not getattr(self,'debug_images',False))
        work=ThreadPoolExecutor(max_workers=2,thread_name_prefix='edap-hud') if parallel else nullcontext(None)
        # Exact client-only crop, not a desktop/monitor fallback; keep the
        # whole-coordinate canvas expected by the existing geometry methods.
        region_mode=parallel
        capture_manager=nullcontext(None)
        need_target=False
        type9_sc_candidate=False
        if region_mode:
            import mss
            import numpy as np
            from game_hud_diagnostic import windows_reader,CaptureError
            from compass_realtime_crop import expanded_compass_rect
            from realtime_region_capture import capture_canvas,rectangle_union,target_outside_influence
            shape=(int(self.scr.screen_height),int(self.scr.screen_width))
            origin=(int(self.scr.screen_left),int(self.scr.screen_top))
            compass_rect=tuple(expanded_compass_rect(scr_reg.reg['compass']['rect'],(*shape,4)))
            target_rect=tuple(int(x) for x in scr_reg.reg['target']['rect'])
            union=rectangle_union(compass_rect,target_rect)
            capture_manager=mss.mss()
            # A different ship or cockpit must not inherit the previous ring.
            # Same verified motion/layout identity may retain *ROI only* as
            # a search hint; marker and ring still require same-frame proof.
            hud_id=None
            try:
                from live_hud_profile import resolve_profile
                from pathlib import Path
                graphics=Path.home()/'AppData'/'Local'/'Frontier Developments'/'Elite Dangerous'/'Options'/'Graphics'
                hud_id=resolve_profile(Path(self.jn.current_log).parent,graphics,shape)
            except Exception as exc:
                logger.debug(f'No additional calibrated HUD detector enabled: {exc}')
            key=(profile,hud_id,shape,origin,compass_rect,target_rect,self.ver_fov)
            if profile is None or getattr(self._rt_models,'_rt_profile_key',None)!=key:
                if hasattr(self._rt_models,'_compass_roi'):del self._rt_models._compass_roi
            self._rt_models._rt_profile_key=key
            self._rt_models._hud_profile_id=hud_id
            self._rt_models._hud_crop_rect=compass_rect
            # Never use the current Type9 recovery for normal-flight jumps.
            # Local station context_ok proves strict fresh exact-target SC.
            from type9_current_verified_ring_candidate import TYPE9_CURRENT_PROFILE,TYPE9_COMPASS_CROP
            type9_sc_candidate=bool(local_station and hud_id==TYPE9_CURRENT_PROFILE
                                    and compass_rect==TYPE9_COMPASS_CROP)
            logger.debug(f'Realtime HUD calibrated profile: {hud_id}')
        count=0
        try:
            with manager,work as pool,capture_manager as stream:
                while clock.monotonic()<deadline and context_ok():
                    start=clock.monotonic();count+=1
                    # The while condition just revalidated the station SC context.
                    if type9_sc_candidate:
                        state=getattr(self._rt_models,'__dict__',None)
                        if isinstance(state,dict):
                            state['_type9_sc_candidate_enabled']=True
                    target_captured=True
                    if region_mode:
                        target_captured=need_target
                        requested=union if target_captured else compass_rect
                        try:
                            frame,start=capture_canvas(windows_reader,lambda box:np.array(stream.grab(box)),
                                hwnd=h,shape=shape,origin=origin,rect=requested)
                        except CaptureError as exc:
                            self.ap_ckb('log','Realtime HUD capture rejected: '+str(exc))
                            return finish_station('capture guard rejected',leased) if local_station else False
                    else:
                        frame=self.scr.get_screen_full()
                    captured=clock.monotonic()
                    nav=None;target=None;nav_ms=target_ms=0.
                    if frame is not None and frame.size:
                        def timed(fn,*args,**kwargs):
                            tick=clock.monotonic();result=fn(*args,**kwargs)
                            return result,(clock.monotonic()-tick)*1000
                        if pool is not None and target_captured:
                            nf=pool.submit(timed,self.get_nav_offset,scr_reg,provider=self._rt_models,frame=frame)
                            tf=pool.submit(timed,self.get_target_offset,scr_reg,True,provider=self._rt_models,frame=frame)
                            nav,nav_ms=nf.result();candidate,target_ms=tf.result()
                            target=candidate if nav and nav['z']>0 else None
                        else:
                            nav,nav_ms=timed(self.get_nav_offset,scr_reg,provider=self._rt_models,frame=frame)
                            if target_captured and nav and nav['z']>0:
                                target,target_ms=timed(self.get_target_offset,scr_reg,True,provider=self._rt_models,frame=frame)
                    if region_mode:
                        # Only skip target if current compass geometry proves
                        # that no target within its crop can affect the decision.
                        # If this frame omitted a needed target, release keys
                        # immediately and get one fresh paired frame; never
                        # fabricate or reuse target evidence.
                        far=target_outside_influence(nav,target_rect,shape[1],shape[0],self.ver_fov,self.scr.aspect_ratio)
                        # No target can influence a missing compass observation.
                        # Keep the next capture narrow and enter the ordinary
                        # invalid-frame planner path (including its age/bad limit).
                        need_target=nav is not None and not far
                        if not target_captured and need_target:
                            d=planner.hold_for_target(clock.monotonic())
                            if not leased.update([]) or d.status=='abort':
                                return finish_station('target ROI changed',leased) if local_station else False
                            self.ap_ckb('log',f'Realtime HUD: target region required, compass={nav}, capture_ms={(captured-start)*1000:.1f}, nav_ms={nav_ms:.1f}')
                            continue
                    if count<=3 or clock.monotonic()-start>.25 or nav is None:
                        logger.debug(f'Realtime HUD timing: shape={getattr(frame,"shape",None)}, region={requested if region_mode else "full"}, capture_ms={(captured-start)*1000:.1f}, nav_ms={nav_ms:.1f}, target_ms={target_ms:.1f}, total_ms={(clock.monotonic()-start)*1000:.1f}, nav={nav}, target={target}')
                    n=Marker(nav['pit'],nav['yaw'],nav['confidence'],nav['z']<0) if nav else None
                    t=Marker(target['pit'],target['yaw'],target['confidence'],occluded=target['occ']) if target else None
                    valid_context=context_ok()
                    args=dict(age=clock.monotonic()-start,confirmed_context=valid_context,require_target=True)
                    if smooth:args['observed_at']=start
                    d=planner.step(n,t,**args)
                    if d.status=='aligned':
                        if local_station and not finish_station('alignment verified',leased,verified_alignment=True):return False
                        if self._rt_native_sca_handoff:return True
                        self.ap_ckb('log','Realtime alignment complete')
                        aligned=True
                        self._rt_last_alignment=(clock.monotonic(),original,n,t)
                        return True
                    if d.status=='abort':
                        self._rt_last_abort=(clock.monotonic(),d.source,n,t)
                        self.ap_ckb('log',f'Realtime alignment aborted: {d.source}')
                        return finish_station('planner abort: '+d.source,leased) if local_station else False
                    if d.status=='hold' and planner.bad in (1,6):
                        self.ap_ckb('log',f'Realtime alignment waiting: {d.source}, compass={n}, target={t}')
                    if smooth:
                        if not leased.update(d.pulses if d.status=='pulse' else []):
                            self.ap_ckb('log','Realtime smooth: lease stopped')
                            return finish_station('lease stopped',leased) if local_station else False
                        if d.status=='pulse' and planner.steps%4==1:
                            self.ap_ckb('log',f'Realtime smooth: {d.source}, leases={d.pulses}; compass={n}; target={t}; rates={planner.rate}; tau={planner.tau}')
                        clock.sleep(max(.025,.10-(clock.monotonic()-start)))
                        continue
                    if d.status=='pulse':
                        if not context_ok():
                            return finish_station('pulse guard') if local_station else False
                        if dual:
                            self.ap_ckb('log',f'Realtime dual: {d.source}, pulses={d.pulses}; compass={n}; target={t}')
                            if not apply_pulses(self.keys,d.pulses,context_ok):
                                self.ap_ckb('log','Realtime dual: stopped before or during pulse')
                                return finish_station('dual pulse stopped') if local_station else False
                            clock.sleep(max(.025,.10-(clock.monotonic()-start)))
                            continue
                        key={('pitch',1):'PitchUpButton',('pitch',-1):'PitchDownButton',('yaw',1):'YawRightButton',('yaw',-1):'YawLeftButton'}[(d.axis,d.sign)]
                        self.ap_ckb('log',f'Realtime alignment: {d.source}, {d.axis}, {d.duration:.2f}s; compass={n}; target={t}')
                        try:
                            self.keys.send(key,hold=d.duration,repeat=1,repeat_delay=.005)
                        finally:
                            self.keys.send(key,state=0,repeat_delay=.005)
                    clock.sleep(max(.025,.10-(clock.monotonic()-start)))
                # A guard denial in the while condition has the same terminal
                # semantics as a denial in leased.update(). Finish while the
                # old lease object is still in scope so it is closed first;
                # __exit__ then joins watchdog before telemetry finally.
                if local_station:return finish_station('deadline or guard changed',leased)
        finally:
            clear_type9_gate()
            # This finally follows LeaseWatchdog.__exit__. Never infer a join
            # from log text or assume closure when the watchdog is still alive.
            if local_station and smooth and release_probe is not None:
                try:
                    from station_release_telemetry_candidate import snapshot_release
                    self._rt_cli_release_telemetry=snapshot_release(manager,
                        run_id=getattr(self,'_rt_cli_run_id',None),destination=original,window=h,
                        probe=release_probe,now_mono=clock.monotonic(),now_wall=clock.time())
                except Exception:
                    self._rt_cli_release_telemetry=None  # diagnostics never alter gameplay
            if smooth and profile and aligned:
                try:
                    current_status=getattr(self.status,'current_data',None)
                    current_ship=getattr(self.jn,'ship',None)
                    learned=planner.export_calibration()
                    axes=learned.get('axes',{})
                    confirmed=any(v.get('rate_samples',0)>=2 or v.get('tau_samples',0)>=2 for v in axes.values())
                    if confirmed and profile_key(current_ship,current_status)==profile and learned!=loaded_calibration:
                        if save_calibration(cache_path,profile,learned):
                            self.ap_ckb('log',f'Realtime calibration updated: {learned}')
                except Exception as exc:
                    self.ap_ckb('log',f'Realtime calibration cache not saved: {exc}')
        self.ap_ckb('log','Realtime alignment stopped (deadline or context change)')
        return finish_station('deadline or guard changed') if local_station else False

    def gated_jump_test(self, scr_reg):
        """One supervised, exact-journal hyperspace test in Elite Dangerous."""
        import win32gui
        import time as clock
        from pathlib import Path
        from jump_validation_lab import JumpGate
        from jump_runtime_adapter import JumpEvidenceAdapter, resolve_fuel_bound
        from gated_jump_sequence import run_one_jump
        from multi_jump_sequence import select_remaining_route, normalize_route_evidence, validate_unarmed_batch
        h=win32gui.FindWindow(None,'Elite - Dangerous (CLIENT)')
        def active():return bool(h and win32gui.GetForegroundWindow()==h and self.fsd_assist_enabled and not self.keys.activate_window)
        def say(msg):self.ap_ckb('log',msg)
        def press(name):
            if not active():raise EDAP_Interrupt()
            binding=self.keys.keys.get(name)
            if not binding or binding.get('mods') or binding.get('hold'):raise ValueError('unsupported direct game binding '+name)
            try:self.keys.send(name,hold=.10,repeat=1,repeat_delay=.005)
            finally:self.keys.send(name,state=0,repeat_delay=.005)
        if not active():raise ValueError('foreground or local game control not ready')
        directory=Path(self.jn.current_log).parent
        adapter=JumpEvidenceAdapter(directory);adapter.initialize()
        first_raw=adapter.poll(foreground=active())
        plan=select_remaining_route(first_raw,requested_hops=1)
        bound=resolve_fuel_bound(first_raw.loadout)
        gate=JumpGate(plan.remaining,max_fuel_per_jump=bound.value)
        first=normalize_route_evidence(plan,first_raw,gate);obs=first.observation
        fault=gate._basic(obs,pre=True)
        if not first.ready_baseline or fault or obs.current!=gate.route[0] or obs.target!=gate.expected:
            raise ValueError('initial jump preflight failed: '+(fault or 'route/baseline unverified'))
        say(f'Gated jump preflight: {obs.current.name} -> {gate.expected.name}, fuel={obs.fuel_main:.2f}/{obs.fuel_capacity:.2f}, max={bound.value:.2f}')
        if not self.realtime_align(scr_reg):raise ValueError('alignment not verified; no jump requested')
        proof=getattr(self,'_rt_last_alignment',None)
        if not proof or clock.monotonic()-proof[0]>.5 or not proof[2] or not proof[3] or proof[2].behind or proof[3].occluded:
            raise ValueError('alignment proof expired or obstructed')
        current_raw=adapter.poll(foreground=active(),aligned=True,unobstructed=True)
        validate_unarmed_batch(first.cursor,current_raw,gate.expected)
        current=normalize_route_evidence(plan,current_raw,gate)
        if not current.ready_baseline or clock.monotonic()-proof[0]>.5 or current.observation.route!=obs.route or current.observation.current!=obs.current or current.observation.target!=obs.target or current.loadout!=first.loadout:
            raise ValueError('jump preflight changed after alignment')
        def poll(cursor):
            if not active() or adapter.cursor!=cursor:raise ValueError('context or journal cursor changed')
            e_raw=adapter.poll(foreground=active())
            if e_raw.loadout!=first.loadout:raise ValueError('ship loadout changed')
            e=normalize_route_evidence(plan,e_raw,gate)
            return e.batch,e.observation
        def reconcile_poll(cursor):
            # Terminal observation only. Do not call normal gate normalization,
            # press(), alignment, throttle or any other game control here.
            from dataclasses import replace
            if adapter.cursor!=cursor:raise ValueError('reconciliation cursor changed')
            e=adapter.poll(foreground=active())
            if e.loadout!=first.loadout:raise ValueError('ship loadout changed')
            o=e.observation;raw=tuple(o.route)
            if raw:
                starts=[i for i in range(len(plan.original)) if raw==plan.original[i:]]
                if len(starts)!=1:raise ValueError('reconciliation raw route changed')
                origin=plan.original.index(plan.remaining[0])
                o=replace(o,route=plan.remaining[max(0,starts[0]-origin):])
            return e.batch,o
        result=run_one_jump(gate,current.observation,current.cursor,poll=poll,active=active,
             jump_once=lambda:press('HyperSuperCombination'),throttle_max=lambda:press('SetSpeed100'),throttle_zero=lambda:press('SetSpeedZero'),
             monotonic=clock.monotonic,wall_time=clock.time,sleep=clock.sleep,log=say,
             reconcile_poll=reconcile_poll,reconcile_continue=lambda:bool(self.fsd_assist_enabled))
        if not result.success:
            if result.reconciliation is not None:
                self._rt_cli_result=result.reason
                say('Terminal safety stop: '+result.reason+'; postarrival_safe='+str(result.reconciliation.postarrival_safe)+
                    '; no additional jump or maneuver authorized')
                raise EDAP_Interrupt()
            raise ValueError('Gated jump stopped: '+result.reason)
        self.jump_cnt+=1
        say('Gated one-jump test complete; no additional jump requested')
        self._rt_cli_result='arrival_confirmed'
        return True

    def mnvr_to_target(self, scr_reg):
        """ Maneuver to Target using compass then target before performing a jump."""
        logger.debug('mnvr_to_target entered')
        if self.config.get('RealtimeAlignment'):
            if not self.realtime_align(scr_reg):
                raise Exception('Realtime alignment failed; jump not started')
            if getattr(self,'_rt_native_sca_handoff',False):
                self._rt_cli_result='native_sca_handoff'
                self.ap_ckb('log','Local station alignment handed off to native SCA; no further input')
                raise EDAP_Interrupt()
            if self.config.get('RealtimeAlignmentTestOnly', True):
                self.ap_ckb('log','Realtime alignment test complete; no jump requested')
                if getattr(self,'_rt_cli_mode',None)=='align':self._rt_cli_result='alignment_confirmed'
                raise EDAP_Interrupt()
            self.set_throttle_100()
            return

        if not self._is_in_supercruise_or_space():
            for _ in range(10):
                sleep(0.5)
                if self._is_in_supercruise_or_space():
                    break
            else:
                logger.error('align() not in sc or space')
                raise Exception('align() not in sc or space')

        self.sun_avoid(scr_reg, scooping=False)

        self.set_throttle_50()
        res = self.compass_align(scr_reg)
        # Quick calibrate the compass
        # if res:
        #     self.quick_calibrate_compass()

        self.ap_ckb('log+vce', 'Target Align')
        for i in range(5):
            self.set_throttle_50()
            align_res = self.sc_target_align(scr_reg)
            if align_res == ScTargetAlignReturn.Lost:
                self.set_throttle_50()
                self.compass_align(scr_reg)  # Compass Align

            elif align_res == ScTargetAlignReturn.Found:
                self.set_throttle_100()
                return

            elif align_res == ScTargetAlignReturn.Disengage:
                break

        logger.error('mnvr_to_target failed 5 times')
        raise Exception('mnvr_to_target failed 5 times')

    def sc_target_align(self, scr_reg) -> ScTargetAlignReturn:
        """ Align to the target, monitoring for disengage and obscured.
        @param scr_reg: The screen region class.
        @return: A string detailing the reason for the method return. Current return options:
            'lost': Lost target
            'found': Target found
            'disengage': Disengage text found
        """
        target_align_compass_mult = 3  # Multiplier to close and target_align_inner_lim when using compass for align.
        target_align_pit_off = 0.25  # In deg. To keep the target above the center line (prevent it going down out of view).

        target_pit = target_align_pit_off
        target_yaw = 0.0

        # Copy locally as we will change the values
        target_align_outer_lim = self.target_align_outer_lim
        target_align_inner_lim = self.target_align_inner_lim

        off = None
        tar_off1: CompassTargetOffset | None = None
        nav_off1 = None
        tar_off2: CompassTargetOffset | None = None
        nav_off2 = None

        # Try to get the target 5 times before quiting
        for i in range(5):
            # Check Target and Compass
            # nav_off1 = self.get_nav_offset(scr_reg)
            tar_off1 = self.get_compass_target_offset()
            if tar_off1:
                # Target detected
                off = tar_off1
                # logger.debug(f"sc_target_align x: {str(off['x'])} y:{str(off['y'])}")
                # Apply offset to keep target above center
                off['pit'] = off['pit'] - target_align_pit_off
                # elif nav_off1:
                #     # Try to use the compass data if the target is not visible.
                #     off = nav_off1
                #     self.ap_ckb('log', 'Using Compass for Target Align')

                # We are using compass align, increase the values as compass is much less accurate
                if off['used_nav']:
                    target_align_outer_lim = target_align_outer_lim * target_align_compass_mult
                    target_align_inner_lim = target_align_inner_lim * target_align_compass_mult
                    target_align_pit_off = target_align_pit_off * target_align_compass_mult

                # Check if Target is now behind us
                if off['tar_behind']:
                    self.ap_ckb('log', 'Target is behind us')
                    return ScTargetAlignReturn.Lost

                # Check if target occluded
                if tar_off1['tar_occ']:
                    self.occluded_reposition(scr_reg)
                    if getattr(self, '_sc_approach_guard', None) is not None:
                        raise EDAP_Interrupt()
                    # Reacquire instead of steering using stale pre-reposition data.
                    return ScTargetAlignReturn.Lost

            # if self.is_destination_occluded(scr_reg):
            #     self.occluded_reposition(scr_reg)
            #     self.ap_ckb('log+vce', 'Target Align')

            # check for SC Disengage
            # if self.sc_disengage_label_up(scr_reg):
            #     if self.sc_disengage_ocr(scr_reg):
            if self._sc_disengage_active:
                # self.ap_ckb('log+vce', 'Disengage Supercruise')
                # self.keys.send('HyperSuperCombination')
                self.stop_sco_monitoring()
                return ScTargetAlignReturn.Disengage

            # Quit loop if we found Target or Compass
            if off:
                break

        # Target could not be found, return
        if tar_off1 is None:
            logger.debug("sc_target_align not finding target")
            self.ap_ckb('log', 'Target Align failed - target not found')
            return ScTargetAlignReturn.Lost

        # We have Target or Compass. Are we close to Target?
        align_steps = 0
        while ((abs(off['yaw']) > target_align_outer_lim) or
               (abs(off['pit']) > target_align_outer_lim)):
            align_steps += 1
            if align_steps > 40 and getattr(self, '_sc_approach_guard', None) is not None:
                self._sc_approach_guard.stop('station alignment correction budget exhausted')

            target_align_outer_lim = target_align_inner_lim  # Keep aligning until we are within this lower range.

            # Clear the overlays before moving
            if self.debug_overlay:
                self.overlay.overlay_remove_rect('compass')
                self.overlay.overlay_remove_floating_text('compass')
                self.overlay.overlay_remove_floating_text('nav')
                self.overlay.overlay_remove_floating_text('nav_beh')
                self.overlay.overlay_remove_floating_text('compass_rpy')

                self.overlay.overlay_remove_rect('target')
                self.overlay.overlay_remove_floating_text('target')
                self.overlay.overlay_remove_floating_text('target_occ')
                self.overlay.overlay_remove_floating_text('target_rpy')
                self.overlay.overlay_paint()

            # Calc pitch time based on nav point location
            logger.debug(f"sc_target_align before: pit: {off['pit']} yaw: {off['yaw']} ")

            # p_deg = 0.0
            if abs(off['pit']) > target_align_outer_lim:
                # p_deg = off['pit']
                # self.ship_control.pitch_up_down(p_deg)
                self.ship_control.pitch_up_down(off['pit'], auto_tune=self.auto_tune_rpy, cur_deg=off['pit'] + target_align_pit_off, prior_observation=off)

            # Calc yaw time based on nav point location
            # y_deg = 0.0
            if abs(off['yaw']) > target_align_outer_lim:
                # y_deg = off['yaw']
                # self.ship_control.yaw_right_left(y_deg)
                self.ship_control.yaw_right_left(off['yaw'], auto_tune=self.auto_tune_rpy, cur_deg=off['yaw'], prior_observation=off)

            # Check Target and Compass
            tar_off2 = self.get_compass_target_offset()
            if tar_off2:
                off = tar_off2
                logger.debug(f"sc_target_align after: pit:{off['pit']} yaw: {off['yaw']} ")
                # Apply offset to keep target above center
                off['pit'] = off['pit'] - target_align_pit_off
            # elif nav_off2:
            #     # Try to use the compass data if the target is not visible.
            #     off = nav_off2
            #     self.ap_ckb('log', 'Using Compass for Target Align')
                # Check if Target is now behind us
                if tar_off2['tar_behind']:
                    self.ap_ckb('log', 'Target is behind us')
                    return ScTargetAlignReturn.Lost

            if tar_off1 and tar_off2:
                # Check diff from before and after movement
                # TODO - At some point check/increase the RPY if we overshoot?
                pit_delta = tar_off2['pit'] - tar_off1['pit']
                yaw_delta = tar_off2['yaw'] - tar_off1['yaw']

            if tar_off2:
                # Store current offsets
                tar_off1 = tar_off2.copy()

            # Check if target occluded
            if tar_off2 and tar_off2['tar_occ']:
                self.occluded_reposition(scr_reg)
                return ScTargetAlignReturn.Lost

            # if self.is_destination_occluded(scr_reg):
            #     self.occluded_reposition(scr_reg)
            #     self.ap_ckb('log+vce', 'Target Align')

            # check for SC Disengage
            # if self.sc_disengage_label_up(scr_reg):
            #     if self.sc_disengage_ocr(scr_reg):
            if self._sc_disengage_active:
                # self.ap_ckb('log+vce', 'Disengage Supercruise')
                # self.keys.send('HyperSuperCombination')
                self.stop_sco_monitoring()
                return ScTargetAlignReturn.Disengage

            # Check if target is outside the target region (behind us) and break loop
            if tar_off2 is None:
                logger.debug("sc_target_align lost target")
                self.ap_ckb('log', 'Target Align failed - lost target.')
                return ScTargetAlignReturn.Lost

        # # We are aligned, so define the navigation correction as the current offset. This won't be 100% accurate, but
        # # will be within a few degrees.
        # if tar_off1 and nav_off1:
        #     self._nav_cor_x = self._nav_cor_x + nav_off1['x']
        #     self._nav_cor_y = self._nav_cor_y + nav_off1['y']
        # elif tar_off2 and nav_off2:
        #     self._nav_cor_x = self._nav_cor_x + nav_off2['x']
        #     self._nav_cor_y = self._nav_cor_y + nav_off2['y']

        # self.ap_ckb('log', 'Target Align complete.')
        return ScTargetAlignReturn.Found

    def occluded_reposition(self, scr_reg):
        """ Reposition is use when the target is occluded by a planet or other.
        We pitch 90 deg down for a bit, then up 90, this should make the target underneath us
        this is important because when we do nav_align() if it does not see the Nav Point
        in the compass (because it is a hollow circle), then it will pitch down, this will
        bring the target into view quickly. """
        if getattr(self, '_sc_approach_guard', None) is not None:
            self._sc_approach_guard.stop('occluded: unsafe blind reposition blocked')
        self.ap_ckb('log+vce', 'Target occluded, repositioning.')
        self.set_throttle_0()
        self.ship_control.pitch_up_down(-90)

        # Speed away
        self.set_throttle_100()
        sleep(15)

        self.set_throttle_0()
        self.ship_control.pitch_up_down(90)
        self.compass_align(scr_reg)
        self.set_throttle_50()

    def honk(self):
        # Do the Discovery Scan (Honk)

        if self.status.get_flag(FlagsAnalysisMode):
            if self.config['DSSButton'] == 'Primary':
                logger.debug('position=scanning')
                self.keys.send('PrimaryFire', state=1)
            else:
                logger.debug('position=scanning')
                self.keys.send('SecondaryFire', state=1)

            sleep(7)  # roughly 6 seconds for DSS

            # stop pressing the Scanner button
            if self.config['DSSButton'] == 'Primary':
                logger.debug('position=scanning complete')
                self.keys.send('PrimaryFire', state=0)
            else:
                logger.debug('position=scanning complete')
                self.keys.send('SecondaryFire', state=0)
        else:
            self.ap_ckb('log', 'Not in analysis mode. Skipping discovery scan (honk).')

    def logout(self):
        """ Performs menu action to log out of game """
        self.update_ap_status("Logout")
        self.keys.send_key('Down', SCANCODE["Key_Escape"])
        sleep(0.5)
        self.keys.send_key('Up', SCANCODE["Key_Escape"])
        sleep(0.5)
        self.keys.send('UI_Up')
        sleep(0.5)
        self.keys.send('UI_Select')
        sleep(0.5)
        self.keys.send('UI_Select')
        sleep(0.5)
        self.update_ap_status("Idle")

    def position(self, scr_reg, did_refuel=True):
        """ Position() happens after a refuel and performs
            - accelerate past sun
            - perform Discovery scan
            - perform fss (if enabled)
        @param scr_reg:
        @param did_refuel:
        @return:
        """
        logger.debug('position')
        add_time = 12

        self.set_throttle_100()

        self.vce.say("Passing star")

        # Need time to move past Sun, account for slowed ship if refueled
        pause_time = add_time
        if self.config["EnableRandomness"]:
            pause_time = pause_time+random.randint(0, 3)
        # need time to get away from the Sun so heat will dissipate before we use FSD
        sleep(pause_time)

        if self.config["ElwScannerEnable"]:
            self.fss_detect_elw(scr_reg)
            if self.config["EnableRandomness"]:
                sleep(random.randint(0, 3))
            sleep(3)
        else:
            sleep(5)  # since not doing FSS, need to give a little more time to get away from Sun, for heat

        self.vce.say("Maneuvering")

        logger.debug('position=complete')
        return True

    def jump(self, scr_reg):
        """ jump() happens after we are aligned to Target
        TODO: nees to check for Thargoid interdiction and their wave that would shut us down,
        if thargoid, then we wait until reboot and continue on.. go back into FSD and align
        @param scr_reg:
        @return:
        """
        logger.debug('jump')

        self.vce.say("Frameshift Jump")

        # Stop SCO monitoring
        self.stop_sco_monitoring()

        jump_tries = self.config['JumpTries']
        for i in range(jump_tries):

            logger.debug('jump= try:'+str(i))
            if not self._is_in_supercruise_or_space():
                logger.error('Not ready to FSD jump. jump=err1')
                raise Exception('not ready to jump')
            sleep(0.5)
            logger.debug('jump= start fsd')

            # Initiate FSD Jump
            self.keys.send('HyperSuperCombination')

            res = self.status.wait_for_flag_on(FlagsFsdCharging, 5)
            if not res:
                logger.error('FSD failed to charge.')
                continue

            res = self.status.wait_for_flag_on(FlagsFsdJump, 30)
            if not res:
                logger.warning('FSD failure to start jump timeout.')
                self.mnvr_to_target(scr_reg)  # attempt realign to target
                continue

            logger.debug('jump= in jump')
            # Wait for jump to complete. Should never err
            res = self.status.wait_for_flag_off(FlagsFsdJump, 360)
            if not res:
                logger.error('FSD failure to complete jump timeout.')
                continue

            logger.debug('jump= speed 0')
            self.jump_cnt = self.jump_cnt+1
            self.set_throttle_0(repeat=3)  # Let's be triply sure that we set speed to 0% :)
            sleep(1)  # wait 1 sec after jump to allow graphics to stablize and accept inputs
            logger.debug('jump=complete')

            # Start SCO monitoring ready when we drop back to SC.
            self.start_sco_monitoring()

            # We completed the jump
            return True

        logger.error(f'FSD Jump failed {jump_tries} times. jump=err2')
        raise Exception("FSD Jump failure")

        # a set of convience routes to pitch, rotate by specified degress

    def refuel(self, scr_reg):
        """ Check if refueling needed, ensure correct start type. """
        # TODO delete this once refuel_new is proven.
        # Check if we have a fuel scoop
        has_fuel_scoop = self.jn.ship_state()['has_fuel_scoop']

        logger.debug('refuel')
        scoopable_stars = ['F', 'O', 'G', 'K', 'B', 'A', 'M']

        if self.jn.ship_state()['status'] != 'in_supercruise':
            logger.error('refuel=err1')
            return False

        is_star_scoopable = self.jn.ship_state()['star_class'] in scoopable_stars

        # if the sun is not scoopable, then set a low low threshold so we can pick up the dull red
        # sun types.  Since we won't scoop it doesn't matter how much we pitch up
        # if scoopable we know white/yellow stars are bright, so set higher threshold, this will allow us to
        #  mast out the galaxy edge (which is bright) and not pitch up too much and avoid scooping
        if is_star_scoopable == False or not has_fuel_scoop:
            scr_reg.set_sun_threshold(25)
        else:
            scr_reg.set_sun_threshold(self.config['SunBrightThreshold'])

        # Lets avoid the sun, shall we
        self.vce.say("Avoiding star")
        self.update_ap_status("Avoiding star")
        self.ap_ckb('log', 'Avoiding star')
        self.sun_avoid(scr_reg, scooping=True)

        if self.jn.ship_state()['fuel_percent'] < self.config['RefuelThreshold'] and is_star_scoopable and has_fuel_scoop:
            logger.debug('refuel= start refuel')
            self.vce.say("Refueling")
            self.ap_ckb('log', 'Refueling')
            self.update_ap_status("Refueling")

            # mnvr into position
            self.set_throttle_100()
            sleep(5)
            self.set_throttle_50()
            sleep(1.7)
            self.set_throttle_0(repeat=3)

            self.refuel_cnt += 1

            # The log will not reflect a FuelScoop until first 5 tons filled, then every 5 tons until complete
            # if we don't scoop first 5 tons with 40 sec break, since not scooping or not fast enough or not at all, then abort
            startime = time.time()
            while not self.jn.ship_state()['is_scooping'] and not self.jn.ship_state()['fuel_percent'] == 100:
                # check if we are being interdicted
                interdicted = self.interdiction_check()
                if interdicted:
                    # Continue journey after interdiction
                    self.set_throttle_0()

                if (time.time() - startime) > int(self.config['FuelScoopTimeOut']):
                    self.vce.say("Refueling abort, insufficient scooping")
                    return False

            logger.debug('refuel= wait for refuel')

            # We started fueling, so lets give it another timeout period to fuel up
            startime = time.time()
            while not self.jn.ship_state()['fuel_percent'] == 100:
                # check if we are being interdicted
                interdicted = self.interdiction_check()
                if interdicted:
                    # Continue journey after interdiction
                    self.set_throttle_0()

                if ((time.time()-startime) > int(self.config['FuelScoopTimeOut'])):
                    self.vce.say("Refueling abort, insufficient scooping")
                    return True
                sleep(1)

            logger.debug('refuel=complete')
            return True

        elif is_star_scoopable == False:
            self.ap_ckb('log', 'Skip refuel - not a fuel star')
            logger.debug('refuel= needed, unsuitable star')
            self.ship_control.pitch_up_down(20)
            return False

        elif self.jn.ship_state()['fuel_percent'] >= self.config['RefuelThreshold']:
            self.ap_ckb('log', 'Skip refuel - fuel level okay')
            logger.debug('refuel= not needed')
            return False

        elif not has_fuel_scoop:
            self.ap_ckb('log', 'Skip refuel - no fuel scoop fitted')
            logger.debug('No fuel scoop fitted.')
            self.ship_control.pitch_up_down(20)
            return False

        else:
            self.ship_control.pitch_up_down(15)  # if not refueling pitch up somemore so we won't heat up
            return False

    def refuel_new(self, scr_reg):
        """ Check if refueling needed, ensure correct start type. """
        # Check if we have a fuel scoop
        has_fuel_scoop = self.jn.ship_state()['has_fuel_scoop']

        logger.debug('refuel')
        scoopable_stars = ['F', 'O', 'G', 'K', 'B', 'A', 'M']

        if self.jn.ship_state()['status'] != 'in_supercruise':
            logger.error('refuel=err1')
            return False

        is_star_scoopable = self.jn.ship_state()['star_class'] in scoopable_stars

        # if the sun is not scoopable, then set a low low threshold so we can pick up the dull red
        # sun types.  Since we won't scoop it doesn't matter how much we pitch up
        # if scoopable we know white/yellow stars are bright, so set higher threshold, this will allow us to
        #  mast out the galaxy edge (which is bright) and not pitch up too much and avoid scooping
        if is_star_scoopable == False or not has_fuel_scoop:
            scr_reg.set_sun_threshold(25)
        else:
            scr_reg.set_sun_threshold(self.config['SunBrightThreshold'])

        # Conditions to avoid refueling
        avoid_star = False
        if not is_star_scoopable:
            self.ap_ckb('log', 'Skip refuel - not a fuel star')
            avoid_star = True

        elif (self.jn.ship_state()['fuel_percent'] == 100 or
                self.jn.ship_state()['fuel_percent'] >= self.config['RefuelThreshold']):
            self.ap_ckb('log', 'Skip refuel - fuel level okay')
            avoid_star = True

        elif not has_fuel_scoop:
            self.ap_ckb('log', 'Skip refuel - no fuel scoop fitted')
            avoid_star = True

        # Check if we are avoiding this star
        if avoid_star:
            # Let's avoid the star, shall we
            self.update_ap_status("Avoiding star")
            self.ap_ckb('log+vce', 'Avoiding star')

            # Avoid star
            self.sun_avoid(scr_reg, scooping=False)
            # Move and additional 20 deg up to avoid scooping
            self.ship_control.pitch_up_down(20)
            return False

        # Continue refueling operation
        self.ap_ckb('log+vce', 'Preparing for refuel')
        self.update_ap_status("Preparing for refuel")
        # Avoid star
        self.sun_avoid(scr_reg, scooping=True)

        # mnvr into position
        self.set_throttle_100()
        sleep(5)
        self.set_throttle_50()
        sleep(1.7)
        self.set_throttle_0(repeat=3)

        self.refuel_cnt += 1

        # The log will not reflect a FuelScoop until first 5 tons filled, then every 5 tons until complete. If we
        # don't scoop first 5 tons with 40 sec break, since not scooping or not fast enough or not at all, then abort.
        startime = time.time()
        while not self.status.get_flag(FlagsScoopingFuel):
            # check if we are being interdicted
            interdicted = self.interdiction_check()
            if interdicted:
                # Continue journey after interdiction
                self.set_throttle_0()

            if (time.time() - startime) > int(self.config['FuelScoopTimeOut']):
                self.vce.say("Refueling abort, insufficient scooping")
                return False

        logger.debug('refuel=refueling')
        self.ap_ckb('log+vce', 'Refueling')
        self.update_ap_status("Refueling")

        # We started fueling, so lets give it another timeout period to fuel up
        startime = time.time()
        while not self.jn.ship_state()['fuel_percent'] == 100:
            # check if we are being interdicted
            interdicted = self.interdiction_check()
            if interdicted:
                # Continue journey after interdiction
                self.set_throttle_0()

            if (time.time() - startime) > int(self.config['FuelScoopTimeOut']):
                self.vce.say("Refueling abort, insufficient scooping")
                self.ship_control.pitch_up_down(20)
                return True

            if not self.status.get_flag(FlagsScoopingFuel):
                self.ap_ckb('log', 'Fuel scooping Ended')
                self.ship_control.pitch_up_down(20)
                return True
            sleep(1)

        self.ap_ckb('log', 'Refueling complete')
        self.ship_control.pitch_up_down(20)
        return True

    def _wait_native_undock_complete(self):
        """Bound native ADC queue observation; never retry the launch or force a mode change."""
        import time as clock
        # The existing dock timer is the user's preferred observation budget.
        # Keep a hard cap so a malformed configuration cannot wait indefinitely.
        value = self.config.get('WaitForAutoDockTimer', 240)
        timeout = min(300, max(5, value)) if type(value) is int else 240
        started = clock.monotonic()
        previous = None
        while clock.monotonic() - started < timeout:
            state = self.jn.ship_state()['status']
            docked = self.status.get_flag(FlagsDocked)
            snapshot = (state, docked)
            if snapshot != previous:
                logger.info('Native launch queue: status=%s Docked=%s elapsed=%.1fs',
                            state, docked, clock.monotonic() - started)
                previous = snapshot
            if state == 'in_space' and not docked:
                return
            if state not in ('in_station', 'starting_undocking', 'in_undocking', 'in_space'):
                msg = 'Native launch interrupted: unexpected state ' + str(state)
                self.ap_ckb('log', msg)
                raise RuntimeError(msg)
            sleep(min(1.0, max(0.0, timeout - (clock.monotonic() - started))))
        msg = ('Native launch queue timeout: status=%s Docked=%s after %ss; '
               'no second launch or forced recovery') % (
                    previous[0] if previous else None, previous[1] if previous else None, timeout)
        self.ap_ckb('log', msg)
        logger.warning(msg)
        raise RuntimeError(msg)

    def waypoint_undock_seq(self):
        self.update_ap_status("Executing Undocking/Launch")

        # Store current location (on planet or in space)
        on_planet = self.status.get_flag(FlagsHasLatLong)
        on_orbital_construction_site = self.jn.ship_state()['exp_station_type'] == StationType.SpaceConstructionDepot
        fleet_carrier = self.jn.ship_state()['exp_station_type'] == StationType.FleetCarrier
        squadron_fleet_carrier = self.jn.ship_state()['exp_station_type'] == StationType.SquadronCarrier
        starport_outpost = not on_planet and not on_orbital_construction_site and not fleet_carrier and not squadron_fleet_carrier

        # Leave starport or planetary port
        if not on_planet:
            # Check that we are docked
            if self.status.get_flag(FlagsDocked):
                # Check if we have an advanced docking computer
                if not self.jn.ship_state()['has_adv_dock_comp']:
                    self.ap_ckb('log', "Unable to undock. Advanced Docking Computer not fitted.")
                    logger.warning('Unable to undock. Advanced Docking Computer not fitted.')
                    raise Exception('Unable to undock. Advanced Docking Computer not fitted.')

                # Undock from station
                self.undock()

                # need to wait until undock complete, that is when we are back in_space
                # TODO - This maybe an FDEV error. On leaving a FC, no music was played so the journal never logged that we went into space.
                self._wait_native_undock_complete()

                # If we are on a Fleet Carrier/Squadron Carrier we will pitch up 90 deg and fly away to avoid planet
                if fleet_carrier or squadron_fleet_carrier:
                    self.ap_ckb('log+vce', 'Maneuvering')
                    # The pitch rates are defined in SC, not normal flights, so bump this up a bit
                    self.ship_control.pitch_up_down(self.config['FCDepartureAngle'])

                    self.update_ap_status("Undock Complete, accelerating")

                    # Engage Supercruise
                    self.sc_engage(True)

                    # Wait the configured time before continuing
                    self.ap_ckb('log', 'Flying for configured FC departure time.')
                    sleep(self.config['FCDepartureTime'])

                # If we are on an Orbital Construction Site we will need to pitch up 90 deg to avoid crashes
                if on_orbital_construction_site:
                    self.ap_ckb('log+vce', 'Maneuvering')
                    # The pitch rates are defined in SC, not normal flights, so bump this up a bit
                    self.ship_control.pitch_up_down(self.config['OCDepartureAngle'])

                if starport_outpost or on_orbital_construction_site:
                    # In space (launched from starport or outpost etc.) OR construction site
                    self.update_ap_status("Undock Complete, accelerating")

                    # Engage Supercruise
                    self.sc_engage(True)

        elif on_planet:
            # Check if we are on a landing pad (docked), or landed on the planet surface
            if self.status.get_flag(FlagsDocked):
                # We are on a landing pad (docked)
                # Check if we have an advanced docking computer
                if not self.jn.ship_state()['has_adv_dock_comp']:
                    self.ap_ckb('log', "Unable to undock. Advanced Docking Computer not fitted.")
                    logger.warning('Unable to undock. Advanced Docking Computer not fitted.')
                    raise Exception('Unable to undock. Advanced Docking Computer not fitted.')

                # Undock from port
                self.undock()

                # need to wait until undock complete, that is when we are back in_space
                self._wait_native_undock_complete()
                self.update_ap_status("Undock Complete, accelerating")

            elif self.status.get_flag(FlagsLanded):
                # We are on planet surface (not docked at planet landing pad)
                # Hold UP for takeoff
                self.keys.send('UpThrustButton', hold=6)
                self.keys.send('LandingGearToggle')
                self.update_ap_status("Takeoff Complete, accelerating")

            # Undocked or off the surface, so leave planet
            self.set_throttle_50()
            # Wait for throttle to take effect.
            sleep(2.0)

            # The pitch rates are defined in SC, not normal flights, so bump this up a bit
            self.ship_control.pitch_up_down(90)

            # Engage Supercruise
            self.sc_engage(True)

            # Enable SCO. If SCO not fitted, this will do nothing.
            self.keys.send('UseBoostJuice')

            # Wait until out of orbit.
            res = self.status.wait_for_flag_off(FlagsHasLatLong, timeout=60)  # This takes too long to update
            # TODO - wait_for_flag_off(FlagsHasLatLong) takes too long when SCO is active and sends us far from the
            #  planet which is not useful when we are doing exobiology stuff and want to go back to the planet.
            #  The below tries to help do this, but is not very effective. Maybe another flag would be useful?
            # dly = self.config['PlanetDepartureSCOTime']
            # if dly > 0.0:
            #     sleep(dly)

            # TODO - do we need to check if we never leave orbit?

            # Disable SCO. If SCO not fitted, this will do nothing.
            self.keys.send('UseBoostJuice')

    def sc_engage(self, boost: bool) -> bool:
        """ Engages supercruise, then returns us to 50% speed, unless we are in SC already.
        """
        from sc_approach_guard import ApproachStop
        guarded = getattr(self, '_sc_approach_scope', False)
        # During guarded station entry the monitor begins only after the
        # SC flag, exact station destination and solid acquisition are proven.
        if self.status.get_flag(FlagsSupercruise):
            if not guarded:
                self.start_sco_monitoring()
            return True

        self.set_throttle_100()
        entry_deadline = time.monotonic() + 60 if guarded else None

        # While Mass Locked, keep boosting.
        while self.status.get_flag(FlagsFsdMassLocked):
            if guarded and time.monotonic() >= entry_deadline:
                raise ApproachStop('masslock clearance deadline exceeded')
            if boost:
                self.keys.send('UseBoostJuice')
            sleep(1)

        # Engage Supercruise
        self.keys.send('Supercruise')

        # Legacy caller keeps previous behavior. Guarded station owner
        # starts monitoring after verified SC entry, not during charging.
        if not guarded:
            self.start_sco_monitoring()

        # Wait for jump to supercruise, keep boosting.
        while not self.status.get_flag(FlagsFsdJump):
            if guarded and self.status.get_flag(FlagsSupercruise):
                break
            if guarded and time.monotonic() >= entry_deadline:
                raise ApproachStop('supercruise charge deadline exceeded')
            if boost:
                self.keys.send('UseBoostJuice')
            sleep(1)

        # Wait for supercruise
        entered = self.status.wait_for_flag_on(FlagsSupercruise, timeout=30)
        if guarded and not entered:
            raise ApproachStop('supercruise entry timeout')

        # Orbital approach acquisition is at zero throttle; other existing
        # callers keep their original 50% behavior.
        if getattr(self, '_sc_approach_scope', False):
            self.set_throttle_0()
        else:
            self.set_throttle_50()

        return True

    def waypoint_assist(self, keys, scr_reg):
        """ Processes the waypoints, performing jumps and sc assist if going to a station
        also can then perform trades if specific in the waypoints file."""
        self.waypoint.waypoint_assist(keys, scr_reg)

    def jump_to_system(self, scr_reg) -> bool:
        """ Jumps to the currently targeted system. Returns True if we successfully travel there, else False. """
        # Disabled the below because when docking, after a system was selected, the status file did not update, so the
        # current status was never updated.
        # # Current in game destination
        # status = self.status.get_cleaned_data()
        # destination_body = status['Destination_Body']  # The body number (0 for prim star)
        # destination_name = status['Destination_Name']  # The system/body/station/settlement name
        #
        # # Check we have a route and that we have a destination to a star (body 0).
        # # We can have one without the other.
        # if destination_body != 0 or destination_name == "":
        #     self.ap_ckb('log', "A valid destination system is not selected.")
        #     return False

        # Check if the current nav route is to the target system
        last_nav_route_sys = self.nav_route.get_last_system().upper()
        if last_nav_route_sys == '':
            self.ap_ckb('log', "A valid destination system is not selected.")
            return False

        # if we are starting the waypoint docked at a station, we need to undock first
        if self.status.get_flag(FlagsDocked) or self.status.get_flag(FlagsLanded):
            self.waypoint_undock_seq()

        # Ensure we are in supercruise
        self.sc_engage(False)

        # Route sent...  FSD Assist to that destination
        fin = self.fsd_assist(scr_reg)
        if fin == FSDAssistReturn.Failed:
            return False

        return True

    def supercruise_to_station(self, scr_reg, station_name: str) -> bool:
        """Delegate the complete station approach to its guarded owner."""
        from sc_approach_guard import ApproachStop, read_status, identity
        self.update_ap_status(f"Targeting Station: {station_name}")
        try:
            target = identity(read_status(self.status.file_path))
            if station_name and target[2].casefold() != station_name.casefold():
                raise ApproachStop("selected station does not match waypoint")
        except Exception as exc:
            self.ap_ckb('log', "Station approach refused: " + str(exc))
            return False
        # The guarded owner handles departure and SC entry. Starting legacy
        # sc_engage here would activate its old background drop path before
        # the guarded scope is armed.
        self.ap_ckb('log', " - Station: " + target[2])
        self.update_ap_status(f"SC to Station: {target[2]}")
        self.sc_assist(scr_reg)
        # Do not let a non-docking return (e.g. no docking computer) count
        # as a successful station waypoint.
        return bool(self.status.get_flag(FlagsDocked) and
                    self.jn.ship_state().get('cur_station', '').casefold() == target[2].casefold())

    def fsd_assist(self, scr_reg) -> FSDAssistReturn:
        """ FSD Route Assist. Jumps repeatedly to the destination system then returns.
        @return: True when arrived in system and no in-system target exists. False when
        arrived in system and an in-system target does exist."""
        # TODO - can we enable this? Seems like a better way
        # nav_route_parser = NavRouteParser()
        logger.debug('self.jn.ship_state='+str(self.jn.ship_state()))
        if getattr(self,'_rt_cli_mode',None)=='jump':
            if not (self.config.get('RealtimeAlignment') and self.config.get('RealtimeAlignmentTestOnly',True)):
                raise ValueError('bounded jump requires realtime test configuration')
            self.gated_jump_test(scr_reg)
            raise EDAP_Interrupt()
        if self.config.get('RealtimeAlignment') and self.config.get('RealtimeAlignmentTestOnly', True):
            # Test only: no undocking, sun-avoidance, jump, or other assists.
            self.mnvr_to_target(scr_reg)
            return FSDAssistReturn.Failed

        starttime = time.time()
        starttime -= 20  # to account for first instance not doing positioning

        # TODO - can we enable this? Seems like a better way
        # if nav_route_parser.get_last_system() is not None:
        if self.jn.ship_state()['target']:
            # if we are starting the waypoint docked at a station, we need to undock first
            if self.status.get_flag(FlagsDocked) or self.status.get_flag(FlagsLanded):
                self.update_overlay()
                self.waypoint_undock_seq()

        # If we are already in supercruise (e.g. manual restart), check if the sun is ahead
        # and perform the same post-jump sequence: refuel (which includes sun_avoid with
        # correct brightness threshold), then position to fly past the star
        # TODO - Add this to SC Assist and Waypoint Assist?
        if self._is_in_supercruise_or_space() and self.is_sun_dead_ahead(scr_reg):
            refueled = self.refuel_new(scr_reg)
            self.update_ap_status("Maneuvering")
            self.position(scr_reg, refueled)

        # Keep jumping as long as there is a system to jump to.
        # TODO - can we enable this? Seems like a better way
        # while nav_route_parser.get_last_system() is not None:
        while self.jn.ship_state()['target']:
            self.update_overlay()

            if self.jn.ship_state()['status'] == 'in_space' or self.jn.ship_state()['status'] == 'in_supercruise':
                self.update_ap_status("Align")

                self.mnvr_to_target(scr_reg)

                self.update_ap_status("Jump")

                self.jump(scr_reg)

                # update jump counters
                self.total_dist_jumped += self.jn.ship_state()['dist_jumped']
                self.total_jumps = self.jump_cnt + self.jn.ship_state()['jumps_remains']
                
                # reset, upon next Jump the Journal will be updated again, unless last jump,
                # so we need to clear this out
                
                self.jn.ship_state()['jumps_remains'] = 0

                avg_time_jump = (time.time()-starttime) / self.jump_cnt

                self._eta = (self.total_jumps - self.jump_cnt) * avg_time_jump
                self._str_eta = strfdelta(tdelta=self._eta, inputtype='seconds')

                self.update_overlay()

                self.ap_ckb('jumpcount', "Dist: {:,.1f}".format(self.total_dist_jumped)+"ly" +
                            "  Jumps: {}of{}".format(self.jump_cnt, self.total_jumps)+"  @{}s/j".format(int(avg_time_jump)) +
                            "  Fu#: "+str(self.refuel_cnt) + " ETA: "+self._str_eta)
                self.ap_ckb('log', 'ETA (to System): '+self._str_eta)

                # Do the Discovery Scan (Honk)
                self.honk_thread = threading.Thread(target=self.honk, daemon=True)
                self.honk_thread.start()

                # Rotate destination to roughly the top if we have a destination
                # Should make it easier to get to the destination the other side of the star
                off = self.get_compass_target_offset()
                if off:
                    self.ship_control.roll_clockwise_anticlockwise(off['roll'], auto_tune=self.auto_tune_rpy, cur_deg=off['roll'], prior_observation=off)

                # Refuel
                refueled = self.refuel_new(scr_reg)

                self.update_ap_status("Maneuvering")

                self.position(scr_reg, refueled)

                if self.jn.ship_state()['fuel_percent'] < self.config['FuelThreasholdAbortAP']:
                    self.ap_ckb('log', "AP Aborting, low fuel")
                    self.vce.say("AP Aborting, low fuel")
                    return FSDAssistReturn.Failed

        sleep(2)  # wait until screen stabilizes from possible last positioning

        # if there is no destination defined, we are done
        if not self.have_destination(scr_reg):
            self.set_throttle_0()
            self.ap_ckb('log+vce', f"Destination reached, distance jumped:"+str(int(self.total_dist_jumped))+" lightyears")
            if self.config["AutomaticLogout"]:
                sleep(5)
                self.logout()
            return FSDAssistReturn.Complete
        # else there is a destination in System, so let jump over to SC Assist
        else:
            self.set_throttle_100()
            self.ap_ckb('log+vce', f"System reached, preparing for supercruise")
            sleep(1)
            return FSDAssistReturn.Partial

    def _sc_guard_observe(self, off, *, moving=False, require_solid=False):
        from sc_approach_guard import read_status
        if not self._sc_guard_game_foreground():
            self._sc_approach_guard.stop('game foreground lost')
        return self._sc_approach_guard.observe(read_status(self.status.file_path), off,
                                               moving=moving, require_solid=require_solid)

    def sc_assist(self, scr_reg, do_docking=True):
        """Guarded orbital SC approach, no blind recovery on planetary obstruction."""
        from sc_approach_guard import ApproachStop
        # The existing API supports non-station sightseeing targets. The
        # exact-station exit fence must not mislabel these as stations.
        if not do_docking:
            return self._sc_assist_legacy_nonstation(scr_reg, False)
        self._sc_approach_scope = True
        self._sc_approach_guard = None
        try:
            # Stop and join any prior monitor BEFORE clearing its latch.
            # Otherwise a previous loop can publish a delayed OCR result
            # or reset the new run's latch after this approach begins.
            self._sc_guard_quiesce_monitor()
            self._sc_disengage_active = False
            return self._sc_assist_guarded(scr_reg, do_docking)
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            self.ap_ckb('log+vce', 'SC approach stopped: '+reason+'; manual clearance/replan required')
            self.update_ap_status('SC approach stopped: '+reason)
            self.stop_sco_monitoring()
            try:
                self.keys.release_all_keys()
            finally:
                # Do not use potentially blocked StatusParser during stop.
                # Never focus another window or send controls into it.
                if self._sc_guard_game_foreground():
                    self.keys.send('SetSpeedZero', repeat=2)
                self.speed_demand = None
            if not isinstance(exc, (ApproachStop, EDAP_Interrupt)):
                logger.exception('SC approach exception, fail-closed')
            raise EDAP_Interrupt() from exc
        finally:
            self.stop_sco_monitoring()
            self._sc_approach_guard = None
            self._sc_approach_scope = False

    def _sc_guard_game_foreground(self):
        try:
            import win32gui
            handle = win32gui.FindWindow(None, 'Elite - Dangerous (CLIENT)')
            return bool(handle and win32gui.GetForegroundWindow() == handle)
        except Exception:
            return False

    def _sc_guard_quiesce_monitor(self):
        from sc_approach_guard import ApproachStop
        self.stop_sco_monitoring()
        prior = getattr(self, '_sc_sco_active_loop_thread', None)
        if prior is not None and prior.is_alive():
            prior.join(timeout=3.0)
            if prior.is_alive():
                raise ApproachStop('previous SCO monitor did not stop; refusing stale latch')

    def _sc_assist_guarded(self, scr_reg, do_docking=True):
        from sc_approach_guard import ApproachStop, StationApproachGuard, identity, read_status, exact_station_exit
        from pathlib import Path
        logger.debug('Entered guarded sc_assist')
        expected = identity(read_status(self.status.file_path))
        self.ship_control.goto_cockpit_view()
        if self.status.get_flag(FlagsSupercruise):
            self.set_throttle_0()
        if self.status.get_flag(FlagsDocked) or self.status.get_flag(FlagsLanded):
            self.update_overlay()
            self.waypoint_undock_seq()
        if identity(read_status(self.status.file_path)) != expected or not self.have_destination(scr_reg):
            raise ApproachStop('destination compass unavailable or station changed')
        self.sc_engage(False)
        self.jn.ship_state()['interdicted'] = False
        self.set_throttle_0()
        s = read_status(self.status.file_path)
        if identity(s) != expected:
            raise ApproachStop('station changed during SC entry')
        self._sc_approach_guard = StationApproachGuard(expected)
        self._sc_guard_observe(None)
        journal = Path(self.jn.get_latest_log())
        journal_offset = journal.stat().st_size
        self._sc_disengage_active = False
        # Acquire target with zero throttle; the central observation guard
        # checks altitude and explicit dashed target even during compass align.
        if not self.compass_align(scr_reg):
            raise ApproachStop('compass alignment failed')
        off = self.get_compass_target_offset()
        self._sc_guard_observe(off, require_solid=True)
        self._sc_disengage_active = False
        self.set_throttle_50()
        self.start_sco_monitoring()
        self.ap_ckb('log+vce', 'Target Align')

        approach_deadline = time.monotonic() + 45 * 60
        while True:
            if time.monotonic() >= approach_deadline:
                raise ApproachStop('station arrival deadline exceeded')
            sleep(.05)
            align_res = self.sc_target_align(scr_reg)
            if align_res == ScTargetAlignReturn.Lost:
                raise ApproachStop('station target lost; stop rather than continue ahead')
            if align_res == ScTargetAlignReturn.Disengage or self._sc_disengage_active:
                # The background OCR only reports a candidate. The owner
                # independently observes a fresh forward marker and status.
                off = self.get_compass_target_offset()
                self._sc_approach_guard.confirm_drop(read_status(self.status.file_path), off)
                self.stop_sco_monitoring()
                self.ap_ckb('log+vce', 'Disengage Supercruise')
                self.keys.send('HyperSuperCombination')
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if Path(self.jn.get_latest_log()) != journal:
                        raise ApproachStop('journal changed during SC transition')
                    if exact_station_exit(journal, journal_offset, self._sc_approach_guard.destination):
                        if not read_status(self.status.file_path)['Flags'] & FlagsSupercruise:
                            break
                    sleep(.2)
                else:
                    raise ApproachStop('exact station SC exit timeout')
                break
        align_failed = False
        # Disable the SC-only observation fence before normal-space docking.
        self._sc_approach_guard = None

        # if no error, we must have gotten disengage
        if not align_failed and do_docking:
            sleep(4)  # wait for the journal to catch up

            # Check if this is a target we cannot dock at
            skip_docking = False
            if not self.jn.ship_state()['has_adv_dock_comp'] and not self.jn.ship_state()['has_std_dock_comp']:
                self.ap_ckb('log', "Skipping docking. No Docking Computer fitted.")
                skip_docking = True

            if not self.jn.ship_state()['SupercruiseDestinationDrop_type'] is None:
                if (self.jn.ship_state()['SupercruiseDestinationDrop_type'].startswith("$USS_Type")
                        # Bulk Cruisers
                        or "-class Cropper" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Hauler" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Reformatory" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Researcher" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Surveyor" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Traveller" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Tanker" in self.jn.ship_state()['SupercruiseDestinationDrop_type']):
                    self.ap_ckb('log', "Skipping docking. No docking privilege at MegaShips.")
                    skip_docking = True

            if not skip_docking:
                # go into docking sequence
                self.dock()
                self.ap_ckb('log+vce', "Docking complete; station services pending confirmation")
                self.update_ap_status("Docking Complete")
            else:
                self.set_throttle_0()
        else:
            self.vce.say("Exiting Supercruise, setting throttle to zero")
            self.set_throttle_0()  # make sure we don't continue to land
            self.ap_ckb('log', "Supercruise dropped, terminating SC Assist")

        self.ap_ckb('log+vce', "Supercruise Assist complete")

    def _sc_assist_legacy_nonstation(self, scr_reg, do_docking=False):
        """ Supercruise Assist loop to travel to target in system and perform autodock.
        """
        logger.debug("Entered sc_assist")

        # Goto cockpit view
        self.ship_control.goto_cockpit_view()

        align_failed = False
        # see if we have a compass up, if so then we have a target
        if not self.have_destination(scr_reg):
            self.ap_ckb('log', "Quiting SC Assist - Compass not found. Rotate ship and try again.")
            logger.debug("Quiting sc_assist - compass not found")
            return
        # else:
        #     # Quick calibrate the compass
        #     self.quick_calibrate_compass()

        # if we are starting the waypoint docked at a station or landed, we need to undock/takeoff first
        if self.status.get_flag(FlagsDocked) or self.status.get_flag(FlagsLanded):
            self.update_overlay()
            self.waypoint_undock_seq()

        # Ensure we are in supercruise
        self.sc_engage(False)
        self.jn.ship_state()['interdicted'] = False

        # Ensure we are 50%, don't want the loop of shame
        # Align Nav to target
        self.set_throttle_50()
        res = self.compass_align(scr_reg)  # Compass Align

        self.ap_ckb('log+vce', 'Target Align')
        self.set_throttle_50()
        align_res = self.sc_target_align(scr_reg)

        # Loop forever keeping tight align to target, until we get SC Disengage popup
        while True:
            sleep(0.05)
            if (self.jn.ship_state()['status'] == 'in_supercruise' or self.status.get_flag(FlagsSupercruise) or
                    self._sc_disengage_active):
                # Align and stay on target. If false is returned, we have lost the target behind us.
                # self.set_speed_50()
                align_res = self.sc_target_align(scr_reg)
                if align_res == ScTargetAlignReturn.Lost:
                    # Continue ahead before aligning to prevent us circling the target
                    # self.set_speed_100()
                    sleep(10)
                    self.set_throttle_50()
                    self.compass_align(scr_reg)  # Compass Align

                elif align_res == ScTargetAlignReturn.Found:
                    pass

                elif align_res == ScTargetAlignReturn.Disengage:
                    break

            elif self.status.get_flag2(Flags2GlideMode):
                # Gliding - wait to complete
                logger.debug("Gliding")
                self.status.wait_for_flag2_off(Flags2GlideMode, 30)
                break
            else:
                # if we dropped from SC, then we rammed into planet
                logger.debug("No longer in supercruise")
                align_failed = True
                break

            # check if we are being interdicted
            interdicted = self.interdiction_check()
            if interdicted:
                # Continue journey after interdiction
                self.set_throttle_50()
                self.compass_align(scr_reg)  # realign with station

            # check for SC Disengage
            # if self.sc_disengage_label_up(scr_reg):
            #     if self.sc_disengage_ocr(scr_reg):
            if self._sc_disengage_active:
                # self.ap_ckb('log+vce', 'Disengage Supercruise')
                # self.keys.send('HyperSuperCombination')
                self.stop_sco_monitoring()
                break

        # if no error, we must have gotten disengage
        if not align_failed and do_docking:
            sleep(4)  # wait for the journal to catch up

            # Check if this is a target we cannot dock at
            skip_docking = False
            if not self.jn.ship_state()['has_adv_dock_comp'] and not self.jn.ship_state()['has_std_dock_comp']:
                self.ap_ckb('log', "Skipping docking. No Docking Computer fitted.")
                skip_docking = True

            if not self.jn.ship_state()['SupercruiseDestinationDrop_type'] is None:
                if (self.jn.ship_state()['SupercruiseDestinationDrop_type'].startswith("$USS_Type")
                        # Bulk Cruisers
                        or "-class Cropper" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Hauler" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Reformatory" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Researcher" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Surveyor" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Traveller" in self.jn.ship_state()['SupercruiseDestinationDrop_type']
                        or "-class Tanker" in self.jn.ship_state()['SupercruiseDestinationDrop_type']):
                    self.ap_ckb('log', "Skipping docking. No docking privilege at MegaShips.")
                    skip_docking = True

            if not skip_docking:
                # go into docking sequence
                self.dock()
                self.ap_ckb('log+vce', "Docking complete; station services pending confirmation")
                self.update_ap_status("Docking Complete")
            else:
                self.set_throttle_0()
        else:
            self.vce.say("Exiting Supercruise, setting throttle to zero")
            self.set_throttle_0()  # make sure we don't continue to land
            self.ap_ckb('log', "Supercruise dropped, terminating SC Assist")

        self.ap_ckb('log+vce', "Supercruise Assist complete")

    def robigo_assist(self):
        self.robigo.loop(self)

    # Simply monitor for Shields down so we can boost away or our fighter got destroyed
    # and thus redeploy another one
    def afk_combat_loop(self):
        while True:
            if not self.afk_combat.check_shields_up():
                set_focus_elite_window()
                self.vce.say("Shields down, evading")
                self.afk_combat.evade()
                # after supercruise the menu is reset to top
                self.afk_combat.launch_fighter()  # at new location launch fighter
                break

            if self.afk_combat.check_fighter_destroyed():
                set_focus_elite_window()
                self.vce.say("Fighter Destroyed, redeploying")
                self.afk_combat.launch_fighter()  # assuming two fighter bays

        self.vce.say("Terminating AFK Combat Assist")

    def dss_assist(self):
        while True:
            sleep(0.5)
            if self.jn.ship_state()['status'] == 'in_supercruise':
                cur_star_system = self.jn.ship_state()['cur_star_system']
                if cur_star_system != self._prev_star_system:
                    self.update_ap_status("DSS Scan")
                    self.ap_ckb('log', 'DSS Scan: '+cur_star_system)
                    set_focus_elite_window()
                    self.honk()
                    self._prev_star_system = cur_star_system
                    self.update_ap_status("Idle")

    def single_waypoint_assist(self):
        """ Travel to a system or station or both."""
        if self._single_waypoint_system == "" and self._single_waypoint_station == "":
            return False

        if self._single_waypoint_system != "":
            self.ap_ckb('log+vce', f"Targeting system {self._single_waypoint_system}.")
            # Select destination in galaxy map based on name
            res = self.galaxy_map.set_gal_map_destination_text(self, self._single_waypoint_system, self.jn.ship_state)
            if res:
                self.ap_ckb('log', f"System has been targeted.")
            else:
                self.ap_ckb('log+vce', f"Unable to target {self._single_waypoint_system} in Galaxy Map.")
                return False

            # Jump to destination
            res = self.jump_to_system(self.scrReg)
            if res is False:
                return False

        if self._single_waypoint_station != "":
            res = self.nav_panel.lock_destination(self._single_waypoint_station)
            if not res:
               return False

            res = self.supercruise_to_station(self.scrReg, self._single_waypoint_station)
            if res is False:
                return False

    def ctype_async_raise(self, thread_obj, exception):
        """ Raising an exception to the engine loop thread, so we can terminate its execution
        if thread was in a sleep, the exception seems to not be delivered
        @param thread_obj:
        @param exception:
        @return:
        """
        found = False
        target_tid = 0
        for tid, tobj in threading._active.items():
            if tobj is thread_obj:
                found = True
                target_tid = tid
                break

        if not found:
            # Thread already exited, nothing to interrupt
            return

        ret = ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(target_tid),
                                                         ctypes.py_object(exception))
        # ref: http://docs.python.org/c-api/init.html#PyThreadState_SetAsyncExc
        if ret == 0:
            raise ValueError("Invalid thread ID")
        elif ret > 1:
            # Huh? Why would we notify more than one threads?
            # Because we punch a hole into C level interpreter.
            # So it is better to clean up the mess.
            ctypes.pythonapi.PyThreadState_SetAsyncExc(target_tid, 0)
            raise SystemError("PyThreadState_SetAsyncExc failed")

    #
    # Setter routines for state variables
    #
    def set_fsd_assist(self, enable=True):
        if not enable and self.fsd_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.fsd_assist_enabled = enable

    def set_sc_assist(self, enable=True):
        if not enable and self.sc_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.sc_assist_enabled = enable

    def set_waypoint_assist(self, enable=True):
        if not enable and self.waypoint_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.waypoint_assist_enabled = enable

    def set_robigo_assist(self, enable=True):
        if not enable and self.robigo_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.robigo_assist_enabled = enable

    def set_afk_combat_assist(self, enable=True):
        if not enable and self.afk_combat_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.afk_combat_assist_enabled = enable

    def set_dss_assist(self, enable=True):
        if not enable and self.dss_assist_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self.dss_assist_enabled = enable

    def set_single_waypoint_assist(self, system: str, station: str, enable=True):
        if not enable and self.single_waypoint_enabled:
            if self.ap_thread is not None and self.ap_thread.is_alive():
                self.ctype_async_raise(self.ap_thread, EDAP_Interrupt)
        self._single_waypoint_system = system
        self._single_waypoint_station = station
        self.single_waypoint_enabled = enable

    def set_cv_view(self, enable=True, x=0, y=0):
        self.cv_view = enable
        self.config['Enable_CV_View'] = int(self.cv_view)  # update the config
        self.update_config()  # save the config
        if enable:
            self.cv_view_x = x
            self.cv_view_y = y
        else:
            cv2.destroyAllWindows()
            cv2.waitKey(50)

    def set_randomness(self, enable=False):
        self.config["EnableRandomness"] = enable

    def set_activate_elite_eachkey(self, enable=False):
        self.config["ActivateEliteEachKey"] = enable

    def set_automatic_logout(self, enable=False):
        self.config["AutomaticLogout"] = enable

    def set_overlay(self, enable=False):
        # TODO: apply the change without restarting the program
        self.config["OverlayTextEnable"] = enable
        if not enable:
            self.overlay.overlay_clear()

        self.overlay.overlay_paint()

    def set_voice(self, enable=False):
        if enable:
            self.vce.set_on()
        else:
            self.vce.set_off()

    def set_fss_scan(self, enable=False):
        self.config["ElwScannerEnable"] = enable

    def set_log_error(self, enable=False):
        self.config["LogDEBUG"] = False
        self.config["LogINFO"] = False
        logger.setLevel(logging.ERROR)

    def set_log_debug(self, enable=False):
        self.config["LogDEBUG"] = True
        self.config["LogINFO"] = False
        logger.setLevel(logging.DEBUG)

    def set_log_info(self, enable=False):
        self.config["LogDEBUG"] = False
        self.config["LogINFO"] = True
        logger.setLevel(logging.INFO)

    def quit(self):
        """ quit() is important to call to clean up, if we don't terminate the threads we created the AP will
        hang on exit have then kill python exec.
        @return:
        """
        self.keys.release_all_keys()
        if self.vce != None:
            self.vce.quit()
        if self.overlay != None:
            self.overlay.overlay_quit()
        self.terminate = True

    def engine_loop(self):
        """
        This function will execute in its own thread and will loop forever until the self.terminate flag is set
        @return:
        """
        while not self.terminate:
            # TODO - Remove these show compass/target all the time
            if self.debug_show_compass_overlay:
                self.get_nav_offset(self.scrReg)
            if self.debug_show_target_overlay:
                self.get_target_offset(self.scrReg, True)

            # TODO - Enable for test
            # self.start_sco_monitoring()

            # Ship calibration functions
            if self.ship_tst_roll_enabled:
                self.ship_control.ship_calibrate_roll()
                self.ship_tst_roll_enabled = False
            if self.ship_tst_pitch_enabled:
                self.ship_control.ship_calibrate_pitch()
                self.ship_tst_pitch_enabled = False
            if self.ship_tst_yaw_enabled:
                self.ship_control.ship_calibrate_yaw()
                self.ship_tst_yaw_enabled = False

            if self.fsd_assist_enabled:
                logger.debug("Running fsd_assist")
                if getattr(self,'_rt_cli_mode',None) in ('align','jump'):
                    import win32gui
                    h=win32gui.FindWindow(None,'Elite - Dangerous (CLIENT)')
                    if not h or win32gui.GetForegroundWindow()!=h:
                        self.fsd_assist_enabled=False
                        self._rt_cli_result='foreground_not_ready';self._rt_cli_mode=None
                        self.ap_ckb('fsd_stop');continue
                else:set_focus_elite_window()
                self.update_overlay()
                self.jump_cnt = 0
                self.refuel_cnt = 0
                self.total_dist_jumped = 0
                self.total_jumps = 0
                fin = True
                # could be deep in call tree when user disables FSD, so need to trap that exception
                try:
                    fin = self.fsd_assist(self.scrReg)
                except EDAP_Interrupt:
                    if getattr(self,'_rt_cli_mode',None) and self._rt_cli_result=='running':self._rt_cli_result='finished_or_stopped'
                    logger.debug("Caught stop exception")
                    self.keys.release_all_keys()
                except Exception as e:
                    if getattr(self,'_rt_cli_mode',None):self._rt_cli_result='failed: '+str(e)
                    logger.debug("FSD Assist trapped generic:"+str(e))
                    print("Trapped generic:"+str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                self.fsd_assist_enabled = False
                self._rt_cli_mode=None
                self.ap_ckb('fsd_stop')
                self.update_overlay()

                # if fsd_assist returned false then we are not finished, meaning we have an in system target
                # defined.  So lets enable Supercruise assist to get us there
                # Note: this is tricky, in normal FSD jumps the target is pretty much on the other side of Sun
                #  when we arrive, but not so when we are in the final system
                if fin == FSDAssistReturn.Partial:
                    self.ap_ckb("sc_start")

                # drop all out debug windows
                # cv2.destroyAllWindows()
                # cv2.waitKey(10)

            elif self.sc_assist_enabled:
                logger.debug("Running sc_assist")
                set_focus_elite_window()
                self.update_overlay()
                try:
                    self.update_ap_status("SC to Target")
                    self.sc_assist(self.scrReg)
                except EDAP_Interrupt:
                    logger.debug("Caught stop exception")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:"+str(e))
                    logger.debug("SC Assist trapped generic:"+str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                logger.debug("Completed sc_assist")
                self.sc_assist_enabled = False
                self.ap_ckb('sc_stop')
                self.update_overlay()

            elif self.waypoint_assist_enabled:
                logger.debug("Running waypoint_assist")

                set_focus_elite_window()
                self.update_overlay()
                self.jump_cnt = 0
                self.refuel_cnt = 0
                self.total_dist_jumped = 0
                self.total_jumps = 0
                try:
                    self.waypoint_assist(self.keys, self.scrReg)
                except EDAP_Interrupt:
                    logger.debug("Caught stop exception")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:"+str(e))
                    logger.debug("Waypoint Assist trapped generic:"+str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                self.waypoint_assist_enabled = False
                self.ap_ckb('waypoint_stop')
                self.update_overlay()

            elif self.robigo_assist_enabled:
                logger.debug("Running robigo_assist")
                set_focus_elite_window()
                self.update_overlay()
                try:
                    self.robigo_assist()
                except EDAP_Interrupt:
                    logger.debug("Caught stop exception")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:"+str(e))
                    logger.debug("Robigo Assist trapped generic:"+str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                self.robigo_assist_enabled = False
                self.ap_ckb('robigo_stop')
                self.update_overlay()

            elif self.afk_combat_assist_enabled:
                self.update_overlay()
                try:
                    self.afk_combat_loop()
                except EDAP_Interrupt:
                    logger.debug("Stopping afk_combat")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:" + str(e))
                    logger.debug("AFK Combat Assist trapped generic:" + str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                self.afk_combat_assist_enabled = False
                self.ap_ckb('afk_stop')
                self.update_overlay()

            elif self.dss_assist_enabled:
                logger.debug("Running dss_assist")
                set_focus_elite_window()
                self.update_overlay()
                try:
                    self.dss_assist()
                except EDAP_Interrupt:
                    logger.debug("Stopping DSS Assist")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:" + str(e))
                    logger.debug("DSS Assist trapped generic:" + str(e))
                    traceback.print_exc()

                self.dss_assist_enabled = False
                self.ap_ckb('dss_stop')
                self.update_overlay()

            elif self.single_waypoint_enabled:
                self.update_overlay()
                try:
                    self.single_waypoint_assist()
                except EDAP_Interrupt:
                    logger.debug("Stopping Single Waypoint Assist")
                    self.keys.release_all_keys()
                except Exception as e:
                    print("Trapped generic:" + str(e))
                    logger.debug("Single Waypoint Assist trapped generic:" + str(e))
                    traceback.print_exc()

                self.stop_sco_monitoring()
                self.single_waypoint_enabled = False
                self.ap_ckb('single_waypoint_stop')
                self.update_overlay()

            # Check once EDAPGUI loaded to prevent errors logging to the listbox before loaded
            if self.gui_loaded:
                # Check if ship has changed
                ship = self.jn.ship_state()['type']
                # Check if a ship and not a suit (on foot)
                if ship not in ship_size_map:
                    # Clear current ship
                    self.current_ship_type = None
                    self.current_ship_cfg = None
                else:
                    ship_fullname = get_ship_fullname(ship)

                    # Check if ship changed or just loaded
                    if ship != self.current_ship_type:
                        if self.current_ship_type is not None:
                            cur_ship_fullname = get_ship_fullname(self.current_ship_type)
                            self.ap_ckb('log+vce', f"Switched ship from your {cur_ship_fullname} to your {ship_fullname}.")
                        else:
                            self.ap_ckb('log+vce', f"Welcome aboard your {ship_fullname}.")

                        # Check for fuel scoop and advanced docking computer
                        if not self.jn.ship_state()['has_fuel_scoop']:
                            self.ap_ckb('log+vce', f"Warning, your {ship_fullname} is not fitted with a Fuel Scoop.")
                        if not self.jn.ship_state()['has_adv_dock_comp']:
                            self.ap_ckb('log+vce', f"Warning, your {ship_fullname} is not fitted with an Advanced Docking Computer.")
                        if self.jn.ship_state()['has_std_dock_comp']:
                            self.ap_ckb('log+vce', f"Warning, your {ship_fullname} is fitted with a Standard Docking Computer.")
                        if self.jn.ship_state()['has_supercruise_assist']:
                            self.ap_ckb('log+vce', f"Your {ship_fullname} is fitted with a Supercruise Assist module.")

                        # Store ship for change detection BEFORE loading config and GUI update
                        self.current_ship_type = ship

                        # Load ship configuration with proper hierarchy
                        self.load_ship_configuration(ship)

                        # Update current ship config
                        self.current_ship_cfg = self.ship_configs['Ship_Configs'][self.current_ship_type]

                        # Update GUI with ship config
                        self.ap_ckb('update_ship_cfg')

                        # Reload templates for this ship
                        self.templ.reload_templates(self.scr.scaleX, self.scr.scaleY)

            self.update_overlay()
            cv2.waitKey(10)
            # Catch EDAP_Interrupt raised while idle to prevent killing the engine loop
            try:
                sleep(1)
            except EDAP_Interrupt:
                logger.debug("EDAP_Interrupt caught in engine_loop idle")

    def set_throttle_0(self, repeat=1):
        if self.status.get_flag(FlagsSupercruise):
            self.speed_demand = 'SCSpeed0'
            self.ap_ckb('log', f"Setting throttle to 0% (in SC).")
        else:
            self.speed_demand = 'Speed0'
            self.ap_ckb('log', f"Setting throttle to 0%.")

        self.keys.send('SetSpeedZero', repeat)

    def set_throttle_50(self, repeat=1):
        if self.status.get_flag(FlagsSupercruise):
            self.speed_demand = 'SCSpeed50'
            self.ap_ckb('log', f"Setting throttle to 50% (in SC).")
        else:
            self.speed_demand = 'Speed50'
            self.ap_ckb('log', f"Setting throttle to 50%.")

        self.keys.send('SetSpeed50', repeat)

    def set_throttle_75(self, repeat=1):
        if self.status.get_flag(FlagsSupercruise):
            self.speed_demand = 'SCSpeed75'
            self.ap_ckb('log', f"Setting throttle to 75% (in SC).")
        else:
            self.speed_demand = 'Speed75'
            self.ap_ckb('log', f"Setting throttle to 75%.")

        self.keys.send('SetSpeed75', repeat)

    def set_throttle_100(self, repeat=1):
        if self.status.get_flag(FlagsSupercruise):
            self.speed_demand = 'SCSpeed100'
            self.ap_ckb('log', f"Setting throttle to 100% (in SC).")
        else:
            self.speed_demand = 'Speed100'
            self.ap_ckb('log', f"Setting throttle to 100%.")

        self.keys.send('SetSpeed100', repeat)


def delete_old_log_files():
    """ Deleted old .log files from the main folder."""
    folder = '.'
    n = 5  # days

    current_time = time.time()
    day = 86400  # seconds in a day

    for filename in os.listdir(folder):
        file_path = os.path.join(folder, filename)
        if os.path.isfile(file_path):
            if filename.endswith('.log'):
                file_time = os.path.getmtime(file_path)
                if file_time < current_time - day * n:
                    print(f"Deleting file: '{file_path}'")
                    os.remove(file_path)


def strfdelta(tdelta, fmt='{H:02}h {M:02}m {S:02.0f}s', inputtype='timedelta'):
    """Convert a datetime.timedelta object or a regular number to a custom
    formatted string, just like the stftime() method does for datetime.datetime
    objects.

    The fmt argument allows custom formatting to be specified.  Fields can
    include seconds, minutes, hours, days, and weeks.  Each field is optional.

    Some examples:
        '{D:02}d {H:02}h {M:02}m {S:02.0f}s' --> '05d 08h 04m 02s' (default)
        '{W}w {D}d {H}:{M:02}:{S:02.0f}'     --> '4w 5d 8:04:02'
        '{D:2}d {H:2}:{M:02}:{S:02.0f}'      --> ' 5d  8:04:02'
        '{H}h {S:.0f}s'                       --> '72h 800s'

    The inputtype argument allows tdelta to be a regular number instead of the
    default, which is a datetime.timedelta object.  Valid inputtype strings:
        's', 'seconds',
        'm', 'minutes',
        'h', 'hours',
        'd', 'days',
        'w', 'weeks'
    """

    # Convert tdelta to integer seconds.
    if inputtype == 'timedelta':
        remainder = tdelta.total_seconds()
    elif inputtype in ['s', 'seconds']:
        remainder = float(tdelta)
    elif inputtype in ['m', 'minutes']:
        remainder = float(tdelta)*60
    elif inputtype in ['h', 'hours']:
        remainder = float(tdelta)*3600
    elif inputtype in ['d', 'days']:
        remainder = float(tdelta)*86400
    elif inputtype in ['w', 'weeks']:
        remainder = float(tdelta)*604800
    else:
        remainder = 0.0

    f = Formatter()
    desired_fields = [field_tuple[1] for field_tuple in f.parse(fmt)]
    possible_fields = ('Y', 'm', 'W', 'D', 'H', 'M', 'S', 'mS', 'µS')
    constants = {'Y': 86400*365.24, 'm': 86400*30.44, 'W': 604800, 'D': 86400, 'H': 3600, 'M': 60, 'S': 1, 'mS': 1/pow(10, 3), 'µS': 1/pow(10, 6)}
    values = {}
    for field in possible_fields:
        if field in desired_fields and field in constants:
            quotient, remainder = divmod(remainder, constants[field])
            values[field] = int(quotient) if field != 'S' else quotient + remainder
    return f.format(fmt, **values)


def get_timestamped_filename(prefix: str, suffix: str, extension: str):
    """ Get timestamped filename with milliseconds.
    @return: String in the format of 'prefix yyyy-mm-dd hh-mm-ss.xxx suffix.extension'
    """
    now = datetime.now()
    x = now.strftime("%Y-%m-%d %H-%M-%S.%f")[:-3]  # Date time with mS.
    if prefix != '':
        x = prefix + ' ' + x
    if suffix != '':
        x = x + ' ' + suffix
    x = x + "." + extension
    return x


def dummy_cb(msg, body=None):
    pass


#
# This main is for testing purposes.
#
def main():
    # handle = win32gui.FindWindow(0, "Elite - Dangerous (CLIENT)")
    # if handle != None:
    #    win32gui.SetForegroundWindow(handle)  # put the window in foreground

    delete_old_log_files()

    ed_ap = EDAutopilot(cb=dummy_cb, do_thread=False)

    # for x in range(10):
    #     ed_ap.keys.send('RollLeftButton', 0.04)
    # sleep(1)

    set_focus_elite_window()
    ed_ap.set_throttle_50()
    sleep(0.25)

    tar_off = ed_ap.get_target_offset(ed_ap.scrReg)
    if tar_off:
        off = tar_off
        logger.debug(f"sc_target_align before: pit:{off['pit']} yaw: {off['yaw']} ")

    # ed_ap.rotateLeft(1)
    x = 10
    ed_ap.pitchrate = 16.0
    ed_ap.ship_control.pitch_up_down(-x)

    sleep(.5)

    tar_off = ed_ap.get_target_offset(ed_ap.scrReg)
    if tar_off:
        off = tar_off
        logger.debug(f"sc_target_align after: pit:{off['pit']} yaw: {off['yaw']} ")

    sleep(.5)

    ed_ap.ship_control.pitch_up_down(x)

    # ed_ap.yawLeft(1)

    # for x in range(10):
    #     ed_ap.keys.send('PitchUpButton', 0.04)
    # sleep(1)
    # for x in range(10):
    #     ed_ap.keys.send('YawLeftButton', 0.04)
    #
    #     target_align(scrReg)
    #     print("Calling nav_align")
    #     ed_ap.nav_align(ed_ap.scrReg)
    #     ed_ap.fss_detect_elw(ed_ap.scrReg)
    #
    #     loc = get_destination_offset(scrReg)
    #     print("get_dest: " +str(loc))
    #     loc = get_nav_offset(scrReg)
    #     print("get_nav: " +str(loc))
    #     cv2.waitKey(0)
    #     print("Done nav")
    #     sleep(8)

    # ed_ap.overlay.overlay_quit()


if __name__ == "__main__":
    main()
