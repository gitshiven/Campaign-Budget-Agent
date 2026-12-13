"""Read-only access to the kickoff dataset, with the as_of cutoff applied in one place.

Every query that returns time-stamped evidence goes through `visible()` so no
report published after the request's cutoff can leak into a decision.
"""
from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

DATASET = Path(__file__).resolve().parents[2] / "dataset"

_DBS = [
    "case_scopes", "ad_limits", "ads", "delivery_report", "outcome_reports",
    "secondary_reports", "ab_tests", "video_segment_metrics",
]


class Dataset:
    def __init__(self, root: Path = DATASET):
        self.root = Path(root)
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        for name in _DBS:
            self.con.execute(f"ATTACH DATABASE ? AS {name}", (str(self.root / f"{name}.sqlite"),))

    # ---------- generic ----------
    def q(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.con.execute(sql, args)]

    @staticmethod
    def _in(values) -> str:
        return ",".join("?" * len(values)) or "NULL"

    # ---------- requests & briefs ----------
    def requests(self, sample: bool = False) -> list[dict]:
        name = "sample_marketing_requests.csv" if sample else "marketing_requests.csv"
        with open(self.root / name, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def brief(self, campaign_id: str) -> str | None:
        """Briefs are markdown files named by brand; find the one that names this campaign_id."""
        for p in sorted((self.root / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            if campaign_id in text:
                return text
        return None

    # ---------- case evidence ----------
    def scopes(self, case_id: str) -> list[dict]:
        return self.q("SELECT * FROM case_scopes.case_scopes WHERE case_id=? ORDER BY scope_id", (case_id,))

    def deliveries(self, scope_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM delivery_report.delivery_report WHERE scope_id IN ({self._in(scope_ids)}) "
            f"AND delivery_date <= ? ORDER BY delivery_id", (*scope_ids, as_of))

    def outcomes(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM outcome_reports.outcome_reports WHERE delivery_id IN ({self._in(delivery_ids)}) "
            f"AND reported_on <= ? ORDER BY delivery_id, reported_on, report_id", (*delivery_ids, as_of))

    def secondary(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM secondary_reports.secondary_reports WHERE delivery_id IN ({self._in(delivery_ids)}) "
            f"AND reported_on <= ? ORDER BY delivery_id, reported_on, report_id", (*delivery_ids, as_of))

    def ad_limits(self, scope_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM ad_limits.ad_limits WHERE scope_id IN ({self._in(scope_ids)}) "
            f"AND reported_on <= ? AND (effective_on IS NULL OR effective_on <= ?) ORDER BY limit_id",
            (*scope_ids, as_of, as_of))

    def ab_tests(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM ab_tests.ab_tests WHERE delivery_id IN ({self._in(delivery_ids)}) "
            f"AND reported_on <= ? ORDER BY comparison_id, arm_id", (*delivery_ids, as_of))

    def segments(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        return self.q(
            f"SELECT * FROM video_segment_metrics.video_segment_metrics WHERE delivery_id IN ({self._in(delivery_ids)}) "
            f"AND reported_on <= ? ORDER BY delivery_id, segment_start_ms", (*delivery_ids, as_of))

    def ads(self, ad_ids: list[str]) -> list[dict]:
        return self.q(f"SELECT * FROM ads.ads WHERE ad_id IN ({self._in(ad_ids)}) ORDER BY ad_id", tuple(ad_ids))
