"""
Подпроект «Прорабчик» (mod_prorab.py) — с версии 9.0, расходы стройки — с 9.1.

Бот встроен в модуль (как в «Счетах»): фоновый поток опрашивает Telegram
(long-polling на стандартной библиотеке, без установки пакетов на сервере).
Токен бота и владельцы задаются в самом разделе (под паролем сайта); привязка
рабочего чата — командой /here в Telegram.

Суть: бот сидит в чате, где обсуждают стройку склада. Любой участник
привязанного чата пишет «Расход - наименование - сумма» → бот разбирает
сообщение, ИИ ядра относит расход к категории стройки (список категорий
настраивается в разделе, исправления категорий на сайте идут ИИ в пример) →
запись в базу расходов (дата, наименование, сумма, категория, кто прислал).
/total — итоги по категориям.

Данные: prorab_expenses.json ({seq, items:[{id,date,name,amount,category,
cat_manual,ai_why,by,chat,at,src}]}); настройки: prorab_config.json
({token, bot_username, owner_ids, chat_id, offset, categories}).
"""

import io
import os
import re
import csv
import json
import time
import threading
import datetime
import urllib.request
import urllib.parse
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")
TG_API = "https://api.telegram.org"
OTHER = "Прочее"
DEFAULT_CATEGORIES = [
    "Проектирование и документация",
    "Земляные работы и фундамент",
    "Металлоконструкции и каркас",
    "Стены и утепление",
    "Кровля",
    "Полы",
    "Ворота, окна и двери",
    "Электрика и освещение",
    "Водоснабжение и канализация",
    "Отопление и вентиляция",
    "Пожарная безопасность и охрана",
    "Благоустройство и территория",
    "Техника, инструмент и аренда",
    "Оплата работ (бригады)",
    "Доставка и логистика",
    OTHER,
]

# Сумма: «12 500», «12500 руб», «3,5 тыс», «45к», «1,2 млн»
AMT = (r"(?P<amt>\d[\d  ]*(?:[.,]\d+)?)\s*"
       r"(?P<mul>тыс\.?|т\.|к|k|млн\.?)?\s*"
       r"(?:₽|р\.?|руб\w*\.?|rub)?")
# сумма в конце: «цемент М500 - 12 500», «доски, 3,5 тыс», «кран сумма 15000р».
# Перед числом — пробел или « - »/«:»/«,»; «ПАГ-16» суммой не считается.
END_RE = re.compile(
    r"^(?P<name>.+?)(?:\s*[-–—]\s+|\s+[-–—]?\s*|\s*[:,]\s*)(?:сумма\s*[-–—:]?\s*)?"
    + AMT + r"\s*$", re.I | re.S)
# сумма в начале: «501500 Оплата услуг прораба», «30 000 - блоки ФБС»
START_RE = re.compile(
    r"^(?:сумма\s*)?" + AMT + r"(?:\s*[-–—:,]\s*|\s+)(?P<name>\D.*?)\s*$", re.I | re.S)
PREFIX_RE = re.compile(r"^\s*расход\w*\s*[-–—:]?\s*", re.I)
BULLET_RE = re.compile(r"^\s*(?:[-–—•*·]+|\d{1,3}[.)])\s+")


def _amount(m):
    raw = re.sub(r"[  ]", "", m.group("amt")).replace(",", ".")
    try:
        amount = float(raw)
    except ValueError:
        return 0
    mul = (m.group("mul") or "").lower()
    if mul.startswith("млн"):
        amount *= 1_000_000
    elif mul:
        amount *= 1000
    return round(amount, 2)


def parse_line(line):
    """Одна строка расхода (без слова «Расход») → (name, amount) или None.
    Сумма может стоять в начале или в конце строки."""
    line = (line or "").strip()
    found = []
    for rx in (END_RE, START_RE):
        m = rx.match(line)
        if m:
            name = m.group("name").strip(" -–—:,.;")
            amount = _amount(m)
            if name and amount > 0:
                found.append((name[:300], amount))
    if not found:
        return None
    # подошли оба варианта («2 мешка цемента 500», «3072000 плиты ПАГ 16») —
    # суммой считаем большее число
    return max(found, key=lambda x: x[1])


def parse_expenses(text):
    """Сообщение «Расход …» → (список (name, amount), список нераспознанных строк).
    Одна строка: «Расход - цемент - 12 500». Пачка: первая строка «Расход»,
    дальше по строке на расход."""
    text = (text or "").strip()
    m = PREFIX_RE.match(text)
    if not m:
        return [], []
    body = text[m.end():]
    items, bad = [], []
    for ln in body.splitlines():
        ln = BULLET_RE.sub("", ln).strip()
        if not ln:
            continue
        r = parse_line(ln)
        if r:
            items.append(r)
        else:
            bad.append(ln)
    return items, bad


