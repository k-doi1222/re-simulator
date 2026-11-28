"""出した買付の一覧（re_offers_v）。

福田さんのウォッチリスト（30件）と、何件か同時に通ったときの判断のために、
出している買付を1か所で見る画面（2026-11-28 土井さん依頼）。
記録と状況の更新は AI が行うので、この画面は読むだけ。行を選ぶと物件詳細へ移る。
"""
import pandas as pd
import streamlit as st

from db import query
from nav import clear_selection, goto_property
from theme import compact_css, money

compact_css()
st.markdown("### 出した買付")

# 返事を待っているもの（期限切れのまま更新していないものも含む）。既定はこれだけ出す
OPEN = ("回答待ち", "交渉中", "期限切れ（未更新）")

df = query('select * from re_offers_v order by "提出日" desc')
if df.empty:
    st.info("まだ買付の記録がありません。買付を送ったら AI に伝えると、ここに出ます。")
    st.stop()

show_all = st.toggle("決着したものも出す", value=False,
                     help="はじめは回答待ち・交渉中・期限切れ（未更新）だけを出します")
view = df if show_all else df[df["状況"].isin(OPEN)]

n_open = int(df["状況"].isin(OPEN).sum())
n_expired = int((df["状況"] == "期限切れ（未更新）").sum())
st.caption(f"全 {len(df)} 件・返事待ち {n_open} 件"
           + (f"（うち期限切れのまま {n_expired} 件。結果を AI に伝えて更新してください）"
              if n_expired else "")
           + "　—　行を選ぶと物件詳細へ移ります")

if view.empty:
    st.write("返事待ちの買付はありません。")
    st.stop()

view = view.copy()
for c in ("提出日", "有効期限", "状況の日"):
    view[c] = pd.to_datetime(view[c], errors="coerce").dt.strftime("%Y-%m-%d").fillna("")
for c in ("銀行", "送り先", "担当者", "返事", "メモ"):
    view[c] = view[c].fillna("").astype(str)

COLS = ["状況", "提出日", "物件名", "買付額", "販売価格", "指値率", "支払方法", "必要融資額",
        "銀行", "送り先", "担当者", "有効期限", "残り日数", "状況の日", "返事", "メモ"]
cols = [c for c in COLS
        if view[c].notna().any() and (view[c].astype(str).str.strip() != "").any()]
table = view[cols + ["property_id"]].reset_index(drop=True)

conf = {
    "買付額": money("買付額"), "販売価格": money("販売価格"),
    "必要融資額": money("必要融資額"),
    "指値率": st.column_config.NumberColumn("指値率", format="%.1f%%"),
    "残り日数": st.column_config.NumberColumn("残り日数", format="%d 日"),
    "返事": st.column_config.TextColumn("返事", width="large"),
    "メモ": st.column_config.TextColumn("メモ", width="large"),
    "property_id": None,
}

# 期限切れのまま・残りわずかの行を塗る。**全セルに背景色を指定する**
# （空文字を返すと黒く描画される。CLAUDE.md の注意）
def paint(r):
    if r.get("状況") == "期限切れ（未更新）":
        bg = "#FDECEA"
    elif pd.notna(r.get("残り日数")) and r.get("残り日数") <= 3:
        bg = "#FFF4E0"
    else:
        bg = "#FFFFFF"
    return [f"background-color: {bg}"] * len(r)


ev = st.dataframe(table.style.apply(paint, axis=1), width="stretch", hide_index=True,
                  column_config={k: v for k, v in conf.items() if k in table.columns},
                  on_select="rerun", selection_mode="single-row", key="offer_table")
rows = ev.selection.rows
if rows:
    pid = table.iloc[rows[0]]["property_id"]
    clear_selection("offer_table")
    goto_property(pid)
