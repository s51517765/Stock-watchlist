import datetime
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, get_object_or_404, redirect
from .models import (
    Stock,
    Holiday,
    AppSetting,
    PriceHistory,
    ScoreSetting,
    DailyMarketSnapshot,
)
from .utils import (
    fetch_yahoo_chart,
    calculate_indicators,
    refresh_stock_data,
    calculate_stock_score,
    get_score_css_class,
    get_sigma_inline_style,
    calculate_expected_dividend,
    _to_decimal,
)
from .forms import ScoreSettingForm
from django.db.models import Q
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.urls import reverse
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
import csv
from urllib.parse import quote
import json
from django.utils import timezone
import os


@login_required
def stock_list(request):
    """銘柄一覧画面"""
    sort_key = request.GET.get("sort", "code")
    order = request.GET.get("order", "asc")  # デフォルトは昇順
    has_pos = request.GET.get("has_pos", "")
    if has_pos not in ("1", "2"):
        has_pos = ""

    if sort_key == "code":
        field = "code"
    elif sort_key == "yield":
        field = "dividend_yield"
    elif sort_key == "bb":
        field = "bollinger_band_position"
    else:
        sort_key = "code"
        field = "code"

    order_field = f"-{field}" if order == "desc" else field

    pos_condition = (
        Q(position__isnull=False) & ~Q(position="") & ~Q(position="-")
        | Q(position_nisa__gt=0)
        | Q(position_matsui__gt=0)
        | Q(position_sbi__gt=0)
        | Q(position_monex__gt=0)
        | Q(position_other__gt=0)
    )

    queryset = Stock.objects.all()
    if has_pos == "1":
        queryset = queryset.filter(pos_condition).distinct()
    elif has_pos == "2":
        queryset = queryset.exclude(pos_condition).distinct()

    stocks = list(queryset.order_by(order_field, "code"))

    setting = ScoreSetting.get_solo()
    for stock in stocks:
        stock.score_class = get_score_css_class(stock.evaluation_score, setting)
        stock.sigma_style = get_sigma_inline_style(
            stock.bollinger_band_position, setting
        )

    next_order = "desc" if order == "asc" else "asc"

    context = {
        "stocks": stocks,
        "setting": setting,
        "current_sort": sort_key,
        "current_order": order,
        "next_order": next_order,
        "has_pos": has_pos,
    }
    return render(request, "stocks/stock_list.html", context)


@login_required
def stock_create(request, key_id=None):
    """新規登録画面"""
    if request.method == "POST":
        code = request.POST.get("code", "").strip().upper()
        name = request.POST.get("name", "").strip()

        # すでに同じ code が登録されている場合は登録せずフォームに戻す
        if code and Stock.objects.filter(code=code).exists():
            messages.error(
                request,
                f"銘柄コード【{code}】{Stock.objects.filter(code=code).first().name} はすでに登録されています。",
            )
            context = {
                "form_data": request.POST,
            }
            return render(request, "stocks/stock_form.html", context)

        fetched_name, price_list = fetch_yahoo_chart(code)
        if not name:
            name = fetched_name or code

        payout_ratio = request.POST.get("dividend_payout_ratio")
        payout_ratio = int(payout_ratio) if payout_ratio else None

        # 権利月の取得（チェックされた月をリストで取得し、"/" で結合）
        kenri_list = request.POST.getlist("kenri_tsuki")
        kenri_tsuki_str = "/".join(kenri_list) if kenri_list else ""

        # ポジションの取得（チェックされたポジションをリストで取得し、"/" で結合）
        selected_positions = request.POST.getlist("position")
        position = "/".join(selected_positions) if selected_positions else "-"

        # 見込み配当の計算
        dividend_amount_raw = request.POST.get("dividend_amount")
        dividend_amount = float(dividend_amount_raw) if dividend_amount_raw else None
        nisa, tokutei = _get_total_shares_from_post(request.POST)
        expected_dividend = calculate_expected_dividend(nisa, tokutei, dividend_amount)

        stock, created = Stock.objects.update_or_create(
            code=code,
            defaults={
                "name": name,
                "dividend_amount": dividend_amount,
                "position": position,
                "position_nisa": _parse_int(request.POST.get("position_nisa")) or None,
                "position_matsui": _parse_int(request.POST.get("position_matsui"))
                or None,
                "position_sbi": _parse_int(request.POST.get("position_sbi")) or None,
                "position_monex": _parse_int(request.POST.get("position_monex"))
                or None,
                "position_other": _parse_int(request.POST.get("position_other"))
                or None,
                "avg_price_nisa": _to_decimal(request.POST.get("avg_price_nisa")),
                "avg_price_matsui": _to_decimal(request.POST.get("avg_price_matsui")),
                "avg_price_sbi": _to_decimal(request.POST.get("avg_price_sbi")),
                "avg_price_monex": _to_decimal(request.POST.get("avg_price_monex")),
                "avg_price_other": _to_decimal(request.POST.get("avg_price_other")),
                "expected_dividend": expected_dividend,
                "target_price": request.POST.get("target_price") or None,
                "consecutive_dividend_increases": request.POST.get(
                    "consecutive_dividend_increases", "-"
                ),
                "business_performance": request.POST.get("business_performance", "-"),
                "dividend_policy": request.POST.get("dividend_policy", "-"),
                "dividend_payout_ratio": payout_ratio,
                "kenri_tsuki": kenri_tsuki_str,
                "yuutai": request.POST.get("yuutai", ""),
                "memo": request.POST.get("memo", ""),
                "updated_at": datetime.datetime.now(),
            },
        )

        if price_list:
            recent_prices = price_list[-75:]
            for item in recent_prices:
                PriceHistory.objects.update_or_create(
                    stock=stock,
                    date=item["date"],
                    defaults={"close_price": item["close"]},
                )
            calculate_indicators(stock)

        return redirect("stock_list")

    context = {
        "months": list(range(1, 13)),
        "selected_months": [],
    }
    return render(request, "stocks/stock_form.html", context)


