import time
import datetime
from decimal import Decimal, InvalidOperation
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone
from stocks.models import DailyMarketSnapshot, PriceHistory, Stock
from stocks.utils import calculate_indicators, fetch_yahoo_chart

# 実行例
# python manage.py record_daily_snapshots --date 2026-12-10

# 必要に応じて「YYYY-MM-DD」形式で追加・更新する祝日リスト
HOLIDAYS = {
    "2026-11-23",  # 勤労感謝の日
    "2026-12-31",  # 年末休場目安
    "2027-01-01",  # 元日（金）
    "2027-01-11",  # 成人の日（月）
    "2027-02-11",  # 建国記念の日（木）
    "2027-02-23",  # 天皇誕生日（火）
    "2027-03-21",  # 春分の日（日）
    "2027-03-22",  # 振替休日（月）
    "2027-04-29",  # 昭和の日（木）
    "2027-05-03",  # 憲法記念日（月）
    "2027-05-04",  # みどりの日（火）
    "2027-05-05",  # こどもの日（水）
    "2027-07-19",  # 海の日（月）
    "2027-08-11",  # 山の日（水）
    "2027-09-20",  # 敬老の日（月）
    "2027-09-23",  # 秋分の日（木）
    "2027-10-11",  # スポーツの日（月）
    "2027-11-03",  # 文化の日（水）
    "2027-11-23",  # 勤労感謝の日（火）
    "2027-12-31",  # 東証年末休業日（金）
}

TOKUTEI_DEFS = [
    ("position_matsui", "avg_price_matsui"),
    ("position_sbi", "avg_price_sbi"),
    ("position_monex", "avg_price_monex"),
    ("position_other", "avg_price_other"),
]

BENCHMARK_SYMBOLS = {
    "nikkei_225": "^N225",
    "topix": "1306.T",  # TOPIX連動ETF
    "djia": "^DJI",
}


def _to_decimal(val):
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None


def _calc_tokutei_position(stock: Stock):
    total_shares = 0
    total_cost = Decimal("0")
    for pos_attr, price_attr in TOKUTEI_DEFS:
        shares = int(getattr(stock, pos_attr) or 0)
        avg_price = _to_decimal(getattr(stock, price_attr, None))
        if shares > 0:
            total_shares += shares
            if avg_price is not None:
                total_cost += Decimal(str(shares)) * avg_price
    avg_tokutei_price = (
        (total_cost / Decimal(str(total_shares)))
        if total_shares > 0 and total_cost > 0
        else None
    )
    return total_shares, avg_tokutei_price


def _calc_side_pnl(shares: int, avg_price, ref_price):
    if shares <= 0 or avg_price is None or ref_price is None:
        return None
    return (ref_price - avg_price) * Decimal(str(shares))


def _fetch_benchmark_latest_close(symbol: str):
    """fetch_yahoo_chart を使ってベンチマークの最新終値を取得"""
    res = fetch_yahoo_chart(symbol)
    if not res or not isinstance(res, (tuple, list)) or len(res) < 2:
        return None
    _, price_list = res[0], res[1]
    if not price_list:
        return None
    latest_close = price_list[-1].get("close")
    return _to_decimal(latest_close)


def _try_fetch_stock_chart(code: str):
    """銘柄チャート取得。失敗時は None を返す"""
    try:
        res = fetch_yahoo_chart(code)
    except Exception:
        return None
    if not res or not isinstance(res, (tuple, list)) or len(res) < 2:
        return None
    _, price_list = res[0], res[1]
    if not price_list:
        return None
    return price_list


def _save_price_history_and_indicators(stock: Stock, price_list):
    for item in price_list[-75:]:
        PriceHistory.objects.update_or_create(
            stock=stock,
            date=item["date"],
            defaults={"close_price": item["close"]},
        )
    calculate_indicators(stock)


