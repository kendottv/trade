"""Offline unit tests for trade-sim-nn-timing v3 (AC-15).

Run from repo root:
  python -m unittest discover snr_backtest/tests_combo
"""
from __future__ import annotations

import csv
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
import importlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))


class TimingTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paper = Path(self.tmp.name) / "paper_nn"
        self.paper.mkdir()
        self.backup = Path(self.tmp.name) / "backups"
        self.backup.mkdir()
        self.nn_out = Path(self.tmp.name) / "nn_out"
        self.nn_out.mkdir()
        os.environ["PAPER_NN_DIR"] = str(self.paper)
        os.environ["PAPER_COMBO_BACKUP"] = str(self.backup)
        os.environ["NN_OUT_DIR"] = str(self.nn_out)
        # reload so modules pick up getenv
        import nn_paper
        import sim_trader
        import nn_rebalance_day
        import nn_strategy
        importlib.reload(nn_paper)
        importlib.reload(sim_trader)
        importlib.reload(nn_rebalance_day)
        importlib.reload(nn_strategy)
        self.nn_paper = nn_paper
        self.sim_trader = sim_trader
        self.nn_rebalance_day = nn_rebalance_day
        # minimal account
        self.acct = {
            "cash": 1_000_000.0,
            "equity": 1_000_000.0,
            "initial_cash": 1_000_000.0,
            "positions": [],
            "pending": [],
            "strategy": "nn_top20_buf40_ind30",
            "created_at": "2026-11-01",
            "last_session": None,
            "last_target": None,
            "paper_only": True,
        }
        (self.paper / "account.json").write_text(json.dumps(self.acct), encoding="utf-8")
        (self.paper / "ledger.csv").write_text(
            "date,ticker,action,reason,price,shares,cash,equity,snr\n", encoding="utf-8"
        )
        (self.paper / "equity.csv").write_text("date,cash,market_value,equity\n", encoding="utf-8")
        (self.paper / "daily_log.md").write_text("# test\n", encoding="utf-8")
        import proc_lock
        proc_lock.acquire = lambda lock: True
        self._install_fake_shioaji()
        # default fixed now for tests that don't override
        self._fixed_now = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)

    def tearDown(self):
        os.environ.pop("PAPER_NN_DIR", None)
        os.environ.pop("PAPER_COMBO_BACKUP", None)
        os.environ.pop("NN_OUT_DIR", None)
        sys.modules.pop("shioaji", None)
        self.tmp.cleanup()

    def _install_fake_shioaji(self):
        fake = MagicMock()
        fake.constant.Action.Buy = "Buy"
        fake.constant.Action.Sell = "Sell"
        fake.constant.StockPriceType.LMT = "LMT"
        fake.constant.OrderType.ROD = "ROD"
        fake.constant.StockOrderLot.IntradayOdd = "IntradayOdd"
        fake.constant.StockOrderLot.Common = "Common"
        fake.constant.Unit.Share = "Share"
        sys.modules["shioaji"] = fake

    def _write_target(self, mon: str, rows: list[dict]):
        p = self.nn_out / f"paper_target_{mon}.csv"
        with p.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "weight", "close", "rank", "score", "industry"])
            w.writeheader()
            w.writerows(rows)

    def _mock_trading_day(self, holidays=None):
        holidays = holidays or set()
        def _is(d):
            if isinstance(d, datetime):
                d = d.date()
            if d.weekday() >= 5:
                return False
            return d.isoformat() not in holidays
        return patch.object(self.nn_rebalance_day.tw_calendar, "is_trading_day", side_effect=_is)

    def _fixed_now_patch(self, dt: datetime | None = None):
        dt = dt or self._fixed_now
        return patch.object(self.nn_paper, "now_dt", return_value=dt), \
               patch.object(self.sim_trader, "now_dt", return_value=dt)


