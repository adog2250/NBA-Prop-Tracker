"""Collect game-specific injuries and confirmed/projected starters."""

import os

from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg

from backfill_season import fetch, get_teams


BLOCKED = {"Out", "Doubtful", "Injured Reserve"}
POSITIONS = ("pg", "sg", "sf", "pf", "c")


def team_code(value):
    code = str(value or "").upper()

    return {
        "GS": "GSW",
        "NY": "NYK",
        "SA": "SAS",
        "NO": "NOP",
        "UTAH": "UTA",
        "WSH": "WAS",
    }.get(code, code)


def athlete_id(athlete):
    raw = str(athlete.get("id") or "")

    return -int(raw) if raw.isdigit() else None


def injury_status(injury):
    fantasy = (
        (injury.get("details") or {}).get("fantasyStatus")
        or {}
    )

    values = {
        str(value or "").strip().upper()
        for value in (
            injury.get("status"),
            fantasy.get("description"),
            fantasy.get("abbreviation"),
        )
    }

    options = (
        ({"IR", "INJURED RESERVE", "INJURY RESERVE", "RESERVE INJURED"},
         "Injured Reserve"),
        ({"OUT", "O", "SUSPENDED"}, "Out"),
        ({"DOUBTFUL", "D"}, "Doubtful"),
        ({"DAY-TO-DAY", "DAY TO DAY", "DTD", "DD"}, "Day-to-Day"),
        ({"QUESTIONABLE", "Q", "GTD", "GAME TIME DECISION"}, "Questionable"),
        ({"PROBABLE", "P"}, "Probable"),
    )

    for aliases, label in options:
        if values & aliases:
            return label

    return str(
        injury.get("status") or "Unknown"
    )


def injury_description(injury):
    details = injury.get("details")
    details = details if isinstance(details, dict) else {}

    def clean(value):
        return " ".join(value.split()) if isinstance(value, str) else ""

    location = clean(details.get("location"))
    side = clean(details.get("side"))
    kind = clean(details.get("type"))
    if location.lower() in {"", "undisclosed", "unknown", "other", "n/a"}:
        location = ""
    if kind.lower() in {"", "injury", "undisclosed", "unknown", "other", "n/a"}:
        kind = ""
    if side.lower() not in {"left", "right", "both"}:
        side = ""
    words = []
    if location and side and not location.lower().startswith(side.lower() + " "):
        words.append(side)
    if location:
        words.append(location)
    if kind and kind.lower() not in location.lower():
        words.append(kind)

    if words:
        return " ".join(words)[:240]

    for key in ("shortComment", "longComment"):
        comment = clean(injury.get(key))
        if comment:
            return comment[:240]
    return None


def injury_records(payload, abbreviation):
    found = {}
    priority = {
        "Injured Reserve": 6, "Out": 5, "Doubtful": 4, "Day-to-Day": 3,
        "Questionable": 2, "Probable": 1,
    }
    for group in payload.get("injuries") or []:
        code = (group.get("team") or {}).get("abbreviation")
        if team_code(code) != team_code(abbreviation):
            continue
        for injury in group.get("injuries") or []:
            if not isinstance(injury, dict):
                continue
            pid = athlete_id(injury.get("athlete") or {})
            if pid is None:
                continue
            status = injury_status(injury)
            description = injury_description(injury)
            previous = found.get(pid)
            if previous is None or priority.get(status, 0) > priority.get(previous[0], 0):
                found[pid] = (status, description)
            elif status == previous[0] and not previous[1] and description:
                found[pid] = (status, description)
    return found


def injury_map(payload, abbreviation):
    return {
        player: report[0]
        for player, report in injury_records(payload, abbreviation).items()
    }


def resolve_statuses(
    payload,
    abbreviation,
    eligible,
    previous,
    announced=(),
):
    fresh = injury_map(
        payload,
        abbreviation,
    )

    report_present = False

    for group in payload.get("injuries") or []:
        code = (
            group.get("team") or {}
        ).get("abbreviation")

        injuries = group.get("injuries")

        if team_code(code) != team_code(abbreviation):
            continue

        if isinstance(injuries, list) and all(
            isinstance(item, dict)
            and athlete_id(
                item.get("athlete") or {}
            ) is not None
            for item in injuries
        ):
            report_present = True

    resolved = {}

    for pid in eligible:
        status = fresh.get(pid)

        if status in {
            "Out",
            "Doubtful",
            "Injured Reserve",
            "Day-to-Day",
            "Questionable",
            "Probable",
        }:
            resolved[pid] = status

        elif pid in announced or (
            pid not in fresh and report_present
        ):
            resolved[pid] = "Not listed"

        else:
            resolved[pid] = previous.get(pid)

    return resolved


