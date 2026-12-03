"""公立醫療院所藥品使用查詢
資料：data/usage.parquet（由 scripts/sync.py 從 Google Drive PDF 增量解析產生）
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

DATA = Path(__file__).parent / "data"

st.set_page_config(page_title="公立醫院藥品使用查詢", page_icon="💊", layout="wide")


@st.cache_data(show_spinner="載入資料庫…")
def load(mtime: float):
    """合併兩種報表：使用醫院（英文品名版）+ 實際耗用量（藥理治療分類版），以 月份+健保碼 對齊。"""
    h = pd.read_parquet(DATA / "usage.parquet")
    qp = DATA / "quantity.parquet"
    q = pd.read_parquet(qp) if qp.exists() else pd.DataFrame(
        columns=["month", "atc", "nhi_code", "name", "company", "qty_used", "unit", "spec", "ingredients"])
    u = h.merge(q, on=["month", "nhi_code"], how="outer", suffixes=("", "_q"))
    for c, cq in [("name", "name_q"), ("atc", "atc_q"), ("company", "company_q"), ("form", "unit"),
                  ("strength", "spec")]:
        u[c] = u[c].where(u[c].notna() & (u[c] != ""), u[cq])
    ingr = (q[q.ingredients.fillna("") != ""].sort_values("month").groupby("nhi_code").ingredients.last())
    u["ingredients"] = u.nhi_code.map(ingr).fillna("")
    u["n_hosp"] = u.n_hosp.fillna(0).astype(int)
    u = u.fillna({c: "" for c in ["name", "atc", "company", "form", "strength", "qty", "hospitals",
                                  "license", "country"]})
    u = u[["month", "atc", "nhi_code", "name", "ingredients", "company", "country", "license", "form", "qty",
           "strength", "qty_used", "n_hosp", "hospitals"]]
    hosp = pd.read_csv(DATA / "hospitals.csv", dtype=str)
    return u, dict(zip(hosp.code, hosp.name))


def ym_label(m: str) -> str:
    y, mm = m.split("-")
    return f"{int(y) - 1911}/{mm}"


usage, HOSP = load(max((DATA / f).stat().st_mtime for f in ["usage.parquet", "quantity.parquet"] if (DATA / f).exists()))
manifest = json.loads((DATA / "manifest.json").read_text("utf-8")) if (DATA / "manifest.json").exists() else {}
all_months = sorted(usage.month.unique())

# ---------------- 側欄 ----------------
with st.sidebar:
    st.header("💊 藥品使用查詢")
    st.caption("資料來源：公立醫療院所藥品使用情形／使用量一覽表")
    st.metric("資料月份", f"{ym_label(all_months[0])} – {ym_label(all_months[-1])}", f"{len(all_months)} 個月")
    if manifest.get("updated_at"):
        st.caption(f"資料庫更新：{manifest['updated_at'][:16].replace('T', ' ')} (UTC)")
    field = st.radio("搜尋欄位", ["全部", "商品名", "成分", "健保碼", "藥理分類(ATC)", "製造廠"], horizontal=False)
    m_range = st.select_slider("月份範圍", options=all_months, value=(all_months[0], all_months[-1]),
                               format_func=ym_label)

months = [m for m in all_months if m_range[0] <= m <= m_range[1]]
cols = {"全部": ["name", "ingredients", "nhi_code", "atc", "company"], "商品名": ["name"],
        "成分": ["ingredients"], "健保碼": ["nhi_code"],
        "藥理分類(ATC)": ["atc"], "製造廠": ["company"]}[field]

q = st.text_input("輸入藥品關鍵字", placeholder="例如 Mezavant、mesalazine、BC25351100、A07E", value="")
if not q.strip():
    st.info("輸入藥品名稱開始查詢。可用空白分隔多個關鍵字（需全部符合）。")
    st.stop()

mask = pd.Series(True, index=usage.index)
for kw in q.split():
    m = pd.Series(False, index=usage.index)
    for c in cols:
        m |= usage[c].str.contains(kw, case=False, regex=False, na=False)
    mask &= m
hit = usage[mask & usage.month.isin(months)]
if hit.empty:
    st.warning("找不到符合的藥品。")
    st.stop()

# ---------------- 劑量（以健保碼區分） ----------------
latest = hit.sort_values("month").groupby("nhi_code").tail(1)
latest = latest.assign(
    spec=lambda d: d.strength.where(d.strength != "", d.qty).replace("", "—"),
    label=lambda d: d.name.str.slice(0, 45) + " ｜ " + d.strength.where(d.strength != "", d.qty).replace("", "—")
    + " ｜ " + d.form + " ｜ " + d.nhi_code,
).sort_values(["name", "strength"])

st.subheader(f"找到 {latest.nhi_code.nunique()} 個品項（依健保碼／劑量區分）")
st.dataframe(
    latest[["name", "spec", "form", "ingredients", "company", "atc", "nhi_code", "license"]].rename(columns={
        "name": "商品名", "spec": "劑量", "form": "劑型", "ingredients": "成分", "company": "製造廠",
        "atc": "藥理分類", "nhi_code": "健保碼", "license": "許可證"}),
    hide_index=True, width="stretch")

options = latest.label.tolist()
default = options if len(options) <= 6 else options[:6]
picked = st.multiselect("選擇要比較的劑量／品項", options, default=default)
if not picked:
    st.stop()
code_of = dict(zip(latest.label, latest.nhi_code))
codes = [code_of[p] for p in picked]
short = {code_of[p]: p.split(" ｜ ")[0][:25] + " " + p.split(" ｜ ")[1] + f" ({code_of[p]})" for p in picked}
sel = hit[hit.nhi_code.isin(codes)].copy()
sel["品項"] = sel.nhi_code.map(short)

tab1, tab2, tab3 = st.tabs(["📈 各月用量", "🏥 單月使用醫院", "🗓️ 醫院 × 月份"])

# ---------------- 1. 趨勢 ----------------
with tab1:
    metric = st.radio("指標", ["實際耗用量", "使用醫院數"], horizontal=True)
    vcol = "qty_used" if metric == "實際耗用量" else "n_hosp"
    grid = (pd.MultiIndex.from_product([codes, months], names=["nhi_code", "month"]).to_frame(index=False)
            .merge(sel[["nhi_code", "month", "qty_used", "n_hosp"]], how="left"))
    grid["n_hosp"] = grid.n_hosp.fillna(0)
    grid["品項"] = grid.nhi_code.map(short)
    grid["月份"] = grid.month.map(ym_label)
    chart = alt.Chart(grid).mark_line(point=True).encode(
        x=alt.X("月份:N", sort=[ym_label(m) for m in months], title=None),
        y=alt.Y(f"{vcol}:Q", title=metric),
        color=alt.Color("品項:N", legend=alt.Legend(orient="bottom", columns=1, labelLimit=500)),
        tooltip=["品項", "月份", alt.Tooltip("qty_used:Q", title="耗用量", format=","),
                 alt.Tooltip("n_hosp:Q", title="醫院數")],
    ).properties(height=380)
    st.altair_chart(chart, width="stretch")

    def pivot(col):
        p = grid.pivot_table(index="品項", columns="month", values=col, aggfunc="sum", dropna=False)
        p = p.reindex(columns=months)
        if len(p) > 1 and col == "qty_used":
            p.loc["合計（不同劑量單位相加僅供參考）"] = p.sum(min_count=1)
        p.columns = [ym_label(c) for c in p.columns]
        return p

    pv_q, pv_h = pivot("qty_used"), pivot("n_hosp")
    st.markdown("**實際耗用量**（單位見劑型，例如錠、支）")
    st.dataframe(pv_q.style.format("{:,.0f}", na_rep="—"), width="stretch")
    st.markdown("**使用醫院數**")
    st.dataframe(pv_h.astype(int), width="stretch")
    st.caption("耗用量取自「依藥理治療分類排序」版，使用醫院取自「依英文品名排序」版，以健保碼對齊；— 代表該月報表未列。")
    pv = pv_q

# ---------------- 2. 單月醫院清單 ----------------
with tab2:
    avail = sorted(sel.month.unique())
    mm = st.selectbox("月份", avail[::-1], format_func=ym_label)
    cols = st.columns(min(len(codes), 3))
    for i, c in enumerate(codes):
        row = sel[(sel.nhi_code == c) & (sel.month == mm)]
        with cols[i % len(cols)]:
            st.markdown(f"**{short[c]}**")
            if row.empty or not row.iloc[0].hospitals:
                st.caption("本月報表未列使用醫院" + ("" if row.empty or pd.isna(row.iloc[0].qty_used)
                                              else f"｜耗用量 {row.iloc[0].qty_used:,.0f}"))
                continue
            hs = row.iloc[0].hospitals.split()
            qv = row.iloc[0].qty_used
            st.caption(f"{len(hs)} 家醫院" + ("" if pd.isna(qv) else f"｜耗用量 {qv:,.0f}"))
            st.dataframe(pd.DataFrame({"代碼": hs, "醫院名稱": [HOSP.get(h, "（代碼表無此碼）") for h in hs]}),
                         hide_index=True, width="stretch")

# ---------------- 3. 醫院 × 月份 ----------------
with tab3:
    c3 = st.selectbox("品項", codes, format_func=lambda c: short[c])
    s = sel[sel.nhi_code == c3]
    long = s.assign(code=s.hospitals.str.split()).explode("code")[["month", "code"]].dropna().reset_index(drop=True)
    if long.empty:
        st.caption("無資料")
    else:
        mat = pd.crosstab(long.code, long.month).reindex(columns=months, fill_value=0)
        mat.insert(0, "醫院名稱", [HOSP.get(h, "") for h in mat.index])
        mat["使用月數"] = mat[months].sum(axis=1)
        mat = mat.sort_values("使用月數", ascending=False)
        show = mat.copy()
        for m in months:
            show[m] = show[m].map(lambda v: "●" if v else "")
        show.columns = [ym_label(c) if c in months else c for c in show.columns]
        st.dataframe(show, width="stretch", height=min(700, 38 + 35 * len(show)))

        present = [m for m in months if m in set(s.month)]
        if len(present) >= 2:
            a, b = present[-2], present[-1]
            prev, cur = set(mat.index[mat[a] == 1]), set(mat.index[mat[b] == 1])
            x1, x2 = st.columns(2)
            x1.markdown(f"**{ym_label(b)} 新增醫院**（相較 {ym_label(a)}）")
            x1.write("、".join(f"{h} {HOSP.get(h, '')}" for h in sorted(cur - prev)) or "無")
            x2.markdown(f"**{ym_label(b)} 未再出現**（相較 {ym_label(a)}）")
            x2.write("、".join(f"{h} {HOSP.get(h, '')}" for h in sorted(prev - cur)) or "無")

# ---------------- 匯出 ----------------
buf = io.BytesIO()
with pd.ExcelWriter(buf, engine="openpyxl") as xw:
    out = sel.assign(月份=sel.month.map(ym_label),
                     醫院名稱=sel.hospitals.map(lambda s: "、".join(HOSP.get(h, h) for h in s.split())))
    out[["月份", "name", "ingredients", "strength", "form", "company", "nhi_code", "qty_used", "n_hosp",
         "hospitals", "醫院名稱"]].rename(
        columns={"name": "商品名", "ingredients": "成分", "strength": "劑量", "form": "劑型", "company": "製造廠",
                 "nhi_code": "健保碼", "qty_used": "耗用量", "n_hosp": "醫院數", "hospitals": "醫院代碼"}
    ).to_excel(xw, sheet_name="明細", index=False)
    pv_q.to_excel(xw, sheet_name="各月耗用量")
    pv_h.to_excel(xw, sheet_name="各月醫院數")
st.download_button("⬇️ 下載 Excel", buf.getvalue(), file_name=f"藥品使用_{q.strip()}.xlsx",
                   mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
