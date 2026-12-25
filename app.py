"""
Vanar order dashboard for Fyers (runs on your own Windows VPS).

- Claude (or you) adds "ready trades" with every detail filled in.
- YOU press Place. Nothing is ever sent to Fyers without your click.
- One click sends one limit BUY order with its stop-loss and target attached
  (Fyers "TPSL" on an INTRADAY order).
- At most 2 placed trades a day. "Exit all" closes everything.
- Starts in PRACTICE mode: buttons work but no order is sent.

Start it with start.bat, then open http://127.0.0.1:8765 in Chrome on the VPS.
Only this computer can open it (it listens on 127.0.0.1 only).
"""

import csv
import hashlib
import io
import ipaddress
import socket
import json
import os
import secrets
import subprocess
import sys
import threading
import zipfile
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8765
HOST = "127.0.0.1"
MAX_TRADES_PER_DAY = 2
ORDER_TAG = "vanardash"
IST = timezone(timedelta(hours=5, minutes=30))
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
CONFIG_FILE = os.path.join(DATA, "config.json")      # your app ID + secret (stays on this PC)
TOKEN_FILE = os.path.join(DATA, "token.json")        # today's login token
TRADES_FILE = os.path.join(DATA, "ready_trades.json")
STATE_FILE = os.path.join(DATA, "state.json")        # mode + daily counter
LOG_FILE = os.path.join(DATA, "actions.log")
MASTER_FILE = os.path.join(DATA, "NSE_FO.csv")
MASTER_URL = "https://public.fyers.in/sym_details/NSE_FO.csv"
GH_REPO = "thyromaxlabs/vanar-fyers-dashboard"     # where the Update button gets new code
CODE_FILES = {"app.py", "index.html", "setup.bat", "start.bat", "install.bat", "install.ps1",
              "HOW-TO-SET-UP.txt", "VERSION"}

SESSION_KEY = secrets.token_hex(16)   # page must send this back; blocks other websites
TS = {"ip": None, "server": None}     # Tailscale (private link for your phone)
PHONE_SESSIONS = set()                # phone browsers that typed the right password
FAILS = {"n": 0, "until": 0}
LOCK = threading.Lock()
os.makedirs(DATA, exist_ok=True)


# ---------------------------------------------------------------- small helpers
def now():
    return datetime.now(IST)


def today():
    return now().strftime("%Y-%m-%d")


def load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def log(msg):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{now():%Y-%m-%d %H:%M:%S} {msg}\n")


def round_tick(x, tick=0.05):
    return round(round(float(x) / tick) * tick, 2)


def state():
    s = load(STATE_FILE, {})
    s.setdefault("practice", True)
    if s.get("day") != today():
        s["day"] = today()
        s["placed_live"] = 0
        s["placed_practice"] = 0
    return s


def market_window():
    t = now().strftime("%H:%M")
    wd = now().weekday() < 5
    return {
        "open": wd and "09:15" <= t <= "15:15",
        "entry_window": wd and "10:00" <= t <= "13:00",
        "time": now().strftime("%a %d %b, %I:%M %p"),
        "hhmm": t,
    }


# ---------------------------------------------------------------- symbol master
_master = {"day": None, "rows": {}, "tried": 0}


def master():
    """ticker -> {lot, tick}. Downloads Fyers' public list once a day."""
    if _master["day"] == today() or time.time() - _master["tried"] < 600:
        return _master["rows"]
    _master["tried"] = time.time()
    try:
        fresh = os.path.exists(MASTER_FILE) and \
            datetime.fromtimestamp(os.path.getmtime(MASTER_FILE), IST).strftime("%Y-%m-%d") == today()
        if not fresh:
            with urllib.request.urlopen(MASTER_URL, timeout=30) as r:
                data = r.read()
            with open(MASTER_FILE, "wb") as f:
                f.write(data)
        rows = {}
        with open(MASTER_FILE, "r", encoding="utf-8", errors="ignore") as f:
            for row in csv.reader(f):
                tick_col = next((i for i, v in enumerate(row) if v.startswith("NSE:")), None)
                if tick_col is None:
                    continue
                try:
                    rows[row[tick_col]] = {"lot": int(float(row[3])), "tick": float(row[4]) or 0.05}
                except Exception:
                    rows[row[tick_col]] = {"lot": None, "tick": 0.05}
        _master.update(day=today(), rows=rows)
    except Exception as e:
        log(f"symbol list download failed: {e}")
    return _master["rows"]


def option_symbol(t):
    strike = float(t["strike"])
    strike_txt = str(int(strike)) if strike.is_integer() else str(strike)
    return f"NSE:{t['stock'].upper()}{t['expiry'].upper()}{strike_txt}{t['opt'].upper()}"


# ---------------------------------------------------------------- Fyers
def cfg():
    return load(CONFIG_FILE, {})


def token():
    tk = load(TOKEN_FILE, {})
    return tk.get("access_token") if tk.get("day") == today() else None


def fyers():
    from fyers_apiv3 import fyersModel
    c = cfg()
    tk = token()
    if not (c.get("app_id") and tk):
        raise RuntimeError("Not logged in to Fyers today. Press 'Log in to Fyers' first.")
    return fyersModel.FyersModel(client_id=c["app_id"], token=tk, is_async=False, log_path=DATA)