@login_required
def stock_edit(request, code):
    """銘柄編集画面"""
    stock = get_object_or_404(Stock, code=code)
    return_url = _get_safe_return_url(request)

    # 既存の権利月文字列を分解してリスト化（例: "3/9" -> ['3', '9']）
    selected_months = stock.kenri_tsuki.split("/") if stock.kenri_tsuki else []

    # 既存のポジション文字列を分解してリスト化（例: "NISA/SBI" -> ['NISA', 'SBI']）
    selected_positions = (
        stock.position.split("/") if stock.position and stock.position != "-" else []
    )

    if request.method == "POST":
        stock.name = request.POST.get("name", "").strip()
        selected_positions_post = request.POST.getlist("position")

        # ポジション
        stock.position = (
            "/".join(selected_positions_post) if selected_positions_post else "-"
        )

        # ファンダ、配当
        dividend_amount_raw = _to_decimal(request.POST.get("dividend_amount"))
        stock.dividend_amount = dividend_amount_raw if dividend_amount_raw else None
        stock.target_price = request.POST.get("target_price") or None

        stock.consecutive_dividend_increases = request.POST.get(
            "consecutive_dividend_increases", "-"
        )
        stock.business_performance = request.POST.get("business_performance", "-")
        stock.dividend_policy = request.POST.get("dividend_policy", "-")

        payout_ratio = request.POST.get("dividend_payout_ratio")
        stock.dividend_payout_ratio = int(payout_ratio) if payout_ratio else None

        # 配当見込み
        stock.position_nisa = _parse_int(request.POST.get("position_nisa")) or None
        stock.position_matsui = _parse_int(request.POST.get("position_matsui")) or None
        stock.position_sbi = _parse_int(request.POST.get("position_sbi")) or None
        stock.position_monex = _parse_int(request.POST.get("position_monex")) or None
        stock.position_other = _parse_int(request.POST.get("position_other")) or None

        stock.avg_price_nisa = _to_decimal(request.POST.get("avg_price_nisa"))
        stock.avg_price_matsui = _to_decimal(request.POST.get("avg_price_matsui"))
        stock.avg_price_sbi = _to_decimal(request.POST.get("avg_price_sbi"))
        stock.avg_price_monex = _to_decimal(request.POST.get("avg_price_monex"))
        stock.avg_price_other = _to_decimal(request.POST.get("avg_price_other"))

        tokutei = (
            (stock.position_matsui or 0)
            + (stock.position_sbi or 0)
            + (stock.position_monex or 0)
            + (stock.position_other or 0)
        )
        stock.expected_dividend = calculate_expected_dividend(
            (stock.position_nisa or 0), tokutei, stock.dividend_amount
        )

        # 権利月の更新
        kenri_list = request.POST.getlist("kenri_tsuki")
        stock.kenri_tsuki = "/".join(kenri_list) if kenri_list else ""

        stock.yuutai = request.POST.get("yuutai", "")
        stock.memo = request.POST.get("memo", "")

        stock.updated_at = datetime.datetime.now()

        stock.updated_at = datetime.datetime.now()
        stock.save()
        return redirect(return_url)
    else:
        calculate_indicators(stock)

    account_defs = [
        ("nisa", "NISA", stock.position_nisa, stock.avg_price_nisa),
        ("matsui", "松井", stock.position_matsui, stock.avg_price_matsui),
        ("sbi", "SBI", stock.position_sbi, stock.avg_price_sbi),
        ("monex", "マネックス", stock.position_monex, stock.avg_price_monex),
        ("other", "その他", stock.position_other, stock.avg_price_other),
    ]

    account_pnls = []
    total_pnl = Decimal("0")
    has_any_pnl = False

    for key, label, shares, avg_price in account_defs:
        info = _calc_account_pnl(shares, avg_price, stock.current_price)
        info["key"] = key
        info["label"] = label
        account_pnls.append(info)
        if info["pnl"] is not None:
            total_pnl += info["pnl"]
            has_any_pnl = True

    total_status = None
    if has_any_pnl:
        if total_pnl > 0:
            total_status = "plus"
        elif total_pnl < 0:
            total_status = "minus"
        else:
            total_status = "zero"

    context = {
        "stock": stock,
        "months": list(range(1, 13)),
        "selected_months": selected_months,
        "selected_positions": selected_positions,
        "account_pnls": account_pnls,
        "total_pnl": total_pnl if has_any_pnl else None,
        "total_status": total_status,
        "return_url": return_url,
    }
    return render(request, "stocks/stock_form.html", context)


