"""
Default green / critical triage rules for individual medical underwriting.

GREEN: clean MAF (no Section B YES) + normal BMI → agent may proceed / quote path.
CRITICAL (red): any PEC, abnormal BMI band, pregnancy, or child BMI outside normal.

These are the seed defaults for `triage_rules` and can be edited in the portal Control Center.
"""
from typing import Any, Dict, List, Optional, Tuple

# Adult BMI bands (for reference / portal hints):
#   <18 medical report | 18–30 standard | 30.1–32 10% | 32.1–34 20% | 34.1–35 30% | >35.1 medical report
# For automation: anything outside 18–30 is treated as CRITICAL (needs UW), matching "high/low BMI".

DEFAULT_MAF_TRIAGE_RULES: List[Dict[str, Any]] = [
    {
        "id": "maf-pec",
        "label": "Pre-existing condition (any Section B YES)",
        "enabled": True,
        "metric": "declaration_yes",
        "op": "gte",
        "value": 1,
    },
    {
        "id": "maf-adult-bmi-under",
        "label": "Adult BMI < 18 — underweight (medical report)",
        "enabled": True,
        "metric": "adult_bmi",
        "op": "lt",
        "value": 18,
    },
    {
        "id": "maf-adult-bmi-high",
        "label": "Adult BMI > 30 — high BMI (loading / underwriting)",
        "enabled": True,
        "metric": "adult_bmi",
        "op": "gt",
        "value": 30,
    },
    {
        "id": "maf-adult-bmi-severe",
        "label": "Adult BMI > 35.1 — medical report required",
        "enabled": True,
        "metric": "adult_bmi",
        "op": "gt",
        "value": 35.1,
    },
    {
        "id": "maf-pregnant",
        "label": "Declared current pregnancy",
        "enabled": True,
        "metric": "pregnant",
        "op": "is_true",
        "value": "",
    },
    {
        "id": "maf-child-underweight",
        "label": "Child BMI underweight (< 50th percentile)",
        "enabled": True,
        "metric": "child_bmi_status",
        "op": "eq",
        "value": "underweight",
    },
    {
        "id": "maf-child-overweight",
        "label": "Child BMI overweight (90th–97th percentile)",
        "enabled": True,
        "metric": "child_bmi_status",
        "op": "eq",
        "value": "overweight",
    },
    {
        "id": "maf-child-obese",
        "label": "Child BMI obese (> 97th percentile)",
        "enabled": True,
        "metric": "child_bmi_status",
        "op": "eq",
        "value": "obese",
    },
]


# Age (years) -> (p50, p90, p97) child BMI percentile table. Ages 2–17.
_BOY: Dict[float, Tuple[float, float, float]] = {
    2.0: (16.58, 18.27, 19.15),
    2.5: (16.23, 17.84, 18.68),
    3.0: (15.98, 17.55, 18.35),
    3.5: (15.81, 17.36, 18.15),
    4.0: (15.69, 17.23, 18.02),
    4.5: (15.58, 17.13, 17.92),
    5.0: (15.51, 17.08, 17.89),
    5.5: (15.46, 17.07, 17.89),
    6.0: (15.44, 17.09, 17.95),
    6.5: (15.47, 17.18, 18.08),
    7.0: (15.53, 17.31, 18.25),
    7.5: (15.62, 17.48, 18.47),
    8.0: (15.75, 17.69, 18.74),
    8.5: (15.89, 17.92, 19.03),
    9.0: (16.04, 18.16, 19.33),
    9.5: (16.20, 18.42, 19.65),
    10.0: (16.36, 18.67, 19.96),
    10.5: (16.53, 18.93, 20.28),
    11.0: (16.73, 19.22, 20.64),
    11.5: (16.94, 19.51, 20.99),
    12.0: (17.20, 19.87, 21.41),
    12.5: (17.48, 20.23, 21.82),
    13.0: (17.80, 20.63, 22.27),
    13.5: (18.14, 21.05, 22.74),
    14.0: (18.49, 21.47, 23.20),
    14.5: (18.85, 21.90, 23.67),
    15.0: (19.18, 22.29, 24.09),
    15.5: (19.51, 22.68, 24.50),
    16.0: (19.81, 23.03, 24.87),
    16.5: (20.09, 23.35, 25.20),
    17.0: (20.35, 23.64, 25.51),
}

_GIRL: Dict[float, Tuple[float, float, float]] = {
    2.0: (16.44, 18.20, 19.08),
    2.5: (16.12, 17.83, 18.69),
    3.0: (15.86, 17.54, 18.39),
    3.5: (15.64, 17.30, 18.14),
    4.0: (15.45, 17.09, 17.93),
    4.5: (15.31, 16.95, 17.78),
    5.0: (15.20, 16.85, 17.70),
    5.5: (15.14, 16.81, 17.68),
    6.0: (15.13, 16.83, 17.72),
    6.5: (15.16, 16.91, 17.83),
    7.0: (15.22, 17.03, 17.99),
    7.5: (15.32, 17.21, 18.21),
    8.0: (15.44, 17.41, 18.46),
    8.5: (15.59, 17.66, 18.77),
    9.0: (15.76, 17.93, 19.11),
    9.5: (15.96, 18.25, 19.51),
    10.0: (16.18, 18.59, 19.92),
    10.5: (16.44, 18.97, 20.39),
    11.0: (16.73, 19.39, 20.90),
    11.5: (17.04, 19.83, 21.43),
    12.0: (17.38, 20.30, 21.98),
    12.5: (17.74, 20.79, 22.55),
    13.0: (18.12, 21.29, 23.13),
    13.5: (18.49, 21.77, 23.68),
    14.0: (18.85, 22.22, 24.20),
    14.5: (19.19, 22.64, 24.68),
    15.0: (19.48, 23.00, 25.08),
    15.5: (19.74, 23.31, 25.43),
    16.0: (19.96, 23.57, 25.71),
    16.5: (20.13, 23.76, 25.92),
    17.0: (20.26, 23.91, 26.08),
}


def _nearest_age_key(age_years: float, table: Dict[float, Tuple[float, float, float]]) -> float:
    return min(table.keys(), key=lambda k: abs(k - age_years))


def child_bmi_status(bmi: Optional[float], age_years: Optional[float], gender: Optional[str]) -> Optional[str]:
    """
    Child BMI bands (age 2–17):
      underweight: below 50th | normal: 50th–90th | overweight: 90th–97th | obese: above 97th
    """
    if bmi is None or age_years is None:
        return None
    if age_years < 2 or age_years >= 18:
        return None
    g = (gender or "").strip().lower()
    table = _GIRL if g in ("female", "f", "girl", "woman") else _BOY
    p50, p90, p97 = table[_nearest_age_key(age_years, table)]
    if bmi < p50:
        return "underweight"
    if bmi <= p90:
        return "normal"
    if bmi <= p97:
        return "overweight"
    return "obese"


def adult_bmi_band(bmi: Optional[float]) -> Optional[str]:
    """Adult underwriting BMI band label (informational)."""
    if bmi is None:
        return None
    if bmi < 18:
        return "underweight_medical_report"
    if bmi <= 30:
        return "standard"
    if bmi <= 32:
        return "loading_10"
    if bmi <= 34:
        return "loading_20"
    if bmi <= 35:
        return "loading_30"
    return "overweight_medical_report"
