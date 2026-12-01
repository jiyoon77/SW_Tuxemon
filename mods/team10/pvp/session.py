# SPDX-License-Identifier: GPL-3.0
# team10: State of one PvP battle (turns, remote actions, timeout, sync).
from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from mods.team10.pvp import protocol
from mods.team10.pvp.protocol import ROLE_GUEST, ROLE_HOST

logger = logging.getLogger(__name__)

TURN_TIMEOUT_SECONDS = 30.0

# (side, slot) -> monster-like object with current_hp and status handler
MonsterLookup = Callable[[str, int], Any]
StatusFactory = Callable[[str, Any], Any]


def new_battle_id() -> str:
    return uuid.uuid4().hex


@dataclass
class SyncMismatch:
    turn: int
    side: str
    slot: int
    field: str
    local: Any
    host: Any


@dataclass
class PvpSession:
    battle_id: str
    opponent_cuuid: str
    role: str
    my_name: str = ""
    opponent_name: str = ""
    seed: int = 0
    turn: int = 1
    turn_timeout: float = TURN_TIMEOUT_SECONDS
    remote_actions: dict[int, dict[str, Any]] = field(default_factory=dict)
    turn_started_at: float | None = None
    finished: bool = False

    def __post_init__(self) -> None:
        if self.role not in (ROLE_HOST, ROLE_GUEST):
            raise ValueError(f"role must be host or guest, got {self.role!r}")

    # --- identity -----------------------------------------------------------

    @property
    def is_host(self) -> bool:
        return self.role == ROLE_HOST

    @property
    def my_side(self) -> str:
        return self.role

    @property
    def opponent_side(self) -> str:
        return ROLE_GUEST if self.is_host else ROLE_HOST

    def accepts(self, payload: Any) -> bool:
        """True if the payload belongs to this battle; logs and ignores others."""
        battle_id = payload.get("battle_id") if isinstance(payload, dict) else None
        if battle_id != self.battle_id:
            logger.debug(
                f"Ignoring PvP message for battle {battle_id!r} "
                f"(current {self.battle_id!r})"
            )
            return False
        return True

    # --- turns --------------------------------------------------------------

    def start_turn(self, now: float) -> None:
        self.turn_started_at = now

    def next_turn(self, now: float | None = None) -> int:
        self.remote_actions.pop(self.turn, None)
        self.turn += 1
        self.turn_started_at = now
        return self.turn

    def is_timed_out(self, now: float) -> bool:
        if self.turn_started_at is None:
            return False
        return now - self.turn_started_at >= self.turn_timeout

    # --- actions ------------------------------------------------------------

    def make_action(self, kind: str, slug: str, target: int) -> dict[str, Any]:
        return protocol.validate(
            protocol.PVP_ACTION,
            {
                "battle_id": self.battle_id,
                "turn": self.turn,
                "kind": kind,
                "slug": slug,
                "target": target,
            },
        )

    def store_remote_action(self, payload: Any) -> bool:
        """
        Keep the opponent's action for its turn.

        Returns False (and keeps the first one) for a wrong battle_id, an
        invalid payload, a past turn, or a duplicate for the same turn.
        """
        action = protocol.parse(protocol.PVP_ACTION, payload)
        if action is None or not self.accepts(action):
            return False
        turn = action["turn"]
        if turn < self.turn:
            logger.debug(f"Ignoring PvP action for past turn {turn} (now {self.turn})")
            return False
        if turn in self.remote_actions:
            logger.debug(f"Ignoring duplicate PvP action for turn {turn}")
            return False
        self.remote_actions[turn] = action
        return True

    def peek_remote_action(self, turn: int | None = None) -> dict[str, Any] | None:
        return self.remote_actions.get(self.turn if turn is None else turn)

    def pop_remote_action(self, turn: int | None = None) -> dict[str, Any] | None:
        return self.remote_actions.pop(self.turn if turn is None else turn, None)

    def default_action(self, technique_slugs: Iterable[str], target: int = 0) -> dict[str, Any]:
        """Action used when the turn timer runs out: first usable technique."""
        for slug in technique_slugs:
            return self.make_action("tech", slug, target)
        # No usable technique: give up the battle rather than stall it.
        return self.make_action("forfeit", "", 0)

    # --- end of battle --------------------------------------------------------

    def make_end(self, reason: str, winner: str, winner_side: str | None = None) -> dict[str, Any]:
        self.finished = True
        end = {"battle_id": self.battle_id, "reason": reason, "winner": winner}
        if winner_side is not None:
            end["winner_side"] = winner_side
        return protocol.validate(protocol.PVP_END, end)

    def on_disconnect(self, cuuid: str) -> dict[str, Any] | None:
        """If the opponent left, the remaining player wins."""
        if self.finished or cuuid != self.opponent_cuuid:
            return None
        return self.make_end("disconnect", self.my_name)

    def on_timeout_forfeit(self) -> dict[str, Any]:
        return self.make_end("timeout", self.opponent_name)

    # --- sync ---------------------------------------------------------------

    def make_sync(
        self, monsters: Iterable[tuple[str, int, Any]]
    ) -> dict[str, Any]:
        """
        Host only: snapshot of (side, slot, monster) for PVP_SYNC.
        """
        entries = []
        for side, slot, mon in monsters:
            entries.append(
                {
                    "side": side,
                    "slot": slot,
                    "hp": int(mon.current_hp),
                    "status": [s.slug for s in mon.status.get_statuses()],
                    "fainted": bool(mon.is_fainted),
                }
            )
        return protocol.validate(
            protocol.PVP_SYNC,
            {"battle_id": self.battle_id, "turn": self.turn, "monsters": entries},
        )

    def apply_sync(
        self,
        payload: Any,
        lookup: MonsterLookup,
        status_factory: StatusFactory | None = None,
    ) -> list[SyncMismatch] | None:
        """
        Guest: compare with the host snapshot and overwrite any difference.

        Returns the list of mismatches (empty if all equal), or None if the
        payload was rejected.
        """
        sync = protocol.parse(protocol.PVP_SYNC, payload)
        if sync is None or not self.accepts(sync):
            return None
        if status_factory is None:
            from tuxemon.status.status import Status

            status_factory = Status.create

        mismatches: list[SyncMismatch] = []
        for entry in sync["monsters"]:
            side, slot = entry["side"], entry["slot"]
            mon = lookup(side, slot)
            if mon is None:
                logger.warning(f"PvP sync: no monster at {side}[{slot}]")
                continue

            local_status = [s.slug for s in mon.status.get_statuses()]
            local_fainted = bool(mon.is_fainted)
            if local_fainted != entry["fainted"]:
                mismatches.append(SyncMismatch(sync["turn"], side, slot, "fainted", local_fainted, entry["fainted"]))
            if mon.current_hp != entry["hp"]:
                mismatches.append(SyncMismatch(sync["turn"], side, slot, "hp", mon.current_hp, entry["hp"]))
                mon.current_hp = entry["hp"]
            if local_status != entry["status"]:
                mismatches.append(SyncMismatch(sync["turn"], side, slot, "status", local_status, entry["status"]))
                mon.status.status = [status_factory(slug, mon) for slug in entry["status"]]

        for m in mismatches:
            logger.warning(
                f"PvP sync mismatch turn={m.turn} monster={m.side}[{m.slot}] "
                f"{m.field}: local={m.local!r} host={m.host!r}"
            )
        return mismatches


def side_monsters(side: str, monsters: Sequence[Any]) -> list[tuple[str, int, Any]]:
    """Helper: [(side, slot, monster), ...] for make_sync()."""
    return [(side, i, m) for i, m in enumerate(monsters)]
