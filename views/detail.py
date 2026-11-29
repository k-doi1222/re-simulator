"""物件詳細 — UC-2 指値の逆算、UC-3 版の比較、物件情報の編集

1画面で眺めて編集できるよう縦に詰めて並べる。並びは
  シミュレーション → メモ・コメント → 業者とのやりとり → 物件情報（元Excelの列順）
版の比較だけは物件が複数版を持つときにタブで分ける。

「実質CF ÷ 指値後価格」は指値後価格に対して単調に動く（価格を下げるほど良くなる）。
PMT・税金などの計算式そのものはすべてSQL側の re_calc_property_analysis に置いたまま、
2点だけ実際に評価してもらい、そこから「判定値150/200に乗る価格」を代数で解く。
"""
import datetime
import html
import json
import re
import uuid
from urllib.parse import quote
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from db import execute, query, refresh_calc_cache
from nav import goto_office_edit
from office_card import METHODS, edit_popover, full_text, memo_block
from theme import CALC_BG, compact_css, money, ratio

# 一覧に出す計算値は re_property_calc_cache から読む。
# 表示の前に、古くなったものだけ計算し直す（ふだんは0件で一瞬）。
refresh_calc_cache()
compact_css()

RAW_COLS = """
    p.id, p.excel_row, p.name, p.name_raw, p.address, p.structure, p.reply_date,
    p.zoning, p.status, p.source_office_id, p.source_person_id,
    p.memo, p.input_memo, p.import_note, p.broker_comment, p.bank_inquiry_result,
    p.contact_method, p.inquiry_channel,
    p.purchase_price, p.negotiated_price, p.land_area, p.road_price_actual,
    p.zone_coef, p.shape_coef,
    p.floor_area, p.built_date, p.full_income, p.current_income, p.extra_cost,
    p.property_tax,
    p.occupied_units, p.total_units, p.parking_spaces, p.external_parking,
    p.has_elevator, p.has_septic_tank, p.free_internet, p.hazard,
    p.waiting_bank_since, p.waiting_broker_since,
    p.no_road_price, p.location_note, p.floor_plan, p.management_company, p.rental_agents, p.seller_info, p.lender, p.loan_terms,
    p.legal_useful_life, p.bank_offered_rate, p.scenario_label,
    coalesce(p.legal_useful_life, re_useful_life_by_structure(p.structure)) as useful_life,
    -- 金利は銀行提示金利を優先し、空なら標準（re_standard_interest_rate）。一覧のキャッシュと同じ決め方
    coalesce(p.bank_offered_rate::float8, re_standard_interest_rate()) as interest_rate,
    -- 目標判定に乗せる価格は100万円刻み。丸めた分だけ目標を上回るので、
    -- 減額幅ではなく「その価格でのCF基準」を見せる。
    t150.price as t150_price, t150.discount_rate as t150_rate,
    t150.cf_mark || t150.cf_value::text as t150_cf,
    t200.price as t200_price, t200.discount_rate as t200_rate,
    t200.cf_mark || t200.cf_value::text as t200_cf
"""

# 実質CFは指値後価格に対して完全に線形なので、係数を1回求めれば150も200も出る。
# 目標ごとに re_target_price_detail を呼ぶと、そのたびに2点サンプルを計算し直して
# 1画面で12回も計算していた（実測1.8秒 → 72ms）。
TARGET_JOIN = """
    cross join lateral re_target_price_coef(p.id) k
    cross join lateral re_target_from_coef(k.am, k.kk, k.cc, 150) t150
    cross join lateral re_target_from_coef(k.am, k.kk, k.cc, 200) t200
"""

# 計算関数に渡す入力値。どちらのSQLでも同じ列名で使う。
INPUT_COLS = ["purchase_price", "land_area", "road_price_actual", "zone_coef", "shape_coef",
             "floor_area", "built_date", "full_income", "current_income", "extra_cost",
             "property_tax", "useful_life", "interest_rate"]

LIVE_SQL = """
    select * from re_calc_property_analysis(
      :purchase_price, :ar, :land_area, :road_price_actual, :zone_coef, :shape_coef,
      :floor_area, :built_date, :full_income, :current_income, :extra_cost, :property_tax,
      :useful_life, :interest_rate, 0.09, 0.2, 0.04, 19, current_date, 1, null
    )
"""

# 目標判定に乗せる価格の逆算は、一覧と詳細で同じ結果になるよう
# DB側の re_target_price(物件ID, 目標値) に寄せた（RAW_COLS で取得している）。

# 金利を試しているときの目標判定。列名は RAW_COLS と同じ。
LIVE_TARGET_SQL = """
    select t150.price as t150_price, t150.discount_rate as t150_rate,
           t150.cf_mark || t150.cf_value::text as t150_cf,
           t200.price as t200_price, t200.discount_rate as t200_rate,
           t200.cf_mark || t200.cf_value::text as t200_cf
    from re_target_price_coef(cast(:id as uuid), cast(:rate as float8)) k
    cross join lateral re_target_from_coef(k.am, k.kk, k.cc, 150) t150
    cross join lateral re_target_from_coef(k.am, k.kk, k.cc, 200) t200
"""

UPDATE_SQL = """
    update re_properties set
      reply_date = :reply_date, address = :address, name = :name,
      contact_method = :contact_method, inquiry_channel = :inquiry_channel,
      has_elevator = :has_elevator, has_septic_tank = :has_septic_tank,
      free_internet = :free_internet,
      occupied_units = :occupied_units, total_units = :total_units,
      parking_spaces = :parking_spaces, external_parking = :external_parking,
      structure = :structure, built_date = :built_date,
      purchase_price = :purchase_price, negotiated_price = :negotiated_price,
      road_price_actual = :road_price_actual, no_road_price = :no_road_price, property_tax = :property_tax,
      land_area = :land_area, zoning = :zoning,
      zone_coef = :zone_coef, shape_coef = :shape_coef, floor_area = :floor_area,
      full_income = :full_income, current_income = :current_income, extra_cost = :extra_cost,
      bank_offered_rate = :bank_offered_rate, legal_useful_life = :legal_useful_life,
      scenario_label = :scenario_label, input_memo = :input_memo,
      floor_plan = :floor_plan,
      updated_at = now()
    where id = :id
"""

ARINASHI = ["", "あり", "なし"]


# 全国地価マップの相続税路線価の地図番号。新しい年分が公開されたら番号が変わる（322=令和4年分 … 325=令和7年分）
CHIKAMAP_ROSENKA_MID = 325
# 重ねるハザードマップで、洪水・土砂災害・高潮・津波を表示した状態の URL の指定（画面で選んで写した値）
HAZARD_LAYERS = (
    "ls=seamless%7Cflood_l2_kaokutoukai_kagan%2C0.8%7Cflood_l2_kaokutoukai_hanran%2C0.8"
    "%7Cflood_l2_keizoku%2C0.8%7Cflood_list%2C0.8%7Cflood_l1%2C0.8%7Ctameike_raster%2C0.8"
    "%7Cnaisui_raster%2C0.8%7Cflood_list_l2%2C0.75%7Cdosha_kiken_nadare%2C0.8"
    "%7Cdosha_keikai_jisuberi%2C0.8%7Cdosha_keikai_dosekiryu%2C0.8%7Cdosha_keikai_kyukeisha%2C0.8"
    "%7Ctakashio_sinsuisin_raster%2C0.8%7Cekijouka_zenkoku%2C0.8%7Ctsunamishinsui_raster%2C0.8"
    "%7Cdisaster1%7Cdisaster2%7Cdisaster3%7Cdisaster5&disp=00000011101111010000"
)


def waiting_input(col, prop, column, label, since):
    """相手の回答待ちかどうかの欄。入れると今日の日付が入り、日付は直せる。外すと空に戻る。

    key に DB の値を含めるのは marked と同じ理由（別の経路で DB が変わっても古い値を残さない）。
    """
    key = f"{column}_{prop['id']}_{since}"
    if not col.checkbox(label, value=since is not None, key=f"on_{key}"):
        return None
    # クラウドのサーバーは UTC なので、日本時間の今日を明示する
    today = datetime.datetime.now(ZoneInfo("Asia/Tokyo")).date()
    return col.date_input(label, value=since or today, key=f"day_{key}",
                          label_visibility="collapsed")


def first_lot(address: str) -> str:
    """複数の地番が並ぶ所在地の、先頭の地番までを返す。"""
    return re.split(r"[、,・]", address)[0].strip()


@st.cache_data(ttl=86400, show_spinner=False)
def geocode(address: str):
    """住所を (経度, 緯度) にする（国土地理院）。取れなければ None。複数の地番は先頭だけ使う。"""
    first = first_lot(address)
    if not first:
        return None
    url = "https://msearch.gsi.go.jp/address-search/AddressSearch?q=" + quote(first)
    try:
        with urlopen(url, timeout=3) as res:
            return tuple(json.load(res)[0]["geometry"]["coordinates"])
    except (OSError, ValueError, LookupError):
        return None


def to_tokyo_datum(lon: float, lat: float) -> tuple:
    """世界測地系を日本測地系へ直す（近似式）。全国地価マップの URL は日本測地系で受け取る。

    直さないと約450mずれる（松阪市で実測。gprj を付けても変わらなかった）。
    """
    return (lon + 0.000046038 * lat + 0.000083043 * lon - 0.010040,
            lat + 0.00010695 * lat - 0.000017464 * lon - 0.0046017)


def city_of(address: str) -> str:
    """住所から市町村名を取り出す。「四日市市」のように名前に市を含むものに気をつける。"""
    m = re.match(r"(?:.+?[都道府県])?(四日市市|廿日市市|野々市市|.+?郡.+?[町村]|.+?[市区町村])", address)
    return m[1] if m else ""


def chikamap_url(address: str) -> str:
    """全国地価マップの相続税路線価を、住所から求めた地点の近くで開く URL。"""
    pos = geocode(address)
    if not pos:
        return f"https://www.chikamap.jp/chikamap/Portal?mid={CHIKAMAP_ROSENKA_MID}"
    lon, lat = to_tokyo_datum(*pos)
    return (f"https://www.chikamap.jp/chikamap/Map?mid={CHIKAMAP_ROSENKA_MID}"
            f"&mpx={lon:.7f}&mpy={lat:.7f}&mps=1000")


def copy_link_button(label: str, url: str, text: str) -> None:
    """文字列をコピーしてからリンクを開くボタン。見た目は st.link_button に合わせる。

    全国地価マップは URL で住所を受け取れないので、検索欄へ貼り付けられるようにする。
    **リンク自体は a タグなので、コピーに失敗しても開くことはできる。**
    """
    components.html(f"""
      <a id="b" href="{html.escape(url)}" target="_blank" rel="noopener">{html.escape(label)}</a>
      <style>
        body {{ margin: 0; }}
        a {{ display: flex; align-items: center; justify-content: center; box-sizing: border-box;
             height: 40px; padding: 0 .4rem; border: 1px solid #C9D2E0; border-radius: .4rem;
             color: #222222; text-decoration: none; text-align: center; line-height: 1.15;
             font: 14px "Source Sans", sans-serif; }}
        a:hover {{ border-color: #1F3864; color: #1F3864; }}
      </style>
      <script>
        const b = document.getElementById("b");
        const text = {json.dumps(text)};
        // 新しいタブが開くと元の画面からフォーカスが外れ、navigator.clipboard は失敗する。
        // 開く前に同期で終わる execCommand でコピーする
        b.addEventListener("click", () => {{
          const t = document.createElement("textarea");
          t.value = text;
          document.body.appendChild(t);
          t.select();
          const ok = document.execCommand("copy");
          t.remove();
          b.textContent = ok ? "住所をコピーしました" : "コピーできませんでした";
        }});
      </script>
    """, height=42)