def session_model():
    from fyers_apiv3 import fyersModel
    c = cfg()
    if not (c.get("app_id") and c.get("secret") and c.get("redirect_uri")):
        raise RuntimeError("Save your Fyers App ID, Secret and Redirect URL first (Settings).")
    return fyersModel.SessionModel(client_id=c["app_id"], secret_key=c["secret"],
                                   redirect_uri=c["redirect_uri"], response_type="code",
                                   state="vanardash", grant_type="authorization_code")


def finish_login(code_or_url):
    text = (code_or_url or "").strip()
    if "auth_code=" in text:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(text).query)
        text = (q.get("auth_code") or [""])[0]
    if not text:
        raise RuntimeError("No login code found in what you pasted.")
    sm = session_model()
    sm.set_token(text)
    r = sm.generate_token()
    if not r.get("access_token"):
        raise RuntimeError(f"Fyers did not accept the login: {r.get('message') or r}")
    save(TOKEN_FILE, {"day": today(), "access_token": r["access_token"]})
    log("logged in to Fyers")


def quotes_full(symbols):
    """symbol -> {lp, chp, bid, ask, vol} from Fyers (prices only, no orders)."""
    out = {}
    if not symbols or not token():
        return out
    try:
        r = fyers().quotes({"symbols": ",".join(sorted(set(symbols))[:50])})
        for d in r.get("d", []) or []:
            v = d.get("v") or {}
            if isinstance(v, dict) and "lp" in v:
                out[d.get("n")] = {"lp": v.get("lp"), "chp": v.get("chp"), "bid": v.get("bid"),
                                   "ask": v.get("ask"), "vol": v.get("volume")}
    except Exception as e:
        log(f"quotes failed: {e}")
    return out


def quotes(symbols):
    return {k: v["lp"] for k, v in quotes_full(symbols).items()}


INDEXES = {"nifty": "NSE:NIFTY50-INDEX", "vix": "NSE:INDIAVIX-INDEX"}


def history(all_days=False):
    """Paper results by day after charges, from this dashboard's own records."""
    days = {}
    for t in trades():
        p = t.get("paper") or {}
        if not p or p.get("open"):
            continue
        d = days.setdefault(t.get("added", "")[:10], {"day": t.get("added", "")[:10], "trades": 0, "wins": 0, "pnl": 0.0, "gross": 0.0})
        pnl = paper_net(p)
        d["gross"] = round(d["gross"] + paper_pnl(p), 2)
        d["trades"] += 1
        d["wins"] += 1 if pnl > 0 else 0
        d["pnl"] = round(d["pnl"] + pnl, 2)
    rows = sorted(days.values(), key=lambda x: x["day"], reverse=True)
    n = sum(r["trades"] for r in rows)
    return {"days": rows if all_days else rows[:20], "trades": n, "wins": sum(r["wins"] for r in rows),
            "pnl": round(sum(r["pnl"] for r in rows), 2)}


# ---------------------------------------------------------------- trades
def trades():
    return load(TRADES_FILE, [])


def check_trade(t):
    """Returns (order dict, problems list)."""
    problems = []
    for k in ("stock", "opt", "strike", "expiry", "qty", "limit", "sl", "target"):
        if str(t.get(k, "")).strip() == "":
            problems.append(f"missing {k}")
    if problems:
        return None, problems
    sym = option_symbol(t)
    rows = master()
    info = rows.get(sym)
    tick = (info or {}).get("tick") or 0.05
    if rows and not info:
        problems.append(f"{sym} is not in Fyers' symbol list. " + suggest(t, rows))
    qty = int(float(t["qty"]))
    if info and info.get("lot") and qty % info["lot"]:
        problems.append(f"quantity {qty} is not a multiple of lot size {info['lot']}")
    lp, sl, tg = round_tick(t["limit"], tick), round_tick(t["sl"], tick), round_tick(t["target"], tick)
    if not (0 < sl < lp < tg):
        problems.append("prices must be: stop < buy price < target")
    order = {
        "symbol": sym, "qty": qty, "type": 1, "side": 1, "productType": "INTRADAY",
        "limitPrice": lp, "stopPrice": 0, "validity": "DAY", "disclosedQty": 0,
        "offlineOrder": False, "isSliceOrder": False, "orderTag": ORDER_TAG,
        "stopLoss": round_tick(lp - sl, tick), "takeProfit": round_tick(tg - lp, tick),
    }
    return order, problems


def suggest(t, rows):
    """Explains a wrong option name using Fyers' own list."""
    pre = f"NSE:{t['stock'].upper()}"
    strike = float(t["strike"])
    tail = (str(int(strike)) if strike.is_integer() else str(strike)) + t["opt"].upper()
    opts = [k for k in rows if k.startswith(pre) and k[len(pre):len(pre) + 2].isdigit()]
    near = [k for k in opts if k.endswith(tail)][:3]
    if near:
        return "Did you mean " + " or ".join(near) + "?"
    if opts:
        return "This strike isn't listed. Check the strike and the expiry (year of expiry, e.g. 27JAN)."
    return f"No options found for {t['stock'].upper()}. Use its NSE name (e.g. HINDUNILVR for HUL)."


