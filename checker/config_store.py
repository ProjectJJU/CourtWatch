from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from checker.logic import fresh_state, separate_histories

TIME_RE = re.compile(r"^\d{2}:\d{2}(-\d{2}:\d{2})?$")


def _represent_str(dumper: yaml.SafeDumper, data: str):
    style = '"' if TIME_RE.fullmatch(data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


yaml.SafeDumper.add_representer(str, _represent_str)


OUTDOOR_COURT_ID = 74
OUTDOOR_GROUP_ID = "stadium-out"
INDOOR_GROUP_ID = "stadium"
SAPRYANG_GROUP_ID = "sapryang"


def _same_court(left: object, right: object) -> bool:
    return str(left) == str(right)


def _group_by_id(groups: list, group_id: str) -> dict | None:
    for group in groups:
        if isinstance(group, dict) and group.get("id") == group_id:
            return group
    return None


def _watch_by_id(watches: list, court_id: object) -> dict | None:
    for watch in watches:
        if isinstance(watch, dict) and _same_court(watch.get("id"), court_id):
            return watch
    return None


def _drop_court(group: dict, court_id: object) -> bool:
    courts = group.get("courts") or []
    kept = [item for item in courts if not _same_court(item, court_id)]
    if len(kept) == len(list(courts)):
        return False
    group["courts"] = kept
    return True


def _outdoor_watch() -> dict:
    return {
        "id": OUTDOOR_COURT_ID,
        "name": "실외테니스장 시민2코트",
        "url": "https://www.yssisul.or.kr/rent/#/74/rent/step1",
        "enabled": True,
        "open": "06:00",
        "close": "22:00",
        "weekdays": [0, 1, 2, 3, 4],
        "slots": ["06:00-08:00", "20:00-22:00"],
        "weekday_slots": ["06:00-08:00", "20:00-22:00"],
        "saturday_slots": [],
        "sunday_slots": [],
        "weekend_slots": [],
        "extras": [],
    }


def apply_site_layout(config: dict) -> bool:
    """Split Yangsan indoor/outdoor and Sapryang outdoor without touching existing slot choices."""
    changed = False
    groups = config.setdefault("booking_groups", [])
    watches = config.setdefault("watches", [])
    if not isinstance(groups, list):
        groups = []
        config["booking_groups"] = groups
        changed = True
    if not isinstance(watches, list):
        watches = []
        config["watches"] = watches
        changed = True

    indoor = _group_by_id(groups, INDOOR_GROUP_ID)
    if indoor is not None and indoor.get("name") == "양산종합운동장":
        indoor["name"] = "양산종합운동장 실내"
        changed = True
    if indoor is not None and _drop_court(indoor, OUTDOOR_COURT_ID):
        changed = True

    sapryang = _group_by_id(groups, SAPRYANG_GROUP_ID)
    if sapryang is not None and sapryang.get("name") == "삽량체육공원":
        sapryang["name"] = "삽량 실외"
        changed = True
    if sapryang is not None and _drop_court(sapryang, OUTDOOR_COURT_ID):
        changed = True

    outdoor = _group_by_id(groups, OUTDOOR_GROUP_ID)
    if outdoor is None:
        outdoor = {
            "id": OUTDOOR_GROUP_ID,
            "name": "양산종합운동장 실외",
            "courts": [OUTDOOR_COURT_ID],
            "after_days": 1,
            "days": 30,
            "release": "09:00",
            "open": "06:00",
            "close": "22:00",
            "closed_slots": [],
        }
        insert_at = groups.index(indoor) + 1 if indoor is not None and indoor in groups else len(groups)
        groups.insert(insert_at, outdoor)
        changed = True
    elif not any(_same_court(item, OUTDOOR_COURT_ID) for item in outdoor.get("courts") or []):
        outdoor["courts"] = [*(outdoor.get("courts") or []), OUTDOOR_COURT_ID]
        changed = True

    outdoor_watch = _watch_by_id(watches, OUTDOOR_COURT_ID)
    if outdoor_watch is None:
        watches.insert(len(watches), _outdoor_watch())
        changed = True
    elif _add_outdoor_morning(outdoor_watch):
        changed = True
    return changed


def _slot_list(watch: dict, key: str) -> list[str]:
    return [str(item) for item in watch.get(key) or []]


def _add_outdoor_morning(watch: dict) -> bool:
    """Add 06:00-08:00 only to the initial evening-only outdoor watch."""
    weekday = _slot_list(watch, "weekday_slots")
    if "06:00-08:00" in weekday:
        return False
    if weekday != ["20:00-22:00"]:
        return False
    if _slot_list(watch, "saturday_slots") or _slot_list(watch, "sunday_slots"):
        return False
    watch["weekday_slots"] = ["06:00-08:00", "20:00-22:00"]
    watch["slots"] = ["06:00-08:00", "20:00-22:00"]
    watch["weekdays"] = [0, 1, 2, 3, 4]
    return True


def ensure_config(data: dict | None) -> dict:
    config = dict(data or {})
    config.setdefault("timezone", "Asia/Seoul")
    config.setdefault("lookahead_days", 35)
    config.setdefault("alerts_enabled", True)
    config.setdefault("sleep", {"start": "02:00", "end": "02:00"})
    config.setdefault("presets", [])
    config.setdefault("watches", [])
    return config


def load_config(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return ensure_config(data)


def save_config(path: Path, config: dict) -> None:
    text = yaml.dump(
        config,
        Dumper=yaml.SafeDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    path.write_text(text, encoding="utf-8")


def ensure_state(saved: dict | None) -> dict:
    state = fresh_state()
    if isinstance(saved, dict):
        state.update(saved)
    state["slots"] = dict(state.get("slots") or {})
    state["pending"] = sorted(state.get("pending") or [])
    state["open_now"] = sorted(state.get("open_now") or [])
    separate_histories(state)
    return state


def load_state(path: Path) -> dict:
    saved = None
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            saved = loaded
    return ensure_state(saved)


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
