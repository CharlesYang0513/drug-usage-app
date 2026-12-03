"""解析「公立醫療院所藥品使用情形一覽表」PDF。

PDF 每筆藥品的版面：
  主列：藥理分類 | 商品名/成分名 | 製造廠 | 國別 | 許可證字號 | 健保碼 | 劑型 | 包裝量 | 含量
  次列：許可證字號後半（例如 025351號）
  使用醫院 : 010 013 025 ...（可能換行）
以 x 座標判斷欄位，不依賴文字流順序。
"""
from __future__ import annotations

import re
from pathlib import Path

import pdfplumber

HOSP_RE = re.compile(r"^[0-9A-Z]\d{2}$")
STRENGTH_RE = re.compile(r"^\d+\.\d{3}\S*$")   # 1200.000MG、20.000MEQ/L
QTY_RE = re.compile(r"^\d+\.\d{2}\S*$")        # 500.00ML、0.00
NHI_RE = re.compile(r"^[A-Z0-9]{10}$")
MONTH_RE = re.compile(r"(\d{3})\s*年度?\s*(\d{1,2})\s*月")

# 欄位 x 邊界（A3 橫式，寬 1190pt）
X_ATC_MAX = 60
X_NAME_MAX = 588
X_COMPANY_MAX = 748
X_COUNTRY_MAX = 815
X_LICENSE_MAX = 912
X_NHI_MAX = 996
HEADER_BOTTOM = 95
FOOTER_TOP = 815


def month_from_name(name: str) -> str | None:
    """'115年度06月...' -> '2026-06'"""
    m = MONTH_RE.search(name)
    if not m:
        return None
    return f"{int(m.group(1)) + 1911}-{int(m.group(2)):02d}"


def _lines(page):
    words = page.extract_words(use_text_flow=False, keep_blank_chars=False)
    words = [w for w in words if HEADER_BOTTOM < w["top"] < FOOTER_TOP]
    words.sort(key=lambda w: (round(w["top"]), w["x0"]))
    lines, cur, cur_top = [], [], None
    for w in words:
        if cur_top is None or abs(w["top"] - cur_top) <= 2.5:
            cur.append(w)
            cur_top = w["top"] if cur_top is None else cur_top
        else:
            lines.append(sorted(cur, key=lambda x: x["x0"]))
            cur, cur_top = [w], w["top"]
    if cur:
        lines.append(sorted(cur, key=lambda x: x["x0"]))
    return lines


def _join(tokens):
    """英文以空白連接；中文斷字（如『注』『射液』）直接黏合。"""
    out = ""
    for t in tokens:
        if out and (out[-1].isascii() or t[0].isascii()):
            out += " "
        out += t
    return out.strip()


def parse_pdf(path: str | Path) -> list[dict]:
    records: list[dict] = []
    rec = None
    in_hosp = False

    def flush():
        nonlocal rec
        if rec and rec["name"]:
            rec["hospitals"] = " ".join(dict.fromkeys(rec["hospitals"]))
            rec["license"] = rec["license"].replace(" ", "")
            records.append(rec)
        rec = None

    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            for line in _lines(page):
                texts = [w["text"] for w in line]
                if "使用醫院" in texts:
                    in_hosp = True
                    if rec is not None:
                        rec["hospitals"] += [t for t in texts if HOSP_RE.match(t)]
                        rec["license"] += "".join(
                            w["text"] for w in line
                            if X_COUNTRY_MAX < w["x0"] < X_LICENSE_MAX and not HOSP_RE.match(w["text"]) and "號" in w["text"])
                    continue

                non_code = [w for w in line if not HOSP_RE.match(w["text"])]
                # 使用醫院的換行列：全部都是醫院代碼（可夾帶許可證後半）
                if in_hosp and rec is not None and all(
                    HOSP_RE.match(w["text"]) or (X_COUNTRY_MAX < w["x0"] < X_LICENSE_MAX and "號" in w["text"])
                    for w in line
                ):
                    rec["hospitals"] += [w["text"] for w in line if HOSP_RE.match(w["text"])]
                    rec["license"] += "".join(w["text"] for w in non_code)
                    continue

                has_name = any(X_ATC_MAX <= w["x0"] < X_NAME_MAX for w in line)
                has_main = any(X_LICENSE_MAX <= w["x0"] < X_NHI_MAX and NHI_RE.match(w["text"]) for w in line)
                if has_main or (has_name and in_hosp):
                    flush()
                    in_hosp = False
                    rec = {"atc": "", "name": "", "company": "", "country": "", "license": "",
                           "nhi_code": "", "form": "", "qty": "", "strength": "", "hospitals": []}
                    name_t, comp_t, form_t = [], [], []
                    for w in line:
                        x, t = w["x0"], w["text"]
                        if x < X_ATC_MAX:
                            rec["atc"] = t
                        elif x < X_NAME_MAX:
                            name_t.append(t)
                        elif x < X_COMPANY_MAX:
                            comp_t.append(t)
                        elif x < X_COUNTRY_MAX:
                            rec["country"] = t
                        elif x < X_LICENSE_MAX:
                            rec["license"] += t
                        elif x < X_NHI_MAX:
                            rec["nhi_code"] = t
                        elif STRENGTH_RE.match(t):
                            rec["strength"] = t
                        elif QTY_RE.match(t):
                            rec["qty"] = t
                        else:
                            form_t.append(t)
                    rec["name"] = _join(name_t)
                    rec["company"] = _join(comp_t)
                    rec["form"] = "".join(form_t)
                    continue

                # 其他續行：品名換行、許可證後半
                if rec is not None:
                    for w in line:
                        x, t = w["x0"], w["text"]
                        if X_ATC_MAX <= x < X_NAME_MAX and not in_hosp:
                            rec["name"] = _join([rec["name"], t])
                        elif X_COMPANY_MAX <= x < X_LICENSE_MAX and X_COUNTRY_MAX < x:
                            rec["license"] += t
                        elif X_LICENSE_MAX <= x < X_NHI_MAX and NHI_RE.match(t) and not rec["nhi_code"]:
                            rec["nhi_code"] = t
                        elif x >= X_NHI_MAX:
                            if STRENGTH_RE.match(t):
                                rec["strength"] = rec["strength"] or t
                            elif QTY_RE.match(t):
                                rec["qty"] = rec["qty"] or t
                            else:
                                rec["form"] += t
            page.close()  # 釋放記憶體，避免大檔 OOM
        flush()
    return records