def add_trade(t):
    clean = {k: str(t.get(k, "")).strip() for k in
             ("stock", "opt", "strike", "expiry", "qty", "limit", "sl", "target",
              "stock_entry", "stock_sl", "stock_tp1", "stock_tp2", "note")}
    clean["opt"] = clean["opt"].upper()
    if clean["opt"] not in ("CE", "PE"):
        raise RuntimeError("Type must be CE or PE")
    clean["id"] = secrets.token_hex(4)
    clean["added"] = now().strftime("%Y-%m-%d %H:%M")
    clean["status"] = "ready"
    with LOCK:
        ts = trades()
        ts.append(clean)
        save(TRADES_FILE, ts)
    log(f"ready trade added {option_symbol(clean)} qty {clean['qty']} buy {clean['limit']}")
    return clean


def expire_old():
    """Ready trades from an earlier day are stale signals: mark them expired so they can't be placed."""
    with LOCK:
        ts = trades()
        stale = [t for t in ts if t["status"] == "ready" and t.get("added", "")[:10] != today()]
        for t in stale:
            t["status"] = "expired"
        if stale:
            save(TRADES_FILE, ts)
            log(f"expired {len(stale)} ready trade(s) from earlier days")


def set_status(tid, status, extra=None):
    with LOCK:
        ts = trades()
        for t in ts:
            if t["id"] == tid:
                t["status"] = status
                if extra:
                    t.update(extra)
        save(TRADES_FILE, ts)


def place(tid):
    """Called ONLY when you press Place."""
    with LOCK:
        s = state()
        ts = trades()
        t = next((x for x in ts if x["id"] == tid), None)
        if not t:
            raise RuntimeError("Trade not found.")
        if t["status"] != "ready":
            raise RuntimeError(f"This trade is already '{t['status']}'.")
        if t.get("added", "")[:10] != today():
            raise RuntimeError("This trade is from an earlier day, so it can't be placed.")
        practice = s["practice"]
        if not practice and t.get("note", "").strip().upper().startswith("SAMPLE"):
            raise RuntimeError("This is a SAMPLE trade. It can't be placed in live mode.")
        key = "placed_practice" if practice else "placed_live"
        if s[key] >= MAX_TRADES_PER_DAY:
            raise RuntimeError(f"Daily limit reached ({MAX_TRADES_PER_DAY} trades today).")
        daily_stop_check(practice)
        if not practice and not market_window()["open"]:
            raise RuntimeError("Market is closed (orders allowed 9:15 am to 3:15 pm, weekdays).")
        order, problems = check_trade(t)
        if problems:
            raise RuntimeError("Fix first: " + "; ".join(problems))
        if not practice and not master():
            raise RuntimeError("Fyers' symbol list hasn't loaded, so the option name can't be checked. Try again in a few minutes.")
        t["status"] = "placing"
        save(TRADES_FILE, ts)

    if practice:
        with LOCK:
            s = state(); s["placed_practice"] += 1; save(STATE_FILE, s)
        paper = {"symbol": order["symbol"], "qty": order["qty"], "entry": order["limitPrice"],
                 "sl": round_tick(order["limitPrice"] - order["stopLoss"]),
                 "target": round_tick(order["limitPrice"] + order["takeProfit"]),
                 "ltp": None, "open": True, "opened": now().strftime("%H:%M")}
        set_status(tid, "practised", {"sent": order, "when": now().strftime("%H:%M"), "paper": paper})
        log(f"PRACTICE place (nothing sent): {json.dumps(order)}")
        return {"ok": True, "practice": True, "order": order,
                "message": "Practice mode: nothing was sent to Fyers. This is the order a real click would send."}

    try:
        pre_live_checks(order)
        r = fyers().place_order(order)
    except Exception as e:
        set_status(tid, "ready")
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"Could not reach Fyers: {e}")
    log(f"LIVE place {json.dumps(order)} -> {json.dumps(r)}")
    if r.get("s") == "ok" or r.get("code") in (1101, 201):
        threading.Thread(target=verify_live, args=(tid, r.get("id"), order), daemon=True).start()
        with LOCK:
            s = state(); s["placed_live"] += 1; save(STATE_FILE, s)
        set_status(tid, "placed", {"sent": order, "order_id": r.get("id"),
                                   "when": now().strftime("%H:%M")})
        msg = r.get("message", "Order sent.")
        if r.get("code") == 201:
            msg = "Fyers took the order but did not confirm it. Check the orders list below before doing anything else."
        return {"ok": True, "practice": False, "order": order, "message": msg}
    set_status(tid, "ready")
    raise RuntimeError("Fyers refused the order: " + plain_error(r))


# ---------------------------------------------------------------- live safety checks
TOKEN_CODES = {-8, -15, -16, -17, -300}


def plain_error(r):
    """Turns a Fyers reply into plain words (and notices an expired login)."""
    msg = str(r.get("message") or r)
    code = r.get("code")
    low = msg.lower()
    if code in TOKEN_CODES or ("token" in low and ("expire" in low or "invalid" in low)):
        save(TOKEN_FILE, {"day": "", "access_token": ""})
        return "your Fyers login has expired. Press 'Log in to Fyers' again, then retry. (" + msg + ")"
    if code == 429 or "too many" in msg.lower():
        return "Fyers is busy (too many requests). Wait a few seconds and press again."
    if "margin" in msg.lower() or "fund" in msg.lower() or "rms" in msg.lower():
        return "not enough funds or margin for this order. (" + msg + ")"
    if "ip" in msg.lower() and ("whitelist" in msg.lower() or "static" in msg.lower() or "register" in msg.lower()):
        return "Fyers didn't accept the order from this computer's IP. Check the IP in your Fyers API app. (" + msg + ")"
    return msg


