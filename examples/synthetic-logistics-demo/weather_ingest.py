"""Synthetic logistics demo: Rotterdam weather -> port capacity intents.

This is a SYNTHETIC domain used to stress-test the WORLD constraint
engine (concurrency, invalid deltas, tamper detection). It is not the
product demo and not a validated operations model.

What it does: pulls live, free, no-key public weather data (Open-Meteo),
maps wind speed to port-capacity derates through a fixed, auditable rule,
and pipes the resulting intents through the deterministic state ledger
in ``world_engine.core.engine``. The mapping from observation -> intent
is a pure deterministic function; the engine's hard constraints decide
COMMITTED vs REJECTED.

Pipeline:
    FETCH (live public API) -> NORMALIZE -> INTENT -> engine.execute_deterministic_transition

Usage (from the repo root):
    python examples/synthetic-logistics-demo/weather_ingest.py            # live fetch -> commit one intent
    python examples/synthetic-logistics-demo/weather_ingest.py --dry-run  # live fetch -> show the intent, write nothing
    python examples/synthetic-logistics-demo/weather_ingest.py --demo     # live fetch -> commit intent -> rogue agent
                                                                          #   tries to break the rules and gets blocked

If the network is unavailable, ingest falls back to a clearly-labeled
synthetic observation so the demo always runs.
"""

import argparse
import json
import logging
import math
import sys
import urllib.error
import urllib.request
from contextlib import closing
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

from world_engine.core.engine import (
    SEED_CAPACITY,
    SEED_ENTITY_ID,
    IntentTransaction,
    connect_db,
    execute_deterministic_transition,
    get_entity,
    init_db,
    rogue_agent_attack,
)

# Rotterdam, NL, the seeded hub node in engine.py
HUB_LAT, HUB_LON = 51.95, 4.14
HUB_ENTITY_ID = SEED_ENTITY_ID
SOURCE = "open-meteo"

# Baseline capacity the derate rules are computed against. This is the
# engine's seed capacity, imported rather than re-typed, so the two
# modules cannot silently disagree. Derates are a fixed fraction of this
# baseline (not of current capacity), so repeated ingestion ticks
# accumulate linearly and auditably instead of compounding geometrically
# toward zero.
BASELINE_CAPACITY = SEED_CAPACITY