def property_links(address: str, name: str) -> list:
    """確認事項のリンク（ボタン名, URL）。URL が空ならボタンは押せない。"""
    # 物件名の2行目以降は版の注記なので検索語に入れない
    name = name.split("\n")[0].strip()
    named = f"{city_of(address)} {name}".strip()
    maps = "https://www.google.com/maps/search/?api=1&query="
    pos = geocode(address)
    hazard = "https://disaportal.gsi.go.jp/hazardmap/maps/index.html"
    if pos:
        hazard += f"?ll={pos[1]},{pos[0]}&z=16&base=pale&{HAZARD_LAYERS}"
    return [
        ("Googleマップ（物件名）", maps + quote(named) if name else ""),
        ("Googleマップ（住所）", maps + quote(address) if address else ""),
        ("重ねるハザードマップ", hazard),
        ("募集ページを検索", "https://www.google.com/search?q=" + quote(named) if name else ""),
    ]


def marked(col, prop, column, widget, label, *, blue=False, filled=False, **kw):
    """空欄を暖色、blue=True の「あり」を青で出す入力欄（色は theme.compact_css の mark_）。

    色を決めるには描画前に今の値が要るので key を付ける。**key に DB の値を含める。**
    含めないと、指値の保存など別の場所で DB が変わっても入力欄が古い値のまま残り、
    次の保存で上書きしてしまう。filled=True は空欄でも色を付けない（路線価なし）。
    """
    key = f"mark_{prop['id']}_{column}_{prop[column]}"
    initial = kw["options"][kw["index"]] if "options" in kw else kw.get("value")
    cur = st.session_state.get(key, initial)
    if not filled and (cur is None or str(cur).strip() == ""):
        state = "empty"
    else:
        state = "on" if blue and cur == "あり" else "ok"
    with col.container(key=f"mark_{state}_{column}"):
        return widget(label, key=key, **kw)


def num(v):
    """DataFrameの値を float か None に正規化する。"""
    return None if v is None or pd.isna(v) else float(v)


def txt(v) -> str:
    """DataFrameの値を文字列に正規化する（NULLは空文字）。"""
    return "" if v is None or pd.isna(v) else str(v)


def day(v):
    """DataFrameの値を date か None に正規化する。"""
    if v is None or pd.isna(v):
        return None
    return v if isinstance(v, datetime.date) else pd.to_datetime(v).date()


def blank_to_none(s):
    """空文字はDBのNULLとして保存する。"""
    return None if s is None or str(s).strip() == "" else s


def one_line(v) -> str:
    """物件名の改行を1行に畳む（版の選択肢などに使う）。"""
    return " ".join(txt(v).split())


def back_to_list():
    st.session_state.pop("property_table", None)  # 一覧の選択状態をリセット
    st.switch_page("views/list.py")


# ── 対象物件の読み込み ───────────────────────────────────────
sel_id = st.session_state.get("selected_id")
if not sel_id:
    st.info("物件一覧の行をクリックすると、ここに詳細が表示されます。")
    if st.button("← 物件一覧へ"):
        back_to_list()
    st.stop()

versions = query(f"""
    select {RAW_COLS}, coalesce(p.parent_property_id, p.id) as group_id
    from re_properties p
    {TARGET_JOIN}
    where coalesce(p.parent_property_id, p.id) = (
        select coalesce(parent_property_id, id) from re_properties where id = :id
    )
    order by p.excel_row
""", {"id": sel_id})

if versions.empty:
    st.error("物件が見つかりませんでした。")
    if st.button("← 物件一覧へ"):
        back_to_list()
    st.stop()

# ── ヘッダー（戻る・版選択を1行に収める）────────────────────
head = st.columns([1, 4])
with head[0]:
    if st.button("← 一覧へ", width="stretch"):
        back_to_list()

if len(versions) > 1:
    labels = [f"{txt(r.scenario_label) or '—'}（{one_line(r['name'])}）"
              for _, r in versions.iterrows()]
    idx_by_id = {str(r.id): i for i, (_, r) in enumerate(versions.iterrows())}
    with head[1]:
        chosen = st.selectbox("この物件の版", options=range(len(versions)),
                              index=idx_by_id.get(sel_id, 0),
                              format_func=lambda i: labels[i], label_visibility="collapsed")
    prop = versions.iloc[chosen]
    st.session_state["selected_id"] = str(prop["id"])
else:
    prop = versions.iloc[0]

std_rate = float(query("select re_standard_interest_rate() as r").iloc[0]["r"])


def clearable_number(col, label, cur, name, **kw):
    """空欄に意味がある欄。値が入っていても消せるようにする。

    value= に数値を渡すと消せない欄になるので、欄は value=None で作り、
    今の値は session_state から入れる。DBの値が変わったときだけ入れ直す
    （毎回入れると入力中の値が戻ってしまう）。キーは物件ごとに分ける。
    """
    key = f"{name}_{prop['id']}"
    if key not in st.session_state or st.session_state.get(f"{key}_src") != cur:
        st.session_state[key] = cur
        st.session_state[f"{key}_src"] = cur
    return col.number_input(label, value=None, key=key, **kw)


def rate_input(col, name, **kw):
    """銀行提示金利の欄。戻り値は小数（0.02＝2%）で、空欄なら None。

    画面では%で入力してもらい、保存時に100で割って戻す（DBは 0.02＝2%）。
    0は空欄（標準）と紛らわしく、20%超は単位の間違いなので入れられなくする。
    """
    cur = num(prop["bank_offered_rate"])
    pct = clearable_number(
        col, "銀行提示金利(%)", None if cur is None else round(cur * 100, 6), name,
        min_value=0.01, max_value=20.0, step=0.1, format="%.2f",
        help=f"例：2.5（2.5%）。空欄なら標準の{std_rate * 100:g}%で計算", **kw)
    return None if pct is None else pct / 100


def render_summary():
    """この物件の要点。上から順に「物件のこと」→「値段のこと」→「判定」で並べる。"""
    purchase_price = num(prop["purchase_price"])
    one = lambda s: txt(s).replace("\n", " ").strip()  # noqa: E731  改行を1行に畳む

    # ── 1段目：物件そのもの。名前は見出しにする（拠点カルテの会社名と同じ扱い）──
    st.markdown(f"#### {one(prop['name']) or '（物件名なし）'}")
    st.caption("　／　".join(x for x in [
        f"所在地：{one(prop['address'])}" if one(prop["address"]) else "",
        f"登録日付：{prop['reply_date']}" if prop["reply_date"] else ""] if x) or "—")

    # ── 2段目：値段。販売価格（元値）のすぐ隣で指値後価格を動かせるようにする ──
    # 入力欄の列は「指値後価格（万円）」のラベルが1行に収まる幅を確保する。
    # 折り返すと入力欄が1行分下がり、隣の保存ボタンと高さがずれる。
    # vertical_alignment="bottom" で、ラベルの有無に関わらず下端を揃える。
    # 「いくらで出ている → いくらにする → その判定 → 目標に乗る価格2つ」を1行に収める。
    # 判定は下の計算結果が要るので、列だけ先に作っておき、あとから中身を書き込む。
    c = st.columns([1.3, 1.5, 1.4, 0.8, 1.0, 1.5, 1.5], vertical_alignment="bottom")
    c[0].metric("販売価格", f"{purchase_price:,.0f} 万円" if purchase_price else "—",
                help=f"{purchase_price:,.0f} 万円" if purchase_price else None)
    with c[1]:
        # 整数に見せるのは書式だけ。int のウィジェットにすると保存時に丸めてしまう
        ar = st.number_input(
            "指値後価格（万円）",
            value=float(num(prop["negotiated_price"]) or purchase_price or 0),
            step=100.0, format="%.0f", key=f"ar_{prop['id']}")
    bank_rate = rate_input(c[2], "top_rate", placeholder=f"標準 {std_rate * 100:g}%")
    with c[3]:
        # ボタンの文字を長くすると、幅の狭い画面で1文字ずつ折り返す（実測565pxで8行）。
        # 隣に対象（入力欄）が見えているので、表示は「保存」でよい。
        # 指値後価格と金利で1つにする。分けると片方だけ保存して消える（メモと同じ理由）。
        cur_ar = float(num(prop["negotiated_price"]) or purchase_price or 0)
        cur_rate = num(prop["bank_offered_rate"])
        rate_same = (bank_rate is None and cur_rate is None) or (
            bank_rate is not None and cur_rate is not None and abs(bank_rate - cur_rate) < 1e-9)
        if st.button("保存", type="primary", width="stretch",
                     help="指値後価格と銀行提示金利を保存します",
                     disabled=(ar == cur_ar and rate_same)):
            execute("update re_properties set negotiated_price = :ar, bank_offered_rate = :rate, "
                    "updated_at = now() where id = :id",
                    {"ar": ar, "rate": bank_rate, "id": str(prop["id"])})
            st.toast("保存しました", icon=":material/check:")
            st.rerun()

    if not purchase_price:
        st.warning("販売価格が未入力のため、判定を計算できません。"
                   "下の「物件情報を直す」から入力してください。")
        return None, None, None

    # 入力中の値で計算する。保存するまでDBも一覧も変わらないので、試すのに使える
    live_rate = std_rate if bank_rate is None else bank_rate
    calc_in = {c: num(prop[c]) if c != "built_date" else day(prop[c]) for c in INPUT_COLS}
    row = query(LIVE_SQL, {**calc_in, "ar": ar, "interest_rate": live_rate}).iloc[0]
    # 目標に乗せる価格は保存済みの金利で計算してある。金利を試している間だけ計算し直す
    target = prop if rate_same else query(LIVE_TARGET_SQL, {"id": str(prop["id"]),
                                                            "rate": live_rate}).iloc[0]

    # ── 判定まわり ───────────────────────────────────────
    def discount_pill(price):
        """販売価格からの下げ幅を「↓◯%」で表す。上振れなら向きを反転させる。"""
        rate = (1 - price / purchase_price) * 100
        arrow = "↓" if rate >= 0 else "↑"
        return f"{arrow}{abs(rate):.1f}% 指値"

    def card(label, value, pills=(), sub=False):
        """値＋灰色タグのカード。sub=True は「目安」として控えめに出す。"""
        lab_cls = "tp-lab-sub" if sub else "tp-lab"
        val_cls = "tp-val-sub" if sub else "tp-val"
        pill_cls = "tp-pill tp-pill-sub" if sub else "tp-pill"
        ps = "".join(f'<span class="{pill_cls}">{p}</span>' for p in pills)
        # タグが無いときは帯ごと出さない。PCでは高さを揃えるために min-height を
        # 持たせているが、スマホの1列ではカードの数だけ無駄な余白になる。
        band = f'<div class="tp-pills">{ps}</div>' if ps else ""
        st.html(f'<div class="tp"><div class="{lab_cls}">{label}</div>'
                f'<div class="{val_cls}">{value}</div>{band}</div>')

    def target_card(label, price, rate, cf):
        """目標判定に乗せる価格。100万円刻みに切り下げているので、
        減額幅ではなく「その価格での実際のCF基準」を添える。目安なので控えめに出す。"""
        if price is None or price <= 0:
            card(label, "到達不可", sub=True)
        elif price >= purchase_price:
            card(label, f"{purchase_price:,.0f} 万円", ["現価格で到達"], sub=True)
        else:
            card(label, f"{price:,.0f} 万円",
                 [f"↓{rate:.1f}% 指値", f"CF{cf}"], sub=True)

    # 主役（判定・価格・築年数・積算比率）は同じ大きさで左に、
    # 目安の到達価格は右に控えめに置く。見た目を揃えるため主役も card() で描く。
    # 入居状況は元Excelと同じ「入居数/総戸数」の表記にする。片方だけでも分かるように出す。
    occ, total = num(prop["occupied_units"]), num(prop["total_units"])
    o = f"{occ:.0f}" if occ is not None else "—"
    t = f"{total:.0f}" if total is not None else "—"
    occ_text = "—" if o == "—" and t == "—" else f"{o}/{t}"

    # 2段目の残り（判定と、目標に乗せる価格2つ）。指値後価格は入力欄が兼ねるので
    # カードでは出さない（以前は入力欄とカードで2回出ていた）。
    with c[4]:
        card("CF基準", row["c_bu"] or "—", [discount_pill(ar)])
    with c[5]:
        target_card("△150 にする指値後価格", num(target["t150_price"]),
                    num(target["t150_rate"]), txt(target["t150_cf"]))
    with c[6]:
        target_card("○200 にする指値後価格", num(target["t200_price"]),
                    num(target["t200_rate"]), txt(target["t200_cf"]))

    # 3段目は物件の素性だけ
    c = st.columns([1, 1, 1, 1])
    with c[0]:
        card("築年数", f"{row['c_bb']:.0f} 年" if pd.notna(row["c_bb"]) else "—")
    with c[1]:
        card("満室利回り", f"{row['c_bq'] * 100:.1f}%" if pd.notna(row["c_bq"]) else "—")
    with c[2]:
        card("入居状況", occ_text)
    with c[3]:
        card("積算比率", f"{row['c_bp'] * 100:.0f}%" if pd.notna(row["c_bp"]) else "—")

    # 元Excel行（excel_row）はDBに残すが、画面には出さない。
    # 移行の名残で、今は見ても使い道がないため（2026-09-20）。
    st.caption(f"構造 {txt(prop['structure']) or '未設定'}"
              f"・法定耐用年数 {prop['useful_life']:.0f}年"
              + (f"　／　{one_line(prop['import_note'])}" if txt(prop["import_note"]) else ""))
    return ar, row, bank_rate


