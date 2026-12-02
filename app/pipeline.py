"""Конвейер: площадки → жесткие фильтры → карточка и документы → агент → КП, экономика, скоринг."""

import asyncio
import collections
import json
import logging
import re
import time
from dataclasses import asdict
from datetime import timedelta

from . import filters
from .agent import Agent
from .catalog import Catalog
from .config import Settings
from .db import DB
from .docs import extract_conditions, fetch_text
from .filters import now_msk
from .gigachat import GigaChat, GigaChatError
from .kp import report_xlsx
from .llm_openai import OpenAIChat
from .mailer import send_report
from .models import KpLine, Tender
from .pricing import build_lines, conditions, economics, score
from .sources import client, eis, fabrikant, roseltorg

log = logging.getLogger(__name__)


def _mask(email: str) -> str:
    """Журнал виден на дашборде и в /api/status – адрес менеджера целиком не показываем."""
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}" if domain else "менеджера"


SOURCES = {"roseltorg": roseltorg, "fabrikant": fabrikant, "eis": eis}


class WholeSite(ValueError):
    """Ссылка на площадку целиком, а не на одну закупку."""


# строки «почему такой балл», которые пишет score(); все прочие ✗ в старых записях – ошибка агента
_SCORE_LINE = re.compile(
    r"^(✓|~|✗ (позиции|маржа|постоплата|до дедлайна|разные|сумма|\d+ поз\.|агент:|не только|решение))"
)


def _agent_error(why: list[str]) -> str:
    extra = [w for w in why if not _SCORE_LINE.match(w)]
    return extra[-1].removeprefix("✗ ") if extra else ""