@login_required
def stock_update(request, code):
    """指定した銘柄の株価データをAPIから再取得して更新する（単体更新）"""
    stock = get_object_or_404(Stock, code=code)

    if not refresh_stock_data(stock, history_limit=75):
        print(f"警告: {stock.code} のデータ取得に失敗したため更新をスキップしました。")

    return redirect("stock_list")


@login_required
def stock_delete(request, code):
    """指定した銘柄を削除する"""
    stock = get_object_or_404(Stock, code=code)
    stock.delete()
    return redirect("stock_list")


@login_required
def score_settings(request):
    setting = ScoreSetting.get_solo()

    if request.method == "POST":
        form = ScoreSettingForm(request.POST, instance=setting)
        if form.is_valid():
            setting = form.save()

            # 全銘柄のスコアを再計算して一括更新
            stocks = list(Stock.objects.all())
            for stock in stocks:
                stock.evaluation_score = calculate_stock_score(stock, setting)
            if stocks:
                Stock.objects.bulk_update(stocks, ["evaluation_score"])

            messages.success(request, "設定を保存し、全銘柄のスコアを再計算しました。")
            return redirect("score_settings")
    else:
        form = ScoreSettingForm(instance=setting)

    return render(
        request, "stocks/score_settings.html", {"form": form, "setting": setting}
    )


