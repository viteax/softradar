"""Веб: дашборд менеджера, карточка закупки, КП (docx), отчет (xlsx), JSON API."""

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .config import VENDOR_NAMES, apply_saved, settings
from .db import DB
from .filters import MSK, expired, now_msk, vendor_of
from .kp import STATUSES, VERDICT, kp_docx, report_xlsx, rub
from .pipeline import Pipeline, WholeSite, _mask
from .pricing import conditions
from .trace import describe

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
db = DB(settings.data_dir / "softradar.db")
pipeline = Pipeline(settings, db)
apply_saved(settings, json.loads(db.setting("overrides") or "{}"))
env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape())


def _dt(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%d.%m %H:%M") if iso else "–"


def _left(iso: str | None) -> str:
    if not iso:
        return ""
    h = (datetime.fromisoformat(iso) - now_msk()).total_seconds() / 3600
    if h < 0:
        return "истек"
    return f"{h:.0f} ч" if h < 48 else f"{h / 24:.0f} дн"


env.filters.update(
    rub=rub,
    dt=_dt,
    left=_left,
    pct=lambda x: f"{x * 100:.0f}%" if isinstance(x, int | float) else "–",
    ts=lambda x: datetime.fromtimestamp(x, MSK).strftime("%d.%m %H:%M МСК") if x else "–",
    pretty=lambda x: json.dumps(x, ensure_ascii=False, indent=1),
    q=lambda x: quote(str(x), safe=""),
)
env.globals["VERDICT"] = VERDICT
env.globals["STATUSES"] = STATUSES
env.filters["step"] = describe


def _cut(text, n: int = 80) -> str:
    """Обрезка по границе слова с «…» – не «УЧРЕЖДЕН» и не «Каспе»."""
    text = str(text or "")
    if len(text) <= n:
        return text
    head = text[:n]
    cut_at = head.rfind(" ")
    if cut_at >= n * 0.6:  # длинное слово без пробелов не съедает весь текст
        head = head[:cut_at]
    return head.rstrip(" ,.;:–-(") + "…"


env.filters["cut"] = _cut
# версия CSS по содержимому: после деплоя браузер не держит старые стили из кэша
env.globals["CSS_V"] = hashlib.md5((HERE / "static" / "style.css").read_bytes()).hexdigest()[:8]
env.globals["VENDOR_NAMES"] = VENDOR_NAMES


def render(name: str, status: int = 200, **ctx) -> HTMLResponse:
    return HTMLResponse(env.get_template(name).render(**ctx), status)


_mail_error = ""  # причина последней неудачной отправки – для плашки на дашборде


def bucket(r: dict) -> str:
    if r.get("verdict") in ("fit", "partial") and expired(r.get("data") or {}):
        return "expired"
    if r.get("verdict") in ("fit", "partial", "reject"):
        return r["verdict"]
    return "queue" if r.get("filter_ok") else "filtered"


def history(rows: list[dict], runs: list[dict], now: float) -> list[dict]:
    """Что изменилось за каждый прогон: окно – от его старта до старта следующего (последний – до сейчас).
    Новые – first_seen в окне, разобраны – analyzed в окне (вместе с ручными «Разобрать»), истекли – подходящие
    и частичные, у которых прием КП закончился в окне."""
    out = []
    for i, run in enumerate(runs):  # runs – от нового к старому
        start, end = run["started"], (runs[i - 1]["started"] if i else now)
        lo, hi = (datetime.fromtimestamp(x, MSK).replace(tzinfo=None).isoformat() for x in (start, end))
        new = [r for r in rows if start <= (r.get("first_seen") or 0) < end]
        done = [r for r in rows if start <= (r.get("analyzed") or 0) < end]
        gone = [
            r
            for r in rows
            if r.get("verdict") in ("fit", "partial")
            and lo <= str((r.get("data") or {}).get("deadline") or "") < hi
        ]
        out.append(
            {
                "started": start,
                "stats": json.loads(run["stats"] or "{}"),
                "error": run["error"],
                "new": sorted(new, key=lambda r: (not r.get("filter_ok"), -(r.get("score") or 0))),
                "new_passed": sum(1 for r in new if r.get("filter_ok")),
                "analyzed": sorted(done, key=lambda r: -(r.get("score") or 0)),
                "expired": gone,
            }
        )
    return out


def vendor_key(r: dict) -> str:
    eco = (r.get("kp") or {}).get("economics") or {}
    return eco.get("vendor_key") or vendor_of((r.get("data") or {}).get("title") or "") or "other"


def n_conditions(r: dict) -> int | None:
    """Сколько из 5 условий менеджера выполнено – на сейчас, как в отчете xlsx."""
    if not r.get("analyzed"):
        return None
    kp = r.get("kp") or {}
    conds = conditions(r["data"], r.get("analysis") or {}, kp.get("lines") or [], r.get("verdict") or "")
    return sum(1 for _, ok in conds if ok)


def _eco(r: dict) -> dict:
    return (r.get("kp") or {}).get("economics") or {}


# сортировка по заголовкам таблицы: ключ -> (значение, по умолчанию по убыванию)
SORTS = {
    "score": (lambda r: r.get("score"), True),
    "cond": (lambda r: r.get("n_cond"), True),
    "title": (lambda r: ((r.get("data") or {}).get("title") or "").lower() or None, False),
    "nmc": (lambda r: _eco(r).get("nmc") or (r.get("data") or {}).get("price"), True),
    "kp": (lambda r: _eco(r).get("offer_total") or None, True),
    "margin": (lambda r: _eco(r).get("margin_pct") if _eco(r).get("offer_total") else None, True),
    "deadline": (lambda r: (r.get("data") or {}).get("deadline"), False),
    # «условия и риски»: сначала предоплата, затем меньше рисков
    "terms": (
        lambda r: (
            (
                bool((r.get("analysis") or {}).get("prepayment")),
                -len((r.get("analysis") or {}).get("risks") or []),
            )
            if r.get("analyzed")
            else None
        ),
        True,
    ),
}


def sort_rows(rows: list[dict], sort: str) -> list[dict]:
    """sort = "nmc" – по возрастанию, "-nmc" – по убыванию; пустые значения всегда внизу."""
    name = sort.lstrip("-")
    if name not in SORTS:
        return rows
    get = SORTS[name][0]
    full = [r for r in rows if get(r) is not None]
    full.sort(key=lambda r: (get(r), r.get("score") or 0), reverse=sort.startswith("-"))
    return full + [r for r in rows if get(r) is None]


async def index(request: Request) -> HTMLResponse:
    all_rows = db.tenders()
    qp = request.query_params
    tab = qp.get("tab") or ""
    f_vendor, f_status, sort = qp.get("vendor") or "", qp.get("status") or "", qp.get("sort") or ""
    sort = {"cond": "-cond"}.get(sort, sort)  # старые ссылки
    rows = [
        r
        for r in all_rows
        if (not f_vendor or vendor_key(r) == f_vendor)
        and (not f_status or (r.get("status") or "new") == f_status)
    ]
    for r in rows:
        r["n_cond"] = n_conditions(r)
    groups: dict[str, list] = {
        "fit": [],
        "partial": [],
        "reject": [],
        "queue": [],
        "filtered": [],
        "expired": [],
    }
    hist = history(
        all_rows, [dict(r) for r in db.q("SELECT * FROM runs ORDER BY id DESC LIMIT 12")], time.time()
    )
    for r in rows:
        groups[bucket(r)].append(r)
    for k in groups:
        groups[k] = sort_rows(groups[k], sort)
    if tab not in groups and tab != "history":
        tab = next((k for k in ("fit", "partial", "queue", "reject", "filtered") if groups[k]), "fit")
    runs = db.q("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    analyzed = [r for r in rows if r.get("analyzed")]
    tokens = sum(r.get("tokens") or 0 for r in analyzed)
    return render(
        "index.html",
        groups=groups,
        tab=tab,
        rows=groups.get(tab, []),
        hist=hist,
        f_vendor=f_vendor,
        f_status=f_status,
        sort=sort,
        sorts={k: d for k, (_, d) in SORTS.items()},
        base_qs="".join(f"&{k}={quote(v)}" for k, v in qp.items() if k not in ("tab", "mail", "sort") and v),
        qs=("&" + "&".join(f"{k}={quote(v)}" for k, v in qp.items() if k not in ("tab", "mail") and v))
        if qp
        else "",
        vendors=sorted(
            {vendor_key(r) for r in all_rows}, key=lambda k: (k == "other", VENDOR_NAMES.get(k, k))
        ),
        last_run=dict(runs[0]) | {"stats": json.loads(runs[0]["stats"] or "{}")} if runs else None,
        running=pipeline.running,
        progress=pipeline.progress,
        tokens=tokens,
        analyzed=len(analyzed),
        cost_per=(
            sum(
                settings.cost(
                    (r.get("kp") or {}).get("prompt_tokens") or 0,
                    (r.get("kp") or {}).get("completion_tokens") or 0,
                    r.get("tokens") or 0,
                )
                for r in analyzed
            )
            / len(analyzed)
            if analyzed
            else 0
        ),
        s=settings,
        llm=settings.llm_ready,
        mail=request.query_params.get("mail") or "",
        mail_to=_mask(settings.report_to),
        mail_error=_mail_error,
    )


async def tender(request: Request) -> HTMLResponse:
    r = db.tender(request.path_params["key"])
    if not r:
        return render("message.html", 404, text="Закупка не найдена")
    return render(
        "tender.html",
        r=r,
        d=r["data"],
        a=r.get("analysis") or {},
        kp=r.get("kp") or {},
        running=pipeline.running,
        s=settings,
        bucket=bucket(r),
    )


async def set_status(request: Request) -> Response:
    key = request.path_params["key"]
    form = await request.form()
    status = str(form.get("status") or "")
    if status not in STATUSES or not db.tender(key):
        return render("message.html", 400, text="Неизвестный статус или закупка")
    db.set_status(key, status, str(form.get("note") or "").strip()[:500])
    return RedirectResponse(f"/t/{quote(key, safe='')}", 303)


async def kp_file(request: Request) -> Response:
    r = db.tender(request.path_params["key"])
    if not r or not (r.get("kp") or {}).get("lines"):
        return PlainTextResponse("КП для этой закупки нет", 404)
    data = kp_docx(r["data"], r.get("analysis") or {}, r["kp"])
    name = f"КП_{r['data']['number'].replace('/', '-')}.docx"
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


async def report(request: Request) -> Response:
    rows = [r for r in db.tenders() if r.get("analyzed") and not expired(r["data"])]
    name = f"softradar_report_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
    return Response(
        report_xlsx(rows),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


async def send_report_now(request: Request) -> Response:
    """Отправить отчет сейчас; результат – плашкой на дашборде (?mail=ok|err)."""
    global _mail_error
    _mail_error = ""
    try:
        ok = await pipeline.daily_report(force=True)
    except Exception as e:  # noqa: BLE001
        pipeline.say(f"отчет на почту не отправлен: {e}")
        _mail_error, ok = str(e)[:200], False
    if not ok and not settings.mail_ready:
        _mail_error = "почта не настроена: SMTP_HOST, SMTP_USER, SMTP_PASSWORD, REPORT_TO в .env"
        pipeline.say(_mail_error)
    return RedirectResponse(f"/?mail={'ok' if ok else 'err'}", status_code=303)


async def run_now(request: Request) -> Response:
    if not pipeline.running:
        asyncio.create_task(pipeline.run())
        await asyncio.sleep(0.2)
    return RedirectResponse("/", 303)


async def reanalyze(request: Request) -> Response:
    key = request.path_params["key"]
    if not pipeline.running:

        async def job():
            async with pipeline.lock:
                await pipeline.analyze(key)

        asyncio.create_task(job())
        await asyncio.sleep(0.2)
    return RedirectResponse(f"/t/{quote(key, safe='')}", 303)


async def add_url(request: Request) -> Response:
    form = await request.form()
    url = str(form.get("url") or "")
    if pipeline.running:
        return render("message.html", text="Сейчас идет прогон – попробуйте через пару минут.")
    try:
        async with pipeline.lock:
            key = await pipeline.add_by_url(url)
        asyncio.create_task(_analyze_locked(key))
        await asyncio.sleep(0.2)
    except WholeSite:
        # ссылка на площадку целиком: площадку робот и так обходит – запускаем прогон сейчас
        asyncio.create_task(pipeline.run())
        await asyncio.sleep(0.2)
        return render(
            "message.html",
            text="Это ссылка на площадку целиком, а не на одну закупку. Площадку робот обходит сам каждые "
            f"{settings.run_interval_min} мин по {len(settings.queries)} запросам – прогон запущен сейчас, "
            "новые закупки появятся на дашборде (ход – в строке прогона и во вкладке «История прогонов»). "
            "Чтобы разобрать одну закупку, вставьте ссылку на ее карточку: roseltorg.ru/procedure/…, "
            "fabrikant.ru/…/procedure/… или zakupki.gov.ru/…?regNumber=…",
        )
    except ValueError as e:
        return render("message.html", 400, text=str(e))
    return RedirectResponse(f"/t/{quote(key, safe='')}", 303)


async def settings_page(request: Request) -> Response:
    """Скидки партнера по вендорам и порог маржи – правит менеджер; закупки пересчитываются без LLM."""
    done = None
    if request.method == "POST":
        form = await request.form()
        saved = json.loads(db.setting("overrides") or "{}")
        try:
            disc = {k: float(str(form.get("d_" + k)).replace(",", ".")) / 100 for k in settings.discounts}
            margin = float(str(form.get("min_margin")).replace(",", ".")) / 100
        except ValueError:
            return render("message.html", 400, text="Проценты – числами, например 25 или 12,5")
        if not all(0 <= v < 1 for v in [*disc.values(), margin]):
            return render("message.html", 400, text="Проценты – от 0 до 99")
        saved |= {"discounts": disc, "min_margin": margin}
        db.set_setting("overrides", json.dumps(saved))
        apply_saved(settings, saved)
        if pipeline.lock.locked():  # идет прогон – пересчитаем, когда он закончится, страницу не держим

            async def later():
                async with pipeline.lock:
                    pipeline.rescore()

            asyncio.create_task(later())
            return RedirectResponse("/settings?done=after", 303)
        async with pipeline.lock:
            n = pipeline.rescore()
        return RedirectResponse(f"/settings?done={n}", 303)
    done = request.query_params.get("done")
    return render("settings.html", s=settings, done=done)


async def _analyze_locked(key: str) -> None:
    async with pipeline.lock:
        await pipeline.analyze(key)


async def api_tenders(request: Request) -> JSONResponse:
    verdict, status = request.query_params.get("verdict"), request.query_params.get("status")
    out = []
    for r in db.tenders():
        if (
            verdict
            and r.get("verdict") != verdict
            or status is not None
            and (r.get("status") or "") != status
        ):
            continue
        d = dict(r["data"])
        d.pop("page_text", None)
        out.append(
            {
                "key": r["key"],
                "score": r.get("score"),
                "verdict": r.get("verdict"),
                "filter_ok": bool(r.get("filter_ok")),
                "filter_reasons": r.get("filter_reasons"),
                "tender": d,
                "analysis": r.get("analysis"),
                "kp": r.get("kp"),
                "tokens": r.get("tokens"),
                "status": r.get("status") or "",
                "status_log": r.get("status_log") or [],
            }
        )
    return JSONResponse(out)


async def api_tender(request: Request) -> JSONResponse:
    r = db.tender(request.path_params["key"])
    return JSONResponse(r) if r else JSONResponse({"error": "not found"}, 404)


async def api_status(request: Request) -> JSONResponse:
    return JSONResponse(
        {"running": pipeline.running, "progress": pipeline.progress, "log": list(pipeline.log)[:40]}
    )


async def about(request: Request) -> HTMLResponse:
    rows = db.tenders()
    runs = db.q("SELECT * FROM runs WHERE stats IS NOT NULL ORDER BY id DESC LIMIT 1")
    buckets = [bucket(r) for r in rows]
    return render(
        "about.html",
        s=settings,
        base_url=f"{request.url.scheme}://{request.url.netloc}",
        run=json.loads(runs[0]["stats"] or "{}") if runs else {},
        run_at=runs[0]["started"] if runs else None,
        n_analyzed=sum(1 for r in rows if r.get("analyzed")),
        n_fit=buckets.count("fit"),
        n_partial=buckets.count("partial"),
        n_docs=sum(1 for r in rows if (r.get("data") or {}).get("docs")),
    )


async def healthz(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


@contextlib.asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(pipeline.loop()) if settings.autorun else None
    yield
    if task:
        task.cancel()
    await pipeline.http.aclose()


routes = [
    Route("/", index),
    Route("/about", about),
    Route("/t/{key:path}/kp.docx", kp_file),
    Route("/t/{key:path}/reanalyze", reanalyze, methods=["POST"]),
    Route("/t/{key:path}/status", set_status, methods=["POST"]),
    Route("/t/{key:path}", tender),
    Route("/report.xlsx", report),
    Route("/report/send", send_report_now, methods=["POST"]),
    Route("/run", run_now, methods=["POST"]),
    Route("/settings", settings_page, methods=["GET", "POST"]),
    Route("/add", add_url, methods=["POST"]),
    Route("/api/tenders", api_tenders),
    Route("/api/tenders/{key:path}", api_tender),
    Route("/api/status", api_status),
    Route("/healthz", healthz),
    Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
]
app = Starlette(routes=routes, lifespan=lifespan)