class Pipeline:
    def __init__(self, s: Settings, db: DB):
        self.s, self.db = s, db
        self.http = client()
        self.catalog = Catalog(self.http, db)
        if not s.llm_ready:
            self.giga = None
        elif s.llm_provider == "openai":
            self.giga = OpenAIChat(s.llm_api_key, s.llm_model, s.llm_base_url)
        else:
            self.giga = GigaChat(
                s.giga_auth_key, s.giga_scope, s.giga_model, s.giga_oauth_url, s.giga_api_url
            )
        self.agent = Agent(self.giga, self.http, db, self.catalog) if self.giga else None
        self.lock = asyncio.Lock()
        self.log: collections.deque[str] = collections.deque(maxlen=200)
        self.progress = ""

    def say(self, text: str) -> None:
        log.info(text)
        self.progress = text
        self.log.appendleft(f"{now_msk().strftime('%H:%M:%S')} {text}")

    @property
    def running(self) -> bool:
        return self.lock.locked()

    # --- сбор ---
    async def collect(self) -> dict[str, Tender]:
        found: dict[str, Tender] = {}
        numbers: set[str] = set()
        for name in self.s.sources:
            mod = SOURCES.get(name)
            if not mod:
                continue
            for q in self.s.queries:
                try:
                    items = await mod.search(self.http, q, self.s.pages_per_query, self.s.max_price)
                except Exception as e:  # noqa: BLE001 – одна площадка не должна ронять прогон
                    self.say(f"{name}: «{q}» – ошибка {e}")
                    continue
                for t in items:
                    # 44-ФЗ с Росэлторга есть и в ЕИС под тем же реестровым номером – берем первую площадку
                    num = t.number.split("/")[0]
                    if t.key not in found and num in numbers:
                        continue
                    numbers.add(num)
                    found.setdefault(t.key, t)
                self.say(f"{name}: «{q}» – {len(items)} шт., всего уникальных {len(found)}")
                await asyncio.sleep(1.2)  # бережно к площадкам
        return found

    async def fill_gaps(self, t: Tender, a: dict) -> None:
        """Ключевые условия, которые агент пропустил, – добираем кодом из всех документов (тексты в кэше)."""
        missing = ("не указан", "не указано", "", None)
        if (
            a.get("customer_inn")
            and a.get("kp_validity_days")
            and a.get("contract_format") not in missing
            and a.get("payment_terms") not in missing
        ):
            return
        texts = [t.page_text or ""]
        for doc in t.docs[:8]:
            try:
                texts.append(await fetch_text(self.http, self.db, doc.url, doc.name))
            except Exception:  # noqa: BLE001
                continue
        found = extract_conditions("\n".join(texts))
        for k, v in found.items():
            if v is not None and v != "" and a.get(k) in missing:
                a[k] = v
                a.setdefault("filled_by_code", []).append(k)

    async def enrich(self, t: Tender) -> Tender:
        await asyncio.sleep(1.5)  # площадки отвечают 429 на частые запросы карточек
        try:
            t = await SOURCES[t.source].detail(self.http, t)
        except Exception as e:  # noqa: BLE001
            self.say(f"{t.key}: карточка недоступна – {e}")
        return t

    # --- анализ ---
    async def analyze(self, key: str) -> dict:
        row = self.db.tender(key)
        if not row:
            raise KeyError(key)
        t = Tender.from_dict(row["data"])
        if not self.agent:
            self.db.save_analysis(key, {"summary": "LLM не настроен (GIGACHAT_AUTH_KEY)"}, [], {}, 0, "", 0)
            return {}
        if not t.page_text or not t.docs:
            t = await self.enrich(t)
            ok, reasons = filters.check(t, self.s.max_price)
            manual = "добавлена вручную" in (row.get("filter_reasons") or [])
            self.db.upsert_tender(
                t.to_dict(), ok or manual, reasons + (["добавлена вручную"] if manual else [])
            )
            if not ok and not manual:
                self.say(f"{t.key}: после чтения карточки не проходит фильтр – {', '.join(reasons)}")
                return {}
        self.say(f"агент разбирает {t.key}: {t.title[:70]}")
        try:
            res = await self.agent.analyze(t)
        except GigaChatError as e:
            self.say(f"{t.key}: GigaChat – {e}")
            return {}
        a = res.analysis or {"summary": res.error or "агент не вернул результат", "items": []}
        await self.fill_gaps(t, a)
        lines = await build_lines(a, self.catalog)
        eco = economics(t, a, lines, self.s)
        pts, verdict, why = score(t, a, lines, eco, self.s)
        if res.error:
            verdict = "partial" if verdict != "reject" else verdict
            why.append(f"✗ {res.error}")
        kp = {
            "error": res.error or "",
            "lines": [asdict(x) | {"total": x.total} for x in lines],
            "economics": eco,
            "why": why,
            "requests": res.requests,
            "prompt_tokens": res.prompt_tokens,
            "completion_tokens": res.completion_tokens,
            "model": self.s.model_name,
        }
        kp["conditions"] = [[name, ok] for name, ok in conditions(t.to_dict(), a, kp["lines"], verdict)]
        self.db.save_analysis(key, a, res.trace, kp, pts, verdict, res.tokens)
        self.say(
            f"{t.key}: {verdict}, {pts:.0f} баллов, {res.tokens} токенов, {res.requests} запросов к модели"
        )
        return kp

    async def run(self, analyze_limit: int | None = None) -> dict:
        if self.lock.locked():
            return {"error": "уже идет прогон"}
        async with self.lock:
            started = time.time()
            run_id = self.db.x("INSERT INTO runs(started) VALUES (?)", (started,))
            stats = {"found": 0, "new": 0, "passed": 0, "analyzed": 0, "fit": 0, "tokens": 0}
            try:
                self.say("сбор закупок с площадок")
                found = await self.collect()
                stats["found"] = len(found)
                for t in found.values():
                    ok, reasons = filters.check(t, self.s.max_price)
                    known = self.db.tender(t.key)
                    if ok and not (known and known["data"].get("page_text")):
                        t = await self.enrich(t)
                        ok, reasons = filters.check(t, self.s.max_price)
                    elif known:
                        t.page_text, t.docs = (
                            known["data"].get("page_text", ""),
                            Tender.from_dict(known["data"]).docs,
                        )
                    stats["new"] += self.db.upsert_tender(t.to_dict(), ok, reasons)
                    stats["passed"] += ok
                self.say(f"прошли фильтры {stats['passed']} из {stats['found']}; анализ агентом")
                limit = self.s.max_analyze_per_run if analyze_limit is None else analyze_limit
                open_after = (now_msk() + timedelta(hours=2)).isoformat(timespec="seconds")
                for row in self.db.to_analyze(limit, open_after):
                    try:
                        kp = await self.analyze(row["key"])
                    except Exception as e:  # noqa: BLE001 – одна закупка не должна ронять прогон
                        log.exception("анализ %s", row["key"])
                        self.say(f"{row['key']}: ошибка анализа – {type(e).__name__}: {str(e)[:120]}")
                        continue
                    stats["analyzed"] += 1
                    done = self.db.tender(row["key"]) or {}
                    stats["fit"] += done.get("verdict") == "fit"
                    stats["tokens"] += done.get("tokens") or 0
                    del kp
                self.say(f"готово: {json.dumps(stats, ensure_ascii=False)}")
                self.db.x(
                    "UPDATE runs SET finished=?, stats=? WHERE id=?", (time.time(), json.dumps(stats), run_id)
                )
            except Exception as e:  # noqa: BLE001
                log.exception("прогон упал")
                self.say(f"прогон упал: {e}")
                self.db.x(
                    "UPDATE runs SET finished=?, stats=?, error=? WHERE id=?",
                    (time.time(), json.dumps(stats), str(e), run_id),
                )
            return stats

    async def _card(self, t: Tender) -> Tender:
        """НМЦ, заказчик, способ и срок есть только в поисковой выдаче, в карточке процедуры их нет:
        ищем закупку по номеру, а если не нашли – берем то, что уже знаем из базы."""
        if t.source in ("roseltorg", "eis"):
            try:
                for found in await SOURCES[t.source].search(self.http, t.number, 1, 10**12):
                    if found.number.split("/")[0] == t.number:
                        found.url = found.url or t.url
                        return found
            except Exception as e:  # noqa: BLE001 – без выдачи разберем по карточке
                log.warning("поиск %s по номеру: %s", t.number, e)
        known = self.db.tender(t.key)
        return Tender.from_dict(known["data"]) if known else t

    def rescore(self) -> int:
        """Пересчитать маржу, балл и вердикт всех разобранных закупок по текущим настройкам – без LLM:
        позиции и извлеченные условия уже в базе. Возвращает число пересчитанных."""
        n = 0
        for row in self.db.tenders():
            kp, a = row.get("kp") or {}, row.get("analysis") or {}
            if not row.get("analyzed") or not kp.get("lines"):
                continue
            t = Tender.from_dict(row["data"])
            lines = [KpLine(**{k: v for k, v in x.items() if k != "total"}) for x in kp["lines"]]
            eco = economics(t, a, lines, self.s)
            pts, verdict, why = score(t, a, lines, eco, self.s)
            err = kp.get("error") or _agent_error(kp.get("why") or [])
            if err:
                verdict = "partial" if verdict != "reject" else verdict
                why.append(f"✗ {err}")
            kp |= {"economics": eco, "why": why}
            kp["conditions"] = [[name, ok] for name, ok in conditions(t.to_dict(), a, kp["lines"], verdict)]
            self.db.x(
                "UPDATE tenders SET kp=?, score=?, verdict=? WHERE key=?",
                (json.dumps(kp, ensure_ascii=False), pts, verdict, row["key"]),
            )
            n += 1
        return n

    async def add_by_url(self, url: str) -> str:
        """Разобрать закупку по ссылке (менеджер прислал сам). Возвращает ключ."""
        url = url.strip()
        if ("roseltorg.ru" in url or "fabrikant.ru" in url) and "/procedure/" not in url:
            raise WholeSite(url)
        if "roseltorg.ru/procedure/" in url:
            m = re.search(r"/procedure/([^/?#]+)", url)
            t = Tender(source="roseltorg", number=m.group(1) if m else url, url=url, title="")
        elif "fabrikant.ru/" in url:
            t = Tender(
                source="fabrikant", number=re.sub(r"\W+", "-", url.split("//")[-1])[-40:], url=url, title=""
            )
        elif "zakupki.gov.ru" in url and (m := re.search(r"(?:regNumber|purchaseNoticeNumber)=(\d+)", url)):
            t = Tender(source="eis", number=m.group(1), url=url, title="")
        else:
            raise ValueError("поддерживаются ссылки roseltorg.ru/procedure/…, fabrikant.ru и zakupki.gov.ru")
        t = await self._card(t)
        t = await self.enrich(t)
        if not t.title:
            m = re.search(r"Наименование процедуры\s*\n([^\n]+)", t.page_text)
            t.title = m.group(1).strip() if m else t.page_text[:120]
        ok, reasons = filters.check(t, self.s.max_price)
        self.db.upsert_tender(t.to_dict(), True, reasons + ["добавлена вручную"])
        return t.key

    async def daily_report(self, force: bool = False) -> bool:
        """Раз в день после REPORT_HOUR (МСК) – Excel-отчет менеджеру на почту."""
        if not self.s.mail_ready:
            return False
        today = now_msk().strftime("%Y-%m-%d")
        if not force and (
            now_msk().hour < self.s.report_hour or self.db.cache_get("report_sent:" + today, 86400 * 2)
        ):
            return False
        rows = [r for r in self.db.tenders() if r.get("analyzed") and not filters.expired(r["data"])]
        await send_report(self.s, rows, report_xlsx(rows))
        self.db.cache_put("report_sent:" + today, "1")
        self.say(f"отчет отправлен на почту {_mask(self.s.report_to)}")
        return True

    async def loop(self) -> None:
        await asyncio.sleep(15)
        while True:
            try:
                await self.run()
            except Exception:  # noqa: BLE001
                log.exception("фоновый прогон")
            try:
                await self.daily_report()
            except Exception as e:  # noqa: BLE001
                log.exception("отчет на почту")
                self.say(f"отчет на почту не отправлен: {e}")
            await asyncio.sleep(self.s.run_interval_min * 60)