class Command(BaseCommand):
    help = "日次の銘柄別ポジション履歴（PriceHistory）と市場・含み益スナップショット（DailyMarketSnapshot）を保存します"

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            help="対象営業日（YYYY-MM-DD）。未指定時はローカルの今日の日付",
        )
        parser.add_argument(
            "--skip-fetch",
            action="store_true",
            help="外部APIからの株価取得をスキップし、DB上の現在値・履歴のみで集計する",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="土日や祝日であっても強制的に更新を実行します。",
        )

    def handle(self, *args, **options):
        force = options["force"]
        start_dt = timezone.localtime(timezone.now())
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        self.stdout.write(f"開始時刻: {start_str}")

        if options.get("date"):
            target_date = datetime.date.fromisoformat(options["date"])
        else:
            target_date = timezone.localdate()

        target_str = target_date.strftime("%Y-%m-%d")
        self.stdout.write(f"対象日: {target_date}")

        skip_fetch = options.get("skip_fetch", False)
        stocks = list(Stock.objects.all())
        saved_count = 0

        is_weekend = target_date.weekday() >= 5  # 5=土曜, 6=日曜
        is_holiday = target_str in HOLIDAYS

        if (is_weekend or is_holiday) and not force:
            reason = "土日" if is_weekend else "祝日"
            self.stdout.write(
                f"[{start_str}] {reason}（{target_str}）のため更新をスキップしました（強制実行するには --force を指定）。"
            )
            return

        nisa_pnl_sum = Decimal("0")
        tokutei_pnl_sum = Decimal("0")
        has_nisa_pnl = False
        has_tokutei_pnl = False
        failed_stocks = []

        with transaction.atomic():
            # 1回目: 全銘柄の取得と保存（失敗した銘柄は記録）
            for stock in stocks:
                if not skip_fetch:
                    price_list = _try_fetch_stock_chart(stock.code)
                    if price_list:
                        _save_price_history_and_indicators(stock, price_list)
                    else:
                        failed_stocks.append(stock)

            # 最後にもう一度リトライ（失敗銘柄があった場合）
            if not skip_fetch and failed_stocks:
                self.stdout.write(
                    f"チャート取得失敗 {len(failed_stocks)}件（{[s.code for s in failed_stocks]}）を再試行します..."
                )
                time.sleep(2)
                still_failed = []
                for stock in failed_stocks:
                    price_list = _try_fetch_stock_chart(stock.code)
                    if price_list:
                        _save_price_history_and_indicators(stock, price_list)
                        self.stdout.write(f"再試行成功: {stock.code}")
                    else:
                        still_failed.append(stock)
                if still_failed:
                    self.stdout.write(
                        self.style.WARNING(
                            f"再試行でも取得失敗した銘柄（直近履歴/現在値にフォールバック）: {[s.code for s in still_failed]}"
                        )
                    )

            # 対象日のポジション履歴と含み益の集計
            for stock in stocks:
                day_history = PriceHistory.objects.filter(
                    stock=stock, date=target_date
                ).first()
                if day_history and day_history.close_price is not None:
                    ref_price = _to_decimal(day_history.close_price)
                else:
                    latest_hist = (
                        PriceHistory.objects.filter(stock=stock)
                        .order_by("-date")
                        .first()
                    )
                    ref_price = (
                        _to_decimal(latest_hist.close_price)
                        if latest_hist and latest_hist.close_price is not None
                        else _to_decimal(stock.current_price)
                    )

                nisa_shares = int(stock.position_nisa or 0)
                nisa_avg_price = _to_decimal(stock.avg_price_nisa)
                tokutei_shares, tokutei_avg_price = _calc_tokutei_position(stock)

                if ref_price is not None:
                    PriceHistory.objects.update_or_create(
                        stock=stock,
                        date=target_date,
                        defaults={
                            "close_price": ref_price,
                            "nisa_shares": nisa_shares,
                            "nisa_avg_price": nisa_avg_price,
                            "tokutei_shares": tokutei_shares,
                            "tokutei_avg_price": tokutei_avg_price,
                        },
                    )
                    saved_count += 1

                nisa_pnl = _calc_side_pnl(nisa_shares, nisa_avg_price, ref_price)
                if nisa_pnl is not None:
                    nisa_pnl_sum += nisa_pnl
                    has_nisa_pnl = True

                tokutei_pnl = _calc_side_pnl(
                    tokutei_shares, tokutei_avg_price, ref_price
                )
                if tokutei_pnl is not None:
                    tokutei_pnl_sum += tokutei_pnl
                    has_tokutei_pnl = True

            final_nisa_pnl = nisa_pnl_sum if has_nisa_pnl else None
            final_tokutei_pnl = tokutei_pnl_sum if has_tokutei_pnl else None

            if has_nisa_pnl or has_tokutei_pnl:
                final_total_pnl = (final_nisa_pnl or Decimal("0")) + (
                    final_tokutei_pnl or Decimal("0")
                )
            else:
                final_total_pnl = None

            benchmark_values = {}
            for field_name, symbol in BENCHMARK_SYMBOLS.items():
                if skip_fetch:
                    benchmark_values[field_name] = None
                elif field_name == "topix":
                    raw_val = _fetch_benchmark_latest_close(symbol)
                    benchmark_values[field_name] = (
                        raw_val * Decimal("95.1") if raw_val is not None else None
                    )
                else:
                    benchmark_values[field_name] = _fetch_benchmark_latest_close(symbol)

            DailyMarketSnapshot.objects.update_or_create(
                date=target_date,
                defaults={
                    **benchmark_values,
                    "nisa_pnl": final_nisa_pnl,
                    "tokutei_pnl": final_tokutei_pnl,
                    "total_pnl": final_total_pnl,
                },
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"[{target_date}] PriceHistory {saved_count}件 / DailyMarketSnapshot を保存しました。"
                f" (NISA={final_nisa_pnl}, 特定={final_tokutei_pnl}, 合計={final_total_pnl},"
                f" 日経={benchmark_values['nikkei_225']}, TOPIX={benchmark_values['topix']}, NYダウ={benchmark_values['djia']})"
            )
        )

        end_dt = timezone.localtime(timezone.now())
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        self.stdout.write(f"終了時刻: {end_str}")

        time_lap = end_dt - start_dt
        total_seconds = int(time_lap.total_seconds())
        minutes, seconds = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        self.stdout.write(
            f"所要時間: {hours:02d}:{minutes:02d}:{seconds:02d}（{total_seconds}秒）"
        )
