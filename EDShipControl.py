from __future__ import annotations

from typing import TypedDict

from EDAP_data import *
from RPYLineEditor import convert_curve_to_float, convert_curve_to_str, closest_angle
from Screen import set_focus_elite_window
from StatusParser import StatusParser
from time import sleep
import json
from datetime import datetime, timezone
from rpy_guard import (DEFAULTS as RPY_DEFAULTS, OFFSET as RPY_OFFSET,
                       finite as rpy_finite, plan_motion as rpy_plan_motion,
                       observation_source as rpy_observation_source,
                       target_verified as rpy_target_verified,
                       validated_sample as rpy_validated_sample,
                       plausible_rate as rpy_plausible_rate,
                       safe_curve_points as rpy_safe_curve_points)


def scale(inp: float, in_min: float, in_max: float, out_min: float, out_max: float, clamp: bool) -> float:
    """ Does scaling of the input based on input and output min/max.
    @param inp: The input, typically with the range in_min to in_max, but can extend outside.
    @param in_min: The min input value.
    @param in_max: The max input value.
    @param out_min: The min output value.
    @param out_max: The max output value.
    @param clamp: Clamp the output to out_min and out_max.
    @return: The calculated input interpolated or extrapolated by the given ranges.
    """
    x = (inp - in_min) / (in_max - in_min) * (out_max - out_min) + out_min
    if clamp:
        return max(min(x, out_max), out_min)
    else:
        return x


class CompassTargetOffset(TypedDict):
    """
    Dictionary containing navigation (compass) and/or Target information.
    """
    roll: float
    pit: float
    yaw: float
    tar_occ: bool
    tar_behind: bool
    used_nav: bool
    used_tar: bool


class ThrottleDemand(TypedDict):
    """
    Dictionary containing target information.
    """
    RollRate: dict[str, float]
    PitchRate: dict[str, float]
    YawRate: dict[str, float]


