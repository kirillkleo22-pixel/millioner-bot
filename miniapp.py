# -*- coding: utf-8 -*-
"""Telegram Mini App рынка: HTTP-сервер + API внутри процесса бота."""
import hashlib
import hmac
import io
import json
import math
import os
import random
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

botmod = None
_LOCK = threading.RLock()
_SERVER = None
_TRY_CACHE = OrderedDict()
_TRY_CACHE_LIMIT = 24
_AVATAR_CACHE = OrderedDict()
_AVATAR_MISS = {}
_AVATAR_LOCK = threading.Lock()
_AVATAR_CACHE_LIMIT = 300
_AVATAR_CACHE_TTL = 6 * 3600
_AVATAR_MISS_TTL = 300
_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "miniapp.html")
_BANK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "bank.html")
_CRASH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "crash.html")

CATEGORIES = [
    ("normal", "Обычные скины", "👕"),
    ("custom", "Кастом скины", "🧥"),
    ("npet", "Обычные петы", "🐾"),
    ("pet", "Кастом петы", "🐾"),
    ("house", "Дома", "🏠"),
]
CATEGORY_KEYS = tuple(k for k, _, _ in CATEGORIES)
KOPILKA_MAX = 3
KOPILKA_WEEK_SECONDS = 7 * 24 * 60 * 60
KOPILKA_WEEK_PERCENT = 5
KOPILKA_MAX_TARGET = 30 * 10 ** 12
CONFIRM_SHARE = 0.2


class ApiError(Exception):
    def __init__(self, status, message, code="error"):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = str(code)


class _DictNamespace(object):
    def __init__(self, data):
        self._data = data

    def __getattr__(self, name):
        try:
            return self._data[name]
        except KeyError:
            raise AttributeError(name)


def init(mod):
    global botmod, _LOCK
    if isinstance(mod, dict):
        lock = mod.get("BOT_DATA_LOCK")
        mod = _DictNamespace(mod)
    else:
        lock = getattr(mod, "BOT_DATA_LOCK", None)
    botmod = mod
    if lock is not None:
        _LOCK = lock


def public_url():
    raw = (os.environ.get("MINIAPP_URL") or os.environ.get("DOMAIN") or "")
    raw = raw.strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw.rstrip("/")


def _bank_sig(uid):
    secret = str(getattr(botmod, "TOKEN", "") or "")
    return hmac.new(
        secret.encode("utf-8"),
        ("bank:{}".format(int(uid))).encode("utf-8"),
        hashlib.sha256).hexdigest()


def bank_url(uid=None):
    base = public_url()
    if not base:
        return ""
    url = base.rstrip("/") + "/bank"
    if uid is None:
        return url
    try:
        uid = int(uid)
        if not str(getattr(botmod, "TOKEN", "") or ""):
            return url
        return "{}?uid={}&sig={}".format(url, uid, _bank_sig(uid))
    except Exception:
        return url


def crash_url(uid=None):
    base = public_url()
    if not base:
        return ""
    url = base.rstrip("/") + "/beta"
    if uid is None:
        return url
    try:
        uid = int(uid)
        if not str(getattr(botmod, "TOKEN", "") or ""):
            return url
        return "{}?uid={}&sig={}".format(url, uid, _bank_sig(uid))
    except Exception:
        return url


def _normalize_kind(kind):
    if kind in CATEGORY_KEYS:
        return kind
    return "normal"