def render_calc_detail(ar, row, bank_rate):
    """判定まわりの計算値。要点に入りきらないものはまとめてここに畳んでおく。

    3つのCFはどれも「収入 − 管理費 − 返済 − 追加費用 − 固都税」で、
    収入の取り方だけが違う。数字の出どころが分かるよう、
    実際に使った値を差し込んだ説明を「?」で出す。
    """
    if row is None:
        return

    def yen(v):
        return f"{v:,.0f} 万円" if pd.notna(v) else "—"

    bd = num(prop["full_income"])          # 満室年収
    be = num(prop["current_income"])       # 現況年収
    bh = num(prop["extra_cost"])           # EV費等の追加
    tax_actual = num(prop["property_tax"])  # 固都税の実額（未入力なら仮計算を使う）
    tax_used = tax_actual if tax_actual is not None else row["c_av"]
    tax_note = ("固都税（実額）" if tax_actual is not None
                else "固都税（実額が未入力のため建物評価から仮計算）")

    used = std_rate if bank_rate is None else bank_rate   # 入力中の値。上の計算と同じもの
    pct = f"{used * 100:.3f}".rstrip("0")   # 2.000→2.0、1.875→1.875
    pct += "0" if pct.endswith(".") else ""
    rate_label = f"金利{pct}%" + ("（標準）" if bank_rate is None else "（銀行提示）")
    common = (
        f"\n\n**共通で差し引くもの**\n"
        f"- 管理費 {yen(row['c_ca'])}"
        f"（満室年収 × 管理費率 {row['c_dg']:.1f}%。管理費率は 9 ＋ 築年数 ÷ 3）\n"
        f"- 年間返済額 {yen(row['c_cd'])}"
        f"（指値後価格の全額を{rate_label}・{row['c_by']:.0f}年で元利均等返済）\n"
        f"- EV費等の追加 {yen(bh) if bh is not None else '0 万円'}\n"
        f"- {tax_note} {yen(tax_used)}")

    with st.expander("計算値の内訳"):
        with st.container(key="calc_block"):
            m = st.columns(4)
            m[0].metric("実質CF", yen(row["c_bt"]), help=(
                "投資判断に使う本命の数字。満室にはならない前提で、"
                "満室年収を92%に割り引いて計算します。\n\n"
                f"満室年収 {yen(bd)} × 92% ＝ {yen(row['c_bz'])} から差し引いて "
                f"**{yen(row['c_bt'])}**" + common))
            m[1].metric("満室時CF", yen(row["c_bs"]), help=(
                "満室が続いた場合のCF。上振れの上限を見る数字です。\n\n"
                f"満室年収 {yen(bd)} から差し引いて **{yen(row['c_bs'])}**" + common))
            m[2].metric("現況CF", yen(row["c_bv"]), help=(
                "今の入居状況のままだった場合のCF。下振れの目安です。\n\n"
                f"現況年収 {yen(be)} から差し引いて **{yen(row['c_bv'])}**" + common))
            m[3].metric("年間返済額", yen(row["c_cd"]), help=(
                f"指値後価格の全額を借りる前提。{rate_label}・融資年数 {row['c_by']:.0f}年"
                "（法定耐用年数 − 築年数、上限30年）の元利均等返済です。"))

        with st.container(key="detail_calc"):
            g = st.columns(6)
            g[0].metric("積算評価", yen(row["c_bo"]),
                        help="土地評価 ＋ 建物評価。銀行が担保として見る価格です。")
            g[1].metric("土地評価", f"{row['c_bm']:,.0f}" if pd.notna(row["c_bm"]) else "—",
                        help="土地面積 × 路線価 × 用途地域係数・土地形状係数の補正")
            g[2].metric("建物評価", f"{row['c_bn']:,.0f}" if pd.notna(row["c_bn"]) else "—",
                        help="単価19 × 延床面積 ×（法定耐用年数 − 築年数）÷ 法定耐用年数")
            g[3].metric("現況利回り",
                        f"{row['c_br'] * 100:.1f}%" if pd.notna(row["c_br"]) else "—",
                        help="現況年収 ÷ 指値後価格")
            g[4].metric("融資年数", f"{row['c_by']:.0f} 年" if pd.notna(row["c_by"]) else "—",
                        help="法定耐用年数 − 築年数（上限30年・下限0年）")
            g[5].metric("返済比率", f"{row['c_cb'] * 100:.0f}%" if pd.notna(row["c_cb"]) else "—",
                        help="年間返済額 ÷ 満室年収")
            g2 = st.columns(6)
            g2[0].metric("購入諸経費", f"{row['c_bw']:,.0f}" if pd.notna(row["c_bw"]) else "—",
                         help="固都税 × 5 ＋ 指値後価格 × 3%")
            g2[1].metric("固都税(仮)", f"{row['c_av']:,.0f}" if pd.notna(row["c_av"]) else "—",
                         help="実額が未入力のときに使う概算。建物評価 × 1.2%")
            g2[2].metric("管理費率", f"{row['c_dg']:.1f}%" if pd.notna(row["c_dg"]) else "—",
                         help="9 ＋ 築年数 ÷ 3。古いほど管理費がかさむ前提")
            g2[3].metric("収益還元評価", f"{row['c_cn']:,.0f}" if pd.notna(row["c_cn"]) else "—",
                         help="満室年収 × 75% ÷ 収益還元率9%")
            g2[4].metric("7年後積算", f"{row['c_dm']:,.0f}" if pd.notna(row["c_dm"]) else "—",
                         help="7年後の土地評価 ＋ 建物評価。出口の目安")
            g2[5].metric("7年通算損益", f"{row['c_dq']:,.0f}" if pd.notna(row["c_dq"]) else "—",
                         help="7年間のCF累計 −（購入価格 − 7年後積算評価）")


