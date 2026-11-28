"""アプリの入口。ページ遷移をStreamlitに任せる。

閲覧制限はアプリの中ではなく Streamlit Community Cloud の Private 設定で行う
（2026-09-20。それまではパスワードを1つ置いていた）。
"""
import streamlit as st

from db import query

st.set_page_config(page_title="不動産投資シミュレーション",
                   page_icon="🏢", layout="wide")


pg = st.navigation({
    "物件": [
        st.Page("views/list.py", title="物件一覧", icon=":material/list:", default=True),
        st.Page("views/detail.py", title="物件詳細", icon=":material/apartment:"),
        st.Page("views/new.py", title="物件を登録", icon=":material/add:"),
        st.Page("views/offers.py", title="出した買付", icon=":material/request_quote:"),
    ],
    "取引先": [
        st.Page("views/banks.py", title="銀行", icon=":material/account_balance:"),
        st.Page("views/sales_brokers.py", title="売買仲介", icon=":material/handshake:"),
        st.Page("views/rental_agencies.py", title="賃貸仲介", icon=":material/key:"),
    ],
    "振り返り": [
        st.Page("views/analytics.py", title="分析", icon=":material/insights:"),
    ],
})
# DBの読み込みは5分間キャッシュしている。アプリの外（SQLなど）でDBを直したときに、
# ブラウザを読み込み直さず（ログインや選択中の画面を保ったまま）最新にするためのボタン。
with st.sidebar:
    if st.button("最新の情報に更新", icon=":material/refresh:", width="stretch",
                 help="DBの内容を読み直します。今の画面と選択はそのまま残ります"):
        # **ここで st.rerun() を呼ばないこと。** ボタンが押された時点で1回実行され、
        # その回に pg.run() まで進めば最新データで描き直される。
        # rerun するとページが描画されないまま次の回に移り、ページ側のウィジェット
        # （取引先の selectbox など）の選択が捨てられて、別の拠点に戻ってしまう。
        query.clear()

pg.run()
