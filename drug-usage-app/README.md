# 公立醫院藥品使用查詢

輸入藥品名稱或成分 → 依劑量（健保碼）看各月份的**實際耗用量**、有幾家公立醫院使用、是哪幾家、何時新增或停用。

資料來源是「公立醫療院所藥品使用情形一覽表」PDF，放在 Google Drive 資料夾，
GitHub Actions 每天自動抓**新的或有變動的**月份來解析，結果存在 `data/usage.parquet`（使用醫院）與 `data/quantity.parquet`（耗用量）。
網站只讀這個檔，所以查詢幾乎是即時的，不會每次重跑 PDF。

```
Google Drive (PDF)  ──每天 / 手動──▶  GitHub Actions: scripts/sync.py
                                       │ 只解析 manifest 沒記錄過或內容改變的月份
                                       ▼
                         data/usage.parquet + hospitals.csv + manifest.json（commit 回 repo）
                                       │
                                       ▼
                         Streamlit Cloud: app.py（push 後自動重新部署）
```

## 檔案

| 檔案 | 用途 |
|---|---|
| `app.py` | Streamlit 網站 |
| `parser.py` | 用座標切欄位解析兩種 PDF：`parse_pdf`（使用醫院）、`parse_qty_pdf`（耗用量＋成分） |
| `scripts/sync.py` | 增量同步：列出 Drive 檔案 → 比對 `manifest.json` → 只解析新月份 |
| `data/usage.parquet` | 使用醫院：來自「依英文品名排序」版（每月 × 健保碼一列） |
| `data/quantity.parquet` | 實際耗用量、成分：來自「依藥理治療分類排序」版 |
| `data/hospitals.csv` | 醫院代碼對照表（從 Drive 的「醫療院所代碼表」自動更新，PDF / Excel / CSV 皆可） |
| `data/manifest.json` | 已處理過哪些檔案及其版本 |

## 第一次設定（約 10 分鐘）

1. **建 GitHub repo**：把這個資料夾整個上傳（GitHub Desktop → Add local repository → Publish）。
2. **Google Drive API key**（讓 Actions 讀你的公開資料夾）
   1. 到 <https://console.cloud.google.com/> 建立專案
   2. 「API 和服務」→「程式庫」→ 啟用 **Google Drive API**
   3. 「憑證」→「建立憑證」→「API 金鑰」，建議在金鑰限制中只允許 Google Drive API
   4. Drive 資料夾的共用需為「知道連結的任何人可檢視」
3. **把金鑰放進 GitHub**：repo → Settings → Secrets and variables → Actions → New repository secret
   名稱 `GDRIVE_API_KEY`，值貼上金鑰。
   （若換資料夾，可在同頁 Variables 加 `GDRIVE_FOLDER_ID`。）
4. **部署網站**：<https://share.streamlit.io> → New app → 選這個 repo，主檔 `app.py`。
5. 到 repo 的 **Actions → 同步 Google Drive 藥品資料 → Run workflow** 測一次。

## 日常更新

把新月份的 PDF 丟進 Drive 資料夾即可。每天 09:17 自動同步，急的話到 Actions 手動 Run workflow。
每個月請上傳兩份：
* `XXX年度XX月藥品使用情形一覽表(依英文品名排序).pdf` → 使用醫院
* `XXX年度XX月藥品使用情形一覽表(依藥理治療分類排序).pdf` → 實際耗用量、成分

兩份各自追蹤，缺一份也能跑（網站該月只會少那一項）。重新上傳某月檔案（內容改變）時，該月會被重新解析並覆蓋。

## 本機執行

```bash
pip install -r requirements.txt
python scripts/sync.py --local "你的PDF資料夾"     # 增量；加 --rebuild 全部重建
streamlit run app.py
```

## 注意

* 耗用量是所有公立醫院合計，報表沒有拆到各醫院。
* 兩份報表收錄品項不完全相同（耗用量表較多），以健保碼合併；某品項只出現在一邊時，另一邊的欄位顯示為空。
* 檔名需含「XXX年度XX月」與「使用情形」才會被辨識為月報表。