def render_memo():
    """メモ・所感・業者コメント。話したことより上に置く。"""
    st.markdown("#### メモ・コメント")

    # 検討状況（元Excelの行の塗りつぶしに相当）。色づけの根拠はメモに書く運用なので隣に置く。
    sts = query("select status, description from re_property_statuses order by sort_order")
    opts = sts["status"].tolist()
    cur = txt(prop["status"]) if txt(prop["status"]) in opts else opts[0]
    # 保存ボタンは検討状況とメモで1つにする。別々だと、メモを書いて検討状況の「保存」を
    # 押し、メモだけ保存されないまま別の画面へ移って消えることがあった（2026-10-31）。
    c = st.columns([2, 2, 2, 2])
    new_st = c[0].selectbox("検討状況", opts, index=opts.index(cur),
                            key=f"status_{prop['id']}",
                            help="　".join(f"{r.status}＝{r.description}"
                                           for _, r in sts.iterrows()))
    bank_since, broker_since = day(prop["waiting_bank_since"]), day(prop["waiting_broker_since"])
    new_bank = waiting_input(c[1], prop, "waiting_bank_since", "銀行に問い合わせ中", bank_since)
    new_broker = waiting_input(c[2], prop, "waiting_broker_since", "売買仲介に問い合わせ中",
                               broker_since)

    # st.form は送信するまで入力値が分からず、変更の有無でボタンの色を変えられない。
    # 全画面で振る舞いを揃えるため form は使わない。
    c = st.columns(2)
    m_memo = c[0].text_area("メモ・所感・疑問", txt(prop["memo"]), height=150,
                            key=f"memo_m_{prop['id']}")
    m_broker = c[1].text_area("仲介業者コメント", txt(prop["broker_comment"]), height=150,
                              key=f"memo_b_{prop['id']}")

    # 確認事項。どれも計算には使わないが、取り組むかの判断に使い、後で見返す。
    # 空欄を暖色にして、まだ確認していない項目が分かるようにする（marked）。
    # よく見るので物件情報の入力欄から出した。保存はメモと共通（上の理由と同じ）。
    # メモを直したときに押しやすいよう手前にも同じボタンを置く。押せるかどうかは確認事項の
    # 入力まで見ないと決まらないので、場所だけ取っておき、下で n を出してから中身を入れる
    save_top = st.container()
    st.divider()
    st.markdown("**確認事項**")
    links = property_links(txt(prop["address"]), txt(prop["name"]))
    cols = st.columns(len(links) + 1)
    for col, (label, url) in zip(cols, links):
        col.link_button(label, url, use_container_width=True, disabled=not url)
    with cols[-1]:
        copy_link_button("全国地価マップ（住所コピー）", chikamap_url(txt(prop["address"])),
                         first_lot(txt(prop["address"])))
    # 地図を見て埋める項目を先に、そのあとにハザードを置く
    f_location = marked(st, prop, "location_note", st.text_input, "立地の概要",
                        value=txt(prop["location_note"]),
                        placeholder="どんな場所か思い出すためのメモ。例：〇〇の近く／〇〇と〇〇の間")
    c = st.columns(3)
    f_pm = marked(c[0], prop, "management_company", st.text_input, "管理会社",
                  value=txt(prop["management_company"]), placeholder="看板や資料で確認")
    f_agents = marked(c[1], prop, "rental_agents", st.text_input, "仲介業者",
                      value=txt(prop["rental_agents"]),
                      placeholder="例：賃貸仲介の社名／一般媒介／〇〇専任")
    f_hazard = marked(c[2], prop, "hazard", st.text_input, "ハザード",
                      value=txt(prop["hazard"]), placeholder="例：浸水／土砂災害／津波5m")
    c = st.columns(3)
    f_seller = marked(c[0], prop, "seller_info", st.text_input, "売主",
                      value=txt(prop["seller_info"]), placeholder="例：個人／法人／地主／土地と建物で売主が違う")
    f_lender = marked(c[1], prop, "lender", st.text_input, "借入先",
                      value=txt(prop["lender"]), placeholder="分かれば。例：〇〇銀行")
    f_terms = marked(c[2], prop, "loan_terms", st.text_input, "借入金額・利率",
                     value=txt(prop["loan_terms"]), placeholder="例：6000万円 2.0%")
    checks = {"location_note": f_location, "management_company": f_pm, "rental_agents": f_agents,
              "hazard": f_hazard, "seller_info": f_seller, "lender": f_lender, "loan_terms": f_terms}
    n = sum([new_st != cur, m_memo != txt(prop["memo"]),
             m_broker != txt(prop["broker_comment"]),
             new_bank != bank_since, new_broker != broker_since,
             *[v != txt(prop[k]) for k, v in checks.items()]])
    save_label = f"保存（{n} 項目）"
    saved_top = save_top.button(save_label, type="primary", key=f"memo_save_top_{prop['id']}",
                                disabled=(n == 0))
    saved = st.button(save_label, type="primary", key=f"memo_save_{prop['id']}",
                      disabled=(n == 0))
    if saved or saved_top:
        execute("""
            update re_properties
               set status = :s, memo = :memo, broker_comment = :broker,
                   waiting_bank_since = :bank, waiting_broker_since = :broker_since,
                   location_note = :location_note, management_company = :management_company,
                   rental_agents = :rental_agents, hazard = :hazard, seller_info = :seller_info,
                   lender = :lender, loan_terms = :loan_terms,
                   updated_at = now()
             where id = :id
        """, {"s": new_st, "memo": blank_to_none(m_memo), "broker": blank_to_none(m_broker),
              "bank": new_bank, "broker_since": new_broker, "id": str(prop["id"]),
              **{k: blank_to_none(v) for k, v in checks.items()}})
        st.toast("保存しました。", icon=":material/check:")
        st.rerun()


# ── 業者とのやりとり ────────────────────────────────────────
# 接触の種別 → （取引先の種別, DBの kind）。
# 取引先を種別で絞るのは、1社が銀行と売買仲介を兼ねる実データがあるため
# （絞らないと銀行の選択肢に仲介業者がずらりと混ざる）。
ADD_KINDS = [("銀行打診", "bank", "bank_inquiry"),
             ("賃貸ヒアリング", "rental_agency", "rental_hearing"),
             ("売買仲介とのやりとり", "sales_broker", "sales_contact")]
NEW_ENTRY = "＋ ここに無い先を新しく登録する"


def sales_broker_rows(pid: str) -> pd.DataFrame:
    """この物件の売買仲介を「1行＝1担当者」で集める。紹介元も同じ表に混ぜる。

    DBは2つに分けて持っている。
      紹介元  = re_properties.source_office_id / source_person_id（1物件に1つ）
      やりとり = re_interactions(kind='sales_contact')（何件でも）
    実データでは、両方ある47件のうち実質42件（89%）が同じ相手を指していた。
    **基本形は「紹介元＝やりとり先」**なので、画面では1つの表にまとめて
    どれが紹介元かを印で示す。

    それでも列を分けたまま残しているのは、次の2つが理由。
      1. 紹介元は1つに決まっていないと困る。「紹介元の質」（分析画面）、
         「紹介数・検討値」（取引先一覧）、「関係」（取引先カルテ）の3か所が
         1物件1紹介元を前提に集計している。1物件に売買仲介が3社つく実例があり、
         全部を紹介元に数えると、持ってきていない物件までその業者の実績になる
      2. やりとりの記録が無くても紹介元は分かる。紹介元が入っている144件のうち
         93件はやりとりの記録がゼロ。やりとり側に寄せると出どころが消える
    """
    return query("""
        with ix as (
            select i.office_id, ipe.person_id,
                   count(*) as n, max(i.occurred_on) as last_on
            from re_interaction_properties ip
            join re_interactions i on i.id = ip.interaction_id
            left join re_interaction_persons ipe on ipe.interaction_id = i.id
            where ip.property_id = cast(:pid as uuid) and i.kind = 'sales_contact'
            group by 1, 2
        ),
        src as (
            select source_office_id as office_id, source_person_id as person_id
            from re_properties
            where id = cast(:pid as uuid) and source_office_id is not null
        ),
        -- union は NULL どうしを同じ値として畳むので、担当者なしの行も重複しない。
        -- 名前を both にしてはいけない（trim(both ...) の予約語で構文エラーになる）
        rel as (
            select office_id, person_id from ix
            union
            select office_id, person_id from src
        )
        select b.office_id, b.person_id, c.kinds,
               (src.office_id is not null) as "紹介元",
               c.name as "会社", o.branch_name as "拠点", pe.name as "担当者",
               coalesce(ix.n, 0) as "やりとり", ix.last_on as "最終接触"
        from rel b
        join re_offices o on o.id = b.office_id
        join re_companies c on c.id = o.company_id
        left join re_persons pe on pe.id = b.person_id
        left join ix  on ix.office_id  = b.office_id
                     and ix.person_id  is not distinct from b.person_id
        left join src on src.office_id = b.office_id
                     and src.person_id is not distinct from b.person_id
        order by "紹介元" desc, ix.last_on desc nulls last, c.name
    """, {"pid": pid})


def _office_kind(kinds) -> str:
    """取引先カルテのどの画面へ飛ぶか。1社が複数の顔を持つので優先順で決める。

    紹介元が銀行だった実例がある（メゾン伊賀＝三十三銀行 大垣支店）。
    その会社は売買仲介も兼ねているので売買仲介の画面で開ける。
    """
    ks = list(kinds) if kinds is not None else []
    for k in ("sales_broker", "rental_agency", "bank"):
        if k in ks:
            return k
    return "sales_broker"


def _content_blocks(part: pd.DataFrame) -> None:
    """やりとりの本文を、**相手の拠点（支店）ごとに1枠**で出す。直すのは日付の行から。

    上段が担当者（人ごとのメモ）、下段がやりとり（誰と話したかは日付の注記に出す）。
    「人の組み合わせ」で枠を分けていたときは、「近藤さん / 村木 俊太」のように
    実在しない2人組が見出しになり、同じ人のメモが枠の数だけ反復し、
    同じ支店の話が分断されていた（2026-10-31 に変更）。
    """
    part = part[part["interaction_id"].notna()]
    if part.empty:
        return
    # 担当者のまとめメモ（第2層）は拠点カルテにしか無かったので、この画面にも出す。
    # 人についての話を第2層へ移すと、物件詳細から見えなくなってしまうため。
    persons = query("""
        select id::text as id, office_id::text as office_id, name, memo,
               coalesce(is_current, true) as is_current
        from re_persons
    """)
    # 日付なしはその人についての恒常的な話であることが多いので、枠の先頭に置く
    part = part.assign(_nodate=part["日付"].astype(str).str.strip().eq(""))
    part = part.sort_values("_nodate", ascending=False, kind="stable")
    is_bank = (part["kind"] == "bank_inquiry").any()
    for office_id, g in part.groupby(part["office_id"].astype(str), sort=False):
        r0 = g.iloc[0]
        # 銀行は会社名（銀行名）まで要る。仲介は拠点名に会社名が入っていることが多い
        place = [str(r0.get("会社", "") or "")] if is_bank else []
        place += [str(r0.get("拠点", "") or "")]
        # 支店名のない会社は拠点名が空なので、会社名で見出しを作る
        title = ("　".join(x for x in place if x and x != "nan")
                 or str(r0.get("会社", "") or "") or "相手の記録なし")
        # 出すのは「この物件のやりとりに出てくる人」だけ。拠点の現任を全員足すと、
        # 話したことのない人まで並ぶ（売買仲介で実際に起きた）。
        # 相手の記録がない銀行打診は、担当者の列が現任で代えた値なので現任が出る
        names = [nm for v in g["担当者"] for nm in str(v).split(" / ") if nm.strip()]
        here = persons[(persons["office_id"] == office_id) & persons["name"].isin(names)]
        with st.container(border=True):
            st.markdown(f"**{full_text(title)}**")
            shown = []
            for _, pe in here.sort_values("is_current", ascending=False, kind="stable").iterrows():
                state = "現任" if pe["is_current"] else "異動済"
                st.markdown(f"{full_text(pe['name'])}　:gray[（{state}）]")
                memo_block("" if pd.isna(pe["memo"]) else str(pe["memo"]))
                shown.append(pe["name"])
            # 名寄せできなかった相手や別拠点の人は、名前だけでも残す
            for nm in dict.fromkeys(n for n in names if n not in shown):
                st.markdown(full_text(nm))
            if shown or names:
                st.divider()
            c = st.columns([5, 1.6], vertical_alignment="center")
            c[0].caption("やりとり")
            with c[1]:
                _quick_add(office_id, str(r0["kind"]), g, persons)
            for _, r in g.iterrows():
                shared = str(r.get("内容共通", "") or "").strip()
                per_prop = str(r.get("物件結果", "") or "").strip()
                ip_id = str(r.get("ip_id") or "")
                # 相手の記録がないやりとりの「担当者」は現任で代えた値なので、注記には出さない
                who = str(r.get("担当者", "") or "") if r.get("相手記録") else ""
                note = "・".join(x for x in [str(r.get("日付", "") or "") or "日付なし",
                                            str(r.get("手段", "") or ""),
                                            who.replace(" / ", "、")] if x)
                if shared:
                    st.markdown(full_text(shared))
                if per_prop:
                    if shared:
                        st.markdown(":gray[この物件について]")
                    st.markdown(full_text(per_prop))
                if not shared and not per_prop:
                    st.markdown(":gray[（本文はまだありません）]")
                edit_popover(f"（{note}）", iid=str(r["interaction_id"]),
                             ip_id=ip_id or None,
                             on=r.get("日付"), method=r.get("手段"), content=shared,
                             result=per_prop, amount=r.get("融資可能額"),
                             is_bank=(r.get("kind") == "bank_inquiry"),
                             shared_note=str(r.get("他物件", "") or "").strip(),
                             key=f"d{r['interaction_id']}")


