"""Журнал агента: компактная запись ответов инструментов и расшифровка шагов для менеджера."""

import json
import re

TEXT_KEEP = 600  # символов текста документа в журнале
LIST_KEEP = 6  # элементов списков (результаты поиска, варианты лицензий)


def compact(result: str) -> str:
    """Ответ инструмента для журнала: валидный JSON с укороченным текстом и списками
    (раньше строка резалась на 1200 символов и JSON ломался)."""
    try:
        d = json.loads(result)
    except ValueError:
        return result[:1200]
    if not isinstance(d, dict):
        return result[:1200]
    if isinstance(d.get("text"), str) and len(d["text"]) > TEXT_KEEP:
        d["text"] = d["text"][:TEXT_KEEP] + "…"
    for k in ("results", "variants"):
        if isinstance(d.get(k), list) and len(d[k]) > LIST_KEEP:
            d[k + "_total"] = len(d[k])
            d[k] = d[k][:LIST_KEEP]
    return json.dumps(d, ensure_ascii=False)


def _load(result) -> dict:
    """JSON ответа; для старых обрезанных записей – поля, вытащенные регулярками."""
    if isinstance(result, dict):
        return result
    s = str(result or "")
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else {}
    except ValueError:
        pass
    out: dict = {"_cut": True}
    for k in ("name", "error", "best_for_quantity", "note"):
        m = re.search(rf'"{k}":\s*"((?:[^"\\]|\\.)*)"', s)
        if m:
            out[k] = json.loads(f'"{m.group(1)}"')
    for k in ("part", "parts", "total_variants"):
        m = re.search(rf'"{k}":\s*(\d+)', s)
        if m:
            out[k] = int(m.group(1))
    m = re.search(r'"text":\s*"((?:[^"\\]|\\.)*)', s)
    if m:
        out["text"] = m.group(1) or ""
    items = re.findall(
        r'\{"name":\s*"((?:[^"\\]|\\.)*)",\s*"vendor":\s*"(?:[^"\\]|\\.)*",\s*"url":\s*"([^"]+)"(?:,\s*"from_price":\s*([\d.]+))?',
        s,
    )
    if items:
        out["results"] = [
            {"name": json.loads(f'"{n}"'), "url": u, "from_price": float(p) if p else None}
            for n, u, p in items
        ]
    vs = re.findall(r'\{"sku":\s*"([^"]+)",\s*"config":\s*"((?:[^"\\]|\\.)*)",\s*"price":\s*([\d.]+)', s)
    if vs:
        out["variants"] = [{"sku": k, "config": json.loads(f'"{c}"'), "price": float(p)} for k, c, p in vs]
    return out


def _rub(x) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def describe(st: dict) -> dict:
    """Шаг агента по-человечески: {icon, title, lines: [{text, url?, strong?}]}."""
    kind, name, args = st.get("type"), st.get("name"), st.get("args") or {}
    if kind == "submit":
        lines = [{"text": f"Решение: {args.get('decision') or '–'}", "strong": True}]
        if args.get("decision_reason"):
            lines.append({"text": args["decision_reason"]})
        for it in (args.get("items") or [])[:8]:
            lines.append(
                {
                    "text": f"• {it.get('name') or '?'} × {it.get('qty') or '?'}",
                    "url": it.get("catalog_url") or None,
                }
            )
        return {"icon": "✅", "title": "Сдает итог", "lines": lines}
    if kind == "text":
        return {"icon": "💬", "title": "Ответ текстом", "lines": [{"text": (st.get("content") or "")[:300]}]}
    if name == "self_check":
        return {
            "icon": "↩",
            "title": "Код вернул итог на доработку",
            "lines": [{"text": str(st.get("result") or "")}],
        }

    d = _load(st.get("result"))
    if d.get("error"):
        title = {
            "read_document": "Читает документ",
            "search_catalog": "Ищет в каталоге",
            "get_variants": "Подбирает артикул",
        }
        return {
            "icon": "⚠",
            "title": title.get(name or "", name or "Инструмент"),
            "lines": [{"text": "не получилось: " + d["error"]}],
        }
    if name == "read_document":
        doc = d.get("name") or f"документ №{args.get('index', '?')}"
        part = f", часть {d['part']} из {d['parts']}" if d.get("parts", 1) > 1 else ""
        empty = "text" in d and not str(d["text"]).strip()
        lines = [{"text": "текст не извлекается – скан или пустой файл" if empty else f"прочитал{part}"}]
        return {"icon": "📄", "title": f"Читает «{doc}»", "lines": lines}
    if name == "search_catalog":
        res = d.get("results") or []
        total = d.get("results_total") or len(res)
        lines = [
            {
                "text": f"запрос «{args.get('query', '')}» – "
                + (f"найдено {total}" if res else "ничего не найдено")
            }
        ]
        for x in res[:4]:
            price = f" – от {_rub(x['from_price'])}" if x.get("from_price") else ""
            lines.append({"text": f"• {x.get('name', '?')}{price}", "url": x.get("url")})
        if d.get("note"):
            lines.append({"text": d["note"]})
        return {"icon": "🔎", "title": "Ищет в каталоге store.softline.ru", "lines": lines}
    if name == "get_variants":
        vs = d.get("variants") or []
        best = d.get("best_for_quantity")
        pick = next((v for v in vs if v.get("sku") == best), vs[0] if vs else None)
        qty = args.get("quantity")
        head = f"вариантов лицензий: {d.get('total_variants', len(vs))}"
        if best:
            head += f", под {qty} шт. подходит {best}" if qty else f", выбран {best}"
        lines = [{"text": head, "url": args.get("url")}]
        if pick:
            lines.append({"text": f"{pick.get('config', '')} – {_rub(pick['price'])}", "strong": True})
        return {"icon": "🏷", "title": "Подбирает артикул", "lines": lines}
    return {"icon": "🔧", "title": name or "Инструмент", "lines": []}
