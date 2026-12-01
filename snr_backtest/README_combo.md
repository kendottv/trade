# NN3 60% + CTA A1 40% 紙上 / 模擬組合（v4）回滾說明

## 切換前備份位置

部署後第一次遇到新的 NN3 月目標時，程式會自動把當時的

- `paper_nn/account.json`
- `paper_nn/ledger.csv`
- `paper_nn/equity.csv`
- `paper_nn/daily_log.md`

複製到 repo 外面的

`C:\Users\AUSER\trade_backups\paper_combo\backup_pre_combo_<YYYYMMDD-HHMMSS>\`

並寫入 `manifest.txt`（每檔 sha256）。該資料夾已存在時不會覆寫。

## 回滾步驟（AC-15）

1. **先放停止開關**  
   在 `snr_backtest/paper_nn/` 建立空檔 `SIM_STOP`。模擬端任何送單／對帳都會立刻停止。

2. **封存目前紙上檔（不刪）**  
   把目前的  
   `account.json`、`ledger.csv`、`equity.csv`、`daily_log.md`、`a1_signal.json`、`a1_signals.csv`  
   移到  
   `C:\Users\AUSER\trade_backups\paper_combo\rollback_archive_<YYYYMMDD-HHMMSS>\`  
   （資料夾不存在時自己建立）。不要刪除。

3. **從備份還原**  
   從最近的 `backup_pre_combo_*` 把四個檔案複製回 `paper_nn\`。  
   用該資料夾內 `manifest.txt` 的 sha256 核對每個複本與備份檔相同。

4. **程式碼**  
   由砍豆決定（例如 `git revert` 或切回 base commit）。**不要 force push**。

5. **模擬帳戶與 sim_state.json**  
   - 模擬帳戶裡 A1 買進的 0050 如何處理（賣出、保留、或手動調整）由砍豆決定。  
   - `sim_state.json` 的 `baseline.legacy_positions` 保持原樣（規格要求不改）。  
   - 程式**不會**自動處理模擬帳戶或還原 `sim_state.json`。回滾後舊程式會再次把 0050 視為 legacy，因此**一定要先放 SIM_STOP**。

6. **確認**  
   在 `snr_backtest` 用 `.venv` 執行：  
   `python nn_paper.py --status`  
   確認策略回到切換前狀態、權益曲線接回。

## 注意

- 回滾後，切換期間的紙上紀錄只留在 `rollback_archive_*` 資料夾，不會自動合併回主帳戶。
- `a1_signal.json` / `a1_signals.csv` 與更新後的 `data/TWII.csv` 會被 `git_daily.bat` 推到公開 repo（內容只有指數與訊號）。
- 本說明不涉及真實下單。所有模擬送單仍只走 `sim_trader.login()` + `safe_place()`，`SIMULATION_ONLY = True`。

---

## 換股日時點（trade-sim-nn-timing v3）

紙上帳戶與永豐模擬帳戶共用同一份換股日紀錄，兩邊在同一天用開盤價換股。

### 換股日 D 的規則

某個 NN3 目標月份 M 第一次被永豐開盤排程（`--auto open`）或紙上每日排程（`--daily`）看到時，記下時間 `first_seen_at`。

換股日 D = 第一個符合以下條件的交易日：
- `tw_calendar.is_trading_day(d)` 為真
- d 當天 09:30（台北時間）≥ `first_seen_at`

例：
- 交易日 07:00 或 09:05 看到 → D = 當天
- 交易日 09:31 或 16:00 看到 → D = 下一個交易日
- 週末或休市日看到 → D = 之後第一個交易日

界線是 09:30。永豐 09:05 看到當天就是 D；紙上 16:00 看到則 D 是下一個交易日。

### `nn_rebalance_days.json`

位於 `paper_nn/nn_rebalance_days.json`。每個目標月份一筆：

```json
{
  "2026-12": {
    "first_seen_at": "2026-12-02 09:05:00+0800",
    "rebalance_day": "2026-12-02",
    "recorded_by": "sim_trader"
  }
}
```

- 只寫一次，已有的月份不覆寫。
- 會被 `git_daily.bat` 推到公開 repo。內容只有月份和時間，沒有金鑰或帳戶細節。
- 只有 `sim_trader.py --auto open` 和 `nn_paper.py --daily` 會寫入。`--snapshot`、dry-run、`--status` 不寫。
- `SIM_STOP` 存在時模擬端什麼都不做，也不寫這個檔。

### 紙上帳戶

- 看到新目標後，不在當天 16:00 用收盤價換。
- 等到 D 那天 16:00，用 **D 的開盤價** ±0.1% 換股。
- 需要的代號 = 目標代號 ∪ 目前持股代號（含 0050）。**全部**都拿到開盤價才換；有一檔拿不到就整次不換。
- 開盤價拿不到時：不成交、不改持股和現金、`last_target` 不變，`daily_log.md` 記原因和代號。下一個交易日再用**那天**的開盤價再試（不補用更早的開盤價）。
- 60/40 切換只在實際執行換股那天發生，`combo_since` = 執行日。
- 權益（決定預算）用當天開盤價計算；當天 `equity.csv` 仍用 16:00 的收盤價重估。
- 開盤價來源：先永豐行情的 `open`（時間戳日期必須等於當天），再 yfinance 當天日 K 的 `Open`（`auto_adjust=False`，先 `.TW` 再 `.TWO`，只在記憶體，不寫快取）。不使用 `data.get_price()`。

### 永豐模擬

- 不再看「當月第幾個交易日」。
- 在 D（或 D 之後第一次開盤排程）送 `nn_open`（A1 一起算）。
- 下一個交易日補單一次（`nn_retry`）。同一個 M 最多一次換股、一次補單。
- NN 和 A1 狀態分開記：`nn_open` / `nn_retry` 記 NN，`a1_last_day` 記 A1。A1 單獨送單只寫 `a1_last_day` 和 `last_trade_day`，不寫 NN 鍵。
- 權重判斷不等紙上 16:00：用 `combo_active_for(M)` 看紙上 `account.json`。沒有 `combo_since` 且 M ≠ `last_target` 時用 60/40。

### 舊狀態鍵怎麼解讀（AC-9）

部署前已存在的 `sim_state.json` 舊鍵：
- `st[M]` 有 `"open"`，而且 `sim_orders_<M>.csv` 裡有至少一筆代號不是 0050 的委託 → 視為 M 已換股（等於有 `nn_open`）。
- 有 `"retry"` → 視為已補單。
- 只有 `"open"`、但委託檔沒有非 0050 的委託（只有 A1 單）→ 視為 M **還沒**換股。

`baseline` 不修改。

### 回滾步驟（v3 相關）

1. **先放 `SIM_STOP`**  
   在 `paper_nn/` 建立空檔 `SIM_STOP`，模擬端立刻停止。

2. **程式碼**  
   由砍豆決定（例如 `git revert`，不 force push）。

3. **新鍵與紀錄檔**  
   `nn_rebalance_days.json` 和 `sim_state.json` 的新鍵（`nn_open`、`nn_retry`）要不要清，由砍豆決定。程式不會自動處理。