def confirmed_starters(
    payload,
    abbreviation,
    eligible,
):
    groups = (
        (payload.get("boxscore") or {}).get("players")
        or []
    )

    for group in groups:
        code = str(
            (group.get("team") or {}).get("abbreviation")
            or ""
        ).upper()

        if team_code(code) != team_code(abbreviation):
            continue

        starters = set()

        for category in group.get("statistics") or []:
            for item in category.get("athletes") or []:
                pid = athlete_id(
                    item.get("athlete") or {}
                )

                if (
                    item.get("starter") is True
                    and pid in eligible
                ):
                    starters.add(pid)

        if len(starters) == 5:
            return starters

    return None


def projected_starters(
    payload,
    eligible,
    statuses,
):
    for chart in payload.get("depthchart") or []:
        positions = chart.get("positions") or {}
        chosen = set()

        for position in POSITIONS:
            athletes = (
                (positions.get(position) or {}).get("athletes")
                or []
            )

            for athlete in athletes:
                pid = athlete_id(athlete)

                if (
                    pid in eligible
                    and pid not in chosen
                    and statuses.get(pid) not in BLOCKED
                ):
                    chosen.add(pid)
                    break

        if len(chosen) == 5:
            return chosen

    return None


# Keep the previous status-only write available if the existing database role
# cannot add the optional injury-description column.
AVAILABILITY_SQL = """
INSERT INTO game_player_availability (
    game_id,
    player_id,
    team_id,
    injury_status,
    injury_description,
    is_starter,
    starter_source,
    checked_at
)
VALUES (
    %s, %s, %s, %s, %s,
    %s, %s, NOW()
)
ON CONFLICT (game_id, player_id)
DO UPDATE SET
    team_id = EXCLUDED.team_id,
    injury_status = COALESCE(
        EXCLUDED.injury_status,
        game_player_availability.injury_status
    ),
    injury_description = CASE
        WHEN EXCLUDED.injury_status = 'Not listed' THEN NULL
        WHEN EXCLUDED.injury_description IS NOT NULL THEN EXCLUDED.injury_description
        WHEN game_player_availability.team_id = EXCLUDED.team_id
         AND (EXCLUDED.injury_status IS NULL OR
              EXCLUDED.injury_status = game_player_availability.injury_status)
        THEN game_player_availability.injury_description
        ELSE NULL
    END,
    is_starter = CASE
        WHEN game_player_availability.team_id = EXCLUDED.team_id
         AND game_player_availability.starter_source = 'confirmed'
         AND EXCLUDED.starter_source IS DISTINCT FROM 'confirmed'
        THEN game_player_availability.is_starter
        ELSE EXCLUDED.is_starter
    END,
    starter_source = CASE
        WHEN game_player_availability.team_id = EXCLUDED.team_id
         AND game_player_availability.starter_source = 'confirmed'
         AND EXCLUDED.starter_source IS DISTINCT FROM 'confirmed'
        THEN 'confirmed'
        ELSE EXCLUDED.starter_source
    END,
    checked_at = NOW()
"""
STATUS_ONLY_SQL = """
INSERT INTO game_player_availability (
    game_id,
    player_id,
    team_id,
    injury_status,
    is_starter,
    starter_source,
    checked_at
)
VALUES (
    %s, %s, %s, %s,
    %s, %s, NOW()
)
ON CONFLICT (game_id, player_id)
DO UPDATE SET
    team_id = EXCLUDED.team_id,
    injury_status = COALESCE(
        EXCLUDED.injury_status,
        game_player_availability.injury_status
    ),
    is_starter = CASE
        WHEN game_player_availability.team_id = EXCLUDED.team_id
         AND game_player_availability.starter_source = 'confirmed'
         AND EXCLUDED.starter_source IS DISTINCT FROM 'confirmed'
        THEN game_player_availability.is_starter
        ELSE EXCLUDED.is_starter
    END,
    starter_source = CASE
        WHEN game_player_availability.team_id = EXCLUDED.team_id
         AND game_player_availability.starter_source = 'confirmed'
         AND EXCLUDED.starter_source IS DISTINCT FROM 'confirmed'
        THEN 'confirmed'
        ELSE EXCLUDED.starter_source
    END,
    checked_at = NOW()
"""


def ensure_injury_description(connection):
    """Add the optional NBA details column once; never block status ingestion."""
    try:
        with connection.transaction(), connection.cursor() as cursor:
            cursor.execute(
                """SELECT EXISTS (
                     SELECT FROM pg_catalog.pg_attribute
                     WHERE attrelid = 'public.game_player_availability'::regclass
                       AND attname = 'injury_description'
                       AND NOT attisdropped
                )"""
            )
            if not cursor.fetchone()[0]:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                cursor.execute(
                    "ALTER TABLE public.game_player_availability "
                    "ADD COLUMN IF NOT EXISTS injury_description text"
                )
                print("NBA injury-description column is ready.", flush=True)
        return True
    except psycopg.Error as exc:
        print(
            "NBA injury descriptions could not be enabled; "
            f"continuing with injury statuses only ({type(exc).__name__}).",
            flush=True,
        )
        return False


