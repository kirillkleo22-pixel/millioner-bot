# -*- coding: utf-8 -*-
"""Telegram Mini App рынка: HTTP-сервер + API внутри процесса бота."""
import hashlib
import hmac
import io
import json
import os
import threading
import time
import traceback
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

botmod = None
_LOCK = threading.RLock()
_SERVER = None
_TRY_CACHE = OrderedDict()
_TRY_CACHE_LIMIT = 24
_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "miniapp.html")
_BANK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "bank.html")

CATEGORIES = [
    ("normal", "Обычные скины", "👕"),
    ("custom", "Кастом скины", "🧥"),
    ("npet", "Обычные петы", "🐾"),
    ("pet", "Кастом петы", "🐾"),
    ("house", "Дома", "🏠"),
]
CATEGORY_KEYS = tuple(k for k, _, _ in CATEGORIES)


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


def _bank_json(uid):
    m = botmod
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
        "total_text": m.dotted(balance + account + value),
    }


def _bank(handler):
    with _LOCK:
        uid = _auth(handler.header("X-Telegram-Init-Data"),
                    "Открой банк заново через команду /beta.")
        return _bank_json(uid)


def _bank_chart(handler):
    with _LOCK:
        m = botmod
        _auth(handler.header("X-Telegram-Init-Data"),
              "Открой банк заново через команду /beta.")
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
        _auth(handler.header("X-Telegram-Init-Data"),
              "Открой банк заново через команду /beta.")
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
        uid = _auth(handler.header("X-Telegram-Init-Data"),
                    "Открой банк заново через команду /beta.")
        if action not in ("put", "take"):
            raise ApiError(400, "Неизвестное действие.")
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
        if action == "put":
            if amount > balance:
                raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                    m.dotted(balance)))
            m.balances[uid] = balance - amount
            m.accounts[uid] = account + amount
            message = "✅ Положил ${} на счёт".format(m.dotted(amount))
        else:
            if amount > account:
                raise ApiError(400, "На счёте только ${}.".format(
                    m.dotted(account)))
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
        uid = _auth(handler.header("X-Telegram-Init-Data"),
                    "Открой банк заново через команду /beta.")
        if action not in ("buy", "sell"):
            raise ApiError(400, "Неизвестное действие.")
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
        if action == "buy":
            if price < 1:
                raise ApiError(400, "Курс $0 — покупать пока нельзя.")
            cost = qty * price
            if cost > balance:
                raise ApiError(400, "Недостаточно средств. В кармане ${}.".format(
                    m.dotted(balance)))
            m.balances[uid] = balance - cost
            m.mlk[uid] = coins + qty
            message = "✅ Купил {} MLK за ${}".format(
                m.dotted(qty), m.dotted(cost))
        else:
            if qty > coins:
                raise ApiError(400, "У тебя только {} MLK.".format(
                    m.dotted(coins)))
            income = qty * price
            m.mlk[uid] = coins - qty
            m.balances[uid] = balance + income
            message = "✅ Продал {} MLK за ${}".format(
                m.dotted(qty), m.dotted(income))
        m.save_data()
        result = _bank_json(uid)
        result["message"] = message
        return result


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
            if path == "/health":
                self._json(200, {"ok": True, "build": getattr(botmod, "BUILD", "")})
                return
            if path == "/api/bank":
                self._json(200, _bank(self))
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
    print("MINIAPP: HTTP сервер запущен на 0.0.0.0:{} (url={})".format(
        port, public_url() or "не задан"), flush=True)
    return server
