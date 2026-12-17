# 台股整股 vs 盤中零股 價差偵測

驗證整股與盤中零股之間，扣除成本、考慮零股深度與賣不掉風險後，是否還有可獲利的價差。

**只做報價紀錄與離線分析，沒有登入，也沒有任何下單、刪單、改單功能。**

| 階段 | 狀態 |
|---|---|
| collector 收集報價 | 完成，雲端每個交易日自動執行 |
| analyzer 計算價差 | 未開始 |
| 報告（CSV、HTML） | 未開始 |

## 運作方式

GitHub Actions（`.github/workflows/collect.yml`）在每個交易日早上自動啟動，等到 08:58 開始，每 5 秒抓一次證交所基本市況報導網站的公開報價，13:31 結束。電腦不用開著。

- 排程三次：台灣時間 07:47、08:27、10:17。後兩次是備援，前一個還在跑就排隊，收盤後輪到它會直接結束。
- 五檔、成交或試算欄位有變動才寫入。每次抓取的成敗另外記在 `polls`。
- 每 30 分鐘先存檔一次，收盤後存最終版，放在 [Release「data」](https://github.com/labbstw/tw-oddlot-spread/releases/tag/data)，每天一個檔案。
- 到 09:20 抓得到報價但都不是當天的，就判定休市。連不上網站不算休市，會繼續重試。
- 公開儲存庫超過 60 天沒有更新時，GitHub 會停用排程，要到 Actions 頁面重新啟用。

## 看資料

雙擊 `update_data.bat`，會下載新資料並顯示大小、總筆數、各檔筆數、最近時間、失敗次數與最大間隔。也可以用指令：

```bash
../.venv/Scripts/python dbtool.py pull
```

```bash
../.venv/Scripts/python dbtool.py status
```

## 修改股票清單

改 `config.yaml` 的 `symbols`，推送到 GitHub 後，下一個交易日生效。超過 `max_symbols` 時啟動會警告，多出來的不收集。

## 驗證

```bash
../.venv/Scripts/python test_collector.py
```

用假伺服器測試：沒變動不重複寫入、斷線恢復、休市、網站全斷、寫入失敗、超過檔數上限。雲端每天開始收集前也會先跑一次。

雲端短測：在 GitHub 的 Actions → collect → Run workflow，`test_minutes` 填 2。測試檔也會存進 Release，收盤後測的要刪掉，以免混進正式資料。

在自己電腦上收集：`python collector.py`，非交易時段會休眠。

## 資料表

- `snapshots`：`ts_ms`（收到報價的時間）、`code`、`kind`（`whole` 整股、`odd` 零股）、`exch_date`／`exch_time`（證交所資料時間）、`bid1_px`～`bid5_qty`、`ask1_px`～`ask5_qty`、`last_px`、`last_qty`、`cum_qty`、`trial_flag`、`trial_px`、`trial_qty`。
- `polls`：每次抓取的時間、成敗、延遲、檔數、錯誤。
- `meta`：啟動時間、股票清單、單位。

注意：

- **量的單位不同：整股是張，零股是股。**
- `trial_*` 是推定的試算欄位。網站沒有公開欄位說明，分析前要用盤中資料確認。
- 整股和零股是先後兩次請求，相差通常不到 1 秒。
