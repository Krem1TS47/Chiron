"""Load-time data validation.

Checks are recorded as results rather than raised, so one run reports every
problem at once. ``error`` results reject the load; ``warning`` results are
recorded and logged but let it proceed. Per-game anomalies (a short play-by-play,
an odd box score) are warnings up to ``MAX_ANOMALOUS_GAME_FRACTION`` of games and
errors beyond it, because upstream has a few known bad games per season.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

import pandas as pd
from pandas.api import types as ptypes

ERROR = "error"
WARNING = "warning"

MAX_ANOMALOUS_GAME_FRACTION = 0.02
CONSTANT_MIN_ROWS = 500

NBA_TEAM_IDS = frozenset(range(1, 31))

BOX_STAT_COLUMNS = (
    "minutes",
    "points",
    "fg_made",
    "fg_attempted",
    "fg3_made",
    "fg3_attempted",
    "ft_made",
    "ft_attempted",
    "rebounds",
    "assists",
    "steals",
    "blocks",
    "turnovers",
)


@dataclass
class CheckResult:
    dataset: str
    check: str
    passed: bool
    severity: str
    detail: str = ""
    metrics: dict = field(default_factory=dict)


@dataclass
class ValidationReport:
    results: list[CheckResult] = field(default_factory=list)

    def add(
        self,
        dataset: str,
        check: str,
        passed: bool,
        severity: str = ERROR,
        detail: str = "",
        **metrics,
    ) -> CheckResult:
        result = CheckResult(dataset, check, passed, severity, detail, metrics)
        self.results.append(result)
        return result

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed and r.severity == ERROR]

    @property
    def warnings(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed and r.severity == WARNING]

    @property
    def ok(self) -> bool:
        return not self.failures


def _preview(values: Iterable, limit: int = 10) -> str:
    items = [str(v) for v in values]
    head = ", ".join(items[:limit])
    return head + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def _is_integral(series: pd.Series) -> bool:
    if ptypes.is_bool_dtype(series):
        return False
    if ptypes.is_integer_dtype(series):
        return True
    if ptypes.is_float_dtype(series):
        values = series.dropna()
        return bool(((values % 1) == 0).all())
    return False


_KIND_CHECKS = {
    "int": _is_integral,
    "num": lambda s: ptypes.is_numeric_dtype(s) and not ptypes.is_bool_dtype(s),
    "bool": ptypes.is_bool_dtype,
    "str": lambda s: ptypes.is_string_dtype(s) or ptypes.is_object_dtype(s),
    "date": lambda s: ptypes.is_object_dtype(s) or ptypes.is_datetime64_any_dtype(s),
}


def check_schema(
    report: ValidationReport, dataset: str, df: pd.DataFrame, required: dict[str, str]
) -> bool:
    """Every required column is present with the expected kind of values."""
    missing = sorted(set(required) - set(df.columns))
    wrong = sorted(
        f"{col} ({df[col].dtype}, expected {kind})"
        for col, kind in required.items()
        if col in df.columns and not _KIND_CHECKS[kind](df[col])
    )
    passed = not missing and not wrong
    detail = "; ".join(
        part
        for part in (
            f"missing: {_preview(missing)}" if missing else "",
            f"wrong type: {_preview(wrong)}" if wrong else "",
        )
        if part
    )
    report.add(dataset, "schema", passed, ERROR, detail, missing=missing, wrong_type=wrong)
    return passed


def check_not_empty(report: ValidationReport, dataset: str, df: pd.DataFrame) -> bool:
    passed = len(df) > 0
    report.add(dataset, "not_empty", passed, ERROR, "" if passed else "no rows", rows=len(df))
    return passed


def check_nulls(
    report: ValidationReport,
    dataset: str,
    df: pd.DataFrame,
    limits: dict[str, float],
    check: str = "nulls",
) -> None:
    """Each column's null fraction stays within its limit."""
    if df.empty:
        return
    fractions = {col: float(df[col].isna().mean()) for col in limits}
    over = {col: frac for col, frac in fractions.items() if frac > limits[col]}
    detail = _preview(f"{col} {frac:.2%} > {limits[col]:.2%}" for col, frac in over.items())
    report.add(dataset, check, not over, ERROR, detail, null_fractions=fractions)