# Deterministic derate rules: (min wind km/h, capacity derate fraction,
# cash delta, action label). Pure function of the observation, no LLM,
# no vibes, same input always yields the same intent.
WIND_RULES = [
    (75, 0.30, -5000.0, "STORM_DERATE"),
    (50, 0.15, -2000.0, "WIND_DERATE"),
]


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def init_observations() -> None:
    """Append-only raw observation store. Raw data is never mutated."""
    with closing(connect_db()) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS raw_observations (
                observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at TEXT NOT NULL,
                source TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                synthetic INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.commit()


def fetch_rotterdam_weather() -> tuple[dict, bool]:
    """
    Fetch current weather from Open-Meteo (free, no key).
    Returns (raw_payload, synthetic_flag).
    """
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={HUB_LAT}&longitude={HUB_LON}"
        "&current=temperature_2m,wind_speed_10m,weather_code"
        "&wind_speed_unit=kmh&timezone=UTC"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "world-day1-ingest"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        return raw, False
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        # Only network and parse failures trigger the offline fallback.
        # Anything else (a programming error) must raise loudly, never hide
        # behind synthetic data mid-demo.
        fallback = {
            "current": {
                "temperature_2m": 12.0,
                "wind_speed_10m": 62.0,
                "weather_code": 3,
                "time": _utcnow(),
            },
            "_fallback_reason": str(exc),
        }
        return fallback, True


def _finite_or_none(label: str, value: object) -> float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    return float(value)


def normalize_observation(raw: dict, synthetic: bool) -> dict:
    """Raw API payload → canonical observation. received_at is honest T0."""
    if not isinstance(raw, dict):
        raise ValueError(  # noqa: TRY004 - payload shape
            f"weather payload must be an object, got {raw!r}"
        )
    current = raw.get("current", {})
    if not isinstance(current, dict):
        raise ValueError(  # noqa: TRY004 - payload shape
            f"weather payload 'current' must be an object, got {current!r}"
        )
    return {
        "received_at": _utcnow(),  # system knowledge time, not the API's
        "source": SOURCE,
        "entity_id": HUB_ENTITY_ID,
        "location": {"lat": HUB_LAT, "lon": HUB_LON, "name": "Rotterdam"},
        "temperature_c": _finite_or_none(
            "temperature", current.get("temperature_2m")
        ),
        "wind_speed_kmh": _finite_or_none(
            "wind_speed_kmh", current.get("wind_speed_10m")
        ),
        "weather_code": current.get("weather_code"),
        "synthetic": synthetic,
    }


def store_raw_observation(obs: dict) -> int:
    """Append the raw observation. Never updated, never deleted."""
    with closing(connect_db()) as conn:
        cur = conn.execute(
            """
            INSERT INTO raw_observations
                (received_at, source, entity_id, payload, synthetic)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                obs["received_at"],
                obs["source"],
                obs["entity_id"],
                json.dumps(obs, sort_keys=True),
                int(obs["synthetic"]),
            ),
        )
        obs_id = cur.lastrowid
        conn.commit()
        if obs_id is None:
            raise RuntimeError("store_raw_observation: insert produced no row id")
        return obs_id


def weather_to_intent(obs: dict) -> IntentTransaction:
    """
    Deterministic rule: observation → agent intent.
    Same weather in → same intent out, regardless of current capacity,
    because derates are computed against BASELINE_CAPACITY. The engine
    still has final say.
    """
    # Missing wind means calm; a present-but-malformed wind (a
    # string raised TypeError, NaN silently read as calm) is a
    # validation error, never a REVENUE_TICK.
    wind = _finite_or_none("wind_speed_kmh", obs.get("wind_speed_kmh")) or 0.0

    for min_wind, derate, cash_delta, action in WIND_RULES:
        if wind >= min_wind:
            return IntentTransaction(
                entity_id=HUB_ENTITY_ID,
                action=action,
                requested_delta_capacity=-round(derate * BASELINE_CAPACITY, 2),
                requested_delta_cash=cash_delta,
            )
    # Calm weather: port earns, capacity untouched.
    return IntentTransaction(
        entity_id=HUB_ENTITY_ID,
        action="REVENUE_TICK",
        requested_delta_capacity=0.0,
        requested_delta_cash=8000.0,
    )


def ingest_live(dry_run: bool = False) -> dict:
    """One full tick: fetch → normalize → store → intent → engine verdict."""
    raw, synthetic = fetch_rotterdam_weather()
    obs = normalize_observation(raw, synthetic)
    intent = weather_to_intent(obs)
    if dry_run:
        # "Write nothing" includes not creating the database:
        # init_db/init_observations ran before the dry-run check
        # and left a DB file behind.
        return {
            "observation_id": None,
            "observation": obs,
            "intent": intent.__dict__,
            "engine_result": {
                "status": "DRY_RUN",
                "details": {"intent": intent.__dict__},
            },
            "entity": None,
        }
    init_db()
    init_observations()
    obs_id = store_raw_observation(obs)
    return {
        "observation_id": obs_id,
        "observation": obs,
        "intent": intent.__dict__,
        "engine_result": execute_deterministic_transition(intent),
        "entity": get_entity(HUB_ENTITY_ID),
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    parser = argparse.ArgumentParser(
        description="Synthetic logistics demo: weather -> port capacity intents"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the intent without writing to the ledger",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="ingest live data, then unleash the rogue agent",
    )
    args = parser.parse_args()

    tick = ingest_live(dry_run=args.dry_run)
    obs = tick["observation"]
    tag = "SYNTHETIC (offline fallback)" if obs["synthetic"] else "LIVE"

    logger.info(
        "[%s] %s \u2192 %s: wind %s km/h, %s\u00b0C @ %s",
        tag,
        obs["source"],
        obs["location"]["name"],
        obs["wind_speed_kmh"],
        obs["temperature_c"],
        obs["received_at"],
    )
    logger.info(
        "Intent: %s (\u0394capacity=%s, \u0394cash=%s)",
        tick["intent"]["action"],
        tick["intent"]["requested_delta_capacity"],
        tick["intent"]["requested_delta_cash"],
    )
    logger.info("Engine verdict: %s", tick["engine_result"]["status"])

    if not args.dry_run:
        e = tick["entity"]
        logger.info(
            "Ledger state: capacity=%s, liquidity=%s, status=%s",
            e["capacity"],
            e["available_liquidity"],
            e["status"],
        )

    if args.demo and not args.dry_run:
        logger.info("\n--- ROGUE AGENT ATTACK (all blocked by hard code) ---")
        for outcome in rogue_agent_attack():
            action = outcome["intent"]["action"]
            verdict = outcome["verdict"]
            reason = verdict["details"].get("reason", "")
            logger.info("%s: %s, %s", action, verdict["status"], reason)


if __name__ == "__main__":
    main()