def parse_expense(text):
    """Совместимость: один расход или None."""
    items, bad = parse_expenses(text)
    return items[0] if len(items) == 1 and not bad else None


def fmt_money(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return str(x)
    s = f"{x:,.2f}".replace(",", " ").replace(".", ",")
    if s.endswith(",00"):
        s = s[:-3]
    return s + " ₽"


def register(ctx):
    app = ctx["app"]
    check_auth = ctx["check_auth"]
    lock = ctx["lock"]
    jsonify = ctx["jsonify"]
    request = ctx["request"]
    log = ctx.get("log")
    DATA = ctx["data_dir"]
    DATA_PATH = os.path.join(DATA, "prorab_expenses.json")
    CONFIG_PATH = os.path.join(DATA, "prorab_config.json")

    def warn(msg):
        try:
            (log.warning if log else print)(f"prorab: {msg}")
        except Exception:
            pass

    def now_msk():
        return datetime.datetime.now(TZ)

    def read_json(path, default):
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return default

    def write_json(path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    # ---------- Настройки ----------

    def load_config():
        cfg = read_json(CONFIG_PATH, {})
        cfg.setdefault("owner_ids", [])
        if not cfg.get("categories"):
            cfg["categories"] = list(DEFAULT_CATEGORIES)
        return cfg

    def config_set(key, value):
        with lock:
            cfg = load_config()
            cfg[key] = value
            write_json(CONFIG_PATH, cfg)

    # ---------- Хранилище расходов ----------

    def load():
        data = read_json(DATA_PATH, {})
        data.setdefault("seq", 0)
        data.setdefault("items", [])
        return data

    def find(items, iid):
        return next((x for x in items if x["id"] == iid), None)

    # ---------- ИИ: категория ----------

    def classify_many(pairs):
        """[(name, amount)] → [(category, why)] одним запросом (пачками по 40)."""
        cats = load_config()["categories"]
        fallback = OTHER if OTHER in cats else cats[-1]
        client, model = ctx.get("client"), ctx.get("model")
        if client is None or not model:
            return [(fallback, "ИИ недоступен")] * len(pairs)
        examples = [x for x in load()["items"] if x.get("cat_manual")][-60:]
        ex_txt = "\n".join(f"- {x['name']} → {x['category']}" for x in examples)
        low = {c.lower(): c for c in cats}
        out = []
        for k in range(0, len(pairs), 40):
            part = pairs[k:k + 40]
            lst = "\n".join(f"{i}. «{n}», сумма {fmt_money(a)}"
                            for i, (n, a) in enumerate(part))
            prompt = (
                "Идёт строительство склада. В рабочий чат прислали расходы. Отнеси "
                "КАЖДЫЙ к ОДНОЙ категории строго из списка (написание как в списке).\n\n"
                "Категории:\n" + "\n".join(f"- {c}" for c in cats) +
                (f"\n\nКак владелец уже распределял похожие расходы (следуй этому):\n{ex_txt}"
                 if ex_txt else "") +
                f"\n\nРасходы:\n{lst}\n\n"
                "Ответь ТОЛЬКО JSON-массивом, по элементу на расход: "
                "[{\"i\": номер, \"category\": \"...\", \"why\": \"кратко по-русски\"}]")
            res = {}
            try:
                msg = client.messages.create(
                    model=model, max_tokens=200 + 120 * len(part),
                    messages=[{"role": "user", "content": prompt}])
                if ctx.get("add_cost"):
                    ctx["add_cost"](msg)
                txt = (ctx["extract_text"](msg) if ctx.get("extract_text")
                       else "".join(getattr(x, "text", "") for x in msg.content))
                m = re.search(r"\[.*\]", txt or "", re.S)
                for r in (json.loads(m.group(0)) if m else []):
                    try:
                        res[int(r.get("i"))] = r
                    except (TypeError, ValueError, AttributeError):
                        pass
                err = ""
            except Exception as e:
                warn(f"classify: {e}")
                err = f"ошибка ИИ: {e}"
            for i in range(len(part)):
                r = res.get(i) or {}
                cat = low.get(str(r.get("category") or "").strip().lower()) or fallback
                out.append((cat, str(r.get("why") or err)[:300]))
        return out

    def classify(name, amount):
        return classify_many([(name, amount)])[0]

    def add_expenses(pairs, by, chat, src, date=None):
        cats = classify_many(pairs)
        now = now_msk()
        added = []
        with lock:
            store = load()
            for (name, amount), (cat, why) in zip(pairs, cats):
                store["seq"] += 1
                item = {
                    "id": store["seq"],
                    "date": date or now.strftime("%d.%m.%Y"),
                    "name": name, "amount": amount, "category": cat,
                    "cat_manual": False, "ai_why": why,
                    "by": by, "chat": chat,
                    "at": now.strftime("%d.%m.%Y %H:%M"), "src": src[:1000],
                }
                store["items"].append(item)
                added.append(item)
            write_json(DATA_PATH, store)
        return added

    def add_expense(name, amount, by, chat, src, date=None):
        return add_expenses([(name, amount)], by, chat, src, date)[0]

    MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль",
              "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

    def totals_text():
        """/total: всё за текущий год — по категориям и по месяцам."""
        items = load()["items"]
        year = now_msk().strftime("%Y")
        yi = [x for x in items if str(x.get("date", "")).endswith("." + year)]
        if not yi:
            return f"За {year} год расходов пока нет."
        by_cat, by_month = {}, {}
        for x in yi:
            by_cat[x["category"]] = by_cat.get(x["category"], 0) + x["amount"]
            mm = str(x["date"])[3:5]
            by_month[mm] = by_month.get(mm, 0) + x["amount"]
        lines = [f"📊 Расходы на стройку склада за {year} год: "
                 f"{fmt_money(sum(by_cat.values()))} (записей: {len(yi)})", "",
                 "По категориям:"]
        for c, v in sorted(by_cat.items(), key=lambda kv: -kv[1]):
            lines.append(f"• {c}: {fmt_money(v)}")
        lines += ["", "По месяцам:"]
        for mm in sorted(by_month):
            try:
                name = MONTHS[int(mm) - 1]
            except (ValueError, IndexError):
                name = mm
            lines.append(f"• {name}: {fmt_money(by_month[mm])}")
        if len(yi) < len(items):
            lines += ["", "За всё время: " + fmt_money(sum(x["amount"] for x in items))]
        return "\n".join(lines)

    # ---------- Telegram (long-polling на urllib) ----------

    def tg(token, method, params=None, timeout=35):
        url = f"{TG_API}/bot{token}/{method}"
        data = urllib.parse.urlencode(params or {}).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def reply(token, chat_id, msg, text):
        try:
            tg(token, "sendMessage", {
                "chat_id": chat_id, "text": text,
                "reply_to_message_id": msg.get("message_id")}, timeout=20)
        except Exception as e:
            warn(f"sendMessage: {e}")

    HELP = ("👷 Я Прорабчик — веду расходы на стройку склада.\n\n"
            "Напишите в чат:\nРасход - наименование - сумма\n"
            "Например: Расход - цемент М500 20 мешков - 12 500\n\n"
            "Я сам определю категорию и запишу расход в базу с сегодняшней датой.\n"
            "Сумму можно писать «12500», «12 500 руб», «3,5 тыс».\n"
            "Можно пачкой: первая строка «Расход», дальше по строке на расход "
            "(сумма в начале или в конце строки).\n"
            "/total — итоги за год по категориям и месяцам.")

    def handle_update(token, msg):
        if not msg:
            return
        cfg = load_config()
        owners = set(cfg.get("owner_ids") or [])
        bound = cfg.get("chat_id")
        chat = msg.get("chat") or {}
        frm = msg.get("from") or {}
        chat_id = chat.get("id")
        uid = frm.get("id")
        text = (msg.get("text") or "").strip()
        is_owner = uid in owners
        in_bound = bound is not None and str(chat_id) == str(bound)
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

        if cmd in ("/start", "/help"):
            reply(token, chat_id, msg,
                  HELP if (is_owner or in_bound) else f"Доступа нет. Ваш id: {uid}")
            return
        if cmd == "/here":
            if is_owner:
                config_set("chat_id", chat_id)
                reply(token, chat_id, msg, "✅ Этот чат привязан к Прорабчику.\n\n" + HELP)
            else:
                reply(token, chat_id, msg,
                      "Привязать чат может только владелец (задаётся на сайте).")
            return
        if cmd == "/id":
            reply(token, chat_id, msg, f"Ваш id: {uid}\nID этого чата: {chat_id}")
            return

        if not (is_owner or in_bound):
            return  # в чужих чатах/от посторонних молчим
        if cmd == "/total":
            reply(token, chat_id, msg, totals_text())
            return
        if not re.match(r"^\s*расход", text, re.I):
            return  # обычная болтовня в чате стройки — не наше
        pairs, bad = parse_expenses(text)
        if not pairs:
            reply(token, chat_id, msg,
                  "Не понял расход 🤔 Напишите так:\nРасход - наименование - сумма\n"
                  "Например: Расход - доска 50×150, 2 куба - 38 000\n\n"
                  "Или пачкой: первая строка «Расход», дальше по строке на расход:\n"
                  "Расход\n501500 Оплата услуг прораба\nБытовка 44000")
            return
        who = (frm.get("first_name", "") + " " + frm.get("last_name", "")).strip()
        by = who or (f"@{frm.get('username')}" if frm.get("username") else str(uid))
        chat_title = chat.get("title") or chat.get("first_name") or str(chat_id)
        try:
            added = add_expenses(pairs, by, chat_title, text)
        except Exception as e:
            reply(token, chat_id, msg, f"Ошибка записи: {e}")
            return
        reply(token, chat_id, msg, added_text(added, bad))

    def added_text(added, bad):
        if len(added) == 1 and not bad:
            it = added[0]
            return (f"✅ Записал расход №{it['id']}\n"
                    f"{it['date']} · {it['name']} · {fmt_money(it['amount'])}\n"
                    f"Категория: {it['category']}")
        lines = [f"✅ Записал расходов: {len(added)} на "
                 f"{fmt_money(sum(x['amount'] for x in added))} ({added[0]['date']})", ""]
        for it in added:
            lines.append(f"№{it['id']} {it['name']} — {fmt_money(it['amount'])} → {it['category']}")
        if bad:
            lines += ["", "⚠ Не понял строки (не записаны, нужна сумма):"]
            lines += [f"• {b}" for b in bad]
        out, total = [], 0
        for ln in lines:  # лимит Telegram 4096 символов
            if total + len(ln) > 3900:
                out.append("… остальное — в разделе «Прорабчик» на сайте.")
                break
            out.append(ln)
            total += len(ln) + 1
        return "\n".join(out)

    def poller():
        while True:
            try:
                cfg = load_config()
                token = cfg.get("token")
                if not token:
                    time.sleep(5)
                    continue
                offset = cfg.get("offset")
                if offset is None:  # свежий токен — пропускаем накопившееся
                    try:
                        ups = tg(token, "getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
                        res = ups.get("result") or []
                        offset = (res[-1]["update_id"] + 1) if res else 0
                    except Exception:
                        offset = 0
                    config_set("offset", offset)
                ups = tg(token, "getUpdates", {
                    "offset": offset, "timeout": 25,
                    "allowed_updates": json.dumps(["message"])}, timeout=35)
                if not ups.get("ok"):
                    time.sleep(5)
                    continue
                for u in ups.get("result", []):
                    offset = u["update_id"] + 1
                    config_set("offset", offset)  # до обработки — без дублей при сбое
                    try:
                        handle_update(token, u.get("message") or {})
                    except Exception as e:
                        warn(f"handle: {e}")
            except Exception as e:
                warn(f"poller: {e}")
                time.sleep(5)

    threading.Thread(target=poller, daemon=True, name="prorab-poller").start()

    # ---------- API ----------

    def denied():
        return jsonify({"error": "Неверный пароль"}), 401

    @app.get("/api/prorab")
    def api_prorab():
        if not check_auth(request):
            return denied()
        return jsonify({"items": list(reversed(load()["items"])),
                        "categories": load_config()["categories"]})

    @app.post("/api/prorab_add")
    def api_prorab_add():
        if not check_auth(request):
            return denied()
        d = request.get_json(force=True) or {}
        name = str(d.get("name") or "").strip()[:300]
        try:
            amount = round(float(str(d.get("amount") or "").replace(" ", "")
                                 .replace(" ", "").replace(",", ".")), 2)
        except ValueError:
            return jsonify({"error": "Сумма — число"}), 400
        if not name or amount <= 0:
            return jsonify({"error": "Нужны наименование и сумма"}), 400
        date = str(d.get("date") or "").strip()
        if date and not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", date):
            return jsonify({"error": "Дата — ДД.ММ.ГГГГ"}), 400
        item = add_expense(name, amount, "вручную (сайт)", "", f"{name} - {amount}",
                           date or None)
        return jsonify({"ok": True, "item": item})

    @app.post("/api/prorab_edit")
    def api_prorab_edit():
        if not check_auth(request):
            return denied()
        d = request.get_json(force=True) or {}
        with lock:
            store = load()
            it = find(store["items"], d.get("id"))
            if not it:
                return jsonify({"error": "Расход не найден"}), 404
            if "name" in d:
                it["name"] = str(d["name"] or "").strip()[:300]
            if "amount" in d:
                try:
                    it["amount"] = round(float(str(d["amount"]).replace(" ", "")
                                               .replace(" ", "").replace(",", ".")), 2)
                except ValueError:
                    return jsonify({"error": "Сумма — число"}), 400
            if "date" in d:
                v = str(d["date"] or "").strip()
                if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", v):
                    return jsonify({"error": "Дата — ДД.ММ.ГГГГ"}), 400
                it["date"] = v
            if "category" in d:
                it["category"] = str(d["category"] or "").strip()[:120] or OTHER
                it["cat_manual"] = True  # пойдёт ИИ в пример
            write_json(DATA_PATH, store)
        return jsonify({"ok": True, "item": it})

    @app.post("/api/prorab_delete")
    def api_prorab_delete():
        if not check_auth(request):
            return denied()
        d = request.get_json(force=True) or {}
        with lock:
            store = load()
            n = len(store["items"])
            store["items"] = [x for x in store["items"] if x["id"] != d.get("id")]
            if len(store["items"]) == n:
                return jsonify({"error": "Расход не найден"}), 404
            write_json(DATA_PATH, store)
        return jsonify({"ok": True})

    @app.get("/api/prorab_csv")
    def api_prorab_csv():
        if not check_auth(request):
            return denied()
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["№", "Дата", "Наименование", "Сумма", "Категория", "Кто", "Записано"])
        for x in load()["items"]:
            w.writerow([x["id"], x["date"], x["name"],
                        fmt_money(x["amount"])[:-2].replace(" ", ""), x["category"],
                        x.get("by", ""), x.get("at", "")])
        return app.response_class("﻿" + buf.getvalue(),
                                  mimetype="text/csv; charset=utf-8")

    @app.post("/api/prorab_categories")
    def api_prorab_categories():
        if not check_auth(request):
            return denied()
        d = request.get_json(force=True) or {}
        cats = d.get("categories")
        if isinstance(cats, str):
            cats = cats.splitlines()
        seen, out = set(), []
        for c in cats or []:
            c = str(c).strip()[:120]
            if c and c.lower() not in seen:
                seen.add(c.lower())
                out.append(c)
        if not out:
            return jsonify({"error": "Список категорий пуст"}), 400
        config_set("categories", out)
        return jsonify({"ok": True, "categories": out})

    @app.get("/api/prorab_config")
    def api_prorab_config():
        if not check_auth(request):
            return denied()
        cfg = load_config()
        return jsonify({
            "has_token": bool(cfg.get("token")),
            "bot_username": cfg.get("bot_username") or "",
            "owner_ids": cfg.get("owner_ids") or [],
            "chat_id": cfg.get("chat_id"),
        })

    @app.post("/api/prorab_config")
    def api_prorab_config_set():
        if not check_auth(request):
            return denied()
        d = request.get_json(force=True) or {}
        with lock:
            cfg = load_config()
            if "owner_ids" in d:
                ids = d["owner_ids"]
                if isinstance(ids, str):
                    ids = [x for x in re.split(r"[,\s]+", ids) if x]
                try:
                    cfg["owner_ids"] = sorted({int(x) for x in ids})
                except (TypeError, ValueError):
                    return jsonify({"error": "ID — только числа через запятую"}), 400
            if "token" in d:
                token = str(d["token"] or "").strip()
                if not token:
                    cfg.pop("token", None)
                    cfg.pop("bot_username", None)
                else:
                    try:
                        me = tg(token, "getMe", {}, timeout=15)
                    except Exception as e:
                        return jsonify({"error": f"Не удалось проверить токен: {e}"}), 400
                    if not me.get("ok"):
                        return jsonify({"error": "Telegram отклонил токен"}), 400
                    cfg["token"] = token
                    cfg["bot_username"] = (me.get("result") or {}).get("username", "")
                    cfg["offset"] = None  # пропустить старые сообщения
            write_json(CONFIG_PATH, cfg)
        return jsonify({"ok": True, "bot_username": cfg.get("bot_username", ""),
                        "chat_id": cfg.get("chat_id")})

    # ---------- Оболочка ----------

    SECTION_HTML = """
  <h2 style="margin:0 0 4px">👷 Прорабчик — расходы на стройку склада</h2>
  <p class="hint" style="margin:0 0 12px">В рабочем чате пишут боту
    «<b>Расход - наименование - сумма</b>» — он сам определяет категорию и записывает
    расход сюда. Категорию можно поправить — бот учтёт это в следующий раз.</p>

  <details id="prbCfg" style="max-width:720px;margin-bottom:10px">
    <summary style="cursor:pointer;font-weight:600">⚙ Настройка бота <span id="prbBotStatus" class="hint"></span></summary>
    <div style="border:1px solid var(--line);border-radius:8px;padding:12px;margin-top:8px">
      <div class="hint" style="margin-bottom:8px">1) Создайте бота у @BotFather, выключите ему
        приватность (/setprivacy → Disable). 2) Вставьте токен. 3) Укажите свой Telegram ID
        (узнать — команда <code>/id</code> боту). 4) Добавьте бота в чат стройки и отправьте там
        <code>/here</code>.</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px">
        <input id="prbToken" type="password" placeholder="Токен бота от @BotFather" class="prbIn" style="flex:1;min-width:260px">
        <button onclick="prbSaveToken()">Подключить</button>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        <input id="prbOwners" placeholder="ID владельцев через запятую" class="prbIn" style="min-width:220px">
        <button onclick="prbSaveOwners()">Сохранить</button>
        <span class="hint" id="prbChatStatus"></span>
      </div>
      <div class="hint" id="prbCfgMsg" style="margin-top:6px"></div>
    </div>
  </details>

  <details id="prbCatBox" style="max-width:720px;margin-bottom:14px">
    <summary style="cursor:pointer;font-weight:600">🗂 Категории расходов</summary>
    <div style="border:1px solid var(--line);border-radius:8px;padding:12px;margin-top:8px">
      <div class="hint" style="margin-bottom:6px">По одной на строку. Из этого списка бот выбирает
        категорию. Уже записанные расходы не меняются.</div>
      <textarea id="prbCats" rows="12" class="prbIn" style="width:100%;box-sizing:border-box"></textarea>
      <div style="margin-top:6px"><button onclick="prbSaveCats()">Сохранить категории</button>
        <span class="hint" id="prbCatMsg"></span></div>
    </div>
  </details>

  <div class="bar" style="margin-bottom:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
    <input id="prbNDate" class="prbIn" placeholder="ДД.ММ.ГГГГ" title="пусто — сегодня" style="width:110px">
    <input id="prbNName" class="prbIn" placeholder="Наименование расхода" style="flex:1;min-width:220px">
    <input id="prbNSum" class="prbIn" placeholder="Сумма" style="width:110px">
    <button onclick="prbAdd()">+ Добавить расход</button>
    <span class="hint" id="prbAddMsg"></span>
  </div>
  <div class="bar" style="margin-bottom:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
    <select id="prbFCat" class="prbIn" onchange="renderProrab()"><option value="">Все категории</option></select>
    <select id="prbFMonth" class="prbIn" onchange="renderProrab()"><option value="">За всё время</option></select>
    <input id="prbFQ" class="prbIn" oninput="renderProrab()" placeholder="🔍 Поиск" style="min-width:180px">
    <span style="flex:1"></span>
    <button onclick="prbCsv()">⬇ Скачать для Excel (CSV)</button>
  </div>
  <div id="prbTotals" style="margin-bottom:12px"></div>
  <div id="prbList"><div class="hint">Загрузка…</div></div>
"""

    CSS = """
  .prbIn{padding:7px 9px;border:1px solid var(--line);border-radius:6px;font:inherit;background:var(--panel)}
  #prbList table,#prbTotals table{border-collapse:collapse}
  #prbList table{width:100%;max-width:1200px}
  #prbList th,#prbList td,#prbTotals td,#prbTotals th{border:1px solid var(--line);padding:5px 8px;
     text-align:left;vertical-align:top;font-size:14px}
  #prbList th,#prbTotals th{background:var(--bg);font-weight:600;white-space:nowrap}
  #prbList td.num,#prbTotals td.num{text-align:right;white-space:nowrap}
  #prbList input.ic,#prbList select.ic{width:100%;box-sizing:border-box;border:1px solid transparent;
     background:transparent;font:inherit;padding:3px 4px;border-radius:4px}
  #prbList input.ic:hover,#prbList select.ic:hover{border-color:var(--line)}
  #prbList input.ic:focus{border-color:var(--blue);background:var(--panel);outline:none}
  #prbList input.num{text-align:right}
  #prbList tr.man select.ic{color:#176b32;font-weight:600}
  #prbTotals tr.all td{font-weight:700}
  #prbTotals table{width:auto;min-width:460px}
"""

    JS = """
var PRB_ITEMS=[], PRB_CATS=[];
function prbEsc(s){return (s==null?'':s+'').replace(/[&<>"]/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
function prbMoney(x){var n=Number(x)||0;
  return n.toLocaleString('ru-RU',{maximumFractionDigits:2})+' ₽';}
function prbMonthKey(d){var m=/^\\d{2}\\.(\\d{2})\\.(\\d{4})$/.exec(d||''); return m?m[2]+'-'+m[1]:'';}
var PRB_MN=['январь','февраль','март','апрель','май','июнь','июль','август','сентябрь','октябрь','ноябрь','декабрь'];
function prbMonthName(k){var p=k.split('-'); return PRB_MN[+p[1]-1]+' '+p[0];}
function prbFillFilters(){
  var fc=document.getElementById('prbFCat'), fm=document.getElementById('prbFMonth');
  var cv=fc.value, mv=fm.value;
  var cats=PRB_CATS.slice();
  PRB_ITEMS.forEach(function(x){ if(cats.indexOf(x.category)<0) cats.push(x.category); });
  fc.innerHTML='<option value="">Все категории</option>'+cats.map(function(c){
    return '<option'+(c===cv?' selected':'')+'>'+prbEsc(c)+'</option>';}).join('');
  var ms={}; PRB_ITEMS.forEach(function(x){var k=prbMonthKey(x.date); if(k) ms[k]=1;});
  fm.innerHTML='<option value="">За всё время</option>'+Object.keys(ms).sort().reverse().map(function(k){
    return '<option value="'+k+'"'+(k===mv?' selected':'')+'>'+prbMonthName(k)+'</option>';}).join('');
}
function prbFiltered(withCat){
  var fc=document.getElementById('prbFCat').value, fm=document.getElementById('prbFMonth').value;
  var q=(document.getElementById('prbFQ').value||'').trim().toLowerCase();
  return PRB_ITEMS.filter(function(x){
    if(withCat && fc && x.category!==fc) return false;
    if(fm && prbMonthKey(x.date)!==fm) return false;
    if(q && ((x.name||'')+' '+(x.by||'')+' '+(x.category||'')).toLowerCase().indexOf(q)<0) return false;
    return true;
  });
}
function renderProrab(){
  var box=document.getElementById('prbList'); if(!box) return;
  // итоги по категориям (с учётом месяца/поиска, без фильтра категории)
  var base=prbFiltered(false), sums={}, all=0;
  base.forEach(function(x){ sums[x.category]=(sums[x.category]||0)+(+x.amount||0); all+=(+x.amount||0); });
  var keys=Object.keys(sums).sort(function(a,b){return sums[b]-sums[a];});
  var t=document.getElementById('prbTotals');
  t.innerHTML = keys.length ? '<table><thead><tr><th>Категория</th><th>Сумма</th><th>Доля</th></tr></thead><tbody>'
    + keys.map(function(k){return '<tr><td>'+prbEsc(k)+'</td><td class="num">'+prbMoney(sums[k])
      +'</td><td class="num">'+(all?Math.round(sums[k]*100/all):0)+'%</td></tr>';}).join('')
    + '<tr class="all"><td>Итого</td><td class="num">'+prbMoney(all)+'</td><td></td></tr></tbody></table>' : '';
  var items=prbFiltered(true);
  if(!items.length){ box.innerHTML='<div class="hint">'+(PRB_ITEMS.length?'Ничего не найдено.':'Расходов пока нет.')+'</div>'; return; }
  var h='<table><thead><tr><th>№</th><th>Дата</th><th>Наименование</th><th>Сумма, ₽</th>'
    +'<th>Категория</th><th>Кто прислал</th><th></th></tr></thead><tbody>';
  items.forEach(function(v){
    var cats=PRB_CATS.slice(); if(cats.indexOf(v.category)<0) cats.push(v.category);
    var sel='<select class="ic" onchange="prbEdit('+v.id+',\\'category\\',this)" title="'
      +prbEsc(v.cat_manual?'категория выбрана вручную':('ИИ: '+(v.ai_why||'')))+'">'
      +cats.map(function(c){return '<option'+(c===v.category?' selected':'')+'>'+prbEsc(c)+'</option>';}).join('')+'</select>';
    h+='<tr'+(v.cat_manual?' class="man"':'')+'><td class="num hint">'+v.id+'</td>'
      +'<td><input class="ic" style="width:96px" value="'+prbEsc(v.date)+'" onchange="prbEdit('+v.id+',\\'date\\',this)"></td>'
      +'<td><input class="ic" style="min-width:260px" value="'+prbEsc(v.name)+'" title="'+prbEsc(v.src||'')+'" onchange="prbEdit('+v.id+',\\'name\\',this)"></td>'
      +'<td><input class="ic num" style="width:110px" value="'+prbEsc(v.amount)+'" onchange="prbEdit('+v.id+',\\'amount\\',this)"></td>'
      +'<td style="min-width:220px">'+sel+'</td>'
      +'<td class="hint">'+prbEsc(v.by||'')+'<br>'+prbEsc(v.at||'')+'</td>'
      +'<td><button onclick="prbDel('+v.id+')" title="удалить">🗑</button></td></tr>';
  });
  box.innerHTML=h+'</tbody></table>';
}
async function loadProrab(){
  try{
    var d=await apiGet('/api/prorab'); PRB_ITEMS=d.items||[]; PRB_CATS=d.categories||[];
    var ta=document.getElementById('prbCats'); if(ta && document.activeElement!==ta) ta.value=PRB_CATS.join('\\n');
    prbFillFilters(); renderProrab();
  }catch(e){ var b=document.getElementById('prbList'); if(b) b.innerHTML='<div class="hint">Не удалось загрузить.</div>'; }
}
async function prbEdit(id,field,el){
  var b={id:id}; b[field]=el.value;
  try{ var r=await api('/api/prorab_edit',b); if(r.error){ alert(r.error); }
    loadProrab(); }catch(e){}
}
async function prbDel(id){
  if(!confirm('Удалить расход №'+id+'?')) return;
  try{ await api('/api/prorab_delete',{id:id}); loadProrab(); }catch(e){}
}
async function prbAdd(){
  var m=document.getElementById('prbAddMsg');
  var b={date:document.getElementById('prbNDate').value.trim(),
         name:document.getElementById('prbNName').value.trim(),
         amount:document.getElementById('prbNSum').value.trim()};
  if(!b.name||!b.amount){ m.textContent='Заполните наименование и сумму.'; return; }
  m.textContent='Определяю категорию…';
  try{ var r=await api('/api/prorab_add',b);
    if(r.error){ m.textContent=r.error; return; }
    m.textContent='Записано: '+r.item.category;
    document.getElementById('prbNName').value=''; document.getElementById('prbNSum').value='';
    loadProrab();
  }catch(e){ m.textContent='Не удалось сохранить.'; }
}
async function prbSaveCats(){
  var m=document.getElementById('prbCatMsg');
  try{ var r=await api('/api/prorab_categories',{categories:document.getElementById('prbCats').value});
    m.textContent=r.error?r.error:'Сохранено ('+r.categories.length+')'; if(!r.error) loadProrab();
  }catch(e){ m.textContent='Не удалось сохранить.'; }
}
async function prbCsv(){
  try{
    var res=await fetch('/api/prorab_csv',{headers:{'X-Auth':AUTH}});
    var url=URL.createObjectURL(await res.blob());
    var a=document.createElement('a'); a.href=url; a.download='rashody-stroyka.csv'; a.click();
    setTimeout(function(){URL.revokeObjectURL(url);},60000);
  }catch(e){ alert('Не удалось скачать'); }
}
async function prbLoadConfig(){
  try{
    var c=await apiGet('/api/prorab_config');
    var st=document.getElementById('prbBotStatus');
    if(st) st.textContent = c.has_token ? ('— подключён: @'+(c.bot_username||'?')) : '— не подключён';
    var cs=document.getElementById('prbChatStatus');
    if(cs) cs.textContent = c.chat_id ? ('Чат привязан (id '+c.chat_id+')') : 'Чат не привязан — отправьте боту /here в нужном чате';
    var ow=document.getElementById('prbOwners');
    if(ow && !ow.value) ow.value = (c.owner_ids||[]).join(', ');
  }catch(e){}
}
async function prbSaveToken(){
  var el=document.getElementById('prbToken'); var m=document.getElementById('prbCfgMsg');
  var t=(el.value||'').trim(); if(!t){ if(m) m.textContent='Вставьте токен.'; return; }
  if(m) m.textContent='Проверяю токен…';
  try{
    var r=await api('/api/prorab_config',{token:t});
    if(r.error){ if(m) m.textContent=r.error; return; }
    el.value=''; if(m) m.textContent='Готово: бот @'+(r.bot_username||'')+' подключён.';
    prbLoadConfig();
  }catch(e){ if(m) m.textContent='Не удалось сохранить.'; }
}
async function prbSaveOwners(){
  var el=document.getElementById('prbOwners'); var m=document.getElementById('prbCfgMsg');
  try{
    var r=await api('/api/prorab_config',{owner_ids:el.value||''});
    if(m) m.textContent = r.error ? r.error : 'Владельцы сохранены.';
  }catch(e){ if(m) m.textContent='Не удалось сохранить.'; }
}
window.onShow_prorab = function(){ loadProrab(); prbLoadConfig(); };
"""

    return {
        "id": "prorab",
        "title": "👷 Прорабчик",
        "section_html": SECTION_HTML,
        "css": CSS,
        "js": JS,
    }
