"""Convert HarmonyOS uitest layout data to Artemis screen elements."""

import re
from typing import Any

_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_MAX_NODES = 5000


def _bounds(value: Any) -> tuple[int, int, int, int] | None:
    match = _BOUNDS.fullmatch(value) if isinstance(value, str) else None
    return tuple(map(int, match.groups())) if match else None


def _string(attributes: dict, *keys: str) -> str:
    return next(
        (value for key in keys if isinstance(value := attributes.get(key), str) and value.strip()),
        "",
    )


def _true(value: Any) -> bool:
    return value is True or value == "true"


def parse_harmony_layout(layout: Any, width: int, height: int) -> list[dict[str, Any]]:
    if not isinstance(layout, dict) or not isinstance(layout.get("attributes"), dict):
        raise ValueError("Invalid HarmonyOS layout root")
    if _bounds(layout["attributes"].get("bounds")) != (0, 0, width, height):
        raise ValueError("HarmonyOS layout bounds do not match the screenshot dimensions")

    elements: list[dict[str, Any]] = []
    pending = [layout]
    count = 0
    while pending:
        node = pending.pop()
        count += 1
        if count > _MAX_NODES:
            raise ValueError("HarmonyOS layout exceeds the node limit")
        if not isinstance(node, dict):
            raise ValueError("Invalid HarmonyOS layout node")
        attributes = node.get("attributes")
        children = node.get("children", [])
        if not isinstance(attributes, dict) or not isinstance(children, list):
            raise ValueError("Invalid HarmonyOS layout node")
        if attributes.get("visible") in (False, "false"):
            continue
        pending.extend(reversed(children))
        bounds = _bounds(attributes.get("bounds"))
        if bounds is None:
            continue
        left, top, right, bottom = bounds
        left, top, right, bottom = max(0, left), max(0, top), min(width, right), min(height, bottom)
        if left >= right or top >= bottom:
            continue
        password = _true(attributes.get("password")) or _true(attributes.get("isPassword"))
        text = "" if password else _string(attributes, "text", "originalText")
        description = "" if password else _string(attributes, "description")
        resource_id = _string(attributes, "id", "key")
        hint = _string(attributes, "hint")
        clickable = _true(attributes.get("clickable"))
        if not (text or description or resource_id or hint or clickable):
            continue
        elements.append(
            {
                "text": text,
                "content-desc": description,
                "resource-id": resource_id,
                "resource_id": resource_id,
                "class": _string(attributes, "type"),
                "hint": hint,
                "clickable": clickable,
                "enabled": attributes.get("enabled") not in (False, "false"),
                "focused": _true(attributes.get("focused")),
                "bounds": f"[{left},{top}][{right},{bottom}]",
                "center": [(left + right) // 2, (top + bottom) // 2],
            }
        )
    return elements
