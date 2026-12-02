from datetime import timedelta

from app.config import Settings
from app.filters import check, now_msk
from app.kp import kp_docx
from app.models import KpLine, Tender
from app.pricing import economics, score


def tender(**kw) -> Tender:
    base = dict(
        source="roseltorg",
        number="X1",
        url="u",
        title="Лицензии Kaspersky Endpoint Security",
        procedure_type="Мониторинг цен",
        deadline=now_msk() + timedelta(days=5),
    )
    return Tender(**(base | kw))


def test_filters():
    s = Settings()
    assert check(tender(), s.max_price)[0]
    assert not check(tender(price=2_000_000), s.max_price)[0]
    assert not check(tender(procedure_type="Электронный аукцион"), s.max_price)[0]
    assert not check(tender(procedure_type="Запрос котировок МСП"), s.max_price)[0]
    assert not check(tender(title="Поставка мебели"), s.max_price)[0]


def test_economics_and_score():
    s = Settings()
    t = tender(price=300000)
    lines = [KpLine(request_name="KES", qty=100, sku="KL1", name="KES", unit_price=1800, matched=True)]
    a = {
        "decision": "подавать КП",
        "vendor": "Kaspersky",
        "has_tz": True,
        "kp_validity_days": 60,
    }
    eco = economics(t, a, lines, s)
    assert eco["total_catalog"] == 180000
    assert eco["margin_pct"] == 0.25
    pts, verdict, why = score(t, a, lines, eco, s)
    assert verdict == "fit" and pts > 70
    assert (
        score(t, a | {"decision": "не подавать", "decision_reason": "аукцион"}, lines, eco, s)[1] == "reject"
    )
    a2 = a | {"msp_only": True}
    assert score(t, a2, lines, eco, s)[1] == "reject"
    doc = kp_docx(t.to_dict(), a, {"lines": [vars(lines[0]) | {"total": 180000}], "economics": eco})
    assert doc[:2] == b"PK"


def test_conditions_five():
    from app.pricing import conditions

    d = {"deadline": "2099-01-01T10:00:00"}
    a = {"has_tz": False, "prepayment": True, "contract_format": "без договора"}
    lines = [{"matched": True, "note": ""}]
    assert all(ok for _, ok in conditions(d, a, lines, "fit"))
    a2 = a | {"prepayment": False, "payment_days": 30}
    assert sum(ok for _, ok in conditions(d, a2, lines, "fit")) == 4


def test_payment_days_from_terms():
    """Агент часто пишет условия текстом, а число дней не заполняет – берем из текста."""
    from app.pricing import conditions, payment_days

    assert payment_days({"payment_days": 10}) == 10
    assert payment_days({"payment_terms": "Оплата в течение 7 календарных дней с момента подписания"}) == 7
    assert payment_days({"payment_terms": "С отсрочкой платежа на 1 раб. дн."}) == 1
    assert payment_days({"payment_terms": "в течение 10 (десяти) рабочих дней"}) == 10
    assert payment_days({"payment_terms": "Оплата по контракту, обеспечение контракта 30"}) is None
    assert payment_days({"payment_terms": "не указано"}) is None
    d = {"deadline": "2099-01-01T10:00:00"}
    a = {
        "has_tz": False,
        "payment_terms": "Оплата в течение 7 календарных дней",
        "contract_format": "без договора",
    }
    assert all(ok for _, ok in conditions(d, a, [{"matched": True, "note": ""}], "fit"))


def test_auto_match_rejects_other_product():
    """Код подбирает позицию сам, только если найденный продукт разделяет с ней бренд/название
    (ATOM26112600262: «Secret Net Studio для ОС Linux» находился как Astra Linux, модули Indeed – как РЕД ОС)."""
    import asyncio

    from app.pricing import _query_words, build_lines

    class Cat:
        def __init__(self, hit):
            self.hit, self.queries = hit, []

        async def search(self, q, limit=8):
            self.queries.append(q)
            return [self.hit]

        async def variants(self, url):
            from app.models import Variant

            return [Variant("S1", "x", "", 100.0, 1, 1000, "0", None, url)]

    astra = {
        "name": "Astra Linux Special Edition",
        "vendor": "Группа Астра",
        "url": "https://store.softline.ru/astra/a/",
    }
    redos = {
        "name": "Операционная система РЕД ОС",
        "vendor": "РЕД СОФТ",
        "url": "https://store.softline.ru/red/r/",
    }
    sns = {
        "name": "Код безопасности: Secret Net Studio 8",
        "vendor": "Код безопасности",
        "url": "https://store.softline.ru/k/s/",
    }
    kes = {
        "name": "Kaspersky Endpoint Security для бизнеса",
        "vendor": "Kaspersky",
        "url": "https://store.softline.ru/k/e/",
    }

    def run(name, hit):
        cat = Cat(hit)
        line = asyncio.run(build_lines({"items": [{"name": name, "qty": 60}]}, cat))[0]
        return line.matched, cat.queries

    sn = "Неисключительные права на программу для ЭВМ Secret Net Studio для ОС Linux"
    assert run(sn, astra)[0] is False
    ok, queries = run(sn, sns)
    assert ok and queries == ["Secret Net Studio Linux"]
    indeed = "Неисключительные права на дополнительные функциональные возможности Модуль Linux Logon для программы для ЭВМ Indeed Access Manager"
    assert run(indeed, redos)[0] is False
    assert run("Продление лицензий антивирусного ПО Касперский Endpoint Security", kes)[0] is True
    assert _query_words("Лицензия на право использования программы для ЭВМ") == []