def render_sales_brokers(sales_hist: pd.DataFrame):
    """売買仲介の表。見た目は銀行打診・賃貸ヒアリングと同じ（行を選ぶと取引先カルテへ）。

    紹介元の指定は、この表とは分けて下の別枠（_render_source_picker）で行う。
    分ける理由は sales_broker_rows() の docstring を参照。
    表には★印だけ出して「どれが紹介元か」は分かるようにしておく。
    「内容」は表の下に全文で出す（他の2セクションと同じ扱い）。
    sales_hist は render_interactions が作った hist のうち kind='sales_contact' の行。
    内容ブロックの編集にはやりとり1件ずつが要るので、集計前のこれを使う。
    """
    pid = str(prop["id"])
    _render_source_picker(pid)
    rows = sales_broker_rows(pid).reset_index(drop=True)

    if not rows.empty:
        view = rows.copy()
        # 「日付」= その接触の日付。1行1接触なので「最終接触」と実質同じだが、
        # 賃貸ヒアリングの表と列名をそろえる。
        view["日付"] = (pd.to_datetime(view["最終接触"], errors="coerce")
                        .dt.strftime("%Y-%m-%d").fillna(""))
        view["印"] = view["紹介元"].map(lambda b: "★" if b else "")
        for col in ["会社", "拠点", "担当者"]:
            view[col] = view[col].fillna("").astype(str)

        # 「やりとり」件数列は出さない。実データは全56行が1件で、常に「1 件」を
        # 表示するだけの無情報な列だった（他の2表にも無い）。
        # 拠点・日付は値が無ければ落とす（他の表と同じ扱い）。
        base = ["印", "日付", "会社", "拠点", "担当者"]
        cols = [c for c in base
                if c in ("印", "会社", "担当者")
                or (view[c].astype(str).str.strip() != "").any()]

        st.markdown("###### 売買仲介")
        st.caption(f"相手先 {len(view)} 件・やりとり {len(sales_hist)} 件"
                  "　—　行を選ぶと相手先の担当者を直せます（★＝この物件の紹介元）")
        conf = {
            "印":     st.column_config.TextColumn("紹介元", width=55),
            "日付":   st.column_config.TextColumn("日付", width=100),
            "会社":   st.column_config.TextColumn("会社", width=240),
            "拠点":   st.column_config.TextColumn("拠点", width=220),
            "担当者": st.column_config.TextColumn("担当者", width=200),
        }
        ev = st.dataframe(view[cols], width="stretch", hide_index=True,
                          column_config=conf, on_select="rerun",
                          selection_mode="single-row", key=f"sb_{pid}")
        r = ev.selection.rows
        if r:
            row = rows.loc[r[0]]
            goto_office_edit(row["office_id"], _office_kind(row["kinds"]), pid)
        _content_blocks(sales_hist)
    else:
        st.markdown("###### 売買仲介")
        st.caption("やりとりの記録はまだありません。")


def _render_source_picker(pid: str) -> None:
    """紹介元（この物件を持ってきてくれた業者）を別枠で指定する。

    候補は担当者単位。やりとりの記録が無い相手も選べる
    （紹介元だけ分かっている物件が実データで93件あるため）。
    1社が銀行と売買仲介を兼ねる実例があり（メゾン伊賀＝三十三銀行 大垣支店）、
    そういう会社も候補に出る。
    """
    cur_office = txt(prop["source_office_id"])
    cur_person = txt(prop["source_person_id"])

    cand = query("""
        select o.id::text as office_id, pe.id::text as person_id,
               c.name || '　' || coalesce(o.branch_name, '')
                 || case when pe.name is not null then '　' || pe.name
                         else '　（担当者未指定）' end as label
        from re_offices o
        join re_companies c on c.id = o.company_id
        left join re_persons pe on pe.office_id = o.id
             and (coalesce(pe.is_current, true)
                  or pe.id = cast(nullif(:cur_person, '') as uuid))
        where 'sales_broker' = any(c.kinds) or 'rental_agency' = any(c.kinds)
        order by c.name, o.branch_name nulls first, pe.name nulls first
    """, {"cur_person": cur_person})

    NONE = "（未設定）"
    opts = [NONE] + cand["label"].tolist()

    cur_label = NONE
    if cur_office:
        m = cand[(cand["office_id"] == cur_office)
                 & (cand["person_id"].fillna("") == cur_person)]
        if not m.empty:
            cur_label = m.iloc[0]["label"]

    st.caption("紹介元（この物件を持ってきてくれた業者）")

    # 自動登録がその業者について気づいたこと（re_offices.import_note）を読むだけで添える。
    # **持ち場は業者の側**で、ここは同じ値を見ているだけ。
    # 物件のメモに書き写すと、その1物件にだけ残り、直しても消えなくなる（2026-09-20 決定）。
    if cur_office:
        note = query("select import_note from re_offices where id = cast(:o as uuid)",
                     {"o": cur_office})
        if not note.empty and txt(note.iloc[0]["import_note"]):
            st.warning(txt(note.iloc[0]["import_note"]), icon=":material/flag:")
            st.caption("この業者についての申し送りです。取引先の画面で直すと消えます")

    c = st.columns([6, 1], vertical_alignment="bottom")
    sel = c[0].selectbox(
        "紹介元にする担当者", opts, index=opts.index(cur_label),
        key=f"src_{pid}", label_visibility="collapsed",
        help="この物件情報の出どころ。1つだけ。やりとりの記録が無い相手も選べます")
    if c[1].button("保存", key=f"src_save_{pid}", disabled=(sel == cur_label)):
        if sel == NONE:
            set_source(pid, None, None)
        else:
            hit = cand[cand["label"] == sel].iloc[0]
            set_source(pid, hit["office_id"],
                       hit["person_id"] if pd.notna(hit["person_id"]) else None)
        st.rerun()


def set_source(pid: str, office_id: str | None, person_id: str | None) -> None:
    """紹介元を差し替える。拠点と担当者は必ず一緒に動かす（片方だけ残すと食い違う）。"""
    execute("""
        update re_properties
           set source_office_id = cast(:o as uuid),
               source_person_id = cast(:p as uuid),
               updated_at = now()
         where id = cast(:id as uuid)
    """, {"o": office_id, "p": person_id, "id": pid})


@st.dialog("やりとりを記録する", width="large")
def add_interaction_dialog():
    """記録の入口。**ページの一番下ではなく、やりとりの見出しの横から開く。**

    以前はページの92%地点（9画面ぶん下）にあり、1件書くたびに過去ログを全部
    通り過ぎる必要があった。拠点カルテと同じ操作に揃えている。
    """
    render_add_interaction()


def _insert_interaction(office_id, kind_db, on, method, content, person_ids, amount,
                        result=None) -> None:
    """やりとり1件を、相手と物件につないで記録する。

    content は紐づく全物件に出る話、result はこの物件だけの話。どちらかは空でよい。
    """
    pid = str(prop["id"])
    iid = str(uuid.uuid4())
    execute("""
        insert into re_interactions (id, office_id, kind, occurred_on, method, content)
        values (cast(:id as uuid), cast(:oid as uuid), :k, :on, :method, :content)
    """, {"id": iid, "oid": office_id, "k": kind_db, "on": on,
          "method": method, "content": blank_to_none(content and content.strip())})
    for person_id in person_ids:
        execute("""
            insert into re_interaction_persons (id, interaction_id, person_id)
            values (cast(:id as uuid), cast(:iid as uuid), cast(:pid as uuid))
        """, {"id": str(uuid.uuid4()), "iid": iid, "pid": person_id})

    # content の写しを result に作らない。あとで内容を直したときに写しの側だけ
    # 古いまま残るため。
    execute("""
        insert into re_interaction_properties
          (id, interaction_id, property_id, property_name_raw, loanable_amount, result)
        values (cast(:id as uuid), cast(:iid as uuid), cast(:pid as uuid), :raw, :amt, :res)
    """, {"id": str(uuid.uuid4()), "iid": iid, "pid": pid,
          "raw": blank_to_none(txt(prop["name"])), "amt": amount,
          "res": blank_to_none(result and result.strip())})

    # 基本形は「紹介元＝やりとり先」。紹介元がまだ空なら、いま記録した相手を
    # そのまま紹介元にする。ここを自動にしないと、同じ業者を2か所へ手で入れる
    # ことになり、実際に食い違いが起きていた。
    # 既に紹介元が入っているときは触らない（問い合わせ先が増えただけかもしれない）。
    if kind_db == "sales_contact" and not txt(prop["source_office_id"]):
        set_source(pid, office_id, person_ids[0] if person_ids else None)


def _quick_add(office_id: str, kind_db: str, part: pd.DataFrame, persons: pd.DataFrame) -> None:
    """この相手とのやりとりを1件足す小窓。物件と拠点は決まっているので選ばせない。

    ほとんどの記録は「同じ相手との続き」なのに、右上の「＋ やりとりを記録」は
    会社・拠点から選び直すので手間が大きかった。新しい相手のときだけ右上を使う。
    担当者の初期値は、直近のやりとりの相手のうち現任の人。異動で誰も残らないときは、
    現任が1人ならその人にする。
    銀行は「この物件について」（result）に書く。物件の画面から書くのはこの物件の話で、
    銀行の画面の流れ（content）は支店全体の話や複数物件にまたがる話に使うため。
    そうした話は右上の「＋ やりとりを記録」から書く。
    """
    is_bank = kind_db == "bank_inquiry"
    pid = str(prop["id"])
    here = persons[(persons["office_id"] == office_id) & persons["name"].notna()]
    current = here[here["is_current"]]["name"].tolist()
    linked = part[part["相手記録"].astype(bool)]
    last = (str(linked.iloc[0]["担当者"]).split(" / ") if not linked.empty else [])
    default = [n for n in last if n in current]
    if not default and len(current) == 1:
        default = current
    seq = st.session_state.get(f"qseq_{pid}_{office_id}_{kind_db}", 0)
    k = lambda name: f"q{name}_{pid}_{office_id}_{kind_db}_{seq}"  # noqa: E731

    with st.popover("＋ 続きを記録", width="stretch"):
        with st.form(k("form"), border=False):
            c = st.columns(2)
            a_on = c[0].date_input("日付", value=datetime.date.today(), key=k("on"))
            a_method = c[1].selectbox("手段", METHODS, index=None, key=k("method"),
                                      placeholder="選ぶ（任意）")
            a_who = st.multiselect("担当者", current, default=default, key=k("who"))
            a_amt = (st.number_input("融資可能額（万円）", value=None, step=100.0,
                                     format="%.0f", key=k("amt"))
                     if is_bank else None)
            label = "この物件について" if is_bank else "内容"
            a_content = st.text_area(f"{label} *", height=110, key=k("con"))
            ok = st.form_submit_button("記録する", type="primary")
        if not ok:
            return
        if not a_content.strip():
            st.error(f"{label} を入力してください。")
            return
        person_ids = [str(here.loc[here["name"] == n, "id"].iloc[0]) for n in a_who]
        _insert_interaction(office_id, kind_db, a_on, a_method,
                            None if is_bank else a_content, person_ids, a_amt,
                            result=a_content if is_bank else None)
        st.session_state[f"qseq_{pid}_{office_id}_{kind_db}"] = seq + 1
        st.toast("記録しました。", icon=":material/check:")
        st.rerun()


