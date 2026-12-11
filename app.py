# -*- coding: utf-8 -*-
"""Deadlock Контрбилд: локальное приложение.

Запускает маленький сервер на этом компьютере, открывает окно с интерфейсом,
сам скачивает новые патчи и статистику высоких рангов.
Нужен только Python 3.9+; для отдельного окна дополнительно пакет pywebview.
"""
import email.utils
import html
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "MetaLock"
HERE = os.path.dirname(os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__))
# внутри .exe файлы интерфейса распакованы во временную папку _MEIPASS
BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
# настройки и ключ живут в профиле пользователя, а не рядом с программой,
# поэтому, отправляя кому-то программу, ключ передать нельзя
DATA = os.path.join(os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config"), APP_NAME)
CONFIG_FILE = os.path.join(DATA, "config.json")
CACHE_FILE = os.path.join(DATA, "cache.json")
LOG_FILE = os.path.join(DATA, "log.txt")
GAME_DATA_URL = "https://raw.githubusercontent.com/nlv-collab/MetaLock/main/data.json"
GAME_DATA_REPO = "nlv-collab/MetaLock"
APP_VERSION = "2.1.1"
RELEASES_API = "https://api.github.com/repos/%s/releases/latest" % GAME_DATA_REPO
RELEASE_TTL = 30 * 60
LAST_PING = [time.time()]
IDLE_EXIT = 5 * 60       # в режиме браузера: выйти, если вкладка закрыта дольше этого

API = "https://api.deadlock-api.com"
STEAM_NEWS = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=1422450&count=15&maxlength=0"
OPENROUTER = "https://openrouter.ai/api/v1"
AI_MODEL = "openrouter/free"

# badge = tier * 10 + subtier; tier 8 Oracle, 9 Phantom, 10 Ascendant, 11 Eternus
BANDS = {
    "phantom": (91, 116, "Phantom и выше"),
    "ascendant": (101, 116, "Ascendant и выше"),
    "eternus": (111, 116, "Eternus"),
}
# если матчей на выбранных рангах мало, берём ранги ниже по этой цепочке
FALLBACK = {"eternus": "ascendant", "ascendant": "phantom", "phantom": "oracle"}
EXTRA_BANDS = {"oracle": (81, 116, "Oracle и выше")}
MIN_HERO_MATCHES = 400   # меньше матчей героя: основа билда ненадёжна, расширяем ранги
MIN_VS_MATCHES = 30      # меньше матчей предмета против конкретного врага: не учитываем
STATS_DAYS = 14          # статистика за последние N дней
STATS_TTL = 12 * 3600    # как долго держать статистику в кэше
ASSETS_TTL = 7 * 86400
BUILTIN_UNTIL = "2026-11-05"   # патчи до этой даты уже разобраны в интерфейсе
BUILTIN_PATCH = ("2026-11-04", "04.11")   # последний патч, разобранный вручную
AUTO_UPDATE = 3 * 3600   # пока программа открыта, обновлять данные так часто
MAX_AI_PATCHES = 3       # не больше стольких разборов за одно обновление

LOCK = threading.RLock()
STATUS = {"busy": False, "msg": "", "last_update": 0, "next_update": 0, "errors": []}
FETCH = None  # подменяется в тестах


# ---------- файлы ----------
def load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)
    os.replace(tmp, path)


def log(text):
    """Пишет ошибку в log.txt: у собранной программы нет консоли, где её увидеть."""
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 512 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text.rstrip()))
    except OSError:
        pass


def migrate_old_data():
    """Переносит настройки из папки data рядом со скриптом (прошлая версия)."""
    old = os.path.join(HERE, "data")
    for name in ("config.json", "cache.json"):
        src, dst = os.path.join(old, name), os.path.join(DATA, name)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                os.makedirs(DATA, exist_ok=True)
                with open(src, "rb") as a, open(dst, "wb") as b:
                    b.write(a.read())
            except OSError:
                pass


def config():
    c = load(CONFIG_FILE, {})
    if c.get("band") not in BANDS:
        c["band"] = "phantom"
    return c


def cache():
    c = load(CACHE_FILE, {})
    for k, v in (("assets", {}), ("stats", {}), ("patches", []), ("catalog", {})):
        c.setdefault(k, v)
    return c


# ---------- сеть ----------
def http(url, data=None, headers=None, timeout=30):
    if FETCH:
        return FETCH(url, data, headers or {})
    h = {"User-Agent": "deadlock-counterbuild/1.0", "Accept": "application/json"}
    h.update(headers or {})
    body = json.dumps(data).encode("utf-8") if data is not None else None
    if body:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def get_json(url, **kw):
    return json.loads(http(url, **kw))


def explain(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return "сервер отклонил запрос (код %d): проверь ключ" % e.code
        if e.code == 429:
            return "превышен лимит запросов, попробуй позже"
        if e.code in (503, 504):
            return "сервер статистики перегружен, попробуй позже"
        return "сервер ответил ошибкой %d" % e.code
    if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)):
        return "нет соединения с сервером"
    return "неожиданный ответ сервера"


def norm(s):
    s = re.sub(r"^the\s+", "", str(s).strip().lower())
    return re.sub(r"[^a-z0-9]", "", s)


# ---------- справочники героев и предметов ----------
def tier_of(v):
    m = re.search(r"[1-4]", str(v))
    return int(m.group()) if m else 0


def cat_of(v):
    s = str(v).lower()
    if "weapon" in s:
        return "w"
    if "vital" in s or "armor" in s:
        return "v"
    if "spirit" in s or "tech" in s:
        return "s"
    return ""


def stat_value(v):
    if isinstance(v, dict):
        v = v.get("value")
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def compact_props(props):
    """Оставляем только короткие числовые свойства: по ним можно оценивать урон и выживаемость.

    API отдаёт свойства как {"BonusMoveSpeed": {"value": "2.0m", ...}}.
    Служебные -1 у всех предметов (ChannelMoveSpeed и т.п.) не сохраняем,
    иначе каждый предмет выглядит мобильным.
    """
    skip = {"AbilityCooldownBetweenCharge", "ChannelMoveSpeed"}
    out = {}
    for k, v in (props or {}).items():
        raw = v.get("value") if isinstance(v, dict) else v
        if raw is None or isinstance(raw, (dict, list, bool)):
            continue
        m = re.search(r"-?\d+(?:\.\d+)?", str(raw))
        if not m:
            continue
        num = float(m.group())
        key = str(k)[:40]
        if key in skip or num == 0:
            continue
        out[key] = round(num, 2)
    return out


def assets(c):
    a = c["assets"]
    if a.get("heroes") and a.get("v") == 5 and time.time() - a.get("t", 0) < ASSETS_TTL:
        return a
    heroes = get_json(API + "/v1/assets/heroes")
    items = get_json(API + "/v1/assets/items")
    a = {
        "v": 5, "parts": {},
        "t": time.time(),
        "heroes": {norm(h["name"]): h["id"] for h in heroes if h.get("name") and "id" in h},
        "items": {}, "hero_meta": {},
        "all_names": {str(it["id"]): it["name"] for it in items if it.get("name") and "id" in it},
        "ability_names": {str(it["id"]): it["name"] for it in items
                          if it.get("type") == "ability" and it.get("name") and "id" in it},
    }
    for it in items:
        if not it.get("name") or "id" not in it:
            continue
        if it.get("type") not in (None, "upgrade") or it.get("shopable") is False:
            continue
        t, cat = tier_of(it.get("item_tier")), cat_of(it.get("item_slot_type"))
        if t and cat:
            meta = {"name": it["name"], "t": t, "c": cat}
            if it.get("is_active_item"):
                meta["a"] = 1
            desc = it.get("description")
            if isinstance(desc, dict):
                desc = desc.get("description") or desc.get("name")
            if isinstance(desc, str) and desc.strip():
                meta["d"] = re.sub(r"<[^>]+>", " ", desc)[:400]
            props = compact_props(it.get("properties"))
            if props:
                meta["props"] = props
            a["items"][str(it["id"])] = meta
    # из чего собирается предмет: Extra Stamina входит в Stamina Mastery и т. п.
    by_class = {it.get("class_name"): it.get("name") for it in items if it.get("class_name") and it.get("name")}
    for it in items:
        comps = [by_class[x] for x in (it.get("component_items") or []) if x in by_class]
        if comps and it.get("name"):
            a["parts"][norm(it["name"])] = [norm(x) for x in comps]
    # Характеристики и популярные предметы героя: источник актуальных данных для всех героев.
    item_name = lambda iid: (a["items"].get(str(iid)) or {}).get("name") or a["all_names"].get(str(iid)) or ""
    for h in heroes:
        if not h.get("name") or h.get("id") is None:
            continue
        ss = h.get("starting_stats") or {}
        pop = h.get("popular_items") or {}
        popular = {}
        for phase, key in (("early", "early_game"), ("mid", "mid_game"), ("late", "late_game")):
            popular[phase] = [{"id": x.get("item_id"), "name": item_name(x.get("item_id")),
                               "pick": round(x.get("pick_pct") or 0, 1), "wr": round(x.get("winrate_pct") or 0, 1)}
                              for x in (pop.get(key) or []) if item_name(x.get("item_id"))]
        a["hero_meta"][str(h["id"])] = {
            "id": h["id"], "name": h["name"], "type": h.get("hero_type") or "",
            "health": stat_value(ss.get("max_health")), "regen": stat_value(ss.get("base_health_regen")),
            "stamina": stat_value(ss.get("stamina") or ss.get("starting_stamina")),
            "speed": stat_value(ss.get("max_move_speed")), "popular": popular,
            "abilities": [h.get("items", {}).get("signature%d" % n) for n in range(1, 5)],
        }
    c["assets"] = a
    return a


