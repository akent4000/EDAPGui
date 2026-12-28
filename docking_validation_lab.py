"""Offline-only docking evidence gate for the Elite Dangerous game.
No IO, real-time clock, keyboard, OCR, game or network access. The caller must
supply fresh verified observations, a monotonic timer and journal offsets.
"""
from dataclasses import dataclass
from enum import Enum
import math


class State(str, Enum):
    READY = "ready"
    REQUESTED = "requested"
    GRANTED = "granted"
    COMPLETE = "complete"
    FAILED = "failed"


def normalized(value):
    return " ".join(str(value).replace("\u2019", "'").split()).casefold()


@dataclass(frozen=True)
class Station:
    system: str
    name: str
    market_id: int


@dataclass(frozen=True)
class Evidence:
    system: str
    destination: str
    selected_contact: str
    action: str
    contacts_verified: bool
    action_enabled: bool
    foreground: bool
    gui_focus: int
    normal_space: bool
    stationary: bool
    distance_km: float | None
    action_locale: str = "en"


class DockingGate:
    def __init__(self, station: Station, grant_seconds=12.0, dock_seconds=240.0):
        self.station = station
        self.state = State.READY
        self.reason = ""
        self.cursor = -1
        self.request_confirmed = False
        self.deadline = 0.0
        self.landing_pad = None
        self.grant_seconds = grant_seconds
        self.dock_seconds = dock_seconds

    def fail(self, reason):
        if self.state not in (State.COMPLETE, State.FAILED):
            self.state, self.reason = State.FAILED, reason
        return False

    def begin(self, evidence: Evidence, cursor: int, now: float):
        """Returns one action token only; caller may send exactly one Select.
        Cursor must be captured at the tail immediately before that input.
        A failed request never automatically retries, even for Distance.
        """
        if self.state != State.READY:
            return False
        allowed_action = {"en": "request docking", "ru": "\u0437\u0430\u043f\u0440\u043e\u0441\u0438\u0442\u044c \u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0443"}.get(evidence.action_locale)
        checks = [evidence.foreground, evidence.gui_focus == 2,
                  evidence.contacts_verified, evidence.action_enabled,
                  allowed_action is not None and normalized(evidence.action) == allowed_action,
                  evidence.normal_space, evidence.stationary,
                  normalized(evidence.system) == normalized(self.station.system),
                  normalized(evidence.destination) == normalized(self.station.name),
                  normalized(evidence.selected_contact) == normalized(self.station.name),
                  evidence.distance_km is not None and math.isfinite(evidence.distance_km)
                  and 0 <= evidence.distance_km <= 7.5]
        if not all(checks):
            return self.fail("unverified_preconditions")
        self.state, self.cursor = State.REQUESTED, cursor
        self.deadline = now + self.grant_seconds
        return True

    def tick(self, now, foreground=True):
        if self.state not in (State.REQUESTED, State.GRANTED):
            return
        if not foreground:
            self.fail("foreground_lost")
        elif now >= self.deadline:
            self.fail("grant_timeout" if self.state == State.REQUESTED else "dock_timeout")

    def event(self, cursor: int, event: dict, now: float, foreground=True):
        self.tick(now, foreground)
        if self.state not in (State.REQUESTED, State.GRANTED) or cursor <= self.cursor:
            return
        self.cursor = cursor
        kind = event.get("event")
        if kind in ("Undocked", "SupercruiseEntry", "FSDJump", "Died", "Shutdown"):
            self.fail("unexpected_" + kind)
            return
        if kind not in ("DockingRequested", "DockingGranted", "DockingDenied", "DockingCancelled", "Docked"):
            return
        if (normalized(event.get("StationName", "")) != normalized(self.station.name)
                or event.get("MarketID") != self.station.market_id):
            self.fail("wrong_station")
            return
        if "StarSystem" in event and normalized(event["StarSystem"]) != normalized(self.station.system):
            self.fail("wrong_system")
            return
        if kind == "DockingRequested":
            if self.request_confirmed or self.state != State.REQUESTED:
                self.fail("duplicate_request")
            else:
                self.request_confirmed = True
        elif kind in ("DockingDenied", "DockingCancelled"):
            self.fail(kind + ":" + str(event.get("Reason", "")))
        elif kind == "DockingGranted":
            pad = event.get("LandingPad")
            if self.state != State.REQUESTED or not self.request_confirmed or type(pad) is not int or pad <= 0:
                self.fail("unverified_grant")
            else:
                self.state, self.landing_pad = State.GRANTED, pad
                self.deadline = now + self.dock_seconds
        elif kind == "Docked":
            if self.state != State.GRANTED or not event.get("StarSystem"):
                self.fail("unverified_docked")
            else:
                self.state = State.COMPLETE