def render_add_interaction():
    """この画面から、やりとり・打診を手で足す。

    会社・拠点・担当者もその場で作れるようにしてある。取引先を新規登録する画面が
    アプリのどこにも無く、未登録の相手については何も記録できなかったため。

    種別・会社・拠点の選択は **フォームの外** に置く。st.form の中の選択は
    送信するまで反映されないので、「会社を選ぶ→その会社の拠点が出る」が動かない。
    """
    pid = str(prop["id"])
    c = st.columns([2, 3, 3])
    label = c[0].selectbox("種別", [k[0] for k in ADD_KINDS], key=f"ak_{pid}")
    _, ckind, kind_db = next(k for k in ADD_KINDS if k[0] == label)

    comps = query("select c.id, c.name from re_companies c "
                  "where :ckind = any(c.kinds) order by c.name", {"ckind": ckind})
    # 「新しく登録する」は選択肢の**先頭**に置く。末尾だと会社が100件以上あって
    # スクロールしないと見えず、あることに気づけない。初期選択は先頭の会社にする。
    # キーに種別・会社を混ぜているのは、選択肢が総入れ替えになったときに
    # 前の選択が残っていると Streamlit が「選択肢に無い」で落ちるため。
    comp_opts = [NEW_ENTRY] + comps["name"].tolist()
    comp = c[1].selectbox("会社", comp_opts, index=min(1, len(comp_opts) - 1),
                          key=f"ac_{pid}_{ckind}")
    new_company = comp == NEW_ENTRY

    comp_id, office_id = None, None
    if new_company:
        c[2].caption("会社名・拠点名は下の欄に入れてください。")
    else:
        comp_id = str(comps.loc[comps["name"] == comp, "id"].iloc[0])
        offs = query("""
            select o.id, coalesce(o.branch_name, '（拠点名なし）') as label
            from re_offices o where o.company_id = cast(:cid as uuid)
            order by o.branch_name
        """, {"cid": comp_id})
        off_opts = [NEW_ENTRY] + offs["label"].tolist()
        off = c[2].selectbox("拠点・支店", off_opts, index=min(1, len(off_opts) - 1),
                             key=f"ao_{pid}_{comp_id}")
        if off != NEW_ENTRY:
            office_id = str(offs.loc[offs["label"] == off, "id"].iloc[0])

    # 担当者の候補は拠点が決まっているときだけ引ける。
    ppl = (query("""
            select id, name from re_persons
            where office_id = cast(:oid as uuid) and coalesce(is_current, true)
              and name is not null
            order by name
        """, {"oid": office_id}) if office_id else None)

    # 記録できたら入力欄を空に戻す。**キーごと作り替える**のが確実で、
    # session_state から消す方法では form の中の値が残った（実測）。
    # 空にするのは記録できたときだけ。入力漏れで弾かれたときに消えると書き直しになる。
    seq = st.session_state.get(f"aseq_{pid}", 0)
    k = lambda name: f"a{name}_{pid}_{seq}"  # noqa: E731

    with st.form(f"addix_{pid}", border=False):
        f_comp = f_branch = None
        if new_company:
            cc = st.columns(2)
            f_comp = cc[0].text_input("会社名 *", placeholder="例：〇〇不動産",
                                      key=k("cname"))
            f_branch = cc[1].text_input("拠点・支店名", placeholder="例：名古屋支店",
                                        key=k("bname"))
        elif office_id is None:
            f_branch = st.text_input("拠点・支店名", placeholder="例：名古屋支店",
                                     key=k("bname"), help=f"{comp} に新しい拠点を作ります")

        c = st.columns([2, 2, 4])
        a_on = c[0].date_input("日付", value=datetime.date.today(), key=k("on"))
        a_method = c[1].selectbox("手段", METHODS, index=None, key=k("method"),
                                  placeholder="選ぶ（任意）")
        if ppl is not None and not ppl.empty:
            # 拠点を切り替えると選択肢が総入れ替えになる。前の選択が残っていると
            # 「選択肢に無い値」で落ちるので、キーに拠点も混ぜる。
            a_who = c[2].multiselect("担当者", ppl["name"].tolist(),
                                     key=f"{k('who')}_{office_id}")
        else:
            a_who = []
            c[2].text_input("担当者", value="", disabled=True,
                            help="この拠点にはまだ担当者がいません。右の欄で登録できます")

        c = st.columns([4, 2])
        a_new_who = c[0].text_input("担当者を新しく登録", key=k("new"),
                                    placeholder="例：山田太郎、鈴木花子",
                                    help="「、」か「,」で区切ると複数登録します")
        # 融資可能額は銀行打診のときだけ。他の種別では書く場所が無い方が迷わない。
        a_amt = (c[1].number_input("融資可能額（万円）", value=None, step=100.0,
                                   format="%.0f", key=k("amt"))
                 if kind_db == "bank_inquiry" else None)

        a_content = st.text_area("内容 *", height=110, key=k("con"))
        ok = st.form_submit_button("記録する", type="primary")

    if not ok:
        return

    missing = ([] if a_content.strip() else ["内容"]) + \
              (["会社名"] if new_company and not (f_comp or "").strip() else [])
    if missing:
        st.error("　".join(missing) + " を入力してください。")
        return

    if new_company:
        cname = f_comp.strip()
        # 同じ会社が別の種別で既に居ることがある（売買と賃貸を兼ねる先が7社ある）。
        # 表記ゆれを吸収する re_name_key で見て、居たら二重登録せず種別を足す。
        dup = query("select id from re_companies where name_key = re_name_key(:n)",
                    {"n": cname})
        if dup.empty:
            comp_id = str(uuid.uuid4())
            execute("""
                insert into re_companies (id, name, name_key, kinds)
                values (cast(:id as uuid), :name, re_name_key(:name), array[:k])
            """, {"id": comp_id, "name": cname, "k": ckind})
        else:
            comp_id = str(dup.iloc[0]["id"])
            execute("""
                update re_companies set kinds = array_append(kinds, :k),
                       updated_at = now()
                 where id = cast(:id as uuid) and not (:k = any(kinds))
            """, {"id": comp_id, "k": ckind})
    if office_id is None:
        office_id = str(uuid.uuid4())
        execute("""
            insert into re_offices (id, company_id, branch_name)
            values (cast(:id as uuid), cast(:cid as uuid), :b)
        """, {"id": office_id, "cid": comp_id, "b": blank_to_none(f_branch)})

    # 選んだ担当者 ＋ 新しく入れた担当者。新しい人は re_persons に作る。
    # person_name_raw に文字列で置くこともできるが、それだと取引先カルテの
    # 担当者一覧に出てこず、次に選ぶこともできない。
    person_ids = ([str(ppl.loc[ppl["name"] == n, "id"].iloc[0]) for n in a_who]
                  if a_who else [])
    for nm in re.split(r"[、,]", a_new_who or ""):
        nm = nm.strip()
        if not nm:
            continue
        # 同じ拠点に同名が既に居たら作らない。名前を打ち直して記録するたびに
        # 同じ人が増えていくのを防ぐ。
        same = (ppl.loc[ppl["name"] == nm, "id"] if ppl is not None
                else pd.Series(dtype=object))
        if len(same):
            person_ids.append(str(same.iloc[0]))
            continue
        new_pid = str(uuid.uuid4())
        execute("""
            insert into re_persons (id, office_id, name)
            values (cast(:id as uuid), cast(:oid as uuid), :n)
        """, {"id": new_pid, "oid": office_id, "n": nm})
        person_ids.append(new_pid)
    person_ids = list(dict.fromkeys(person_ids))   # 選択と入力で重複したら1つに
    _insert_interaction(office_id, kind_db, a_on, a_method, a_content, person_ids, a_amt)

    st.session_state[f"aseq_{pid}"] = seq + 1   # 入力欄を作り直して空に戻す
    st.rerun()


def _rows_by_office(src: pd.DataFrame) -> pd.DataFrame:
    """銀行打診・賃貸ヒアリングのやりとり（1件1行）を、支店（拠点）ごとに1行へまとめる。

    src は日付の新しい順に並んでいる前提（render_interactions の SQL の order by）。
    - 担当者：その支店でやりとりした人を、新しいやりとりに出てきた順に重複なく並べる
      （後任・前任が両方出る。例「前田、谷口 航一」）
    - 最終接触：いちばん新しい日付
    - 融資可能額：値が入っているうち、いちばん新しいもの
    支店の並びは、最終接触の新しい順（src の並びのまま最初に出た順）。
    """
    out = []
    for oid, g in src.groupby("office_id", sort=False):
        names = []
        for s in g["担当者"]:
            for n in str(s).split(" / "):
                n = n.strip()
                if n and n not in names:
                    names.append(n)
        dates = [d for d in g["日付"] if str(d).strip()]
        amts = g["融資可能額"].dropna()
        out.append({"office_id": oid,
                    "会社": g["会社"].iloc[0], "拠点": g["拠点"].iloc[0],
                    "担当者": "、".join(names),
                    "最終接触": dates[0] if dates else "",
                    "件数": len(g),
                    "融資可能額": amts.iloc[0] if len(amts) else None})
    return pd.DataFrame(out)


