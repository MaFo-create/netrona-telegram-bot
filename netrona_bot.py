#!/usr/bin/env python3
"""Poll Netrona's public API and send Telegram alerts for newly seen items."""

from __future__ import annotations

import html
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

BASE_URL = "https://netrona.me"
DISCOVERED_URL = f"{BASE_URL}/api/v1/discovered"
FAMILIES_URL = f"{BASE_URL}/api/v1/families"
ROUTES_URL = f"{BASE_URL}/api/v1/routes"
STATE_PATH = Path(__file__).resolve().parent / "state.json"
REQUEST_TIMEOUT = 20
TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

STATE_KEYS = ("discovered", "families", "pools", "routes")


class BotError(Exception):
    """Raised when the poll cannot complete safely."""


def log(message: str) -> None:
    print(message, flush=True)


def fetch_json(url: str) -> Any:
    try:
        response = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={"Accept": "application/json", "User-Agent": "netrona-alert-bot/1.0"},
        )
    except requests.Timeout as exc:
        raise BotError(f"Timed out fetching {url}") from exc
    except requests.RequestException as exc:
        raise BotError(f"Request failed for {url}: {exc}") from exc

    if response.status_code != 200:
        raise BotError(f"{url} returned HTTP {response.status_code}")

    try:
        return response.json()
    except ValueError as exc:
        raise BotError(f"{url} did not return valid JSON") from exc


def as_list(payload: Any, keys: tuple[str, ...]) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return None


def normalize_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text.lower() if text else None


def short_addr(value: str) -> str:
    if value.startswith("0x") and len(value) > 12:
        return f"{value[:6]}…{value[-4:]}"
    return value


def escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def family_name(item: dict[str, Any]) -> str | None:
    family = item.get("family")
    if isinstance(family, str) and family.strip():
        return family.strip()
    if isinstance(family, dict):
        nested = family.get("family") or family.get("name") or family.get("id")
        if nested:
            return str(nested)
    for key in ("protocol", "protocolId", "name", "label"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def pair_label(item: dict[str, Any]) -> str | None:
    tokens = item.get("tokens") or item.get("pair")
    if isinstance(tokens, str) and tokens.strip():
        return tokens.strip()
    if isinstance(tokens, list) and tokens:
        labels = []
        for token in tokens:
            if isinstance(token, dict):
                labels.append(
                    str(token.get("symbol") or token.get("name") or token.get("address") or token)
                )
            else:
                labels.append(short_addr(str(token)))
        if labels:
            return "/".join(labels)

    token0 = item.get("token0") or item.get("tokenIn") or item.get("from")
    token1 = item.get("token1") or item.get("tokenOut") or item.get("to")
    if token0 and token1:
        left = token0.get("symbol") if isinstance(token0, dict) else token0
        right = token1.get("symbol") if isinstance(token1, dict) else token1
        return f"{short_addr(str(left))}/{short_addr(str(right))}"
    return None


def item_title(item: dict[str, Any], fallback: str) -> str:
    pair = pair_label(item)
    if pair:
        return pair
    symbol = item.get("symbol")
    name = item.get("name") or item.get("label")
    family = family_name(item)
    if symbol and name and str(symbol) != str(name):
        return f"{name} ({symbol})"
    if name:
        return str(name)
    if symbol:
        return str(symbol)
    if family:
        return family
    address = item.get("address") or item.get("id") or item.get("marketId")
    if address:
        return str(address)
    return fallback


def extract_discovered(payload: Any) -> list[dict[str, Any]]:
    rows = as_list(payload, ("contracts", "items", "markets", "pools", "data", "results"))
    if rows is None:
        raise BotError("Unexpected JSON shape from /api/v1/discovered")

    items: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = normalize_id(row.get("address") or row.get("id") or row.get("marketId"))
        if not item_id:
            continue
        items.append(
            {
                "id": item_id,
                "kind": "discovered",
                "title": item_title(row, item_id),
                "family": family_name(row),
                "classification": row.get("classification"),
                "address": row.get("address") or item_id,
            }
        )
    return items


def extract_families(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = as_list(payload, ("factories", "families", "items", "data", "results"))
    if rows is None:
        raise BotError("Unexpected JSON shape from /api/v1/families")

    families: list[dict[str, Any]] = []
    pools: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        family_id = normalize_id(row.get("address") or row.get("id") or row.get("factory"))
        family = family_name(row) or "unknown family"
        if family_id:
            families.append(
                {
                    "id": family_id,
                    "kind": "family",
                    "title": family,
                    "family": family,
                    "address": row.get("address") or family_id,
                    "confidence": row.get("confidence"),
                    "integrated": row.get("integrated"),
                }
            )

        listed = row.get("listedPools") or row.get("pools")
        if not isinstance(listed, list):
            continue
        for pool in listed:
            if not isinstance(pool, dict):
                continue
            pool_id = normalize_id(pool.get("address") or pool.get("id") or pool.get("marketId"))
            if not pool_id:
                continue
            pools.append(
                {
                    "id": pool_id,
                    "kind": "pool",
                    "title": pair_label(pool) or pool_id,
                    "family": family,
                    "address": pool.get("address") or pool_id,
                    "fee": pool.get("fee"),
                }
            )
    return families, pools


def extract_routes(payload: Any) -> list[dict[str, Any]] | None:
    """Return route items, or None when the endpoint needs required params."""
    rows = as_list(payload, ("routes", "items", "data", "results"))
    if rows is None:
        if isinstance(payload, dict) and (
            "usage" in payload or "params" in payload or "example" in payload
        ):
            return None
        raise BotError("Unexpected JSON shape from /api/v1/routes")

    items: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        route_id = normalize_id(
            row.get("id")
            or row.get("routeId")
            or route_fingerprint(row)
            or f"route-{index}"
        )
        if not route_id:
            continue
        items.append(
            {
                "id": route_id,
                "kind": "route",
                "title": item_title(row, route_id),
                "family": family_name(row),
                "address": row.get("id") or route_id,
            }
        )
    return items


def route_fingerprint(row: dict[str, Any]) -> str | None:
    legs = row.get("legs")
    if isinstance(legs, list) and legs:
        parts = []
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            edge = leg.get("edge") if isinstance(leg.get("edge"), dict) else leg
            edge_id = edge.get("id") or edge.get("marketId")
            if edge_id:
                parts.append(str(edge_id))
        if parts:
            return "|".join(parts)
    pair = pair_label(row)
    return pair


def empty_state() -> dict[str, list[str]]:
    return {key: [] for key in STATE_KEYS}


def load_state() -> dict[str, list[str]] | None:
    if not STATE_PATH.exists():
        return None
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BotError(f"Could not read {STATE_PATH.name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise BotError(f"{STATE_PATH.name} must contain a JSON object")

    state = empty_state()
    for key in STATE_KEYS:
        values = raw.get(key, [])
        if values is None:
            values = []
        if not isinstance(values, list):
            raise BotError(f"{STATE_PATH.name} field '{key}' must be a list")
        state[key] = [str(value).lower() for value in values if str(value).strip()]
    return state


def save_state(state: dict[str, list[str]]) -> None:
    payload = {key: sorted(set(state.get(key, []))) for key in STATE_KEYS}
    encoded = json.dumps(payload, indent=2) + "\n"
    directory = STATE_PATH.parent
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=directory,
            delete=False,
            prefix="state.",
            suffix=".tmp",
        ) as handle:
            handle.write(encoded)
            temp_name = handle.name
        os.replace(temp_name, STATE_PATH)
    except OSError as exc:
        raise BotError(f"Could not write {STATE_PATH.name}: {exc}") from exc


def telegram_credentials() -> tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise BotError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    return token, chat_id


def format_message(item: dict[str, Any]) -> str:
    kind = item["kind"]
    headings = {
        "discovered": "New market discovered",
        "family": "New protocol family",
        "pool": "New pool discovered",
        "route": "New executable route",
    }
    lines = [f"<b>{escape(headings.get(kind, 'New Netrona item'))}</b>"]
    lines.append(f"<b>{escape(item['title'])}</b>")
    if item.get("family") and item["family"] != item["title"]:
        lines.append(f"Family: {escape(item['family'])}")
    if item.get("classification"):
        lines.append(f"Type: {escape(item['classification'])}")
    if item.get("confidence"):
        lines.append(f"Confidence: {escape(item['confidence'])}")
    if item.get("fee") is not None:
        lines.append(f"Fee: {escape(item['fee'])}")
    if item.get("address"):
        lines.append(f"ID: <code>{escape(item['address'])}</code>")
    lines.append(f'<a href="{BASE_URL}">Open Netrona</a>')
    return "\n".join(lines)


def send_telegram(token: str, chat_id: str, text: str) -> None:
    try:
        response = requests.post(
            TELEGRAM_API.format(token=token),
            timeout=REQUEST_TIMEOUT,
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
    except requests.Timeout as exc:
        raise BotError("Timed out sending Telegram message") from exc
    except requests.RequestException as exc:
        raise BotError(f"Telegram request failed: {exc}") from exc

    if response.status_code != 200:
        raise BotError(f"Telegram API returned HTTP {response.status_code}: {response.text[:300]}")

    try:
        body = response.json()
    except ValueError as exc:
        raise BotError("Telegram API did not return valid JSON") from exc
    if not isinstance(body, dict) or not body.get("ok"):
        raise BotError(f"Telegram API error: {body}")


def collect_snapshot() -> dict[str, list[dict[str, Any]]]:
    discovered = extract_discovered(fetch_json(DISCOVERED_URL))
    families, pools = extract_families(fetch_json(FAMILIES_URL))

    routes: list[dict[str, Any]] = []
    try:
        routes_payload = fetch_json(ROUTES_URL)
        extracted = extract_routes(routes_payload)
        if extracted is None:
            log("Skipping /api/v1/routes: endpoint requires from/to/amount parameters")
        else:
            routes = extracted
    except BotError as exc:
        log(f"Skipping /api/v1/routes: {exc}")

    return {
        "discovered": unique_items(discovered),
        "families": unique_items(families),
        "pools": unique_items(pools),
        "routes": unique_items(routes),
    }


def unique_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        item_id = item["id"]
        if item_id in seen:
            continue
        seen.add(item_id)
        unique.append(item)
    return unique


def ids_from(items: list[dict[str, Any]]) -> list[str]:
    return [item["id"] for item in items]


def merge_seen(previous: list[str], current_ids: list[str]) -> list[str]:
    seen = set(previous)
    seen.update(current_ids)
    return sorted(seen)


def main() -> int:
    try:
        snapshot = collect_snapshot()
        previous = load_state()
        first_run = previous is None

        current_ids = {key: ids_from(snapshot[key]) for key in STATE_KEYS}

        if first_run:
            save_state({key: current_ids[key] for key in STATE_KEYS})
            counts = ", ".join(f"{key}={len(current_ids[key])}" for key in STATE_KEYS)
            log(f"First run: saved baseline state without Telegram alerts ({counts})")
            return 0

        assert previous is not None
        new_items: list[dict[str, Any]] = []
        for key in STATE_KEYS:
            seen = set(previous.get(key, []))
            for item in snapshot[key]:
                if item["id"] not in seen:
                    new_items.append(item)

        if new_items:
            token, chat_id = telegram_credentials()
            for item in new_items:
                send_telegram(token, chat_id, format_message(item))
                log(f"Alerted {item['kind']}: {item['title']}")
        else:
            log("No new Netrona items")

        updated = {
            key: merge_seen(previous.get(key, []), current_ids[key]) for key in STATE_KEYS
        }
        save_state(updated)
        return 0
    except BotError as exc:
        log(f"Error: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - last-resort guard so state stays intact
        log(f"Unexpected error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
