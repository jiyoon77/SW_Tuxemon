# SPDX-License-Identifier: GPL-3.0
# team10: routes PVP_* messages (carried by CLIENT_INTERACTION) to the PvP flow.
from __future__ import annotations

import logging
import random
from collections.abc import Callable
from typing import Any, Protocol

from mods.team10.pvp import protocol as p
from mods.team10.pvp.session import PvpSession, new_battle_id

logger = logging.getLogger(__name__)


class PvpUI(Protocol):
    """What the controller needs from the game screen (faked in tests)."""

    def show_message(self, key: str, **params: Any) -> None: ...

    def ask_request(self, name: str, on_accept: Callable[[], None], on_decline: Callable[[], None]) -> None: ...

    def start_battle(self, controller: PvpController, start: dict[str, Any]) -> None: ...


class BattleListener(Protocol):
    """Implemented by the PvP combat state (step 5)."""

    def on_remote_action(self, action: dict[str, Any]) -> None: ...

    def on_sync(self, sync: dict[str, Any]) -> None: ...

    def on_end(self, end: dict[str, Any]) -> None: ...


class PvpController:
    def __init__(
        self,
        net: Any,
        ui: PvpUI,
        my_name: Callable[[], str],
        my_party: Callable[[], list[dict[str, Any]]],
        seed_source: Callable[[], int] | None = None,
    ) -> None:
        self.net = net  # TuxemonClient: registry, event_counter, send_event
        self.ui = ui
        self.my_name = my_name
        self.my_party = my_party
        self.seed_source = seed_source or (lambda: random.SystemRandom().randrange(1, 2**31))
        self.outgoing: dict[str, str] = {}  # battle_id -> cuuid we asked
        self.incoming: dict[str, str] = {}  # battle_id -> cuuid we accepted, waiting for PVP_START
        self.session: PvpSession | None = None
        self.listener: BattleListener | None = None

    # --- helpers --------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return bool(self.session or self.outgoing or self.incoming)

    def name_of(self, cuuid: str) -> str:
        entry = self.net.registry.get(cuuid, {}) if self.net else {}
        sprite = entry.get("sprite")
        if sprite is not None and getattr(sprite, "name", None):
            return str(sprite.name)
        char = entry.get("char_dict")
        if isinstance(char, dict) and char.get("name"):
            return str(char["name"])
        return cuuid[:8]

    def players(self) -> list[tuple[str, str]]:
        """Other connected players as (cuuid, name)."""
        if not self.net:
            return []
        return [(c, self.name_of(c)) for c, data in self.net.registry.items() if data.get("sprite") is not None]

    def send(self, cuuid: str, interaction: str, payload: dict[str, Any]) -> None:
        p.send(self.net, cuuid, interaction, payload)

    # --- outgoing ---------------------------------------------------------------

    def request_battle(self, cuuid: str) -> str | None:
        if self.busy:
            self.ui.show_message("pvp_busy")
            return None
        battle_id = new_battle_id()
        self.outgoing[battle_id] = cuuid
        self.ui.show_message("pvp_request_sent", name=self.name_of(cuuid))
        self.send(cuuid, p.PVP_REQUEST, {"battle_id": battle_id})
        return battle_id

    def answer(self, battle_id: str, cuuid: str, accept: bool) -> None:
        payload: dict[str, Any] = {"battle_id": battle_id, "accept": accept}
        if accept:
            party = self.my_party()
            if not party:
                accept = False
                payload["accept"] = False
                self.ui.show_message("pvp_no_party")
            else:
                payload["party"] = party
                self.incoming[battle_id] = cuuid
        self.send(cuuid, p.PVP_ANSWER, payload)

    def send_action(self, kind: str, slug: str, target: int) -> dict[str, Any] | None:
        if not self.session:
            return None
        action = self.session.make_action(kind, slug, target)
        self.send(self.session.opponent_cuuid, p.PVP_ACTION, action)
        return action

    def send_sync(self, sync: dict[str, Any]) -> None:
        if self.session and self.session.is_host:
            self.send(self.session.opponent_cuuid, p.PVP_SYNC, sync)

    def send_end(self, end: dict[str, Any]) -> None:
        if self.session:
            self.send(self.session.opponent_cuuid, p.PVP_END, end)

    def finish(self) -> None:
        """Called when the battle screen closes."""
        self.session = None
        self.listener = None

    # --- incoming ---------------------------------------------------------------

    def handle(self, sender: str | None, interaction: str | None, payload: Any) -> bool:
        """Returns True if this was a PvP message (handled or dropped)."""
        if not p.is_pvp_message(interaction):
            return False
        if sender is None:
            logger.warning(f"Dropping {interaction} without sender")
            return True
        msg = p.parse(interaction, payload)
        if msg is None:
            return True
        handler = {
            p.PVP_REQUEST: self._on_request,
            p.PVP_ANSWER: self._on_answer,
            p.PVP_START: self._on_start,
            p.PVP_ACTION: self._on_action,
            p.PVP_SYNC: self._on_sync,
            p.PVP_END: self._on_end,
        }[interaction]
        handler(sender, msg)
        return True

    def _on_request(self, sender: str, msg: dict[str, Any]) -> None:
        battle_id = msg["battle_id"]
        if self.busy:
            logger.info(f"Auto-declining PvP request {battle_id} from {sender}: busy")
            self.send(sender, p.PVP_ANSWER, {"battle_id": battle_id, "accept": False})
            return
        self.ui.ask_request(
            self.name_of(sender),
            on_accept=lambda: self.answer(battle_id, sender, True),
            on_decline=lambda: self.answer(battle_id, sender, False),
        )

    def _on_answer(self, sender: str, msg: dict[str, Any]) -> None:
        battle_id = msg["battle_id"]
        if self.outgoing.get(battle_id) != sender:
            logger.debug(f"Ignoring PVP_ANSWER for unknown battle {battle_id}")
            return
        del self.outgoing[battle_id]
        if not msg["accept"]:
            self.ui.show_message("pvp_declined", name=self.name_of(sender))
            return

        host_party = self.my_party()
        if not host_party:
            self.ui.show_message("pvp_no_party")
            self.send(sender, p.PVP_END, {"battle_id": battle_id, "reason": "forfeit", "winner": self.name_of(sender)})
            return
        start = {
            "battle_id": battle_id,
            "seed": self.seed_source(),
            "host_party": host_party,
            "guest_party": msg["party"],
        }
        self.session = PvpSession(
            battle_id=battle_id,
            opponent_cuuid=sender,
            role=p.ROLE_HOST,
            my_name=self.my_name(),
            opponent_name=self.name_of(sender),
            seed=start["seed"],
        )
        self.send(sender, p.PVP_START, start)
        self.ui.start_battle(self, start)

    def _on_start(self, sender: str, msg: dict[str, Any]) -> None:
        battle_id = msg["battle_id"]
        if self.incoming.get(battle_id) != sender:
            logger.debug(f"Ignoring PVP_START for unknown battle {battle_id}")
            return
        del self.incoming[battle_id]
        self.session = PvpSession(
            battle_id=battle_id,
            opponent_cuuid=sender,
            role=p.ROLE_GUEST,
            my_name=self.my_name(),
            opponent_name=self.name_of(sender),
            seed=msg["seed"],
        )
        self.ui.start_battle(self, msg)

    def _from_opponent(self, sender: str, msg: dict[str, Any]) -> bool:
        if not self.session or sender != self.session.opponent_cuuid:
            logger.debug(f"Ignoring PvP message from {sender}: not my opponent")
            return False
        return self.session.accepts(msg)

    def _on_action(self, sender: str, msg: dict[str, Any]) -> None:
        if not self._from_opponent(sender, msg):
            return
        assert self.session is not None
        if self.session.store_remote_action(msg) and self.listener:
            self.listener.on_remote_action(msg)

    def _on_sync(self, sender: str, msg: dict[str, Any]) -> None:
        if not self._from_opponent(sender, msg):
            return
        assert self.session is not None
        if self.session.is_host:
            logger.warning("Host received PVP_SYNC; ignoring")
            return
        if self.listener:
            self.listener.on_sync(msg)

    def _on_end(self, sender: str, msg: dict[str, Any]) -> None:
        battle_id = msg["battle_id"]
        # an END can also cancel a request that never started
        if self.incoming.pop(battle_id, None) is not None:
            return
        if not self._from_opponent(sender, msg):
            return
        assert self.session is not None
        self.session.finished = True
        if self.listener:
            self.listener.on_end(msg)
        else:
            self.finish()

    def on_disconnect(self, cuuid: str) -> None:
        for table in (self.outgoing, self.incoming):
            for battle_id, other in list(table.items()):
                if other == cuuid:
                    del table[battle_id]
        if self.session:
            end = self.session.on_disconnect(cuuid)
            if end is not None:
                if self.listener:
                    self.listener.on_end(end)
                else:
                    self.finish()