def available_funds():
    """Available balance from Fyers, or None when it can't be read."""
    try:
        r = fyers().funds() or {}
        for row in r.get("fund_limit") or []:
            if str(row.get("title", "")).strip().lower() == "available balance":
                return float(row.get("equityAmount"))
    except Exception as e:
        log(f"funds check skipped: {e}")
    return None


def pre_live_checks(order):
    cost = order["limitPrice"] * order["qty"]
    cash = available_funds()
    if cash is not None and cash < cost * 1.02:
        raise RuntimeError(f"Not enough funds: this order needs about ₹{cost:,.0f} and Fyers shows ₹{cash:,.0f} available.")
    ltp = quotes([order["symbol"]]).get(order["symbol"])
    if ltp and order["limitPrice"] > ltp * 1.2:
        raise RuntimeError(f"The buy price ₹{order['limitPrice']} is more than 20% above the live price ₹{ltp}. "
                           "Check the trade before placing.")


def verify_live(tid, oid, order):
    """After a live Place: reads Fyers' order list (no orders sent) and records what happened."""
    for wait in (3, 10, 30):
        time.sleep(wait)
        try:
            _, orders = live_book()
        except Exception as e:
            log(f"verify failed: {e}")
            continue
        mine = next((o for o in orders if str(o.get("id")) == str(oid)), None)
        if not mine:
            set_status(tid, "placed", {"live": "Not in Fyers' order list yet. Check the Fyers app.", "alert": True})
            continue
        st, filled = mine.get("status"), int(mine.get("filledQty") or 0)
        if st == 5:
            set_status(tid, "placed", {"live": "REJECTED by Fyers: " + plain_error(mine), "alert": True})
            return
        if st == 1:
            set_status(tid, "placed", {"live": "Cancelled."})
            return
        if st == 6 and not filled:
            set_status(tid, "placed", {"live": "Waiting to buy at your price (not filled yet)."})
            continue
        legs = [o for o in orders if o.get("symbol") == order["symbol"] and o.get("side") == -1 and o.get("status") == 6]
        part = f"Part filled: {filled} of {order['qty']}. " if filled < order["qty"] else "Filled. "
        if legs:
            set_status(tid, "placed", {"live": part + f"Stop/target orders seen in Fyers ({len(legs)}).", "alert": False})
        else:
            set_status(tid, "placed", {"live": part + "No stop/target order seen in Fyers' order list. "
                                       "Open the Fyers app now and check the stop is there; if not, set it there.", "alert": True})
        if st == 2 and legs:
            return


# ---------------------------------------------------------------- positions / exits
def live_book():
    f = fyers()
    pos = f.positions() or {}
    ords = f.orderbook() or {}
    return pos.get("netPositions") or [], ords.get("orderBook") or []


def pending_orders_for(orders, symbols=None, tag_too=True):
    out = []
    for o in orders:
        if o.get("status") != 6:          # 6 = pending
            continue
        if (symbols and o.get("symbol") in symbols) or (tag_too and o.get("orderTag", "").lower().endswith(ORDER_TAG)):
            out.append(o)
    return out


def exit_position(pid):
    f = fyers()
    r = f.exit_positions({"id": pid})
    log(f"LIVE exit {pid} -> {json.dumps(r)}")
    time.sleep(1)
    sym = pid.rsplit("-", 1)[0]
    _, orders = live_book()
    for o in pending_orders_for(orders, {sym}, tag_too=False):
        log(f"cancel leftover {o.get('id')} -> {json.dumps(f.cancel_order({'id': o.get('id')}))}")
    return r


def exit_all():
    if state()["practice"]:
        log("PRACTICE exit all (nothing sent)")
        return {"ok": True, "message": "Practice mode: nothing was sent to Fyers."}
    f = fyers()
    positions, _ = live_book()
    results, symbols = [], set()
    for p in positions:
        if int(p.get("netQty") or 0) != 0:
            symbols.add(p.get("symbol"))
            r = f.exit_positions({"id": p.get("id")})
            results.append(f"{p.get('symbol')}: {r.get('message', r)}")
            log(f"LIVE exit {p.get('id')} -> {json.dumps(r)}")
    time.sleep(1)
    _, orders = live_book()
    for o in pending_orders_for(orders, symbols, tag_too=True):
        r = f.cancel_order({"id": o.get("id")})
        results.append(f"cancel {o.get('symbol')}: {r.get('message', r)}")
        log(f"cancel {o.get('id')} -> {json.dumps(r)}")
    return {"ok": True, "message": "; ".join(results) or "Nothing was open."}


def change_legs(pid, avg, new_sl, new_tg):
    """Move stop/target on an open long position. Values are option prices you type."""
    data = {"positionId": pid, "legType": 1}
    avg = float(avg)
    if new_sl not in (None, ""):
        off = round_tick(avg - float(new_sl))
        if off < 0:
            raise RuntimeError(f"Fyers' API only lets the stop sit at or below your buy price (₹{avg}). "
                               "To lock in profit above it, press Exit, or drag the stop in the Fyers app.")
        data["stopLoss"] = off
    if new_tg not in (None, ""):
        off = round_tick(float(new_tg) - avg)
        if off <= 0:
            raise RuntimeError("Target must be above your buy price.")
        data["takeProfit"] = off
    r = fyers().attach_position_legs(data)
    log(f"LIVE legs {json.dumps(data)} -> {json.dumps(r)}")
    if r.get("s") != "ok":
        raise RuntimeError("Fyers refused: " + plain_error(r))
    return {"ok": True, "message": r.get("message", "Updated.")}