class TestRebalanceDay(TimingTestBase):
    def test_trading_day_before_and_at_cutoff(self):
        # 2026-12-01 is Tuesday
        d = date(2026, 12, 1)
        with self._mock_trading_day():
            # 07:00
            seen = datetime(2026, 12, 1, 7, 0, tzinfo=TZ)
            self.assertEqual(self.nn_rebalance_day.rebalance_day(seen), d)
            # 09:05
            seen = datetime(2026, 12, 1, 9, 5, tzinfo=TZ)
            self.assertEqual(self.nn_rebalance_day.rebalance_day(seen), d)
            # 09:30 exactly
            seen = datetime(2026, 12, 1, 9, 30, tzinfo=TZ)
            self.assertEqual(self.nn_rebalance_day.rebalance_day(seen), d)

    def test_trading_day_after_cutoff(self):
        d = date(2026, 12, 1)
        next_d = date(2026, 12, 2)
        with self._mock_trading_day():
            # 09:31
            seen = datetime(2026, 12, 1, 9, 31, tzinfo=TZ)
            self.assertEqual(self.nn_rebalance_day.rebalance_day(seen), next_d)
            # 16:00
            seen = datetime(2026, 12, 1, 16, 0, tzinfo=TZ)
            self.assertEqual(self.nn_rebalance_day.rebalance_day(seen), next_d)

    def test_weekend_and_holiday(self):
        # Saturday 2026-12-05 → Monday 2026-12-07
        sat = datetime(2026, 12, 5, 10, 0, tzinfo=TZ)
        with self._mock_trading_day():
            self.assertEqual(self.nn_rebalance_day.rebalance_day(sat), date(2026, 12, 7))
        # holiday 2026-12-25 (Christmas, in TWSE_HOLIDAYS)
        hol = datetime(2026, 12, 25, 8, 0, tzinfo=TZ)
        with self._mock_trading_day(holidays={"2026-12-25"}):
            # 25 is Friday, next is 28 (Mon) if 26-27 weekend
            self.assertEqual(self.nn_rebalance_day.rebalance_day(hol), date(2026, 12, 28))


