import hashlib, json, os, sys, threading, time, requests
from pathlib import Path

for line in (Path(__file__).parent / ".env").read_text(encoding="utf-8-sig").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

BASE = os.environ.get("SOLARMAN_BASE", "https://globalapi.solarmanpv.com")
STATES = {1: "онлайн", 2: "тривога", 3: "ОФЛАЙН"}
INTERVAL = int(os.environ.get("INTERVAL_SEC", "180"))


def get_token():
    body = {"appSecret": os.environ["SOLARMAN_APP_SECRET"], ("email" if "@" in os.environ["SOLARMAN_USER"] else "username"): os.environ["SOLARMAN_USER"],
            "password": hashlib.sha256(os.environ["SOLARMAN_PASSWORD"].encode()).hexdigest()}
    r = requests.post(f"{BASE}/account/v1.0/token", params={"appId": os.environ["SOLARMAN_APP_ID"], "language": "en"}, json=body, timeout=20)
    r.raise_for_status()
    d = r.json()
    if not d.get("access_token"):
        raise RuntimeError(f"токен не отримано: {d.get('code')} {d.get('msg')}")
    return d["access_token"]


def device_state(token, sn):
    r = requests.post(f"{BASE}/device/v1.0/communication", params={"language": "en"},
                      headers={"Authorization": f"bearer {token}"}, json={"deviceSn": sn}, timeout=20)
    r.raise_for_status()
    return r.json()["communication"]["deviceState"]


SUBS_FILE = Path(__file__).parent / "subscribers.json"
_subs_lock = threading.Lock()


def load_subs():
    subs = json.loads(SUBS_FILE.read_text(encoding="utf-8")) if SUBS_FILE.exists() else []
    for c in os.environ.get("TG_CHAT_ID", "").split(","):
        if c.strip() and c.strip() not in subs:
            subs.append(c.strip())
    return subs


def save_subs(subs):
    SUBS_FILE.write_text(json.dumps(subs), encoding="utf-8")