# ---------------------------------------------------------------- paper positions (practice only)
def paper_update(exit_id=None):
    """Checks practice trades against live Fyers prices. Sends nothing to Fyers except price requests."""
    ts = trades()
    open_syms = [t["paper"]["symbol"] for t in ts if (t.get("paper") or {}).get("open")]
    if not open_syms:
        return
    qf = quotes_full(open_syms) if token() else {}
    q = {k: v["lp"] for k, v in qf.items()}
    late = now().strftime("%H:%M") >= "15:15"
    with LOCK:
        ts = trades()
        for t in ts:
            p = t.get("paper") or {}
            if not p.get("open"):
                continue
            ltp = q.get(p["symbol"])
            if ltp is not None:
                p["ltp"] = ltp
            qq = qf.get(p["symbol"]) or {}
            if qq.get("bid") and qq.get("ask"):
                p["bid"], p["ask"] = qq["bid"], qq["ask"]
            last = p["ltp"] if p.get("ltp") is not None else p["entry"]
            stop, step = p.get("stop", p["sl"]), p.get("step", 0)
            risk = p["entry"] - p["sl"]                       # 1R in option price
            while ltp is not None and risk > 0 and step < 3:
                nxt = round_tick(p["entry"] + (step + 1) * risk)   # TP1, TP2, TP3
                if ltp < nxt or nxt >= p["target"]:
                    break
                step += 1
                stop = round_tick(p["entry"] + (step - 1) * risk)  # entry at TP1, TP1 at TP2, TP2 at TP3
                log(f"PAPER trail: {p['symbol']} reached TP{step}, stop moved to {stop}")
            p["stop"], p["step"] = stop, step
            reason = px = None
            if t["id"] == exit_id:
                reason, px = "Exited by you", last
            elif ltp is not None and ltp <= stop:
                reason, px = ("Stop hit" if step == 0 else f"Trailing stop hit (after TP{step})"), stop
            elif ltp is not None and ltp >= p["target"]:
                reason, px = "Target hit", p["target"]
            elif late or t.get("added", "")[:10] != today():
                reason, px = "Closed at 3:15", last
            if reason:
                p.update(open=False, exit=px, reason=reason, closed=now().strftime("%H:%M"))
                log(f"PAPER {reason}: {p['symbol']} at {px} (entry {p['entry']}, qty {p['qty']})")
        save(TRADES_FILE, ts)


def paper_loop():
    while True:
        time.sleep(15)
        try:
            paper_update()
        except Exception as e:
            log(f"paper check failed: {e}")


def paper_pnl(p):
    price = p.get("exit") if not p.get("open") else p.get("ltp")
    if price is None:
        price = p["entry"]
    return round((float(price) - float(p["entry"])) * int(p["qty"]), 2)


# Fyers option charges, from fyers.in/charges-list (checked 25 Dec 2026). Change here if Fyers changes them.
CHARGES = {
    "brokerage_per_order": 20.0,     # flat per executed order (buy + sell = 2 orders)
    "stt_sell": 0.0015,              # 0.15% of sell premium
    "exchange": 0.000355299,         # NSE options 0.0355299% of premium, both sides
    "clearing": 0.00009,             # 0.009%, both sides
    "sebi_per_crore": 10.0,          # ₹10 per crore of turnover
    "ipft_per_crore": 0.01,          # NSE IPFT ₹0.01 per crore
    "stamp_buy": 0.00003,            # 0.003% of buy value
    "gst": 0.18,                     # on brokerage + exchange + clearing + SEBI + IPFT
}


def paper_costs(p):
    """Estimated charges and buy/sell gap for one paper round trip (buy at entry, sell at exit or now)."""
    qty = int(p["qty"])
    sell_px = p.get("exit") if not p.get("open") else p.get("ltp")
    sell_px = float(sell_px if sell_px is not None else p["entry"])
    buy_v, sell_v = float(p["entry"]) * qty, sell_px * qty
    turn = buy_v + sell_v
    c = CHARGES
    brk = 2 * c["brokerage_per_order"]
    exch, clr = turn * c["exchange"], turn * c["clearing"]
    sebi, ipft = turn / 1e7 * c["sebi_per_crore"], turn / 1e7 * c["ipft_per_crore"]
    gst = (brk + exch + clr + sebi + ipft) * c["gst"]
    stt, stamp = sell_v * c["stt_sell"], buy_v * c["stamp_buy"]
    # A target fills as a limit sell (no gap). Stops, 3:15 and your own exits sell at the bid: half the bid/ask gap.
    gap = 0.0
    if p.get("reason") != "Target hit" and p.get("bid") and p.get("ask") and float(p["ask"]) > float(p["bid"]):
        gap = (float(p["ask"]) - float(p["bid"])) / 2 * qty
    charges = brk + exch + clr + sebi + ipft + gst + stt + stamp
    return {"charges": round(charges, 2), "gap": round(gap, 2), "total": round(charges + gap, 2)}


def paper_net(p):
    return round(paper_pnl(p) - paper_costs(p)["total"], 2)


def risk():
    c = cfg()
    def num(k):
        try:
            return float(c[k]) if str(c.get(k, "")).strip() != "" else None
        except (TypeError, ValueError):
            return None
    return {k: num(k) for k in ("daily_stop", "bar_net", "bar_worst", "bar_winrate", "bar_trades")}


