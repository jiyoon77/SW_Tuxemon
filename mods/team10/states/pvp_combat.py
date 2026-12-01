# SPDX-License-Identifier: GPL-3.0
# team10: CombatState for a 2-player PvP battle.
"""
Differences from CombatState:

* The opponent's "AI" is RemoteAIManager: it enqueues the action the other
  player sent (PVP_ACTION) instead of deciding.
* Local decisions are sent to the opponent as PVP_ACTION.
* Battle logic uses a private seeded RNG (BattleRandom) and hit rolls /
  decision checks run host-first, so both clients compute the same turn.
* At the end of each turn the host sends PVP_SYNC; the guest waits for it
  and overwrites any difference before the next turn.
* Replacements after a faint are automatic (first monster on the bench)
  so both clients pick the same one.
* No experience, money, capture or battle-history/story variables.
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, ClassVar

from mods.team10.pvp import protocol as p
from mods.team10.pvp.battle_rng import BattleRandom, deal_hit_chances, host_first
from mods.team10.pvp.neutral_environment import NeutralEnvironment
from mods.team10.pvp.game_ui import text
from mods.team10.pvp.remote_ai import RemoteAIManager
from tuxemon.combat.machine import CombatPhase
from tuxemon.db import EffectPhase, ItemCategory, OutputBattle
from tuxemon.item.item import Item
from tuxemon.monster.monster import Monster
from tuxemon.states.combat_state import CombatState
from tuxemon.status.status import Status
from tuxemon.technique.technique import Technique

if TYPE_CHECKING:
    from mods.team10.pvp.handlers import PvpController
    from tuxemon.base_client import BaseClient
    from tuxemon.combat.combat_context import CombatContext
    from tuxemon.entity.npc import NPC

logger = logging.getLogger(__name__)

FORFEIT_SLUGS = frozenset({"menu_forfeit", "menu_run"})
END_PHASES = frozenset({CombatPhase.HAS_WINNER, CombatPhase.DRAW_MATCH, CombatPhase.RAN_AWAY})
# After the host's PVP_END(win/forfeit), how long the guest may take to reach
# the same end on its own before it ends the battle from the message.
END_GRACE_SECONDS = 10.0
SESSION_PATCHES = ("enqueue_action", "initialize_hit_chances", "check_decisions")


class PvpCombatState(CombatState):
    name: ClassVar[str] = "PvpCombatState"

    def __init__(
        self,
        client: BaseClient,
        context: CombatContext,
        controller: PvpController,
        host_npc: NPC,
        guest_npc: NPC,
        parties: dict[str, list[Monster]],
        temporary_environment: bool = False,
        **kwargs: Any,
    ) -> None:
        assert controller.session is not None
        self.controller = controller
        # True: start_pvp_battle() loaded a default background; drop it at the end.
        self.temporary_environment = temporary_environment
        self.pvp = controller.session
        self.host_npc = host_npc
        self.guest_npc = guest_npc
        self.local_npc = host_npc if self.pvp.is_host else guest_npc
        self.remote_npc = guest_npc if self.pvp.is_host else host_npc
        self.parties = parties
        self._saved_parties: list[tuple[NPC, list[Monster]]] = []
        self._pending_syncs: dict[int, dict[str, Any]] = {}
        self._closed_turn = 0
        self._applying_remote = False
        self._end_sent = False
        self._cleaned_up = False
        self.ended_by_message: dict[str, Any] | None = None
        self._end_deadline: float | None = None

        # Items used in the battle come back afterwards, like HP does: keep
        # each bag's item list and quantities to restore in cleanup().
        self._saved_bags = [
            (npc.bag, list(npc.bag._items), [item.quantity for item in npc.bag._items])
            for npc in (host_npc, guest_npc)
        ]

        # Both sides fight with the copies from PVP_START.
        for side, npc in (("host", host_npc), ("guest", guest_npc)):
            self._saved_parties.append((npc, npc.party._monsters))
            npc.party._monsters = parties[side]
            for mon in parties[side]:
                mon.set_owner(npc)

        # The network marks other players' characters is_player=True, which
        # would make combat treat the opponent as a human at this keyboard
        # (no RemoteAIManager turn, so the battle waits forever).
        self._saved_remote_is_player = self.remote_npc.is_player
        self.remote_npc.is_player = False

        # Let the local player forfeit (the menu shows it only if the enemy
        # allows it). Use a copy: the combat model may be shared by NPCs.
        self._saved_remote_combat = self.remote_npc.combat
        try:
            self.remote_npc.combat = self.remote_npc.combat.model_copy(update={"forfeit": True})
        except AttributeError:
            logger.warning("PvP: could not enable forfeit for the opponent NPC")

        cs = client.combat_session
        self.battle_rng = BattleRandom(self.pvp.seed).install(cs)
        # Weather and season come from each player's own game (date,
        # hemisphere, weather roll), so the bonus would differ per screen.
        self.neutral_environment = NeutralEnvironment().install()
        self._patch_combat_session(cs)

        super().__init__(client=client, context=context, **kwargs)

        self.ai_manager = RemoteAIManager(
            self.combat_session, self.pvp.peek_remote_action, self._apply_remote_action
        )
        controller.listener = self

    # --- combat session patches ---------------------------------------------------

    def _patch_combat_session(self, cs: Any) -> None:
        original_enqueue = cs.enqueue_action

        def enqueue_action(user: Any, method: Any, target: Any) -> None:
            if self._applying_remote or not self._is_local_decision(user):
                original_enqueue(user, method, target)
                return
            if isinstance(method, Item) and method.category == ItemCategory.CAPTURE:
                self._refuse_and_ask_again("pvp_no_capture")
                return
            original_enqueue(user, method, target)
            self._send_local_action(user, method, target)

        def initialize_hit_chances() -> None:
            deal_hit_chances(cs, host_first(cs.field_monsters, self.host_npc, self.guest_npc))

        def check_decisions(session: Any) -> None:
            # same as CombatSession.check_decisions, host first
            for player in (self.host_npc, self.guest_npc):
                if player.party.is_fainted:
                    continue
                for monster in cs.field_monsters.get_monsters(player):
                    if monster.held_item:
                        monster.held_item.use(session, player, monster)
                    status = monster.status.current_status
                    if status:
                        status.use(session, EffectPhase.ON_DECISION)

        cs.enqueue_action = enqueue_action
        cs.initialize_hit_chances = initialize_hit_chances
        cs.check_decisions = check_decisions

    def _unpatch_combat_session(self, cs: Any) -> None:
        for attr in SESSION_PATCHES:
            cs.__dict__.pop(attr, None)

    # --- local decisions -> PVP_ACTION -----------------------------------------------

    def _is_local_decision(self, user: Any) -> bool:
        if self.phase != CombatPhase.DECISION or user is None:
            return False
        if user is self.local_npc:
            return True
        return isinstance(user, Monster) and user in self.parties[self.pvp.my_side]

    def canonical_field(self) -> list[Monster]:
        return list(host_first(self.combat_session.field_monsters, self.host_npc, self.guest_npc))

    def _send_local_action(self, user: Any, method: Any, target: Any) -> None:
        my_party = self.parties[self.pvp.my_side]
        if isinstance(method, Item):
            kind, slug = "item", method.slug
            index = my_party.index(target) if target in my_party else 0
        elif isinstance(method, Technique) and method.slug == "swap":
            kind, slug = "swap", "swap"
            index = my_party.index(target)
        elif isinstance(method, Technique) and method.slug in FORFEIT_SLUGS:
            kind, slug, index = "forfeit", method.slug, 0
        else:
            kind, slug = "tech", method.slug
            field = self.canonical_field()
            index = field.index(target) if target in field else 0
        self.controller.send_action(kind, slug, index)
        logger.debug(f"PvP turn {self.pvp.turn}: sent {kind} {slug} -> {index}")

    def _refuse_and_ask_again(self, key: str) -> None:
        self.alert(text(key))
        for monster in self.combat_session.field_monsters.get_monsters(self.local_npc):
            if monster not in self._decision_queue:
                self._decision_queue.appendleft(monster)

    def alert(self, message: str) -> None:
        self.text_anim.add_text_animation(
            lambda: self.dialog.alert(message, self.text_area),
            self.text_anim.compute_text_anim_time(message),
        )

    # --- PVP_ACTION -> remote decision --------------------------------------------------

    def _apply_remote_action(self, action: dict[str, Any]) -> bool:
        """Turn the opponent's PVP_ACTION into the same enqueue_action call they made."""
        cs = self.combat_session
        remote_party = self.parties[self.pvp.opponent_side]
        field = cs.field_monsters.get_monsters(self.remote_npc)
        if not field:
            return False
        user_mon = field[0]
        kind, slug, index = action["kind"], action["slug"], action["target"]

        user: Any = user_mon
        if kind == "tech":
            method: Any = next((t for t in user_mon.moves.get_moves() if t.slug == slug), None)
            if method is None:
                logger.warning(f"PvP: {user_mon.slug} has no technique {slug}; creating it")
                method = Technique.create(slug)
            canonical = self.canonical_field()
            target = canonical[index] if index < len(canonical) else canonical[0]
        elif kind == "swap":
            method = Technique.create("swap")
            target = remote_party[index]
        elif kind == "item":
            user = self.remote_npc
            method = Item.create(slug)
            target = remote_party[index] if index < len(remote_party) else user_mon
        else:  # forfeit
            method = Technique.create(slug or "menu_forfeit")
            target = cs.field_monsters.get_monsters(self.local_npc)[0]

        self._applying_remote = True
        try:
            cs.enqueue_action(user, method, target)
        finally:
            self._applying_remote = False
        self.pvp.pop_remote_action()
        logger.debug(f"PvP turn {self.pvp.turn}: applied remote {kind} {slug} -> {index}")
        return True

    # --- network listener ----------------------------------------------------------------

    def on_remote_action(self, action: dict[str, Any]) -> None:
        if self.phase == CombatPhase.DECISION:
            self.ai_manager.try_enqueue()

    def on_sync(self, sync: dict[str, Any]) -> None:
        self._pending_syncs[sync["turn"]] = sync

    def on_end(self, end: dict[str, Any]) -> None:
        self.ended_by_message = end
        if self.phase in END_PHASES or self.phase == CombatPhase.END_COMBAT or self._cleaned_up:
            return  # we reached the same end ourselves
        reason = end["reason"]
        if reason in ("win", "forfeit"):
            # Same actions, same turn: this client reaches that end on its
            # own once the last PVP_SYNC is applied. If the two sides got out
            # of step it may never get there, so end it anyway after a while.
            self._end_deadline = self.now() + END_GRACE_SECONDS
            return
        keys = {"disconnect": "pvp_opponent_left", "cancel": "pvp_start_failed"}
        self._close_with(text(keys.get(reason, "pvp_timeout"), name=self.pvp.opponent_name))

    def _close_with(self, message: str) -> None:
        self.alert(message)
        self.phase = CombatPhase.END_COMBAT
        self.transition_phase(CombatPhase.END_COMBAT)

    def _end_from_message(self) -> None:
        """The host's PVP_END said the battle is over but we did not get there."""
        end = self.ended_by_message or {}
        side = end.get("winner_side")
        if side is None:  # older message: only the name
            side = self.pvp.my_side if end.get("winner") == self.pvp.my_name else self.pvp.opponent_side
        if side == "":
            key = "pvp_draw"
        else:
            key = "pvp_you_won" if side == self.pvp.my_side else "pvp_you_lost"
        logger.warning(f"PvP battle {self.pvp.battle_id}: ending from the host's PVP_END ({end.get('reason')})")
        self._close_with(text(key, name=self.pvp.opponent_name))

    # --- turn flow ---------------------------------------------------------------------

    def _server_lost(self) -> bool:
        """True when our own connection to the server is gone (e.g. the host quit)."""
        connection = getattr(getattr(self.controller, "net", None), "client", None)
        is_connected = getattr(connection, "is_connected", None)
        return callable(is_connected) and not is_connected()

    def update_combat_phase(self) -> None:
        # Nobody is left to send CLIENT_DISCONNECTED when the server itself
        # goes away, so treat a lost connection as the opponent leaving.
        if not self._cleaned_up and self.ended_by_message is None and self._server_lost():
            logger.info(f"PvP battle {self.pvp.battle_id}: connection to the server lost")
            self.controller.on_disconnect(self.pvp.opponent_cuuid)
            return
        deadline = getattr(self, "_end_deadline", None)
        if (
            deadline is not None
            and self.now() >= deadline
            and not self._cleaned_up
            and self.phase not in END_PHASES
            and self.phase != CombatPhase.END_COMBAT
        ):
            self._end_deadline = None
            self._end_from_message()
            return
        if self.phase == CombatPhase.DECISION:
            if self.ai_manager.is_waiting:
                self.ai_manager.try_enqueue()
            if not self.local_decided() and self.pvp.is_timed_out(self.now()):
                self.auto_decide()
        if (
            self.phase == CombatPhase.POST_ACTION
            and self.combat_session.action_queue.is_empty()
            and not self.is_blocked()
            and not self.text_anim.is_animating()
            and all(map(self.is_task_finished, self.animations))
            and not self._close_turn()
        ):
            return  # guest: waiting for the host's PVP_SYNC
        super().update_combat_phase()

    def sync_monsters(self) -> list[tuple[str, int, Monster]]:
        return [(side, i, m) for side in ("host", "guest") for i, m in enumerate(self.parties[side])]

    def _close_turn(self) -> bool:
        """End of turn: host sends PVP_SYNC, guest applies it. False = keep waiting."""
        turn = self.pvp.turn
        if self._closed_turn == turn:
            return True
        if self.pvp.is_host:
            self.controller.send_sync(self.pvp.make_sync(self.sync_monsters()))
        else:
            sync = self._pending_syncs.pop(turn, None)
            if sync is None:
                return False
            self.pvp.apply_sync(sync, lambda side, slot: self.parties[side][slot], Status.create)
        self._closed_turn = turn
        self.pvp.next_turn()
        return True

    def transition_phase(self, phase: CombatPhase) -> None:
        if phase in END_PHASES and self.pvp.is_host and not self._end_sent:
            self._send_end(phase)
        super().transition_phase(phase)
        if phase == CombatPhase.DECISION:
            self.pvp.start_turn(self.now())

    # --- turn timer (30 s) ---------------------------------------------------------------

    @staticmethod
    def now() -> float:
        return time.monotonic()

    def _local_field(self) -> list[Monster]:
        return list(self.combat_session.field_monsters.get_monsters(self.local_npc))

    def local_decided(self) -> bool:
        cs = self.combat_session
        users = {a.user for a in cs.action_queue.queue}
        if self.local_npc in users:
            return True
        return all(m in users or cs.skips_decision(m) for m in self._local_field())

    def auto_decide(self) -> None:
        """Time is up: close the menus and use the first usable technique (or forfeit)."""
        cs = self.combat_session
        self.clear_combat_states()
        self._decision_queue.clear()
        remote_field = cs.field_monsters.get_monsters(self.remote_npc)
        users = {a.user for a in cs.action_queue.queue}
        for mon in self._local_field():
            if mon in users or cs.skips_decision(mon):
                continue
            usable = [t for t in mon.moves.get_moves() if not t.is_recharging]
            if usable and remote_field:
                method, target = usable[0], remote_field[0]
            else:
                method, target = Technique.create("menu_forfeit"), (remote_field or [mon])[0]
            logger.info(f"PvP turn {self.pvp.turn}: time is up, {mon.slug} uses {method.slug}")
            self.alert(text("pvp_time_up", name=mon.name, tech=method.name))
            cs.enqueue_action(mon, method, target)

    def _send_end(self, phase: CombatPhase) -> None:
        remaining = list(self.combat_session.remaining_players)
        winner_npc = remaining[0] if phase != CombatPhase.DRAW_MATCH and remaining else None
        winner = winner_npc.name if winner_npc is not None else ""
        # by side too: both players can have the same name
        if winner_npc is None:
            winner_side = ""
        else:
            winner_side = "host" if winner_npc is self.host_npc else "guest"
        reason = "forfeit" if phase == CombatPhase.RAN_AWAY else "win"
        self.controller.send_end(self.pvp.make_end(reason, str(winner), winner_side))
        self._end_sent = True

    def _on_monster_needed(self, player: NPC, ask: bool = False) -> None:
        # No prompt in PvP: both clients send out the first monster on the bench.
        cs = self.combat_session
        for _ in range(cs.get_available_positions(player)):
            replacement = self.ai_manager.choose_replacement_monster(player)
            if replacement:
                cs.add_monster_into_play(self.session, player, replacement)

    # --- no rewards / records ----------------------------------------------------------

    def award_experience_and_money(self, monster: Monster) -> None:
        return

    def track_battle_results(self, result_type: OutputBattle, players: Any, opponents: Any = None) -> str:
        if result_type == OutputBattle.DRAW:
            return text("pvp_draw")
        if result_type != OutputBattle.WON:
            return ""
        if self.local_npc in players:
            return text("pvp_you_won", name=self.pvp.opponent_name)
        return text("pvp_you_lost", name=self.pvp.opponent_name)

    # --- end ---------------------------------------------------------------------------

    def end_combat(self) -> None:
        try:
            super().end_combat()
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        cs = self.client.combat_session
        self._unpatch_combat_session(cs)
        self.battle_rng.uninstall()
        neutral = getattr(self, "neutral_environment", None)
        if neutral is not None:
            neutral.uninstall()
        for bag, items, quantities in getattr(self, "_saved_bags", []):
            bag._items = items
            for item, quantity in zip(items, quantities):
                item.stock.quantity = quantity  # exact value, infinite (-1) too
        for npc, monsters in self._saved_parties:
            npc.party._monsters = monsters
            for mon in monsters:
                mon.set_owner(npc)
        saved_combat = getattr(self, "_saved_remote_combat", None)
        if saved_combat is not None:
            self.remote_npc.combat = saved_combat
        saved_is_player = getattr(self, "_saved_remote_is_player", None)
        if saved_is_player is not None:
            self.remote_npc.is_player = saved_is_player
        if getattr(self, "temporary_environment", False):
            self.client.environment_manager.unload_environment()
        self.controller.finish()
        logger.info(f"PvP battle {self.pvp.battle_id} finished")
