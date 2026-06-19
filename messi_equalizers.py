#!/usr/bin/env python3
"""Count Messi-team equalizers, go-ahead goals, and leading extensions."""

from __future__ import annotations

import argparse
import csv
import json
import re
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


PLAYER_ID = "50000116"
MESSI_PERSON_IDS = {"116", "50000116"}

PLAYER_MATCHES_URL = (
    "https://www.dongqiudi.com/sport-data/soccer/biz/dqd/person/matches/"
    "{player_id}?lang=zh-cn&page={page}&limit={limit}&app=dqd"
)
MATCH_SITUATION_URL = "https://api.dongqiudi.com/mobile/match/situation/{game_id}"

# Dongqiudi's mobile situation API exposes event types only as icons.
GOAL_ICONS = {
    # Normal goal.
    "https://sd.qunliao.info/fastdfs7/M00/C1/01/rBUC6GcM116AdCl0AAALvuQV48E236.png",
    # Scored penalty / special scored goal.
    "https://sd.qunliao.info/fastdfs7/M00/C1/01/rBUC6GcM2EqAeskaAAAN2ZbUKAM424.png",
}
OWN_GOAL_ICONS = {
    "https://sd.qunliao.info/fastdfs7/M00/C1/02/rBUC6GcM2UqAW_S_AAAMTXJsJF4987.png",
}
IGNORED_GOAL_LIKE_ICONS = {
    # Missed penalty.
    "https://sd.qunliao.info/fastdfs7/M00/BC/D2/rBUBsmcM2ImAE9PdAAAO0h2D4gM398.png",
}


def fetch_json(url: str, cache_path: Path, refresh: bool = False) -> Any:
    if cache_path.exists() and not refresh:
        return json.loads(cache_path.read_text(encoding="utf-8"))

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://www.dongqiudi.com/",
    }
    req = Request(url, headers=headers)
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urlopen(req, timeout=30) as response:
                payload = response.read().decode("utf-8")
            data = json.loads(payload)
            cache_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            time.sleep(0.12)
            return data
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


def normalized_team_id(value: Any) -> str:
    raw = str(value or "").strip()
    if raw.startswith("5") and len(raw) >= 8:
        raw = raw[1:].lstrip("0")
    return raw.lstrip("0") or raw


def played_match(row: dict[str, Any]) -> bool:
    minute = str(row.get("minute") or "").strip()
    reason = str(row.get("reason") or "").strip()
    if not minute:
        return False
    return "未登场" not in reason