def find_constant_columns(
    df: pd.DataFrame, columns: Iterable[str], min_rows: int = CONSTANT_MIN_ROWS
) -> list[str]:
    """Columns holding at most one distinct non-null value across enough rows to matter.

    Shared with the feature and projection checks: a column stuck at one value
    (an always-empty input, a hard-coded spread) carries no signal and usually
    means a bug upstream of it.
    """
    if len(df) < min_rows:
        return []
    return [col for col in columns if col in df.columns and df[col].nunique(dropna=True) <= 1]


def check_constant_columns(
    report: ValidationReport,
    dataset: str,
    df: pd.DataFrame,
    columns: Iterable[str],
    min_rows: int = CONSTANT_MIN_ROWS,
) -> None:
    constant = find_constant_columns(df, columns, min_rows)
    detail = f"constant: {_preview(constant)}" if constant else ""
    report.add(dataset, "constant_columns", not constant, ERROR, detail, constant=constant)


def check_range(
    report: ValidationReport,
    dataset: str,
    df: pd.DataFrame,
    column: str,
    low: float,
    high: float,
) -> None:
    values = df[column].dropna()
    bad = values[(values < low) | (values > high)]
    detail = f"{len(bad)} values outside [{low}, {high}]" if len(bad) else ""
    report.add(
        dataset,
        f"range_{column}",
        bad.empty,
        ERROR,
        detail,
        min=float(values.min()) if len(values) else None,
        max=float(values.max()) if len(values) else None,
        violations=int(len(bad)),
    )


def check_not_greater(
    report: ValidationReport, dataset: str, df: pd.DataFrame, part: str, whole: str
) -> None:
    rows = df[[part, whole]].dropna()
    bad = int((rows[part] > rows[whole]).sum())
    detail = f"{bad} rows with {part} > {whole}" if bad else ""
    report.add(dataset, f"{part}_le_{whole}", bad == 0, ERROR, detail, violations=bad)


def check_game_anomalies(
    report: ValidationReport,
    dataset: str,
    check: str,
    bad_games: Iterable,
    total_games: int,
    description: str,
    max_fraction: float = MAX_ANOMALOUS_GAME_FRACTION,
) -> None:
    """A few bad games is a warning; more than ``max_fraction`` of games is an error."""
    bad = sorted(set(bad_games))
    fraction = len(bad) / total_games if total_games else 0.0
    if not bad:
        report.add(dataset, check, True, ERROR, bad_games=0, total_games=total_games)
        return
    severity = WARNING if fraction <= max_fraction else ERROR
    report.add(
        dataset,
        check,
        False,
        severity,
        f"{len(bad)}/{total_games} games ({fraction:.1%}) {description}: {_preview(bad)}",
        bad_games=len(bad),
        total_games=total_games,
        game_ids=[str(g) for g in bad[:50]],
    )


