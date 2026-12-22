# 台股整股 vs 盤中零股 價差偵測

驗證整股與盤中零股之間，扣除成本、考慮零股深度與賣不掉風險後，是否還有可獲利的價差。

**只做報價紀錄與離線分析，沒有任何下單、刪單、改單功能。**

| 階段 | 狀態 |
|---|---|
| collector 收集報價 | 已改用富果行情 API，等設定金鑰後實測 |
| analyzer 計算價差 | 未開始 |
| 報告（CSV、HTML） | 未開始 |

## 第一次設定

在 GitHub 的 Settings → Secrets and variables → Actions 新增兩個 Secrets，不要寫進任何檔案或對話：

- `FUGLE_API_KEY`：富果行情 API 金鑰。
- `DATA_PASSWORD`：自己設的密碼，用來加密資料檔。富果條款禁止把行情轉給第三人，而這是公開儲存庫。**忘記就無法解開資料。**

本機把 `.env.example` 複製成 `.env`，填同一組 `DATA_PASSWORD`，用來下載後解密。`.env` 已排除在 git 之外。

缺少任一個 Secret 時，雲端執行會直接結束並顯示警告。

## 運作方式

GitHub Actions（`.github/workflows/collect.yml`）每個交易日 08:58 到 13:31 收集。電腦不用開著。

- **頻率**：免費方案每分鐘 60 次，程式用 54 次。每檔的整股和零股連續查，10 檔約 22 秒一輪；減少檔數就會變快。一輪之內出現又消失的價差會漏掉。
- **接力排程**：GitHub 排程常延遲好幾小時，所以週日到週四晚上 19:13 起每 2 小時排一次。先跑起來的執行會等待，最多等 330 分鐘就觸發下一個執行；07:45 交棒的那個負責收到收盤。另有 07:43、10:17 兩次備援。
- 查詢失敗會重試一次。遇到「超過次數」（429）暫停 15 秒；金鑰無效（401）直接停止。
- 五檔、成交或試算欄位有變動才寫入 `snapshots`，每次查詢的成敗都記在 `polls`。
- 每 30 分鐘先存檔一次，收盤後存最終版，加密後放在 [Release「data」](https://github.com/labbstw/tw-oddlot-spread/releases/tag/data)。
- 到 09:20 伺服器有回應、但沒有當天報價，就判定休市。連不上不算休市。
- 公開儲存庫超過 60 天沒有更新時，GitHub 會停用排程，要到 Actions 頁面重新啟用。

## 看資料

雙擊 `update_data.bat`，會下載新資料、解密，並顯示各檔筆數、失敗次數、一輪間隔、整股零股查詢時間差。也可以用指令：

```bash
../.venv/Scripts/python dbtool.py pull
```

```bash
../.venv/Scripts/python dbtool.py status
```

需要 `cryptography` 套件，已列在 `requirements.txt`。

## 修改股票清單

改 `config.yaml` 的 `symbols`，推送到 GitHub 後，下一個交易日生效。超過 `max_symbols` 時啟動會警告，多出來的不收集。

## 驗證

```bash
../.venv/Scripts/python test_collector.py
```

用假伺服器測試：呼叫頻率、超過次數、金鑰無效、零股沒有權限、斷線恢復、休市、寫入失敗、加密與還原等。雲端每天收集前也會先跑一次。

雲端短測：Actions → collect → Run workflow，`test_minutes` 填 2，資料存成 `test_` 開頭的檔案，看完要從 Release 刪掉。測接力則在 `relay_test` 填 yes。

## 資料表

- `snapshots`：`ts_ms`（收到報價的時間）、`round`（第幾輪）、`code`、`kind`（`whole` 整股、`odd` 零股）、`exch_date`、`exch_us`（富果的 `lastUpdated`）、`bid1_px`～`bid5_qty`、`ask1_px`～`ask5_qty`、`last_px`、`last_qty`、`cum_qty`、`trial_flag`、`trial_px`、`trial_qty`、`halted`。
- `polls`：每次查詢的時間、輪次、代號、成敗、HTTP 狀態碼、延遲、`exch_us`、錯誤。
- `meta`：來源、啟動時間、股票清單、單位。

注意：

- **量的單位不同：整股是張，零股是股。** 富果的 REST 查詢文件沒寫單位，這是依 WebSocket 五檔文件，要用實際資料再核對。
- `exch_us` 依文件範例推定是微秒，文件沒寫。
- 最佳一檔價格 0 代表市價委託，不可當成成交價。
- 用 `round` 加 `code` 把整股和零股配成一對；`snapshots` 沒有新列，但 `polls` 該輪成功，代表報價和上一筆相同。
- `oddlot_20261218_*.db`、`oddlot_20261221_*.db` 是先前從證交所網站收的。網站會重複給同一份舊資料（12/21 整股中位數舊了 65 秒），不納入分析。
