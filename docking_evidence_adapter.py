"""Pure adapter for EDAPGui docking evidence. No capture, IO, or game input.
OCR strings must be from narrowly cropped *selected* rows, not whole panels.
Status data uses StatusParser.get_cleaned_data() shape. A future adapter must
supply independently measured HUD speed/distance and actual foreground HWND.
"""
from dataclasses import dataclass
import math
import re
from docking_validation_lab import DockingGate, Evidence, Station, State, normalized

# EDAP_data flags duplicated intentionally to avoid import side effects.
MAIN_SHIP = 1 << 24
FORBIDDEN_FLAGS = ((1 << 0) | (1 << 1) | (1 << 4) | (1 << 17) |
                   (1 << 22) | (1 << 23) | (1 << 30))
TAB_LABEL = {"en": "contacts", "ru": "\u043a\u043e\u043d\u0442\u0430\u043a\u0442\u044b"}
CANONICAL = {"en": "request docking", "ru": "\u0437\u0430\u043f\u0440\u043e\u0441\u0438\u0442\u044c \u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0443"}


def row_text(tokens):
    """Strictly compare OCR text from a caller-verified single selected row."""
    if not isinstance(tokens, (tuple, list)) or not tokens:
        return ""
    if any(not isinstance(value, str) or not value.strip() for value in tokens):
        return ""
    return normalized(" ".join(tokens))


def distance_km(tokens):
    """Bounded full-string match: reject missing units, OCR guesses, ambiguity."""
    v = row_text(tokens)
    m = re.fullmatch(r"(\d{1,6}(?:[.,]\d{1,3})?)\s*(km|m|\u043a\u043c|\u043c)", v)
    if m is None:
        return None
    n = float(m.group(1).replace(",", "."))
    return n/1000 if m.group(2) in ("m", "\u043c") else n


@dataclass(frozen=True)
class LocaleEvidence:
    language: str
    request_label: str
    # True only after matching the visible label to a fixture for this build.
    verified: bool = False


@dataclass(frozen=True)
class Cursor:
    generation: str
    sequence: int


@dataclass(frozen=True)
class PanelObservation:
    tab_tokens: list[str] | None
    contact_tokens: list[str] | None
    action_tokens: list[str] | None
    distance_tokens: list[str] | None
    distance_target: str
    distance_observed_at: float
    panel_observed_at: float
    status_observed_at: float
    contact_selected: bool
    action_selected: bool
    action_enabled: bool
    foreground_hwnd: int | None
    game_hwnd: int | None
    speed_mps: float | None
    speed_observed_at: float


class DockingAdapter:
    def __init__(self, station: Station, system_address: int, locale: LocaleEvidence,
                 max_age_seconds: float = 1.5):
        self.gate = DockingGate(station)
        self.system_address = system_address
        self.locale = locale
        self.max_age_seconds = max_age_seconds
        self.cursor = None
        self.last_now = None

    def _clock(self, now):
        if not math.isfinite(now) or (self.last_now is not None and now < self.last_now):
            return self.gate.fail("invalid_monotonic_clock")
        self.last_now = now
        return True

    def _fresh(self, then, now):
        return math.isfinite(then) and 0 <= now-then <= self.max_age_seconds

    def begin(self, status: dict, ship_state: dict, obs: PanelObservation,
              tail: Cursor, now: float):
        """Return permission token for exactly one final Select; no IO performed.
        Caller must acquire evidence and current journal tail immediately before
        Select; any journal generation change or intervening state change aborts.
        """
        if self.gate.state != State.READY:
            return False
        if not self._clock(now):
            return False
        if (not tail.generation or type(tail.sequence) is not int or tail.sequence < 0):
            return self.gate.fail("invalid_cursor")
        if self.locale.language not in CANONICAL or not self.locale.verified or not self.locale.request_label.strip():
            return self.gate.fail("unverified_locale_action")
        if not all(self._fresh(ts, now) for ts in (obs.panel_observed_at, obs.status_observed_at,
                                                  obs.distance_observed_at, obs.speed_observed_at)):
            return self.gate.fail("stale_evidence")
        f = status.get("Flags")
        if type(f) is not int or not f & MAIN_SHIP or f & FORBIDDEN_FLAGS:
            return self.gate.fail("invalid_ship_flags")
        if (status.get("Destination_System") != self.system_address
                or ship_state.get("status") != "in_space"):
            return self.gate.fail("wrong_system_or_flight_state")
        name = self.gate.station.name
        if normalized(obs.distance_target) != normalized(name):
            return self.gate.fail("distance_wrong_target")
        action_found = row_text(obs.action_tokens) == normalized(self.locale.request_label)
        if not action_found:
            return self.gate.fail("action_label_mismatch")
        if not obs.contact_selected or not obs.action_selected:
            return self.gate.fail("selection_unverified")
        stationary = (obs.speed_mps is not None and math.isfinite(obs.speed_mps)
                      and 0 <= obs.speed_mps <= 1.0)
        ev = Evidence(ship_state.get("cur_star_system", ""), status.get("Destination_Name", ""),
                      row_text(obs.contact_tokens), CANONICAL[self.locale.language],
                      row_text(obs.tab_tokens) == TAB_LABEL[self.locale.language],
                      obs.action_enabled, bool(obs.game_hwnd and obs.game_hwnd == obs.foreground_hwnd),
                      status.get("GuiFocus"), True, stationary, distance_km(obs.distance_tokens),
                      self.locale.language)
        if self.gate.begin(ev, tail.sequence, now):
            self.cursor = tail
            return True
        return False

    def tick(self, now: float, foreground: bool):
        if self._clock(now):
            self.gate.tick(now, foreground)

    def accept_event(self, cursor: Cursor, event: dict, now: float, foreground: bool):
        if self.gate.state not in (State.REQUESTED, State.GRANTED):
            return
        self.tick(now, foreground)
        if self.gate.state not in (State.REQUESTED, State.GRANTED):
            return
        if cursor.generation != self.cursor.generation:
            return self.gate.fail("journal_rotated")
        if type(cursor.sequence) is not int or cursor.sequence < 0:
            return self.gate.fail("invalid_cursor")
        if cursor.sequence <= self.cursor.sequence:
            return  # same offset replay or stale history
        if cursor.sequence != self.cursor.sequence + 1:
            return self.gate.fail("journal_sequence_gap")
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            return self.gate.fail("invalid_journal_event")
        self.cursor = cursor
        self.gate.event(cursor.sequence, event, now, foreground)
