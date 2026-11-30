# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Task space: the user's open and closed tasks.

A task is a pointer to the user message that started it. No text is generated; the
user's own words are the task description.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Task:
    id: str  # "T1", "T2", ...
    text: str  # the user's message that started the task
    opened_turn: int
    turns: list[int] = field(default_factory=list)  # turns that worked on this task
    closed_turn: int | None = None

    @property
    def is_open(self) -> bool:
        return self.closed_turn is None


class TaskSpace:
    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}

    def open_tasks(self) -> list[Task]:
        return [t for t in self.tasks.values() if t.is_open]

    def new(self, text: str, turn: int) -> Task:
        task = Task(id=f"T{len(self.tasks) + 1}", text=text, opened_turn=turn, turns=[turn])
        self.tasks[task.id] = task
        return task

    def attach(self, task_id: str, turn: int) -> None:
        task = self.tasks[task_id]
        if turn not in task.turns:
            task.turns.append(turn)

    def close(self, task_id: str, turn: int) -> None:
        self.tasks[task_id].closed_turn = turn

    def task_for_turn(self, turn: int) -> list[str]:
        return [t.id for t in self.tasks.values() if turn in t.turns]

    def snapshot(self) -> list[dict]:
        return [
            {"id": t.id, "text": t.text, "opened_turn": t.opened_turn, "turns": list(t.turns), "closed_turn": t.closed_turn}
            for t in self.tasks.values()
        ]
