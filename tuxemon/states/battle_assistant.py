# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
from __future__ import annotations

from enum import IntEnum
from typing import TYPE_CHECKING, ClassVar

from pygame.font import Font
from pygame.rect import Rect

from tuxemon.config import LOCALE_FONT_MAP
from tuxemon.constants.asset_loader import fetch_asset
from tuxemon.graphics import load_and_scale
from tuxemon.platform.const import buttons, events, intentions
from tuxemon.state.state import State
from tuxemon.ui.draw import break_text_into_lines
from tuxemon.ui.graphic_box import GraphicBox

if TYPE_CHECKING:
    from uuid import UUID

    from pygame.surface import Surface

    from tuxemon.base_client import BaseClient
    from tuxemon.combat.assistant_client import BattleQuestionResult
    from tuxemon.combat.battle_snapshot import (
        BattleTargetSnapshot,
        BattleTechniqueSnapshot,
    )
    from tuxemon.monster.monster import Monster
    from tuxemon.platform.events import PlayerInput
    from tuxemon.states.combat_state import CombatState


class _Field(IntEnum):
    TECHNIQUE = 0
    TARGET = 1
    QUESTION = 2
    ANSWER = 3


class BattleAssistantState(State):
    """A question window over the current ally's action menu."""

    name: ClassVar[str] = "BattleAssistantState"
    transparent = True
    MAX_QUESTION_LENGTH = 500

    def __init__(
        self, client: BaseClient, combat: CombatState, monster: Monster
    ) -> None:
        super().__init__(client)
        self.combat = combat
        self.monster = monster
        self.snapshot = combat.combat_session.get_battle_snapshot(monster)
        self.techniques = self.snapshot["techniques"]
        self.targets = sorted(
            self.snapshot["targets"],
            key=lambda target: (target["side"] == "ally", target["position"]),
        )
        self.target_choices = self.targets
        self.technique_index = 0
        self.target_index = 0
        self.focus = _Field.TECHNIQUE
        self.question = ""
        self.composition = ""
        self.status = ""
        self._submission_id: UUID | None = None
        self._answer_lines: list[str] = []
        self._answer_page = 0

        font_path = fetch_asset("font", LOCALE_FONT_MAP["ko_KR"][1])
        self.font = Font(font_path, self.scale_int(8))
        self.name_label = self.font.render(
            monster.name, True, combat.font_color
        )
        screen = client.context.rect
        self.rect = Rect(0, 0, screen.width * 7 // 8, screen.height * 7 // 8)
        self.rect.center = screen.center
        self.window = GraphicBox(
            self.rect,
            load_and_scale(combat.borders_filename, self.factor),
            color=combat.background_color,
        )
        self.padding = self.scale_int(3)
        inner = self.window.inner_rect.inflate(-2 * self.padding, 0)
        self._line_height = self.font.get_linesize()
        row_height = min(
            inner.height // 7, self._line_height + self.scale_int(2)
        )
        self.rows = tuple(
            Rect(
                inner.x, inner.y + index * row_height, inner.width, row_height
            )
            for index in range(5)
        )
        self.input_rect = self.rows[4].inflate(-2 * self.padding, 0)
        self._help_rect = Rect(
            inner.left, inner.bottom - row_height, inner.width, row_height
        )
        answer_top = self.rows[4].bottom
        self._answer_rect = Rect(
            inner.left,
            answer_top,
            inner.width,
            self._help_rect.top - answer_top,
        )
        self._lines_per_page = max(
            1, self._answer_rect.height // self._line_height
        )

    @property
    def selected_technique(self) -> BattleTechniqueSnapshot | None:
        if self.technique_index == 0:
            return None
        return self.techniques[self.technique_index - 1]

    @property
    def selected_target(self) -> BattleTargetSnapshot | None:
        if not self.target_choices:
            return None
        return self.target_choices[self.target_index]

    @staticmethod
    def target_label(target: BattleTargetSnapshot) -> str:
        side = "아군" if target["side"] == "ally" else "상대"
        return f"{side} {target['position'] + 1} · {target['name']}"

    def draw(self, surface: Surface) -> None:
        self.window.draw(surface, self.rect)
        self._draw_line(surface, self.name_label, self.rows[0])

        technique = self.selected_technique
        target = self.selected_target
        technique_name = technique["name"] if technique else "선택 안 함"
        target_name = (
            self.target_label(target) if target else "선택 가능한 대상 없음"
        )
        labels = (
            f"기술   ‹ {technique_name} ›",
            f"대상   ‹ {target_name} ›",
            f"질문   {len(self.question)}/{self.MAX_QUESTION_LENGTH}",
        )
        for field, label in enumerate(labels):
            row = self.rows[field + 1]
            if field == self.focus:
                surface.fill((204, 229, 244), row)
            self._draw_line(surface, self._render(label), row)

        if self.focus == _Field.QUESTION:
            surface.fill((224, 239, 248), self.rows[4])
        self._draw_question(surface)
        self._draw_response(surface)
        help_text = "↑↓ 항목 이동   ←→ 선택   Enter 전송   Esc 뒤로"
        if self._last_answer_page:
            if self.focus == _Field.ANSWER:
                help_text = (
                    f"←→ 답변 {self._answer_page + 1}/{self._last_answer_page + 1}"
                    "   ↑↓ 항목 이동   Esc 뒤로"
                )
            else:
                help_text = "↑↓ 항목·답변   ←→ 선택   Enter 전송   Esc 뒤로"
        self._draw_line(surface, self._render(help_text), self._help_rect)

    @property
    def _last_answer_page(self) -> int:
        return max(0, (len(self._answer_lines) - 1) // self._lines_per_page)

    def _draw_response(self, surface: Surface) -> None:
        row = self._answer_rect.copy()
        row.height = self._line_height
        if self._submission_id is not None:
            self._draw_line(surface, self._render("답변을 기다리는 중…"), row)
        elif self._answer_lines:
            if self.focus == _Field.ANSWER:
                surface.fill((204, 229, 244), self._answer_rect)
            start = self._answer_page * self._lines_per_page
            for line in self._answer_lines[
                start : start + self._lines_per_page
            ]:
                self._draw_line(surface, self._render(line), row)
                row.y += self._line_height
        else:
            self._draw_line(surface, self._render(self.status), row)

    def _render(self, text: str) -> Surface:
        return self.font.render(text, True, self.combat.font_color)

    def _draw_line(self, surface: Surface, image: Surface, row: Rect) -> None:
        text_rect = row.inflate(-2 * self.padding, 0)
        old_clip = surface.get_clip()
        surface.set_clip(old_clip.clip(text_rect))
        surface.blit(image, image.get_rect(midleft=text_rect.midleft))
        surface.set_clip(old_clip)

    def _draw_question(self, surface: Surface) -> None:
        question = self._render(self.question)
        composing = self.font.render(self.composition, True, (0, 75, 128))
        width = question.get_width() + composing.get_width()
        x = min(self.input_rect.left, self.input_rect.right - width - 2)
        y = self.input_rect.centery - question.get_height() // 2
        old_clip = surface.get_clip()
        surface.set_clip(old_clip.clip(self.input_rect))
        surface.blit(question, (x, y))
        x += question.get_width()
        surface.blit(composing, (x, y))
        if self.focus == _Field.QUESTION:
            x += composing.get_width()
            surface.fill(
                (0, 75, 128), Rect(x, y + 1, 1, question.get_height() - 2)
            )
        surface.set_clip(old_clip)

    def process_event(self, event: PlayerInput) -> None:
        button = event.button
        if self.focus == _Field.QUESTION and button == events.TEXT_EDITING:
            self.composition = event.value
            return
        if not event.pressed:
            return
        if button in (
            buttons.B,
            buttons.BACK,
            intentions.MENU_CANCEL,
            intentions.WORLD_MENU,
        ):
            self.close_assistant()
        elif button in (buttons.UP, intentions.UP):
            self._move_focus(-1)
        elif button in (buttons.DOWN, intentions.DOWN):
            self._move_focus(1)
        elif self.focus == _Field.QUESTION:
            self._edit_question(event)
        elif button in (buttons.LEFT, intentions.LEFT):
            self._move_choice(-1)
        elif button in (buttons.RIGHT, intentions.RIGHT):
            self._move_choice(1)

    def _move_focus(self, step: int) -> None:
        if self.focus == _Field.QUESTION:
            self._stop_text_input()
        field_count = (
            len(_Field) if self._last_answer_page else len(_Field) - 1
        )
        self.focus = _Field((self.focus + step) % field_count)
        if self.focus == _Field.QUESTION:
            self.client.input_manager.event_queue.start_text_input(
                self.input_rect
            )

    def _move_choice(self, step: int) -> None:
        if self.focus == _Field.ANSWER:
            self._answer_page = min(
                max(0, self._answer_page + step), self._last_answer_page
            )
            return
        self.status = ""
        if self.focus == _Field.TARGET:
            if self.target_choices:
                self.target_index = (self.target_index + step) % len(
                    self.target_choices
                )
            return

        previous = self.selected_target
        self.technique_index = (self.technique_index + step) % (
            1 + len(self.techniques)
        )
        technique = self.selected_technique
        self.target_choices = (
            [
                target
                for target in self.targets
                if target["id"] in technique["matchups"]
            ]
            if technique is not None
            else self.targets
        )
        self.target_index = (
            self.target_choices.index(previous)
            if previous is not None and previous in self.target_choices
            else 0
        )

    def _edit_question(self, event: PlayerInput) -> None:
        if event.button == events.TEXT_INPUT:
            self.composition = ""
            text = " ".join(event.value.splitlines()).replace("\0", "")
            self.question = (self.question + text)[: self.MAX_QUESTION_LENGTH]
            self.status = ""
        elif event.button == events.BACKSPACE and not self.composition:
            self.question = self.question[:-1]
            self.status = ""
        elif (
            event.button in (buttons.A, intentions.INTERACT)
            and not self.composition
        ):
            self._send_question()

    def _send_question(self) -> None:
        if self._submission_id is not None:
            return
        question = self.question.strip()
        target = self.selected_target
        if not question:
            self.status = "질문을 입력해 주세요."
        elif target is None:
            self.status = "조회할 대상을 선택해 주세요."
        else:
            technique = self.selected_technique
            self.submit_question(
                question,
                technique["slug"] if technique else None,
                target["id"],
            )

    def submit_question(
        self,
        question: str,
        selected_technique_slug: str | None,
        selected_target_id: str,
    ) -> None:
        """Send the confirmed question with the current battle snapshot."""
        if self._submission_id is not None:
            return
        snapshot = self.combat.combat_session.get_battle_snapshot(self.monster)
        self._submission_id = self.combat.assistant_requests.submit_question(
            question,
            snapshot=snapshot,
            selected_technique_slug=selected_technique_slug,
            selected_target_id=selected_target_id,
            on_result=self._on_result,
        )
        self._answer_lines.clear()
        self._answer_page = 0
        self.status = (
            "질문을 보내지 못했어요." if self._submission_id is None else ""
        )

    def _on_result(
        self, submission_id: UUID, result: BattleQuestionResult
    ) -> None:
        if submission_id != self._submission_id:
            return
        states = self.client.active_states
        if self not in states or self.combat not in states:
            return

        self._submission_id = None
        width = self.input_rect.width
        text = "\n".join(result.answer.replace("\0", "").splitlines())
        for line in break_text_into_lines(
            text, self.font, width, allow_word_overflow=True
        ):
            if self.font.size(line)[0] <= width:
                self._answer_lines.append(line)
                continue
            # Split long unbroken text, including Korean, at a glyph boundary.
            segment = ""
            for character in line:
                if segment and self.font.size(segment + character)[0] > width:
                    self._answer_lines.append(segment)
                    segment = ""
                segment += character
            self._answer_lines.append(segment)

    def _stop_text_input(self) -> None:
        self.client.input_manager.event_queue.stop_text_input()
        self.composition = ""

    def resume(self) -> None:
        super().resume()
        if self.focus == _Field.QUESTION:
            self.client.input_manager.event_queue.start_text_input(
                self.input_rect
            )

    def pause(self) -> None:
        if self.focus == _Field.QUESTION:
            self._stop_text_input()
        super().pause()

    def shutdown(self) -> None:
        submission_id = self._submission_id
        self._submission_id = None
        if submission_id is not None:
            self.combat.assistant_requests.cancel_question(submission_id)
        self.client.input_manager.event_queue.stop_text_input(
            restore_legacy=True
        )
        super().shutdown()

    def close_assistant(self) -> None:
        if self.client.current_state is self:
            self.client.state_manager.pop_current_state()
