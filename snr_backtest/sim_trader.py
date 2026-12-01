r"""NN 策略：永豐 Shioaji「模擬環境」自動送單。只准 simulation，沒有任何真單路徑。

用法（snr_backtest 下，用 .venv）：
  python sim_trader.py                 dry-run：算差額、印出委託，不登入下單（預設）
  python sim_trader.py --submit        送到「模擬」帳戶（先賣後買，零股/整股限價 ROD）
  python sim_trader.py --reconcile     收盤後對帳：成交回報 → sim_orders_YYYY-MM.csv、sim_reconcile_YYYY-MM.csv
  python sim_trader.py --auto open     排程用：換股日 D（新目標出現後第一個 09:30 不早於看到時間的交易日）送 NN 換股；下一個交易日補單一次
  python sim_trader.py --auto close    排程用：送單/補單當天收盤後對帳
  python sim_trader.py --selftest      模擬環境小測：0050 買 1 股（遠低於市價）→ 立刻刪單
停止開關：paper_nn\SIM_STOP 存在就什麼都不做。
v4：切換後 NN3 60% + A1 40%。legacy 0050 已清完，A1 直接開始。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from nn_strategy import latest_target  # noqa: E402
from broker import tw_tick  # noqa: E402
import tw_calendar  # noqa: E402
import nn_rebalance_day  # noqa: E402

# 測試可用環境變數 PAPER_NN_DIR 覆寫
PAPER = Path(os.getenv("PAPER_NN_DIR", ROOT / "paper_nn"))
STOP_FILE = PAPER / "SIM_STOP"
STATUS_FILE = PAPER / "sim_status.json"
STATE_FILE = PAPER / "sim_state.json"
SIGNAL_JSON = PAPER / "a1_signal.json"
SIM_LOG = PAPER / "sim_trader.log"

TZ = timezone(timedelta(hours=8))

# ---- 硬性規則（不要改；沒有任何旗標可以打開真單）----
SIMULATION_ONLY = True
TOTAL_MAX_NTD = 1_000_000      # 單次買進總額上限
PER_ORDER_MAX_NTD = 100_000    # 單筆上限
BUY_PAD = 0.005                # 買：ask/last +0.5%
SELL_PAD = 0.005               # 賣：bid/last −0.5%
BUDGET_NTD = 980_000  # 目標用權重 × 98 萬換算股數（留 2% 給手續費/滑價）
A1_TICKER = "0050"


class LiveTradingRefused(RuntimeError):
    pass


def now_dt() -> datetime:
    """可被測試 patch 的現在時間（Asia/Taipei）。"""
    return datetime.now(TZ)


def _today() -> date:
    """今天（台北時間）。測試可 patch 成固定日期。"""
    return now_dt().date()


def now() -> datetime:
    return now_dt()


def stamp() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    PAPER.mkdir(exist_ok=True)
    with SIM_LOG.open("a", encoding="utf-8") as f:
        f.write(f"{stamp()} {msg}\n")


def write_status(**kw) -> None:
    PAPER.mkdir(exist_ok=True)
    old = {}
    if STATUS_FILE.exists():
        try:
            old = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            old = {}
    old.update(kw)
    old["updated"] = stamp()
    old["simulation_only"] = True
    STATUS_FILE.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def check_stop() -> None:
    if STOP_FILE.exists():
        write_status(state="stopped", message="SIM_STOP 存在，已中止")
        raise SystemExit("SIM_STOP 存在，中止。")


# ---------------- login (simulation only) ----------------
_SIM_API_IDS: set[int] = set()  # 只有 login() 用 simulation=True 建的物件會登記在這裡


def assert_sim(api) -> None:
    if not SIMULATION_ONLY:
        raise LiveTradingRefused("SIMULATION_ONLY 被改掉，拒絕執行")
    if id(api) not in _SIM_API_IDS:
        raise LiveTradingRefused("Shioaji 物件不是本檔用 simulation=True 建立的，拒絕執行")


def login():
    import shioaji as sj
    import quotes  # 沿用既有讀金鑰路徑；本檔不讀、不印金鑰
    if not quotes._simulation_forced():
        raise LiveTradingRefused("broker_secrets 的 simulation 不是 true，拒絕執行")
    key, secret = quotes._shioaji_keys()
    if not key or not secret:
        raise RuntimeError("讀不到 Shioaji API Key（broker_secrets.json）")
    api = sj.Shioaji(simulation=True)  # 寫死，不接受參數
    _SIM_API_IDS.add(id(api))
    # 本檔從不呼叫 activate_ca（真單必須有憑證），雙重保險
    api.login(api_key=key, secret_key=secret)
    del key, secret
    assert_sim(api)
    return api


def safe_place(api, contract, order):
    """唯一的送單入口。每次都再檢查一次 simulation。"""
    assert_sim(api)
    return api.place_order(contract, order)


# ---------------- prices ----------------
def tick_round(px: float, up: bool) -> float:
    t = tw_tick(px)
    n = px / t
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * t, 2)


def snap_prices(api, codes: list[str]) -> dict:
    out = {}
    cons = [api.Contracts.Stocks[c] for c in codes if api.Contracts.Stocks[c] is not None]
    for i in range(0, len(cons), 200):
        for s in api.snapshots(cons[i:i + 200]):
            out[s.code] = {"close": float(s.close or 0), "ask": float(getattr(s, "sell_price", 0) or 0),
                           "bid": float(getattr(s, "buy_price", 0) or 0)}
    for c in cons:
        d = out.setdefault(c.code, {"close": 0, "ask": 0, "bid": 0})
        d["limit_up"] = float(c.limit_up or 0)
        d["limit_down"] = float(c.limit_down or 0)
        d["reference"] = float(c.reference or 0)
    return out


def file_prices(rows: list[dict]) -> dict:
    return {r["code"]: {"close": float(r.get("close") or 0), "ask": 0, "bid": 0,
                        "reference": float(r.get("close") or 0),
                        "limit_up": tick_round(float(r.get("close") or 0) * 1.1, False),
                        "limit_down": tick_round(float(r.get("close") or 0) * 0.9, True)} for r in rows}


# ---------------- plan ----------------
def positions(api) -> dict[str, int]:
    import shioaji as sj
    pos = api.list_positions(api.stock_account, unit=sj.constant.Unit.Share)
    return {p.code: int(p.quantity) for p in pos if int(p.quantity) != 0}


def _switched() -> bool:
    try:
        p = PAPER / "account.json"
        if p.exists():
            a = json.loads(p.read_text(encoding="utf-8"))
            return "combo_since" in a
    except Exception:
        pass
    return False


def combo_active_for(mon: str) -> bool:
    """AC-10：用紙上 account.json 判斷目標月份 mon 要用哪組權重。
    沒有 combo_since 且 mon != last_target → 60/40；
    沒有 combo_since 且 mon == last_target → 100% NN3；
    有 combo_since → 60/40。
    讀不到時視為沒切換。
    """
    try:
        p = PAPER / "account.json"
        if not p.exists():
            return False
        a = json.loads(p.read_text(encoding="utf-8"))
        if "combo_since" in a:
            return True
        return mon != a.get("last_target")
    except Exception:
        return False


def _load_signal() -> dict | None:
    if not SIGNAL_JSON.exists():
        return None
    try:
        return json.loads(SIGNAL_JSON.read_text(encoding="utf-8"))
    except Exception:
        return None


def _prev_trading_day(d: date) -> date | None:
    for i in range(1, 10):
        cand = d - timedelta(days=i)
        if tw_calendar.is_trading_day(cand):
            return cand
    return None


def _next_trading_day(d: date) -> date | None:
    for i in range(1, 15):
        cand = d + timedelta(days=i)
        if tw_calendar.is_trading_day(cand):
            return cand
    return None


def _signal_for_day(day: date) -> tuple[dict | None, bool, str]:
    rec = _load_signal()
    if not rec:
        return None, True, "無 A1 訊號檔"
    if rec.get("stale"):
        return rec, True, "訊號標記 stale"
    sig_date = rec.get("date")
    day_str = day.isoformat()
    if not sig_date or sig_date >= day_str:
        return rec, True, f"訊號日期 {sig_date} 不早於交易日 {day_str}"
    prev = _prev_trading_day(day)
    if prev is None or sig_date != prev.isoformat():
        return rec, True, f"訊號日期 {sig_date} 不是 {day_str} 的前一個交易日"
    return rec, False, ""


def _orders_have_non_a1(mon: str) -> bool:
    """AC-9：委託檔裡是否有至少一筆非 0050 的委託。"""
    p = log_path(mon)
    if not p.exists():
        return False
    try:
        with p.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                code = (row.get("code") or "").strip()
                if code and code != A1_TICKER:
                    return True
    except Exception:
        pass
    return False


def _has_nn_open(mon: str, st: dict) -> bool:
    """AC-9：M 是否已換股（新鍵 nn_open，或舊鍵 open 且委託檔有非 0050）。"""
    if "nn_open" in st:
        return True
    if "open" in st and _orders_have_non_a1(mon):
        return True
    return False


def _has_nn_retry(mon: str, st: dict) -> bool:
    """AC-9：M 是否已補單（新鍵 nn_retry 或舊鍵 retry）。"""
    return "nn_retry" in st or "retry" in st


def _nn_open_day(mon: str, st: dict) -> date | None:
    """從 nn_open 或舊 open 時間戳取出日期。"""
    ts = st.get("nn_open") or st.get("open")
    if not ts:
        return None
    try:
        return datetime.strptime(str(ts)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def target_shares(target_rows: list[dict], px: dict, a1_signal: str | None = None, held: dict | None = None, stale: bool = False, mon: str | None = None) -> dict[str, int]:
    """AC-9. When stale, 0050 target = current held (do not sell)."""
    if mon is None:
        t = latest_target()
        mon = t[0] if t else ""
    switched = combo_active_for(mon) if mon else _switched()
    nn_budget = BUDGET_NTD * 0.6 if switched else BUDGET_NTD
    out = {}
    for r in target_rows:
        p = px.get(r["code"]) or {}
        last = p.get("ask") or p.get("close") or p.get("reference") or float(r.get("close") or 0)
        out[r["code"]] = int(float(r["weight"]) * nn_budget // last) if last > 0 else 0
    if switched:
        if stale:
            out[A1_TICKER] = int((held or {}).get(A1_TICKER, 0))
        else:
            p0050 = px.get(A1_TICKER) or {}
            last = p0050.get("ask") or p0050.get("close") or p0050.get("reference") or 0
            if a1_signal == "on" and last > 0:
                out[A1_TICKER] = int(BUDGET_NTD * 0.4 // last)
            else:
                out[A1_TICKER] = 0
    return out


def plan(target_rows: list[dict], held: dict[str, int], px: dict, a1_signal: str | None = None, stale: bool = False, mon: str | None = None) -> tuple[list[dict], list[str]]:
    tgt = target_shares(target_rows, px, a1_signal, held=held, stale=stale, mon=mon)
    orders, notes = [], []
    for code in sorted(set(tgt) | set(held)):
        diff = tgt.get(code, 0) - held.get(code, 0)
        if diff == 0:
            continue
        p = px.get(code) or {}
        last = p.get("close") or p.get("reference") or 0
        if last <= 0:
            notes.append(f"{code} 沒有價格，跳過")
            continue
        if diff > 0:
            base = p.get("ask") or last
            if p.get("limit_up") and last >= p["limit_up"] - 1e-9:
                notes.append(f"{code} 漲停，不買")
                continue
            lim = tick_round(base * (1 + BUY_PAD), True)
            if p.get("limit_up"):
                lim = min(lim, p["limit_up"])
        else:
            base = p.get("bid") or last
            lim = tick_round(base * (1 - SELL_PAD), False)
            if p.get("limit_down"):
                lim = max(lim, p["limit_down"])
        side = "Buy" if diff > 0 else "Sell"
        qty = abs(diff)
        lots, odd = divmod(qty, 1000)
        is_a1_exit = (code == A1_TICKER and a1_signal == "off" and side == "Sell" and not stale)
        if lots and side == "Sell":
            per = max(1, int(PER_ORDER_MAX_NTD // (lim * 1000)))
            if lim * 1000 > PER_ORDER_MAX_NTD:
                sh = lots * 1000
                per_sh = min(999, int(PER_ORDER_MAX_NTD // lim))
                while sh:
                    n = min(per_sh, sh)
                    orders.append({"code": code, "side": side, "lot": "IntradayOdd", "qty": n, "shares": n, "price": lim,
                                   "legacy": False if is_a1_exit else (code not in tgt)})
                    sh -= n
                lots = 0
            while lots:
                n = min(per, lots)
                orders.append({"code": code, "side": side, "lot": "Common", "qty": n, "shares": n * 1000, "price": lim,
                               "legacy": False if is_a1_exit else (code not in tgt)})
                lots -= n
        elif lots:
            orders.append({"code": code, "side": side, "lot": "Common", "qty": lots, "shares": lots * 1000, "price": lim})
        if odd:
            orders.append({"code": code, "side": side, "lot": "IntradayOdd", "qty": odd, "shares": odd, "price": lim,
                           "legacy": False if is_a1_exit else (code not in tgt)})
    kept, total = [], 0.0
    for o in sorted(orders, key=lambda o: o["side"] != "Sell"):
        amt = o["shares"] * o["price"]
        o["amount"] = round(amt)
        if amt > PER_ORDER_MAX_NTD:
            notes.append(f"{o['code']} {o['side']} {amt:,.0f} 超過單筆上限 {PER_ORDER_MAX_NTD:,}，跳過")
            continue
        if o["side"] == "Buy":
            if total + amt > TOTAL_MAX_NTD:
                notes.append(f"{o['code']} 買進會超過總額上限 {TOTAL_MAX_NTD:,}，跳過")
                continue
            total += amt
        kept.append(o)
    return kept, notes


def make_order(api, o):
    import shioaji as sj
    C = sj.constant
    return api.Order(price=o["price"], quantity=o["qty"],
                     action=C.Action.Buy if o["side"] == "Buy" else C.Action.Sell,
                     price_type=C.StockPriceType.LMT, order_type=C.OrderType.ROD,
                     order_lot=C.StockOrderLot.IntradayOdd if o["lot"] == "IntradayOdd" else C.StockOrderLot.Common,
                     account=api.stock_account)


ORDER_COLS = ["time", "mon", "kind", "code", "side", "lot", "qty", "shares", "price", "amount",
              "order_id", "status", "deal_shares", "deal_avg", "msg"]


def log_path(mon: str) -> Path:
    return PAPER / f"sim_orders_{mon}.csv"


def append_log(mon: str, rows: list[dict]) -> None:
    p = log_path(mon)
    new = not p.exists()
    with p.open("a", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ORDER_COLS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def run(submit: bool, kind: str = "open", only_a1: bool = False) -> int:
    check_stop()
    t = latest_target()
    if not t:
        write_status(state="no_target", message="找不到 paper_target_*.csv")
        print("找不到目標檔"); return 1
    mon, rows = t
    api = None
    today = _today()
    sig, is_stale, why = _signal_for_day(today)
    a1_sig = sig.get("signal") if sig and not is_stale else None
    if is_stale:
        _log(f"A1 stale：{why}。0050 部位維持不動。")
    if submit:
        api = login()
        held = positions(api)
        px = snap_prices(api, sorted({r["code"] for r in rows} | set(held) | {A1_TICKER}))
    else:
        held = {}
        try:
            api = login()
            held = positions(api)
            px = snap_prices(api, sorted({r["code"] for r in rows} | set(held) | {A1_TICKER}))
            print("（dry-run：已登入模擬帳戶讀持股與報價，但不送單）")
        except Exception as e:
            print(f"（dry-run：模擬登入失敗，改用目標檔收盤價、持股當作 0：{e}）")
            px = file_prices(rows)
    orders, notes = plan(rows, held, px, a1_sig, stale=is_stale, mon=mon)
    if only_a1:
        orders = [o for o in orders if o["code"] == A1_TICKER]
    tgt_codes = {r["code"] for r in rows}
    if combo_active_for(mon):
        tgt_codes.add(A1_TICKER)
    legacy = {c: q for c, q in held.items() if c not in tgt_codes and c != A1_TICKER}
    st0 = load_state()
    if "baseline" not in st0:
        base = {"start_date": today.isoformat(), "start_time": stamp(), "sleeve_ntd": TOTAL_MAX_NTD,
                "first_target_mon": mon, "legacy_positions": legacy,
                "note": "績效只算策略 100 萬子帳戶；舊持股（legacy）及其賣出所得不計入"}
        print("基準（送出時寫入 sim_state.json）：", json.dumps(base, ensure_ascii=False))
        if submit:
            st0["baseline"] = base
            save_state(st0)
    if legacy:
        print("舊持股（非策略，將清倉）：", legacy)
    print(f"目標 {mon}：{len(rows)} 檔；目前模擬持股 {len(held)} 檔；委託 {len(orders)} 筆")
    for o in orders:
        print(f"  {o['side']:4} {o['code']:>6} {o['lot']:11} qty={o['qty']:>4} 股數={o['shares']:>5} 限價={o['price']:>8} 金額={o['amount']:>8,}")
    for n in notes:
        print("  註：", n)
    if not submit:
        write_status(state="dry_run", mon=mon, orders=len(orders), notes=notes,
                     message=f"dry-run {len(orders)} 筆（未送出）")
        return 0
    logs, ok, bad = [], 0, 0
    placed_a1 = False
    for o in orders:
        check_stop()
        r = dict(o, time=stamp(), mon=mon, kind=kind)
        try:
            tr = safe_place(api, api.Contracts.Stocks[o["code"]], make_order(api, o))
            r["order_id"] = getattr(tr.order, "id", "")
            r["status"] = str(getattr(tr.status, "status", ""))
            r["msg"] = str(getattr(tr.status, "msg", ""))
            ok += 1
            if o["code"] == A1_TICKER:
                placed_a1 = True
        except Exception as e:
            r["status"], r["msg"] = "ERROR", str(e)[:300]
            bad += 1
        logs.append(r)
    append_log(mon, logs)
    st = load_state()
    st.setdefault(mon, {})
    # AC-9：只有 NN 換股／補單才寫 nn_open / nn_retry；A1 單獨送單（kind 維持 "open"）不寫 nn_* 或 open
    if kind in ("nn_open", "nn_retry"):
        st[mon][kind] = stamp()
    if orders:
        st[mon]["last_trade_day"] = today.isoformat()
    if placed_a1:
        st[mon]["a1_last_day"] = today.isoformat()
    save_state(st)
    write_status(state="submitted", mon=mon, orders=len(orders), ok=ok, errors=bad, notes=notes,
                 message=f"{kind} 送出模擬委託 {ok} 筆，失敗 {bad} 筆")
    print(f"已送模擬委託 {ok} 筆，失敗 {bad} 筆")
    return 0 if bad == 0 else 2


def reconcile() -> int:
    check_stop()
    t = latest_target()
    if not t:
        return 1
    mon, rows = t
    api = login()
    api.update_status(api.stock_account)
    out = []
    for tr in api.list_trades():
        o, s, c = tr.order, tr.status, tr.contract
        deals = getattr(s, "deals", []) or []
        dq = sum(int(d.quantity) for d in deals)
        lot = str(getattr(o, "order_lot", ""))
        mult = 1 if "Odd" in lot else 1000
        avg = (sum(float(d.price) * int(d.quantity) for d in deals) / dq) if dq else ""
        out.append({"time": stamp(), "mon": mon, "kind": "reconcile", "code": c.code,
                    "side": str(o.action).split(".")[-1], "lot": lot.split(".")[-1], "qty": o.quantity,
                    "shares": int(o.quantity) * mult, "price": o.price, "order_id": o.id,
                    "status": str(s.status).split(".")[-1], "deal_shares": dq * mult, "deal_avg": avg,
                    "msg": getattr(s, "msg", "")})
    append_log(mon, out)
    held = positions(api)
    rep = PAPER / f"sim_reconcile_{mon}.csv"
    px = snap_prices(api, sorted({r["code"] for r in rows} | {A1_TICKER}))
    today = _today()
    sig, is_stale, _ = _signal_for_day(today)
    a1_sig = sig.get("signal") if sig and not is_stale else None
    ts_ = target_shares(rows, px, a1_sig, held=held, stale=is_stale, mon=mon)
    tgt = {r["code"]: (ts_[r["code"]], r.get("name", "")) for r in rows}
    if A1_TICKER in ts_:
        tgt[A1_TICKER] = (ts_[A1_TICKER], "0050")
    miss = 0
    with rep.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "name", "target_shares", "sim_shares", "diff"])
        for code in sorted(set(tgt) | set(held)):
            ts, nm = tgt.get(code, (0, ""))
            d = held.get(code, 0) - ts
            miss += d != 0
            w.writerow([code, nm, ts, held.get(code, 0), d])
    filled = sum(1 for r in out if r["status"] == "Filled")
    write_status(state="reconciled", mon=mon, trades=len(out), filled=filled, mismatched=miss,
                 message=f"對帳：委託 {len(out)} 筆、全部成交 {filled} 筆、與目標不符 {miss} 檔")
    print(f"對帳完成：委託 {len(out)}、成交 {filled}、不符 {miss} 檔 → {rep.name}")
    return 0


def nth_trading_day_of_month(d: date) -> int:
    if not tw_calendar.is_trading_day(d):
        return 0
    return sum(tw_calendar.is_trading_day(date(d.year, d.month, i)) for i in range(1, d.day + 1))


def auto(phase: str, retry: bool) -> int:
    check_stop()
    t = latest_target()
    if not t:
        print("沒有目標檔，結束"); return 0
    mon = t[0]
    st = load_state().get(mon, {})
    today = _today()
    if phase == "open":
        # AC-8：不再用 nth_trading_day_of_month 決定 NN；改用共用換股日
        rec = nn_rebalance_day.get_or_record(
            mon, now_dt(), recorded_by="sim_trader", paper_dir=PAPER
        )
        D = None
        if "error" in rec:
            _log(f"無法取得 {mon} 換股日紀錄：{rec['error']}。今天不送 NN 單。")
        else:
            try:
                D = date.fromisoformat(rec["rebalance_day"])
            except Exception:
                D = None

        nn_done = _has_nn_open(mon, st)
        nn_retried = _has_nn_retry(mon, st)
        nn_should = False
        kind = None
        if D is not None and today >= D and not nn_done:
            nn_should = True
            kind = "nn_open"
        elif nn_done and not nn_retried:
            nn_day = _nn_open_day(mon, st)
            if nn_day is not None:
                next_d = _next_trading_day(nn_day)
                if next_d is not None and today == next_d:
                    nn_should = True
                    kind = "nn_retry"

        # AC-11：A1 單獨送單只在非 NN 換股／補單日，且用 AC-10 判斷；kind 維持原本的 "open"
        a1_placed_today = st.get("a1_last_day") == today.isoformat()
        sig, is_stale, why = _signal_for_day(today)
        a1_active = combo_active_for(mon)
        a1_need = a1_active and not is_stale and not a1_placed_today

        if nn_should and kind:
            return run(True, kind, only_a1=False)
        elif a1_need:
            return run(True, "open", only_a1=True)
        print(f"今天不需送 NN 單（D={D}，nn_done={nn_done}，retried={nn_retried}）"); return 0
    if st.get("last_trade_day") == today.isoformat():
        return reconcile()
    print("今天沒有送單，不對帳"); return 0


def selftest() -> int:
    check_stop()
    api = login()
    c = api.Contracts.Stocks["0050"]
    px = float(c.limit_down)
    o = {"code": "0050", "side": "Buy", "lot": "IntradayOdd", "qty": 1, "shares": 1, "price": px}
    tr = safe_place(api, c, make_order(api, o))
    print("送出：", tr.order.id, tr.status.status, getattr(tr.status, "msg", ""))
    api.update_status(api.stock_account)
    try:
        api.cancel_order(tr)
        api.update_status(api.stock_account)
        print("刪單後：", tr.status.status, getattr(tr.status, "msg", ""))
    except Exception as e:
        print("刪單失敗：", e)
    print("模擬持股檔數：", len(positions(api)))
    write_status(selftest=f"{stamp()} 0050 1股 送出→{tr.status.status}")
    return 0


SNAP_FILE = PAPER / "sim_snapshot.json"


def _f(x):
    try:
        return float(x)
    except Exception:
        return None


def snapshot() -> int:
    import shioaji as sj
    api = login()
    out = {"updated": stamp(), "simulation": True, "ok": True, "errors": []}
    st = load_state()
    base = st.get("baseline") or {}
    legacy_raw = set((base.get("legacy_positions") or {}).keys()) if base else set()
    # AC-10：legacy 判斷改用 combo_active_for
    t = latest_target()
    mon = t[0] if t else ""
    legacy = {c for c in legacy_raw if not (combo_active_for(mon) and c == A1_TICKER)}
    pos = []
    try:
        for p in api.list_positions(api.stock_account, unit=sj.constant.Unit.Share):
            q = int(p.quantity)
            if not q:
                continue
            avg, last = _f(p.price), _f(p.last_price)
            pnl = _f(getattr(p, "pnl", None))
            pos.append({"code": p.code, "shares": q, "avg": avg, "last": last, "pnl": pnl,
                        "ret": (last / avg - 1) if avg and last else None,
                        "mv": (last or 0) * q})
    except Exception as e:
        out["errors"].append(f"持股：{e}")
    out["positions"] = pos
    try:
        b = api.account_balance()
        out["balance"] = {"acc_balance": _f(getattr(b, "acc_balance", None)),
                          "date": str(getattr(b, "date", "")), "errmsg": str(getattr(b, "errmsg", ""))}
    except Exception as e:
        out["balance"] = None
        out["errors"].append(f"餘額：{e}")
    trades = []
    try:
        api.update_status(api.stock_account)
        for tr in api.list_trades():
            o, s = tr.order, tr.status
            lot = str(getattr(o, "order_lot", "")).split(".")[-1]
            mult = 1 if "Odd" in lot else 1000
            deals = getattr(s, "deals", []) or []
            dq = sum(int(d.quantity) for d in deals)
            trades.append({"code": tr.contract.code, "side": str(o.action).split(".")[-1], "lot": lot,
                           "shares": int(o.quantity) * mult, "price": _f(o.price), "status": str(s.status).split(".")[-1],
                           "deal_shares": dq * mult, "time": str(getattr(s, "order_datetime", "") or "")[:19],
                           "msg": str(getattr(s, "msg", ""))})
    except Exception as e:
        out["errors"].append(f"委託：{e}")
    out["trades"] = trades
    realized = 0.0
    if base.get("start_date"):
        try:
            for r in api.list_profit_loss(api.stock_account, begin_date=base["start_date"],
                                          end_date=_today().isoformat()):
                if r.code not in legacy:
                    realized += float(r.pnl or 0)
        except Exception as e:
            out["errors"].append(f"已實現損益：{e}")
    if base:
        strat = [p for p in pos if p["code"] not in legacy]
        unreal = sum(p["pnl"] or 0 for p in strat)
        out["sleeve"] = {"start_date": base.get("start_date"), "initial": base.get("sleeve_ntd", TOTAL_MAX_NTD),
                         "unrealized": unreal, "realized": realized,
                         "equity": base.get("sleeve_ntd", TOTAL_MAX_NTD) + unreal + realized,
                         "mv": sum(p["mv"] for p in strat)}
    out["baseline"] = base or None
    out["legacy_codes"] = sorted(legacy) if base else sorted({p["code"] for p in pos} - {r["code"] for r in (latest_target() or ("", []))[1]})
    try:
        api.logout()
    except Exception:
        pass
    PAPER.mkdir(exist_ok=True)
    SNAP_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"快照完成：持股 {len(pos)} 檔、委託 {len(trades)} 筆、錯誤 {len(out['errors'])}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="NN 策略模擬送單（只准 simulation）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--submit", action="store_true", help="送到永豐『模擬』帳戶")
    g.add_argument("--reconcile", action="store_true")
    g.add_argument("--auto", choices=["open", "close"])
    g.add_argument("--selftest", action="store_true")
    g.add_argument("--snapshot", action="store_true", help="唯讀快照給面板")
    ap.add_argument("--retry", action="store_true", help="--auto open 時第二個交易日補單一次")
    a = ap.parse_args()
    try:
        if a.submit:
            return run(True)
        if a.reconcile:
            return reconcile()
        if a.auto:
            return auto(a.auto, a.retry)
        if a.selftest:
            return selftest()
        if a.snapshot:
            return snapshot()
        return run(False)
    except SystemExit:
        raise
    except Exception as e:
        write_status(state="error", message=f"{type(e).__name__}: {str(e)[:200]}")
        traceback.print_exc()
        return 3


if __name__ == "__main__":
    sys.exit(main())
