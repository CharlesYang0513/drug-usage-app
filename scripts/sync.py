"""增量同步：從 Google Drive 資料夾（或本機資料夾）抓 PDF，只解析「新的或有變動的」月份，
結果累積存到 data/usage.parquet，之後網站查詢直接讀這個檔，不必重跑 PDF。

用法：
  # GitHub Actions / 本機，讀 Google Drive 公開資料夾（需 API key）
  GDRIVE_API_KEY=xxx python scripts/sync.py --drive-folder 1Nm7mMNX3Grd3d7-f6SdKmPE4ChYfEOPF
  # 讀本機資料夾（例如 Google Drive 電腦版同步資料夾）
  python scripts/sync.py --local "G:/我的雲端硬碟/藥品使用情形"
  # 全部重建
  python scripts/sync.py --local ./pdfs --rebuild
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from parser import month_from_name, parse_hospital_codes, parse_pdf, parse_qty_pdf  # noqa: E402

DATA = ROOT / "data"
USAGE = DATA / "usage.parquet"        # 使用醫院（依英文品名排序版）
QTY = DATA / "quantity.parquet"       # 實際耗用量（依藥理治療分類排序版）
HOSP = DATA / "hospitals.csv"
MANIFEST = DATA / "manifest.json"
API = "https://www.googleapis.com/drive/v3/files"


# ---------- 來源 ----------
def list_drive(folder_id: str, key: str) -> list[dict]:
    files, token = [], None
    while True:
        r = requests.get(API, params={
            "q": f"'{folder_id}' in parents and trashed = false",
            "key": key, "pageSize": 1000, "pageToken": token,
            "fields": "nextPageToken, files(id, name, modifiedTime, md5Checksum, mimeType)",
        }, timeout=60)
        r.raise_for_status()
        j = r.json()
        files += j.get("files", [])
        token = j.get("nextPageToken")
        if not token:
            return [{"id": f["id"], "name": f["name"], "version": f.get("md5Checksum") or f["modifiedTime"],
                     "fetch": ("drive", f["id"], key)} for f in files]


def list_local(folder: str) -> list[dict]:
    out = []
    for p in sorted(Path(folder).iterdir()):
        if p.is_file():
            out.append({"id": str(p), "name": p.name,
                        "version": hashlib.md5(p.read_bytes()).hexdigest(), "fetch": ("local", str(p), None)})
    return out


def fetch(item: dict, tmpdir: Path) -> Path:
    kind, ref, key = item["fetch"]
    if kind == "local":
        return Path(ref)
    dst = tmpdir / f"{ref}{Path(item['name']).suffix}"
    if dst.exists():
        return dst
    last = None
    for attempt in range(5):  # Drive 偶爾回 403/429/5xx，重試幾次
        try:
            with requests.get(f"{API}/{ref}", params={"alt": "media", "key": key}, stream=True, timeout=300) as r:
                r.raise_for_status()
                with open(dst, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
            return dst
        except Exception as e:  # noqa: BLE001
            last = e
            dst.unlink(missing_ok=True)
            wait = 10 * (attempt + 1)
            print(f"  下載失敗（第 {attempt + 1} 次）{item['name']}：{e}；{wait} 秒後重試", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"下載失敗：{item['name']}：{last}")


# ---------- 挑檔 ----------
KINDS = {
    # kind: (檔名關鍵字, 輸出檔, manifest key, 解析函式名)
    "hosp": ("英文品名", "usage", "months"),
    "qty": ("藥理治療分類", "quantity", "months_qty"),
}


def pick_monthly(files: list[dict], kind: str) -> dict[str, dict]:
    """每個月每種報表取一份（同名重複上傳時取最後一份）。"""
    kw = KINDS[kind][0]
    by_month: dict[str, dict] = {}
    for f in files:
        n = f["name"]
        if not n.lower().endswith(".pdf") or "使用情形" not in n or kw not in n:
            continue
        m = month_from_name(n)
        if m:
            by_month[m] = f
    return by_month


def parse_one(args):
    month, path, kind = args
    try:
        return _parse_one(month, path, kind), None
    except Exception:  # noqa: BLE001
        return (month, None), traceback.format_exc()


def _parse_one(month, path, kind):
    df = pd.DataFrame(parse_pdf(path) if kind == "hosp" else parse_qty_pdf(path))
    if kind == "qty" and not df.empty:
        df = df.drop_duplicates("nhi_code")  # 同品項可能列在兩個藥理分類下
    df.insert(0, "month", month)
    return month, df


def load_hospital_table(path: Path) -> dict[str, str]:
    suf = path.suffix.lower()
    if suf == ".pdf":
        return parse_hospital_codes(path)
    df = pd.read_excel(path, dtype=str) if suf in (".xlsx", ".xls") else pd.read_csv(path, dtype=str)
    df = df.iloc[:, :2].dropna()
    return {norm_code(c): n.strip() for c, n in zip(df.iloc[:, 0], df.iloc[:, 1])}


def norm_code(c: str) -> str:
    c = str(c).strip().split(".")[0]
    return c.zfill(3) if c.isdigit() else c.upper()


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--drive-folder")
    g.add_argument("--local")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()

    files = list_drive(a.drive_folder, os.environ["GDRIVE_API_KEY"]) if a.drive_folder else list_local(a.local)
    manifest = {} if a.rebuild or not MANIFEST.exists() else json.loads(MANIFEST.read_text("utf-8"))
    tmp = Path(tempfile.mkdtemp())
    changed = False
    failures: list[str] = []

    # 醫院代碼表
    for f in files:
        if "代碼" in f["name"] and Path(f["name"]).suffix.lower() in (".pdf", ".xlsx", ".xls", ".csv"):
            if manifest.get("hospitals", {}).get("version") != f["version"]:
                new = load_hospital_table(fetch(f, tmp))
                old = {}
                if HOSP.exists():
                    h = pd.read_csv(HOSP, dtype=str)
                    old = dict(zip(h.code, h.name))
                old.update(new)
                pd.DataFrame(sorted(old.items()), columns=["code", "name"]).to_csv(HOSP, index=False)
                manifest["hospitals"] = {"name": f["name"], "version": f["version"]}
                print(f"[醫院代碼] {f['name']}：{len(new)} 筆")
                changed = True

    # 月報表：只處理新的或變動的
    DATA.mkdir(exist_ok=True)
    for kind, (_, stem, mkey) in KINDS.items():
        out_path = DATA / f"{stem}.parquet"
        months = manifest.setdefault(mkey, {})
        table = pd.read_parquet(out_path) if out_path.exists() and not a.rebuild else pd.DataFrame()
        todo = {m: f for m, f in pick_monthly(files, kind).items() if months.get(m, {}).get("version") != f["version"]}
        label = "使用醫院" if kind == "hosp" else "耗用量"
        if not todo:
            print(f"[{label}] 沒有新的月份。")
            continue
        print(f"[{label}] 需解析 {len(todo)} 個月份：{', '.join(sorted(todo))}")
        jobs = []
        for m, f in sorted(todo.items()):
            try:
                jobs.append((m, str(fetch(f, tmp)), kind))
            except Exception as e:  # noqa: BLE001
                failures.append(f"{m} {label}：{e}")
                print(f"::warning::{m} {label} 下載失敗，略過：{e}", flush=True)
        with ProcessPoolExecutor(max_workers=a.workers) as ex:
            for (m, df), err in ex.map(parse_one, jobs):
                if err:
                    failures.append(f"{m} {label}：解析失敗")
                    print(f"::warning::{m} {label} 解析失敗，略過\n{err}", flush=True)
                    continue
                print(f"  {m}: {len(df)} 品項", flush=True)
                if not table.empty:
                    table = table[table.month != m]
                table = pd.concat([table, df], ignore_index=True)
                if kind == "hosp":
                    table["n_hosp"] = table.hospitals.str.split().str.len().fillna(0).astype("int16")
                table = table.sort_values(["month", "name", "nhi_code"]).reset_index(drop=True)
                table.to_parquet(out_path, index=False, compression="zstd")  # 每完成一個月就存檔
                months[m] = {"name": todo[m]["name"], "version": todo[m]["version"], "rows": len(df)}
                manifest["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
        changed = True

    if changed:
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    if failures:
        print("::warning::以下月份未完成，下次同步會自動重試：" + "；".join(failures), flush=True)
    print("完成。" if changed else "無變更。")


if __name__ == "__main__":
    main()