class TestRecordOnce(TimingTestBase):
    def test_second_call_does_not_overwrite(self):
        mon = "2026-12"
        seen1 = datetime(2026, 12, 1, 9, 5, tzinfo=TZ)
        with self._mock_trading_day():
            rec1 = self.nn_rebalance_day.get_or_record(mon, seen1, recorded_by="sim_trader", paper_dir=self.paper)
            self.assertEqual(rec1["rebalance_day"], "2026-12-01")
            self.assertEqual(rec1["recorded_by"], "sim_trader")
            # second call different time and caller
            seen2 = datetime(2026, 12, 1, 16, 0, tzinfo=TZ)
            rec2 = self.nn_rebalance_day.get_or_record(mon, seen2, recorded_by="nn_paper", paper_dir=self.paper)
            self.assertEqual(rec2["rebalance_day"], "2026-12-01")
            self.assertEqual(rec2["recorded_by"], "sim_trader")
            self.assertEqual(rec2["first_seen_at"], rec1["first_seen_at"])
        # file exists and has one entry
        data = json.loads((self.paper / "nn_rebalance_days.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1)
        self.assertIn(mon, data)

    def test_snapshot_and_dryrun_do_not_write(self):
        # --snapshot and dry-run must not call get_or_record / write the file
        self.assertFalse((self.paper / "nn_rebalance_days.json").exists())
        with patch.object(self.sim_trader, "login", side_effect=Exception("no login")), \
             patch.object(self.sim_trader, "latest_target", return_value=("2026-12", [{"code": "2330", "weight": 1.0, "close": 100.0}])), \
             self._fixed_now_patch()[1]:
            self.sim_trader.run(False)  # dry-run
        self.assertFalse((self.paper / "nn_rebalance_days.json").exists())
        # snapshot
        with patch.object(self.sim_trader, "login", return_value=MagicMock()), \
             patch.object(self.sim_trader, "latest_target", return_value=("2026-12", [{"code": "2330", "weight": 1.0, "close": 100.0}])), \
             self._fixed_now_patch()[1]:
            api = MagicMock()
            api.list_positions.return_value = []
            api.account_balance.return_value = MagicMock(acc_balance=0)
            api.list_trades.return_value = []
            api.list_profit_loss.return_value = []
            with patch.object(self.sim_trader, "login", return_value=api):
                self.sim_trader.snapshot()
        self.assertFalse((self.paper / "nn_rebalance_days.json").exists())


class TestSimTiming(TimingTestBase):
    def _setup_sim_mocks(self, fixed: date, mon: str = "2026-12", rows=None):
        if rows is None:
            rows = [{"code": "2330", "weight": 1.0, "close": 100.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        patches = [
            patch.object(self.sim_trader, "_today", return_value=fixed),
            patch.object(self.sim_trader, "login", return_value=MagicMock()),
            patch.object(self.sim_trader, "safe_place", return_value=MagicMock(order=MagicMock(id="x"), status=MagicMock(status="OK", msg=""))),
            patch.object(self.sim_trader, "make_order", return_value=MagicMock()),
            patch.object(self.sim_trader, "positions", return_value={}),
            patch.object(self.sim_trader, "snap_prices", return_value={"2330": {"close": 100.0, "ask": 100.0}, "0050": {"close": 100.0, "ask": 100.0}}),
            patch.object(self.sim_trader, "latest_target", return_value=(mon, rows)),
            patch.object(self.sim_trader.tw_calendar, "is_trading_day", side_effect=lambda d: d.weekday() < 5),
            patch.object(self.sim_trader, "now_dt", return_value=datetime(fixed.year, fixed.month, fixed.day, 9, 0, tzinfo=TZ)),
        ]
        return patches

    def test_n1_n2_n3_same_day_open_and_retry(self):
        # new target first seen before 09:05 on trading day → nn_open that day, nn_retry next, nothing third
        for n_day in (1, 2, 3):
            with self.subTest(n=n_day):
                # reset state
                if (self.paper / "sim_state.json").exists():
                    (self.paper / "sim_state.json").unlink()
                if (self.paper / "nn_rebalance_days.json").exists():
                    (self.paper / "nn_rebalance_days.json").unlink()
                fixed = date(2026, 12, n_day)  # assume trading
                patches = self._setup_sim_mocks(fixed)
                with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], \
                     self._mock_trading_day():
                    # first run: should nn_open
                    self.sim_trader.auto("open", True)
                    st = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
                    self.assertIn("nn_open", st.get("2026-12", {}))
                    # next trading day
                    next_fixed = fixed + timedelta(days=1)
                    while next_fixed.weekday() >= 5:
                        next_fixed += timedelta(days=1)
                    with patch.object(self.sim_trader, "_today", return_value=next_fixed), \
                         patch.object(self.sim_trader, "now_dt", return_value=datetime(next_fixed.year, next_fixed.month, next_fixed.day, 9, 0, tzinfo=TZ)):
                        self.sim_trader.auto("open", True)
                    st2 = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
                    self.assertIn("nn_retry", st2.get("2026-12", {}))
                    # third day
                    third = next_fixed + timedelta(days=1)
                    while third.weekday() >= 5:
                        third += timedelta(days=1)
                    with patch.object(self.sim_trader, "_today", return_value=third), \
                         patch.object(self.sim_trader, "now_dt", return_value=datetime(third.year, third.month, third.day, 9, 0, tzinfo=TZ)), \
                         patch.object(self.sim_trader, "safe_place") as mplace:
                        self.sim_trader.auto("open", True)
                        # no additional nn call that places NN orders
                    st3 = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
                    self.assertEqual(st3["2026-12"].get("nn_open"), st2["2026-12"].get("nn_open"))
                    self.assertEqual(st3["2026-12"].get("nn_retry"), st2["2026-12"].get("nn_retry"))

    def test_late_target_fourth_day_10am(self):
        # target appears on 4th trading day 10:00 → D = 5th trading day
        mon = "2026-12"
        day4 = date(2026, 12, 4)
        seen = datetime(2026, 12, 4, 10, 0, tzinfo=TZ)
        with self._mock_trading_day():
            rec = self.nn_rebalance_day.get_or_record(mon, seen, recorded_by="sim_trader", paper_dir=self.paper)
            self.assertEqual(rec["rebalance_day"], "2026-12-07")  # 12-04 Friday 10:00 → next Mon
        # now run auto on 12-07 should nn_open
        fixed = date(2026, 12, 7)
        patches = self._setup_sim_mocks(fixed, mon)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            self.sim_trader.auto("open", True)
        st = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
        self.assertIn("nn_open", st.get(mon, {}))

    def test_repeat_same_day_and_next_no_extra(self):
        mon = "2026-12"
        fixed = date(2026, 12, 1)
        patches = self._setup_sim_mocks(fixed, mon)
        with patches[0], patches[1], patches[2] as mplace, patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], \
             self._mock_trading_day():
            self.sim_trader.auto("open", True)
            calls1 = mplace.call_count
            # same day again
            self.sim_trader.auto("open", True)
            self.assertEqual(mplace.call_count, calls1)  # no extra place for NN
        # next day is retry, then again no more
        next_fixed = date(2026, 12, 2)
        with patch.object(self.sim_trader, "_today", return_value=next_fixed), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 2, 9, 0, tzinfo=TZ)), \
             patches[1], patches[2] as mplace2, patches[3], patches[4], patches[5], patches[6], patches[7]:
            self.sim_trader.auto("open", True)
            c1 = mplace2.call_count
            self.sim_trader.auto("open", True)
            self.assertEqual(mplace2.call_count, c1)

    def test_a1_only_does_not_write_nn_open(self):
        # switched, not NN day, A1 signal on → only A1, no nn_open; kind remains "open"
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        a["combo_since"] = "2026-11-01"
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        fixed = date(2026, 12, 10)  # not a rebalance day for new mon
        self._write_target("2026-11", [{"code": "2330", "weight": 1.0, "close": 100.0, "rank": 1, "score": 1.0, "industry": "SEMI"}])
        prev = (fixed - timedelta(days=1)).isoformat()
        sig = {"date": prev, "signal": "on", "stale": False}
        (self.paper / "a1_signal.json").write_text(json.dumps(sig), encoding="utf-8")
        future_rec = {"rebalance_day": "2099-01-01", "first_seen_at": "2026-12-10 09:00:00+0800", "recorded_by": "test"}
        with patch.object(self.sim_trader, "_today", return_value=fixed), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 10, 9, 0, tzinfo=TZ)), \
             patch("nn_rebalance_day.get_or_record", return_value=future_rec), \
             patch.object(self.sim_trader, "login", return_value=MagicMock()), \
             patch.object(self.sim_trader, "safe_place") as mplace, \
             patch.object(self.sim_trader, "make_order", return_value=MagicMock()), \
             patch.object(self.sim_trader, "positions", return_value={"0050": 0}), \
             patch.object(self.sim_trader, "snap_prices", return_value={"0050": {"close": 100.0, "ask": 100.0}, "2330": {"close": 100.0}}), \
             patch.object(self.sim_trader, "latest_target", return_value=("2026-11", [{"code": "2330", "weight": 1.0, "close": 100.0}])), \
             patch.object(self.sim_trader.tw_calendar, "is_trading_day", return_value=True):
            self.sim_trader.auto("open", True)
            self.assertTrue(mplace.called)
        st = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8")) if (self.paper / "sim_state.json").exists() else {}
        self.assertNotIn("nn_open", st.get("2026-11", {}))
        self.assertNotIn("open", st.get("2026-11", {}))

    def test_old_open_key_with_and_without_non_a1_orders(self):
        mon = "2026-11"
        # case 1: open + non-0050 order → treated as done
        st = {mon: {"open": "2026-11-03 09:05:00"}}
        (self.paper / "sim_state.json").write_text(json.dumps(st), encoding="utf-8")
        orders = [{"time": "t", "mon": mon, "kind": "open", "code": "2330", "side": "Buy", "lot": "Common",
                   "qty": 1, "shares": 1000, "price": 100, "amount": 100000, "order_id": "x", "status": "OK",
                   "deal_shares": "", "deal_avg": "", "msg": ""}]
        p = self.paper / f"sim_orders_{mon}.csv"
        with p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(orders[0].keys()))
            w.writeheader()
            w.writerows(orders)
        self.assertTrue(self.sim_trader._has_nn_open(mon, st[mon]))
        # case 2: open but only 0050 → not done
        st2 = {mon: {"open": "2026-11-03 09:05:00"}}
        orders2 = [{"time": "t", "mon": mon, "kind": "open", "code": "0050", "side": "Buy", "lot": "Common",
                    "qty": 1, "shares": 1000, "price": 100, "amount": 100000, "order_id": "x", "status": "OK",
                    "deal_shares": "", "deal_avg": "", "msg": ""}]
        with p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(orders2[0].keys()))
            w.writeheader()
            w.writerows(orders2)
        self.assertFalse(self.sim_trader._has_nn_open(mon, st2[mon]))