def _parse_int(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _get_total_shares_from_post(post_data) -> int:
    fields = [
        "position_matsui",
        "position_sbi",
        "position_monex",
        "position_other",
    ]

    tokutei = sum(_parse_int(post_data.get(name)) for name in fields)
    nisa = _parse_int(post_data.get("position_nisa"))
    return nisa, tokutei


def _calc_account_pnl(
    shares: int | None,
    avg_price: Decimal | None,
    current_price: Decimal | float | int | None,
):
    if not shares or shares <= 0 or avg_price is None or current_price is None:
        return {
            "shares": shares,
            "avg_price": avg_price,
            "pnl": None,
            "pnl_rate": None,
            "status": None,
        }

    cur_dec = Decimal(str(current_price))
    shares_dec = Decimal(str(shares))
    cost = avg_price * shares_dec
    pnl = (cur_dec - avg_price) * shares_dec
    pnl_rate = (pnl / cost * Decimal("100")) if cost > 0 else None

    if pnl > 0:
        status = "plus"
    elif pnl < 0:
        status = "minus"
    else:
        status = "zero"

    return {
        "shares": shares,
        "avg_price": avg_price,
        "pnl": pnl,
        "pnl_rate": pnl_rate,
        "status": status,
    }


import json
from django.http import HttpRequest, HttpResponse


def _parse_kenri_months(kenri_tsuki: str | None) -> list[int]:
    if not kenri_tsuki:
        return []
    months: list[int] = []
    for part in str(kenri_tsuki).split("/"):
        part = part.strip()
        if part.isdigit():
            m = int(part)
            if 1 <= m <= 12 and m not in months:
                months.append(m)
    return sorted(months)


def _get_stock_annual_dividend(stock: Stock) -> Decimal:
    if stock.expected_dividend is not None:
        return Decimal(str(stock.expected_dividend))
    total_shares = (
        (stock.position_nisa or 0)
        + (stock.position_matsui or 0)
        + (stock.position_sbi or 0)
        + (stock.position_monex or 0)
        + (stock.position_other or 0)
    )
    if total_shares > 0 and stock.dividend_amount is not None:
        return Decimal(str(total_shares)) * Decimal(str(stock.dividend_amount))
    return Decimal("0")


@login_required
def dividend_summary(request: HttpRequest) -> HttpResponse:
    """月別配当・口座別含み益サマリー画面"""
    stocks = list(Stock.objects.all().order_by("code"))

    # 1〜12月の配当合計（円）
    monthly_totals = {m: Decimal("0") for m in range(1, 13)}
    stock_rows = []
    grand_total_dividend = Decimal("0")

    # 口座別含み益の集計用
    account_defs = [
        ("nisa", "NISA", "position_nisa", "avg_price_nisa"),
        ("matsui", "松井", "position_matsui", "avg_price_matsui"),
        ("sbi", "SBI", "position_sbi", "avg_price_sbi"),
        ("monex", "マネックス", "position_monex", "avg_price_monex"),
        ("other", "その他", "position_other", "avg_price_other"),
    ]
    tokutei_defs = [
        ("matsui", "position_matsui", "avg_price_matsui"),
        ("sbi", "position_sbi", "avg_price_sbi"),
        ("monex", "position_monex", "avg_price_monex"),
        ("other", "position_other", "avg_price_other"),
    ]
    account_pnl_totals = {key: Decimal("0") for key, _, _, _ in account_defs}
    account_pnl_has_data = {key: False for key, _, _, _ in account_defs}
    account_daily_diff = {key: Decimal("0") for key, _, _, _ in account_defs}
    account_market_value = {key: Decimal("0") for key, _, _, _ in account_defs}

    for stock in stocks:
        months_list = _parse_kenri_months(stock.kenri_tsuki)
        annual_div_per_share = (
            Decimal(str(stock.dividend_amount))
            if stock.dividend_amount is not None
            else Decimal("0")
        )
        current_price = (
            Decimal(str(stock.current_price))
            if stock.current_price is not None
            else None
        )

        # 1株あたり年額配当
        per_share_annual = (
            annual_div_per_share
            if annual_div_per_share > 0
            else _get_stock_annual_dividend(stock)
        )

        # 口座ごとの含み益計算と集計
        pnl_by_key = {}
        for key, _, pos_attr, price_attr in account_defs:
            shares = getattr(stock, pos_attr)
            avg_price = getattr(stock, price_attr)
            info = _calc_account_pnl(shares, avg_price, stock.current_price)
            pnl_by_key[key] = info["pnl"]
            if info["pnl"] is not None:
                account_pnl_totals[key] += info["pnl"]
                account_pnl_has_data[key] = True

        nisa_shares = stock.position_nisa or 0
        avg_nisa = (
            Decimal(str(stock.avg_price_nisa))
            if stock.avg_price_nisa is not None
            else None
        )

        # 特定口座（松井・SBI・マネックス・その他）の合算と加重平均単価
        tokutei_shares = 0
        tokutei_cost = Decimal("0")
        tokutei_pnl = Decimal("0")
        tokutei_has_pnl = False

        account_badge = ""
        for key, pos_attr, price_attr in tokutei_defs:
            qty = getattr(stock, pos_attr) or 0
            price = getattr(stock, price_attr)
            if qty > 0:
                tokutei_shares += qty
                if price is not None:
                    tokutei_cost += Decimal(str(qty)) * Decimal(str(price))
            if pnl_by_key.get(key) is not None:
                tokutei_pnl += pnl_by_key[key]
                tokutei_has_pnl = True

                account_badge = next(
                    (label for key2, label, _, _ in account_defs if key2 == key),
                    None,
                )  # -> "松井"

        avg_tokutei = (
            (tokutei_cost / Decimal(str(tokutei_shares)))
            if tokutei_shares > 0 and tokutei_cost > 0
            else None
        )

        # 月別配当グラフ・月別合計用の集計（既存ロジック維持）
        stock_total_for_chart = _get_stock_annual_dividend(stock)
        if stock_total_for_chart > 0 and months_list:
            share_per_month = stock_total_for_chart / Decimal(str(len(months_list)))
            for m in months_list:
                monthly_totals[m] += share_per_month

        # 前日終値との比較
        prev_close = get_prev_close(stock)  # target_date があれば渡す（省略可）
        price_diff = (
            (current_price - prev_close)
            if current_price is not None and prev_close is not None
            else None
        )
        price_diff_pct = (
            (price_diff / prev_close * Decimal("100"))
            if price_diff is not None and prev_close not in (None, Decimal("0"))
            else None
        )

        # account_badgeごとに、前日終値との比較（price_diff * 株数）を加算
        # 株数 = nisa_shares or tokutei_shares
        daily_diff = 0

        # NISA行を追加
        if nisa_shares > 0:
            nisa_pnl = (
                (current_price - avg_nisa) * Decimal(str(nisa_shares))
                if current_price is not None and avg_nisa is not None
                else None
            )
            nisa_pnl_pct = (
                ((current_price - avg_nisa) / avg_nisa * Decimal("100"))
                if current_price is not None and avg_nisa is not None and avg_nisa > 0
                else None
            )
            nisa_div_total = (
                per_share_annual * Decimal(str(nisa_shares))
                if per_share_annual > 0
                else Decimal("0")
            )
            grand_total_dividend += nisa_div_total

            stock_rows.append(
                {
                    "code": stock.code,
                    "name": stock.name,
                    "account_badge": "NISA",
                    "current_price": current_price,
                    "avg_price": avg_nisa,
                    "pnl": nisa_pnl,  # Profit and Loss
                    "pnl_pct": nisa_pnl_pct,
                    "nisa_shares": nisa_shares,
                    "tokutei_shares": 0,
                    "kenri_tsuki": stock.kenri_tsuki or "-",
                    "dividend_per_share": stock.dividend_amount,
                    "row_total": nisa_div_total,
                    "price_diff": price_diff,
                    "price_diff_pct": price_diff_pct,
                    "yuutai": stock.yuutai or False,
                }
            )
            daily_diff = price_diff * nisa_shares
            account_daily_diff["nisa"] += daily_diff
            account_market_value["nisa"] += nisa_shares * current_price

        # 特定行を追加
        if tokutei_shares > 0:
            tokutei_pnl_pct = (
                ((current_price - avg_tokutei) / avg_tokutei * Decimal("100"))
                if current_price is not None
                and avg_tokutei is not None
                and avg_tokutei > 0
                else None
            )
            tokutei_div_total = (
                per_share_annual * Decimal(str(tokutei_shares))
                if per_share_annual > 0
                else Decimal("0")
            )
            grand_total_dividend += tokutei_div_total

            stock_rows.append(
                {
                    "code": stock.code,
                    "name": stock.name,
                    "account_badge": account_badge,
                    "current_price": current_price,
                    "avg_price": avg_tokutei,
                    "pnl": tokutei_pnl if tokutei_has_pnl else None,
                    "pnl_pct": tokutei_pnl_pct,
                    "nisa_shares": 0,
                    "tokutei_shares": tokutei_shares,
                    "kenri_tsuki": stock.kenri_tsuki or "-",
                    "dividend_per_share": stock.dividend_amount,
                    "row_total": tokutei_div_total,
                    "price_diff": price_diff,
                    "price_diff_pct": price_diff_pct,
                    "yuutai": stock.yuutai or False,
                }
            )

            # label -> key変換 ("SBI"->"sbi")
            label_to_key = {label: key for key, label, _, _ in account_defs}
            key = label_to_key.get(account_badge)

            daily_diff = price_diff * tokutei_shares
            account_daily_diff[key] += daily_diff
            account_market_value[key] += tokutei_shares * current_price

    month_labels = [f"{m}月" for m in range(1, 13)]
    monthly_total_list = [monthly_totals[m] for m in range(1, 13)]
    chart_values = [float(round(val, 2)) for val in monthly_total_list]

    account_pnl_summary = []
    grand_total_pnl = Decimal("0")
    any_pnl_exists = False
    grand_total_market_value = Decimal("0")

    for key, label, _, _ in account_defs:
        has_val = account_pnl_has_data[key]
        val = account_pnl_totals[key] if has_val else None
        if val is not None:
            grand_total_pnl += val
            any_pnl_exists = True

        if val is None:
            status = None
        elif val > 0:
            status = "plus"
        elif val < 0:
            status = "minus"
        else:
            status = "zero"

        if account_daily_diff[key] is None:
            pnl_daily_diff_status = None
        elif account_daily_diff[key] > 0:
            pnl_daily_diff_status = "plus"
        elif account_daily_diff[key] < 0:
            pnl_daily_diff_status = "minus"
        else:
            pnl_daily_diff_status = "zero"

        if account_market_value[key] == 0 or account_market_value[key] is None:
            pnl_daily_diff_pct = 0
        else:
            pnl_daily_diff_pct = (
                account_daily_diff[key] / account_market_value[key] * 100
            )
            pnl_daily_diff_pct = pnl_daily_diff_pct.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            grand_total_market_value += account_market_value[key]
        account_pnl_summary.append(
            {
                "key": key,
                "label": label,
                "pnl": val,
                "status": status,
                "value": account_market_value[key],
                "pnl_daily_diff": account_daily_diff[key],
                "pnl_daily_diff_pct": pnl_daily_diff_pct,
                "pnl_daily_diff_status": pnl_daily_diff_status,
            }
        )

    if not any_pnl_exists:
        total_pnl_status = None
    elif grand_total_pnl > 0:
        total_pnl_status = "plus"
    elif grand_total_pnl < 0:
        total_pnl_status = "minus"
    else:
        total_pnl_status = "zero"

    # アカウント抽出
    selected_badge = (request.GET.get("badge") or "").strip()

    # 存在する account_badge を順序を保って抽出
    badge_options = []
    for r in stock_rows:
        b = r.get("account_badge")
        if b and b not in badge_options:
            badge_options.append(b)

    filtered_stock_rows = (
        [r for r in stock_rows if r.get("account_badge") == selected_badge]
        if selected_badge
        else stock_rows
    )
    grand_total_daily_diff = 0
    for i in account_daily_diff:
        if i is not None:
            grand_total_daily_diff += account_daily_diff[i]
    grand_total_daily_diff_pct = grand_total_daily_diff / grand_total_market_value / 100

    if grand_total_daily_diff_pct > 0:
        grand_total_daily_diff_status = "plus"
    elif grand_total_daily_diff_pct < 0:
        grand_total_daily_diff_status = "minus"
    else:
        grand_total_daily_diff_status = "zero"

    context = {
        "month_labels": month_labels,
        "stock_rows": filtered_stock_rows,
        "badge_options": badge_options,
        "selected_badge": selected_badge,
        "monthly_total_list": monthly_total_list,
        "grand_total_dividend": grand_total_dividend,
        "chart_labels_json": json.dumps(month_labels, ensure_ascii=False),
        "chart_values_json": json.dumps(chart_values),
        "account_pnl_summary": account_pnl_summary,
        "grand_total_pnl": grand_total_pnl if any_pnl_exists else None,
        "grand_total_daily_diff": grand_total_daily_diff,
        "grand_total_daily_diff_pct": grand_total_daily_diff_pct,
        "grand_total_daily_diff_status": grand_total_daily_diff_status,
        "total_pnl_status": total_pnl_status,
        "grand_total_market_value": grand_total_market_value,
    }

    return render(request, "stocks/dividend_summary.html", context)


HOLIDAYS = os.environ.get("HOLIDAYS")


def _is_trading_day(d: datetime.date) -> bool:
    if d.weekday() >= 5:  # 土・日
        return False
    if d.strftime("%Y-%m-%d") in HOLIDAYS:
        return False
    if Holiday.objects.filter(date=d).exists():
        return False
    return True


def get_prev_close(stock, ref_date=None):
    """
    PriceHistory から比較対象の前日終値を取得する。
    土日祝や引け後は、さらに1つ前(2番目)の終値を返す。
    """
    histories = list(
        PriceHistory.objects.filter(
            stock=stock,
            close_price__isnull=False,
        ).order_by(
            "-date"
        )[:2]
    )

    if not histories:
        return None

    latest_close = Decimal(str(histories[0].close_price))

    if ref_date is None:
        ref_date = timezone.localdate()

    # 土日祝や引け後は最新２つ目と比較する
    if (not _is_trading_day(ref_date)) or histories[0].date == ref_date:
        if len(histories) < 2:
            return None
        return Decimal(str(histories[1].close_price))

    return latest_close


def _get_safe_return_url(request: HttpRequest) -> str:
    allowed_urls = {
        reverse("stock_list"),
        reverse("dividend_summary"),
    }
    default_url = reverse("stock_list")
    candidate = request.POST.get("next") or request.GET.get("next") or ""
    if candidate in allowed_urls:
        return candidate
    return default_url


@login_required
def position_list_csv(request: HttpRequest) -> HttpResponse:
    """ポジションリストのCSV出力（口座別・バッジ別対応）"""
    selected_badge = (request.GET.get("badge") or "").strip()
    stocks = list(Stock.objects.all().order_by("code"))

    account_defs = [
        ("nisa", "NISA", "position_nisa", "avg_price_nisa"),
        ("matsui", "松井", "position_matsui", "avg_price_matsui"),
        ("sbi", "SBI", "position_sbi", "avg_price_sbi"),
        ("monex", "マネックス", "position_monex", "avg_price_monex"),
        ("other", "その他", "position_other", "avg_price_other"),
    ]

    # badge パラメータをキーまたは表示名（NISA / SBI / 松井 / マネックス / その他 / 特定）に正規化
    target_keys = None
    if selected_badge:
        upper_badge = selected_badge.upper()
        if upper_badge == "NISA":
            target_keys = {"nisa"}
        elif selected_badge == "特定":
            target_keys = {"matsui", "sbi", "monex", "other"}
        else:
            matched = {
                key
                for key, label, _, _ in account_defs
                if key.lower() == selected_badge.lower() or label == selected_badge
            }
            target_keys = matched if matched else set()

    rows = []
    for stock in stocks:
        current_price = (
            Decimal(str(stock.current_price))
            if stock.current_price is not None
            else None
        )
        per_share_div = (
            Decimal(str(stock.dividend_amount))
            if stock.dividend_amount is not None
            else Decimal("0")
        )

        for key, label, pos_attr, price_attr in account_defs:
            if target_keys is not None and key not in target_keys:
                continue

            shares = getattr(stock, pos_attr) or 0
            if shares <= 0:
                continue

            avg_raw = getattr(stock, price_attr)
            avg_price = Decimal(str(avg_raw)) if avg_raw is not None else None
            info = _calc_account_pnl(shares, avg_price, current_price)
            row_total = (
                per_share_div * Decimal(str(shares))
                if per_share_div > 0
                else Decimal("0")
            )

            rows.append(
                {
                    "code": stock.code,
                    "name": stock.name,
                    "account_badge": label,
                    "current_price": current_price,
                    "avg_price": avg_price,
                    "pnl": info["pnl"],
                    "pnl_pct": info["pnl_rate"],
                    "shares": shares,
                    "kenri_tsuki": stock.kenri_tsuki or "-",
                    "dividend_per_share": stock.dividend_amount,
                    "row_total": row_total,
                }
            )

    # 口座キーをファイル名用にマッピング（英字ベースで安全にする）
    badge_slug_map = {
        "nisa": "nisa",
        "matsui": "matsui",
        "sbi": "sbi",
        "monex": "monex",
        "other": "other",
        "特定": "tokutei",
    }
    slug = (
        badge_slug_map.get(selected_badge.lower(), "all") if selected_badge else "all"
    )
    today_str = datetime.date.today().strftime("%Y%m%d")

    ascii_filename = f"positions_{slug}_{today_str}.csv"
    utf8_filename = f"positions_{selected_badge or 'all'}_{today_str}.csv"
    encoded_filename = quote(utf8_filename)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="{ascii_filename}"; '
        f"filename*=UTF-8''{encoded_filename}"
    )
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(
        [
            "コード",
            "銘柄名",
            "口座",
            "現在価格",
            "取得単価",
            "含み益",
            "含み益率(%)",
            "株数",
            "権利月",
            "一株配当",
            "配当合計",
        ]
    )

    for r in rows:
        kenri_raw = (r.get("kenri_tsuki") or "").strip()
        kenri_csv_val = f"'{kenri_raw}" if kenri_raw and kenri_raw != "-" else kenri_raw

        writer.writerow(
            [
                str(r.get("code", "")).strip(),
                str(r.get("name", "")).strip(),
                str(r.get("account_badge", "")).strip(),
                (
                    f"{float(r['current_price']):.1f}"
                    if r.get("current_price") is not None
                    else ""
                ),
                (
                    f"{float(r['avg_price']):.1f}"
                    if r.get("avg_price") is not None
                    else ""
                ),
                int(round(r["pnl"])) if r.get("pnl") is not None else "",
                f"{float(r['pnl_pct']):.1f}" if r.get("pnl_pct") is not None else "",
                r["shares"],
                kenri_csv_val,
                (
                    f"{float(r['dividend_per_share']):.2f}"
                    if r.get("dividend_per_share") is not None
                    else ""
                ),
                int(round(r["row_total"])),
            ]
        )

    return response