# ---------- статистика высоких рангов ----------
def rate(row):
    n = (row.get("wins") or 0) + (row.get("losses") or 0)
    return (100.0 * (row.get("wins") or 0) / n if n else 0.0), n


def band_info(band):
    return BANDS.get(band) or EXTRA_BANDS[band]


def last_patch(c):
    """Время и подпись последнего патча: из найденных программой, иначе встроенный."""
    best = None
    for p in c.get("patches", []):
        if p.get("date") and (best is None or p["date"] > best["date"]):
            best = p
    if best and best["date"] > BUILTIN_PATCH[0]:
        ts = best.get("ts") or day_ts(best["date"]) + 86400
        return int(ts), best.get("label") or best["date"]
    # время выхода встроенного патча неизвестно: берём начало следующего дня
    return day_ts(BUILTIN_PATCH[0]) + 86400, BUILTIN_PATCH[1]


def day_ts(date):
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def band_query(band, since=None):
    lo, hi, _ = band_info(band)
    days_ago = int(time.time()) - STATS_DAYS * 86400
    since = max(since, days_ago) if since else days_ago
    return "min_average_badge=%d&max_average_badge=%d&min_unix_timestamp=%d" % (lo, hi, since)


def hero_table(c, a, band, since=None):
    """Винрейт и число матчей всех героев на этих рангах (кэшируется отдельно)."""
    hkey = "heroes:%s:%s" % (band, since or "days")
    hs = c["stats"].get(hkey)
    if hs and time.time() - hs.get("t", 0) < STATS_TTL:
        return hs
    rows = get_json(API + "/v1/analytics/hero-stats?" + band_query(band, since))
    by_id = {r["hero_id"]: rate(r) for r in rows if "hero_id" in r}
    hs = {"t": time.time(), "heroes": {}}
    for name, hid in a["heroes"].items():
        if hid in by_id and by_id[hid][1]:
            hs["heroes"][name] = {"wr": round(by_id[hid][0], 1), "matches": by_id[hid][1]}
    c["stats"][hkey] = hs
    return hs


def tier_deltas(rows, a):
    """Винрейт каждого предмета минус средний по предметам той же цены в этих же строках.

    Так дорогие предметы не выглядят сильными только потому, что их покупают
    уже выигрывающие игроки: сравниваются предметы одной цены между собой."""
    items, tiers = {}, {}
    for r in rows:
        meta = a["items"].get(str(r.get("item_id")))
        wr, n = rate(r)
        if not meta or not n:
            continue
        items[str(r["item_id"])] = (meta, wr, n, r)
        w = tiers.setdefault(time_key(meta, r), [0.0, 0])
        w[0] += wr * n
        w[1] += n
    out = {}
    for iid, (meta, wr, n, r) in items.items():
        g = tiers[time_key(meta, r)]
        if g[1] - n < 50:          # сравнивать не с чем: берём всю цену целиком
            g = [0.0, 0]
            for (iid2, (m2, wr2, n2, r2)) in items.items():
                if m2["t"] == meta["t"]:
                    g[0] += wr2 * n2
                    g[1] += n2
        out[iid] = (meta, wr, n, round(wr - g[0] / g[1], 1), r)
    return out


# ---------- формула: польза предмета с поправкой на богатство ----------
SMOOTH_K = 500          # сглаживание: к пользе предмета добавляется столько «нулевых» матчей
NW_BUCKET = "net_worth_by_5000"
REL_MIN_N = 300         # для самопроверки берём предметы, у которых в каждой половине столько матчей
REL_MIN_ITEMS = 8


def wealth_adj(rows):
    """Польза предмета в п.п.: его винрейт против средней покупки на том же уровне душ.

    Дорогие предметы покупают те, кто уже богат и выигрывает, поэтому сырой винрейт у них завышен.
    Здесь предмет сравнивается со всеми покупками героя в той же корзине душ (шаг 5000),
    а результат сглаживается: при малой выборке польза тянется к нулю (SMOOTH_K матчей)."""
    base = {}
    for r in rows:
        b = base.setdefault(r.get("bucket"), [0, 0])
        b[0] += r.get("wins") or 0
        b[1] += r.get("matches") or 0
    acc = {}
    for r in rows:
        b = base[r.get("bucket")]
        n = r.get("matches") or 0
        if not n or not b[1]:
            continue
        a = acc.setdefault(str(r.get("item_id")), [0.0, 0])
        a[0] += (r.get("wins") or 0) - n * b[0] / b[1]
        a[1] += n
    return {iid: (round(100.0 * s / (n + SMOOTH_K), 2), n) for iid, (s, n) in acc.items()}


def pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if not sx or not sy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def reliability(hero_id, band, since):
    """Самопроверка: делим период пополам и сравниваем пользу предметов в двух половинах.

    Если польза в обеих половинах похожа, данным можно верить; если нет, это в основном шум."""
    lo, hi, _ = band_info(band)
    days_ago = int(time.time()) - STATS_DAYS * 86400
    start = max(since, days_ago) if since else days_ago      # тот же период, что в band_query
    mid, now = (start + int(time.time())) // 2, int(time.time())
    halves = []
    for a, b in ((start, mid), (mid, now)):
        q = "min_average_badge=%d&max_average_badge=%d&min_unix_timestamp=%d&max_unix_timestamp=%d" % (lo, hi, a, b)
        rows = get_json(API + "/v1/analytics/item-stats?hero_ids=%d&bucket=%s&min_matches=1&%s" % (hero_id, NW_BUCKET, q))
        halves.append(wealth_adj(rows))
    common = [i for i in halves[0] if i in halves[1] and halves[0][i][1] >= REL_MIN_N and halves[1][i][1] >= REL_MIN_N]
    r = pearson([halves[0][i][0] for i in common], [halves[1][i][0] for i in common]) if len(common) >= REL_MIN_ITEMS else None
    if r is None:
        level, text = "low", "матчей мало: польза предметов не проверена"
    elif r >= 0.8:
        level, text = "high", "польза предметов почти одинакова в обеих половинах периода"
    elif r >= 0.5:
        level, text = "mid", "польза предметов в половинах периода похожа, но с заметным шумом"
    else:
        level, text = "low", "польза предметов в половинах периода расходится: это в основном шум"
    return {"level": level, "r": round(r, 2) if r is not None else None, "items": len(common), "text": text,
            "from": start, "mid": mid}


def matchups(c, a, band, since, hero_id):
    """Винрейт героя против каждого вражеского героя на этих рангах."""
    key = "counter:%s:%s" % (band, since or "days")
    hit = c["stats"].get(key)
    if not (hit and time.time() - hit.get("t", 0) < STATS_TTL):
        rows = get_json(API + "/v1/analytics/hero-counter-stats?" + band_query(band, since))
        table = {}
        for r in rows:
            n = r.get("matches_played") or 0
            if n:
                table.setdefault(str(r.get("hero_id")), {})[str(r.get("enemy_hero_id"))] = [r.get("wins") or 0, n]
        hit = {"t": time.time(), "table": table}
        c["stats"][key] = hit
    names = {hid: name for name, hid in a["heroes"].items()}
    out = {}
    for eid, (w, n) in hit["table"].get(str(hero_id), {}).items():
        name = names.get(int(eid))
        if name:
            out[name] = [round(100.0 * w / n, 1), n]
    return out