def render_interactions():
    """この物件に関わっている業者。売買仲介（紹介元こみ）→ 銀行・賃貸 → 追加 の順。"""
    c = st.columns([5, 1.6], vertical_alignment="bottom")
    c[0].markdown("#### 業者とのやりとり")
    if c[1].button("＋ やりとりを記録", key=f"addix_{prop['id']}", width="stretch"):
        add_interaction_dialog()
    # 担当者は1回の接触に複数人いることがあるので ' / ' で連ねる。
    # 名寄せできなかった相手は person_name_raw に原文が残っているのでそれを使う。
    hist = query("""
        select i.kind, o.id as office_id, i.id as interaction_id,
               i.occurred_on as 日付, i.method as 手段,
               c.name as 会社, o.branch_name as 拠点,
               coalesce(
                 (select string_agg(coalesce(p.name, ipe.person_name_raw), ' / ')
                    from re_interaction_persons ipe
                    left join re_persons p on p.id = ipe.person_id
                   where ipe.interaction_id = i.id),
                 -- 銀行打診は元Excelが「支店単位」の記録で、誰と話したかまで残っていない。
                 -- 接触に紐づく人がいないときは、その支店の現任担当者で代える。
                 (select string_agg(pe.name, ' / ')
                    from re_persons pe
                   where pe.office_id = i.office_id
                     and coalesce(pe.is_current, true))
               ) as 担当者,
               exists (select 1 from re_interaction_persons ipe
                        where ipe.interaction_id = i.id) as 相手記録,
               ip.loanable_amount as 融資可能額,
               ip.id as ip_id,
               i.content as 内容共通, ip.result as 物件結果,
               (select string_agg(coalesce(pr.name, x.property_name_raw), '・')
                  from re_interaction_properties x
                  left join re_properties pr on pr.id = x.property_id
                 where x.interaction_id = i.id and x.id <> ip.id) as 他物件
        from re_interaction_properties ip
        join re_interactions i on i.id = ip.interaction_id
        join re_offices o on o.id = i.office_id
        join re_companies c on c.id = o.company_id
        where ip.property_id = :pid
        order by i.occurred_on desc nulls last
    """, {"pid": str(prop["id"])})

    # 値のない欄をそのまま渡すと Streamlit が "None" という文字を描いてしまう（実際に出ていた）。
    # 日付は文字列にして、無い日付は空欄として見せる。
    if not hist.empty:
        hist["日付"] = (pd.to_datetime(hist["日付"], errors="coerce")
                        .dt.strftime("%Y-%m-%d").fillna(""))
        hist["融資可能額"] = pd.to_numeric(hist["融資可能額"], errors="coerce")
        for col in ["会社", "拠点", "担当者", "内容共通", "物件結果", "他物件", "手段"]:
            hist[col] = hist[col].fillna("").astype(str)

    # 種別ごとに見たいものが違う。
    # - 銀行打診：どの銀行のどの支店の誰が何と言ったか。会社名（銀行名）まで要る
    # - 賃貸ヒアリング：会社も出す（2026-11-29 土井さん）。拠点名に入っているのは
    #   「ミニミニFC松阪店」のようなフランチャイズのブランド名で、運営している会社は別
    #   （東海不動産など）。直営の店は「松阪支店」だけになり、会社が分からなかった
    # 「内容」は表に入れない。st.dataframe は1セル1行しか描けず、賃貸ヒアリングは
    # 700〜1100字あって畳まれてしまうため、表の下に全文で出す（_content_blocks）。
    # 3つめは「相手先の種別」。行を選んだときに、どの取引先画面へ飛ぶかを決める。
    groups = [("bank_inquiry", "銀行打診",
               ["会社", "拠点", "担当者", "最終接触", "件数", "融資可能額"], "bank"),
              ("rental_hearing", "賃貸ヒアリング",
               ["会社", "拠点", "担当者", "最終接触", "件数"], "rental_agency")]

    WIDTH = {"日付": 100, "会社": 200, "拠点": 200, "担当者": 220, "融資可能額": 120,
             "最終接触": 100, "件数": 60}

    render_sales_brokers(hist[hist["kind"] == "sales_contact"])

    shown_any = False
    for kind, label, cols, ckind in groups:
        src = hist[hist["kind"] == kind]
        if src.empty:
            continue
        # 表の行の単位。支店（拠点）ごとに1行にまとめる（銀行打診 2026-11-27、
        # 賃貸ヒアリング 2026-11-29 土井さん）。やりとり1件＝1行だと、同じ相手との
        # やりとりが積み重なるたびに「拠点・担当者」が同じ行が並ぶだけで、見分けがつかなかった。
        # 行を選んで飛ぶ先も支店なので、支店単位で揃える。やりとりの本文は表の下に1件ずつ出る。
        tbl = _rows_by_office(src)
        # 1件も値がない列は出さない。融資可能額は現状139件すべて空で、
        # 空の列があるだけで表が読みにくくなる。値が入れば自動でまた出る。
        # notna は数値列（NaN）用、空文字判定は文字列列用。両方見ないと取りこぼす
        vis = [c for c in cols
               if tbl[c].notna().any()
               and (tbl[c].astype(str).str.strip() != "").any()]
        table = tbl[vis + ["office_id"]].reset_index(drop=True)
        shown_any = True
        n_party = src["office_id"].nunique()
        st.markdown(f"###### {label}")
        st.caption(f"相手先 {n_party} 件・やりとり {len(src)} 件"
                  "　—　行を選ぶと相手先の担当者を直せます")
        conf = {c: (money(c) if c == "融資可能額"
                    else st.column_config.NumberColumn(c, width=WIDTH[c], format="%d 件")
                    if c == "件数"
                    else st.column_config.TextColumn(c, width=WIDTH[c])) for c in vis}
        conf["office_id"] = None  # 飛び先を持たせるだけの列。画面には出さない
        ev = st.dataframe(table, width="stretch", hide_index=True, column_config=conf,
                          on_select="rerun", selection_mode="single-row",
                          key=f"hist_{kind}_{prop['id']}")
        rows = ev.selection.rows
        if rows:
            # 戻り先を渡しておくと、直したあと「← 物件詳細に戻る」で帰ってこられる
            goto_office_edit(table.iloc[rows[0]]["office_id"], ckind, str(prop["id"]))
        _content_blocks(src)

    if not shown_any:
        st.caption("銀行打診・賃貸ヒアリングの記録はまだありません。")

    # 元Excelの原文（構造化前）。参照用に畳んでおく。
    if txt(prop["bank_inquiry_result"]):
        with st.expander("銀行打診結果の原文（元Excel）"):
            st.write(prop["bank_inquiry_result"])


