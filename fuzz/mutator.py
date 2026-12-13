"""Seeded structured mutator for JSON-shaped artifacts.

Mutations are structure-aware: they delete, duplicate, and add
keys, swap value types, truncate and extend strings, flip hex
characters, inject confusable and control characters, and nest
containers. Every run is fully determined by its seed, so a crash
artifact plus the seed and iteration index reproduce the failure.
"""

from __future__ import annotations

import copy
import random
from typing import Any

_VALUE_POOL: list[Any] = [
    None,
    True,
    False,
    0,
    1,
    -1,
    1.5,
    -0.0,
    2**70,
    "",
    "x",
    "0" * 64,
    "f" * 64,
    "alice",
    "admin",
    [],
    [1],
    [None],
    {},
    {"a": 1},
    "2026-01-01T00:00:00Z",
    "not-a-timestamp",
    "\x00nul",
    "e\u0301",  # decomposed accent, NFC confusable
    "\u0430lice",  # Cyrillic a, homoglyph
    "A" * 4096,
]


def _mutate_string(value: str, rng: random.Random) -> str:
    if not value:
        return rng.choice(["x", "0" * 64, "\x00", "A" * 1024])
    choice = rng.random()
    if choice < 0.25:
        return value[: rng.randrange(len(value))]
    if choice < 0.45:
        index = rng.randrange(len(value))
        replacement = rng.choice("0123456789abcdefxyzABCDEF+/= \x00")
        return value[:index] + replacement + value[index + 1 :]
    if choice < 0.6:
        return value + rng.choice(["x", "0", " ", "\x00", value])
    if choice < 0.75:
        return value.upper() if value.lower() == value else value.lower()
    if choice < 0.9:
        index = rng.randrange(len(value))
        return value[:index] + value[index] + value[index:]
    return value[::-1]


def _mutate_node(node: Any, rng: random.Random, depth: int) -> Any:
    if depth > 6:
        return copy.deepcopy(rng.choice(_VALUE_POOL))
    if isinstance(node, dict):
        out = copy.deepcopy(node)
        for _ in range(rng.randint(1, 3)):
            if not out:
                out[rng.choice(["extra", "key_id", "seq", "hash"])] = copy.deepcopy(
                    rng.choice(_VALUE_POOL)
                )
                continue
            key = rng.choice(list(out.keys()))
            action = rng.random()
            if action < 0.18:
                del out[key]
            elif action < 0.30:
                out[rng.choice(["extra", "key_id", "key_fp", key + "_x", ""])] = (
                    copy.deepcopy(rng.choice(_VALUE_POOL))
                )
            elif action < 0.55:
                out[key] = copy.deepcopy(rng.choice(_VALUE_POOL))
            else:
                out[key] = _mutate_node(out[key], rng, depth + 1)
        return out
    if isinstance(node, list):
        out = copy.deepcopy(node)
        for _ in range(rng.randint(1, 2)):
            if not out:
                out.append(copy.deepcopy(rng.choice(_VALUE_POOL)))
                continue
            index = rng.randrange(len(out))
            action = rng.random()
            if action < 0.2:
                del out[index]
            elif action < 0.35:
                out.insert(index, copy.deepcopy(out[index]))
            elif action < 0.6:
                out[index] = copy.deepcopy(rng.choice(_VALUE_POOL))
            else:
                out[index] = _mutate_node(out[index], rng, depth + 1)
        return out
    if isinstance(node, str):
        return _mutate_string(node, rng)
    if isinstance(node, bool) or node is None:
        return copy.deepcopy(rng.choice(_VALUE_POOL))
    if isinstance(node, (int, float)):
        return rng.choice([0, 1, -1, node + 1, node - 1, 2**70, 1.5, True, "1"])
    return copy.deepcopy(rng.choice(_VALUE_POOL))


def mutate(seed: Any, rng: random.Random) -> Any:
    """Return one mutated deep copy of ``seed``."""
    return _mutate_node(seed, rng, 0)