def day_net_paper():
    return round(sum(paper_net(t["paper"]) for t in trades()
                     if t.get("paper") and t.get("added", "")[:10] == today()), 2)


def day_net_live():
    """Today's P&L from Fyers positions (Fyers' own figure, before charges)."""
    positions, _ = live_book()
    return round(sum(float(p.get("pl") or 0) for p in positions), 2)


def daily_stop_check(practice):
    lim = risk()["daily_stop"]
    if not lim or lim <= 0:
        return
    try:
        net = day_net_paper() if practice else day_net_live()
    except Exception as e:
        raise RuntimeError(f"Your daily loss stop is on, but today's profit/loss couldn't be read from Fyers ({e}), "
                           "so Place is held. Try again in a minute.")
    if net <= -lim:
        raise RuntimeError(f"Daily loss stop reached: today is down ₹{abs(net):,.0f} and your stop is ₹{lim:,.0f}. "
                           "No new trades today. Open positions are not touched.")


TEST_START, TEST_END = "2026-12-19", "2027-01-05"


def test_results():
    h = history(all_days=True)
    days = [d for d in h["days"] if TEST_START <= d["day"] <= TEST_END]
    n = sum(d["trades"] for d in days)
    w = sum(d["wins"] for d in days)
    r = {"start": TEST_START, "end": TEST_END, "days": len(days), "trades": n,
         "winrate": round(w / n * 100, 1) if n else None,
         "net": round(sum(d["pnl"] for d in days), 2),
         "worst": min((d["pnl"] for d in days), default=None),
         "first_day": min((d["day"] for d in days), default=None)}
    b = risk()
    checks = []
    def add(name, have, bar, ok, text):
        checks.append({"name": name, "have": have, "bar": bar, "set": bar is not None,
                       "ok": (ok if bar is not None and have is not None else None), "text": text})
    add("Net total after costs", r["net"], b["bar_net"], b["bar_net"] is not None and r["net"] >= b["bar_net"], "at least")
    add("Worst day", r["worst"], b["bar_worst"], b["bar_worst"] is not None and r["worst"] is not None and r["worst"] >= -abs(b["bar_worst"]), "no worse than −")
    add("Win rate", r["winrate"], b["bar_winrate"], b["bar_winrate"] is not None and r["winrate"] is not None and r["winrate"] >= b["bar_winrate"], "at least")
    add("Number of trades", n, b["bar_trades"], b["bar_trades"] is not None and n >= b["bar_trades"], "at least")
    r["checks"] = checks
    r["all_set"] = all(c["set"] for c in checks)
    r["passed"] = r["all_set"] and all(c["ok"] for c in checks)
    return r


# ---------------------------------------------------------------- update from GitHub
def version():
    try:
        return open(os.path.join(HERE, "VERSION"), encoding="utf-8").read().strip()
    except Exception:
        return "?"


def update_code():
    """Downloads the latest code from GitHub and replaces only the code files (never data/)."""
    req = urllib.request.Request(f"https://api.github.com/repos/{GH_REPO}/zipball/main",
                                 headers={"User-Agent": "vanar-dashboard", "Accept": "application/vnd.github+json"})
    tok = cfg().get("gh_token")
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            blob = r.read()
    except Exception as e:
        hint = "" if tok else " Add your GitHub update key in Settings first."
        raise RuntimeError(f"Could not download the update ({e}).{hint}")
    z = zipfile.ZipFile(io.BytesIO(blob))
    found = {}
    for name in z.namelist():
        parts = name.split("/", 1)          # GitHub puts everything in one top folder
        if len(parts) == 2 and parts[1] in CODE_FILES:
            found[parts[1]] = z.read(name)
    if "app.py" not in found or "index.html" not in found:
        raise RuntimeError("The download did not contain the dashboard files. Nothing was changed.")
    for fname, data in found.items():
        with open(os.path.join(HERE, fname + ".new"), "wb") as f:
            f.write(data)
    for fname in found:
        os.replace(os.path.join(HERE, fname + ".new"), os.path.join(HERE, fname))
    new_v = found.get("VERSION", b"?").decode().strip()
    log(f"updated code to version {new_v}")
    threading.Thread(target=restart, daemon=True).start()
    return {"ok": True, "message": f"Updated to version {new_v}. The dashboard restarts now; the page reloads in a few seconds."}


def restart():
    time.sleep(1)
    flags = 0x00000008 if os.name == "nt" else 0   # DETACHED_PROCESS on Windows
    subprocess.Popen([sys.executable, os.path.join(HERE, "app.py"), "--wait"], cwd=HERE, creationflags=flags)
    os._exit(0)


# ---------------------------------------------------------------- phone access (Tailscale private link)
def tailscale_ip():
    """Finds this computer's Tailscale address (100.x.x.x). Never a public internet address."""
    cands = []
    for exe in ("tailscale", r"C:\Program Files\Tailscale\tailscale.exe"):
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10,
                                 creationflags=0x08000000 if os.name == "nt" else 0).stdout
            cands += out.split()
        except Exception:
            pass
    try:
        cands += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except Exception:
        pass
    for c in cands:
        try:
            if ipaddress.ip_address(c) in ipaddress.ip_network("100.64.0.0/10"):
                return c
        except ValueError:
            pass
    return None