def as_int(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def infer_team_from_result(row: dict[str, Any]) -> str | None:
    fs_a = as_int(row.get("fs_A"))
    fs_b = as_int(row.get("fs_B"))
    if fs_a is None or fs_b is None or fs_a == fs_b:
        return None

    color = str(row.get("score_color") or "").lower()
    team_a = normalized_team_id(row.get("team_A_id"))
    team_b = normalized_team_id(row.get("team_B_id"))
    winner = team_a if fs_a > fs_b else team_b
    loser = team_b if fs_a > fs_b else team_a

    if color == "#f12b2b":
        return winner
    if color == "#1d9ff9":
        return loser
    return None


def infer_messi_side(row: dict[str, Any], known_team_ids: set[str]) -> str | None:
    team_a = normalized_team_id(row.get("team_A_id"))
    team_b = normalized_team_id(row.get("team_B_id"))

    if team_a in known_team_ids and team_b not in known_team_ids:
        return "A"
    if team_b in known_team_ids and team_a not in known_team_ids:
        return "B"

    inferred = infer_team_from_result(row)
    if inferred == team_a:
        return "A"
    if inferred == team_b:
        return "B"
    return None


def game_id_from_row(row: dict[str, Any]) -> str | None:
    scheme = str(row.get("scheme") or "")
    match = re.search(r"/game/(\d+)", scheme)
    if match:
        return match.group(1)
    match_id = str(row.get("match_id") or "").strip()
    return f"5{match_id}" if match_id else None


def minute_key(value: Any) -> tuple[int, int, str]:
    text = str(value or "").strip().replace("’", "").replace("'", "")
    match = re.match(r"^(\d+)(?:\+(\d+))?", text)
    if not match:
        return (999, 0, text)
    return (int(match.group(1)), int(match.group(2) or 0), text)


def iter_goal_events(situation: dict[str, Any]) -> list[dict[str, Any]]:
    events = ((situation.get("info") or {}).get("events") or {})
    goals: list[dict[str, Any]] = []
    if not isinstance(events, dict):
        return goals

    for _, bucket in events.items():
        minute = bucket.get("minute")
        for side_key, side in (("teamAEvents", "A"), ("teamBEvents", "B")):
            for event in bucket.get(side_key) or []:
                icon = event.get("event_pic")
                if icon in GOAL_ICONS:
                    goal_type = "goal"
                elif icon in OWN_GOAL_ICONS:
                    goal_type = "own_goal"
                else:
                    continue
                goals.append(
                    {
                        "minute": str(minute),
                        "minute_key": minute_key(minute),
                        "side": side,
                        "person": event.get("person") or "",
                        "person_id": str(event.get("person_id") or ""),
                        "icon": icon,
                        "goal_type": goal_type,
                    }
                )
    return sorted(goals, key=lambda item: item["minute_key"])


def dedupe_adjacent_goals(goals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    for goal in goals:
        current_minute = goal["minute_key"][0] + goal["minute_key"][1] / 100
        duplicate = False
        for previous in reversed(deduped[-3:]):
            previous_minute = previous["minute_key"][0] + previous["minute_key"][1] / 100
            if (
                goal["side"] == previous["side"]
                and goal["person_id"] == previous["person_id"]
                and goal["icon"] == previous["icon"]
                and abs(current_minute - previous_minute) <= 1
            ):
                duplicate = True
                break
        if not duplicate:
            deduped.append(goal)
    return deduped


def collect_unknown_icons(situation: dict[str, Any]) -> set[str]:
    known = GOAL_ICONS | OWN_GOAL_ICONS | IGNORED_GOAL_LIKE_ICONS
    events = ((situation.get("info") or {}).get("events") or {})
    unknown: set[str] = set()
    if not isinstance(events, dict):
        return unknown
    for _, bucket in events.items():
        for side_key in ("teamAEvents", "teamBEvents"):
            for event in bucket.get(side_key) or []:
                icon = event.get("event_pic")
                if icon and icon not in known:
                    unknown.add(icon)
    return unknown


def analyse_match(row: dict[str, Any], situation: dict[str, Any], messi_side: str) -> dict[str, Any]:
    fs_a = as_int(row.get("fs_A"))
    fs_b = as_int(row.get("fs_B"))
    other_side = "B" if messi_side == "A" else "A"

    def classify_team_goal(goal: dict[str, Any]) -> str:
        if goal["goal_type"] == "own_goal":
            return "own_goal"
        if goal["person_id"] in MESSI_PERSON_IDS:
            return "messi"
        return "teammate"

    def walk(
        goals_to_walk: list[dict[str, Any]],
    ) -> tuple[dict[str, int], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        score = {"A": 0, "B": 0}
        equalizers: list[dict[str, Any]] = []
        go_ahead_goals: list[dict[str, Any]] = []
        lead_extenders: list[dict[str, Any]] = []
        for goal in goals_to_walk:
            scoring_side = goal["side"]
            before_for = score[messi_side]
            before_against = score[other_side]
            score[scoring_side] += 1
            after_for = score[messi_side]
            after_against = score[other_side]

            if scoring_side == messi_side and before_for < before_against and after_for == after_against:
                equalizers.append({**goal, "scorer_class": classify_team_goal(goal)})
            if scoring_side == messi_side and before_for == before_against and after_for > after_against:
                go_ahead_goals.append({**goal, "scorer_class": classify_team_goal(goal)})
            if scoring_side == messi_side and before_for > before_against:
                lead_extenders.append({**goal, "scorer_class": classify_team_goal(goal)})
        return score, equalizers, go_ahead_goals, lead_extenders

    goals = iter_goal_events(situation)
    score, equalizers, go_ahead_goals, lead_extenders = walk(goals)
    used_deduped_goals = False
    if fs_a is not None and fs_b is not None and (score["A"] != fs_a or score["B"] != fs_b):
        deduped_goals = dedupe_adjacent_goals(goals)
        deduped_score, deduped_equalizers, deduped_go_ahead_goals, deduped_lead_extenders = walk(deduped_goals)
        if deduped_score["A"] == fs_a and deduped_score["B"] == fs_b:
            goals = deduped_goals
            score = deduped_score
            equalizers = deduped_equalizers
            go_ahead_goals = deduped_go_ahead_goals
            lead_extenders = deduped_lead_extenders
            used_deduped_goals = True

    score_matches = fs_a is not None and fs_b is not None and score["A"] == fs_a and score["B"] == fs_b
    return {
        "goals": goals,
        "equalizers": equalizers,
        "go_ahead_goals": go_ahead_goals,
        "lead_extenders": lead_extenders,
        "score_from_events": f'{score["A"]}-{score["B"]}',
        "score_matches": score_matches,
        "used_deduped_goals": used_deduped_goals,
    }


def fetch_player_matches(player_id: str, raw_dir: Path, refresh: bool, limit: int) -> list[dict[str, Any]]:
    page = 1
    rows: list[dict[str, Any]] = []
    total_page = None
    while total_page is None or page <= total_page:
        url = PLAYER_MATCHES_URL.format(player_id=quote(player_id), page=page, limit=limit)
        data = fetch_json(url, raw_dir / f"player_matches_{player_id}_p{page}_l{limit}.json", refresh)
        rows.extend(data.get("matches") or [])
        total_page = int(data.get("total_page") or page)
        page += 1
    return rows


def write_outputs(
    summary: dict[str, Any],
    equalizer_matches: list[dict[str, Any]],
    go_ahead_matches: list[dict[str, Any]],
    messi_go_ahead_then_extension_matches: list[dict[str, Any]],
    leading_matches: list[dict[str, Any]],
    out_dir: Path,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    equalizer_columns = [
        "match_id",
        "date",
        "competition",
        "team_A",
        "team_B",
        "final_score",
        "messi_side",
        "classification",
        "equalizer_minutes",
        "equalizer_scorers",
        "equalizer_types",
        "event_score",
    ]
    with (out_dir / "equalizer_matches.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=equalizer_columns)
        writer.writeheader()
        for row in sorted(equalizer_matches, key=lambda item: str(item.get("date") or "")):
            writer.writerow({key: row.get(key, "") for key in equalizer_columns})

    go_ahead_columns = [
        "match_id",
        "date",
        "competition",
        "team_A",
        "team_B",
        "final_score",
        "messi_side",
        "classification",
        "go_ahead_minutes",
        "go_ahead_scorers",
        "go_ahead_types",
        "event_score",
    ]
    with (out_dir / "go_ahead_matches.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=go_ahead_columns)
        writer.writeheader()
        for row in sorted(go_ahead_matches, key=lambda item: str(item.get("date") or "")):
            writer.writerow({key: row.get(key, "") for key in go_ahead_columns})

    combo_columns = [
        "match_id",
        "date",
        "competition",
        "team_A",
        "team_B",
        "final_score",
        "messi_side",
        "messi_go_ahead_minutes",
        "messi_extension_minutes",
        "messi_extension_scorers",
        "event_score",
    ]
    with (out_dir / "messi_go_ahead_then_extension_matches.csv").open(
        "w", newline="", encoding="utf-8-sig"
    ) as file:
        writer = csv.DictWriter(file, fieldnames=combo_columns)
        writer.writeheader()
        for row in sorted(
            messi_go_ahead_then_extension_matches,
            key=lambda item: str(item.get("date") or ""),
        ):
            writer.writerow({key: row.get(key, "") for key in combo_columns})

    leading_columns = [
        "match_id",
        "date",
        "competition",
        "team_A",
        "team_B",
        "final_score",
        "messi_side",
        "classification",
        "leading_goal_minutes",
        "leading_goal_scorers",
        "leading_goal_types",
        "event_score",
    ]
    with (out_dir / "leading_extension_matches.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=leading_columns)
        writer.writeheader()
        for row in sorted(leading_matches, key=lambda item: str(item.get("date") or "")):
            writer.writerow({key: row.get(key, "") for key in leading_columns})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--player-id", default=PLAYER_ID)
    parser.add_argument("--cache-dir", default="data/raw")
    parser.add_argument("--out-dir", default="data/results")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--limit", type=int, default=100, help="page size for player match API")
    parser.add_argument("--max-played", type=int, default=0, help="debug limit; 0 means all played matches")
    parser.add_argument("--workers", type=int, default=4, help="concurrent match-detail fetches")
    parser.add_argument(
        "--include-mismatch",
        action="store_true",
        help="include matches whose event goal count does not equal final score",
    )
    args = parser.parse_args()

    raw_dir = Path(args.cache_dir)
    out_dir = Path(args.out_dir)
    rows = fetch_player_matches(args.player_id, raw_dir, args.refresh, args.limit)
    played_rows = [row for row in rows if played_match(row)]
    if args.max_played:
        played_rows = played_rows[: args.max_played]

    known_team_ids = {"67", "1756", "731", "79983", "80323", "92531"}
    for row in played_rows:
        inferred = infer_team_from_result(row)
        if inferred:
            known_team_ids.add(inferred)

    totals = {
        "listed_matches": len(rows),
        "played_matches": len(played_rows),
        "analysed_matches": 0,
        "skipped_no_game_id": 0,
        "skipped_unknown_side": 0,
        "skipped_fetch_or_empty": 0,
        "skipped_score_mismatch": 0,
        "trailing_equalized_matches": 0,
        "messi_equalizer_matches": 0,
        "teammate_equalizer_matches": 0,
        "own_goal_equalizer_matches": 0,
        "go_ahead_matches": 0,
        "messi_go_ahead_matches": 0,
        "teammate_go_ahead_matches": 0,
        "own_goal_go_ahead_matches": 0,
        "go_ahead_goals": 0,
        "messi_go_ahead_goals": 0,
        "teammate_go_ahead_goals": 0,
        "own_goal_go_ahead_goals": 0,
        "messi_go_ahead_then_extension_matches": 0,
        "messi_go_ahead_then_extension_goals": 0,
        "leading_extended_matches": 0,
        "messi_leading_extension_matches": 0,
        "teammate_leading_extension_matches": 0,
        "own_goal_leading_extension_matches": 0,
        "leading_extension_goals": 0,
        "messi_leading_extension_goals": 0,
        "teammate_leading_extension_goals": 0,
        "own_goal_leading_extension_goals": 0,
    }
    equalizer_rows: list[dict[str, Any]] = []
    go_ahead_rows: list[dict[str, Any]] = []
    messi_go_ahead_then_extension_rows: list[dict[str, Any]] = []
    leading_rows: list[dict[str, Any]] = []
    skipped_rows: list[dict[str, Any]] = []
    unknown_icons: dict[str, int] = {}
    tasks: list[dict[str, Any]] = []
    for row in played_rows:
        game_id = game_id_from_row(row)
        if not game_id:
            totals["skipped_no_game_id"] += 1
            skipped_rows.append({"match_id": row.get("match_id"), "reason": "no_game_id"})
            continue
        messi_side = infer_messi_side(row, known_team_ids)
        if not messi_side:
            totals["skipped_unknown_side"] += 1
            skipped_rows.append({"match_id": row.get("match_id"), "reason": "unknown_side"})
            continue
        tasks.append({"row": row, "game_id": game_id, "messi_side": messi_side})

    def fetch_situation(task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
        url = MATCH_SITUATION_URL.format(game_id=quote(task["game_id"]))
        try:
            situation_data = fetch_json(url, raw_dir / f"match_situation_{task['game_id']}.json", args.refresh)
        except RuntimeError as exc:
            return task, None, str(exc)
        if not isinstance(situation_data, dict) or not situation_data:
            return task, None, "empty_situation"
        return task, situation_data, None

    workers = max(1, args.workers)
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(fetch_situation, task) for task in tasks]
        for future in as_completed(futures):
            task, situation, error = future.result()
            row = task["row"]
            messi_side = task["messi_side"]
            completed += 1
            if completed % 50 == 0:
                print(f"processed {completed}/{len(tasks)} fetchable played matches")
            if error or situation is None:
                totals["skipped_fetch_or_empty"] += 1
                skipped_rows.append({"match_id": row.get("match_id"), "reason": error or "fetch_or_empty"})
                continue

            for icon in collect_unknown_icons(situation):
                unknown_icons[icon] = unknown_icons.get(icon, 0) + 1

            analysed = analyse_match(row, situation, messi_side)
            if not analysed["score_matches"] and not args.include_mismatch:
                totals["skipped_score_mismatch"] += 1
                skipped_rows.append(
                    {
                        "match_id": row.get("match_id"),
                        "reason": "score_mismatch",
                        "final_score": f'{row.get("fs_A")}-{row.get("fs_B")}',
                        "event_score": analysed["score_from_events"],
                    }
                )
                continue

            totals["analysed_matches"] += 1
            equalizers = analysed["equalizers"]
            if equalizers:
                classes = {goal["scorer_class"] for goal in equalizers}
                if "messi" in classes:
                    classification = "messi"
                    totals["messi_equalizer_matches"] += 1
                elif "teammate" in classes:
                    classification = "teammate"
                    totals["teammate_equalizer_matches"] += 1
                else:
                    classification = "own_goal"
                    totals["own_goal_equalizer_matches"] += 1
                totals["trailing_equalized_matches"] += 1

                equalizer_rows.append(
                    {
                        "match_id": row.get("match_id"),
                        "date": row.get("start_play"),
                        "competition": row.get("competition_name"),
                        "team_A": row.get("team_A_name"),
                        "team_B": row.get("team_B_name"),
                        "final_score": f'{row.get("fs_A")}-{row.get("fs_B")}',
                        "messi_side": messi_side,
                        "classification": classification,
                        "equalizer_minutes": ";".join(goal["minute"] for goal in equalizers),
                        "equalizer_scorers": ";".join(goal["person"] for goal in equalizers),
                        "equalizer_types": ";".join(goal["goal_type"] for goal in equalizers),
                        "event_score": analysed["score_from_events"],
                    }
                )

            go_ahead_goals = analysed["go_ahead_goals"]
            if go_ahead_goals:
                totals["go_ahead_matches"] += 1
                totals["go_ahead_goals"] += len(go_ahead_goals)
                for goal in go_ahead_goals:
                    totals[f"{goal['scorer_class']}_go_ahead_goals"] += 1

                classes = {goal["scorer_class"] for goal in go_ahead_goals}
                if "messi" in classes:
                    classification = "messi"
                    totals["messi_go_ahead_matches"] += 1
                elif "teammate" in classes:
                    classification = "teammate"
                    totals["teammate_go_ahead_matches"] += 1
                else:
                    classification = "own_goal"
                    totals["own_goal_go_ahead_matches"] += 1

                go_ahead_rows.append(
                    {
                        "match_id": row.get("match_id"),
                        "date": row.get("start_play"),
                        "competition": row.get("competition_name"),
                        "team_A": row.get("team_A_name"),
                        "team_B": row.get("team_B_name"),
                        "final_score": f'{row.get("fs_A")}-{row.get("fs_B")}',
                        "messi_side": messi_side,
                        "classification": classification,
                        "go_ahead_minutes": ";".join(goal["minute"] for goal in go_ahead_goals),
                        "go_ahead_scorers": ";".join(goal["person"] for goal in go_ahead_goals),
                        "go_ahead_types": ";".join(goal["goal_type"] for goal in go_ahead_goals),
                        "event_score": analysed["score_from_events"],
                    }
                )

            lead_extenders = analysed["lead_extenders"]
            messi_go_aheads = [
                goal for goal in go_ahead_goals if goal["scorer_class"] == "messi"
            ]
            messi_extensions_after_go_ahead: list[dict[str, Any]] = []
            if messi_go_aheads:
                first_messi_go_ahead_key = min(goal["minute_key"] for goal in messi_go_aheads)
                messi_extensions_after_go_ahead = [
                    goal
                    for goal in lead_extenders
                    if goal["scorer_class"] == "messi" and goal["minute_key"] > first_messi_go_ahead_key
                ]
            if messi_extensions_after_go_ahead:
                totals["messi_go_ahead_then_extension_matches"] += 1
                totals["messi_go_ahead_then_extension_goals"] += len(messi_extensions_after_go_ahead)
                messi_go_ahead_then_extension_rows.append(
                    {
                        "match_id": row.get("match_id"),
                        "date": row.get("start_play"),
                        "competition": row.get("competition_name"),
                        "team_A": row.get("team_A_name"),
                        "team_B": row.get("team_B_name"),
                        "final_score": f'{row.get("fs_A")}-{row.get("fs_B")}',
                        "messi_side": messi_side,
                        "messi_go_ahead_minutes": ";".join(goal["minute"] for goal in messi_go_aheads),
                        "messi_extension_minutes": ";".join(
                            goal["minute"] for goal in messi_extensions_after_go_ahead
                        ),
                        "messi_extension_scorers": ";".join(
                            goal["person"] for goal in messi_extensions_after_go_ahead
                        ),
                        "event_score": analysed["score_from_events"],
                    }
                )

            if lead_extenders:
                totals["leading_extended_matches"] += 1
                totals["leading_extension_goals"] += len(lead_extenders)
                for goal in lead_extenders:
                    totals[f"{goal['scorer_class']}_leading_extension_goals"] += 1

                classes = {goal["scorer_class"] for goal in lead_extenders}
                if "messi" in classes:
                    classification = "messi"
                    totals["messi_leading_extension_matches"] += 1
                elif "teammate" in classes:
                    classification = "teammate"
                    totals["teammate_leading_extension_matches"] += 1
                else:
                    classification = "own_goal"
                    totals["own_goal_leading_extension_matches"] += 1

                leading_rows.append(
                    {
                        "match_id": row.get("match_id"),
                        "date": row.get("start_play"),
                        "competition": row.get("competition_name"),
                        "team_A": row.get("team_A_name"),
                        "team_B": row.get("team_B_name"),
                        "final_score": f'{row.get("fs_A")}-{row.get("fs_B")}',
                        "messi_side": messi_side,
                        "classification": classification,
                        "leading_goal_minutes": ";".join(goal["minute"] for goal in lead_extenders),
                        "leading_goal_scorers": ";".join(goal["person"] for goal in lead_extenders),
                        "leading_goal_types": ";".join(goal["goal_type"] for goal in lead_extenders),
                        "event_score": analysed["score_from_events"],
                    }
                )

    total_equalized = totals["trailing_equalized_matches"]
    total_go_ahead = totals["go_ahead_matches"]
    total_go_ahead_goals = totals["go_ahead_goals"]
    total_messi_go_ahead = totals["messi_go_ahead_matches"]
    total_messi_go_ahead_goals = totals["messi_go_ahead_goals"]
    total_leading_extended = totals["leading_extended_matches"]
    total_leading_extension_goals = totals["leading_extension_goals"]
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "definition": (
            "A match is counted when Messi's team was trailing immediately before a goal "
            "and that goal made the score level. One match is classified as Messi if any "
            "such equalizer was scored by Messi; otherwise teammate; otherwise own_goal. "
            "Leading extension means Messi's team was already leading immediately before "
            "a goal by Messi's team, and that goal increased the lead."
        ),
        "totals": totals,
        "percentages": {
            "messi_equalizer_share": round(totals["messi_equalizer_matches"] / total_equalized * 100, 2)
            if total_equalized
            else 0.0,
            "teammate_equalizer_share": round(totals["teammate_equalizer_matches"] / total_equalized * 100, 2)
            if total_equalized
            else 0.0,
            "own_goal_equalizer_share": round(totals["own_goal_equalizer_matches"] / total_equalized * 100, 2)
            if total_equalized
            else 0.0,
            "messi_go_ahead_match_share": round(totals["messi_go_ahead_matches"] / total_go_ahead * 100, 2)
            if total_go_ahead
            else 0.0,
            "teammate_go_ahead_match_share": round(totals["teammate_go_ahead_matches"] / total_go_ahead * 100, 2)
            if total_go_ahead
            else 0.0,
            "own_goal_go_ahead_match_share": round(totals["own_goal_go_ahead_matches"] / total_go_ahead * 100, 2)
            if total_go_ahead
            else 0.0,
            "messi_go_ahead_goal_share": round(totals["messi_go_ahead_goals"] / total_go_ahead_goals * 100, 2)
            if total_go_ahead_goals
            else 0.0,
            "teammate_go_ahead_goal_share": round(
                totals["teammate_go_ahead_goals"] / total_go_ahead_goals * 100, 2
            )
            if total_go_ahead_goals
            else 0.0,
            "own_goal_go_ahead_goal_share": round(
                totals["own_goal_go_ahead_goals"] / total_go_ahead_goals * 100, 2
            )
            if total_go_ahead_goals
            else 0.0,
            "messi_go_ahead_then_extension_match_share_of_messi_go_ahead": round(
                totals["messi_go_ahead_then_extension_matches"] / total_messi_go_ahead * 100, 2
            )
            if total_messi_go_ahead
            else 0.0,
            "messi_go_ahead_then_extension_goal_share_of_messi_go_ahead_goals": round(
                totals["messi_go_ahead_then_extension_goals"] / total_messi_go_ahead_goals * 100, 2
            )
            if total_messi_go_ahead_goals
            else 0.0,
            "messi_leading_extension_match_share": round(
                totals["messi_leading_extension_matches"] / total_leading_extended * 100, 2
            )
            if total_leading_extended
            else 0.0,
            "teammate_leading_extension_match_share": round(
                totals["teammate_leading_extension_matches"] / total_leading_extended * 100, 2
            )
            if total_leading_extended
            else 0.0,
            "own_goal_leading_extension_match_share": round(
                totals["own_goal_leading_extension_matches"] / total_leading_extended * 100, 2
            )
            if total_leading_extended
            else 0.0,
            "messi_leading_extension_goal_share": round(
                totals["messi_leading_extension_goals"] / total_leading_extension_goals * 100, 2
            )
            if total_leading_extension_goals
            else 0.0,
            "teammate_leading_extension_goal_share": round(
                totals["teammate_leading_extension_goals"] / total_leading_extension_goals * 100, 2
            )
            if total_leading_extension_goals
            else 0.0,
            "own_goal_leading_extension_goal_share": round(
                totals["own_goal_leading_extension_goals"] / total_leading_extension_goals * 100, 2
            )
            if total_leading_extension_goals
            else 0.0,
        },
        "unknown_non_goal_icons": unknown_icons,
    }
    write_outputs(
        summary,
        equalizer_rows,
        go_ahead_rows,
        messi_go_ahead_then_extension_rows,
        leading_rows,
        out_dir,
    )
    (out_dir / "skipped_matches.json").write_text(
        json.dumps(skipped_rows, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
