"""
Подпроект «Прорабчик» (mod_prorab.py) — с версии 9.0.

Каркас раздела + встроенный Telegram-бот (как в «Счетах»): фоновый поток
опрашивает Telegram (long-polling на стандартной библиотеке, без установки
пакетов на сервере). Токен бота и владельцы задаются в самом разделе (под
паролем сайта); привязка рабочего чата — командой /here в Telegram.

Пока бот умеет только служебные команды (/start, /help, /id, /here) и
складывает присланные ему текстовые сообщения в журнал раздела. Основная
логика — после описания задачи владельцем.

Данные: prorab.json ({seq, items}); настройки бота: prorab_config.json
({token, bot_username, owner_ids, chat_id, offset}).
"""

import os
import re
import json
import time
import threading
import datetime
import urllib.request
import urllib.parse
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")
TG_API = "https://api.telegram.org"
MAX_ITEMS = 2000


def register(ctx):
    app = ctx["app"]
    check_auth = ctx["check_auth"]
    lock = ctx["lock"]
    jsonify = ctx["jsonify"]
    request = ctx["request"]
    log = ctx.get("log")
    DATA = ctx["data_dir"]
    DATA_PATH = os.path.join(DATA, "prorab.json")
    CONFIG_PATH = os.path.join(DATA, "prorab_config.json")

    def warn(msg):
        try:
            (log.warning if log else print)(f"prorab: {msg}")
        except Exception:
            pass

    def now_msk():
        return datetime.datetime.now(TZ).strftime("%d.%m.%Y %H:%M")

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

    # ---------- Хранилище ----------

    def load():
        data = read_json(DATA_PATH, {})
        data.setdefault("seq", 0)
        data.setdefault("items", [])
        return data

    def add_item(text, by, chat_title):
        with lock:
            store = load()
            store["seq"] += 1
            item = {"id": store["seq"], "text": text[:4000], "by": by,
                    "chat": chat_title, "at": now_msk()}
            store["items"].append(item)
            store["items"] = store["items"][-MAX_ITEMS:]
            write_json(DATA_PATH, store)
        return item

    # ---------- Настройки бота ----------

    def load_config():
        cfg = read_json(CONFIG_PATH, {})
        cfg.setdefault("owner_ids", [])
        return cfg

    def config_set(key, value):
        with lock:
            cfg = load_config()
            cfg[key] = value
            write_json(CONFIG_PATH, cfg)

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

        if text.startswith("/start") or text.startswith("/help"):
            if is_owner or in_bound:
                reply(token, chat_id, msg,
                      "👷 Я Прорабчик. Пока я только учусь: записываю ваши сообщения "
                      "в раздел «Прорабчик» на сайте. Скоро научусь большему.")
            else:
                reply(token, chat_id, msg, f"Доступа нет. Ваш id: {uid}")
            return
        if text.startswith("/here"):
            if is_owner:
                config_set("chat_id", chat_id)
                reply(token, chat_id, msg, "✅ Этот чат привязан к Прорабчику.")
            else:
                reply(token, chat_id, msg,
                      "Привязать чат может только владелец (задаётся на сайте).")
            return
        if text.startswith("/id"):
            reply(token, chat_id, msg, f"Ваш id: {uid}\nID этого чата: {chat_id}")
            return

        if not (is_owner or in_bound):
            return  # в чужих чатах/от посторонних молчим
        if not text or text.startswith("/"):
            return
        name = (frm.get("first_name", "") + " " + frm.get("last_name", "")).strip()
        by = name or (f"@{frm.get('username')}" if frm.get("username") else str(uid))
        chat_title = chat.get("title") or chat.get("first_name") or str(chat_id)
        add_item(text, by, chat_title)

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
                    try:
                        handle_update(token, u.get("message") or {})
                    except Exception as e:
                        warn(f"handle: {e}")
                    config_set("offset", offset)
            except Exception as e:
                warn(f"poller: {e}")
                time.sleep(5)

    threading.Thread(target=poller, daemon=True, name="prorab-poller").start()

    # ---------- API ----------

    @app.get("/api/prorab")
    def api_prorab():
        if not check_auth(request):
            return jsonify({"error": "Неверный пароль"}), 401
        items = load()["items"]
        return jsonify({"items": list(reversed(items[-300:]))})

    @app.get("/api/prorab_config")
    def api_prorab_config():
        if not check_auth(request):
            return jsonify({"error": "Неверный пароль"}), 401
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
            return jsonify({"error": "Неверный пароль"}), 401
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
  <h2 style="margin:0 0 4px">👷 Прорабчик</h2>
  <p class="hint" style="margin:0 0 12px">Раздел в разработке. Бот уже можно подключить:
    сообщения, которые ему пишут в рабочий чат, появляются ниже.</p>

  <details id="prbCfg" style="max-width:720px;margin-bottom:14px">
    <summary style="cursor:pointer;font-weight:600">⚙ Настройка бота <span id="prbBotStatus" class="hint"></span></summary>
    <div style="border:1px solid var(--line);border-radius:8px;padding:12px;margin-top:8px">
      <div class="hint" style="margin-bottom:8px">1) Создайте бота у @BotFather, выключите ему
        приватность (/setprivacy → Disable). 2) Вставьте токен. 3) Укажите свой Telegram ID
        (узнать — команда <code>/id</code> боту). 4) Добавьте бота в чат и отправьте там
        <code>/here</code>.</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px">
        <input id="prbToken" type="password" placeholder="Токен бота от @BotFather" style="flex:1;min-width:260px;padding:7px 9px;border:1px solid var(--line);border-radius:6px;font:inherit">
        <button onclick="prbSaveToken()">Подключить</button>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        <input id="prbOwners" placeholder="ID владельцев через запятую" style="min-width:220px;padding:7px 9px;border:1px solid var(--line);border-radius:6px;font:inherit">
        <button onclick="prbSaveOwners()">Сохранить</button>
        <span class="hint" id="prbChatStatus"></span>
      </div>
      <div class="hint" id="prbCfgMsg" style="margin-top:6px"></div>
    </div>
  </details>

  <div id="prbList"><div class="hint">Загрузка…</div></div>
"""

    CSS = """
  #prbList table{border-collapse:collapse;width:100%;max-width:1100px}
  #prbList th,#prbList td{border:1px solid var(--line);padding:6px 8px;text-align:left;
                          vertical-align:top;font-size:14px}
  #prbList th{background:var(--bg);font-weight:600;white-space:nowrap}
  #prbList td.txt{white-space:pre-wrap}
"""

    JS = """
function prbEsc(s){return (s+'').replace(/[&<>"]/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
async function loadProrab(){
  var box=document.getElementById('prbList'); if(!box) return;
  try{
    var d=await apiGet('/api/prorab'); var items=d.items||[];
    if(!items.length){ box.innerHTML='<div class="hint">Сообщений пока нет.</div>'; return; }
    var h='<table><thead><tr><th>Когда</th><th>От кого</th><th>Сообщение</th></tr></thead><tbody>';
    items.forEach(function(v){
      h+='<tr><td class="hint" style="white-space:nowrap">'+prbEsc(v.at||'')+'</td>'
        +'<td>'+prbEsc(v.by||'')+'</td><td class="txt">'+prbEsc(v.text||'')+'</td></tr>';
    });
    box.innerHTML=h+'</tbody></table>';
  }catch(e){ box.innerHTML='<div class="hint">Не удалось загрузить.</div>'; }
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