def validate_player_box(df: pd.DataFrame) -> ValidationReport:
    report = ValidationReport()
    dataset = "player_box"
    if not check_not_empty(report, dataset, df):
        return report

    check_nulls(
        report,
        dataset,
        df,
        {"game_id": 0, "athlete_id": 0, "game_date": 0, "team_id": 0, "did_not_play": 0},
        check="nulls_keys",
    )
    active = df[~df["did_not_play"]]
    check_nulls(report, dataset, active, dict.fromkeys(BOX_STAT_COLUMNS, 0.01), "nulls_stats")
    check_constant_columns(report, dataset, active, BOX_STAT_COLUMNS)

    check_range(report, dataset, active, "minutes", 0, 70)
    check_range(report, dataset, active, "points", 0, 100)
    for part, whole in (
        ("fg_made", "fg_attempted"),
        ("fg3_made", "fg3_attempted"),
        ("ft_made", "ft_attempted"),
        ("fg3_made", "fg_made"),
    ):
        check_not_greater(report, dataset, active, part, whole)

    scored = active.dropna(subset=["points", "fg_made", "fg3_made", "ft_made"])
    if len(scored):
        expected = 2 * scored["fg_made"] + scored["fg3_made"] + scored["ft_made"]
        match = float((scored["points"] == expected).mean())
        report.add(
            dataset,
            "points_reconcile",
            match >= 0.995,
            ERROR,
            "" if match >= 0.995 else f"points == 2*FGM + 3PM + FTM for only {match:.2%} of rows",
            match_fraction=match,
        )

    teams = set(df["team_id"].unique()) | set(df["opponent_team_id"].unique())
    extra = sorted(teams - NBA_TEAM_IDS)
    report.add(
        dataset,
        "nba_teams_only",
        not extra,
        ERROR,
        f"non-NBA team ids: {_preview(extra)}" if extra else "",
        teams=len(teams),
    )

    total_games = df["game_id"].nunique()
    teams_per_game = df.groupby("game_id")["team_id"].nunique()
    check_game_anomalies(
        report,
        dataset,
        "two_teams_per_game",
        teams_per_game[teams_per_game != 2].index,
        total_games,
        "do not have exactly two teams",
    )
    active_per_team = active.groupby(["game_id", "team_id"]).size()
    short = active_per_team[active_per_team < 5].index.get_level_values("game_id")
    check_game_anomalies(
        report,
        dataset,
        "players_per_team",
        short,
        total_games,
        "have a team with fewer than 5 players who played",
    )
    return report


def validate_shots(df: pd.DataFrame, box_game_ids: set) -> ValidationReport:
    report = ValidationReport()
    dataset = "shots"
    if not check_not_empty(report, dataset, df):
        return report

    check_nulls(
        report,
        dataset,
        df,
        dict.fromkeys(("game_id", "play_id", "athlete_id", "team_id", "x_raw", "y_raw"), 0),
        check="nulls_keys",
    )
    duplicates = int(df.duplicated(["game_id", "play_id"]).sum())
    report.add(
        dataset,
        "unique_plays",
        duplicates == 0,
        ERROR,
        f"{duplicates} duplicate (game_id, play_id) rows" if duplicates else "",
    )
    check_constant_columns(report, dataset, df, ("x_raw", "y_raw", "made", "score_value", "period"))
    # Raw ESPN coordinates are feet across the court (0-50) and from the baseline;
    # small negative y values are shots from behind the baseline.
    check_range(report, dataset, df, "x_raw", 0, 50)
    check_range(report, dataset, df, "y_raw", -5, 94)

    total_games = df["game_id"].nunique()
    fga = df.groupby("game_id").size()
    check_game_anomalies(
        report,
        dataset,
        "fga_per_game",
        fga[(fga < 120) | (fga > 230)].index,
        total_games,
        "have fewer than 120 or more than 230 field-goal attempts",
    )
    orphans = set(df["game_id"].unique()) - box_game_ids
    check_game_anomalies(
        report,
        dataset,
        "games_in_box",
        orphans,
        total_games,
        "have shots but no box score",
    )
    return report


def validate_schedule(df: pd.DataFrame) -> ValidationReport:
    report = ValidationReport()
    dataset = "schedule"
    if not check_not_empty(report, dataset, df):
        return report

    check_nulls(
        report,
        dataset,
        df,
        dict.fromkeys(("game_id", "game_date", "home_team_id", "away_team_id", "completed"), 0),
        check="nulls_keys",
    )
    duplicates = int(df["game_id"].duplicated().sum())
    report.add(
        dataset,
        "unique_games",
        duplicates == 0,
        ERROR,
        f"{duplicates} duplicate game ids" if duplicates else "",
    )
    completed = df[df["completed"]]
    unscored = completed[completed["home_score"].isna() | completed["away_score"].isna()]
    check_game_anomalies(
        report,
        dataset,
        "completed_have_scores",
        unscored["game_id"],
        max(len(completed), 1),
        "are completed but have no final score",
    )
    return report
