import os

os.environ["AUTORUN"] = "0"
os.environ.setdefault("DATA_DIR", "/tmp/softradar-test")

from starlette.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

client = TestClient(app)


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.text == "ok"


def test_pages():
    for path in ("/", "/about", "/api/tenders", "/api/status"):
        assert client.get(path).status_code == 200, path


def test_report_xlsx():
    r = client.get("/report.xlsx")
    assert r.status_code == 200
    assert r.content[:2] == b"PK"


def test_add_url_form():
    # форма ручного ввода парсится (нужен python-multipart), чужая ссылка – понятная ошибка
    r = client.post("/add", data={"url": "https://example.com/x"})
    assert r.status_code == 400


def test_expired_out_of_fit():
    """Закупка с истекшим приемом КП – во вкладке «Срок истек», а не в «Подходят»."""
    from datetime import timedelta

    from app.filters import expired, now_msk
    from app.web import bucket

    past = (now_msk() - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    future = (now_msk() + timedelta(days=2)).replace(tzinfo=None).isoformat()
    assert expired({"deadline": past}) and not expired({"deadline": future}) and not expired({})
    assert bucket({"verdict": "fit", "data": {"deadline": past}}) == "expired"
    assert bucket({"verdict": "fit", "data": {"deadline": future}}) == "fit"
    assert bucket({"verdict": "reject", "data": {"deadline": past}}) == "reject"


def test_mail_button_feedback():
    """Кнопка «Отправить отчет»: результат виден плашкой, а не только в журнале."""
    r = client.post("/report/send", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?mail=err"
    page = client.get("/?mail=err").text
    assert "Отчет не отправлен" in page and "почта не настроена" in page
    assert "Отчет отправлен на почту" in client.get("/?mail=ok").text


def test_run_history():
    """История прогонов: что нашли, разобрали и что истекло за каждый прогон."""
    import json
    from datetime import timedelta

    from app.filters import now_msk
    from app.web import history

    t0 = 1_000_000.0
    runs = [
        {"started": t0 + 3600, "stats": json.dumps({"found": 300, "passed": 53}), "error": None},
        {"started": t0, "stats": None, "error": None},
    ]
    soon = (now_msk() + timedelta(days=1)).isoformat()
    rows = [
        {"key": "a", "first_seen": t0 + 10, "filter_ok": 1, "data": {"deadline": soon}},
        {
            "key": "b",
            "first_seen": t0 + 3700,
            "analyzed": t0 + 3800,
            "verdict": "fit",
            "score": 90,
            "data": {},
        },
        {"key": "c", "first_seen": t0 + 3700, "filter_ok": 0, "data": {}},
    ]
    h = history(rows, runs, t0 + 7200)
    assert [r["key"] for r in h[0]["new"]] == ["b", "c"] and h[0]["new_passed"] == 0
    assert [r["key"] for r in h[0]["analyzed"]] == ["b"]
    assert [r["key"] for r in h[1]["new"]] == ["a"] and not h[1]["analyzed"]
    assert client.get("/?tab=history").status_code == 200