def time_key(meta, r):
    """Цена предмета и 8-минутное окно, в котором его в среднем покупают.

    Поздние покупки чаще бывают в уже выигранных играх, поэтому предмет сравнивается
    с предметами той же цены, купленными примерно тогда же."""
    return (meta["t"], int((r.get("avg_buy_time_s") or 0) // 480))


def id_query(values):
    return ",".join(str(x) for x in values if str(x).isdigit())


def normalize_flow(raw, a):
    """Компактный поток покупок: узлы по четырём стадиям и переходы между ними."""
    names = {str(k): v.get("name") for k, v in a["items"].items()}
    metas = a["items"]
    nodes, edges = [], []
    for r in raw.get("nodes") or []:
        iid = r.get("item_id")
        meta = metas.get(str(iid)) or {}
        name = names.get(str(iid))
        if not name:
            continue
        wr, n = rate(r)
        adj = r.get("adjusted_win_rate")
        nodes.append({"id": iid, "name": name, "column": int(r.get("column") or 0),
                      "matches": r.get("matches") or n, "players": r.get("players") or 0,
                      "wr": round(100 * adj, 1) if isinstance(adj, (int, float)) else round(wr, 1),
                      "buy": int(r.get("avg_net_worth_at_buy") or 0),
                      "t": meta.get("t"), "c": meta.get("c"), "d": meta.get("d") or "",
                      "a": meta.get("a") or 0, "props": meta.get("props") or {},
                      "kills": r.get("total_kills") or 0, "deaths": r.get("total_deaths") or 0})
    for r in raw.get("edges") or []:
        fn, tn = names.get(str(r.get("from_item_id"))), names.get(str(r.get("to_item_id")))
        if not (fn and tn):
            continue
        edges.append({"column": int(r.get("from_column") or 0), "from": r.get("from_item_id"),
                      "from_name": fn, "to": r.get("to_item_id"), "to_name": tn,
                      "matches": r.get("matches") or 0})
    return {"nodes": nodes, "edges": edges, "baseline": raw.get("baseline") or raw.get("summary") or {},
            "reached": raw.get("reached_per_column") or [], "summary": raw.get("summary") or {}}


def flow_for(c, a, hero_id, q, locked=None):
    """Базовый поток покупок или поток, продолженный от уже купленных предметов.

    locked: [(item_id, column)]. API сопоставляет locked_item_ids и locked_columns по позиции.
    Предметы, купленные в одном слоте, не должны дублироваться."""
    locked = [(int(i), int(col)) for i, col in (locked or []) if str(i).isdigit() and 0 <= int(col) <= 3]
    sig = ",".join("%d:%d" % x for x in locked) or "base"
    key = "flow3:%d:%s:%s" % (hero_id, q, sig)
    hit = c["stats"].get(key)
    if hit and time.time() - hit.get("t", 0) < STATS_TTL:
        return hit["flow"]
    url = API + "/v1/analytics/item-flow-stats?hero_ids=%d&min_matches=20&%s" % (hero_id, q)
    if locked:
        url += "&locked_item_ids=%s&locked_columns=%s" % (id_query([x[0] for x in locked]),
                                                         id_query([x[1] for x in locked]))
    flow = normalize_flow(get_json(url), a)
    flow["locked"] = [{"id": i, "column": col, "name": (a["items"].get(str(i)) or {}).get("name", "")}
                      for i, col in locked]
    c["stats"][key] = {"t": time.time(), "flow": flow}
    return flow


def wpa_for(c, a, hero_id, q):
    """WPA — вторичный сигнал. Берём интервал и объём выборки, а не только верхнюю строку."""
    key = "wpa:%d:%s" % (hero_id, q)
    hit = c["stats"].get(key)
    if hit and time.time() - hit.get("t", 0) < STATS_TTL:
        return hit["wpa"]
    rows = get_json(API + "/v1/analytics/item-wpa-stats?hero_ids=%d&bucket=hero&min_purchases=20&%s" % (hero_id, q))
    names = {str(k): v.get("name") for k, v in a["items"].items()}
    out = []
    for r in rows:
        name = names.get(str(r.get("item_id")))
        if not name:
            continue
        out.append({"id": r.get("item_id"), "name": name, "wpa": round(r.get("wpa") or 0, 2),
                    "low": round(r.get("wpa_low") or 0, 2), "high": round(r.get("wpa_high") or 0, 2),
                    "grade": r.get("grade") or "", "purchases": r.get("purchases") or 0,
                    "effective": round(r.get("effective_purchases") or 0, 2),
                    "hero_weight": round(r.get("hero_weight") or 0, 3)})
    out.sort(key=lambda x: -x["wpa"])
    c["stats"][key] = {"t": time.time(), "wpa": out}
    return out


def abilities_for(hero_name, band):
    """Порядок прокачки по реальным матчам. API не всегда отдаёт дерево, поэтому ошибки не фатальны."""
    with LOCK:
        c = cache()
        a = assets(c)
        hero_id = a["heroes"].get(norm(hero_name))
        if hero_id is None:
            raise ValueError("герой «%s» не найден" % hero_name)
        key = "ability:%s:%d" % (band, hero_id)
        hit = c["stats"].get(key)
        if hit and hit.get("v") == 1 and time.time() - hit.get("t", 0) < STATS_TTL:
            return hit
        q = band_query(band)
        err = ""
        tree, first = [], []
        try:
            raw = get_json(API + "/v1/analytics/ability-order-tree?hero_id=%d&min_matches=10&%s" % (hero_id, q))
            names = a.get("ability_names", {})
            for r in sorted(raw, key=lambda x: -(x.get("matches") or 0))[:60]:
                seq = []
                for aid in r.get("abilities") or []:
                    seq.append({"id": aid, "name": names.get(str(aid)) or ("Способность #%s" % aid)})
                tree.append({"abilities": seq, "matches": r.get("matches") or 0,
                             "wr": round(100.0 * (r.get("wins") or 0) / max(1, (r.get("wins") or 0) + (r.get("losses") or 0)), 1),
                             "time": int(r.get("avg_upgrade_time_s") or r.get("avg_upgrade_times_s") or 0)})
        except Exception as e:
            log("ability tree %s: %s" % (hero_name, traceback.format_exc()))
            err = explain(e)
        try:
            raw = get_json(API + "/v1/analytics/ability-max-first-stats?hero_id=%d&min_matches=10&%s" % (hero_id, q))
            names = a.get("ability_names", {})
            for r in sorted(raw, key=lambda x: -(x.get("matches") or 0))[:8]:
                aid = r.get("ability_id")
                first.append({"id": aid, "name": names.get(str(aid)) or ("Способность #%s" % aid if aid else "Не выбрана"),
                              "matches": r.get("matches") or 0,
                              "wr": round(100.0 * (r.get("wins") or 0) / max(1, (r.get("wins") or 0) + (r.get("losses") or 0)), 1)})
        except Exception as e:
            log("ability first %s: %s" % (hero_name, traceback.format_exc()))
            err = err or explain(e)
        out = {"v": 1, "t": time.time(), "hero": hero_name, "tree": tree, "max_first": first,
               "error": err}
        c["stats"][key] = out
        save(CACHE_FILE, c)
        return out


def curve_for(c, a, hero_id, q):
    key = "curve:%d:%s" % (hero_id, q)
    hit = c["stats"].get(key)
    if hit and time.time() - hit.get("t", 0) < STATS_TTL:
        return hit["curve"]
    rows = get_json(API + "/v1/analytics/player-performance-curve?hero_ids=%d&resolution=0&%s" % (hero_id, q))
    out = []
    for r in rows:
        t = r.get("game_time")
        if t is None:
            continue
        out.append({"t": float(t), "nw": r.get("net_worth_avg") or 0, "nw_std": r.get("net_worth_std") or 0,
                    "kills": r.get("kills_avg") or 0, "deaths": r.get("deaths_avg") or 0,
                    "damage": r.get("player_damage_avg") or 0, "damage_std": r.get("player_damage_std") or 0,
                    "samples": r.get("samples") or 0})
    out.sort(key=lambda x: x["t"])
    c["stats"][key] = {"t": time.time(), "curve": out}
    return out


def lane_for(payload):
    """Статистика реальной пары на линии. При малой выборке явно помечается как неточная."""
    with LOCK:
        c = cache()
        a = assets(c)
        me = a["heroes"].get(norm(payload.get("hero") or ""))
        if me is None:
            raise ValueError("выбери своего героя")
        ally = a["heroes"].get(norm(payload.get("lane_ally") or "")) if payload.get("lane_ally") else None
        if ally == me:
            ally = None
        enemies = []
        for name in payload.get("lane_foes") or []:
            eid = a["heroes"].get(norm(name or ""))
            if eid and eid != me and eid not in enemies:
                enemies.append(eid)
        if not enemies:
            for name in payload.get("foes") or []:
                eid = a["heroes"].get(norm(name or ""))
                if eid and eid != me and eid not in enemies:
                    enemies.append(eid)
                if len(enemies) >= 2:
                    break
        if not enemies:
            return {"rows": [], "error": "не выбраны враги на линии", "confidence": "low"}
        heroes = [me] + ([ally] if ally and ally != me else [])
        band = payload.get("band") if payload.get("band") in BANDS else config()["band"]
        q = band_query(band)
        key = "lane:%s:%s:%s:%s" % (band, id_query(sorted(heroes)), id_query(sorted(enemies)), q)
        hit = c["stats"].get(key)
        if hit and time.time() - hit.get("t", 0) < STATS_TTL:
            return hit["lane"]
        url = (API + "/v1/analytics/lane-matchup-stats?hero_ids=%s&enemy_hero_ids=%s"
               "&sample_time_s=540&min_matches=1&stats=net_worth,kills,deaths,player_damage&%s"
               % (id_query(heroes), id_query(enemies), q))
        raw = get_json(url)
        hero_names = {v: k for k, v in a["heroes"].items()}
        display = lambda hid: (a.get("hero_meta", {}).get(str(hid)) or {}).get("name") or hero_names.get(hid) or str(hid)
        rows, total_matches, total_samples = [], 0, 0
        for r in raw:
            n = r.get("matches_played") or 0
            sm = r.get("sample_matches") or 0
            if not n:
                continue
            total_matches += n
            total_samples += sm
            stats = {}
            for k, v in (r.get("stats") or {}).items():
                stats[k] = {"value": round(v.get("value") or 0, 1), "std": round(v.get("value_std") or 0, 1),
                            "diff": round(v.get("diff") or 0, 1), "diff_std": round(v.get("diff_std") or 0, 1)}
            rows.append({"ally": display(ally) if ally else "любой союзник",
                         "heroes": [display(x) for x in (r.get("hero_ids") or [])],
                         "enemies": [display(x) for x in (r.get("enemy_hero_ids") or [])],
                         "matches": n, "sample": sm, "wr": round(100.0 * (r.get("wins") or 0) / n, 1),
                         "net": round(r.get("net_worth_diff") or 0), "stats": stats})
        rows.sort(key=lambda x: -x["matches"])
        confidence = "high" if total_samples >= 200 else "mid" if total_samples >= 60 else "low"
        out = {"t": time.time(), "rows": rows, "matches": total_matches, "sample": total_samples,
               "confidence": confidence, "band": band,
               "note": "Линия 2 на 2: сравниваются пары героев, а не весь матч. "
                       + ("Выборка достаточная." if confidence == "high" else
                          "Выборка средняя: используй как подсказку." if confidence == "mid" else
                          "Выборка маленькая: не делай вывод только по ней.")}
        c["stats"][key] = {"t": time.time(), "lane": out}
        save(CACHE_FILE, c)
        return out


def flow_plan(payload):
    """Продолжение пути от уже купленных предметов.

    bought: [{"id": 123, "name": "...", "column": 0}, ...]. Колонка — стадия,
    в которой предмет был куплен: 0=0–9, 1=9–20, 2=20–30, 3=30+ минут."""
    with LOCK:
        c = cache()
        a = assets(c)
        hero_id = a["heroes"].get(norm(payload.get("hero") or ""))
        if hero_id is None:
            raise ValueError("выбери своего героя")
        by_name = {norm(v.get("name") or ""): int(k) for k, v in a["items"].items()}
        locked, seen = [], set()
        for raw in payload.get("bought") or []:
            if isinstance(raw, dict):
                iid, column = raw.get("id"), raw.get("column")
                if not iid:
                    iid = by_name.get(norm(raw.get("name") or ""))
            else:
                iid, column = by_name.get(norm(str(raw))), None
            try:
                iid, column = int(iid), int(column)
            except (TypeError, ValueError):
                continue
            if str(iid) not in a["items"] or not 0 <= column <= 3 or (iid, column) in seen:
                continue
            seen.add((iid, column))
            locked.append((iid, column))
        band = payload.get("band") if payload.get("band") in BANDS else config()["band"]
        q = band_query(band)
        flow = flow_for(c, a, hero_id, q, locked)
        save(CACHE_FILE, c)
        return {"hero": a["hero_meta"].get(str(hero_id), {}).get("name") or payload.get("hero"),
                "band": band, "flow": flow}


def nearest_curve(curve, seconds):
    if not curve:
        return None
    return min(curve, key=lambda x: abs((x.get("t") or 0) - seconds))


def match_report(payload):
    """Отчёт по завершённому матчу: покупки, души, урон, смерти и сравнение с высокими рангами."""
    mid = str(payload.get("match_id") or "").strip()
    if not mid.isdigit():
        raise ValueError("ID матча должен состоять из цифр")
    with LOCK:
        c = cache()
        a = assets(c)
    meta = get_json(API + "/v1/matches/%s/metadata" % mid)
    mi = meta.get("match_info") or meta
    players = mi.get("players") or []
    if not players:
        raise ValueError("в матче не найдены игроки")
    account = str(payload.get("account_id") or "").strip()
    player = None
    if account:
        player = next((p for p in players if str(p.get("account_id")) == account), None)
        if not player:
            raise ValueError("в этом матче нет игрока с таким account ID")
    else:
        hero_id = a["heroes"].get(norm(payload.get("hero") or ""))
        matches = [p for p in players if p.get("hero_id") == hero_id]
        if not matches:
            raise ValueError("твоего героя нет в этом матче: укажи account ID или выбери героя, за которого играл")
        if len(matches) > 1:
            raise ValueError("в матче несколько игроков на этом герое: укажи account ID")
        player = matches[0]
    hero_name = (a.get("hero_meta", {}).get(str(player.get("hero_id"))) or {}).get("name") or "герой"
    hero_names = {p.get("hero_id"): (a.get("hero_meta", {}).get(str(p.get("hero_id"))) or {}).get("name") or str(p.get("hero_id"))
                  for p in players}
    item_names = dict(a.get("all_names") or {})
    item_names.update({str(k): v.get("name") for k, v in a["items"].items()})
    ability_ids = set((a.get("ability_names") or {}).keys())

    def item_rows(items):
        out = []
        for x in sorted(items or [], key=lambda z: z.get("game_time_s") or 0):
            iid = x.get("item_id")
            if str(iid) in ability_ids:
                continue
            out.append({"id": iid, "name": item_names.get(str(iid)) or ("Предмет #%s" % iid),
                        "t": round(x.get("game_time_s") or 0), "sold": round(x.get("sold_time_s") or 0),
                        "upgrade": x.get("upgrade_id") or 0})
        return out

    duration = round(mi.get("duration_s") or 0)
    samples = sorted(player.get("stats") or [], key=lambda x: x.get("time_stamp_s") or 0)
    phases = []
    for name, label, start, end in (("lane", "Линия", 0, 540), ("mid", "Середина", 540, 1200),
                                     ("late", "Поздняя игра", 1200, 1800),
                                     ("final", "Финал", 1800, duration or 10 ** 9)):
        if start >= duration and duration:
            continue
        chunk = [s for s in samples if start <= (s.get("time_stamp_s") or 0) < (end if end != (duration or 10 ** 9) else end + 1)]
        snap = chunk[-1] if chunk else None
        buys = [x for x in item_rows(player.get("items")) if start <= x["t"] < (end if end != (duration or 10 ** 9) else end + 1)]
        deaths = [d for d in (player.get("death_details") or []) if start <= (d.get("game_time_s") or 0) < (end if end != (duration or 10 ** 9) else end + 1)]
        phases.append({"key": name, "label": label, "start": start, "end": min(end, duration or end),
                       "net_worth": round((snap or {}).get("net_worth") or 0), "damage": round((snap or {}).get("player_damage") or 0),
                       "kills": (snap or {}).get("kills") or 0, "deaths": (snap or {}).get("deaths") or 0,
                       "assists": (snap or {}).get("assists") or 0, "buys": buys,
                       "deaths_in_phase": len(deaths)})
    death_rows = []
    for d in sorted(player.get("death_details") or [], key=lambda x: x.get("game_time_s") or 0):
        slot = d.get("killer_player_slot")
        killer = next((p for p in players if p.get("player_slot") == slot), None)
        death_rows.append({"t": round(d.get("game_time_s") or 0), "killer": hero_names.get((killer or {}).get("hero_id"), "?"),
                           "killer_slot": slot})
    # Сравнение с кривой высокоранговых игроков на том же герое.
    band = payload.get("band") if payload.get("band") in BANDS else config()["band"]
    benchmark = []
    curve = []
    try:
        with LOCK:
            c2 = cache()
            curve = curve_for(c2, a, player.get("hero_id"), band_query(band))
            save(CACHE_FILE, c2)
    except Exception as e:
        log("match curve: %s" % traceback.format_exc())
    if curve:
        for ph in phases:
            if not ph["net_worth"] or ph["end"] <= 0:
                continue
            b = nearest_curve(curve, ph["end"])
            if b:
                benchmark.append({"phase": ph["label"], "time": ph["end"],
                                  "net_diff": round(ph["net_worth"] - b["nw"]),
                                  "damage_diff": round(ph["damage"] - b["damage"]),
                                  "curve_nw": round(b["nw"]), "curve_damage": round(b["damage"]),
                                  "samples": b["samples"]})
    recommendations = []
    lane_ph = next((x for x in phases if x["key"] == "lane"), None)
    mid_ph = next((x for x in phases if x["key"] == "mid"), None)
    if lane_ph and lane_ph["deaths_in_phase"] >= 2:
        recommendations.append("На линии было %d смертей: сначала бери 1–2 предмета на выживание и не дерись без выносливости." % lane_ph["deaths_in_phase"])
    if benchmark:
        b = benchmark[0]
        if b["net_diff"] < -700:
            recommendations.append("К этапу «%s» у тебя было на %s душ меньше среднего высокорангового игрока: чаще забирай волны и не теряй опыт." % (b["phase"].lower(), abs(b["net_diff"])))
        elif b["net_diff"] > 700:
            recommendations.append("К этапу «%s» у тебя было на %s душ больше среднего: используй преимущество для контроля карты, а не только фарма." % (b["phase"].lower(), b["net_diff"]))
        if b["damage_diff"] < -800:
            recommendations.append("Урон на этапе «%s» ниже высокоранговой кривой: проверь, не слишком ли много слотов ушло в чистую защиту." % b["phase"].lower())
    sold = [x for x in item_rows(player.get("items")) if x["sold"]]
    if sold:
        recommendations.append("Продано предметов: %d. Смотри, не продаёшь ли слишком рано предмет, который ещё работает." % len(sold))
    late_buys = [x for ph in phases for x in ph["buys"] if x["t"] >= 1800]
    if len(late_buys) >= 6:
        recommendations.append("После 30-й минуты куплено %d предметов: финальную пересборку лучше планировать раньше." % len(late_buys))
    players_out = [{"slot": p.get("player_slot"), "hero": hero_names.get(p.get("hero_id"), "?"),
                    "team": p.get("team"), "kills": p.get("kills") or 0, "deaths": p.get("deaths") or 0,
                    "assists": p.get("assists") or 0, "net": round(p.get("net_worth") or 0),
                    "lane": p.get("assigned_lane"), "items": item_rows(p.get("items"))} for p in players]
    return {"match_id": mid, "duration": duration, "mode": mi.get("match_mode") or mi.get("game_mode") or "",
            "winning_team": mi.get("winning_team"), "start_time": mi.get("start_time"),
            "hero": hero_name, "account_id": player.get("account_id"), "team": player.get("team"),
            "won": player.get("team") == mi.get("winning_team") if mi.get("winning_team") is not None else None,
            "kills": player.get("kills") or 0, "deaths": player.get("deaths") or 0,
            "assists": player.get("assists") or 0, "net_worth": round(player.get("net_worth") or 0),
            "lane": player.get("assigned_lane"), "items": item_rows(player.get("items")),
            "phases": phases, "death_rows": death_rows, "benchmark": benchmark,
            "recommendations": recommendations, "players": players_out,
            "confidence": "low" if not benchmark else ("mid" if sum(x["samples"] for x in benchmark) < 5000 else "high")}

# Эталонные билды про-игроков: проверяются и показываются всегда, даже если на выбранных
# рангах с ними сыграно мало матчей. Ключ: имя героя без пробелов, маленькими буквами.
REF_BUILDS = {
    "mina": [(283759, "oses"), (608425, "lordnm"), (844417, "lordnm"),
             (939230, "копия билда MikaelS"), (923608, "deadlocklabs")],
}
BUILD_MIN_MATCHES = 40   # меньше матчей с билдом на этих рангах: в список не попадает
BUILD_CANDIDATES = 15    # сколько самых играемых билдов загружать целиком
MIN_BUILD_ITEMS = 10     # билд с меньшим числом предметов считается незаконченным
PRIOR = 1000             # сглаживание винрейта билда к винрейту героя (в матчах)


def build_items(build, a):
    """Категории билда в порядке автора; предметы как в статистике (по имени)."""
    cats, seen = [], set()
    for cat in (build.get("details") or {}).get("mod_categories") or []:
        items = []
        for m in cat.get("mods") or []:
            meta = a["items"].get(str(m.get("ability_id")))
            if not meta:
                continue
            k = norm(meta["name"])
            if k in seen:
                continue
            seen.add(k)
            items.append([k, meta["name"], meta["t"], meta["c"], m.get("sell_priority") or 0])
        if items:
            cats.append({"n": (cat.get("name") or "").strip()[:60], "opt": bool(cat.get("optional")), "items": items})
    return cats, len(seen)


def fetch_build(c, bid):
    """Билд по ID (последняя версия). Кэшируется на STATS_TTL."""
    key = "build:%d" % bid
    hit = c["stats"].get(key)
    if hit and time.time() - hit.get("t", 0) < STATS_TTL:
        return hit["b"]
    rows = get_json(API + "/v1/builds?build_id=%d&only_latest=true" % bid)
    b = (rows[0].get("hero_build") if rows else None) or None
    c["stats"][key] = {"t": time.time(), "b": b}
    return b


def builds_for(c, a, hero_id, hero_name, q, hero_wr):
    """Билды, с которыми играют на этих рангах, с их винрейтом, плюс эталонные билды про-игроков.

    Винрейт билда сглажен к винрейту героя (PRIOR матчей), чтобы билд с 50 матчами
    и случайными 60% побед не обгонял билд с 3000 матчей."""
    rows = get_json(API + "/v1/analytics/hero-build-stats/%d?min_matches=%d&%s" % (hero_id, BUILD_MIN_MATCHES, q))
    stats = {r["hero_build_id"]: r for r in rows if r.get("hero_build_id")}
    refs = dict(REF_BUILDS.get(norm(hero_name), []))
    top = sorted(stats.values(), key=lambda r: -(r.get("matches") or 0))[:BUILD_CANDIDATES]
    ids = list(dict.fromkeys([r["hero_build_id"] for r in top] + list(refs)))
    out, base = [], (hero_wr or 47.0) / 100
    for bid in ids:
        try:
            b = fetch_build(c, bid)
        except Exception:
            log("build %s: %s" % (bid, traceback.format_exc()))
            continue
        if not b or b.get("hero_id") != hero_id:
            continue
        cats, n = build_items(b, a)
        if n < MIN_BUILD_ITEMS:
            continue
        r = stats.get(bid) or {}
        m, w = r.get("matches") or 0, r.get("wins") or 0
        adj = (w + PRIOR * base) / (m + PRIOR)
        out.append({"id": bid, "name": (b.get("name") or "").strip()[:80], "pro": refs.get(bid, ""),
                    "matches": m, "players": r.get("players") or 0,
                    "wr": round(100.0 * w / m, 1) if m else None,
                    "adj": round(100 * adj - 100 * base, 2),        # к винрейту героя, п.п., сглажено
                    "updated": b.get("last_updated_timestamp") or b.get("publish_timestamp") or 0,
                    "n": n, "cats": cats})
    out.sort(key=lambda x: -x["adj"])
    return out


def stats_for(hero_name, band):
    """Что реально покупают на этом герое на высоких рангах, когда, с каким винрейтом
    и как каждый предмет работает против каждого вражеского героя."""
    with LOCK:
        c = cache()
        key = "%s:%s" % (band, norm(hero_name))
        hit = c["stats"].get(key)
        if hit and hit.get("v") == 10 and time.time() - hit.get("t", 0) < STATS_TTL:
            return hit
        a = assets(c)
        hero_id = a["heroes"].get(norm(hero_name))
        if hero_id is None:
            raise ValueError("герой «%s» не найден в справочнике статистики" % hero_name)

        # Сначала матчи после последнего патча, если их мало, то за STATS_DAYS дней.
        # Если мало и так, то ранги ниже. Ранг важнее свежести, поэтому сначала расширяем время.
        patch_ts, patch_label = last_patch(c)
        windows = [patch_ts, None] if patch_ts > time.time() - STATS_DAYS * 86400 else [None]
        used, since, hs, me = band, None, None, {}
        done = False
        while not done:
            for since in windows:
                hs = hero_table(c, a, used, since)
                me = hs["heroes"].get(norm(hero_name), {})
                if me.get("matches", 0) >= MIN_HERO_MATCHES:
                    done = True
                    break
            if done or used not in FALLBACK:
                break
            used = FALLBACK[used]
        q = band_query(used, since)

        rows = get_json(API + "/v1/analytics/item-stats?hero_ids=%d&min_matches=1&%s" % (hero_id, q))
        hero_matches = me.get("matches") or max([rate(r)[1] for r in rows] or [0])
        # польза каждого предмета против покупок на тех же душах
        adj = wealth_adj(get_json(API + "/v1/analytics/item-stats?hero_ids=%d&bucket=%s&min_matches=1&%s" % (hero_id, NW_BUCKET, q)))
        items = {}
        for r in rows:
            meta = a["items"].get(str(r.get("item_id")))
            wr, n = rate(r)
            if not meta or not n:
                continue
            share = round(n / hero_matches, 3) if hero_matches else 0
            gain = adj.get(str(r["item_id"]), (0.0, 0))[0]
            items[norm(meta["name"])] = dict(
                meta, api_id=r.get("item_id"), wr=round(wr, 1), matches=n, delta=gain, adj=gain, share=share,
                score=round(100 * share + 10 * gain, 1),        # оценка: 100 x доля покупок + 10 x польза
                buy=int(r.get("avg_buy_time_s") or 0),   # среднее время покупки, секунды
                sold=round((r.get("sold") or 0) / n, 2), vs={})
        # Таблицу «предмет против конкретного врага» больше не грузим: проверка на двух половинах
        # периода показала, что на таких выборках это шум (знак эффекта совпадал в 50% случаев).
        vs_error = ""

        mu, mu_error = {}, ""
        try:
            mu = matchups(c, a, used, since, hero_id)
        except Exception as e:
            log("matchups %s: %s" % (hero_name, traceback.format_exc()))
            mu_error = "Матчапы: " + explain(e)
        rel = None
        try:
            rel = reliability(hero_id, used, since)
        except Exception as e:
            log("reliability %s: %s" % (hero_name, traceback.format_exc()))
            rel = {"level": "unknown", "r": None, "items": 0, "text": "самопроверка не удалась: " + explain(e)}

        # билды игроков из топа: отдельно, чтобы их ошибка не ломала статистику
        builds, builds_error = [], ""
        try:
            builds = builds_for(c, a, hero_id, hero_name, q, me.get("wr"))
        except Exception as e:
            log("builds %s: %s" % (hero_name, traceback.format_exc()))
            builds_error = "Билды высоких рангов: " + explain(e)

        # Последовательности покупок и WPA — отдельные сигналы. Если API временно
        # недоступен, основная статистика и билды всё равно должны отрисоваться.
        flow, flow_error, wpa, wpa_error = None, "", [], ""
        try:
            flow = flow_for(c, a, hero_id, q)
        except Exception as e:
            log("flow %s: %s" % (hero_name, traceback.format_exc()))
            flow_error = "Поток покупок: " + explain(e)
        try:
            wpa = wpa_for(c, a, hero_id, q)
        except Exception as e:
            log("wpa %s: %s" % (hero_name, traceback.format_exc()))
            wpa_error = "WPA: " + explain(e)
        hero_meta = dict(a.get("hero_meta", {}).get(str(hero_id)) or {})
        popular = hero_meta.get("popular") or {}

        _, _, label = band_info(used)
        out = {"v": 10, "matchups": mu, "matchups_error": mu_error, "reliability": rel,
               "formula": {"k": SMOOTH_K, "w_share": 100, "w_gain": 10}, "parts": a.get("parts", {}),
               "builds": builds, "builds_error": builds_error, "t": time.time(), "band": used, "label": label,
               "asked": band_info(band)[2], "fallback": used != band, "days": STATS_DAYS,
               "window": "patch" if since else "days", "patch": patch_label,
               "patch_tried": len(windows) > 1,
               "hero": me, "hero_id": hero_id, "hero_meta": hero_meta, "popular": popular,
               "heroes": hs["heroes"], "items": items, "vs_error": vs_error,
               "flow": flow, "flow_error": flow_error, "wpa": wpa, "wpa_error": wpa_error}
        c["stats"][key] = out
        save(CACHE_FILE, c)
        return out


# ---------- патчи ----------
def strip_html(s):
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", s or "")
    s = re.sub(r"\[/?[a-zA-Z*][^\]]*\]", " ", s)       # BBCode из Steam
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", s)).strip()


def iso_date(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, timezone.utc).strftime("%Y-%m-%d")
    try:
        return email.utils.parsedate_to_datetime(str(v)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        m = re.match(r"\d{4}-\d{2}-\d{2}", str(v))
        return m.group() if m else ""


def unix_time(v):
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(email.utils.parsedate_to_datetime(str(v)).timestamp())
    except (TypeError, ValueError):
        return 0


def patch_feed():
    """Свежие посты с изменениями игры: сначала Deadlock API, потом новости Steam."""
    out = []
    try:
        for p in get_json(API + "/v1/patches"):
            guid = p.get("guid")
            pid = (guid.get("text") if isinstance(guid, dict) else guid) or p.get("link") or p.get("title")
            out.append({"id": str(pid), "title": p.get("title") or "", "date": iso_date(p.get("pub_date")),
                        "ts": unix_time(p.get("pub_date")),
                        "link": p.get("link") or "", "text": strip_html(p.get("content_encoded") or p.get("content") or "")})
    except Exception:
        out = []
    if not out:
        for n in get_json(STEAM_NEWS).get("appnews", {}).get("newsitems", []):
            out.append({"id": str(n.get("gid")), "title": n.get("title") or "", "date": iso_date(n.get("date")),
                        "ts": unix_time(n.get("date")),
                        "link": n.get("url") or "", "text": strip_html(n.get("contents") or "")})
    return [p for p in out if p["date"] and len(p["text"]) > 200]


def ai_prompt(text, catalog):
    heroes = "\n".join("%s: %s; %s" % (h["id"], h["n"], h.get("p", "")) for h in catalog.get("heroes", []))
    items = "\n".join("%s: %s" % (i["id"], i["n"]) for i in catalog.get("items", []))
    return (
        "Ты разбираешь патч-ноуты игры Deadlock для помощника по билдам. Верни только JSON такого вида:\n"
        '{"heroes":{"<id героя>":[{"k":1,"t":"что изменили, с цифрами было → стало","so":"вывод для билда одной фразой или пустая строка"}]},'
        '"items":{"<id предмета>":{"k":-1,"t":"что изменили, с цифрами"}}}\n'
        "k: 1 усиление, -1 ослабление, 0 смешанное или нейтральное. На героя одна запись, самое важное в \"t\" до 250 символов. "
        "Используй только id из списков ниже. Героев и предметы, которых патч не трогал или которых нет в списках, пропусти. "
        "Пиши по-русски, названия способностей и предметов оставь на английском. Цифры бери только из текста патча, ничего не выдумывай. "
        "\"so\" пиши, только если изменение влияет на выбор предметов или прокачку для указанного пути билда. "
        "Исправления багов, косметику и изменения режима Street Brawl пропусти. "
        'Если изменений баланса нет, верни {"heroes":{},"items":{}}.\n\n'
        "Герои (id: имя; пути билда):\n" + heroes + "\n\nПредметы (id: имя):\n" + items
        + "\n\nТекст патча:\n" + text[:24000]
    )


def parse_json_reply(text):
    text = text or ""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("в ответе ИИ нет JSON")
    v = json.loads(text[a:b + 1])
    if not isinstance(v, dict):
        raise ValueError("в ответе ИИ нет JSON")
    return {"heroes": v.get("heroes") if isinstance(v.get("heroes"), dict) else {},
            "items": v.get("items") if isinstance(v.get("items"), dict) else {}}


def ask_ai(prompt, key):
    auth = {"Authorization": "Bearer " + key, "X-Title": "Deadlock Counterbuild"}
    try:
        r = get_json(OPENROUTER + "/chat/completions", headers=auth, timeout=120,
                     data={"model": AI_MODEL, "messages": [{"role": "user", "content": prompt}]})
        return parse_json_reply(r["choices"][0]["message"]["content"])
    except urllib.error.HTTPError as e:
        if e.code not in (400, 404):
            raise
    r = get_json(OPENROUTER + "/responses", headers=auth, timeout=120, data={"model": AI_MODEL, "input": prompt})
    parts = [p.get("text", "") for o in r.get("output", []) if o.get("type") == "message"
             for p in o.get("content", []) if p.get("type") == "output_text"]
    return parse_json_reply("".join(parts))


def update_patches():
    """Ищет патчи новее встроенных и разбирает их через бесплатную модель, если задан ключ."""
    errors = []
    with LOCK:
        c, key = cache(), config().get("key", "")
    try:
        feed = patch_feed()
    except Exception as e:
        return ["Патчи: " + explain(e)]
    known = {p["id"]: p for p in c["patches"]}
    fresh = sorted((p for p in feed if p["date"] > BUILTIN_UNTIL), key=lambda p: p["date"])
    used = 0
    for p in fresh:
        old = known.get(p["id"])
        if old and (old.get("ai") or not key):
            continue
        entry = {"id": p["id"], "date": p["date"], "ts": p.get("ts") or 0, "label": p["date"][8:10] + "." + p["date"][5:7],
                 "title": p["title"][:200], "link": p["link"], "ai": False, "heroes": {}, "items": {}}
        if key and c["catalog"].get("heroes") and used < MAX_AI_PATCHES:
            used += 1
            set_status(msg="ИИ разбирает патч от " + entry["label"])
            try:
                entry.update(ask_ai(ai_prompt(p["text"], c["catalog"]), key))
                entry["ai"] = True
            except Exception as e:
                errors.append("Разбор патча %s: %s" % (entry["label"], explain(e)))
        known[p["id"]] = entry
    with LOCK:
        c = cache()
        c["patches"] = sorted(known.values(), key=lambda p: p["date"])[-12:]
        save(CACHE_FILE, c)
    return errors


# ---------- данные героев и предметов (data.json на GitHub) ----------
TABS = {"weapon": "w", "vitality": "v", "spirit": "s"}
PRICES = {800: 1, 1600: 2, 3200: 3, 6400: 4}
DAMAGE = ("gun", "spirit", "melee")
THREATS = ("heal", "cc", "mob", "fly", "chan", "lock", "melee", "tank", "dot", "burst", "allin", "parry")
PHASE_KEYS = ("lane", "mid", "late")
ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
GAME = {"loaded": False, "source": "builtin", "version": "", "error": "", "data": None}


class DataError(ValueError):
    pass


def _need(cond, where, what):
    if not cond:
        raise DataError("%s: %s" % (where, what))


def _text(v, where, field, required=True, limit=600):
    if v is None and not required:
        return ""
    _need(isinstance(v, str) and (v.strip() or not required), where, "поле \"%s\" должно быть текстом в кавычках" % field)
    return v.strip()[:limit]


def _level(v, where, field, lo=0, hi=3):
    _need(isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi, where,
          "поле \"%s\" должно быть числом от %d до %d" % (field, lo, hi))
    return v


def convert_game_data(raw):
    """Проверяет data.json и переводит его в формат интерфейса. Ошибки называют место в файле."""
    _need(isinstance(raw, dict), "файл", "должен начинаться с { и заканчиваться }")
    version = _text(raw.get("version"), "файл", "version", limit=40)

    items_raw = raw.get("items")
    _need(isinstance(items_raw, dict) and items_raw, "файл", "нет раздела \"items\" с предметами")
    items = {}
    for iid, it in items_raw.items():
        where = "предмет \"%s\"" % iid
        _need(ID_RE.match(iid), where, "id может содержать только маленькие латинские буквы, цифры и _")
        _need(isinstance(it, dict), where, "описание предмета должно быть в { }")
        _need(it.get("tab") in TABS, where, "поле \"tab\" должно быть weapon, vitality или spirit")
        _need(it.get("price") in PRICES, where, "поле \"price\" должно быть 800, 1600, 3200 или 6400")
        _need(isinstance(it.get("active", False), bool), where, "поле \"active\" должно быть true или false")
        out = {"n": _text(it.get("name"), where, "name", limit=60), "c": TABS[it["tab"]], "t": PRICES[it["price"]]}
        if it.get("active"):
            out["a"] = 1
        desc = _text(it.get("desc"), where, "desc", required=False)
        if desc:
            out["d"] = desc
        items[iid] = out

    def known_items(lst, where, field):
        _need(isinstance(lst, list), where, "поле \"%s\" должно быть списком в [ ]" % field)
        for x in lst:
            _need(isinstance(x, str) and x in items, where,
                  "в \"%s\" предмет \"%s\" не найден в разделе items" % (field, x))
        return list(lst)

    heroes_raw = raw.get("heroes")
    _need(isinstance(heroes_raw, list) and heroes_raw, "файл", "нет раздела \"heroes\" с героями")
    heroes, seen = [], set()
    for n, h in enumerate(heroes_raw, 1):
        _need(isinstance(h, dict), "герой №%d" % n, "описание героя должно быть в { }")
        hid = h.get("id")
        where = "герой \"%s\"" % (hid if isinstance(hid, str) else "№%d" % n)
        _need(isinstance(hid, str) and ID_RE.match(hid), where, "id может содержать только маленькие латинские буквы, цифры и _")
        _need(hid not in seen, where, "такой id уже есть у другого героя")
        seen.add(hid)
        out = {"id": hid, "n": _text(h.get("name"), where, "name", limit=40),
               "g": _level(h.get("gun"), where, "gun"), "s": _level(h.get("spirit"), where, "spirit")}
        threats = h.get("threats", {})
        _need(isinstance(threats, dict), where, "поле \"threats\" должно быть в { }")
        for k, v in threats.items():
            _need(k in THREATS, where, "в \"threats\" неизвестная угроза \"%s\"" % k)
            if _level(v, where, "threats." + k):
                out[k] = v
        paths = h.get("paths")
        _need(isinstance(paths, list) and paths, where, "нужен хотя бы один путь в \"paths\"")
        out["ps"] = []
        for m, p in enumerate(paths, 1):
            pw = "%s, путь %d" % (where, m)
            _need(isinstance(p, dict), pw, "путь должен быть в { }")
            _need(p.get("damage") in DAMAGE, pw, "поле \"damage\" должно быть gun, spirit или melee")
            core = known_items(p.get("core"), pw, "core")
            _need(core, pw, "в \"core\" нужен хотя бы один предмет")
            ps = {"n": _text(p.get("name"), pw, "name", limit=40), "k": _text(p.get("source"), pw, "source", limit=200),
                  "d": p["damage"], "c": core}
            note = _text(p.get("note"), pw, "note", required=False)
            if note:
                ps["r"] = note
            out["ps"].append(ps)
        heroes.append(out)

    filler = raw.get("filler")
    _need(isinstance(filler, dict), "файл", "нет раздела \"filler\"")
    base = {}
    for d in DAMAGE:
        f = filler.get(d)
        _need(isinstance(f, dict), "filler", "нет раздела \"%s\"" % d)
        base[d] = {ph: known_items(f.get(ph), "filler.%s" % d, ph) for ph in PHASE_KEYS}

    hp = raw.get("hero_patches", {})
    _need(isinstance(hp, dict), "файл", "раздел \"hero_patches\" должен быть в { }")
    patches = {}
    for hid, lst in hp.items():
        where = "hero_patches \"%s\"" % hid
        _need(hid in seen, where, "нет героя с таким id")
        _need(isinstance(lst, list), where, "изменения героя должны быть списком в [ ]")
        patches[hid] = []
        for e in lst:
            _need(isinstance(e, dict), where, "каждое изменение должно быть в { }")
            patches[hid].append([_text(e.get("date"), where, "date", limit=20), _level(e.get("change"), where, "change", -1, 1),
                                 _text(e.get("text"), where, "text"), _text(e.get("build"), where, "build", required=False)])

    ip = raw.get("item_patches", {})
    _need(isinstance(ip, dict), "файл", "раздел \"item_patches\" должен быть в { }")
    item_patches = {}
    for iid, e in ip.items():
        where = "item_patches \"%s\"" % iid
        _need(iid in items, where, "нет предмета с таким id")
        _need(isinstance(e, dict), where, "изменение должно быть в { }")
        item_patches[iid] = [_level(e.get("change"), where, "change", -1, 1), _text(e.get("text"), where, "text")]

    return {"version": version, "H": heroes, "I": items, "BASE": base, "P": patches, "PI": item_patches}


def parse_game_data(text):
    try:
        raw = json.loads(text)
    except ValueError as e:
        line = getattr(e, "lineno", None)
        where = "строка %d, символ %d" % (line, e.colno) if line else "начало файла"
        raise DataError("ошибка в записи (%s): проверь запятые, кавычки и скобки рядом с этим местом" % where)
    return convert_game_data(raw)


def refresh_game_data():
    """Скачивает data.json. При ошибке берёт последнюю рабочую копию, иначе встроенные данные."""
    copy_path = os.path.join(DATA, "data.json")
    error = ""
    try:
        text = http(GAME_DATA_URL + "?t=%d" % int(time.time()), timeout=15)
        data = parse_game_data(text)
        os.makedirs(DATA, exist_ok=True)
        with open(copy_path, "w", encoding="utf-8") as f:
            f.write(text)
        with LOCK:
            GAME.update(loaded=True, source="github", version=data["version"], error="", data=data)
        return
    except DataError as e:
        error = "data.json на GitHub с ошибкой, " + str(e)
    except urllib.error.HTTPError as e:
        error = ("в репозитории %s нет файла data.json" % GAME_DATA_REPO) if e.code == 404 else "GitHub: " + explain(e)
    except Exception as e:
        error = "GitHub: " + explain(e)
    log("game data: " + error)
    try:
        with open(copy_path, "r", encoding="utf-8") as f:
            data = parse_game_data(f.read())
        with LOCK:
            GAME.update(loaded=True, source="copy", version=data["version"], error=error, data=data)
        return
    except (OSError, DataError):
        pass
    with LOCK:
        GAME.update(loaded=True, source="builtin", version="", error=error, data=None)


def game_data():
    with LOCK:
        loaded = GAME["loaded"]
    if not loaded:
        refresh_game_data()
    with LOCK:
        return dict(GAME)


def set_status(**kw):
    with LOCK:
        STATUS.update(kw)


def run_update():
    with LOCK:
        if STATUS["busy"]:
            return
        STATUS.update(busy=True, msg="Проверяю новые патчи", errors=[])
    errors = []
    try:
        set_status(msg="Проверяю данные героев на GitHub")
        refresh_game_data()
        set_status(msg="Проверяю новые патчи")
        errors += update_patches()
        with LOCK:
            c = cache()
            c["stats"] = {}          # статистика подтянется заново при выборе героя
            try:
                c["assets"] = {}
                assets(c)
            except Exception as e:
                errors.append("Справочник предметов: " + explain(e))
            save(CACHE_FILE, c)
    except Exception:
        log("update: " + traceback.format_exc())
        errors.append("Обновление прервано, подробности в log.txt")
    finally:
        for e in errors:
            log("update: " + e)
        set_status(busy=False, msg="", last_update=time.time(), next_update=time.time() + AUTO_UPDATE, errors=errors)


def auto_update():
    """Пока программа открыта, раз в AUTO_UPDATE заново проверяет патчи и статистику."""
    while True:
        time.sleep(60)
        with LOCK:
            due = STATUS["next_update"] and time.time() >= STATUS["next_update"] and not STATUS["busy"]
        if due:
            run_update()


def version_key(value):
    """Сравнивает теги вида v2.1.0 и 2.1 без строкового сюрприза 2.10 < 2.9."""
    parts = [int(x) for x in re.findall(r"\d+", str(value or ""))[:4]]
    return tuple(parts + [0] * (4 - len(parts)))


def release_info(force=False):
    """Последний обычный релиз MetaLock на GitHub и заметки к нему."""
    now = time.time()
    with LOCK:
        saved = cache().get("release") or {}
    if saved and not force and now - saved.get("checked", 0) < RELEASE_TTL:
        return saved

    info = {"current": APP_VERSION, "latest": "", "has_update": False, "url": "",
            "name": "", "published": "", "notes": "", "checked": int(now), "error": ""}
    try:
        rel = get_json(RELEASES_API, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }, timeout=15)
        tag = str(rel.get("tag_name") or "").strip()
        info.update({
            "latest": tag,
            "url": str(rel.get("html_url") or ""),
            "name": str(rel.get("name") or tag),
            "published": str(rel.get("published_at") or ""),
            "notes": str(rel.get("body") or "")[:6000],
            "has_update": bool(tag) and version_key(tag) > version_key(APP_VERSION),
        })
    except urllib.error.HTTPError as e:
        if e.code == 404:
            info["error"] = "Релизы ещё не опубликованы на GitHub."
        elif e.code == 403:
            info["error"] = "GitHub временно ограничил проверку. Попробуй позже."
        else:
            info["error"] = "GitHub ответил ошибкой %d." % e.code
    except Exception as e:
        info["error"] = explain(e)
        log("release: " + traceback.format_exc())

    with LOCK:
        c = cache()
        c["release"] = info
        save(CACHE_FILE, c)
    return info


def state():
    with LOCK:
        cfg, c = config(), cache()
        return {"status": dict(STATUS), "band": cfg["band"], "hasKey": bool(cfg.get("key")),
                "bands": {k: v[2] for k, v in BANDS.items()},
                "patches": c["patches"], "days": STATS_DAYS,
                "version": APP_VERSION, "repo": GAME_DATA_REPO}


# ---------- сервер для окна ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, value, code=200, ctype="application/json; charset=utf-8"):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except ValueError:
            return {}

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/":
            with open(os.path.join(BASE, "ui.html"), "rb") as f:
                return self.send(f.read(), ctype="text/html; charset=utf-8")
        if url.path == "/api/state":
            LAST_PING[0] = time.time()
            return self.send(state())
        if url.path == "/api/data":
            return self.send(game_data())
        if url.path == "/api/release":
            force = (q.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
            try:
                return self.send(release_info(force))
            except Exception as e:
                log("release route: " + traceback.format_exc())
                return self.send({"current": APP_VERSION, "latest": "", "has_update": False,
                                  "error": explain(e), "checked": int(time.time())})
        if url.path == "/api/ping":
            LAST_PING[0] = time.time()
            return self.send({"ok": True})
        if url.path == "/api/stats":
            hero = (q.get("hero") or [""])[0]
            try:
                return self.send(stats_for(hero, config()["band"]))
            except ValueError as e:
                return self.send({"error": str(e)})
            except Exception as e:
                log("stats %s: %s" % (hero, traceback.format_exc()))
                return self.send({"error": "Статистика: " + explain(e)})
        if url.path == "/api/abilities":
            hero = (q.get("hero") or [""])[0]
            try:
                return self.send(abilities_for(hero, config()["band"]))
            except ValueError as e:
                return self.send({"error": str(e)})
            except Exception as e:
                log("abilities %s: %s" % (hero, traceback.format_exc()))
                return self.send({"error": "Прокачка: " + explain(e)})
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        if self.headers.get("Origin") and urllib.parse.urlparse(self.headers["Origin"]).hostname not in ("127.0.0.1", "localhost"):
            return self.send({"error": "forbidden"}, 403)
        data = self.body()
        if self.path == "/api/settings":
            with LOCK:
                cfg = config()
                if data.get("band") in BANDS:
                    cfg["band"] = data["band"]
                if "key" in data:
                    cfg["key"] = str(data["key"]).strip()[:300]
                save(CONFIG_FILE, cfg)
            return self.send(state())
        if self.path == "/api/update":
            if isinstance(data.get("catalog"), dict):
                with LOCK:
                    c = cache()
                    c["catalog"] = data["catalog"]
                    save(CACHE_FILE, c)
            threading.Thread(target=run_update, daemon=True).start()
            return self.send({"ok": True})
        if self.path == "/api/flow":
            try:
                return self.send(flow_plan(data))
            except ValueError as e:
                return self.send({"error": str(e)})
            except Exception as e:
                log("flow: %s" % traceback.format_exc())
                return self.send({"error": "Поток покупок: " + explain(e)})
        if self.path == "/api/lane":
            try:
                return self.send(lane_for(data))
            except ValueError as e:
                return self.send({"error": str(e)})
            except Exception as e:
                log("lane: %s" % traceback.format_exc())
                return self.send({"error": "Линия: " + explain(e)})
        if self.path == "/api/match":
            try:
                return self.send(match_report(data))
            except ValueError as e:
                return self.send({"error": str(e)})
            except Exception as e:
                log("match: %s" % traceback.format_exc())
                return self.send({"error": "Разбор матча: " + explain(e)})
        self.send({"error": "not found"}, 404)


def serve(port=8765):
    for p in (port, 0):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def say(text):
    # у собранной программы без консоли sys.stdout равен None
    if sys.stdout:
        try:
            print(text)
        except (OSError, ValueError):
            pass


def browser_mode(url):
    """Запасной режим: интерфейс во вкладке браузера. Выходит сам, когда вкладку закрыли."""
    say("Открываю интерфейс в браузере: " + url)
    say("Программа закроется сама через несколько минут после того, как закроешь вкладку.")
    LAST_PING[0] = time.time()
    webbrowser.open(url)
    try:
        while time.time() - LAST_PING[0] < IDLE_EXIT:
            time.sleep(10)
    except KeyboardInterrupt:
        pass


def main():
    migrate_old_data()
    try:
        srv = serve()
    except Exception:
        log("start: " + traceback.format_exc())
        raise
    threading.Thread(target=auto_update, daemon=True).start()
    url = "http://127.0.0.1:%d/" % srv.server_address[1]
    try:
        import webview  # пакет pywebview: отдельное окно
        webview.create_window("Deadlock Контрбилд", url, width=1240, height=860, min_size=(420, 600))
        webview.start()
    except Exception:
        # pywebview не установлен или в Windows нет компонента WebView2
        log("window: " + traceback.format_exc())
        browser_mode(url)
    srv.shutdown()


if __name__ == "__main__":
    main()
