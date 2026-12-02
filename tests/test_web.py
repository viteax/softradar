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


def test_whole_site_link():
    """Ссылка на площадку целиком – понятное объяснение и запуск прогона, а не ошибка."""
    from unittest.mock import AsyncMock, patch

    from app.web import pipeline

    with patch.object(pipeline, "run", AsyncMock(return_value={})) as run:
        r = client.post("/add", data={"url": "https://www.roseltorg.ru/"})
    assert r.status_code == 200 and "площадку целиком" in r.text and run.called


def test_settings_rescore():
    """Скидка вендора меняется в интерфейсе – маржа и балл пересчитываются без LLM."""
    from app.models import Tender
    from app.web import db, settings

    t = Tender(source="roseltorg", number="T1", url="u", title="Kaspersky Endpoint", price=100000)
    db.upsert_tender(t.to_dict(), True, [])
    line = {
        "request_name": "KES",
        "qty": 10,
        "sku": "S",
        "name": "KES",
        "unit_price": 5000.0,
        "vat_rate": 0.0,
        "url": "https://store.softline.ru/x",
        "matched": True,
        "note": "",
        "total": 50000.0,
    }
    db.save_analysis(
        "roseltorg:T1",
        {"vendor": "Kaspersky", "prepayment": True},
        [],
        {"lines": [line], "why": []},
        0,
        "fit",
        0,
    )
    assert client.get("/settings").status_code == 200
    form = {"d_" + k: "25" for k in settings.discounts} | {"min_margin": "8", "d_kaspersky": "40"}
    r = client.post("/settings", data=form, follow_redirects=False)
    assert r.status_code == 303
    eco = db.tender("roseltorg:T1")["kp"]["economics"]
    assert eco["discount_assumed"] == 0.4 and eco["margin"] == 20000.0
    assert "пересчитано" in client.get(r.headers["location"]).text
    assert client.post("/settings", data=form | {"min_margin": "abc"}).status_code == 400


def test_status_and_filters():
    """Статус работы с закупкой и журнал; фильтр по вендору и статусу; сортировка «5 из 5»."""
    from app.models import Tender
    from app.web import db

    t = Tender(source="roseltorg", number="S1", url="u", title="Dr.Web Desktop Security Suite", price=50000)
    db.upsert_tender(t.to_dict(), True, [])
    r = client.post(
        "/t/roseltorg:S1/status", data={"status": "work", "note": "взял Иван"}, follow_redirects=False
    )
    assert r.status_code == 303
    row = db.tender("roseltorg:S1")
    assert row["status"] == "work" and row["status_log"][-1]["note"] == "взял Иван"
    assert "взял Иван" in client.get("/t/roseltorg:S1").text
    assert client.post("/t/roseltorg:S1/status", data={"status": "zzz"}).status_code == 400
    page = client.get("/?tab=queue&vendor=drweb&status=work&sort=-cond").text
    assert "Dr.Web Desktop" in page and "В работе" in page
    assert "Dr.Web Desktop" not in client.get("/?tab=queue&vendor=kaspersky").text
    assert "Dr.Web Desktop" not in client.get("/?tab=queue&status=new").text
    assert [x["status"] for x in client.get("/api/tenders?status=work").json()] == ["work"]


def test_sort_rows():
    """Сортировка по заголовкам: направление по знаку, пустые значения всегда внизу."""
    from app.web import sort_rows

    rows = [
        {"key": "a", "data": {"price": 300, "deadline": "2026-12-05T10:00"}},
        {"key": "b", "data": {"price": None}},
        {"key": "c", "data": {"price": 100, "deadline": "2026-12-03T10:00"}},
    ]
    keys = lambda rs: [r["key"] for r in rs]  # noqa: E731
    assert keys(sort_rows(rows, "-nmc")) == ["a", "c", "b"]
    assert keys(sort_rows(rows, "nmc")) == ["c", "a", "b"]
    assert keys(sort_rows(rows, "deadline")) == ["c", "a", "b"]
    assert keys(sort_rows(rows, "zzz")) == ["a", "b", "c"]
    page = client.get("/?tab=queue&sort=nmc").text
    assert "sort=-nmc" in page and "▲" in page


def test_trace_for_manager():
    """Шаги агента – по-человечески, включая старые обрезанные записи; новые хранятся валидным JSON."""
    import json

    from app.trace import compact, describe

    long = json.dumps({"name": "ТЗ", "part": 2, "parts": 4, "text": "x" * 5000}, ensure_ascii=False)
    assert json.loads(compact(long))["text"].endswith("…")
    d = describe({"type": "tool", "name": "read_document", "args": {"index": 3}, "result": long[:1200]})
    assert d["title"] == "Читает «ТЗ»" and "часть 2 из 4" in d["lines"][0]["text"]
    cut = (
        '{"total_variants": 24, "best_for_quantity": "KL1", "variants": [{"sku": "KL1", "config": "12 мес, 25-49", '
        '"price": 1969.2, "min_qty": 25}, {"sku": "KL2", "conf'
    )
    d = describe({"type": "tool", "name": "get_variants", "args": {"quantity": 25}, "result": cut})
    assert "под 25 шт. подходит KL1" in d["lines"][0]["text"] and "1 969,20 ₽" in d["lines"][1]["text"]
    d = describe(
        {"type": "tool", "name": "read_document", "args": {}, "result": '{"error": "нет документа 1"}'}
    )
    assert d["icon"] == "⚠"
    d = describe(
        {"type": "submit", "args": {"decision": "подавать КП", "items": [{"name": "KES", "qty": 25}]}}
    )
    assert d["lines"][0]["text"] == "Решение: подавать КП" and "KES × 25" in d["lines"][1]["text"]


def test_cut_by_word():
    from app.web import _cut

    assert _cut("короткий", 80) == "короткий"
    t = "ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ ЗДРАВООХРАНЕНИЯ ГОРОДА"
    assert _cut(t, 40) == "ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ…"
    assert _cut("x" * 100, 20) == "x" * 20 + "…"
