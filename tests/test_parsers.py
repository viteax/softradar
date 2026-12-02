import io
import zipfile
from pathlib import Path

from app.catalog import parse_search as catalog_search
from app.catalog import parse_variants, pick_variant
from app.docs import extract
from app.models import Tender
from app.sources import eis, fabrikant, money, roseltorg, ru_datetime

F = Path(__file__).parent / "fixtures"


def read(name: str) -> str:
    return (F / name).read_text(encoding="utf-8")


def test_roseltorg_search_and_detail():
    items = roseltorg.parse_search(read("roseltorg_search.html"))
    assert len(items) == 10
    atom = next(t for t in items if t.number == "ATOM27112600434")
    assert atom.procedure_type == "Мониторинг цен"
    assert atom.deadline and atom.deadline.day == 1
    d = roseltorg.parse_detail(read("roseltorg_detail.html"), atom)
    assert [x.name for x in d.docs][:2] == ["Запрос ЭТКП.docx", "Прил № 1 Техническое задание.docx"]
    assert "ATOM27112600434" in d.page_text


def test_fabrikant_search():
    items = fabrikant.parse_search(read("fabrikant_search.html"))
    assert len(items) == 10
    first = items[0]
    assert first.price == 2789901.27
    assert first.msp_only is True
    assert first.law == "44-ФЗ"


def test_eis_search():
    items = eis.parse_search(read("eis_search.html"))
    assert len(items) == 10
    first = items[0]
    assert first.number == "32616656584" and first.law == "223-ФЗ"
    assert first.price == 1578490.0
    assert "Kaspersky Endpoint Security" in first.title
    assert first.customer.startswith("АКЦИОНЕРНОЕ ОБЩЕСТВО")
    assert first.msp_only is True  # «участниками могут быть только субъекты МСП»
    quote = next(t for t in items if t.number == "0301200077626000094")
    assert quote.law == "44-ФЗ" and quote.procedure_type.startswith("Запрос котировок")
    assert quote.deadline and (quote.deadline.day, quote.deadline.month) == (9, 12)
    assert quote.url.startswith("https://zakupki.gov.ru/epz/order/notice/zk20/")


def test_eis_detail_and_docs():
    t44 = Tender(source="eis", number="0301200077626000094", url="u", title="")
    t44, docs_url = eis.parse_detail(read("eis_detail_44.html"), t44)
    assert docs_url and docs_url.endswith("documents.html?regNumber=0301200077626000094")
    assert t44.title.startswith("Неисключительные права") and t44.price == 193027.1
    assert t44.deadline and (t44.deadline.hour, t44.deadline.minute) == (8, 0)  # 10:00 МСК+2
    assert t44.region == "Башкортостан Респ"
    assert t44.msp_only is True  # преимущество по ч. 3 ст. 30 44-ФЗ – только СМП
    assert "РОСЭЛТОРГ (АО«ЕЭТП»)" in t44.tags
    docs = eis.parse_docs(read("eis_docs_44.html"))
    assert len(docs) == 4 and docs[0].name == "Расчет НМЦ-Касп.xlsx.zip"
    t223 = Tender(source="eis", number="32616656584", url="u", title="")
    t223, docs_url = eis.parse_detail(read("eis_detail_223.html"), t223)
    assert "noticeGuid=" in (docs_url or "")
    assert t223.deadline and (t223.deadline.day, t223.deadline.hour) == (11, 10)
    assert [d.name for d in eis.parse_docs(read("eis_docs_223.html"))] == [
        "Извещение АЭФ № 83-2026.doc",
        "Аукционная документация №83-2026.docx",
    ]
    edited = """<a href="/223/filestore/public/1.0/download/fz223/file.html?uid=A">Извещение.doc</a>
    <a href="/223/filestore/public/1.0/download/fz223/file.html?uid=B">Н(М)ЦК.pdf</a>
    <a href="/223/filestore/public/1.0/download/fz223/file.html?uid=C">Извещение (ред. от 02.12.2026).doc</a>
    <a href="/223/filestore/public/1.0/download/fz223/file.html?uid=D">Н(М)ЦК.pdf</a>"""
    assert [d.url[-1] for d in eis.parse_docs(edited)] == ["C", "D"]


