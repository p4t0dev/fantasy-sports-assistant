"""Fantasy playoffs: where one roster stands in its league's brackets.

Sleeper runs two brackets once the regular season of a league is over: the
winners bracket for the title and the losers bracket for everyone else. Both
come as a list of matches:

    {"m": 3, "r": 2, "t1": 7, "t2": None, "t2_from": {"w": 1}, "w": None, "l": None, "p": 1}

`m` the match, `r` its round, `t1`/`t2` the rosters once known, `t*_from`
where a slot is filled from (the winner `w` or loser `l` of an earlier
match), `w`/`l` the result once played, `p` the place the match decides.

The losers bracket comes in two kinds, told apart by `settings.playoff_type`
(checked against the 2025 results of the user's leagues):

    0  toilet bowl  - `w` is the roster with FEWER points and it advances;
                      the `w` of the p=1 match finishes last
    1  consolation  - the higher score advances, as in the winners bracket

Either way a manager wants as many points as possible each week, so the
lineup advice does not change. What changes is what the week is about, and
whether there is a week left at all.
"""
import math

TOILET_BOWL = 0


def playoff_rounds(settings):
    """Rounds of the winners bracket, from the number of playoff teams."""
    teams = (settings or {}).get("playoff_teams") or 0
    return math.ceil(math.log2(teams)) if teams >= 2 else 0


def round_weeks(settings, rounds):
    """{round: [weeks]} - both brackets play their round r in the same weeks.

    `playoff_round_type`: 0 one week per round, 1 a two-week final, 2 two
    weeks per round. Only 0 occurs in the user's leagues; 1 and 2 follow the
    order of Sleeper's own settings menu.
    """
    settings = settings or {}
    start = settings.get("playoff_week_start") or 0
    if not start or not rounds:
        return {}
    kind = settings.get("playoff_round_type") or 0
    out, week = {}, start
    for r in range(1, rounds + 1):
        span = 2 if kind == 2 or (kind == 1 and r == rounds) else 1
        out[r] = list(range(week, week + span))
        week += span
    return out


def final_week(settings):
    """The last week this league plays, or None for a league without playoffs."""
    weeks = round_weeks(settings, playoff_rounds(settings))
    return max(max(w) for w in weeks.values()) if weeks else None


def in_playoffs(league, week):
    """Has this league's postseason begun?

    Sleeper flips `status` to post_season when it does; the week check covers
    the hours in which the week has turned but the status has not yet.
    """
    league = league or {}
    status = league.get("status")
    if status == "post_season":
        return True
    start = (league.get("settings") or {}).get("playoff_week_start") or 0
    return status == "in_season" and bool(start) and week is not None and week >= start


def reachable(bracket, roster_id):
    """Matches this roster plays or can still get into, by match number."""
    by_m = {m.get("m"): m for m in bracket or []}
    reach = set()
    changed = True
    while changed:
        changed = False
        for m in bracket or []:
            if m.get("m") in reach:
                continue
            if roster_id in (m.get("t1"), m.get("t2")):
                reach.add(m.get("m"))
                changed = True
                continue
            for side in ("t1", "t2"):
                if m.get(side) is not None:
                    continue  # that seat is taken, and not by us
                if not m.get(f"{side}_from") and any(
                        by_m[x].get("r", 0) < (m.get("r") or 0) and by_m[x].get("w") is None
                        for x in reach):
                    # An empty seat that says nowhere where it is filled from:
                    # Sleeper's 8-team brackets leave round 2 like that until
                    # round 1 is played. Open to anyone with a match before it
                    # still to play; once ours is played Sleeper has seated
                    # the round, and an empty seat left over is no one's.
                    reach.add(m.get("m"))
                    changed = True
                    break
                for outcome, src in (m.get(f"{side}_from") or {}).items():
                    feeder = by_m.get(src)
                    if (src in reach and feeder is not None
                            and feeder.get(outcome) in (None, roster_id)):
                        reach.add(m.get("m"))
                        changed = True
    return [by_m[m] for m in sorted(reach)]


ROUND_NAMES = {0: "Finale", 1: "Halbfinale", 2: "Viertelfinale", 3: "Achtelfinale"}


def _round_name(r, rounds):
    return ROUND_NAMES.get(rounds - r, f"Runde {r}")