class TestWeightsAC10(TimingTestBase):
    def test_three_cases(self):
        mon = "2026-12"
        # 1. no combo_since, mon != last_target → 60/40
        a = {"last_target": "2026-11"}
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        self.assertTrue(self.sim_trader.combo_active_for(mon))
        # 2. no combo_since, mon == last_target → 100%
        a["last_target"] = mon
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        self.assertFalse(self.sim_trader.combo_active_for(mon))
        # 3. has combo_since → 60/40
        a["combo_since"] = "2026-12-01"
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        self.assertTrue(self.sim_trader.combo_active_for(mon))

    def test_d_day_09_05_paper_not_switched_uses_60_40(self):
        # D day, paper has no combo_since yet, mon != last_target
        mon = "2026-12"
        a = {"last_target": "2026-11", "cash": 1000000}
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        fixed = date(2026, 12, 1)
        rows = [{"code": "2330", "weight": 1.0, "close": 100.0}]
        with patch.object(self.sim_trader, "latest_target", return_value=(mon, rows)), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 1, 9, 5, tzinfo=TZ)):
            px = {"2330": {"close": 100.0}, "0050": {"close": 100.0}}
            tgt = self.sim_trader.target_shares(rows, px, a1_signal="on", mon=mon)
            # 60/40
            self.assertEqual(tgt["2330"], int(980000 * 0.6 // 100))
            self.assertEqual(tgt["0050"], int(980000 * 0.4 // 100))


class TestNNAndA1SameBatch(TimingTestBase):
    def test_nn_day_0050_and_nn_together_no_separate_a1(self):
        mon = "2026-12"
        fixed = date(2026, 12, 1)
        a = {"last_target": "2026-11"}  # will use 60/40
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        prev = (fixed - timedelta(days=1)).isoformat()
        sig = {"date": prev, "signal": "on", "stale": False}
        (self.paper / "a1_signal.json").write_text(json.dumps(sig), encoding="utf-8")
        rows = [{"code": "2330", "weight": 1.0, "close": 100.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        api = MagicMock()
        def _stock(code):
            m = MagicMock()
            m.code = code
            return m
        api.Contracts.Stocks.__getitem__.side_effect = _stock
        with patch.object(self.sim_trader, "_today", return_value=fixed), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 1, 9, 5, tzinfo=TZ)), \
             patch.object(self.sim_trader, "login", return_value=api), \
             patch.object(self.sim_trader, "safe_place") as mplace, \
             patch.object(self.sim_trader, "make_order", return_value=MagicMock()), \
             patch.object(self.sim_trader, "positions", return_value={}), \
             patch.object(self.sim_trader, "snap_prices", return_value={"2330": {"close": 100.0, "ask": 100.0}, "0050": {"close": 100.0, "ask": 100.0}}), \
             patch.object(self.sim_trader, "latest_target", return_value=(mon, rows)), \
             self._mock_trading_day(), \
             patch.object(self.sim_trader.tw_calendar, "is_trading_day", return_value=True):
            self.sim_trader.auto("open", True)
            codes = []
            for call in mplace.call_args_list:
                codes.append(call.args[1].code if hasattr(call.args[1], "code") else "unknown")
            # both in same run
            self.assertIn("2330", codes)
            self.assertIn("0050", codes)
        # no separate a1-only run that day
        st = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
        self.assertIn("nn_open", st[mon])
        self.assertEqual(st[mon].get("a1_last_day"), fixed.isoformat())


class TestSimStop(TimingTestBase):
    def test_sim_stop_no_order_no_record(self):
        (self.paper / "SIM_STOP").write_text("", encoding="utf-8")
        with self.assertRaises(SystemExit), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)):
            self.sim_trader.auto("open", True)
        self.assertFalse((self.paper / "nn_rebalance_days.json").exists())
        # also no place
        with patch.object(self.sim_trader, "safe_place") as mplace, \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)):
            with self.assertRaises(SystemExit):
                self.sim_trader.run(True, "nn_open")
            self.assertFalse(mplace.called)

    def test_orders_only_via_safe_place_sim_true(self):
        self.assertTrue(self.sim_trader.SIMULATION_ONLY)
        with patch.object(self.sim_trader, "login") as mlogin, \
             patch.object(self.sim_trader, "safe_place") as mplace, \
             patch.object(self.sim_trader, "make_order", return_value=MagicMock()), \
             patch.object(self.sim_trader, "positions", return_value={}), \
             patch.object(self.sim_trader, "snap_prices", return_value={"2330": {"close": 100.0}}), \
             patch.object(self.sim_trader, "latest_target", return_value=("2026-12", [{"code": "2330", "weight": 1.0, "close": 100.0}])), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)):
            api = MagicMock()
            api.Contracts.Stocks.__getitem__.return_value = MagicMock(code="2330")
            mlogin.return_value = api
            mplace.return_value = MagicMock(order=MagicMock(id="x"), status=MagicMock(status="OK", msg=""))
            self.sim_trader.run(True, "nn_open")
            self.assertTrue(mplace.called)