def _user_from_init_data(raw):
    m = botmod
    if not raw:
        return None
    try:
        pairs = urllib.parse.parse_qs(raw, keep_blank_values=True)
    except Exception:
        return None
    received = (pairs.get("hash") or [""])[0]
    if not received:
        return None
    parts = []
    for key in sorted(pairs):
        if key == "hash":
            continue
        parts.append("{}={}".format(key, pairs[key][0]))
    check = "\n".join(parts)
    secret = hmac.new(b"WebAppData", m.TOKEN.encode("utf-8"),
                      hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    try:
        max_age = int(os.environ.get("MINIAPP_INIT_MAX_AGE", "604800"))
    except Exception:
        max_age = 604800
    try:
        auth_date = int((pairs.get("auth_date") or ["0"])[0])
    except Exception:
        auth_date = 0
    if auth_date and max_age > 0 and time.time() - auth_date > max_age:
        return None
    try:
        user = json.loads((pairs.get("user") or ["{}"])[0])
    except Exception:
        return None
    if not isinstance(user, dict) or not user.get("id"):
        return None
    return user


def _item_info(code):
    m = botmod
    code = str(code or "")
    house = m.resale_house(code)
    if house is not None:
        return {"name": house.get("name", code), "emoji": "🏠",
                "stat_label": "", "stat": None, "type": "house"}
    pet = m.pet_by_code(code)
    if pet is not None:
        return {"name": pet.get("name", code),
                "emoji": pet.get("emoji", ""),
                "stat_label": "🗡 Атака",
                "stat": int(pet.get("attack", 0) or 0),
                "type": "pet"}
    skin = m.skin_by_code(code)
    if skin is not None:
        return {"name": skin.get("name", code),
                "emoji": skin.get("emoji", ""),
                "stat_label": "🛡 Защита",
                "stat": int(m.skin_defence(code) or 0),
                "type": "skin"}
    return {"name": code, "emoji": "", "stat_label": "", "stat": None,
            "type": "item"}


def _lot_json(lot, uid):
    m = botmod
    code = str(lot.get("code") or "")
    info = _item_info(code)
    seller = int(lot.get("seller") or 0)
    price = int(lot.get("price", 0) or 0)
    return {
        "id": int(lot.get("id") or 0),
        "code": code,
        "kind": m.resale_section_kind(code),
        "name": info["name"],
        "emoji": info["emoji"],
        "stat_label": info["stat_label"],
        "stat": info["stat"],
        "price": price,
        "price_text": m.dotted(price),
        "seller_id": seller,
        "seller_name": ("БОТ Миллионер" if not seller
                        else str(m.names.get(seller) or "Игрок")),
        "seller_username": (str(m.usernames.get(seller) or "")
                            .strip().lstrip("@") if seller else ""),
        "own": seller == int(uid),
        "image_url": "/api/img/item/{}".format(
            urllib.parse.quote(code, safe="")),
        "try_url": "/api/img/try/{}".format(int(lot.get("id") or 0)),
    }


def _sellable_json(uid, kind):
    m = botmod
    uid = int(uid)
    kind = _normalize_kind(kind)
    found = []
    seen = set()

    def add(code):
        code = str(code or "")
        if not code or code in seen:
            return
        if m.my_lot_of(uid, code):
            return
        info = _item_info(code)
        if info.get("type") == "item" and not info.get("name"):
            return
        seen.add(code)
        prices = [int(lot.get("price", 0) or 0)
                  for lot in m.resale
                  if str(lot.get("code") or "") == code
                  and int(lot.get("price", 0) or 0) > 0]
        market_min = min(prices) if prices else None
        market_avg = int(sum(prices) / len(prices)) if prices else None
        if kind == "house":
            worn = (code == "xmas" and m.bg_now_code(uid) == "xmas")
            worn = worn or str(m.house_owned.get(uid) or "") == code
        elif kind in ("pet", "npet"):
            worn = any(str(p.get("code")) == code for p in m.player_pets(uid))
        else:
            worn = str(m.skin_now.get(uid) or "") == code
        found.append({
            "code": code,
            "name": info["name"],
            "emoji": info["emoji"],
            "stat_label": info["stat_label"],
            "stat": info["stat"],
            "image_url": "/api/img/item/{}".format(
                urllib.parse.quote(code, safe="")),
            "worn": bool(worn),
            "market_min": market_min,
            "market_min_text": (m.dotted(market_min)
                                if market_min is not None else ""),
            "market_avg": market_avg,
            "market_avg_text": (m.dotted(market_avg)
                                if market_avg is not None else ""),
            "market_count": len(prices),
        })

    if kind == "house":
        opts = []
        for hcode in m.house_real_list(uid):
            hcode = str(hcode)
            if (hcode != "xmas" and m.resale_house(hcode)
                    and m.house_market_sellable(hcode)
                    and not m.my_lot_of(uid, hcode)
                    and hcode not in opts):
                opts.append(hcode)
        if (not m.house_is_tenant(uid)
                and "bgxmas" in [str(c) for c in m.bg_owned_list(uid)]
                and "xmas" not in opts and not m.my_lot_of(uid, "xmas")):
            opts.append("xmas")
        for code in opts:
            add(code)
        return found

    if kind in ("pet", "npet"):
        want_shop = (kind == "npet")
        all_pets = list(m.pet_list(uid)) + [
            str(c) for c in m.wardrobe.get(uid, [])
            if str(c) and m.pet_by_code(str(c))
            and str(c) not in m.pet_list(uid)]
        for pcode in all_pets:
            pet = m.pet_by_code(pcode)
            if pet is None or m.my_lot_of(uid, pcode):
                continue
            is_shop = bool(pet.get("shop")) and not pet.get("custom_resale")
            if is_shop == want_shop:
                add(pcode)
        return found

    all_skins = list(m.owned_skins(uid)) + [
        str(c) for c in m.wardrobe.get(uid, [])
        if str(c) and m.skin_by_code(str(c))
        and str(c) not in m.owned_skins(uid)]
    if kind == "custom":
        for code in all_skins:
            if (m.is_custom_skin(code)
                    and code not in m.XMAS_NORMAL_MARKET_CODES
                    and not m.my_lot_of(uid, code)):
                add(code)
    elif kind == "normal":
        for code in all_skins:
            if ((not m.is_custom_skin(code)
                 or code in m.XMAS_NORMAL_MARKET_CODES)
                    and not m.my_lot_of(uid, code)):
                add(code)
    return found


def _user_json(uid):
    m = botmod
    return {
        "id": int(uid),
        "name": str(m.names.get(uid) or "Игрок"),
        "balance": int(m.balances.get(uid, 0) or 0),
        "balance_text": m.dotted(int(m.balances.get(uid, 0) or 0)),
    }


def _auth(header_value, hint=None):
    m = botmod
    user = _user_from_init_data(header_value)
    if user is None:
        raise ApiError(401, hint or "Открой рынок заново через кнопку «Рынок» в магазине.", "unauthorized")
    uid = int(user["id"])
    if uid not in m.names:
        raise ApiError(403, "Сначала напиши имя в лс бота.", "not_registered")
    return uid


def _auth_bank(handler, hint=None):
    m = botmod
    hint = hint or "Открой банк заново через кнопку «Банк» в меню бота (если не открывается — отправь /m)."
    raw_init = handler.header("X-Telegram-Init-Data")
    if raw_init:
        try:
            return _auth(raw_init, hint)
        except ApiError as err:
            if err.status == 403:
                raise
    raw_uid = str(handler.header("X-Bank-Uid") or "").strip()
    sig = str(handler.header("X-Bank-Sig") or "").strip()
    if raw_uid and sig:
        try:
            uid = int(raw_uid)
        except Exception:
            uid = 0
        if uid > 0 and str(getattr(m, "TOKEN", "") or "") and hmac.compare_digest(
                _bank_sig(uid), sig):
            if uid not in m.names:
                raise ApiError(403, "Сначала напиши имя в лс бота.", "not_registered")
            return uid
    raise ApiError(401, hint, "unauthorized")


def _auth_crash(handler, hint=None):
    hint = hint or "Открой ракетку заново через кнопку «🚀 Ракетка» в казино в личных сообщениях."
    raw_init = handler.header("X-Telegram-Init-Data")
    if raw_init:
        try:
            pairs = urllib.parse.parse_qs(raw_init, keep_blank_values=True)
            chat_type = str((pairs.get("chat_type") or [""])[0]).lower()
        except Exception:
            chat_type = ""
        if chat_type in ("group", "supergroup", "channel"):
            raise ApiError(403, "Ракетка доступна только в личных сообщениях бота.", "dm_only")
    return _auth_bank(handler, hint)


def _bank_kopilka_tick(uid):
    m = botmod
    items = (getattr(m, "kopilkas", None) or {}).get(uid) or []
    if not items:
        return
    now = time.time()
    changed = False
    for item in items:
        try:
            target = int(item.get("target", 0) or 0)
            saved = int(item.get("saved", 0) or 0)
            last = float(item.get("last_ts", 0) or 0)
            if last <= 0:
                last = now
                item["last_ts"] = now
                changed = True
            if saved > 0 and saved < target and now - last >= KOPILKA_WEEK_SECONDS:
                weeks = int((now - last) // KOPILKA_WEEK_SECONDS)
                gain = saved * weeks * KOPILKA_WEEK_PERCENT // 100
                if gain > 0:
                    saved = min(target, saved + gain)
                    item["saved"] = saved
                    item["last_ts"] = last + weeks * KOPILKA_WEEK_SECONDS
                    changed = True
            done = target > 0 and saved >= target
            if bool(item.get("done", False)) != done:
                item["done"] = done
                changed = True
        except Exception:
            continue
    if changed:
        try:
            m.save_data()
        except Exception:
            pass


def _bank_kopilka_items(uid):
    m = botmod
    items = (getattr(m, "kopilkas", None) or {}).get(uid) or []
    now = time.time()
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        target = max(0, int(item.get("target", 0) or 0))
        saved = max(0, int(item.get("saved", 0) or 0))
        done = target > 0 and saved >= target
        created = float(item.get("created", 0) or 0)
        progress = min(100, saved * 100 // target) if target > 0 else 0
        result.append({
            "id": int(item.get("id", 0) or 0),
            "title": str(item.get("title") or "Цель"),
            "target": target,
            "target_text": m.dotted(target),
            "saved": saved,
            "saved_text": m.dotted(saved),
            "left": max(0, target - saved),
            "left_text": m.dotted(max(0, target - saved)),
            "progress": progress,
            "created_text": time.strftime(
                "%d.%m.%Y", time.localtime(created or now)),
            "done": done,
            "can_put": not done,
        })
    return result


def _bank_total_capital(uid, balance=None, account=None, coins=None, price=None):
    m = botmod
    if balance is None:
        balance = int(m.balances.get(uid, 0) or 0)
    if account is None:
        account = int(m.accounts.get(uid, 0) or 0)
    if coins is None:
        coins = int(m.mlk_short(uid) or 0)
    if price is None:
        price = int(m.mlk_price or 0)
    total = int(balance) + int(account) + int(coins) * int(price)
    for item in ((getattr(m, "kopilkas", None) or {}).get(uid) or []):
        if isinstance(item, dict):
            total += int(item.get("saved", 0) or 0)
    return max(0, total)


def _bank_confirm_needed(amount, total):
    return amount > 0 and total > 0 and amount > total * CONFIRM_SHARE


def _bank_need_confirm(title, text):
    return {"ok": True, "need_confirm": True,
            "title": title, "text": text, "ok_text": "Подтвердить"}


def _bank_json(uid):
    m = botmod
    _bank_kopilka_tick(uid)
    balance = int(m.balances.get(uid, 0) or 0)
    account = int(m.accounts.get(uid, 0) or 0)
    coins = int(m.mlk_short(uid) or 0)
    price = int(m.mlk_price or 0)
    value = coins * price
    return {
        "ok": True,
        "user": _user_json(uid),
        "balance": balance,
        "balance_text": m.dotted(balance),
        "account": account,
        "account_text": m.dotted(account),
        "mlk": {
            "qty": coins,
            "qty_text": m.dotted(coins),
            "price": price,
            "price_text": m.dotted(price),
            "value": value,
            "value_text": m.dotted(value),
            "up": int(m.mlk_dir or 1) >= 0,
        },
        "kopilki": _bank_kopilka_items(uid),
        "kopilka_max": KOPILKA_MAX,
        "kopilka_week_percent": KOPILKA_WEEK_PERCENT,
        "total_text": m.dotted(balance + account + value),
    }


def _bank(handler):
    with _LOCK:
        uid = _auth_bank(handler)
        return _bank_json(uid)


def _bank_chart(handler):
    with _LOCK:
        m = botmod
        _auth_bank(handler)
        chart = m.mlk_chart_png()
        if chart is None:
            return None
        try:
            return chart.getvalue()
        except Exception:
            try:
                chart.seek(0)
                return chart.read()
            except Exception:
                return None


def _bank_photo(handler):
    with _LOCK:
        m = botmod
        _auth_bank(handler)
        try:
            photo = m.bank_photo()
        except Exception:
            return None, ""
        if photo is None:
            return None, ""
        try:
            data = photo.getvalue()
        except Exception:
            try:
                photo.seek(0)
                data = photo.read()
            except Exception:
                return None, ""
        if not data:
            return None, ""
        ctype = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        return data, ctype


def _bank_account(handler, body):
    action = str(body.get("action") or "")
    raw = str(body.get("amount") or "").strip().lower().replace("$", "")
    with _LOCK:
        m = botmod
        uid = _auth_bank(handler)
        if action not in ("put", "take"):
            raise ApiError(400, "Неизвестное действие.")
        _bank_kopilka_tick(uid)
        balance = int(m.balances.get(uid, 0) or 0)
        account = int(m.accounts.get(uid, 0) or 0)
        parsed = m.parse_amount(raw) if raw else None
        if parsed == "all":
            amount = balance if action == "put" else account
        elif parsed is None:
            raise ApiError(400, "Напиши сумму, например 5мк или 1000000.")
        else:
            amount = int(parsed)
        if amount < 1:
            raise ApiError(400, "Минимальная сумма — $1.")
        total = balance + account
        if action == "put":
            if amount > balance:
                raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                    m.dotted(balance)))
            if not body.get("confirmed") and _bank_confirm_needed(amount, total):
                return _bank_need_confirm(
                    "Подтвердить пополнение?",
                    "Положить ${} на счёт?\nНа счёте станет ${}.".format(
                        m.dotted(amount), m.dotted(account + amount)))
            m.balances[uid] = balance - amount
            m.accounts[uid] = account + amount
            message = "✅ Положил ${} на счёт".format(m.dotted(amount))
        else:
            if amount > account:
                raise ApiError(400, "На счёте только ${}.".format(
                    m.dotted(account)))
            if not body.get("confirmed") and _bank_confirm_needed(amount, total):
                return _bank_need_confirm(
                    "Подтвердить снятие?",
                    "Снять ${} со счёта?\nВ кармане станет ${}.".format(
                        m.dotted(amount), m.dotted(balance + amount)))
            m.accounts[uid] = account - amount
            m.balances[uid] = balance + amount
            message = "✅ Снял ${} со счёта".format(m.dotted(amount))
        m.save_data()
        result = _bank_json(uid)
        result["message"] = message
        return result


def _parse_mlk_amount(raw):
    text = str(raw or "").strip().lower().replace("ё", "е")
    text = "".join(text.split()).replace("$", "")
    text = text.strip(".,!?")
    if text in ("все", "all"):
        return "all"
    for suffix in ("штучек", "штучка", "штучки", "штука", "штуки",
                   "штук", "штуч", "шт", "ш", "pcs"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[:-len(suffix)]
            break
    text = text.rstrip(".,!?")
    if not text:
        return None
    if text.isdigit():
        return int(text)
    return botmod.parse_amount(text)


def _bank_mlk(handler, body):
    action = str(body.get("action") or "")
    raw = str(body.get("amount") or "").strip().lower().replace("$", "")
    with _LOCK:
        m = botmod
        uid = _auth_bank(handler)
        if action not in ("buy", "sell"):
            raise ApiError(400, "Неизвестное действие.")
        _bank_kopilka_tick(uid)
        price = int(m.mlk_price or 0)
        coins = int(m.mlk_short(uid) or 0)
        balance = int(m.balances.get(uid, 0) or 0)
        parsed = _parse_mlk_amount(raw) if raw else None
        if parsed == "all":
            if action == "buy":
                if price < 1:
                    raise ApiError(400, "Курс $0 — покупать пока нельзя.")
                qty = balance // price
            else:
                qty = coins
        elif parsed is None:
            raise ApiError(400, "Напиши количество MLK, например 50.")
        else:
            qty = int(parsed)
        if qty < 1:
            raise ApiError(400, "У тебя нет милликоинов." if action == "sell"
                           else "Нужно хотя бы 1 MLK.")
        cash_total = balance + int(m.accounts.get(uid, 0) or 0)
        if action == "buy":
            if price < 1:
                raise ApiError(400, "Курс $0 — покупать пока нельзя.")
            cost = qty * price
            if cost > balance:
                raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                    m.dotted(balance)))
            if not body.get("confirmed") and _bank_confirm_needed(cost, cash_total):
                return _bank_need_confirm(
                    "Подтвердить покупку MLK?",
                    "Купить {} MLK за ${}?".format(
                        m.dotted(qty), m.dotted(cost)))
            m.balances[uid] = balance - cost
            m.mlk[uid] = coins + qty
            message = "✅ Купил {} MLK за ${}".format(
                m.dotted(qty), m.dotted(cost))
        else:
            if qty > coins:
                raise ApiError(400, "У тебя только {} MLK.".format(
                    m.dotted(coins)))
            income = qty * price
            total = _bank_total_capital(
                uid, balance=balance, coins=coins, price=price)
            if not body.get("confirmed") and _bank_confirm_needed(income, total):
                return _bank_need_confirm(
                    "Подтвердить продажу MLK?",
                    "Продать {} MLK за ${}?".format(
                        m.dotted(qty), m.dotted(income)))
            m.mlk[uid] = coins - qty
            m.balances[uid] = balance + income
            message = "✅ Продал {} MLK за ${}".format(
                m.dotted(qty), m.dotted(income))
        m.save_data()
        result = _bank_json(uid)
        result["message"] = message
        return result


