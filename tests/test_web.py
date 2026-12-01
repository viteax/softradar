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