class TestPaperTiming(TimingTestBase):
    def test_d_less_than_no_rebalance(self):
        # seen at 16:00 today → D = next trading day; today daily does not rebalance
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        today = date(2026, 12, 1)
        seen = datetime(2026, 12, 1, 16, 0, tzinfo=TZ)
        with self._mock_trading_day():
            self.nn_rebalance_day.get_or_record(mon, seen, recorded_by="nn_paper", paper_dir=self.paper)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 16, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"):
            self.nn_paper.daily()
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertIsNone(a.get("last_target"))  # not updated
        self.assertNotIn("combo_since", a)
        log = (self.paper / "daily_log.md").read_text(encoding="utf-8")
        self.assertIn("換股日是", log)

    def test_d_equals_uses_open_price(self):
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        today = date(2026, 12, 1)
        open_px = 1000.0
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": open_px, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"), \
             self._mock_trading_day():
            # force record as seen early
            self.nn_rebalance_day.get_or_record(mon, datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
                                                recorded_by="nn_paper", paper_dir=self.paper)
            self.nn_paper.daily()
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(a["last_target"], mon)
        ledger = (self.paper / "ledger.csv").read_text(encoding="utf-8")
        # fill price = open * 1.001
        self.assertIn(str(round(open_px * 1.001, 4)), ledger)
        self.assertIn("NN 調倉", ledger)

    def test_missing_open_no_rebalance_retry_next_day(self):
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        today = date(2026, 12, 1)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"), \
             self._mock_trading_day():
            self.nn_rebalance_day.get_or_record(mon, datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
                                                recorded_by="nn_paper", paper_dir=self.paper)
            self.nn_paper.daily()
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertIsNone(a.get("last_target"))
        log = (self.paper / "daily_log.md").read_text(encoding="utf-8")
        self.assertIn("開盤價拿不到", log)
        # next day has open → rebalance
        next_day = date(2026, 12, 2)
        with patch.object(self.nn_paper, "_today", return_value=next_day), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 2, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1010.0, "0050": 101.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1010.0, "test")}), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"):
            self.nn_paper.daily()
        a2 = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(a2["last_target"], mon)
        ledger = (self.paper / "ledger.csv").read_text(encoding="utf-8")
        self.assertIn(str(round(1010.0 * 1.001, 4)), ledger)

    def test_cutover_on_execution_day_backup_and_cash_cap(self):
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        # low cash to test cap
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        a["cash"] = 40_000.0
        a["positions"] = [{"ticker": "2330", "name": "test", "shares": 960, "avg_price": 1000.0, "last": 1000.0,
                           "entry_date": "2026-10-01", "price_src": "test"}]
        a["equity"] = a["cash"] + 960 * 1000.0
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        today = date(2026, 12, 1)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"), \
             self._mock_trading_day():
            self.nn_rebalance_day.get_or_record(mon, datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
                                                recorded_by="nn_paper", paper_dir=self.paper)
            self.nn_paper.daily()
        a2 = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(a2["combo_since"], today.isoformat())
        self.assertLessEqual(a2.get("a1", {}).get("cash", 0), a2["cash"] + 1e-4)
        self.assertGreaterEqual(a2["cash"], 0.0)
        ledger = (self.paper / "ledger.csv").read_text(encoding="utf-8")
        self.assertIn("combo_cutover", ledger)

    def test_history_rows_unchanged(self):
        # pre-existing ledger / equity rows stay
        old_ledger = "date,ticker,action,reason,price,shares,cash,equity,snr\n2026-11-03,2330,BUY,NN 調倉 2026-10,100,10,900000,1000000,\n"
        (self.paper / "ledger.csv").write_text(old_ledger, encoding="utf-8")
        old_eq = "date,cash,market_value,equity\n2026-11-03,900000,100000,1000000\n"
        (self.paper / "equity.csv").write_text(old_eq, encoding="utf-8")
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        today = date(2026, 12, 1)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"), \
             self._mock_trading_day():
            self.nn_rebalance_day.get_or_record(mon, datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
                                                recorded_by="nn_paper", paper_dir=self.paper)
            self.nn_paper.daily()
        led = (self.paper / "ledger.csv").read_text(encoding="utf-8")
        self.assertIn("2026-11-03,2330,BUY", led)
        eq = (self.paper / "equity.csv").read_text(encoding="utf-8")
        self.assertIn("2026-11-03,900000,100000,1000000", eq)

    def test_switched_monthly_rebalance_a1_cash_cap(self):
        """AC-6：已切換、用開盤價每月再平衡後 a1.cash ≤ 帳戶現金。"""
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        a["combo_since"] = "2026-11-01"
        a["strategy"] = "nn3_60_a1_40"
        a["last_target"] = "2026-11"
        a["cash"] = 30_000.0
        a["a1"] = {"target_ntd": 400000.0, "cash": 10000.0, "shares": 50, "state": "holding"}
        a["positions"] = [
            {"ticker": "2330", "name": "TSMC", "shares": 970, "avg_price": 1000.0, "last": 1000.0,
             "entry_date": "2026-11-01", "entry_snr": None, "time_stop_count": 0, "trail_armed": False,
             "nn_rank": 1, "nn_score": 1, "industry": "SEMI"},
            {"ticker": "0050", "name": "元大台灣50", "shares": 50, "avg_price": 100.0, "last": 100.0,
             "entry_date": "2026-11-01", "entry_snr": None, "time_stop_count": 0, "trail_armed": False,
             "nn_rank": None, "nn_score": None, "industry": "ETF"},
        ]
        (self.paper / "account.json").write_text(json.dumps(a), encoding="utf-8")
        today = date(2026, 12, 1)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 9, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test"), "0050": (100.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"), \
             self._mock_trading_day():
            self.nn_rebalance_day.get_or_record(mon, datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
                                                recorded_by="nn_paper", paper_dir=self.paper)
            self.nn_paper.daily()
        a2 = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertLessEqual(a2["a1"]["cash"], a2["cash"] + 1e-4)
        self.assertGreaterEqual(a2["cash"], 0.0)