def render_edit_form():
    """全入力項目を1つのフォームにまとめ、1回のUPDATEで保存する。

    並びは元Excel「■RC一般 V2」の列順に合わせる：
      B返信日付 C所在地 D物件名 → X返信手段 Y問合せ媒体 AA入力メモ
      → AB EV AC浄化槽 AD無料NET/CATV AEハザード AF入居数 AG戸数 AH駐車場 AI敷地外駐車場
      → AL建築日 AM販売価格 AR指値後価格 AU路価実 AW固税実
      → AX土地面積 AY用途地域 AZ用途地域係数 BA土地形状係数 BC延床面積
      → BD満室年収 BE現況年収 BH EV費等の追加
    """
    st.markdown("#### 物件情報")
    structures = query("select structure from re_structure_types order by sort_order"
                       )["structure"].tolist()
    # 入手経路の選択肢は re_inquiry_channels が持つ。増やすときはあの表に行を足す。
    channels = query("select name, description from re_inquiry_channels order by sort_order")

    # **もともとは st.form（まとめて送信）だった。** 2026-09-20 に、保存ボタンの振る舞いを
    # 全画面で揃えるため form をやめた（form は送信するまで入力値が分からず、
    # 「変えたときだけ押せる」にできない）。欄を移るたびに画面を作り直す。
    # 手元の実測で1回0.2〜0.3秒。**遅く感じたら form に戻してよい**：
    # `with st.expander(...), st.form(key=f"edit_{prop['id']}"):` に戻し、
    # 保存ボタンを st.form_submit_button("物件情報を保存", type="primary") にして、
    # 下の changed 判定を消すだけ（コミット 7c0cc1e の1つ前が form の状態）。
    with st.expander("物件情報を直す", expanded=True):
        # B / C / D ＋ X / Y
        c = st.columns([2, 3, 3, 2, 2])
        # 元Excelの列名は「返信日付」だが、実態はこのDBに登録した日付なので画面上は「登録日付」
        f_reply = c[0].date_input("登録日付", day(prop["reply_date"]))
        f_addr = c[1].text_input("所在地", txt(prop["address"]))
        f_name = c[2].text_input("物件名", txt(prop["name"]))
        f_contact = c[3].text_input("返信手段", txt(prop["contact_method"]))
        cur_ch = txt(prop["inquiry_channel"])
        ch_opts = channels["name"].tolist()
        f_channel = c[4].selectbox(
            "入手経路", ch_opts, index=ch_opts.index(cur_ch) if cur_ch in ch_opts else None,
            placeholder="選ぶ（任意）",
            help="この物件の情報をどこで知ったか（元Excelの「問合せ媒体」）。\n\n" + "\n".join(
                f"- {r['name']}：{r['description']}" for _, r in channels.iterrows()))

        # AA 入力メモ ＋ 版のラベル
        c = st.columns([3, 2])
        f_input_memo = c[0].text_input(
            "入力メモ", txt(prop["input_memo"]),
            help="この物件の値を入れるときの覚書。満室年収の計算根拠、"
                 "エレベーターの有無が不明、など。自動登録の記録はここには入れない")
        f_label = c[1].text_input("版のラベル", txt(prop["scenario_label"]),
                                  help="例：サブリース解除後／2025年版／現地確認反映")

        # AB〜AI 設備・状況
        c = st.columns(8)

        def pick(col, column, label, help=None):
            """あり・なしの欄。**選択肢に無い値でも今の値を選択肢に足して見せる。**

            勝手に空欄へ倒すと、開いただけで「変更あり」になり、気づかず保存すると
            値が消える（GASが「無」と書いた物件で実際に起きた。2026-09-20）。
            「あり」は費用の追加に効くので青で目立たせる。
            """
            v = txt(prop[column])
            opts = ARINASHI if v in ARINASHI else ARINASHI + [v]
            return marked(col, prop, column, st.selectbox, label, blue=True,
                          options=opts, index=opts.index(v), help=help)

        f_ev = pick(c[0], "has_elevator", "EV")
        f_septic = pick(c[1], "has_septic_tank", "浄化槽")
        f_net = pick(c[2], "free_internet", "無料NET/CATV",
                     help="元Excel AD列。ケーブルテレビ・インターネットの無料提供")
        f_occ = marked(c[3], prop, "occupied_units", st.number_input, "入居数",
                       value=num(prop["occupied_units"]),
                       step=1.0, format="%.0f")
        f_total = marked(c[4], prop, "total_units", st.number_input, "戸数",
                         value=num(prop["total_units"]),
                         step=1.0, format="%.0f")
        # 駐車場の必要数は間取りで戸数の100〜300%に変わるので、戸数と駐車場の間に置く
        f_plan = marked(c[5], prop, "floor_plan", st.text_input, "間取り",
                        value=txt(prop["floor_plan"]), placeholder="2LDK／1K")
        f_park = marked(c[6], prop, "parking_spaces", st.number_input, "駐車場",
                        value=num(prop["parking_spaces"]),
                        step=1.0, format="%.0f")
        f_expark = pick(c[7], "external_parking", "敷地外駐車場")

        # AL / AM / AR / AU / AW ＋ 構造
        # 金額・面積・年収は整数で表示する（format は見た目だけを変え、値は保持される）。
        # 路価実は小数第1位まで。係数は %（100倍）で入力してもらい、保存時に戻す。
        c = st.columns(6)
        cur_st = txt(prop["structure"])
        # 構造も同じ。マスターに無い値でも、今の値をそのまま見せる（勝手に倒さない）
        st_opts = structures if cur_st in structures else structures + [cur_st]
        f_struct = marked(c[0], prop, "structure", st.selectbox, "構造",
                          options=st_opts, index=st_opts.index(cur_st))
        f_built = marked(c[1], prop, "built_date", st.date_input, "建築日", value=day(prop["built_date"]),
                         min_value=datetime.date(1950, 1, 1))
        f_price = marked(c[2], prop, "purchase_price", st.number_input, "販売価格(万円)",
                         value=num(prop["purchase_price"]),
                         step=10.0, format="%.0f")
        f_nego = marked(c[3], prop, "negotiated_price", st.number_input, "指値後物件価格(万円)",
                        value=num(prop["negotiated_price"]),
                        step=10.0, format="%.0f")
        # 路線価がない地域は空欄が正しいので、印を付けたら色を消す。計算は空欄と同じ（1.0）
        no_road_key = f"no_road_{prop['id']}_{prop['no_road_price']}"
        no_road = st.session_state.get(no_road_key, bool(prop["no_road_price"]))
        f_road = marked(c[4], prop, "road_price_actual", st.number_input, "路価実", filled=no_road,
                        value=num(prop["road_price_actual"]),
                        step=0.1, format="%.1f", help="空欄なら 1.0 として計算")
        f_no_road = c[4].checkbox("路線価なし", value=bool(prop["no_road_price"]), key=no_road_key)
        f_tax = marked(c[5], prop, "property_tax", st.number_input, "固税実(万円)",
                       value=num(prop["property_tax"]),
                       step=1.0, format="%.0f",
                       help="空欄なら建物評価から自動で仮計算")

        # AX / AY / AZ / BA / BC
        c = st.columns(5)
        f_land = marked(c[0], prop, "land_area", st.number_input, "土地面積(㎡)",
                        value=num(prop["land_area"]),
                        step=1.0, format="%.0f")
        f_zoning = marked(c[1], prop, "zoning", st.text_input, "用途地域", value=txt(prop["zoning"]))
        zc, sc = num(prop["zone_coef"]), num(prop["shape_coef"])
        f_zcoef_pct = marked(c[2], prop, "zone_coef", st.number_input, "用途地域係数(%)",
                             value=None if zc is None else round(zc * 100),
                             step=5, format="%d",
                             help="商業110 近商105 住居100 準工80 工業70")
        f_scoef_pct = marked(c[3], prop, "shape_coef", st.number_input, "土地形状係数(%)",
                             value=None if sc is None else round(sc * 100),
                             step=5, format="%d")
        f_floor = marked(c[4], prop, "floor_area", st.number_input, "延床面積(㎡)",
                         value=num(prop["floor_area"]),
                         step=1.0, format="%.0f")

        # BD / BE / BH ＋ 計算の前提
        c = st.columns(5)
        f_full = marked(c[0], prop, "full_income", st.number_input, "満室年収(万円)",
                        value=num(prop["full_income"]),
                        step=1.0, format="%.0f")
        f_curr = marked(c[1], prop, "current_income", st.number_input, "現況年収(万円)",
                        value=num(prop["current_income"]),
                        step=1.0, format="%.0f")
        f_extra = c[2].number_input("EV費等の追加(万円)", value=num(prop["extra_cost"]),
                                    step=1.0, format="%.0f",
                                    help="CATV・インターネット・浄化槽の維持費などの年額")

        f_rate = rate_input(c[3], "edit_rate")
        f_life = clearable_number(
            c[4], "耐用年数の上書き(年)", num(prop["legal_useful_life"]), "edit_life",
            step=1.0, format="%.0f",
            help=f"通常は空欄。空欄なら構造から自動で {prop['useful_life']:.0f} 年")

        after = {
            "reply_date": f_reply, "address": blank_to_none(f_addr),
            "name": blank_to_none(f_name),
            "contact_method": blank_to_none(f_contact),
            "inquiry_channel": blank_to_none(f_channel),
            "has_elevator": blank_to_none(f_ev), "has_septic_tank": blank_to_none(f_septic),
            "free_internet": blank_to_none(f_net),
            "occupied_units": f_occ, "total_units": f_total,
            "parking_spaces": f_park, "external_parking": blank_to_none(f_expark),
            "structure": f_struct, "built_date": f_built,
            "purchase_price": f_price, "negotiated_price": f_nego,
            "road_price_actual": f_road, "no_road_price": f_no_road, "property_tax": f_tax,
            "land_area": f_land, "zoning": blank_to_none(f_zoning),
            "zone_coef": None if f_zcoef_pct is None else f_zcoef_pct / 100,
            "shape_coef": None if f_scoef_pct is None else f_scoef_pct / 100,
            "floor_area": f_floor,
            "full_income": f_full, "current_income": f_curr, "extra_cost": f_extra,
            "bank_offered_rate": f_rate, "legal_useful_life": f_life,
            "scenario_label": blank_to_none(f_label),
            "input_memo": blank_to_none(f_input_memo),
            "floor_plan": blank_to_none(f_plan),
        }

        def same(k, v):
            """DBの今の値と、入力された値を比べる。型と丸めのゆれを吸収する。"""
            cur = prop[k] if k in prop else None
            if k == "no_road_price":
                return bool(cur) == v
            if k in ("zone_coef", "shape_coef", "bank_offered_rate"):
                # 画面は%（100倍）で入力する。往復で出る微小な誤差は同じ扱いにする
                a, b = num(cur), v
                return (a is None and b is None) or (
                    a is not None and b is not None and abs(a - b) < 1e-9)
            if isinstance(v, (int, float)) or (v is None and pd.api.types.is_number(cur)):
                a, b = num(cur), (None if v is None else float(v))
                return (a is None and b is None) or (a is not None and b is not None and a == b)
            if k in ("reply_date", "built_date"):
                return day(cur) == v
            return txt(cur) == ("" if v is None else str(v))

        changed = [k for k, v in after.items() if not same(k, v)]
        saved = st.button(f"物件情報を保存（{len(changed)} 項目）", type="primary",
                          key=f"edit_save_{prop['id']}", disabled=not changed)

    if saved:
        execute(UPDATE_SQL, {
            "id": str(prop["id"]),
            "reply_date": f_reply, "address": blank_to_none(f_addr),
            "name": blank_to_none(f_name),
            "contact_method": blank_to_none(f_contact),
            "inquiry_channel": blank_to_none(f_channel),
            "has_elevator": blank_to_none(f_ev), "has_septic_tank": blank_to_none(f_septic),
            "free_internet": blank_to_none(f_net),
            "occupied_units": f_occ, "total_units": f_total,
            "parking_spaces": f_park, "external_parking": blank_to_none(f_expark),
            "structure": f_struct, "built_date": f_built,
            "purchase_price": f_price, "negotiated_price": f_nego,
            "road_price_actual": f_road, "no_road_price": f_no_road, "property_tax": f_tax,
            "land_area": f_land, "zoning": blank_to_none(f_zoning),
            # 係数は画面では%で入力してもらうので、保存時に100で割って元に戻す
            "zone_coef": None if f_zcoef_pct is None else f_zcoef_pct / 100,
            "shape_coef": None if f_scoef_pct is None else f_scoef_pct / 100,
            "floor_area": f_floor,
            "full_income": f_full, "current_income": f_curr, "extra_cost": f_extra,
            "bank_offered_rate": f_rate, "legal_useful_life": f_life,
            "scenario_label": blank_to_none(f_label),
            "input_memo": blank_to_none(f_input_memo),
            "floor_plan": blank_to_none(f_plan),
        })
        st.toast("保存しました。", icon=":material/check:")
        st.rerun()

    if txt(prop["name_raw"]) and prop["name_raw"] != prop["name"]:
        st.caption(f"元Excelの物件名：{prop['name_raw']}")


def render_versions():
    st.caption("同じ物件の前提違い・時点違いを横に並べています。")
    cmp = query("""
        select "版", "元excel行", "販売価格", "指値後価格", "満室利回",
               "積算比率", "実質cf", "cf基準", "登録日付"
        from re_properties_v
        where "物件グループ" = :gid
        order by "元excel行"
    """, {"gid": str(prop["group_id"])})
    cmp_styled = cmp.style.set_properties(
        subset=["満室利回", "積算比率", "実質cf", "cf基準"],
        **{"background-color": CALC_BG})
    st.dataframe(cmp_styled, width="stretch", hide_index=True,
                column_config={
                    "販売価格": money("販売価格"),
                    "指値後価格": money("指値後価格"),
                    "満室利回": ratio("満室利回り"),
                    "積算比率": ratio("積算比率"),
                    "実質cf": money("実質CF"),
                    "cf基準": st.column_config.TextColumn("CF基準"),
                })


# ── 描画 ────────────────────────────────────────────────────
OFFER_COLS = ["提出日", "買付額", "指値率", "支払方法", "必要融資額", "銀行", "送り先",
              "担当者", "有効期限", "状況", "状況の日", "返事"]


def offer_table_config(cols) -> dict:
    """買付の表の列の見せ方。物件詳細と買付一覧で共通にする。"""
    conf = {
        "買付額": money("買付額"), "販売価格": money("販売価格"),
        "必要融資額": money("必要融資額"),
        "指値率": st.column_config.NumberColumn("指値率", format="%.1f%%"),
        "残り日数": st.column_config.NumberColumn("残り日数", format="%d 日"),
        "返事": st.column_config.TextColumn("返事", width="large"),
        "メモ": st.column_config.TextColumn("メモ", width="large"),
    }
    return {k: v for k, v in conf.items() if k in cols}


def render_offers():
    """この物件に出した買付（re_offers）。記録はAIが入れるので、ここは読むだけ。

    1件も出していない物件では何も出さない（ほとんどの物件が該当し、空の見出しが邪魔になるため）。
    """
    df = query('select * from re_offers_v where property_id = :pid order by "提出日" desc',
               {"pid": str(prop["id"])})
    if df.empty:
        return
    st.markdown("#### 出した買付")
    for c in ("提出日", "有効期限", "状況の日"):
        df[c] = pd.to_datetime(df[c], errors="coerce").dt.strftime("%Y-%m-%d").fillna("")
    for c in ("銀行", "送り先", "担当者", "返事"):
        df[c] = df[c].fillna("").astype(str)
    # 1件も値がない列は出さない（必要融資額・返事などは空のことが多い）
    vis = [c for c in OFFER_COLS
           if df[c].notna().any() and (df[c].astype(str).str.strip() != "").any()]
    st.dataframe(df[vis], width="stretch", hide_index=True,
                 column_config=offer_table_config(vis))
    st.caption("記録・状況の更新は AI に伝えて行います。一覧はサイドバーの「出した買付」")


def render_main():
    ar, row, bank_rate = render_summary()
    render_memo()
    render_offers()
    render_interactions()
    render_edit_form()
    # 計算値の内訳は、ふだんは見ない。物件情報のさらに下に畳んで置く
    render_calc_detail(ar, row, bank_rate)


# 版が1つだけならタブを出さず、まるごと1画面にする。
if len(versions) > 1:
    main_tab, ver_tab = st.tabs(["この版", "版の比較"])
    with main_tab:
        render_main()
    with ver_tab:
        render_versions()
else:
    render_main()
