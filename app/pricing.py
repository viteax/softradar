"""Строки КП, экономика сделки и скоринг. Только код, без LLM: цифрам в КП можно доверять."""

import re
from datetime import date, timedelta

from .catalog import Catalog, pick_variant
from .config import Settings
from .filters import now_msk, vendor_of
from .models import KpLine, Tender

# канцелярит закупок – выкидываем из запроса в каталог: по нему каталог находит что попало
BOILER = re.compile(
    r"^(?:неисключ|прав|прост|прог|эвм|лиценз|использ|предост|переда|приобр|продл|дополн|функцион|возмож|модул"
    r"|обеспеч|срок|сертиф|подпис|пользов|поставк|оказан|услуг|сопров|техни|поддерж|обновл|средств|информац"
    r"|хранен|организ|доступ|месяц|год|шт|ед)"
)
# общие слова продуктов – в запросе нужны, но совпадение только по ним не доказывает, что продукт тот же
# («Secret Net Studio для ОС Linux» → Astra Linux)
GENERIC = re.compile(
    r"^(?:linux|windows|server|сервер|security|edition|special|standard|enterprise|profession|basic|desktop|suite"
    r"|endpoint|studio|manager|access|базов|стандарт|расшир|корпор|рабоч|станц|устройств|узл|верси|редакц|защит"
    r"|систем|операц|комплекс|антивир|бизнес|управлен|центр|пакет)"
)
ALIAS = {
    "касперск": "kaspersky",
    "доктор": "drweb",
    "астра": "astra",
    "криптопро": "crypt",
    "cryptopro": "crypt",
}


def _query_words(text: str) -> list[str]:
    """Слова названия без канцелярита – для запроса в каталог."""
    out = []
    for w in re.findall(r"[a-zа-яё0-9.]+", text, re.I):
        low = w.lower().strip(".")
        if len(low) < 3 or low.isdigit() or low in ("для", "или", "the", "and") or BOILER.match(low):
            continue
        out.append(w.strip("."))
    return out


def _key_words(text: str) -> set[str]:
    """Отличительные слова для сверки: без общих, кириллица брендов → латиница, первые 5 букв."""
    out = set()
    for w in _query_words(text):
        w = w.lower().replace(".", "")
        if GENERIC.match(w):
            continue
        out.add(next((v for k, v in ALIAS.items() if w.startswith(k)), w)[:5])
    return out


def _all_words(text: str) -> set[str]:
    return {w.lower().replace(".", "")[:5] for w in _query_words(text)}


def best_match(item_name: str, found: list[dict]) -> dict | None:
    """Поиск каталога ранжирует плохо (на «Astra Linux Special Edition» первым идет КриптоПро): из выдачи берем
    продукт с наибольшим числом общих слов, и только если среди них есть отличительное – бренд или название."""
    key, words = _key_words(item_name), _all_words(item_name)
    best, best_score = None, (0, 0)
    for f in found:
        hay = f"{f.get('name', '')} {f.get('vendor', '')}"
        sc = (len(_key_words(hay) & key), len(_all_words(hay) & words))
        if sc[0] and sc > best_score:
            best, best_score = f, sc
    return best


PAY_DAYS = re.compile(r"(\d{1,3})\s*\(?[^)\d]{0,25}\)?\s*(?:раб\w*\.?|календ\w*\.?|банков\w*\.?)?\s*дн", re.I)


def payment_days(a: dict) -> int | None:
    """Дни оплаты: из поля агента, а если он его не заполнил – из текста условий оплаты."""
    days = a.get("payment_days")
    if isinstance(days, int | float) and not isinstance(days, bool):
        return int(days)
    m = PAY_DAYS.search(str(a.get("payment_terms") or ""))
    return int(m.group(1)) if m else None