def main():
    today = datetime.now(
        ZoneInfo("America/Chicago")
    ).date()

    directory = fetch("/teams")

    if directory is None:
        raise RuntimeError(
            "ESPN team directory unavailable; try again."
        )

    failed = []
    total = 0

    with psycopg.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=15,
        sslmode="require",
    ) as connection:
        have_description = ensure_injury_description(connection)
        availability_sql = AVAILABILITY_SQL if have_description else STATUS_ONLY_SQL
        with connection.cursor() as cursor:
            teams = get_teams(cursor)

            if "WAS" in teams:
                teams["WSH"] = teams["WAS"]

            espn = {}

            for sport in directory.get("sports") or []:
                for league in sport.get("leagues") or []:
                    for entry in league.get("teams") or []:
                        item = entry.get("team") or {}

                        code = str(
                            item.get("abbreviation") or ""
                        ).upper()

                        if code in teams and item.get("id"):
                            espn[teams[code]] = (
                                str(item["id"]),
                                code,
                            )

            cursor.execute(
                """
                SELECT
                    id,
                    home_team_id,
                    away_team_id
                FROM games
                WHERE game_date = %s
                ORDER BY id
                """,
                (today,),
            )

            games = cursor.fetchall()

            cursor.execute(
                """
                SELECT
                    game_id,
                    player_id,
                    team_id,
                    injury_status
                FROM game_player_availability
                WHERE game_id = ANY(%s::text[])
                """,
                ([str(gid) for gid, _, _ in games],),
            )

            previous_statuses = {
                (str(gid), pid, tid): status
                for gid, pid, tid, status in cursor.fetchall()
            }

            cursor.execute(
                """
                SELECT DISTINCT ON (player_id)
                    player_id,
                    injury_status
                FROM game_player_availability
                WHERE injury_status IS NOT NULL
                ORDER BY
                    player_id,
                    checked_at DESC,
                    game_id DESC
                """
            )

            latest_statuses = dict(
                cursor.fetchall()
            )

            cursor.execute(
                """
                SELECT id, current_team_id
                FROM players
                WHERE is_active = TRUE
                """
            )

            players = {}

            for pid, tid in cursor.fetchall():
                players.setdefault(tid, set()).add(pid)

            connection.commit()

            for gid, home_id, away_id in games:
                summary = fetch(
                    "/summary",
                    {"event": str(gid)},
                )

                if summary is None:
                    failed.append(str(gid))
                    continue

                for tid in (away_id, home_id):
                    if tid not in espn:
                        failed.append(
                            f"{gid}: unmapped team {tid}"
                        )
                        continue

                    espn_id, code = espn[tid]
                    eligible = players.get(tid, set())

                    if not eligible:
                        failed.append(
                            f"{gid}: {code} roster not collected yet"
                        )
                        continue

                    try:
                        previous = {
                            pid: (
                                previous_statuses.get(
                                    (str(gid), pid, tid)
                                )
                                or latest_statuses.get(pid)
                            )
                            for pid in eligible
                        }

                        announced = confirmed_starters(
                            summary,
                            code,
                            eligible,
                        ) or ()

                        statuses = resolve_statuses(
                            summary,
                            code,
                            eligible,
                            previous,
                            announced,
                        )

                        lineup_eligible = {
                            pid
                            for pid in eligible
                            if statuses.get(pid) not in BLOCKED
                        }

                        starters = confirmed_starters(
                            summary,
                            code,
                            lineup_eligible,
                        )

                        source = (
                            "confirmed"
                            if starters is not None
                            else None
                        )

                        if starters is None:
                            depth = fetch(
                                f"/teams/{espn_id}/depthcharts"
                            )

                            if depth is not None:
                                starters = projected_starters(
                                    depth,
                                    eligible,
                                    statuses,
                                )

                                if starters is not None:
                                    source = "projected"

                        reported = injury_records(summary, code)
                        for pid in eligible:
                            status = statuses.get(pid)
                            report = reported.get(pid)
                            description = report[1] if report and report[0] == status else None

                            cursor.execute(
                                availability_sql,
                                (
                                    str(gid),
                                    pid,
                                    tid,
                                    status,
                                    *((description,) if have_description else ()),
                                    (
                                        pid in starters
                                        if starters is not None
                                        else None
                                    ),
                                    source,
                                ),
                            )

                        connection.commit()
                        total += len(eligible)

                        print(
                            f"{gid} {code}: "
                            f"{len(eligible)} players checked; "
                            f"lineup {source or 'unavailable'}",
                            flush=True,
                        )

                    except Exception as error:
                        connection.rollback()

                        failed.append(
                            f"{gid}: {code}"
                        )

                        print(
                            f"{gid} {code}: update failed: {error}",
                            flush=True,
                        )

    print(
        f"Game-player records refreshed: {total}",
        flush=True,
    )

    if failed:
        raise RuntimeError(
            "Retry missing updates: " + ", ".join(failed)
        )


if __name__ == "__main__":
    main()