def _bank_kopilka(handler, body):
    action = str(body.get("action") or "")
    with _LOCK:
        m = botmod
        uid = _auth_bank(handler)
        _bank_kopilka_tick(uid)
        kop = getattr(m, "kopilkas", None)
        if kop is None:
            kop = {}
            try:
                setattr(m, "kopilkas", kop)
            except Exception:
                pass
        items = kop.setdefault(uid, [])
        if action == "create":
            title = " ".join(str(body.get("title") or "").split()).strip()
            if not title:
                raise ApiError(400, "Напиши, на что копишь.")
            if len(title) > 40:
                raise ApiError(400, "Название копилки — до 40 символов.")
            if len(items) >= KOPILKA_MAX:
                raise ApiError(400, "Можно создать не больше 3 копилок.")
            raw_target = str(body.get("target") or "").strip().lower().replace("$", "")
            parsed = m.parse_amount(raw_target) if raw_target else None
            if parsed is None or parsed == "all":
                raise ApiError(400, "Напиши цену цели, например 5мк или 1000000.")
            target = int(parsed)
            if target < 1:
                raise ApiError(400, "Минимальная цель — $1.")
            if target > KOPILKA_MAX_TARGET:
                raise ApiError(400, "Максимальная цена цели — 30мм.")
            next_id = max([int(g.get("id", 0) or 0) for g in items] + [0]) + 1
            now = time.time()
            items.append({
                "id": next_id,
                "title": title,
                "target": target,
                "saved": 0,
                "created": now,
                "last_ts": now,
                "done": False,
            })
            m.save_data()
            result = _bank_json(uid)
            result["message"] = "✅ Копилка «{}» создана".format(title)
            return result
        if action in ("rename", "target", "delete"):
            try:
                goal_id = int(body.get("id") or 0)
            except Exception:
                goal_id = 0
            goal = None
            for item in items:
                if int(item.get("id", 0) or 0) == goal_id:
                    goal = item
                    break
            if goal is None:
                raise ApiError(400, "Копилка не найдена.")
            title = str(goal.get("title") or "Цель")
            saved = max(0, int(goal.get("saved", 0) or 0))
            old_target = max(0, int(goal.get("target", 0) or 0))
            if action == "rename":
                new_title = " ".join(str(body.get("title") or "").split()).strip()
                if not new_title:
                    raise ApiError(400, "Напиши новое название копилки.")
                if len(new_title) > 40:
                    raise ApiError(400, "Название копилки — до 40 символов.")
                goal["title"] = new_title
                message = "✏️ Копилка переименована в «{}»".format(new_title)
            elif action == "target":
                raw_target = str(body.get("target") or "").strip().lower().replace("$", "")
                parsed = m.parse_amount(raw_target) if raw_target else None
                if parsed is None or parsed == "all":
                    raise ApiError(400, "Напиши цену цели, например 5мк или 1000000.")
                new_target = int(parsed)
                if new_target < 1:
                    raise ApiError(400, "Минимальная цель — $1.")
                if new_target > KOPILKA_MAX_TARGET:
                    raise ApiError(400, "Максимальная цена цели — 30мм.")
                if new_target < saved:
                    raise ApiError(400, "Новая цена не может быть меньше накопленного ${}.".format(
                        m.dotted(saved)))
                was_done = bool(goal.get("done")) or (old_target > 0 and saved >= old_target)
                goal["target"] = new_target
                goal["done"] = new_target <= saved
                if was_done and new_target > saved:
                    goal["last_ts"] = time.time()
                if goal["done"]:
                    message = "🎉 Цель «{}» накоплена! Цена цели — ${}.".format(
                        title, m.dotted(new_target))
                else:
                    message = "✅ Цена цели «{}» изменена на ${}".format(
                        title, m.dotted(new_target))
            else:
                balance = int(m.balances.get(uid, 0) or 0)
                m.balances[uid] = balance + saved
                items.remove(goal)
                if not items:
                    kop.pop(uid, None)
                message = "🗑 Копилка «{}» удалена".format(title)
                if saved > 0:
                    message += ", ${} вернулись в карман".format(m.dotted(saved))
            m.save_data()
            result = _bank_json(uid)
            result["message"] = message
            return result
        if action in ("put", "take"):
            try:
                goal_id = int(body.get("id") or 0)
            except Exception:
                goal_id = 0
            goal = None
            for item in items:
                if int(item.get("id", 0) or 0) == goal_id:
                    goal = item
                    break
            if goal is None:
                raise ApiError(400, "Копилка не найдена.")
            raw = str(body.get("amount") or "").strip().lower().replace("$", "")
            parsed = m.parse_amount(raw) if raw else None
            if parsed is None:
                raise ApiError(400, "Напиши сумму, например 50 или 5мк.")
            target = max(0, int(goal.get("target", 0) or 0))
            saved = max(0, int(goal.get("saved", 0) or 0))
            balance = int(m.balances.get(uid, 0) or 0)
            total = _bank_total_capital(uid, balance=balance, coins=0, price=0)
            title = str(goal.get("title") or "Цель")
            if action == "put":
                if target > 0 and saved >= target:
                    raise ApiError(400, "Цель уже накоплена — пополнять копилку больше нельзя.")
                remaining = max(0, target - saved)
                if parsed == "all":
                    amount = min(balance, remaining)
                else:
                    amount = int(parsed)
                if amount < 1:
                    raise ApiError(400, "Минимальная сумма — $1.")
                if amount > remaining:
                    raise ApiError(400, "До цели осталось ${} — больше положить нельзя.".format(
                        m.dotted(remaining)))
                if amount > balance:
                    raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                        m.dotted(balance)))
                if not body.get("confirmed") and _bank_confirm_needed(amount, total):
                    return _bank_need_confirm(
                        "Подтвердить пополнение копилки?",
                        "Положить ${} в копилку «{}»?".format(
                            m.dotted(amount), title))
                first = saved == 0
                m.balances[uid] = balance - amount
                saved = min(target, saved + amount)
                goal["saved"] = saved
                if first:
                    goal["last_ts"] = time.time()
                if target > 0 and saved >= target:
                    goal["done"] = True
                    message = "🎉 Цель «{}» накоплена! Пополнять копилку больше нельзя.".format(title)
                else:
                    goal["done"] = False
                    message = "✅ Положил ${} в копилку «{}»".format(
                        m.dotted(amount), title)
            else:
                if parsed == "all":
                    amount = saved
                else:
                    amount = int(parsed)
                if amount < 1:
                    raise ApiError(400, "Минимальная сумма — $1.")
                if amount > saved:
                    raise ApiError(400, "В копилке только ${}.".format(
                        m.dotted(saved)))
                if not body.get("confirmed") and _bank_confirm_needed(amount, total):
                    return _bank_need_confirm(
                        "Подтвердить снятие из копилки?",
                        "Снять ${} из копилки «{}» в карман?".format(
                            m.dotted(amount), title))
                was_done = bool(goal.get("done")) or (target > 0 and saved >= target)
                m.balances[uid] = balance + amount
                goal["saved"] = saved - amount
                goal["done"] = False
                if was_done:
                    goal["last_ts"] = time.time()
                message = "✅ Снял ${} из копилки «{}»".format(
                    m.dotted(amount), title)
            m.save_data()
            result = _bank_json(uid)
            result["message"] = message
            return result
        raise ApiError(400, "Неизвестное действие.")