def parse_hospital_codes(path: str | Path) -> dict[str, str]:
    """醫療院所代碼表 PDF -> {code: name}"""
    text = ""
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            text += "\n" + (page.extract_text() or "")
    out = {}
    for m in re.finditer(r"(?<![0-9A-Z])([0-9A-Z]\d{2})\s+([^\s\d][^\n]*?)(?=\s+[0-9A-Z]\d{2}\s|\n|$)", text):
        code, name = m.group(1), m.group(2).strip()
        if "醫院名稱" in name or "報表代碼" in name:
            continue
        out.setdefault(code, name)
    return out


if __name__ == "__main__":
    import sys
    import pandas as pd
    recs = parse_pdf(sys.argv[1])
    df = pd.DataFrame(recs)
    print(len(df))
    print(df.head(10).to_string())


# ---------------------------------------------------------------------------
# 「依藥理治療分類排序」版 = 公立醫療院所藥品「使用量」一覽表
# 每筆：藥理分類 | 健保碼 | 品名: ... | 製造廠 | 實際耗用量 /單位(劑型) 含量
#       成分: Each tablet contains:
#       MESALAZINE ...（每行一個成分）
# ---------------------------------------------------------------------------
QX_ATC_MAX = 80
QX_CODE_MAX = 150
QX_NAME_MAX = 610
QX_COMPANY_MAX = 935
QX_QTY_MAX = 996
NUM_RE = re.compile(r"^[\d,]+(\.\d+)?$")
SPEC_RE = re.compile(r"^\d+(\.\d+)?\S*$")
CODE_RE = re.compile(r"^[A-Z0-9]{10}$")


def parse_qty_pdf(path: str | Path) -> list[dict]:
    records: list[dict] = []
    rec = None
    stage = None  # "name" | "ingr"

    def flush():
        nonlocal rec
        if rec:
            rec["ingredients"] = "; ".join(dict.fromkeys(i for i in rec["ingredients"] if i))
            records.append(rec)
        rec = None

    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            for line in _lines(page):
                code_tok = None
                for w in line:
                    if QX_ATC_MAX <= w["x0"] < QX_CODE_MAX:
                        t = w["text"].replace("品名:", "")
                        if CODE_RE.match(t):
                            code_tok = t
                if code_tok:
                    flush()
                    rec = {"atc": "", "nhi_code": code_tok, "name": "", "company": "", "qty_used": None,
                           "unit": "", "spec": "", "ingredients": []}
                    name_t, comp_t, unit_t = [], [], []
                    for w in line:
                        x, t = w["x0"], w["text"]
                        if x < QX_ATC_MAX:
                            rec["atc"] = t
                        elif x < QX_CODE_MAX:
                            continue
                        elif x < QX_NAME_MAX:
                            if t != "品名:":
                                name_t.append(t.replace("品名:", ""))
                        elif x < QX_COMPANY_MAX:
                            comp_t.append(t)
                        elif x < QX_QTY_MAX and NUM_RE.match(t):
                            rec["qty_used"] = float(t.replace(",", ""))
                        elif x >= QX_QTY_MAX:
                            if x > 1030 and SPEC_RE.match(t):
                                rec["spec"] = t
                            else:
                                unit_t.append(t)
                    rec["name"] = _join(name_t)
                    rec["company"] = _join(comp_t)
                    rec["unit"] = "".join(unit_t).lstrip("/")
                    stage = "name"
                    continue
                if rec is None:
                    continue
                texts = [w["text"] for w in line]
                if texts and texts[0].startswith("成分"):
                    stage = "ingr"
                    continue
                body = [w for w in line if w["x0"] < QX_COMPANY_MAX]
                if stage == "name":
                    rec["name"] = _join([rec["name"]] + [w["text"] for w in body if w["x0"] >= QX_CODE_MAX])
                elif stage == "ingr":
                    rec["ingredients"].append(_join([w["text"] for w in body]))
            page.close()
        flush()
    return records
