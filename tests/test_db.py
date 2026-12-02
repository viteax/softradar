from app.db import DB


def _tender(number: str, deadline: str | None) -> dict:
    return {"source": "eis", "number": number, "title": number, "price": 1000, "deadline": deadline}


def test_queue_nearest_deadline_first_and_skips_expired(tmp_path):
    db = DB(tmp_path / "t.db")
    db.upsert_tender(_tender("late", "2026-12-20T12:00:00"), True, [])
    db.upsert_tender(_tender("none", None), True, [])
    db.upsert_tender(_tender("soon", "2026-12-05T12:00:00"), True, [])
    db.upsert_tender(_tender("gone", "2026-12-01T12:00:00"), True, [])
    db.upsert_tender(_tender("filtered", "2026-12-04T12:00:00"), False, ["не ПО"])

    order = [r["number"] for r in db.to_analyze(10, "2026-12-02T14:00:00")]
    assert order == ["soon", "late", "none"]
    assert [r["number"] for r in db.to_analyze(1, "2026-12-02T14:00:00")] == ["soon"]
