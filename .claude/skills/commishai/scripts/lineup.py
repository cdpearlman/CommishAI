"""Set lineup slots directly through ESPN's lineup API (no browser).

Default is a dry run: it validates the moves against the live roster and prints
the payload. Pass --apply to send it. Lineup slot moves only: no adds, drops,
waivers or trades.
"""

from collections import Counter
from typing import Any, Dict, List, Tuple

import requests

WRITES_URL = (
    "https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/{year}"
    "/segments/0/leagues/{league_id}/transactions/"
)

SLOT_IDS = {"QB": 0, "RB": 2, "WR": 4, "TE": 6, "D/ST": 16, "DST": 16, "K": 17,
            "BENCH": 20, "BE": 20, "IR": 21, "FLEX": 23}
SLOT_NAMES = {0: "QB", 2: "RB", 4: "WR", 6: "TE", 16: "D/ST", 17: "K",
              20: "BENCH", 21: "IR", 23: "FLEX"}
NON_STARTING = {20, 21}


class LineupError(RuntimeError):
    pass


def _fetch(league, week: int) -> Tuple[List[Dict[str, Any]], Dict[int, int]]:
    data = league.espn_request.league_get(
        params={"view": ["mRoster", "mSettings"], "scoringPeriodId": week})
    counts = {int(k): v for k, v in
              data["settings"]["rosterSettings"]["lineupSlotCounts"].items() if v}
    return data["teams"], counts


def _my_entries(teams, team_id: int) -> List[Dict[str, Any]]:
    for t in teams:
        if t["id"] == team_id:
            return t["roster"]["entries"]
    raise LineupError(f"team {team_id} not found")


def _match(entries, name: str) -> Dict[str, Any]:
    q = name.lower().strip()
    hits = [e for e in entries
            if q in e["playerPoolEntry"]["player"]["fullName"].lower()]
    if len(hits) != 1:
        names = [e["playerPoolEntry"]["player"]["fullName"] for e in hits]
        raise LineupError(f"'{name}' matched {len(hits)} roster players {names}; be more specific")
    return hits[0]


def plan_moves(league, cfg, week: int, specs: List[str]):
    """Turn ["Rodriguez:RB", "Tuten:BENCH"] into validated ESPN lineup items."""
    teams, counts = _fetch(league, week)
    entries = _my_entries(teams, cfg["team_id"])
    slots = {e["playerId"]: e["lineupSlotId"] for e in entries}
    items, notes = [], []

    for spec in specs:
        if ":" not in spec:
            raise LineupError(f"'{spec}' should look like NAME:SLOT")
        name, slot = spec.rsplit(":", 1)
        to_slot = SLOT_IDS.get(slot.strip().upper())
        if to_slot is None:
            raise LineupError(f"unknown slot '{slot}' (use {sorted(set(SLOT_IDS))})")
        e = _match(entries, name)
        p = e["playerPoolEntry"]["player"]
        if to_slot not in p.get("eligibleSlots", []):
            raise LineupError(f"{p['fullName']} is not eligible for {SLOT_NAMES[to_slot]}")
        if e["playerPoolEntry"].get("lineupLocked"):
            raise LineupError(f"{p['fullName']}'s game has locked")
        frm = slots[e["playerId"]]
        if frm == to_slot:
            notes.append(f"{p['fullName']} already at {SLOT_NAMES.get(frm, frm)}")
            continue
        slots[e["playerId"]] = to_slot
        items.append({"playerId": e["playerId"], "type": "LINEUP",
                      "fromLineupSlotId": frm, "toLineupSlotId": to_slot})
        notes.append(f"{p['fullName']}: {SLOT_NAMES.get(frm, frm)} -> {SLOT_NAMES[to_slot]}")

    used = Counter(s for s in slots.values() if s not in NON_STARTING)
    over = {SLOT_NAMES.get(s, s): f"{n}/{counts.get(s, 0)}"
            for s, n in used.items() if n > counts.get(s, 0)}
    if over:
        raise LineupError(f"resulting lineup overfills slots {over}; move the current "
                          f"starter out in the same command")
    return items, notes