def test_catalog():
    fams = catalog_search(read("softline_search.html"))
    assert fams[0]["url"].startswith("https://store.softline.ru/kaspersky/")
    vs = parse_variants(read("softline_product.html"), "u")
    assert len(vs) == 8
    v = pick_variant(vs, 120, "продление")
    assert v and v.min_qty <= 120 <= v.max_qty


def test_docx_text():
    text = extract((F / "tz.docx").read_bytes(), "tz.docx")
    assert "Kaspersky EDR" in text


def test_helpers():
    assert money("10 080 000,00 ₽") == 10080000.0
    assert money("0,00") is None
    assert ru_datetime("01.12.26 23:59").year == 2026


def test_softline_models_format():
    html = read("softline_product_models.html")
    vs = parse_variants(html, "https://store.softline.ru/kaspersky/kaspersky-edr-dlya-biznesa-optimalnyy/")
    assert len(vs) > 10
    v = pick_variant(vs, 110, "1 год")
    assert v and v.min_qty <= 110 <= v.max_qty


def test_extract_conditions():
    from app.docs import extract_conditions

    t = "срок действия коммерческого предложения должен быть не менее 60 календарных дней; проект договора"
    assert extract_conditions(t) == {"kp_validity_days": 60, "contract_format": "шаблон заказчика"}
    assert extract_conditions("Срок действия ТКП: не менее 3 (трех) месяцев")["kp_validity_days"] == 90


def test_extract_payment():
    from app.docs import extract_conditions

    t = "Оплата производится в течение 10 (десяти) рабочих дней с момента получения лицензии."
    c = extract_conditions(t)
    assert c["payment_days"] == 10 and c["prepayment"] is False and "10" in c["payment_terms"]


def test_roseltorg_doc_links_all_sections():
    """Росэлторг.Бизнес/корпоративная – api/v1/documents, 44-ФЗ – файлы в ЕИС; архив – только без отдельных файлов."""
    html = """<html><body><div>B2711261409575</div>
    <a class="documents__link file-docx" href="https://business.roseltorg.ru/api/v1/documents/6e30"
       title="Техническое задание.docx">Техническое задание.docx</a>
    <a class="documents__link" href="https://business.roseltorg.ru/api/v1/documents/archive?procedure=fc"
       title="[B2711261409575] Документы по процедуре">архив</a>
    <a class="lot-docs__file" href="https://zakupki.gov.ru/44fz/filestore/public/1.0/download/priz/file.html?uid=01A2"
       title="Описание объекта закупки"><span>Описание объекта закупки</span></a>
    <a href="/sites/default/files/css/x.css">css</a>
    </body></html>"""
    t = roseltorg.parse_detail(html, Tender(source="roseltorg", number="B2711261409575", url="u", title=""))
    assert [d.name for d in t.docs] == ["Техническое задание.docx", "Описание объекта закупки"]
    only_archive = '<html><body><a href="/procedure/docs/download-archive?number=326">Скачать все документы</a></body></html>'
    t = roseltorg.parse_detail(only_archive, Tender(source="roseltorg", number="326", url="u", title=""))
    assert [d.url for d in t.docs] == ["https://www.roseltorg.ru/procedure/docs/download-archive?number=326"]


def test_zip_reads_documents_inside():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Документация/ТЗ.docx", (F / "tz.docx").read_bytes())
        z.writestr("readme.png", b"\x89PNG")
    text = extract(buf.getvalue(), "Документы.zip")
    assert "=== Документация/ТЗ.docx ===" in text
    assert "Kaspersky EDR" in text
