"""Per-stat models, and a time-ordered backtest against the baseline.

Each stat gets its own gradient-boosted model. A model is used for a stat only
if it beats the baseline on games after the backtest cutoff by at least
``MIN_IMPROVEMENT``; otherwise that stat keeps the baseline, which is simpler to
explain and harder to break.
"""

import logging
import time
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from chiron.categories import PERCENTAGES
from chiron.projections.features import FEATURES, STATS

logger = logging.getLogger(__name__)

# Bump when features, targets or model settings change.
MODEL_VERSION = 1

TEST_FRACTION = 0.25
MIN_IMPROVEMENT = 0.01
MIN_TRAIN_ROWS = 2000
MIN_TEST_ROWS = 500
BOOSTING_ROUNDS = 200


@dataclass
class StatModel:
    """A fitted model and the feature columns it was trained on."""

    estimator: HistGradientBoostingRegressor
    columns: list[str]

    @classmethod
    def fit(cls, rows: pd.DataFrame, stat: str) -> "StatModel":
        # A feature with no values in training (last season's averages, when the
        # training rows are all from the first loaded season) cannot be binned.
        columns = [c for c in FEATURES if rows[c].notna().any()]
        estimator = HistGradientBoostingRegressor(
            max_iter=BOOSTING_ROUNDS,
            learning_rate=0.05,
            max_leaf_nodes=15,
            min_samples_leaf=50,
            l2_regularization=1.0,
            early_stopping=False,
            random_state=0,
        )
        return cls(estimator.fit(rows[columns], rows[f"target_{stat}"]), columns)

    def predict(self, rows: pd.DataFrame) -> np.ndarray:
        return np.clip(self.estimator.predict(rows[self.columns]), 0, None)


def usable_rows(rows: pd.DataFrame) -> pd.DataFrame:
    """Rows with a full target and a baseline for every stat."""
    needed = [f"target_{s}" for s in STATS] + [f"{s}_base" for s in STATS]
    return rows.dropna(subset=needed)


def time_split(rows: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.Timestamp]:
    """Test on the latest TEST_FRACTION of games; train only on targets that end before them."""
    cutoff = rows["game_date"].quantile(1 - TEST_FRACTION)
    test = rows[rows["game_date"] >= cutoff]
    train = rows[rows["target_end_date"] < cutoff]
    return train, test, pd.Timestamp(cutoff)


def _mae(predicted, actual) -> float:
    return float(np.mean(np.abs(np.asarray(predicted) - np.asarray(actual))))


def _pct_mae(made: np.ndarray, attempted: np.ndarray, actual: pd.DataFrame, pair) -> float:
    """Attempt-weighted error of the implied percentage, over players who shot."""
    actual_made, actual_att = actual[f"target_{pair[0]}"], actual[f"target_{pair[1]}"]
    shot = (actual_att > 0) & (attempted > 0)
    if not shot.any():
        return float("nan")
    err = np.abs(made[shot] / attempted[shot] - actual_made[shot] / actual_att[shot])
    return float(np.average(err, weights=actual_att[shot]))


@dataclass
class Backtest:
    cutoff: pd.Timestamp | None
    train_rows: int
    test_rows: int
    stats: dict[str, dict] = field(default_factory=dict)
    percentages: dict[str, dict] = field(default_factory=dict)

    @property
    def methods(self) -> dict[str, str]:
        return {s: r["method"] for s, r in self.stats.items()}

    def to_dict(self) -> dict:
        return {
            "cutoff": self.cutoff.date().isoformat() if self.cutoff is not None else None,
            "train_rows": self.train_rows,
            "test_rows": self.test_rows,
            "stats": self.stats,
            "percentages": self.percentages,
        }