def _post(cfg, week: int, tx_type: str, items, extra=None) -> Dict[str, Any]:
    if not (cfg.get("espn_s2") and cfg.get("swid")):
        raise LineupError("ESPN_S2/SWID missing from .env")
    payload = {"isLeagueManager": False, "teamId": cfg["team_id"], "type": tx_type,
               "memberId": cfg["swid"], "scoringPeriodId": week,
               "executionType": "EXECUTE", "items": items}
    payload.update(extra or {})
    url = WRITES_URL.format(year=cfg["year"], league_id=cfg["league_id"])
    try:
        r = requests.post(url, json=payload, timeout=30,
                          cookies={"espn_s2": cfg["espn_s2"], "SWID": cfg["swid"]})
    except requests.RequestException as exc:
        raise LineupError(f"could not reach ESPN's write API ({type(exc).__name__}). "
                          f"Is lm-api-writes.fantasy.espn.com on the network allowlist?")
    if r.status_code in (401, 403):
        raise LineupError(f"ESPN refused the write ({r.status_code}): cookies expired, "
                          f"or the network allowlist blocked lm-api-writes.fantasy.espn.com")
    if not r.ok:
        raise LineupError(f"ESPN returned {r.status_code}: {r.text[:300]}")
    return r.json()


def apply_moves(cfg, week: int, items) -> Dict[str, Any]:
    return _post(cfg, week, "ROSTER", items)


# ---- adds / drops / waiver claims -------------------------------------------

def _pool_lookup(league, week: int, name: str) -> Dict[str, Any]:
    """Find an unrostered player (free agent or on waivers) by name."""
    import json
    flt = {"players": {"filterStatus": {"value": ["FREEAGENT", "WAIVERS"]},
                       "limit": 2000,
                       "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
    data = league.espn_request.league_get(
        params={"view": "kona_player_info", "scoringPeriodId": week},
        headers={"x-fantasy-filter": json.dumps(flt)})
    q = name.lower().strip()
    hits = [p for p in data["players"] if q in p["player"]["fullName"].lower()]
    exact = [p for p in hits if p["player"]["fullName"].lower() == q]
    hits = exact or hits
    if len(hits) != 1:
        names = [p["player"]["fullName"] for p in hits[:8]]
        raise LineupError(f"'{name}' matched {len(hits)} unrostered players {names}; "
                          f"be more specific (or they are on someone's roster)")
    return hits[0]


def plan_claim(league, cfg, week: int, add: str, drop=None):
    """Validate an add (+ optional drop). Returns (tx_type, items, notes)."""
    teams, counts = _fetch(league, week)
    entries = _my_entries(teams, cfg["team_id"])
    p = _pool_lookup(league, week, add)
    status = p["status"]  # FREEAGENT or WAIVERS
    tx_type = "WAIVER" if status == "WAIVERS" else "FREEAGENT"
    items = [{"playerId": p["id"], "type": "ADD", "toTeamId": cfg["team_id"]}]
    notes = [f"ADD {p['player']['fullName']} ({status.lower()})"]

    if drop:
        e = _match(entries, drop)
        dp = e["playerPoolEntry"]["player"]
        if e["playerPoolEntry"].get("lineupLocked"):
            raise LineupError(f"{dp['fullName']}'s game has locked; can't drop now")
        items.append({"playerId": e["playerId"], "type": "DROP",
                      "fromTeamId": cfg["team_id"]})
        notes.append(f"DROP {dp['fullName']}"
                     + (f" (currently {SLOT_NAMES.get(e['lineupSlotId'])})"
                        if e["lineupSlotId"] not in NON_STARTING else ""))
    else:
        active = [e for e in entries if e["lineupSlotId"] != 21]
        cap = sum(v for k, v in counts.items() if k != 21)
        if len(active) >= cap:
            raise LineupError(f"roster is full ({len(active)}/{cap}); give --drop")
    return tx_type, items, notes


def apply_claim(cfg, week: int, tx_type: str, items) -> Dict[str, Any]:
    extra = {"bidAmount": 0} if tx_type == "WAIVER" else None
    return _post(cfg, week, tx_type, items, extra)


def pending_claims(league, cfg, week: int):
    """This team's pending waiver claims, in ESPN's order."""
    data = league.espn_request.league_get(
        params={"view": "mTransactions2", "scoringPeriodId": week})
    out = []
    for t in data.get("transactions", []):
        if t.get("teamId") == cfg["team_id"] and t.get("isPending"):
            out.append({"id": t.get("id"), "type": t.get("type"),
                        "status": t.get("status"),
                        "items": [(i["type"], i["playerId"]) for i in t.get("items", [])]})
    return out