def tg(method, **payload):
    r = requests.post(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/{method}", json=payload, timeout=40).json()
    if not r.get("ok"):
        print(f"Telegram {method}:", r.get("error_code"), r.get("description"), flush=True)
    return r


def notify(text):
    with _subs_lock:
        subs = load_subs()
    for c in subs:
        try:
            tg("sendMessage", chat_id=c, text=text)
        except Exception as e:
            print("Telegram недоступний:", e, flush=True)


def fetch(token, sn):
    r = requests.post(f"{BASE}/device/v1.0/currentData", params={"language": "en"},
                      headers={"Authorization": f"bearer {token}"}, json={"deviceSn": sn}, timeout=20)
    r.raise_for_status()
    d = r.json()
    state = d.get("deviceState")
    if not d.get("dataList"):
        if state == 3:
            return state, {}
        raise RuntimeError(f"currentData: {d.get('code')} {d.get('msg')}")
    return state, {x["key"]: x for x in d["dataList"]}


def dump(sns):
    token = get_token()
    for sn in sns:
        print(f"== {sn} ==")
        for d in fetch(token, sn)[1].values():
            print(f'{d["key"]:<14} {d["name"]:<40} {d["value"]} {d.get("unit") or ""}')


_tok = {"v": None, "t": 0}
_lock = threading.Lock()
KEYBOARD = {"keyboard": [[{"text": "Статус"}]], "resize_keyboard": True, "is_persistent": True}


def cached_token():
    with _lock:
        if not _tok["v"] or time.time() - _tok["t"] > 50 * 86400:
            _tok["v"], _tok["t"] = get_token(), time.time()
        return _tok["v"]


def status_text(sns, grid_key, grid_min):
    lines = []
    for sn in sns:
        token = cached_token()
        state, data = fetch(token, sn)
        if state == 3:
            lines.append("Даних немає, інвертор не на зв'язку.")
            continue
        volt = float(data[grid_key]["value"]) if grid_key in data else None
        soc = data.get("B_left_cap1", {}).get("value")
        bst = data.get("B_ST1", {}).get("value", "").strip()
        grid = "немає" if volt is not None and volt < grid_min else "є"
        lines.append(f"Мережа: {grid}" + (f", {volt:g} В" if volt is not None else "") +
                     f"\nБатарея: {soc}% ({bst})")
    return "\n\n".join(lines)


def bot_loop(sns, grid_key, grid_min):
    password = os.environ.get("BOT_PASSWORD", "").strip()
    offset = None
    for c in load_subs():
        try:
            tg("sendMessage", chat_id=c, text="Монітор Solarman запущено", reply_markup=KEYBOARD)
        except Exception as e:
            print("Telegram недоступний:", e, flush=True)
    while True:
        try:
            r = requests.get(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/getUpdates", params={"timeout": 30, "offset": offset}, timeout=40).json()
            if not r.get("ok"):
                print("Telegram getUpdates:", r.get("error_code"), r.get("description"), flush=True)
                time.sleep(10)
                continue
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                chat, text = str(m.get("chat", {}).get("id")), (m.get("text") or "").strip()
                if not chat or not text:
                    continue
                with _subs_lock:
                    subs = load_subs()
                    parts = text.split(maxsplit=1)
                    cmd = parts[0].lower()
                    if cmd == "/start":
                        if chat not in subs and password and (len(parts) < 2 or parts[1] != password):
                            tg("sendMessage", chat_id=chat, text="Потрібен пароль: /start пароль")
                            continue
                        if chat not in subs:
                            subs.append(chat)
                            save_subs(subs)
                        tg("sendMessage", chat_id=chat, text="Ви підписані на сповіщення про світло. Кнопка Статус нижче.", reply_markup=KEYBOARD)
                        continue
                    if cmd == "/stop":
                        if chat in subs:
                            save_subs([c for c in subs if c != chat])
                        tg("sendMessage", chat_id=chat, text="Ви відписалися. Щоб підписатися знову: /start", reply_markup={"remove_keyboard": True})
                        continue
                    if chat not in subs:
                        continue
                if text in ("Статус", "/status"):
                    try:
                        reply = status_text(sns, grid_key, grid_min)
                    except Exception as e:
                        reply = f"Не вдалося отримати статус: {e}"
                    tg("sendMessage", chat_id=chat, text=reply, reply_markup=KEYBOARD)
        except Exception as e:
            print("бот помилка:", e, flush=True)
            time.sleep(5)


def main():
    sns = [s.strip() for s in os.environ["SOLARMAN_DEVICE_SNS"].split(",") if s.strip()]
    grid_key, grid_min = os.environ.get("GRID_KEY"), float(os.environ.get("GRID_MIN_V", "50"))
    last, grid_last = {}, {}
    cached_token()
    threading.Thread(target=bot_loop, args=(sns, grid_key, grid_min), daemon=True).start()
    while True:
        try:
            token = cached_token()
            for sn in sns:
                state, data = fetch(token, sn)
                print(time.strftime("%H:%M:%S"), sn, state, flush=True)
                if sn in last and state != last[sn]:
                    notify(f"Інвертор не на зв'язку (Solarman: {STATES.get(state, state)})" if state == 3 else f"Інвертор знову на зв'язку ({STATES.get(state, state)})")
                last[sn] = state
                if grid_key and state != 3 and grid_key in data:
                    volt = float(data[grid_key]["value"])
                    ok = volt >= grid_min
                    print(f"   мережа {volt} В", flush=True)
                    soc = data.get("B_left_cap1", {}).get("value")
                    if sn in grid_last and ok != grid_last[sn]:
                        notify(("Світло з'явилось" if ok else "Світло зникло") + f". Батарея: {soc}%")
                    grid_last[sn] = ok
        except Exception as e:
            print("помилка:", e, flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if "--dump" in sys.argv:
        dump([s.strip() for s in os.environ["SOLARMAN_DEVICE_SNS"].split(",") if s.strip()])
    else:
        main()