def _get_filtered_sorted_stocks(request: HttpRequest):
    sort_key = request.GET.get("sort", "code")
    order = request.GET.get("order", "asc")
    has_pos = request.GET.get("has_pos", "")
    if has_pos not in ("1", "2"):
        has_pos = ""

    if sort_key == "code":
        field = "code"
    elif sort_key == "yield":
        field = "dividend_yield"
    elif sort_key == "bb":
        field = "bollinger_band_position"
    else:
        sort_key = "code"
        field = "code"

    order_field = f"-{field}" if order == "desc" else field

    pos_condition = (
        Q(position__isnull=False) & ~Q(position="") & ~Q(position="-")
        | Q(position_nisa__gt=0)
        | Q(position_matsui__gt=0)
        | Q(position_sbi__gt=0)
        | Q(position_monex__gt=0)
        | Q(position_other__gt=0)
    )

    queryset = Stock.objects.all()
    if has_pos == "1":
        queryset = queryset.filter(pos_condition).distinct()
    elif has_pos == "2":
        queryset = queryset.exclude(pos_condition).distinct()

    stocks = list(queryset.order_by(order_field, "code"))
    return stocks, sort_key, order, has_pos


@login_required
def stock_list_csv(request: HttpRequest) -> HttpResponse:
    """現在の表示条件（ソート・ポジション抽出）で銘柄一覧をCSV出力"""
    stocks, sort_key, order, has_pos = _get_filtered_sorted_stocks(request)

    pos_suffix = f"_pos{has_pos}" if has_pos else "_all"
    today_str = datetime.date.today().strftime("%Y%m%d")
    filename = f"stocks_{sort_key}_{order}{pos_suffix}_{today_str}.csv"

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(
        [
            "コード",
            "銘柄名",
            "ポジション",
            "ファンダ",
            "現在株価",
            "BB",
            "σ",
            "利回(%)",
            "連続増配",
            "業績推移",
            "配当性向",
            "配当政策",
            "配当金額",
            "目標株価",
            "評価指数",
            "優待",
            "見込み配当",
            "権利月",
            "メモ",
            "更新日",
        ]
    )

    for stock in stocks:
        kenri_raw = (stock.kenri_tsuki or "").strip()
        kenri_csv = f"'{kenri_raw}" if kenri_raw and kenri_raw != "-" else kenri_raw

        updated_str = (
            stock.updated_at.strftime("%Y/%m/%d %H:%M")
            if getattr(stock, "updated_at", None)
            else ""
        )

        writer.writerow(
            [
                stock.code,
                stock.name,
                stock.position or "-",
                getattr(stock, "judgement", "") or "-",
                stock.current_price if stock.current_price is not None else "",
                (
                    stock.bollinger_band_position
                    if stock.bollinger_band_position is not None
                    else ""
                ),
                (
                    stock.bollinger_band_sigma
                    if stock.bollinger_band_sigma is not None
                    else ""
                ),
                stock.dividend_yield if stock.dividend_yield is not None else "",
                stock.consecutive_dividend_increases or "-",
                stock.business_performance or "-",
                (
                    stock.dividend_payout_ratio
                    if stock.dividend_payout_ratio is not None
                    else ""
                ),
                stock.dividend_policy or "-",
                stock.dividend_amount if stock.dividend_amount is not None else "",
                stock.target_price if stock.target_price is not None else "",
                stock.evaluation_score if stock.evaluation_score is not None else "",
                stock.yuutai or "-",
                stock.expected_dividend if stock.expected_dividend is not None else "",
                kenri_csv,
                stock.memo or "-",
                updated_str,
            ]
        )

    return response