CRASH_GROWTH_RATE = 0.18
CRASH_MIN_MULTIPLIER = 1.20
CRASH_MIN_CASHOUT = 1.50
CRASH_MIN_AUTO_CASHOUT = 1.50
CRASH_MAX_MULTIPLIER = 20.0
CRASH_CASHOUT_LATENCY_MS = 350
CRASH_JACKPOT_CHANCE = 0.01
CRASH_TEN_CHANCE = 0.09
CRASH_FOUR_CHANCE = 0.25
CRASH_MAX_BET = 10 ** 12
CRASH_BETTING_SECONDS = float(os.environ.get("CRASH_BETTING_SECONDS", "10"))
CRASH_CRASHED_SECONDS = float(os.environ.get("CRASH_CRASHED_SECONDS", "3"))
CRASH_HISTORY_LIMIT = 20
_CRASH_STATE = None
_CRASH_HISTORY = []
_CRASH_ROUND_SEQ = 0
_CRASH_THREAD = None
_CRASH_META_LOADED = False
_CRASH_DAY_KEY = None
CRASH_TZ_OFFSET = 3 * 3600


def _crash_meta_path():
    data_file = ""
    if botmod is not None:
        try:
            data_file = str(getattr(botmod, "DATA_FILE", "") or "")
        except Exception:
            data_file = ""
    if data_file:
        return os.path.join(os.path.dirname(os.path.abspath(data_file)),
                            "crash_state.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "crash_state.json")


def _crash_day_key(now=None):
    ts = time.time() if now is None else float(now)
    return time.strftime("%Y-%m-%d", time.gmtime(ts + CRASH_TZ_OFFSET))


def _crash_save_meta():
    day = _CRASH_DAY_KEY or _crash_day_key()
    payload = {
        "seq": int(_CRASH_ROUND_SEQ),
        "day": str(day),
        "history": [dict(item) for item in _CRASH_HISTORY[:CRASH_HISTORY_LIMIT]],
    }
    path = _crash_meta_path()
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as err:
        print("CRASH META SAVE FAIL: {}: {}".format(type(err).__name__, err),
              flush=True)


def _crash_load_meta():
    global _CRASH_META_LOADED, _CRASH_ROUND_SEQ, _CRASH_HISTORY, _CRASH_DAY_KEY
    if _CRASH_META_LOADED:
        return
    _CRASH_META_LOADED = True
    now_day = _crash_day_key()
    data = None
    try:
        with open(_crash_meta_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = None
    except Exception as err:
        print("CRASH META LOAD FAIL: {}: {}".format(type(err).__name__, err),
              flush=True)
    saved_day = ""
    seq = 0
    hist = []
    if isinstance(data, dict):
        saved_day = str(data.get("day") or "")
        try:
            seq = max(0, int(data.get("seq") or 0))
        except Exception:
            seq = 0
        raw_hist = data.get("history")
        if isinstance(raw_hist, list):
            hist = raw_hist
    if saved_day == now_day:
        _CRASH_ROUND_SEQ = seq
        clean = []
        for item in hist:
            if not isinstance(item, dict):
                continue
            try:
                clean.append({
                    "id": int(item.get("id") or 0),
                    "multiplier": round(float(item.get("multiplier") or 1), 2),
                    "at": int(item.get("at") or 0),
                })
            except Exception:
                continue
        _CRASH_HISTORY = clean[:CRASH_HISTORY_LIMIT]
    else:
        _CRASH_ROUND_SEQ = 0
        _CRASH_HISTORY = []
    _CRASH_DAY_KEY = now_day
    if data is not None and saved_day != now_day:
        _crash_save_meta()


def _crash_check_daily_reset(now=None):
    """В 00:00 МСК номер раундов сбрасывается до 0, история очищается."""
    global _CRASH_ROUND_SEQ, _CRASH_HISTORY, _CRASH_DAY_KEY
    _crash_load_meta()
    day = _crash_day_key(now)
    if _CRASH_DAY_KEY is None:
        _CRASH_DAY_KEY = day
        return False
    if day == _CRASH_DAY_KEY:
        return False
    _CRASH_DAY_KEY = day
    _CRASH_ROUND_SEQ = 0
    _CRASH_HISTORY = []
    _crash_save_meta()
    return True


def _crash_crash_point():
    roll = random.random()
    if roll < CRASH_JACKPOT_CHANCE:
        return CRASH_MAX_MULTIPLIER
    if roll < CRASH_JACKPOT_CHANCE + CRASH_TEN_CHANCE:
        point = random.uniform(10.01, CRASH_MAX_MULTIPLIER - 0.01)
    elif roll < CRASH_JACKPOT_CHANCE + CRASH_TEN_CHANCE + CRASH_FOUR_CHANCE:
        point = random.uniform(4.01, 10.0)
    else:
        point = random.uniform(CRASH_MIN_MULTIPLIER, 4.0)
    point = int(point * 100) / 100.0
    if point < CRASH_MIN_MULTIPLIER:
        point = CRASH_MIN_MULTIPLIER
    return min(point, CRASH_MAX_MULTIPLIER)


def _crash_auto_cashout_bets(st, now, force_point=False):
    """Авто-вывод ставок, у которых указан целевой множитель."""
    m = botmod
    if m is None or st.get("status") not in ("flying", "crashed"):
        return False
    elapsed = max(0.0, now - float(st.get("started_at") or now))
    crash_point = float(st.get("crash_multiplier") or CRASH_MAX_MULTIPLIER)
    current = crash_point if force_point else min(
        math.exp(CRASH_GROWTH_RATE * elapsed), crash_point,
        float(CRASH_MAX_MULTIPLIER))
    paid = False
    for bet in st.get("bets") or []:
        if bet.get("cashed"):
            continue
        target = bet.get("auto_cashout")
        if target is None:
            continue
        try:
            target = float(target)
        except Exception:
            continue
        if target < CRASH_MIN_AUTO_CASHOUT or target > CRASH_MAX_MULTIPLIER:
            continue
        if current + 1e-9 < target:
            continue
        amount = int(bet.get("amount") or 0)
        if amount <= 0:
            continue
        mult = round(target, 2)
        payout = max(amount, int(amount * mult))
        bet["cashed"] = True
        bet["multiplier"] = mult
        bet["payout"] = payout
        bet["auto_cashed"] = True
        uid = int(bet.get("uid") or 0)
        if uid:
            m.balances[uid] = int(m.balances.get(uid, 0) or 0) + payout
            paid = True
    if paid:
        try:
            m.save_data()
        except Exception:
            pass
    return paid


def _crash_auto_cashout_max(st):
    """На максимуме x20 выводит все оставшиеся ставки автоматически."""
    m = botmod
    if m is None:
        return False
    paid = False
    mult = round(float(CRASH_MAX_MULTIPLIER), 2)
    for bet in st.get("bets") or []:
        if bet.get("cashed"):
            continue
        amount = int(bet.get("amount") or 0)
        if amount <= 0:
            continue
        payout = max(amount, int(amount * float(CRASH_MAX_MULTIPLIER)))
        bet["cashed"] = True
        bet["multiplier"] = mult
        bet["payout"] = payout
        uid = int(bet.get("uid") or 0)
        if uid:
            m.balances[uid] = int(m.balances.get(uid, 0) or 0) + payout
            paid = True
    if paid:
        try:
            m.save_data()
        except Exception:
            pass
    return paid


def _crash_next_round(now):
    global _CRASH_STATE, _CRASH_ROUND_SEQ
    _crash_load_meta()
    _crash_check_daily_reset(now)
    _CRASH_ROUND_SEQ += 1
    _crash_save_meta()
    old_pending = []
    if _CRASH_STATE is not None:
        old_pending = list(_CRASH_STATE.get("pending_bets") or [])
    _CRASH_STATE = {
        "id": _CRASH_ROUND_SEQ,
        "status": "betting",
        "prev_status": "betting",
        "phase_end_at": now + CRASH_BETTING_SECONDS,
        "started_at": None,
        "crash_multiplier": None,
        "crash_time": None,
        "bets": old_pending,
        "pending_bets": [],
    }
    return _CRASH_STATE


def _crash_tick(now=None):
    if now is None:
        now = time.time()
    _crash_load_meta()
    _crash_check_daily_reset(now)
    if _CRASH_STATE is None:
        return _crash_next_round(now)
    st = _CRASH_STATE
    if st["status"] == "betting" and now >= st["phase_end_at"]:
        st["prev_status"] = "betting"
        st["status"] = "flying"
        st["started_at"] = now
        point = min(float(_crash_crash_point()), float(CRASH_MAX_MULTIPLIER))
        point = int(point * 100) / 100.0
        if point < CRASH_MIN_MULTIPLIER:
            point = CRASH_MIN_MULTIPLIER
        st["crash_multiplier"] = point
        st["crash_time"] = now + max(0.0, math.log(point) / CRASH_GROWTH_RATE)
    if st["status"] == "flying":
        _crash_auto_cashout_bets(st, now)
    if st["status"] == "flying" and now >= st["crash_time"]:
        _crash_auto_cashout_bets(st, now, force_point=True)
        if float(st["crash_multiplier"]) >= CRASH_MAX_MULTIPLIER - 1e-9:
            _crash_auto_cashout_max(st)
        crash_value = round(float(st["crash_multiplier"]), 2)
        st["prev_status"] = "flying"
        st["status"] = "crashed"
        st["phase_end_at"] = now + CRASH_CRASHED_SECONDS
        _CRASH_HISTORY.insert(0, {
            "id": int(st["id"]),
            "multiplier": crash_value,
            "at": int(now * 1000),
        })
        del _CRASH_HISTORY[CRASH_HISTORY_LIMIT:]
        _crash_save_meta()
    elif st["status"] == "crashed" and now >= st["phase_end_at"]:
        _crash_next_round(now)
    return _CRASH_STATE


def _crash_current_multiplier(st, now):
    if st["status"] == "betting":
        return 1.0
    if st["status"] == "crashed":
        return round(float(st["crash_multiplier"]), 2)
    elapsed = max(0.0, now - float(st["started_at"] or now))
    value = math.exp(CRASH_GROWTH_RATE * elapsed)
    return round(min(value, float(st["crash_multiplier"]),
                     float(CRASH_MAX_MULTIPLIER)), 2)


def _crash_profile_link(uid, username=""):
    uid = int(uid or 0)
    if uid <= 0:
        return ""
    uname = str(username or "").strip().lstrip("@")
    if uname and all(ch.isalnum() or ch == "_" for ch in uname):
        return "https://t.me/{}".format(uname)
    return "tg://user?id={}".format(uid)


def _crash_avatar_url(uid):
    uid = int(uid or 0)
    if uid <= 0:
        return ""
    return "/api/crash/avatar?uid={}".format(uid)


def _crash_avatar(uid):
    uid = int(uid or 0)
    if uid <= 0:
        return None, None
    now = time.time()
    with _AVATAR_LOCK:
        cached = _AVATAR_CACHE.get(uid)
        if cached and now - cached[0] < _AVATAR_CACHE_TTL:
            _AVATAR_CACHE.move_to_end(uid)
            return cached[1], cached[2]
        missed = _AVATAR_MISS.get(uid)
        if missed and now - missed < _AVATAR_MISS_TTL:
            return None, None
    data = None
    ctype = "image/jpeg"
    try:
        api = getattr(botmod, "tg_api_call", None)
        if not callable(api):
            raise LookupError("tg_api_call недоступен")
        photos = api("getUserProfilePhotos", {"user_id": uid, "limit": 1, "offset": 0})
        rows = photos.get("photos") if isinstance(photos, dict) else None
        if not rows or not rows[0]:
            raise LookupError("нет аватарки")
        sizes = rows[0]
        chosen = None
        for size in sizes:
            if int((size or {}).get("width") or 0) >= 120:
                chosen = size
                break
        if chosen is None:
            chosen = sizes[0]
        file_id = str((chosen or {}).get("file_id") or "")
        if not file_id:
            raise LookupError("нет file_id")
        info = api("getFile", {"file_id": file_id})
        file_path = str((info or {}).get("file_path") or "") if isinstance(info, dict) else ""
        tok = str(getattr(botmod, "TOKEN", "") or "")
        if not file_path or not tok:
            raise LookupError("нет пути к файлу")
        req = urllib.request.Request(
            "https://api.telegram.org/file/bot{}/{}".format(tok, file_path),
            headers={"User-Agent": "MultiToolMiniApp/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read(512 * 1024)
            try:
                got_type = resp.headers.get_content_type()
            except Exception:
                got_type = ""
            if got_type and got_type.startswith("image/"):
                ctype = got_type
        if not data:
            raise LookupError("пустой файл")
    except Exception:
        data = None
    with _AVATAR_LOCK:
        if data:
            _AVATAR_CACHE[uid] = (now, bytes(data), ctype)
            _AVATAR_CACHE.move_to_end(uid)
            while len(_AVATAR_CACHE) > _AVATAR_CACHE_LIMIT:
                _AVATAR_CACHE.popitem(last=False)
            _AVATAR_MISS.pop(uid, None)
            return bytes(data), ctype
        _AVATAR_MISS[uid] = now
        if len(_AVATAR_MISS) > 1000:
            for key in list(_AVATAR_MISS.keys())[:200]:
                _AVATAR_MISS.pop(key, None)
    return None, None


def _crash_bet_entry(bet, uid, usernames):
    m = botmod
    player_uid = int(bet.get("uid") or 0)
    is_me = player_uid == int(uid)
    username = str(usernames.get(player_uid) or "").strip().lstrip("@")
    auto_target = bet.get("auto_cashout")
    try:
        auto_target = round(float(auto_target), 2) if auto_target else None
    except Exception:
        auto_target = None
    amount = int(bet.get("amount") or 0)
    return {
        "uid": player_uid,
        "username": username,
        "link": _crash_profile_link(player_uid, username),
        "avatar_url": _crash_avatar_url(player_uid),
        "name": str(bet.get("name") or "Игрок"),
        "amount": amount,
        "amount_text": m.dotted(amount),
        "cashed": bool(bet.get("cashed")),
        "auto_cashed": bool(bet.get("auto_cashed")),
        "auto_cashout": auto_target,
        "multiplier": float(bet.get("multiplier") or 0),
        "payout": int(bet.get("payout") or 0),
        "payout_text": m.dotted(int(bet.get("payout") or 0)),
        "is_me": is_me,
    }


def _crash_json(uid):
    m = botmod
    now = time.time()
    st = _crash_tick(now)
    players = []
    my_bet = None
    next_bet = None
    usernames = getattr(m, "usernames", {}) or {}
    for bet in st["bets"]:
        entry = _crash_bet_entry(bet, uid, usernames)
        players.append(entry)
        if entry["is_me"]:
            my_bet = entry
    for bet in st.get("pending_bets") or []:
        if int(bet.get("uid") or 0) == int(uid):
            next_bet = _crash_bet_entry(bet, uid, usernames)
            break
    phase_end_ms = None
    if st["status"] in ("betting", "crashed"):
        phase_end_ms = int(float(st["phase_end_at"]) * 1000)
    started_ms = None
    if st.get("started_at"):
        started_ms = int(float(st["started_at"]) * 1000)
    crash_mult = None
    if st["status"] == "crashed":
        crash_mult = round(float(st["crash_multiplier"]), 2)
    balance = int(m.balances.get(uid, 0) or 0)
    return {
        "ok": True,
        "server_now": int(now * 1000),
        "balance": balance,
        "balance_text": m.dotted(balance),
        "round": {
            "id": int(st["id"]),
            "status": st["status"],
            "phase_end_at": phase_end_ms,
            "started_at": started_ms,
            "crash_multiplier": crash_mult,
            "current_multiplier": _crash_current_multiplier(st, now),
            "max_multiplier": CRASH_MAX_MULTIPLIER,
            "growth_rate": CRASH_GROWTH_RATE,
            "players": players,
            "my_bet": my_bet,
            "next_bet": next_bet,
            "betting_seconds": CRASH_BETTING_SECONDS,
            "crashed_seconds": CRASH_CRASHED_SECONDS,
        },
        "history": [dict(item) for item in _CRASH_HISTORY],
    }


def _crash_state(handler):
    with _LOCK:
        uid = _auth_crash(handler)
        return _crash_json(uid)


def _crash_bet(handler, body):
    raw = str(body.get("amount") or "").strip().lower().replace("$", "")
    with _LOCK:
        m = botmod
        uid = _auth_crash(handler)
        now = time.time()
        st = _crash_tick(now)
        betting_now = st["status"] == "betting"
        if betting_now:
            target_bets = st["bets"]
        else:
            target_bets = st.setdefault("pending_bets", [])
        for bet in target_bets:
            if int(bet.get("uid") or 0) == int(uid):
                if betting_now:
                    raise ApiError(400, "Ты уже поставил в этом раунде.")
                raise ApiError(400, "Ты уже поставил на следующий раунд.")
        raw_auto = str(body.get("auto_cashout") or "").strip().lower()
        raw_auto = raw_auto.replace(",", ".").replace("x", "").replace("х", "")
        auto_cashout = None
        if raw_auto and raw_auto not in ("0", "off", "нет", "none"):
            try:
                auto_val = float(raw_auto)
            except Exception:
                raise ApiError(400, "Авто-вывод: напиши число от 1.50 до 20.")
            if not math.isfinite(auto_val) or auto_val < CRASH_MIN_AUTO_CASHOUT or auto_val > CRASH_MAX_MULTIPLIER:
                raise ApiError(400, "Авто-вывод: от 1.50 до 20.")
            auto_cashout = round(auto_val, 2)
        balance = int(m.balances.get(uid, 0) or 0)
        parsed = m.parse_amount(raw) if raw else None
        if parsed is None:
            raise ApiError(400, "Напиши сумму, например 50 или 5мк.")
        amount = balance if parsed == "all" else int(parsed)
        if amount < 1:
            raise ApiError(400, "Минимальная ставка — $1.")
        if amount > CRASH_MAX_BET:
            raise ApiError(400, "Максимальная ставка — 1мм.")
        if amount > balance:
            raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                m.dotted(balance)))
        m.balances[uid] = balance - amount
        name = str(m.names.get(uid) or "Игрок")
        target_bets.append({
            "uid": uid,
            "name": name,
            "amount": amount,
            "cashed": False,
            "auto_cashout": auto_cashout,
            "multiplier": 0.0,
            "payout": 0,
        })
        m.save_data()
        result = _crash_json(uid)
        if betting_now:
            result["message"] = "🚀 Ставка ${} принята".format(m.dotted(amount))
        else:
            result["message"] = "🚀 Ставка на следующий раунд: ${}".format(
                m.dotted(amount))
        if auto_cashout is not None:
            result["message"] += " · авто-вывод x{}".format(auto_cashout)
        return result


def _crash_cancel(handler, body):
    with _LOCK:
        m = botmod
        uid = _auth_crash(handler)
        now = time.time()
        st = _crash_tick(now)
        refund = 0
        removed = False
        if st["status"] == "betting":
            for idx, bet in enumerate(st.get("bets") or []):
                if int(bet.get("uid") or 0) != int(uid):
                    continue
                if bet.get("cashed"):
                    raise ApiError(400, "Ставку уже нельзя снять.")
                refund = int(bet.get("amount") or 0)
                st["bets"].pop(idx)
                removed = True
                break
            if not removed:
                raise ApiError(400, "У тебя нет ставки в этом раунде.")
        else:
            pending = st.setdefault("pending_bets", [])
            for idx, bet in enumerate(pending):
                if int(bet.get("uid") or 0) != int(uid):
                    continue
                refund = int(bet.get("amount") or 0)
                pending.pop(idx)
                removed = True
                break
            if not removed:
                raise ApiError(400, "У тебя нет ставки на следующий раунд.")
        if refund > 0:
            m.balances[uid] = int(m.balances.get(uid, 0) or 0) + refund
        m.save_data()
        result = _crash_json(uid)
        result["message"] = "↩️ Ставка снята · возвращено ${}".format(
            m.dotted(refund))
        return result


def _crash_cashout(handler, body):
    with _LOCK:
        m = botmod
        uid = _auth_crash(handler)
        now = time.time()
        st = _crash_tick(now)
        if st["status"] == "betting":
            raise ApiError(400, "Ракета ещё не стартовала.")
        in_latency_grace = False
        if st["status"] == "crashed":
            crash_time = float(st.get("crash_time") or 0)
            grace = CRASH_CASHOUT_LATENCY_MS / 1000.0
            if (st.get("prev_status") == "flying" and grace > 0
                    and crash_time > 0 and now <= crash_time + grace):
                in_latency_grace = True
            if not in_latency_grace:
                raise ApiError(400, "Ракета уже взорвалась.")
        bet = None
        for item in st["bets"]:
            if int(item.get("uid") or 0) == int(uid):
                bet = item
                break
        if bet is None:
            raise ApiError(400, "Ты не делал ставку в этом раунде.")
        if bet.get("cashed"):
            raise ApiError(400, "Ты уже забрал выигрыш.")
        crash_point = float(st["crash_multiplier"])
        crash_floor = min(round(crash_point, 2), CRASH_MAX_MULTIPLIER)
        if in_latency_grace:
            elapsed_grace = max(0.0, min(now, crash_time) - float(st.get("started_at") or now))
            ride_mult = min(crash_floor, round(
                math.exp(CRASH_GROWTH_RATE * elapsed_grace), 2))
            if ride_mult + 1e-9 < CRASH_MIN_CASHOUT:
                raise ApiError(400, "Подожди x1,50 — раньше забрать нельзя.")
            mult = round(max(CRASH_MIN_CASHOUT,
                             min(ride_mult, crash_floor)), 2)
        else:
            elapsed = max(0.0, now - float(st["started_at"] or now))
            raw_mult = min(crash_floor, CRASH_MAX_MULTIPLIER,
                           math.exp(CRASH_GROWTH_RATE * elapsed))
            if raw_mult + 1e-9 < CRASH_MIN_CASHOUT:
                raise ApiError(400, "Подожди x1,50 — раньше забрать нельзя.")
            mult = round(max(1.0, raw_mult), 2)
        payout = max(int(bet.get("amount") or 0),
                     int(int(bet.get("amount") or 0) * mult))
        bet["cashed"] = True
        bet["multiplier"] = mult
        bet["payout"] = payout
        m.balances[uid] = int(m.balances.get(uid, 0) or 0) + payout
        m.save_data()
        result = _crash_json(uid)
        result["message"] = "✅ Забрал ${} на x{}".format(
            m.dotted(payout), mult)
        return result


def _crash_loop():
    while True:
        try:
            with _LOCK:
                _crash_tick()
        except Exception as err:
            print("CRASH LOOP FAIL: {}: {}".format(
                type(err).__name__, err), flush=True)
        time.sleep(0.1)


def _ensure_crash_loop():
    global _CRASH_THREAD
    if _CRASH_THREAD is not None and _CRASH_THREAD.is_alive():
        return
    thread = threading.Thread(target=_crash_loop, name="crash-loop", daemon=True)
    thread.start()
    _CRASH_THREAD = thread


def _market(handler):
    q = (handler.query.get("kind") or ["normal"])[0]
    kind = _normalize_kind(q)
    search = (handler.query.get("q") or [""])[0].strip().lower()
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        lots = list(m.resale_sorted(kind))
        if search:
            filtered = []
            for lot in lots:
                info = _item_info(lot.get("code"))
                seller_id = int(lot.get("seller") or 0)
                seller_name = (str(m.names.get(seller_id) or "")
                               if seller_id else "")
                seller_user = (str(m.usernames.get(seller_id) or "")
                               .strip().lstrip("@") if seller_id else "")
                text = " ".join([
                    str(info.get("name") or ""), str(lot.get("code") or ""),
                    seller_name, seller_user, "@" + seller_user if seller_user else "",
                    str(seller_id) if seller_id else ""]).lower()
                if search in text:
                    filtered.append(lot)
            lots = filtered
        counts = {k: len(m.resale_sorted(k)) for k in CATEGORY_KEYS}
        return {
            "ok": True,
            "kind": kind,
            "user": _user_json(uid),
            "lots": [_lot_json(lot, uid) for lot in lots],
            "counts": counts,
            "categories": [{"key": k, "label": label, "emoji": emoji}
                           for k, label, emoji in CATEGORIES],
        }


def _my(handler):
    kind = _normalize_kind((handler.query.get("kind") or ["normal"])[0])
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        my_lots = sorted(
            [lot for lot in m.resale
             if int(lot.get("seller") or 0) == uid
             and m.resale_section_kind(lot.get("code")) == kind],
            key=lambda lot: (int(lot.get("price", 0) or 0),
                             int(lot.get("id", 0) or 0)))
        sellable = _sellable_json(uid, kind)
        return {
            "ok": True,
            "kind": kind,
            "user": _user_json(uid),
            "my_lots": [_lot_json(lot, uid) for lot in my_lots],
            "sellable": sellable,
        }


def _buy(handler, body):
    lot_id = body.get("lot_id")
    try:
        lot_id = int(lot_id)
    except Exception:
        raise ApiError(400, "Не указан лот.")
    seller_notify = None
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        lot = m.lot_by_id(lot_id)
        if lot is None:
            raise ApiError(409, "Лот уже купили.")
        code = str(lot.get("code") or "")
        message, seller, item_name, price = _do_buy(m, uid, lot)
        seller_notify = (seller, item_name, price, uid)
        user = _user_json(uid)
    seller, item_name, price, buyer = seller_notify
    if seller and int(seller) != int(uid):
        try:
            m.resale_notify_seller(seller, item_name, price, buyer)
        except Exception as err:
            print("MINIAPP SELLER NOTIFY FAIL: {}: {}".format(
                type(err).__name__, err), flush=True)
    return {"ok": True, "message": message, "user": user}


def _do_buy(m, uid, lot):
    code = str(lot.get("code") or "")
    kind = m.resale_section_kind(code)
    if kind not in CATEGORY_KEYS:
        raise ApiError(400, "Такой лот нельзя купить в мини-аппе.")
    seller = int(lot.get("seller") or 0)
    if seller == int(uid):
        raise ApiError(400, "Это твой лот.")
    self_buy = False
    price = int(lot.get("price", 0) or 0)
    if price < 1:
        raise ApiError(400, "Неверная цена лота.")
    have = int(m.balances.get(uid, 0) or 0)
    if have < price:
        raise ApiError(400, "Недостаточно средств. Твой баланс ${}.".format(
            m.dotted(have)))
    info = _item_info(code)
    item_name = "{} {}".format(info.get("emoji", ""), info.get("name", code)).strip()

    if kind == "house":
        house = m.resale_house(code)
        if house is None:
            raise ApiError(400, "Такого дома нет.")
        if code == "xmas":
            if "bgxmas" in [str(c) for c in m.bg_owned_list(uid)]:
                raise ApiError(400, "У тебя уже есть этот фон.")
            if not self_buy:
                m.balances[uid] = max(0, have - price)
                if seller:
                    m.balances[seller] = int(m.balances.get(seller, 0) or 0) + price
            m.bg_owned_list(uid).append("bgxmas")
            if not m.bg_now_code(uid):
                m.bg_wear(uid, "bgxmas")
            m.resale.remove(lot)
            m.save_data()
            return ("✅ Ты купил 🏠 {} за ${}.".format(
                house["name"], m.dotted(price)), seller,
                "🏠 {}".format(house["name"]), price)
        if code in [str(c) for c in m.house_list(uid)]:
            raise ApiError(400, "Этот дом у тебя уже есть.")
        if not self_buy:
            m.balances[uid] = max(0, have - price)
            if seller:
                m.balances[seller] = int(m.balances.get(seller, 0) or 0) + price
                if code in [str(c) for c in m.house_list(seller)]:
                    m.house_owned_remove(seller, code)
        m.house_owned_add(uid, code)
        m.chouse_sold.add(str(code))
        m.resale.remove(lot)
        m.save_data()
        return ("✅ Ты купил 🏠 {} за ${}.".format(
            house["name"], m.dotted(price)), seller,
            "🏠 {}".format(house["name"]), price)

    if kind in ("pet", "npet"):
        pet = m.pet_by_code(code)
        if pet is None:
            raise ApiError(400, "Такого питомца нет.")
        place = m.pet_place_free(uid, pet)
        if place is None:
            if self_buy:
                place = "store"
            else:
                raise ApiError(400, "Нет места: на тебе уже стоит пет с этой "
                                    "стороны, а в шкафу мест нет.")
        if not self_buy:
            m.balances[uid] = max(0, have - price)
            if seller:
                m.balances[seller] = int(m.balances.get(seller, 0) or 0) + price
        m.pet_take(uid, code)
        if place != "wear":
            m.wardrobe_put_cell(uid, code)
        m.resale.remove(lot)
        if pet.get("unique"):
            m.burn_custom(pet["code"])
        m.save_data()
        pet_name = "{} {}".format(pet.get("emoji", ""), pet["name"]).strip()
        text = ("✅ Ты забрал питомца {} за ${}.\n\nАтака: {}.".format(
            pet_name, m.dotted(price), int(pet.get("attack", 0) or 0)))
        return text, seller, pet_name, price

    skin = m.skin_by_code(code)
    if skin is None:
        raise ApiError(400, "Такого скина нет.")
    current = m.skin_by_code(m.skin_now.get(uid))
    if current is not None and not self_buy:
        error = m.skin_purchase_error(uid, code)
        if error:
            raise ApiError(400, error)
    if not self_buy:
        m.balances[uid] = max(0, have - price)
        if seller:
            m.balances[seller] = int(m.balances.get(seller, 0) or 0) + price
    m.resale.remove(lot)
    if code not in m.owned_skins(uid):
        m.owned_skins(uid).append(code)
    note = ""
    if m.skin_by_code(m.skin_now.get(uid)) is None:
        m.skin_now[uid] = code
        note = "Скин сразу на тебе."
    elif self_buy:
        m.wardrobe_put_cell(uid, code)
        note = "Скин лежит в шкафу."
    else:
        _, note = m.skin_purchase_note(uid, code)
    m.save_data()
    skin_name = "{} {}".format(skin.get("emoji", ""), skin["name"]).strip()
    text = "✅ Ты купил {} за ${}.".format(skin_name, m.dotted(price))
    if note:
        text += "\n\n" + note
    return text, seller, skin_name, price


def _list_lot(handler, body):
    code = str(body.get("code") or "").strip()
    price_raw = str(body.get("price") or "").strip().replace(" ", "")
    if price_raw.startswith("$"):
        price_raw = price_raw[1:]
    if not code:
        raise ApiError(400, "Не указан предмет.")
    if not price_raw:
        raise ApiError(400, "Напиши цену, например 500мк.")
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        amount = m.parse_amount(price_raw)
        if amount is None or amount == "all" or int(amount) < 1:
            raise ApiError(400, "Напиши цену цифрой, например 500мк.")
        amount = int(amount)
        try:
            max_price = int(m.RESALE_MAX_PRICE)
        except Exception:
            max_price = 50 * 10 ** 12
        if amount > max_price:
            raise ApiError(400, "Цена больше 50мм — столько выставлять нельзя.")
        kind = m.resale_section_kind(code)
        if kind not in CATEGORY_KEYS:
            raise ApiError(400, "Этот предмет нельзя выставить в мини-аппе.")
        if m.my_lot_of(uid, code):
            raise ApiError(400, "Уже на рынке.")
        info = _item_info(code)
        display = "{} {}".format(info.get("emoji", ""),
                                 info.get("name", code)).strip()

        if kind == "house":
            house = m.resale_house(code)
            if house is None:
                raise ApiError(400, "Такого дома нет.")
            if not m.house_owns_code(uid, code):
                raise ApiError(400, "Этот дом не у тебя.")
            if not m.house_market_sellable(code):
                raise ApiError(400, "🏠 Обычные дома продаются только в государство.")
            if code == "xmas":
                store = m.bg_owned_list(uid)
                store[:] = [c for c in store if str(c) != "bgxmas"]
                if m.bg_now.get(int(uid)) == "bgxmas":
                    m.bg_now.pop(int(uid), None)
                wlst = m.wardrobe.get(int(uid), [])
                wlst[:] = [c for c in wlst if str(c) != "bgxmas"]
            kicked = m.house_detach_for_sale(uid, code, market=True)
            m.resale.append({
                "seller": uid, "code": code, "price": amount,
                "id": m.next_lot_id(), "kind": "house"})
            m.save_data()
            extra = ""
            if kicked:
                extra = "\n👥 Жильцов выселено: {}".format(len(kicked))
            msg = ("✅ {} выставлено на рынок за ${}.\n"
                   "Дом снят с тебя и ушёл на рынок.").format(
                house["name"], m.dotted(amount)) + extra
            return {"ok": True, "message": msg, "user": _user_json(uid)}

        if kind in ("pet", "npet"):
            pet = m.pet_by_code(code)
            if pet is None:
                raise ApiError(400, "Такого питомца нет.")
            if not m.has_pet_anywhere(uid, code):
                raise ApiError(400, "Этого питомца у тебя нет.")
            m.pet_remove(uid, code)
            if code in m.wardrobe.get(uid, []):
                m.wardrobe[uid].remove(code)
            kind_for_lot = "npet" if (
                pet.get("shop") and not pet.get("custom_resale")) else "pet"
            m.resale.append({
                "seller": uid, "code": code, "price": amount,
                "id": m.next_lot_id(), "kind": kind_for_lot})
            m.save_data()
            msg = ("✅ {} выставлен на рынок.\n"
                   "За ${}.\n\nПитомец ушёл с тебя.").format(
                pet["name"], m.dotted(amount))
            return {"ok": True, "message": msg, "user": _user_json(uid)}

        skin = m.skin_by_code(code)
        if skin is None:
            raise ApiError(400, "Такого скина нет.")
        if (code not in m.owned_skins(uid)
                and code not in [str(c) for c in m.wardrobe.get(uid, [])]):
            raise ApiError(400, "Этого скина у тебя нет.")
        m.house_skin_drop(uid, code)
        m.wardrobe_view_slot.pop(int(uid), None)
        m.resale.append({
            "seller": uid, "code": code, "price": amount,
            "id": m.next_lot_id(), "kind": m.lot_kind(code)})
        m.save_data()
        msg = ("✅ {} выставлено на рынок.\n"
               "За ${}.\n\nСкин снят с тебя.").format(
            skin["name"], m.dotted(amount))
        return {"ok": True, "message": msg, "user": _user_json(uid)}


def _unlist(handler, body):
    raw_ids = body.get("lot_ids")
    if isinstance(raw_ids, list) and raw_ids:
        ids = []
        for raw in raw_ids:
            try:
                ids.append(int(raw))
            except Exception:
                continue
    else:
        try:
            ids = [int(body.get("lot_id"))]
        except Exception:
            raise ApiError(400, "Не указан лот.")
    if not ids:
        raise ApiError(400, "Не выбраны лоты.")
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        lots = []
        for lot_id in ids:
            lot = m.lot_by_id(lot_id)
            if lot is None:
                continue
            if int(lot.get("seller") or 0) != int(uid):
                raise ApiError(403, "Это не твой лот.")
            lots.append(lot)
        if not lots:
            raise ApiError(409, "Этого лота уже нет на рынке.")
        text, ok = m.resale_take_many(uid, lots)
        if not ok:
            raise ApiError(400, text)
        return {"ok": True, "message": text, "user": _user_json(uid)}


def _reprice(handler, body):
    try:
        lot_id = int(body.get("lot_id"))
    except Exception:
        raise ApiError(400, "Не указан лот.")
    price_raw = str(body.get("price") or "").strip().replace(" ", "")
    if price_raw.startswith("$"):
        price_raw = price_raw[1:]
    if not price_raw:
        raise ApiError(400, "Напиши новую цену, например 500мк.")
    with _LOCK:
        m = botmod
        uid = _auth(handler.header("X-Telegram-Init-Data"))
        lot = m.lot_by_id(lot_id)
        if lot is None:
            raise ApiError(409, "Этого лота уже нет на рынке.")
        if int(lot.get("seller") or 0) != int(uid):
            raise ApiError(403, "Это не твой лот.")
        amount = m.parse_amount(price_raw)
        if amount is None or amount == "all" or int(amount) < 1:
            raise ApiError(400, "Напиши цену цифрой, например 500мк.")
        amount = int(amount)
        try:
            max_price = int(m.RESALE_MAX_PRICE)
        except Exception:
            max_price = 50 * 10 ** 12
        if amount > max_price:
            raise ApiError(400, "Цена больше 50мм — столько выставлять нельзя.")
        lot["price"] = amount
        m.save_data()
        info = _item_info(lot.get("code"))
        name = "{} {}".format(info.get("emoji", ""),
                              info.get("name", lot.get("code"))).strip()
        return {"ok": True,
                "message": "✅ Цена лота {} теперь ${}.".format(
                    name, m.dotted(amount)),
                "user": _user_json(uid)}


def _try_photo(uid, code):
    m = botmod
    key = (int(uid), str(code))
    try:
        key = key + (
            str(m.house_effective_code(uid) or ""),
            str(m.skin_now.get(uid) or ""),
            tuple(sorted(str(p.get("code")) for p in m.player_pets(uid))),
        )
    except Exception:
        pass
    with _LOCK:
        data = _TRY_CACHE.get(key)
        if data is not None:
            _TRY_CACHE.move_to_end(key)
            return data
    photo = None
    try:
        photo = m.lot_photo(code, uid, try_on=True)
    except Exception as err:
        print("MINIAPP TRY PHOTO FAIL: {}: {}".format(
            type(err).__name__, err), flush=True)
    if photo is None:
        try:
            photo = m.market_photo(code)
        except Exception:
            photo = None
    if photo is None:
        return None
    if isinstance(photo, (bytes, bytearray)):
        data = bytes(photo)
    else:
        try:
            photo.seek(0)
        except Exception:
            pass
        data = photo.read()
    with _LOCK:
        _TRY_CACHE[key] = data
        _TRY_CACHE.move_to_end(key)
        while len(_TRY_CACHE) > _TRY_CACHE_LIMIT:
            _TRY_CACHE.popitem(last=False)
    return data


def _image_for_lot(lot_id, try_on=False, uid=None):
    with _LOCK:
        m = botmod
        lot = m.lot_by_id(int(lot_id))
        if lot is None:
            return None
        code = str(lot.get("code") or "")
    if try_on and uid is not None:
        return _try_photo(uid, code)
    try:
        photo = m.market_photo(code)
    except Exception:
        photo = None
    if photo is None:
        return None
    if isinstance(photo, (bytes, bytearray)):
        return bytes(photo)
    try:
        photo.seek(0)
    except Exception:
        pass
    return photo.read()


def _image_for_code(code):
    with _LOCK:
        m = botmod
        code = str(code or "")
        known = (m.skin_by_code(code) is not None
                 or m.pet_by_code(code) is not None
                 or m.resale_house(code) is not None)
    if not known:
        return None
    try:
        photo = m.market_photo(code)
    except Exception:
        photo = None
    if photo is None:
        return None
    if isinstance(photo, (bytes, bytearray)):
        return bytes(photo)
    try:
        photo.seek(0)
    except Exception:
        pass
    return photo.read()


class Handler(BaseHTTPRequestHandler):
    server_version = "MultiToolMiniApp/1.0"

    def log_message(self, fmt, *args):
        return

    def header(self, name):
        return self.headers.get(name, "")

    def _parse_query(self):
        parsed = urllib.parse.urlsplit(self.path)
        self.path = parsed.path
        self.query = urllib.parse.parse_qs(parsed.query,
                                           keep_blank_values=True)

    def _send(self, status, body, content_type, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._send(status, body, "application/json; charset=utf-8",
                   {"Cache-Control": "no-store"})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except Exception:
            length = 0
        if length <= 0 or length > 131072:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        try:
            self._parse_query()
            path = self.path
            if path in ("/", "/index.html"):
                try:
                    with open(_INDEX_FILE, "rb") as f:
                        html_data = f.read()
                except Exception as err:
                    self._send(500, "Mini App не найден: {}".format(err),
                               "text/plain; charset=utf-8")
                    return
                self._send(200, html_data, "text/html; charset=utf-8",
                           {"Cache-Control": "no-store"})
                return
            if path in ("/bank", "/bank.html"):
                try:
                    with open(_BANK_FILE, "rb") as f:
                        html_data = f.read()
                except Exception as err:
                    self._send(500, "Банк не найден: {}".format(err),
                               "text/plain; charset=utf-8")
                    return
                self._send(200, html_data, "text/html; charset=utf-8",
                           {"Cache-Control": "no-store"})
                return
            if path in ("/beta", "/beta.html", "/crash", "/crash.html"):
                try:
                    with open(_CRASH_FILE, "rb") as f:
                        html_data = f.read()
                except Exception as err:
                    self._send(500, "Ракетка не найдена: {}".format(err),
                               "text/plain; charset=utf-8")
                    return
                self._send(200, html_data, "text/html; charset=utf-8",
                           {"Cache-Control": "no-store"})
                return
            if path == "/health":
                self._json(200, {"ok": True, "build": getattr(botmod, "BUILD", "")})
                return
            if path == "/api/bank":
                self._json(200, _bank(self))
                return
            if path == "/api/crash/state":
                self._json(200, _crash_state(self))
                return
            if path == "/api/crash/avatar":
                try:
                    avatar_uid = int((self.query.get("uid") or ["0"])[0])
                except Exception:
                    avatar_uid = 0
                data, ctype = _crash_avatar(avatar_uid)
                if not data:
                    self._send(404, b"", "image/jpeg",
                               {"Cache-Control": "no-store"})
                    return
                self._send(200, data, ctype or "image/jpeg",
                           {"Cache-Control": "public, max-age=3600"})
                return
            if path == "/api/bank/chart":
                data = _bank_chart(self)
                if not data:
                    self._json(404, {"ok": False, "error": "График недоступен."})
                    return
                self._send(200, data, "image/jpeg",
                           {"Cache-Control": "no-store"})
                return
            if path == "/api/bank/photo":
                data, ctype = _bank_photo(self)
                if not data:
                    self._json(404, {"ok": False, "error": "Фото банка недоступно."})
                    return
                self._send(200, data, ctype or "image/jpeg",
                           {"Cache-Control": "no-store"})
                return
            if path == "/api/market":
                self._json(200, _market(self))
                return
            if path == "/api/my":
                self._json(200, _my(self))
                return
            if path.startswith("/api/img/lot/"):
                try:
                    lot_id = int(path.rsplit("/", 1)[1])
                except Exception:
                    self._json(400, {"ok": False, "error": "Некорректный лот."})
                    return
                data = _image_for_lot(lot_id, try_on=False)
                if not data:
                    self._json(404, {"ok": False, "error": "Картинка не найдена."})
                    return
                self._send(200, data, "image/jpeg",
                           {"Cache-Control": "no-store"})
                return
            if path.startswith("/api/img/try/"):
                try:
                    lot_id = int(path.rsplit("/", 1)[1])
                except Exception:
                    self._json(400, {"ok": False, "error": "Некорректный лот."})
                    return
                with _LOCK:
                    uid = _auth(self.header("X-Telegram-Init-Data"))
                data = _image_for_lot(lot_id, try_on=True, uid=uid)
                if not data:
                    self._json(404, {"ok": False, "error": "Картинка не найдена."})
                    return
                self._send(200, data, "image/jpeg",
                           {"Cache-Control": "no-store"})
                return
            if path.startswith("/api/img/item/"):
                code = urllib.parse.unquote(path.rsplit("/", 1)[1])
                data = _image_for_code(code)
                if not data:
                    self._json(404, {"ok": False, "error": "Картинка не найдена."})
                    return
                self._send(200, data, "image/jpeg",
                           {"Cache-Control": "public, max-age=3600"})
                return
            self._json(404, {"ok": False, "error": "Не найдено"})
        except ApiError as err:
            self._json(err.status, {"ok": False, "error": err.message,
                                    "code": err.code})
        except Exception as err:
            print("MINIAPP GET FAIL: {}: {}\n{}".format(
                type(err).__name__, err, traceback.format_exc()), flush=True)
            self._json(500, {"ok": False, "error": "Ошибка сервера"})

    def do_POST(self):
        try:
            self._parse_query()
            body = self._read_json()
            if self.path == "/api/bank/account":
                self._json(200, _bank_account(self, body))
                return
            if self.path == "/api/bank/mlk":
                self._json(200, _bank_mlk(self, body))
                return
            if self.path == "/api/bank/kopilka":
                self._json(200, _bank_kopilka(self, body))
                return
            if self.path == "/api/crash/bet":
                self._json(200, _crash_bet(self, body))
                return
            if self.path == "/api/crash/cashout":
                self._json(200, _crash_cashout(self, body))
                return
            if self.path == "/api/crash/cancel":
                self._json(200, _crash_cancel(self, body))
                return
            if self.path == "/api/buy":
                self._json(200, _buy(self, body))
                return
            if self.path == "/api/list":
                self._json(200, _list_lot(self, body))
                return
            if self.path == "/api/unlist":
                self._json(200, _unlist(self, body))
                return
            if self.path == "/api/reprice":
                self._json(200, _reprice(self, body))
                return
            self._json(404, {"ok": False, "error": "Не найдено"})
        except ApiError as err:
            self._json(err.status, {"ok": False, "error": err.message,
                                    "code": err.code})
        except Exception as err:
            print("MINIAPP POST FAIL: {}: {}\n{}".format(
                type(err).__name__, err, traceback.format_exc()), flush=True)
            self._json(500, {"ok": False, "error": "Ошибка сервера"})


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_server():
    global _SERVER
    if _SERVER is not None:
        return _SERVER
    port_raw = (os.environ.get("MINIAPP_PORT")
                or os.environ.get("PORT") or "3000")
    try:
        port = int(str(port_raw).strip())
    except Exception:
        port = 3000
    try:
        server = _ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except Exception as err:
        print("MINIAPP START FAIL: {}: {}".format(
            type(err).__name__, err), flush=True)
        return None
    _SERVER = server
    thread = threading.Thread(target=server.serve_forever,
                              name="miniapp-http", daemon=True)
    thread.start()
    try:
        with _LOCK:
            _crash_tick()
        _ensure_crash_loop()
    except Exception as err:
        print("CRASH START FAIL: {}: {}".format(
            type(err).__name__, err), flush=True)
    print("MINIAPP: HTTP сервер запущен на 0.0.0.0:{} (url={})".format(
        port, public_url() or "не задан"), flush=True)
    return server