def run_backtest(rows: pd.DataFrame) -> Backtest:
    """Fit on the past, score on the future, and choose a method per stat.

    Counting stats are chosen on their own error; makes and attempts on the
    percentage they imply (see ``_choose_pair``).
    """
    rows = usable_rows(rows)
    train, test, cutoff = time_split(rows) if len(rows) else (rows, rows, None)
    result = Backtest(cutoff, len(train), len(test))
    enough = len(train) >= MIN_TRAIN_ROWS and len(test) >= MIN_TEST_ROWS
    if enough:
        logger.info(
            "Backtest: training on %d rows, testing on %d from %s",
            len(train),
            len(test),
            cutoff.date(),
        )
    else:
        logger.info(
            "Backtest skipped: %d train and %d test rows (need %d and %d); using the baseline",
            len(train),
            len(test),
            MIN_TRAIN_ROWS,
            MIN_TEST_ROWS,
        )

    predictions = {}
    for s in STATS:
        if not enough:
            result.stats[s] = {"method": "baseline", "reason": "not enough history to backtest"}
            continue
        start = time.monotonic()
        target = f"target_{s}"
        model = StatModel.fit(train, s)
        predictions[s] = {
            "baseline": test[f"{s}_base"].to_numpy(),
            "model": model.predict(test),
        }
        baseline_mae = _mae(predictions[s]["baseline"], test[target])
        model_mae = _mae(predictions[s]["model"], test[target])
        better = model_mae < baseline_mae * (1 - MIN_IMPROVEMENT)
        result.stats[s] = {
            "method": "model" if better else "baseline",
            "baseline_mae": round(baseline_mae, 4),
            "model_mae": round(model_mae, 4),
            "improvement": round(1 - model_mae / baseline_mae, 4) if baseline_mae else 0.0,
        }
        logger.info(
            "Backtest %s: baseline MAE %.4f, model MAE %.4f (%+.1f%%) -> %s in %.1fs",
            s,
            baseline_mae,
            model_mae,
            100 * result.stats[s]["improvement"],
            result.stats[s]["method"],
            time.monotonic() - start,
        )

    if enough:
        for category, pair in PERCENTAGES.items():
            _choose_pair(result, category, pair, predictions, test)
    return result


def _choose_pair(result: Backtest, category: str, pair, predictions: dict, test) -> None:
    """Makes and attempts share one method, chosen on the percentage they imply.

    Mixing a model's attempts with the baseline's makes can produce a worse
    percentage than either alone, so the pair is judged together.
    """
    made, attempted = pair
    errors = {
        method: _pct_mae(predictions[made][method], predictions[attempted][method], test, pair)
        for method in ("baseline", "model")
    }
    better = errors["model"] < errors["baseline"] * (1 - MIN_IMPROVEMENT)
    method = "model" if better else "baseline"
    for stat in pair:
        result.stats[stat]["method"] = method
    result.percentages[category] = {
        "method": method,
        "baseline_mae": round(errors["baseline"], 4),
        "model_mae": round(errors["model"], 4),
    }
    logger.info(
        "Backtest %s: baseline MAE %.4f, model MAE %.4f -> %s for %s",
        category,
        errors["baseline"],
        errors["model"],
        method,
        " and ".join(pair),
    )


def fit_models(rows: pd.DataFrame, methods: dict[str, str]) -> dict[str, StatModel]:
    """Refit the chosen models on every usable row, now including the backtest period."""
    rows = usable_rows(rows)
    models = {}
    for s, method in methods.items():
        if method != "model":
            continue
        start = time.monotonic()
        models[s] = StatModel.fit(rows, s)
        logger.info("Trained %s on %d rows in %.1fs", s, len(rows), time.monotonic() - start)
    return models


def project(features: pd.DataFrame, models: dict) -> pd.DataFrame:
    """Per-game projections for each row: model where chosen, baseline otherwise."""
    out = pd.DataFrame(index=features.index)
    for s in STATS:
        if s in models:
            out[s] = models[s].predict(features)
        else:
            out[s] = features[f"{s}_base"]
    # Makes cannot exceed attempts, and threes are a subset of field goals.
    out["fg_made"] = np.minimum(out["fg_made"], out["fg_attempted"])
    out["ft_made"] = np.minimum(out["ft_made"], out["ft_attempted"])
    out["fg3_made"] = np.minimum(out["fg3_made"], out["fg_made"])
    return out
