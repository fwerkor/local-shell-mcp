"""Bounded, controller-side accessibility observation deltas.

Only row hashes are retained, never native locators or accessibility text.
Element IDs belong to the newly observed state, even if their rows are unchanged.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class _Baseline:
    scope: tuple[Any, ...]
    rows: dict[str, bytes]
    captured_at: float


def _encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class GuiElementDeltaCache:
    def __init__(self, *, capacity: int = 64, ttl_s: float = 180.0) -> None:
        self._capacity = capacity
        self._ttl_s = ttl_s
        self._baselines: OrderedDict[str, _Baseline] = OrderedDict()

    def observe(
        self,
        state_id: str,
        scope: tuple[Any, ...],
        elements: list[dict[str, Any]],
        previous_state_id: str | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        now = time.monotonic()
        while self._baselines:
            oldest = next(iter(self._baselines.values()))
            if now - oldest.captured_at <= self._ttl_s:
                break
            self._baselines.popitem(last=False)

        rows: dict[str, bytes] = {}
        for element in elements:
            element_id = element.get("id")
            if not isinstance(element_id, str) or not element_id or element_id in rows:
                # A malformed or ambiguous tree cannot be reconstructed by ID.
                return elements, None
            rows[element_id] = hashlib.sha256(_encoded(element)).digest()

        previous = self._baselines.get(previous_state_id or "")
        self._baselines.pop(state_id, None)
        self._baselines[state_id] = _Baseline(scope, rows, now)
        while len(self._baselines) > self._capacity:
            self._baselines.popitem(last=False)
        if previous is None or previous.scope != scope:
            return elements, None

        changed = [element for element in elements if previous.rows.get(element["id"]) != rows[element["id"]]]
        removed = [element_id for element_id in previous.rows if element_id not in rows]
        delta: dict[str, Any] = {
            "base_state_id": previous_state_id,
            "removed_element_ids": removed,
            "element_count": len(rows),
        }
        # Retain the old order when possible. Send a complete order only when
        # removing old IDs and appending new IDs would not reconstruct it.
        inferred_order = [element_id for element_id in previous.rows if element_id in rows]
        inferred_order.extend(element_id for element_id in rows if element_id not in previous.rows)
        if inferred_order != list(rows):
            delta["element_order"] = list(rows)
        if len(_encoded(changed)) + len(_encoded(delta)) >= len(_encoded(elements)):
            return elements, None
        return changed, delta