def test_best_match_skips_wrong_first_hit():
    from app.pricing import best_match

    found = [
        {"name": "Программа КриптоПро CSP 5.0", "url": "c"},
        {"name": "Astra Linux Special Edition", "url": "a"},
    ]
    assert best_match("Программное обеспечение Astra Linux Special Edition", found)["url"] == "a"
    assert best_match("Лицензия СКЗИ «КриптоПро CSP»", found)["url"] == "c"
    assert best_match("Indeed Access Manager", found) is None


def test_add_by_url_takes_nmc_from_search(monkeypatch):
    """«Разобрать» по ссылке: НМЦ и заказчик – из поисковой выдачи (в карточке процедуры их нет)."""
    import asyncio
    from types import SimpleNamespace

    from app import pipeline as P

    card = Tender(
        source="roseltorg", number="0325200000226000287", url="https://x/1", title="Продление", price=449276.0
    )

    async def fake_search(http, query, pages, max_price):
        assert query == "0325200000226000287" and max_price > 10**9
        return [card]

    monkeypatch.setattr(P.roseltorg, "search", fake_search)
    stub = SimpleNamespace(http=None, db=SimpleNamespace(tender=lambda key: None))
    bare = Tender(source="roseltorg", number="0325200000226000287", url="u", title="")
    got = asyncio.run(P.Pipeline._card(stub, bare))
    assert got.price == 449276.0 and got.title == "Продление"


def test_mask_email():
    from app.pipeline import _mask

    assert _mask("manager@example.com") == "m***@example.com"
    assert _mask("") == "менеджера"


def test_mail_headers(monkeypatch):
    """Письмо с Date, Message-ID и именем отправителя – без них Gmail кладет отчет в спам."""
    from app import mailer
    from app.config import Settings

    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, *a):
            pass

        def send_message(self, msg):
            sent["msg"] = msg

    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    s = Settings()
    s.smtp_host, s.smtp_port, s.smtp_user, s.smtp_password, s.report_to = (
        "h",
        465,
        "bot@yandex.ru",
        "p",
        "m@x.ru",
    )
    mailer._send(s, "Тема", "текст", b"x", "r.xlsx")
    m = sent["msg"]
    assert m["Date"] and m["Message-ID"].endswith("@yandex.ru>")
    assert "bot@yandex.ru" in m["From"] and m["From"] != "bot@yandex.ru"


def test_negative_margin_flagged():
    """Каталог сильно дороже НМЦ – не «маржа −15975%», а пометка «проверить позиции» и штраф."""
    s = Settings()
    t = tender(price=3143)
    lines = [KpLine(request_name="KEDR", qty=110, sku="KL9", name="EDR", unit_price=6000, matched=True)]
    a = {"decision": "подавать КП", "vendor": "Kaspersky"}
    eco = economics(t, a, lines, s)
    assert eco["margin_pct"] < 0 and "проверить позиции" in eco["note"]
    pts, verdict, why = score(t, a, lines, eco, s)
    assert verdict == "partial" and any("маржа отрицательная" in w for w in why)


def test_software_filter_false_positives():
    from app.filters import is_software
    from app.models import Tender

    def soft(title: str) -> bool:
        return is_software(Tender(source="eis", number="1", url="", title=title))

    # не ПО: лекарства, железо, Консультант, офисные товары
    assert not soft(
        "Поставка лекарственного препарата Невирапин … в сочетании с антивирусными лекарственными препаратами"
    )
    assert not soft("Поставка программно-аппаратного комплекса межсетевого экрана")
    assert not soft(
        "Оказание услуг по адаптации и сопровождению экземпляров Систем КонсультантПлюс на основе лицензии"
    )
    assert not soft("Поставка медицинского оборудования: Стол операционный офтальмологический")
    assert not soft("Поставка бумаги для офисной техники")
    assert not soft("Подарочный сертификат-открытка Ozon")
    # ПО
    assert soft("Продление лицензий антивирусного программного обеспечения")
    assert soft("Поставка антивируса для рабочих станций")
    assert soft("Лицензия на операционную систему специального назначения")
    assert soft("Предоставление права использования офисного пакета МойОфис")
    assert soft("Оказание услуг по предоставлению ключей активации сервиса технической поддержки Континент")