def tailscale_loop():
    """Opens the dashboard on the Tailscale address too, once Tailscale is running."""
    while True:
        try:
            if TS["server"] is None:
                ip = tailscale_ip()
                if ip:
                    srv = ThreadingHTTPServer((ip, PORT), Handler)
                    TS.update(ip=ip, server=srv)
                    threading.Thread(target=srv.serve_forever, daemon=True).start()
                    log(f"phone link open on http://{ip}:{PORT}")
        except Exception as e:
            log(f"phone link not opened yet: {e}")
        time.sleep(60)


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()


def set_password(pw):
    if len(pw or "") < 6:
        raise RuntimeError("Use at least 6 characters for the phone password.")
    salt = secrets.token_hex(16)
    c = cfg()
    c["pw_salt"], c["pw_hash"] = salt, hash_pw(pw, salt)
    save(CONFIG_FILE, c)
    PHONE_SESSIONS.clear()
    log("phone password set")


def check_password(pw):
    if time.time() < FAILS["until"]:
        raise RuntimeError("Too many wrong tries. Wait 10 minutes.")
    c = cfg()
    if not c.get("pw_hash"):
        raise RuntimeError("No phone password yet. Set it on the VPS first (Settings).")
    if secrets.compare_digest(hash_pw(pw or "", c["pw_salt"]), c["pw_hash"]):
        FAILS["n"] = 0
        tok = secrets.token_hex(24)
        PHONE_SESSIONS.add(tok)
        return tok
    time.sleep(1)
    FAILS["n"] += 1
    if FAILS["n"] >= 10:
        FAILS.update(n=0, until=time.time() + 600)
    raise RuntimeError("Wrong password.")


LOGIN_PAGE = """<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vanar Order Dashboard</title></head>
<body style="font-family:Segoe UI,Arial;background:#0f1720;color:#e8eef4;padding:30px">
<h2>Vanar Order Dashboard</h2><p>%s</p>
<form method="post" action="/login"><input name="pw" type="password" placeholder="Phone password"
 style="padding:10px;font-size:16px;width:100%%;max-width:300px"><br><br>
<button style="padding:10px 20px;font-size:16px">Open dashboard</button></form></body></html>"""