def _dec_to_float(val):
    return float(val) if val is not None else None


@login_required
def pnl_trend_chart(request: HttpRequest) -> HttpResponse:
    """含み益・確定損益・配当・ベンチマーク推移の折れ線グラフページ"""
    snapshots = list(DailyMarketSnapshot.objects.all().order_by("date"))

    labels = []
    total_pnl_list = []
    nisa_pnl_list = []
    tokutei_pnl_list = []
    realized_total_list = []
    dividend_total_list = []
    pnl_values_list = []
    nikkei_list = []
    topix_list = []
    djia_list = []

    prev_realized = Decimal("0")
    prev_dividend = Decimal("0")

    for snap in snapshots:
        labels.append(snap.date.strftime("%Y/%m/%d"))

        if snap.realized_pnl_total is not None:
            prev_realized = snap.realized_pnl_total
        if snap.dividend_total is not None:
            prev_dividend = snap.dividend_total

        unrealized = snap.total_pnl
        realized = prev_realized

        # 含み益 + 確定済み利益（両方 None の日は None にして欠損扱い）
        if unrealized is None and snap.realized_pnl_total is None:
            combined = None
        else:
            u_val = unrealized if unrealized is not None else Decimal("0")
            combined = float(round(u_val + realized, 0))

        pnl_values_list.append(combined)
        total_pnl_list.append(
            float(round(unrealized, 0)) if unrealized is not None else None
        )
        nisa_pnl_list.append(
            float(round(snap.nisa_pnl, 0)) if snap.nisa_pnl is not None else None
        )
        tokutei_pnl_list.append(
            float(round(snap.tokutei_pnl, 0)) if snap.tokutei_pnl is not None else None
        )
        realized_total_list.append(float(round(realized, 0)))
        dividend_total_list.append(float(round(prev_dividend, 0)))

        nikkei_list.append(_dec_to_float(snap.nikkei_225))
        topix_list.append(_dec_to_float(snap.topix) if snap.topix is not None else None)
        djia_list.append(_dec_to_float(snap.djia))

    chart_data = {
        "labels": labels,
        "pnlValues": pnl_values_list,
        "total_pnl": total_pnl_list,
        "nisa_pnl": nisa_pnl_list,
        "tokutei_pnl": tokutei_pnl_list,
        "realized_pnl_total": realized_total_list,
        "dividend_total": dividend_total_list,
        "nikkei_225": nikkei_list,
        "topix": topix_list,
        "djia": djia_list,
    }

    context = {
        "snapshot_count": len(snapshots),
        "chart_data_json": json.dumps(chart_data, ensure_ascii=False),
    }
    return render(request, "stocks/pnl_trend_chart.html", context)