class TestConsistentDay(TimingTestBase):
    def test_ac12_early_seen_same_day(self):
        # target 07:00 → sim 09:05 writes, D=today → paper same day 16:00 rebalances
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        seen = datetime(2026, 12, 1, 7, 0, tzinfo=TZ)
        with self._mock_trading_day():
            rec = self.nn_rebalance_day.get_or_record(mon, seen, recorded_by="sim_trader", paper_dir=self.paper)
            self.assertEqual(rec["rebalance_day"], "2026-12-01")
        # paper on same day
        today = date(2026, 12, 1)
        with patch.object(self.nn_paper, "_today", return_value=today), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 1, 16, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"):
            self.nn_paper.daily()
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(a["last_target"], mon)
        self.assertEqual(a.get("combo_since"), "2026-12-01")

    def test_ac12_late_seen_next_day(self):
        # target 10:00 → paper 16:00 writes, D=next → both on next day
        mon = "2026-12"
        rows = [{"code": "2330", "weight": 1.0, "close": 1000.0, "rank": 1, "score": 1.0, "industry": "SEMI"}]
        self._write_target(mon, rows)
        seen = datetime(2026, 12, 1, 10, 0, tzinfo=TZ)
        with self._mock_trading_day():
            rec = self.nn_rebalance_day.get_or_record(mon, seen, recorded_by="nn_paper", paper_dir=self.paper)
            self.assertEqual(rec["rebalance_day"], "2026-12-02")
        # paper on next day
        next_day = date(2026, 12, 2)
        with patch.object(self.nn_paper, "_today", return_value=next_day), \
             patch.object(self.nn_paper, "now_dt", return_value=datetime(2026, 12, 2, 16, 0, tzinfo=TZ)), \
             patch.object(self.nn_paper, "fetch_opens", return_value={"2330": 1000.0, "0050": 100.0}), \
             patch.object(self.nn_paper, "fetch_closes", return_value={"2330": (1000.0, "test")}), \
             patch.object(self.nn_paper, "latest_target", return_value=(mon, rows)), \
             patch.object(self.nn_paper, "_do_backup", return_value=True), \
             patch.object(self.nn_paper.stock_names, "refresh_if_old"):
            self.nn_paper.daily()
        a = json.loads((self.paper / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(a["last_target"], mon)
        # sim also on next day sends nn_open
        with patch.object(self.sim_trader, "_today", return_value=next_day), \
             patch.object(self.sim_trader, "now_dt", return_value=datetime(2026, 12, 2, 9, 5, tzinfo=TZ)), \
             patch.object(self.sim_trader, "login", return_value=MagicMock()), \
             patch.object(self.sim_trader, "safe_place", return_value=MagicMock(order=MagicMock(id="x"), status=MagicMock(status="OK", msg=""))), \
             patch.object(self.sim_trader, "make_order", return_value=MagicMock()), \
             patch.object(self.sim_trader, "positions", return_value={}), \
             patch.object(self.sim_trader, "snap_prices", return_value={"2330": {"close": 100.0, "ask": 100.0}, "0050": {"close": 100.0}}), \
             patch.object(self.sim_trader, "latest_target", return_value=(mon, rows)), \
             patch.object(self.sim_trader.tw_calendar, "is_trading_day", return_value=True):
            self.sim_trader.auto("open", True)
        st = json.loads((self.paper / "sim_state.json").read_text(encoding="utf-8"))
        self.assertIn("nn_open", st.get(mon, {}))


class TestFetchOpensYFinance(TimingTestBase):
    def test_fetch_opens_single_ticker_multiindex_price_ticker(self):
        """單檔 yfinance 1.6.0 真實結構：兩層欄位（Price × Ticker），能正確取當天 Open。"""
        import pandas as pd
        day = "2026-12-01"
        idx = pd.DatetimeIndex([pd.Timestamp(day)])
        # 真實結構：level 0 = Price（Open/High/...），level 1 = Ticker
        arrays = [["Open", "High", "Low", "Close", "Volume"],
                  ["2330.TW", "2330.TW", "2330.TW", "2330.TW", "2330.TW"]]
        cols = pd.MultiIndex.from_arrays(arrays, names=["Price", "Ticker"])
        data = [[123.45, 124.0, 122.0, 123.0, 1000]]
        df = pd.DataFrame(data, index=idx, columns=cols)
        with patch.dict(sys.modules, {"yfinance": MagicMock()}), \
             patch("yfinance.download", return_value=df), \
             patch.object(self.nn_paper, "quotes", None):
            out = self.nn_paper.fetch_opens(["2330"], day)
        self.assertEqual(out.get("2330"), 123.45)

    def test_fetch_opens_single_ticker_multiindex_ticker_price(self):
        """單檔 Ticker × Price 兩層欄位（group_by="ticker" 實際結構），能正確取當天 Open。"""
        import pandas as pd
        day = "2026-12-01"
        idx = pd.DatetimeIndex([pd.Timestamp(day)])
        # Ticker 在第一層，Price 在第二層
        arrays = [["2330.TW", "2330.TW", "2330.TW", "2330.TW", "2330.TW"],
                  ["Open", "High", "Low", "Close", "Volume"]]
        cols = pd.MultiIndex.from_arrays(arrays, names=["Ticker", "Price"])
        data = [[123.45, 124.0, 122.0, 123.0, 1000]]
        df = pd.DataFrame(data, index=idx, columns=cols)
        with patch.dict(sys.modules, {"yfinance": MagicMock()}), \
             patch("yfinance.download", return_value=df), \
             patch.object(self.nn_paper, "quotes", None):
            out = self.nn_paper.fetch_opens(["2330"], day)
        self.assertEqual(out.get("2330"), 123.45)

    def test_fetch_opens_single_ticker_flat_columns(self):
        """額外案例：單檔一層欄位也能正確取當天 Open。"""
        import pandas as pd
        day = "2026-12-01"
        idx = pd.DatetimeIndex([pd.Timestamp(day)])
        df = pd.DataFrame({"Open": [99.9], "High": [100], "Low": [99], "Close": [99.5], "Volume": [1]}, index=idx)
        with patch.dict(sys.modules, {"yfinance": MagicMock()}), \
             patch("yfinance.download", return_value=df), \
             patch.object(self.nn_paper, "quotes", None):
            out = self.nn_paper.fetch_opens(["2330"], day)
        self.assertEqual(out.get("2330"), 99.9)

    def test_fetch_opens_multi_ticker_exact_day(self):
        """多檔 yfinance DataFrame（group_by ticker 或 Price × Ticker）能正確只取當天列。"""
        import pandas as pd
        day = "2026-12-01"
        idx = pd.DatetimeIndex([pd.Timestamp(day)])
        # 模擬 Price × Ticker 兩層
        arrays = [["Open", "Open", "Close", "Close"],
                  ["2330.TW", "0050.TW", "2330.TW", "0050.TW"]]
        cols = pd.MultiIndex.from_arrays(arrays, names=["Price", "Ticker"])
        data = [[1000.0, 100.0, 1005.0, 101.0]]
        df = pd.DataFrame(data, index=idx, columns=cols)
        with patch.dict(sys.modules, {"yfinance": MagicMock()}), \
             patch("yfinance.download", return_value=df), \
             patch.object(self.nn_paper, "quotes", None):
            out = self.nn_paper.fetch_opens(["2330", "0050"], day)
        self.assertEqual(out.get("2330"), 1000.0)
        self.assertEqual(out.get("0050"), 100.0)

    def test_fetch_opens_missing_exact_day_returns_empty(self):
        """沒有日期等於 day 的列時視為拿不到。"""
        import pandas as pd
        day = "2026-12-01"
        idx = pd.DatetimeIndex([pd.Timestamp("2026-11-30")])  # 前一天
        arrays = [["Open"], ["2330.TW"]]
        cols = pd.MultiIndex.from_arrays(arrays, names=["Price", "Ticker"])
        df = pd.DataFrame([[999.0]], index=idx, columns=cols)
        with patch.dict(sys.modules, {"yfinance": MagicMock()}), \
             patch("yfinance.download", return_value=df), \
             patch.object(self.nn_paper, "quotes", None):
            out = self.nn_paper.fetch_opens(["2330"], day)
        self.assertNotIn("2330", out)
