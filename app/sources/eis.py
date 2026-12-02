"""ЕИС (zakupki.gov.ru): все закупки 44-ФЗ и 223-ФЗ со всех площадок. Открытые страницы, без входа.

Карточка – common-info.html, файлы – на отдельной странице documents.html (ссылка на нее есть в карточке).
Время в ЕИС – местное время заказчика с пометкой «(МСК+N)», переводим в МСК.
"""

import re
from datetime import timedelta
from urllib.parse import urljoin

import httpx2
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from ..models import Doc, Tender
from . import clean, get, money, ru_datetime

BASE = "https://zakupki.gov.ru"
NAME = "eis"
PER_PAGE = 50
DOC_LINK = re.compile(r"/filestore/.*download")
MSP_ONLY = re.compile(r"только\s+субъект\w*\s+мал\w+|только\s+.{0,20}смп|ч\.\s*3\s+ст\.\s*30")


def _field(text: str, label: str) -> str:
    """Значение строкой ниже подписи: «Окончание подачи заявок\\n11.12.2026»."""
    # «(МСК+2)» у 44-ФЗ – отдельной строкой под временем
    m = re.search(re.escape(label) + r"[^\n]*\n\s*([^\n]+(?:\n\s*\(МСК[^\n]*)?)", text)
    return clean(m.group(1)) if m else ""


def msk(s: str):
    """«11.12.2026 12:30 (МСК+2)» → datetime МСК (10:30); без пометки – как есть."""
    d = ru_datetime(s)
    m = re.search(r"МСК\s*([+-−]\s*\d+)", s or "")
    if d and m:
        d -= timedelta(hours=int(m.group(1).replace("−", "-").replace(" ", "")))
    return d


def parse_search(html: str) -> list[Tender]:
    tree = HTMLParser(html)
    out = []
    for card in tree.css("div.search-registry-entry-block"):
        link = card.css_first(".registry-entry__header-mid__number a")
        if not link:
            continue
        number = re.sub(r"\D", "", link.text())
        head_el = card.css_first(".registry-entry__header-top__title")
        head = clean(head_el.text()) if head_el else ""
        law = m.group(0) if (m := re.match(r"\d+-ФЗ", head)) else ""
        kind = clean(head[len(law) :])
        text = card.text(separator="\n")
        values = {
            clean(b.css_first(".registry-entry__body-title").text()): b
            for b in card.css(".registry-entry__body-block")
            if b.css_first(".registry-entry__body-title")
        }
        obj = values.get("Объект закупки")
        cust = values.get("Заказчик")
        status_el = card.css_first(".registry-entry__header-mid__title")
        price_el = card.css_first(".price-block__value")
        out.append(
            Tender(
                source=NAME,
                number=number,
                url=urljoin(BASE, link.attributes.get("href") or ""),
                title=clean(obj.css_first(".registry-entry__body-value").text()) if obj else "",
                customer=clean(cust.css_first("a").text()) if cust and cust.css_first("a") else "",
                price=money(price_el.text()) if price_el else None,
                procedure_type=kind,
                status=clean(status_el.text()) if status_el else "",
                deadline=ru_datetime(_field(text, "Окончание подачи заявок")),
                published=ru_datetime(_field(text, "Размещено")),
                law=law,
                msp_only=True if MSP_ONLY.search(kind.lower()) else None,
            )
        )
    return out


async def search(http: httpx2.AsyncClient, query: str, pages: int, max_price: float) -> list[Tender]:
    found: list[Tender] = []
    for page in range(1, pages + 1):
        params = {
            "searchString": query,
            "morphology": "on",
            "fz44": "on",
            "fz223": "on",
            "af": "on",  # этап «подача заявок»
            "currencyIdGeneral": "-1",
            "priceToGeneral": str(int(max_price)),
            "recordsPerPage": f"_{PER_PAGE}",
            "pageNumber": str(page),
            "sortBy": "UPDATE_DATE",
            "sortDirection": "false",
        }
        r = await get(http, f"{BASE}/epz/order/extendedsearch/results.html", params=params)
        items = parse_search(r.text)
        found += items
        if len(items) < PER_PAGE:
            break
    return found


def _page_text(html: str) -> str:
    tree = HTMLParser(html)
    for bad in tree.css("script, style, header, footer, nav, noscript"):
        bad.decompose()
    text = tree.body.text(separator="\n") if tree.body else ""
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def parse_detail(html: str, t: Tender) -> tuple[Tender, str | None]:
    """Карточка: текст для агента, уточненные срок/регион/МСП. Возвращает и адрес страницы документов."""
    text = _page_text(html)
    start = text.find("Назад к результатам поиска")
    t.page_text = text[max(0, start) :][:12000]
    # ручное добавление по ссылке: заголовок карточки есть и без поисковой выдачи
    t.title = t.title or _field(text, "Объект закупки") or _field(text, "Наименование закупки")
    t.customer = t.customer or _field(text, "Заказчик")
    t.price = t.price or money(_field(text, "Начальная цена"))
    if not t.law:
        m = re.search(r"\b(44|223)-ФЗ", text)
        t.law = m.group(0) if m else ""
    t.procedure_type = (
        t.procedure_type
        or _field(text, "Способ определения поставщика")
        or _field(text, "Способ осуществления закупки")
    )
    t.status = t.status or _field(text, "Этап закупки")
    t.region = t.region or _field(text, "\nРегион")
    dl = _field(text, "Дата и время окончания срока подачи заявок")
    if msk(dl):
        t.deadline = msk(dl)
    etp = _field(
        text, "Наименование электронной площадки в информационно-телекоммуникационной сети «Интернет»"
    )
    if etp and etp not in t.tags:
        t.tags.append(etp)
    if MSP_ONLY.search(text.lower()):
        t.msp_only = True
    elif t.msp_only is None:
        t.msp_only = False
    tree = HTMLParser(html)
    docs_url = next(
        (
            urljoin(BASE, a.attributes.get("href") or "")
            for a in tree.css("a")
            if "documents.html" in (a.attributes.get("href") or "")
        ),
        None,
    )
    return t, docs_url


def parse_docs(html: str) -> list[Doc]:
    seen: set[str] = set()
    out = []
    for a in HTMLParser(html).css("a"):
        href = a.attributes.get("href") or ""
        if not DOC_LINK.search(href):
            continue
        url = urljoin(BASE, href)
        if url in seen:
            continue
        seen.add(url)
        name = clean(a.attributes.get("title") or "") or clean(a.text()) or href.rsplit("=", 1)[-1]
        out.append(Doc(name=name, url=url))
    # после изменений извещения в списке и старые файлы, и «… (ред. от 02.12.2026)» – оставляем последнюю
    # редакцию каждого файла: агенту не нужно читать дубли
    latest: dict[str, Doc] = {}
    for d in out:
        base = re.sub(r"\s*\(ред\. от [^)]*\)", "", d.name)
        if base not in latest or "(ред. от" in d.name or "(ред. от" not in latest[base].name:
            latest[base] = d
    return list(latest.values())


async def detail(http: httpx2.AsyncClient, t: Tender) -> Tender:
    r = await get(http, t.url)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    t.url = str(r.url)  # 223-ФЗ: старый адрес из выдачи переадресует на новую карточку
    t, docs_url = parse_detail(r.text, t)
    if docs_url:
        r = await get(http, docs_url)
        if r.status_code == 200:
            t.docs = parse_docs(r.text)
    return t