def _get_base_cumulative_values(target_date: datetime.date):
    """target_date 時点の基準累積値（当日値優先、なければ直近過去データ）を返す"""
    current_snap = DailyMarketSnapshot.objects.filter(date=target_date).first()
    prev_snap = (
        DailyMarketSnapshot.objects.filter(date__lt=target_date)
        .exclude(realized_pnl_total__isnull=True, dividend_total__isnull=True)
        .order_by("-date")
        .first()
    )

    base_realized = (
        current_snap.realized_pnl_total
        if current_snap and current_snap.realized_pnl_total is not None
        else (
            prev_snap.realized_pnl_total
            if prev_snap and prev_snap.realized_pnl_total is not None
            else Decimal("0")
        )
    )
    base_dividend = (
        current_snap.dividend_total
        if current_snap and current_snap.dividend_total is not None
        else (
            prev_snap.dividend_total
            if prev_snap and prev_snap.dividend_total is not None
            else Decimal("0")
        )
    )
    return current_snap, base_realized, base_dividend


def _round_yen(val: Decimal | None) -> Decimal | None:
    if val is None:
        return None
    return val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


@login_required
def snapshot_cumulative_edit(request: HttpRequest) -> HttpResponse:
    """確定済み利益・受取配当の累積入力画面"""
    try:
        date_str = (request.GET.get("date") or request.POST.get("date") or "").strip()
        target_date = (
            datetime.date.fromisoformat(date_str) if date_str else timezone.localdate()
        )
    except ValueError:
        target_date = timezone.localdate()

    current_snap, base_realized, base_dividend = _get_base_cumulative_values(
        target_date
    )
    mode = request.POST.get("mode", "diff") if request.method == "POST" else "diff"

    if request.method == "POST":
        if mode == "direct":
            new_realized = _to_decimal(request.POST.get("realized_direct"))
            new_dividend = _to_decimal(request.POST.get("dividend_direct"))
            if new_realized is None:
                new_realized = base_realized
            if new_dividend is None:
                new_dividend = base_dividend
        else:
            realized_diff = _to_decimal(request.POST.get("realized_diff")) or Decimal(
                "0"
            )
            dividend_diff = _to_decimal(request.POST.get("dividend_diff")) or Decimal(
                "0"
            )
            new_realized = base_realized + realized_diff
            new_dividend = base_dividend + dividend_diff

        new_realized = _round_yen(new_realized)
        new_dividend = _round_yen(new_dividend)

        snap, _ = DailyMarketSnapshot.objects.get_or_create(date=target_date)
        snap.realized_pnl_total = new_realized
        snap.dividend_total = new_dividend
        snap.save(update_fields=["realized_pnl_total", "dividend_total"])

        messages.success(
            request,
            f"{target_date} の累積値（確定損益: {new_realized} / 受取配当: {new_dividend}）を保存しました。",
        )
        return redirect(f"{request.path}?date={target_date.isoformat()}")

    raw_recent = list(DailyMarketSnapshot.objects.order_by("-date")[:10])
    # 古い日付順に並べて前日（直前レコード）との差分を計算
    chronological = list(reversed(raw_recent))

    prev_realized = None
    prev_dividend = None
    diff_by_id = {}

    for snap in chronological:
        cur_r = _round_yen(snap.realized_pnl_total)
        cur_d = _round_yen(snap.dividend_total)

        r_diff = (
            (cur_r - prev_realized)
            if (cur_r is not None and prev_realized is not None)
            else None
        )
        d_diff = (
            (cur_d - prev_dividend)
            if (cur_d is not None and prev_dividend is not None)
            else None
        )

        diff_by_id[snap.id] = {
            "realized": cur_r,
            "dividend": cur_d,
            "realized_diff": r_diff,
            "dividend_diff": d_diff,
        }

        if cur_r is not None:
            prev_realized = cur_r
        if cur_d is not None:
            prev_dividend = cur_d

    recent_rows = []
    for snap in raw_recent:
        d = diff_by_id[snap.id]
        recent_rows.append(
            {
                "date": snap.date,
                "realized_total": d["realized"],
                "realized_diff": d["realized_diff"],
                "dividend_total": d["dividend"],
                "dividend_diff": d["dividend_diff"],
            }
        )

    context = {
        "target_date": target_date,
        "base_realized": _round_yen(base_realized),
        "base_dividend": _round_yen(base_dividend),
        "mode": mode,
        "current_snap": current_snap,
        "recent_rows": recent_rows,
    }
    return render(request, "stocks/snapshot_cumulative_form.html", context)