class EDShipControl:
    """ Handles ship control, FSD, SC, etc. """

    def __init__(self, ed_ap, screen, keys, cb):
        self.ap = ed_ap
        self.ocr = ed_ap.ocr
        self.screen = screen
        self.keys = keys
        self.ap_ckb = cb
        self.status_parser = StatusParser()

    def _add_rpy_curve_point(self, axis, angle, rate):
        """One atomic update at the measured angle, only into a valid curve."""
        nominal = self._rpy_nominal(axis)
        if not rpy_plausible_rate(angle, rate, nominal, training=True):
            self.ap_ckb('log', f'RPY {axis}: refused invalid sample before storage.')
            return False
        throttle = self.get_throttle_demand_dict()
        rate_key = axis.title() + 'Rate'
        if not isinstance(throttle, dict) or rpy_safe_curve_points(throttle.get(rate_key), nominal) is None:
            self.ap_ckb('log', f'RPY {axis}: refused curve update; existing curve invalid.')
            return False
        c = convert_curve_to_float(throttle[rate_key])
        a = closest_angle(angle)
        c[a] = round(rate, 2)
        new_curve = convert_curve_to_str(c)
        # Rounding an angle can cross the large-angle threshold; validate
        # the complete would-be curve before mutating the existing config.
        if (not rpy_plausible_rate(a, c[a], nominal, training=True)
                or rpy_safe_curve_points(new_curve, nominal) is None):
            self.ap_ckb('log', f'RPY {axis}: refused rounded sample; curve unchanged.')
            return False
        throttle[rate_key] = new_curve
        self.ap_ckb('log', f'Added a point to the {self.ap.speed_demand} '
                           f'{axis.title()} curve at {a} deg, {round(rate, 2)} deg/s.')
        return True

    def add_to_roll_curve(self, angle: float, rate: float):
        return self._add_rpy_curve_point('roll', angle, rate)

    def add_to_pitch_curve(self, angle: float, rate: float):
        return self._add_rpy_curve_point('pitch', angle, rate)

    def add_to_yaw_curve(self, angle: float, rate: float):
        return self._add_rpy_curve_point('yaw', angle, rate)

    def get_throttle_demand_dict(self) -> ThrottleDemand | None:
        """
        Gets the current RPY tuning curve for the current ship. Or None if neither are valid.
        @return: The ThrottleDemand dict containing the RPY curves:
            {   'RollRate': dict[str, float],
                'PitchRate': dict[str, float],
                'YawRate': dict[str, float] }
        """
        # Check if a ship config loaded
        if self.ap.current_ship_cfg:
            # Check the throttle demand is in the ship config
            if self.ap.speed_demand in self.ap.current_ship_cfg:
                # Select the throttle demand
                throttle_demand = self.ap.current_ship_cfg[self.ap.speed_demand]
                return throttle_demand

        return None

    def goto_cockpit_view(self) -> bool:
        """ Goto cockpit view.
        @return: True once complete.
        """
        if self.status_parser.get_gui_focus() == GuiFocusNoFocus:
            return True

        # Go down to cockpit view
        while not self.status_parser.get_gui_focus() == GuiFocusNoFocus:
            self.keys.send("UI_Back")  # make sure back in cockpit view

        return True

    def _rpy_nominal(self, axis):
        """Independent ship defaults, not the possibly poisoned fitted curve."""
        ship = getattr(self.ap, 'current_ship_type', None)
        rate_key = axis.title() + 'Rate'
        speed = getattr(self.ap, 'speed_demand', None)
        normal = ship_rpy_sc_50.get(ship, {}).get(rate_key, RPY_DEFAULTS[axis])
        faster = ship_rpy_sc_100.get(ship, {}).get(rate_key, normal)
        if speed == 'SCSpeed100':
            return faster
        if speed == 'SCSpeed75':
            return (normal + faster) / 2.0
        return normal

    def _rpy_training_identity(self):
        """Single bounded, read-only status observation; no parser retry loop.

        Training stays frozen if proof is incomplete. An unchanged/missing
        Status is acceptable for other flight logic but not for learning.
        """
        try:
            with open(self.status_parser.file_path, encoding='utf-8') as fp:
                raw = json.load(fp)
            flags = raw['Flags']
            if type(flags) is not int or not flags & FlagsInMainShip:
                return None
            blocked = (FlagsDocked | FlagsLanded | FlagsFsdCharging | FlagsFsdJump |
                       FlagsIsInDanger | FlagsBeingInterdicted | FlagsOverHeating | FlagsFlightAssistOff)
            if flags & blocked or raw.get('GuiFocus') != 0:
                return None
            stamp = datetime.fromisoformat(raw['timestamp'].replace('Z', '+00:00'))
            age = (datetime.now(timezone.utc) - stamp).total_seconds()
            if not 0 <= age <= 15:
                return None
            dest = raw['Destination']
            if (type(dest['System']) is not int or dest['System'] <= 0 or
                type(dest['Body']) is not int or dest['Body'] < 0 or
                not isinstance(dest['Name'], str) or not dest['Name']):
                return None
            speed = self.ap.speed_demand
            if (not isinstance(speed, str) or speed not in
                ('Speed0', 'Speed50', 'Speed75', 'Speed100',
                 'SCSpeed0', 'SCSpeed50', 'SCSpeed75', 'SCSpeed100') or
                     speed.startswith('SC') != bool(flags & FlagsSupercruise)):
                return None
            cfg = self.ap.current_ship_cfg
            ship = getattr(self.ap, 'current_ship_type', None)
            if ship not in ship_rpy_sc_50 or not isinstance(cfg, dict):
                return None
            return (dest['System'], dest['Body'], dest['Name'], speed, ship,
                    id(cfg), id(cfg.get(speed)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _rpy_move(self, axis, deg, auto_tune=False, cur_deg=None, *, prior_observation=None):
        """Perform one native movement; closed-loop commands originate from a
        target observation and must reacquire it before issuing every pulse.

        cur_deg=None preserves deliberate open-loop maneuvers such as departure
        pitch or occlusion recovery. Those cannot train or silently truncate
        an angle. Closed-loop callers must consume/re-observe the result.
        """
        key = RPY_OFFSET[axis]
        closed = cur_deg is not None
        if not rpy_finite(deg) or (closed and not rpy_finite(cur_deg)):
            raise ValueError(f'Invalid RPY {axis} angle')
        if auto_tune is True and not closed:
            raise ValueError('RPY auto-tune requires a closed-loop observation')
        before = None
        identity = None
        learning = closed and auto_tune is True and rpy_target_verified(prior_observation)
        if closed:
            if self.ap.speed_demand is None:
                self.ap_ckb('log', f'RPY {axis} refused: throttle mode unknown')
                return None
            if prior_observation is not None and rpy_observation_source(prior_observation) is None:
                self.ap_ckb('log', f'RPY {axis} refused: prior target observation unsafe')
                return None
            if learning:
                identity = self._rpy_training_identity()
            before = self.ap.get_compass_target_offset()
            fresh_source = rpy_observation_source(before)
            if fresh_source is None or (rpy_target_verified(prior_observation) and fresh_source != 'target'):
                self.ap_ckb('log', f'RPY {axis} refused: target lost, occluded or source changed')
                return None
            # Recompute demand from the new observation rather than steering
            # from an old pitch/yaw read made before a preceding axis pulse.
            setpoint = cur_deg - deg
            deg = before[key] - setpoint
            if not rpy_finite(deg) or abs(deg) > 180:
                self.ap_ckb('log', f'RPY {axis} refused: invalid fresh demand')
                return None
        else:
            if self.ap.speed_demand is None:
                self.ap.set_throttle_50()
            setpoint = 0.0

        nominal = self._rpy_nominal(axis)
        throttle = self.get_throttle_demand_dict()
        rate_key = axis.title() + 'Rate'
        curve = throttle.get(rate_key) if isinstance(throttle, dict) else None
        plan = rpy_plan_motion(deg, nominal, curve, closed_loop=closed)
        if plan.reason == 'already_aligned':
            return before if closed else self.ap.get_compass_target_offset()
        if plan.seconds <= 0:
            # Open-loop callers cannot distinguish a zero movement from a
            # completed maneuver; raise instead of falsely reporting success.
            if not closed:
                raise RuntimeError(f'RPY {axis} refused: {plan.reason}')
            self.ap_ckb('log', f'RPY {axis} refused: {plan.reason}')
            return None
        if plan.fallback:
            self.ap_ckb('log', f'RPY {axis}: invalid/missing curve; independent ship default used; training frozen.')
        if plan.clipped:
            self.ap_ckb('log', f'RPY {axis}: bounded hold to {plan.seconds:.2f} s; re-observing.')
        positive, negative = {
            'roll': ('RollRightButton', 'RollLeftButton'),
            'pitch': ('PitchUpButton', 'PitchDownButton'),
            'yaw': ('YawRightButton', 'YawLeftButton'),
        }[axis]
        self.keys.send(positive if deg > 0 else negative, hold=plan.seconds)

        # Stabilize, then always obtain a new observation before the caller
        # can make its next decision. Never train using a clipped pulse.
        dly = scale(abs(deg), 0.0, 45.0 if axis == 'roll' else 30.0,
                    0.5, 1.0 if axis == 'roll' else 0.75, True)
        sleep(dly)
        after = self.ap.get_compass_target_offset()
        if learning and identity is not None:
            # Refuse a changed ship/target/throttle mode, even if a visually
            # plausible HUD marker remains.
            stable = identity == self._rpy_training_identity()
            close = 8.0 if axis == 'roll' else 0.5
            sample = rpy_validated_sample(axis, before, after, deg, plan, nominal,
                                          prior=prior_observation, context_stable=stable)
            if sample and abs(setpoint - after[key]) > close:
                angle, rate = sample
                # Store only the measured angle, never the much larger
                # commanded angle from a failed or truncated correction.
                getattr(self, 'add_to_' + axis + '_curve')(angle, rate)
            elif not sample:
                self.ap_ckb('log', f'RPY {axis}: measurement rejected; curve unchanged.')
        return after

    def roll_clockwise_anticlockwise(self, deg: float, auto_tune: bool = False,
                                    cur_deg: float | None = None, *, prior_observation=None
                                    ) -> CompassTargetOffset | None:
        return self._rpy_move('roll', deg, auto_tune, cur_deg, prior_observation=prior_observation)

    def pitch_up_down(self, deg: float, auto_tune: bool = False,
                      cur_deg: float | None = None, *, prior_observation=None
                      ) -> CompassTargetOffset | None:
        return self._rpy_move('pitch', deg, auto_tune, cur_deg, prior_observation=prior_observation)

    def yaw_right_left(self, deg: float, auto_tune: bool = False,
                       cur_deg: float | None = None, *, prior_observation=None
                       ) -> CompassTargetOffset | None:
        return self._rpy_move('yaw', deg, auto_tune, cur_deg, prior_observation=prior_observation)

    def ship_calibrate_roll(self):
        """ Performs ship roll tuning by pitching 360 degrees.
        If the ship does not rotate enough, decrease the roll value.
        If the ship rotates too much, increase the roll value.
        """
        self.ap_ckb('log', "Starting Roll Tuning.")

        if not self.ap.speed_demand or self.ap.speed_demand == '':
            self.ap_ckb('log', "WARNING: Set speed before tuning.")
            return

        if not self.ap.current_ship_cfg:
            return

        if self.ap.speed_demand not in self.ap.current_ship_cfg:
            self.ap.current_ship_cfg[self.ap.speed_demand] = dict()

        # Clear existing data
        self.ap.current_ship_cfg[self.ap.speed_demand]['RollRate'] = dict()

        test_time = 0.05
        delta = 0.0
        for targ_ang in [2.0, 3.0, 5.0, 8.0, 13.0, 21.0, 34.0, 55.0, 89.0, 144.0]:
            while 1:
                set_focus_elite_window()
                off = self.ap.get_compass_target_offset()
                if not off:
                    break

                # Clear the overlays before moving
                if self.ap.debug_overlay:
                    self.ap.overlay.overlay_remove_rect('compass')
                    self.ap.overlay.overlay_remove_floating_text('compass')
                    self.ap.overlay.overlay_remove_floating_text('nav')
                    self.ap.overlay.overlay_remove_floating_text('nav_beh')
                    self.ap.overlay.overlay_remove_floating_text('compass_rpy')
                    self.ap.overlay.overlay_paint()

                if off['roll'] > 0:
                    self.keys.send('RollRightButton', hold=test_time)
                else:
                    self.keys.send('RollLeftButton', hold=test_time)

                sleep(1)

                off2 = self.ap.get_compass_target_offset()
                if not off2:
                    break

                delta_lst = delta
                delta = round(abs(off2['roll'] - off['roll']), 1)

                test_time = test_time * 1.04
                rate = round(delta / test_time, 2)
                if delta >= targ_ang and delta > delta_lst:
                    self.ap.current_ship_cfg[self.ap.speed_demand]['RollRate'][str(delta)] = rate

                    print(f"Roll Angle: {round(delta, 1)}: Time: {round(test_time, 2)} Rate: {rate}")
                    self.ap_ckb('log', f"Roll Angle: {round(delta, 1)}: Time: {round(test_time, 2)} Rate: {rate}")
                    break
                else:
                    print(f"Ignored Roll Angle: {round(delta, 1)}: Time: {round(test_time, 2)} Rate: {rate}")

        self.ap_ckb('log', "Completed Roll Tuning. Remember to Save.")

    def ship_calibrate_pitch(self):
        """ Performs a ship pitch tuning by pitching 360 degrees.
        If the ship does not rotate enough, decrease the pitch value.
        If the ship rotates too much, increase the pitch value.
        """
        self.ap_ckb('log', "Starting Pitch Tuning.")

        if not self.ap.speed_demand or self.ap.speed_demand == '':
            self.ap_ckb('log', "WARNING: Set speed before tuning.")
            return

        if not self.ap.current_ship_cfg:
            return

        if self.ap.speed_demand not in self.ap.current_ship_cfg:
            self.ap.current_ship_cfg[self.ap.speed_demand] = dict()

        # Clear existing data
        self.ap.current_ship_cfg[self.ap.speed_demand]['PitchRate'] = dict()

        test_time = 0.05
        delta = 0.0
        for targ_ang in [0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 16.0, 32.0, 60.0, 90.0, 120.0]:
            while 1:
                set_focus_elite_window()
                off = self.ap.get_compass_target_offset()
                if not off:
                    print(f"Target lost")
                    break

                # Clear the overlays before moving
                if self.ap.debug_overlay:
                    self.ap.overlay.overlay_remove_rect('target')
                    self.ap.overlay.overlay_remove_floating_text('target')
                    self.ap.overlay.overlay_remove_floating_text('target_occ')
                    self.ap.overlay.overlay_remove_floating_text('target_rpy')
                    self.ap.overlay.overlay_paint()

                if off['pit'] > 0:
                    self.keys.send('PitchUpButton', hold=test_time)
                else:
                    self.keys.send('PitchDownButton', hold=test_time)

                sleep(1)

                off2 = self.ap.get_compass_target_offset()
                if not off2:
                    print(f"Target lost")
                    break

                delta_lst = delta
                delta = round(abs(off2['pit'] - off['pit']), 1)

                test_time = test_time * 1.04
                rate = round(delta / test_time, 2)
                if delta >= targ_ang and delta > delta_lst:
                    self.ap.current_ship_cfg[self.ap.speed_demand]['PitchRate'][str(delta)] = rate

                    print(f"Pitch Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")
                    self.ap_ckb('log', f"Pitch Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")
                    break
                else:
                    print(f"Ignored Pitch Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")

        self.ap_ckb('log', "Completed Pitch Tuning. Remember to Save.")

    def ship_calibrate_yaw(self):
        """ Performs a ship yaw tuning by pitching 360 degrees.
        If the ship does not rotate enough, decrease the yaw value.
        If the ship rotates too much, increase the yaw value.
        """
        self.ap_ckb('log', "Starting Yaw Tuning.")

        if not self.ap.speed_demand or self.ap.speed_demand == '':
            self.ap_ckb('log', "WARNING: Set speed before tuning.")
            return

        if not self.ap.current_ship_cfg:
            return

        if self.ap.speed_demand not in self.ap.current_ship_cfg:
            self.ap.current_ship_cfg[self.ap.speed_demand] = dict()

        # Clear existing data
        self.ap.current_ship_cfg[self.ap.speed_demand]['YawRate'] = dict()

        test_time = 0.07
        delta = 0.0
        for targ_ang in [0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 16.0, 32.0, 60.0, 90.0, 120.0]:
            while 1:
                set_focus_elite_window()
                off = self.ap.get_compass_target_offset()
                if not off:
                    break

                # Clear the overlays before moving
                if self.ap.debug_overlay:
                    self.ap.overlay.overlay_remove_rect('target')
                    self.ap.overlay.overlay_remove_floating_text('target')
                    self.ap.overlay.overlay_remove_floating_text('target_occ')
                    self.ap.overlay.overlay_remove_floating_text('target_rpy')
                    self.ap.overlay.overlay_paint()

                if off['yaw'] > 0:
                    self.keys.send('YawRightButton', hold=test_time)
                else:
                    self.keys.send('YawLeftButton', hold=test_time)

                sleep(1)

                off2 = self.ap.get_compass_target_offset()
                if not off2:
                    break

                delta_lst = delta
                delta = round(abs(off2['yaw'] - off['yaw']), 1)

                test_time = test_time * 1.05
                rate = round(delta / test_time, 2)
                if delta >= targ_ang and delta > delta_lst:
                    self.ap.current_ship_cfg[self.ap.speed_demand]['YawRate'][str(delta)] = rate

                    print(f"Yaw Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")
                    self.ap_ckb('log', f"Yaw Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")
                    break
                else:
                    print(f"Ignored Yaw Angle: {delta}: Time: {round(test_time, 2)} Rate: {rate}")

        self.ap_ckb('log', "Completed Yaw Tuning. Remember to Save.")

    def ship_tst_roll(self, angle: float):
        """ Performs a ship roll test by pitching 360 degrees.
        If the ship does not rotate enough, decrease the roll value.
        If the ship rotates too much, increase the roll value.
        @param angle: The angle to move in degrees.
        @return: N/A
        """
        # if not self.ap.status.get_flag(FlagsSupercruise):
        #     self.ap_ckb('log', "Enter Supercruise and try again.")
        #     return
        #
        # if self.ap.jn.ship_state()['target'] is None:
        #     self.ap_ckb('log', "Select a target system and try again.")
        #     return

        set_focus_elite_window()
        sleep(0.25)
        # self.ap.set_speed_50()
        self.roll_clockwise_anticlockwise(angle)

    def ship_tst_pitch(self, angle: float):
        """ Performs a ship pitch test by pitching 360 degrees.
        If the ship does not rotate enough, decrease the pitch value.
        If the ship rotates too much, increase the pitch value.
        @param angle: The angle to move in degrees.
        @return: N/A
        """
        # if not self.ap.status.get_flag(FlagsSupercruise):
        #     self.ap_ckb('log', "Enter Supercruise and try again.")
        #     return
        #
        # if self.ap.jn.ship_state()['target'] is None:
        #     self.ap_ckb('log', "Select a target system and try again.")
        #     return

        set_focus_elite_window()
        sleep(0.25)
        # self.ap.set_speed_50()
        self.pitch_up_down(angle)

    def ship_tst_yaw(self, angle: float):
        """ Performs a ship yaw test by pitching 360 degrees.
        If the ship does not rotate enough, decrease the yaw value.
        If the ship rotates too much, increase the yaw value.
        @param angle: The angle to move in degrees.
        @return: N/A
        """
        # if not self.ap.status.get_flag(FlagsSupercruise):
        #     self.ap_ckb('log', "Enter Supercruise and try again.")
        #     return
        #
        # if self.ap.jn.ship_state()['target'] is None:
        #     self.ap_ckb('log', "Select a target system and try again.")
        #     return

        set_focus_elite_window()
        sleep(0.25)
        # self.ap.set_speed_50()
        self.yaw_right_left(angle)


def main():
    pass


if __name__ == "__main__":
    main()