async def build_lines(analysis: dict, catalog: Catalog) -> list[KpLine]:
    lines: list[KpLine] = []
    for item in analysis.get("items") or []:
        name = str(item.get("name") or "").strip()
        try:
            qty = max(1, int(item.get("qty") or 1))
        except TypeError, ValueError:
            qty = 1
        hint = " ".join(str(item.get(k) or "") for k in ("license_type", "term_months"))
        if item.get("term_months"):
            hint += f" {item['term_months']} мес"
        line = KpLine(request_name=name, qty=qty)
        url = str(item.get("catalog_url") or "")
        note = ""
        if "store.softline.ru" not in url and name:
            # агент не нашел – код пробует поиск по названию позиции сам
            query = " ".join(_query_words(name)[:6])
            try:
                found = await catalog.search(query, limit=6) if query else []
            except Exception:  # noqa: BLE001 – каталог недоступен: строка останется «не найдено»
                found = []
            hit = best_match(name, found)
            if hit:
                url, note = hit["url"], "подобрано автоматически по названию – проверить"
        if "store.softline.ru" in url:
            try:
                variants = await catalog.variants(url)
            except Exception:  # noqa: BLE001
                variants, note = [], "каталог не ответил – проверить"
            v = pick_variant(variants, qty, hint)
            if v:
                line.sku, line.name, line.unit_price = v.sku, v.name, v.price
                line.vat_rate, line.url, line.matched = v.vat_rate, v.family_url, True
                in_range = (v.min_qty or 1) <= qty <= (v.max_qty or 10**9)
                if not in_range:
                    note = (
                        note + "; " if note else ""
                    ) + f"артикул на {v.min_qty}–{v.max_qty} шт., нужно {qty}"
        if not line.matched:
            note = (
                "в каталоге без цены – уточнить у вендора" if url and not note.startswith("каталог") else note
            )
            note = note or "нет в каталоге store.softline.ru"
        line.note = note
        lines.append(line)
    return lines


def economics(t: Tender, analysis: dict, lines: list[KpLine], s: Settings) -> dict:
    total = round(sum(x.total for x in lines), 2)
    vat = round(sum(x.vat_amount for x in lines), 2)
    nmc = analysis.get("nmc_rub") or t.price
    try:
        nmc = float(nmc) if nmc else None
    except TypeError, ValueError:
        nmc = None
    vendor = vendor_of(f"{analysis.get('vendor', '')} {t.title} {' '.join(x.name for x in lines)}") or "other"
    disc = s.discounts.get(vendor, s.discounts.get("other", 0.15))
    cost = round(total * (1 - disc), 2)  # оценка закупочной цены: розница каталога минус скидка партнера
    offer = total
    note = ""
    if nmc and total > nmc:
        offer, note = nmc, "цена каталога выше НМЦ – КП по НМЦ, скидка за счет маржи"
    margin = round(offer - cost, 2) if total else 0.0
    margin_pct = round(margin / offer, 4) if offer else 0.0
    if margin < 0 and nmc:
        # себестоимость выше НМЦ – это не убыточная сделка, а почти всегда ошибка разбора
        note = (
            f"цена каталога в {total / nmc:.1f} раза выше НМЦ – вероятно, НМЦ указана за единицу, "
            "неверное количество или артикул; проверить позиции"
        )
    validity = max(int(analysis.get("kp_validity_days") or 0), 30)
    return {
        "total_catalog": total,
        "vat": vat,
        "nmc": nmc,
        "offer_total": round(offer, 2),
        "discount_assumed": disc,
        "vendor_key": vendor,
        "cost_est": cost,
        "margin": margin,
        "margin_pct": margin_pct,
        "note": note,
        "valid_until": (date.today() + timedelta(days=validity)).isoformat(),
        "validity_days": validity,
    }


def _missing_data(reason: str | None) -> bool:
    """Отказ из-за нехватки данных – это «проверить», а не «не подавать»: менеджер решит сам."""
    r = (reason or "").lower()
    return any(k in r for k in ("не указан", "нет данных", "отсутству", "нет документ", "не удалось"))


