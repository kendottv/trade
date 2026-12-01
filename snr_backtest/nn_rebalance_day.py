r"""共用換股日規則（trade-sim-nn-timing v3 / AC-1）。

只提供純函式 rebalance_day() 與 get_or_record()。
本模組不可 import broker / shioaji / quotes。
nn_rebalance_days.json 路徑在每次呼叫時才決定（讀 PAPER_NN_DIR 或由呼叫端傳入），
避免 import 時固定路徑導致舊測試寫到真的 paper_nn\。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import tw_calendar  # noqa: E402

TZ = timezone(timedelta(hours=8))
CUTOFF_TIME = time(9, 30)
FILENAME = "nn_rebalance_days.json"


def _to_taipei(dt: datetime | str) -> datetime:
    """把輸入轉成台北時區的 aware datetime。"""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if not isinstance(dt, datetime):
        raise TypeError(f"first_seen_at 必須是 datetime 或 ISO 字串，收到 {type(dt)}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def rebalance_day(first_seen_at: datetime | str) -> date:
    """回傳第一個「is_trading_day 且當天 09:30（台北）≥ first_seen_at」的日期。

    例：
    - 交易日 07:00 / 09:05 / 09:30 看到 → 當天
    - 交易日 09:31 / 16:00 看到 → 下一個交易日
    - 週末 / 休市日看到 → 之後第一個交易日
    """
    seen = _to_taipei(first_seen_at)
    d = seen.date()
    for _ in range(40):  # 足夠涵蓋連假
        if tw_calendar.is_trading_day(d):
            cutoff = datetime.combine(d, CUTOFF_TIME, tzinfo=TZ)
            if cutoff >= seen:
                return d
        d += timedelta(days=1)
    raise RuntimeError(f"從 {seen} 起 40 天內找不到符合的交易日")


def _paper_dir(paper_dir: Path | str | None = None) -> Path:
    """每次呼叫時才決定路徑，不在 import 時固定。"""
    if paper_dir is not None:
        return Path(paper_dir)
    env = os.getenv("PAPER_NN_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "paper_nn"


def _load_json(path: Path) -> dict | None:
    """讀檔。不存在回 {}；損毀回 None（呼叫端當天不換股）。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _atomic_write(path: Path, data: dict) -> None:
    """原子寫入：先寫暫存檔再 os.replace。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def get_or_record(
    mon: str,
    now: datetime | str,
    recorded_by: str = "",
    paper_dir: Path | str | None = None,
) -> dict:
    """讀 paper_nn/nn_rebalance_days.json。

    - 已有 mon：不覆寫，直接回傳該筆。
    - 沒有 mon：寫入 {"first_seen_at", "rebalance_day", "recorded_by"} 後回傳。
    - 檔案損毀：不覆寫，回傳 {"error": "..."}，呼叫端當天不換股。

    只有 sim_trader.py --auto open 與 nn_paper.py --daily 應呼叫本函式寫入。
    """
    paper = _paper_dir(paper_dir)
    path = paper / FILENAME
    data = _load_json(path)
    if data is None:
        return {"error": f"{FILENAME} 損毀，無法解析，當天不換股"}

    if mon in data and isinstance(data[mon], dict):
        return data[mon]

    # 不存在才寫入
    seen = _to_taipei(now)
    d = rebalance_day(seen)
    rec = {
        "first_seen_at": seen.strftime("%Y-%m-%d %H:%M:%S%z"),
        "rebalance_day": d.isoformat(),
        "recorded_by": recorded_by or "unknown",
    }
    data[mon] = rec
    try:
        _atomic_write(path, data)
    except Exception as e:
        return {"error": f"寫入 {FILENAME} 失敗：{e}"}
    return rec