def _final_place(matches, roster_id, bracket, settings, teams):
    """The place a finished roster ended on, if a placement match decided it."""
    decided = [m for m in matches if m.get("p") and m.get("w") is not None
               and roster_id in (m.get("w"), m.get("l"))]
    if not decided:
        return None
    m = decided[-1]
    won = m.get("w") == roster_id
    p = m["p"]
    if bracket == "winners":
        return p if won else p + 1
    if settings.get("playoff_type") == TOILET_BOWL:
        # Counted from the bottom: the "winner" of the p=1 match is last.
        return teams - (p - 1) - (0 if won else 1) if teams else None
    return (settings.get("playoff_teams") or 0) + p + (0 if won else 1)


def standing(league, roster_id, winners, losers, week):
    """Where `roster_id` stands this postseason.

    `alive` - a match is still to play, in either bracket. `playing` - one of
    them is this week; alive and not playing is a bye. `weeks` are the weeks
    still to play if every match from here goes his way, so a waiver pickup
    is worth exactly those.
    """
    settings = (league or {}).get("settings") or {}
    teams = (league or {}).get("total_rosters") or settings.get("num_teams")
    base = {"bracket": None, "alive": False, "playing": False, "stakes": None,
            "round": None, "rounds": None, "round_name": None, "weeks": [],
            "next_week": None, "last_week": None, "final_place": None,
            "toilet_bowl": settings.get("playoff_type") == TOILET_BOWL}

    for name, bracket in (("winners", winners), ("losers", losers)):
        matches = reachable(bracket, roster_id)
        if matches:
            break
    else:
        return {**base, "label": "Nicht in den Playoffs"}

    rounds = max((m.get("r") or 0) for m in bracket)
    weeks_of = round_weeks(settings, max(rounds, playoff_rounds(settings)))
    pending = [m for m in matches if m.get("w") is None]
    out = {**base, "bracket": name, "rounds": rounds}

    if not pending:
        place = _final_place(matches, roster_id, name, settings, teams)
        out["final_place"] = place
        if name == "winners" and place == 1:
            out["label"] = "Meister 🏆"
        elif place:
            out["label"] = f"Saison beendet · Platz {place}"
        else:
            out["label"] = "Ausgeschieden"
        return out

    weeks = sorted({w for m in pending for w in weeks_of.get(m.get("r"), [])})
    upcoming = [w for w in weeks if week is None or w >= week]
    r_now = min(m.get("r") or 0 for m in pending)
    places = [m["p"] for m in pending if m.get("p")]
    best = min(places) if places else None

    if name == "winners":
        stakes = "title" if best in (None, 1) else "place"
    elif out["toilet_bowl"]:
        # In a toilet bowl the p=1 match decides last place: as long as it
        # is reachable, the race against the bottom is still on.
        stakes = "toilet" if best in (None, 1) else "place"
    else:
        stakes = "consolation"

    out.update({
        "alive": True,
        "playing": week is None or week in weeks,
        "stakes": stakes,
        "round": r_now,
        "round_name": _round_name(r_now, rounds),
        "weeks": upcoming,
        "next_week": upcoming[0] if upcoming else None,
        "last_week": upcoming[-1] if upcoming else None,
    })

    if stakes == "title":
        label = f"Titelrennen · {out['round_name']}"
    elif stakes == "toilet":
        label = "Toilet Bowl · gegen den letzten Platz"
    elif stakes == "consolation":
        label = f"Trostrunde · {out['round_name']}"
    else:
        label = f"Spiel um Platz {_place_at_stake(best, name, settings, teams)}"
    if not out["playing"] and out["next_week"]:
        label += f" · Freilos, weiter in W{out['next_week']}"
    out["label"] = label
    return out


def _place_at_stake(p, bracket, settings, teams):
    """The better of the two places a placement match decides, as a standing."""
    if bracket == "winners":
        return p
    if settings.get("playoff_type") == TOILET_BOWL and teams:
        return teams - p  # the p=3 match of a toilet bowl: teams-3 vs teams-2
    return (settings.get("playoff_teams") or 0) + p


def horizon(weeks, stand):
    """Weights for a forecast window `weeks` in the postseason: 1 for a week
    this roster still plays, 0 for a bye. None outside the postseason or once
    nothing is left to play - the caller's default applies then."""
    if not stand or not stand.get("alive"):
        return None
    played = set(stand.get("weeks") or [])
    weights = [1 if w in played else 0 for w in weeks]
    return weights if any(weights) else None