def score(t: Tender, a: dict, lines: list[KpLine], eco: dict, s: Settings) -> tuple[float, str, list[str]]:
    """0–100, вердикт fit | partial | reject и объяснение – каждое слагаемое видно менеджеру."""
    why: list[str] = []
    gates = {
        # ПО и «без конкурса» уже проверил код (filters); агент может отклонить только с причиной
        "решение агента": a.get("decision") != "не подавать" or _missing_data(a.get("decision_reason")),
        "не только для МСП": not a.get("msp_only") and not t.msp_only,
        f"сумма до {s.max_price:,.0f} ₽".replace(",", " "): not (eco["nmc"] and eco["nmc"] > s.max_price)
        and eco["offer_total"] <= s.max_price,
    }
    failed = [k for k, ok in gates.items() if not ok]
    if "решение агента" in failed:
        failed[failed.index("решение агента")] = f"агент: {a.get('decision_reason') or 'не подавать'}"
    pts = 40.0
    if failed:
        why += [f"✗ {k}" for k in failed]
        return 0.0, "reject", why
    why.append("✓ критерии отбора: ПО, без конкурса, не МСП, до лимита (+40)")
    matched = sum(1 for x in lines if x.matched)
    if lines and matched == len(lines):
        pts += 20
        why.append("✓ все позиции найдены в каталоге (+20)")
    elif matched:
        pts += 8
        why.append(f"~ найдено {matched} из {len(lines)} позиций (+8)")
    else:
        why.append("✗ позиции не найдены в каталоге")
    if vendor_of(f"{a.get('vendor', '')} {t.title}"):
        pts += 10
        why.append("✓ ключевой вендор Softline (+10)")
    mp = eco["margin_pct"]
    if mp >= s.min_margin:
        add = min(15, round(mp * 60))
        pts += add
        why.append(f"✓ оценка маржи {mp:.0%} (+{add})")
    elif eco["total_catalog"] and mp < 0:
        pts -= 10
        why.append(
            "✗ маржа отрицательная: каталог дороже НМЦ – НМЦ за единицу? проверить количество и артикулы (−10)"
        )
    elif eco["total_catalog"]:
        why.append(f"✗ маржа {mp:.0%} ниже порога {s.min_margin:.0%}")
    days = payment_days(a) or 0
    if a.get("prepayment"):
        pts += 10
        why.append("✓ предоплата (+10)")
    elif days > 30:
        pts -= 10
        why.append(f"✗ постоплата {days} дн. (−10)")
    elif days > 7:
        pts -= 5
        why.append(f"✗ постоплата {days} дн. – больше 7 (−5)")
    if t.deadline:
        hours = (t.deadline - now_msk()).total_seconds() / 3600
        if hours >= 72:
            pts += 5
            why.append("✓ до дедлайна больше 3 дней (+5)")
        elif hours < 24:
            pts -= 10
            why.append("✗ до дедлайна меньше суток (−10)")
    if a.get("has_tz"):
        pts += 5
        why.append("✓ есть ТЗ (+5)")
    pts = max(0.0, min(100.0, pts))
    # «подходит на 100%» – только когда КП можно отдать менеджеру без доработки строк
    flagged = [x for x in lines if x.note]
    # проверки здравого смысла: модель могла ошибиться в количестве или сопоставлении
    skus = [x.sku for x in lines if x.matched]
    if len(skus) != len(set(skus)):
        why.append("✗ разные позиции закупки сопоставлены одному артикулу – проверить")
        pts -= 10
        flagged = flagged or [x for x in lines if skus.count(x.sku) > 1]
    if eco.get("nmc") and lines and matched == len(lines) and eco["offer_total"] < 0.4 * eco["nmc"]:
        ratio = eco["offer_total"] / eco["nmc"]
        why.append(f"✗ сумма КП – {ratio:.0%} от НМЦ: вероятно, не все позиции или неверное количество (−10)")
        pts -= 10
        flagged = flagged or lines[:1]
    if flagged:
        pts -= 5 * len(flagged)
        why.append(f"✗ {len(flagged)} поз. требуют проверки: {flagged[0].note} (−{5 * len(flagged)})")
    pts = max(0.0, min(100.0, pts))
    full = bool(lines) and matched == len(lines) and mp >= s.min_margin and not flagged
    verdict = "fit" if full else "partial"
    return pts, verdict, why


def conditions(d: dict, a: dict, lines: list[dict], verdict: str) -> list[tuple[str, bool]]:
    """5 условий менеджера (брифинг): наверху отчета – закупки «5 из 5». Работает на сохраненных данных."""
    from datetime import datetime

    days = payment_days(a)
    pay_ok = bool(a.get("prepayment")) or (isinstance(days, int | float) and 0 < days <= 7)
    hours = None
    if d.get("deadline"):
        try:
            hours = (datetime.fromisoformat(str(d["deadline"])) - now_msk()).total_seconds() / 3600
        except ValueError:
            hours = None
    in_catalog = bool(lines) and all(x.get("matched") and not x.get("note") for x in lines)
    return [
        ("критерии отбора (ПО, до 1 млн, без конкурса, не МСП)", verdict in ("fit", "partial")),
        ("без ТЗ", a.get("has_tz") is False),
        ("предоплата или постоплата до 7 дней", pay_ok),
        (
            "по счету или договор поставщика",
            a.get("contract_format") in ("без договора", "шаблон поставщика"),
        ),
        (
            "успеваем: больше суток до срока, все позиции в каталоге",
            in_catalog and (hours is None or hours >= 24),
        ),
    ]