# ---------------------------------------------------------------- web server
PAGE = os.path.join(HERE, "index.html")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        ok = [f"127.0.0.1:{PORT}", f"localhost:{PORT}"]
        if TS["ip"]:
            ok.append(f"{TS['ip']}:{PORT}")
        return self.headers.get("Host", "") in ok

    def _local(self):
        return self.server.server_address[0] == HOST   # came in on 127.0.0.1, not the phone link

    def _phone_ok(self):
        if self._local():
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "vdash" and v in PHONE_SESSIONS:
                return True
        return False

    def _login_page(self, msg="Type your phone password."):
        return self._send(200, (LOGIN_PAGE % msg).encode(), "text/html; charset=utf-8")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        if not self._phone_ok():
            if not cfg().get("pw_hash"):
                return self._login_page("Set a phone password on the VPS first (Settings and daily login).")
            return self._login_page()
        if u.path == "/":
            html = open(PAGE, "r", encoding="utf-8").read().replace("__SESSION_KEY__", SESSION_KEY)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if u.path == "/callback":
            try:
                finish_login(self.path)
                return self._send(200, b"<p>Logged in. <a href='/'>Back to dashboard</a></p>"
                                       b"<script>location='/'</script>", "text/html")
            except Exception as e:
                return self._send(200, f"<p>Login failed: {e}</p><a href='/'>Back</a>".encode(), "text/html")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        if self.path == "/login" and not self._local():
            n = int(self.headers.get("Content-Length") or 0)
            pw = urllib.parse.parse_qs(self.rfile.read(n).decode()).get("pw", [""])[0]
            try:
                tok = check_password(pw)
            except RuntimeError as e:
                return self._login_page(str(e))
            self.send_response(303)
            self.send_header("Set-Cookie", f"vdash={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age=86400")
            self.send_header("Location", "/")
            self.end_headers()
            return
        if not self._phone_ok() or self.headers.get("X-Dash-Key") != SESSION_KEY:
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            return self._send(200, self.route(self.path, body))
        except RuntimeError as e:
            log(f"refused {self.path}: {e}")
            return self._send(200, {"ok": False, "error": str(e)})
        except Exception as e:
            log(f"error {self.path}: {e}\n{traceback.format_exc()}")
            return self._send(200, {"ok": False, "error": str(e)})

    def route(self, path, b):
        if path == "/api/state":
            s, c = state(), cfg()
            expire_old()
            ts = [t for t in trades() if t.get("added", "")[:10] == today()]
            day_pnl, losses = 0.0, 0
            for t in ts:
                order, problems = check_trade(t)
                t["symbol"] = order["symbol"] if order else ""
                t["problems"] = problems
                if t.get("paper"):
                    t["paper"]["gross"] = paper_pnl(t["paper"])
                    t["paper"]["costs"] = paper_costs(t["paper"])
                    t["paper"]["pnl"] = paper_net(t["paper"])
                    day_pnl += t["paper"]["pnl"]
                    if not t["paper"].get("open") and t["paper"]["pnl"] < 0:
                        losses += 1
            return {"ok": True, "practice": s["practice"], "placed": s["placed_practice" if s["practice"] else "placed_live"],
                    "cap": MAX_TRADES_PER_DAY, "logged_in": bool(token()), "app_id": c.get("app_id", ""),
                    "redirect_uri": c.get("redirect_uri", f"http://127.0.0.1:{PORT}/callback"),
                    "has_secret": bool(c.get("secret")), "master": len(master()),
                    "market": market_window(), "trades": ts, "version": version(), "today": today(),
                    "login_missing": (now().weekday() < 5 and "09:30" <= now().strftime("%H:%M") <= "15:30"
                                      and not token()),
                    "symbols_loaded": bool(master()),
                    "losses_today": losses, "history": history(),
                    "secs_to_exit": max(0, int((now().replace(hour=15, minute=15, second=0, microsecond=0) - now()).total_seconds()))
                                    if now().weekday() < 5 else 0,
                    "has_gh_token": bool(c.get("gh_token")), "has_pw": bool(c.get("pw_hash")),
                    "phone_url": f"http://{TS['ip']}:{PORT}" if TS["ip"] else "", "paper_day_pnl": round(day_pnl, 2),
                    "risk": risk(), "test": test_results(), "charges": CHARGES}
        if path == "/api/live":
            if not token():
                return {"ok": True, "positions": [], "orders": [], "quotes": {}}
            positions, orders = live_book()
            syms = []
            for t in trades():
                if t.get("added", "")[:10] == today():
                    syms += [f"NSE:{t['stock'].upper()}-EQ", option_symbol(t)]
            qx = quotes_full(syms + list(INDEXES.values()))
            return {"ok": True, "positions": positions, "orders": orders[-30:],
                    "quotes": {k: v["lp"] for k, v in qx.items()}, "qx": qx,
                    "idx": {k: qx.get(v) for k, v in INDEXES.items()}}
        if path == "/api/risk":
            c = cfg()
            for k in ("daily_stop", "bar_net", "bar_worst", "bar_winrate", "bar_trades"):
                v = str(b.get(k, "")).strip().replace(",", "").replace("₹", "")
                if v == "":
                    c.pop(k, None)
                    continue
                try:
                    f = float(v)
                except ValueError:
                    raise RuntimeError(f"'{b.get(k)}' is not a number.")
                if k in ("daily_stop", "bar_worst", "bar_trades", "bar_winrate") and f < 0:
                    raise RuntimeError("Please type a positive number.")
                c[k] = f
            save(CONFIG_FILE, c)
            log(f"risk settings saved: {json.dumps({k: c.get(k) for k in ('daily_stop','bar_net','bar_worst','bar_winrate','bar_trades')})}")
            return {"ok": True, "message": "Saved."}
        if path == "/api/settings":
            c = cfg()
            for k in ("app_id", "secret", "redirect_uri", "gh_token"):
                if str(b.get(k, "")).strip():
                    c[k] = str(b[k]).strip()
            save(CONFIG_FILE, c)
            return {"ok": True}
        if path == "/api/login_url":
            return {"ok": True, "url": session_model().generate_authcode()}
        if path == "/api/login_code":
            finish_login(b.get("text"))
            return {"ok": True}
        if path == "/api/mode":
            with LOCK:
                s = state(); s["practice"] = bool(b.get("practice")); save(STATE_FILE, s)
            log(f"mode -> {'PRACTICE' if s['practice'] else 'LIVE'}")
            return {"ok": True}
        if path == "/api/add":
            return {"ok": True, "trade": add_trade(b)}
        if path == "/api/skip":
            set_status(b.get("id"), "skipped")
            return {"ok": True}
        if path == "/api/set_password":
            if not self._local():
                raise RuntimeError("Set the phone password on the VPS itself.")
            set_password(b.get("pw"))
            return {"ok": True, "message": "Phone password saved."}
        if path == "/api/paper_exit":
            paper_update(exit_id=b.get("id"))
            return {"ok": True, "message": "Paper position closed. Nothing was sent to Fyers."}
        if path == "/api/update":
            return update_code()
        if path == "/api/place":
            return place(b.get("id"))
        if path == "/api/exit_all":
            return exit_all()
        if path == "/api/exit":
            if state()["practice"]:
                return {"ok": True, "message": "Practice mode: nothing was sent to Fyers."}
            r = exit_position(b.get("id"))
            return {"ok": r.get("s") == "ok", "message": r.get("message", str(r)), "error": plain_error(r)}
        if path == "/api/cancel":
            if state()["practice"]:
                return {"ok": True, "message": "Practice mode: nothing was sent to Fyers."}
            r = fyers().cancel_order({"id": b.get("id")})
            log(f"LIVE cancel {b.get('id')} -> {json.dumps(r)}")
            return {"ok": r.get("s") == "ok", "message": r.get("message", str(r)), "error": plain_error(r)}
        if path == "/api/legs":
            if state()["practice"]:
                return {"ok": True, "message": "Practice mode: nothing was sent to Fyers."}
            return change_legs(b.get("id"), b.get("avg"), b.get("sl"), b.get("target"))
        raise RuntimeError("unknown action")


if __name__ == "__main__":
    if "--wait" in sys.argv:
        time.sleep(3)          # let the old copy finish closing after an update
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        print(f"The dashboard is already running. Open http://127.0.0.1:{PORT} in Chrome.")
        sys.exit(0)
    threading.Thread(target=paper_loop, daemon=True).start()
    threading.Thread(target=tailscale_loop, daemon=True).start()
    print(f"Dashboard version {version()} running. Open http://127.0.0.1:{PORT} in Chrome on this computer.")
    print("Keep this window open while you trade. Close it to stop the dashboard.")
    server.serve_forever()
