"""Shared objective normalization and read-only duplicate lookup for H7."""
from __future__ import annotations

import difflib
import re
import unicodedata

DUPLICATE_THRESHOLD = 0.85
PLAN_OPEN_STATUSES = ("proposed", "awaiting_approval", "materialized")
TASK_TERMINAL_STATUSES = ("merged", "cancelled", "superseded")

_PREFIX = re.compile(r"^(?:(?:disp|fix)[-_ ]*[a-z0-9]+[-_ :：]*)+", re.IGNORECASE)
_ANNOTATION = re.compile(r"[（(【\[][^（）()【】\[\]]*[）)】\]]")


def normalize_objective(value) -> str:
    """Normalize only presentation differences, not the objective's wording."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = _PREFIX.sub("", text.strip())
    previous = None
    while previous != text:
        previous = text
        text = _ANNOTATION.sub("", text)
    return re.sub(r"\s+", "", text)


def objective_similarity(left, right) -> float:
    a, b = normalize_objective(left), normalize_objective(right)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def find_duplicate_plan(conn, plan: dict) -> dict | None:
    """Return the closest open plan. Existing rows are never changed."""
    objective = normalize_objective(plan.get("objective"))
    if not objective:
        return None
    placeholders = ",".join("?" for _ in PLAN_OPEN_STATUSES)
    terminal = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
    # Materialized plans stop being open once every stage task is terminal.
    rows = conn.execute(
        "SELECT p.plan_id, p.revision, p.objective, p.status FROM plans p"
        f" WHERE p.status IN ({placeholders}) AND (p.plan_id,p.revision) <> (?,?)"
        " AND NOT (p.status='materialized' AND EXISTS ("
        " SELECT 1 FROM tasks t WHERE t.plan_id=p.plan_id"
        " AND t.plan_revision=p.revision) AND NOT EXISTS ("
        " SELECT 1 FROM tasks t WHERE t.plan_id=p.plan_id"
        f" AND t.plan_revision=p.revision AND t.status NOT IN ({terminal})))"
        " ORDER BY p.created_at,p.plan_id,p.revision",
        (*PLAN_OPEN_STATUSES, plan.get("plan_id", ""),
         plan.get("revision", 1), *TASK_TERMINAL_STATUSES)).fetchall()
    return _best_match(objective, rows, "plan_id")


def find_duplicate_task(conn, title: str) -> dict | None:
    """Return the closest non-terminal task for --direct submissions."""
    objective = normalize_objective(title)
    if not objective:
        return None
    placeholders = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
    rows = conn.execute(
        f"SELECT task_id,title,status FROM tasks WHERE status NOT IN ({placeholders})"
        " ORDER BY created_at,task_id", TASK_TERMINAL_STATUSES).fetchall()
    return _best_match(objective, rows, "task_id")


def _best_match(objective: str, rows, id_field: str) -> dict | None:
    best = None
    for row in rows:
        candidate = row["objective"] if id_field == "plan_id" else row["title"]
        similarity = objective_similarity(objective, candidate)
        if similarity <= DUPLICATE_THRESHOLD:
            continue
        if best is None or similarity > best["similarity"]:
            best = {"id": row[id_field], "similarity": round(similarity, 4),
                    "objective": candidate, "status": row["status"]}
            if "revision" in row.keys():
                best["revision"] = row["revision"]
    return best
