import hashlib, os, sys, threading, time, requests
from pathlib import Path

for line in (Path(__file__).parent / ".env").read_text(encoding="utf-8-sig").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

BASE = os.environ.get("SOLARMAN_BASE", "https://globalapi.solarmanpv.com")
STATES = {1: "онлайн", 2: "тривога", 3: "ОФЛАЙН"}
INTERVAL = int(os.environ.get("INTERVAL_SEC", "120"))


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


def notify(text):
    r = requests.get(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                     params={"chat_id": os.environ["TG_CHAT_ID"], "text": text}, timeout=20).json()
    if not r.get("ok"):
        print("Telegram sendMessage:", r.get("error_code"), r.get("description"), flush=True)


def current_data(token, sn):
    r = requests.post(f"{BASE}/device/v1.0/currentData", params={"language": "en"},
                      headers={"Authorization": f"bearer {token}"}, json={"deviceSn": sn}, timeout=20)
    r.raise_for_status()
    d = r.json()
    if not d.get("dataList"):
        raise RuntimeError(f"currentData: {d.get('code')} {d.get('msg')}")
    return d["dataList"]


def dump(sns):
    token = get_token()
    for sn in sns:
        print(f"== {sn} ==")
        for d in current_data(token, sn):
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
        state = device_state(token, sn)
        head = f"Інвертор {sn}: {STATES.get(state, state)}"
        if state == 3:
            lines.append(head + "\nДаних немає, інвертор не на зв'язку.")
            continue
        data = {d["key"]: d for d in current_data(token, sn)}
        volt = float(data[grid_key]["value"]) if grid_key in data else None
        soc = data.get("B_left_cap1", {}).get("value")
        load = data.get("E_Puse_t1", {}).get("value")
        bst = data.get("B_ST1", {}).get("value", "").strip()
        grid = "немає" if volt is not None and volt < grid_min else "є"
        lines.append(f"{head}\nМережа: {grid}" + (f", {volt:g} В" if volt is not None else "") +
                     f"\nБатарея: {soc}% ({bst})\nСпоживання всієї хати: {load} Вт"
                     f"\nСпожито за сьогодні: {data.get('Etdy_use1', {}).get('value')} кВт·год"
                     f"\nСонце зараз: {data.get('DPi_t1', {}).get('value')} Вт")
    return "\n\n".join(lines)


def bot_loop(sns, grid_key, grid_min):
    base = f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}"
    chat = str(os.environ["TG_CHAT_ID"])
    offset = None
    try:
        s = requests.post(f"{base}/sendMessage", json={"chat_id": chat, "text": "Монітор Solarman запущено", "reply_markup": KEYBOARD}, timeout=20).json()
        print("Telegram:", "ok" if s.get("ok") else f"ПОМИЛКА {s.get('error_code')} {s.get('description')}", flush=True)
    except Exception as e:
        print("Telegram недоступний:", e, flush=True)
    while True:
        try:
            r = requests.get(f"{base}/getUpdates", params={"timeout": 30, "offset": offset}, timeout=40).json()
            if not r.get("ok"):
                print("Telegram getUpdates:", r.get("error_code"), r.get("description"), flush=True)
                time.sleep(10)
                continue
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                if str(m.get("chat", {}).get("id")) != chat:
                    continue
                if m.get("text") in ("Статус", "/status", "/start"):
                    try:
                        text = status_text(sns, grid_key, grid_min)
                    except Exception as e:
                        text = f"Не вдалося отримати статус: {e}"
                    requests.post(f"{base}/sendMessage", json={"chat_id": chat, "text": text, "reply_markup": KEYBOARD}, timeout=20)
        except Exception as e:
            print("бот помилка:", e, flush=True)
            time.sleep(5)


def main():
    sns = [s.strip() for s in os.environ["SOLARMAN_DEVICE_SNS"].split(",") if s.strip()]
    grid_key, grid_min = os.environ.get("GRID_KEY"), float(os.environ.get("GRID_MIN_V", "50"))
    last, grid_last, grid_cnt = {}, {}, {}
    cached_token()
    threading.Thread(target=bot_loop, args=(sns, grid_key, grid_min), daemon=True).start()
    while True:
        try:
            token = cached_token()
            for sn in sns:
                state = device_state(token, sn)
                print(time.strftime("%H:%M:%S"), sn, state, flush=True)
                if sn in last and state != last[sn]:
                    notify(f"Пристрій {sn}: {STATES.get(state, state)}")
                last[sn] = state
                if grid_key and state != 3:
                    volt = next((float(d["value"]) for d in current_data(token, sn) if d["key"] == grid_key), None)
                    if volt is None:
                        continue
                    ok = volt >= grid_min
                    print(f"   мережа {volt} В", flush=True)
                    grid_cnt[sn] = grid_cnt.get(sn, 0) + 1 if ok != grid_last.get(sn, True) else 0
                    if grid_cnt[sn] >= 2:
                        grid_last[sn], grid_cnt[sn] = ok, 0
                        notify(f"{sn}: світло {'З`ЯВИЛОСЬ' if ok else 'ЗНИКЛО'} (мережа {volt} В)")
        except Exception as e:
            print("помилка:", e, flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if "--dump" in sys.argv:
        dump([s.strip() for s in os.environ["SOLARMAN_DEVICE_SNS"].split(",") if s.strip()])
    else:
        main()
