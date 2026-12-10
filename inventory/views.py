from typing import Optional, Dict, Any
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, user_passes_test
from .models import InventoryItem, Rental, ReturnLog
from django.http import HttpResponseForbidden, HttpRequest, HttpResponse, HttpResponseRedirect
from .forms import InventoryItemForm, ItemSearchForm, RentalForm
from .selectors import (
    available_quantity,
    outstanding_quantity,
    with_item_availability,
    with_rental_outstanding,
)
from django.db.models import Q
from django.db import transaction
from django.contrib import messages
from django.utils import timezone
from django.contrib.auth.models import User
import csv
from django.http import HttpResponse
import openpyxl
from openpyxl.utils import get_column_letter
from django.template.loader import render_to_string
from weasyprint import HTML
from django.contrib.admin.views.decorators import staff_member_required
from django.utils.timezone import localtime, make_aware
import calendar
from collections import defaultdict
from django.views import View
from datetime import date, datetime, timedelta
from django.conf import settings
from openpyxl.styles import Font
from pathlib import Path
import logging
import unicodedata

# WeasyPrintのログ出力を有効化（Renderのログタブで確認可能）。
# リクエストのたびにハンドラが増え続けないよう、モジュール読み込み時に一度だけ設定する。
_weasyprint_logger = logging.getLogger("weasyprint")
_weasyprint_logger.setLevel(logging.DEBUG)
_weasyprint_logger.addHandler(logging.StreamHandler())


# 一般ユーザー判定関数
def is_general_user(user: User) -> bool:
    return user.is_authenticated and not user.is_staff

# 管理者判定関数
def is_admin(user: User) -> bool:
    return user.is_superuser or user.is_staff

# グラフの系列色。色覚多様性でも隣り合う系列を見分けられることを検証済みの
# 並び順なので、順番を入れ替えたり色を足したりしないこと。系列が上限を超えた
# 場合は色を増やさず「その他」に畳む。
CHART_COLORS = [
    '#257de0',  # blue
    '#f47230',  # orange
    '#00b894',  # aqua
    '#f2a600',  # yellow
    '#ee7fac',  # magenta
    '#008a17',  # green
    '#6a4ce2',  # violet
    '#ec4647',  # red
]
OTHER_COLOR = '#8c8c8c'
# ステータス色。品目を塗り分けるカテゴリ色とは用途が違うので混ぜないこと。
CRITICAL_COLOR = '#dc3c3d'
CRITICAL_FILL = 'rgba(220, 60, 61, 0.15)'
MAX_CHART_SERIES = len(CHART_COLORS)
# 折れ線は棒より系列を追いにくいので上限を低くする
MAX_LINE_SERIES = 6
# グラフに出す月数。古い月まで全部出すと軸が初期の山に引っ張られて、
# 直近の傾向が読めなくなる。過去分は貸出履歴ページで確認できる。
MONTHS_SHOWN = 12


def _current_month() -> str:
    return localtime(timezone.now()).strftime('%Y-%m')


def _month_end(month_key: str):
    """'2026-10' を、その月の最終瞬間（ローカルタイム）に変換する。"""
    year, month = (int(part) for part in month_key.split('-'))
    last_day = calendar.monthrange(year, month)[1]
    return make_aware(datetime(year, month, last_day, 23, 59, 59, 999999))


def _month_key(dt) -> str:
    """aware な日時をローカルタイム（Asia/Tokyo）の年月キーに変換する。

    localtime() を挟まないとUTCの月で集計され、月初・月末の貸出が
    隣の月に落ちる。
    """
    return localtime(dt).strftime('%Y-%m')


def _month_range(month_keys, limit: Optional[int] = MONTHS_SHOWN) -> list:
    """最小月から最大月までを、データのない月も含めて連続で並べる。

    limit を指定すると、新しい側から limit か月分だけに切り詰める。
    """
    months = sorted(month_keys)
    if not months:
        return []

    current = datetime.strptime(months[0], '%Y-%m')
    end = datetime.strptime(months[-1], '%Y-%m')
    labels = []
    while current <= end:
        labels.append(current.strftime('%Y-%m'))
        if current.month == 12:
            current = datetime(current.year + 1, 1, 1)
        else:
            current = datetime(current.year, current.month + 1, 1)

    return labels[-limit:] if limit else labels


def _bar_dataset(label: str, data: list, color: str) -> Dict[str, Any]:
    # 積み上げの各ブロックの間に、背景色の2pxの隙間を入れて境界を読めるようにする
    return {
        'label': label,
        'data': data,
        'backgroundColor': color,
        'borderColor': '#ffffff',
        'borderWidth': 2,
    }


def _line_dataset(label: str, data: list, color: str) -> Dict[str, Any]:
    return {
        'label': label,
        'data': data,
        'borderColor': color,
        'backgroundColor': color,
        'borderWidth': 2,
        'pointRadius': 4,
        'pointHoverRadius': 7,
        'tension': 0.2,
        'fill': False,
        # 軸の上限ちょうどの値でもマーカーが欠けないようにする
        'clip': False,
    }


def _folded_label(names: list) -> str:
    """畳んだ系列につける名前。

    1つしかないなら「その他」で隠さず品名を出す。色を増やさないための
    仕組みであって、名前を伏せること自体に意味はない。
    """
    return names[0] if len(names) == 1 else f'その他（{len(names)}品目）'


def _area_dataset(label: str, data: list, color: str, fill: str) -> Dict[str, Any]:
    dataset = _line_dataset(label, data, color)
    dataset.update({'backgroundColor': fill, 'fill': True})
    return dataset


def monthly_rental_flow(rentals):
    """月別の貸出実績（フロー）を品目別に集計する。

    rental_date の月に rental.quantity を計上する。rental.quantity は
    「借りた数」であって返却では変化しないため、一度確定した月の値は
    あとから何をしても動かない。
    """
    per_month: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for rental in rentals:
        if not rental.rental_date:
            continue
        per_month[_month_key(rental.rental_date)][rental.item.name] += rental.quantity

    # 貸出の有無にかかわらず、今月までを軸に出す
    labels = _month_range(set(per_month) | {_current_month()}) if per_month else []

    # 色の割り当ては表示する期間内の実績だけで決める。期間外にしか貸出が
    # ない品目に色と凡例を使うと、ずっと0の系列が並ぶことになる。
    item_totals: Dict[str, int] = defaultdict(int)
    for month in labels:
        for name, quantity in per_month[month].items():
            item_totals[name] += quantity

    # 貸出実績の多い順に色を割り当て、上限を超えた品目は「その他」にまとめる
    ranked = sorted(item_totals, key=lambda name: (-item_totals[name], name))
    shown, folded = ranked[:MAX_CHART_SERIES], ranked[MAX_CHART_SERIES:]

    datasets = [
        _bar_dataset(name, [per_month[m].get(name, 0) for m in labels], CHART_COLORS[idx])
        for idx, name in enumerate(shown)
    ]
    if folded:
        datasets.append(_bar_dataset(
            _folded_label(folded),
            [sum(per_month[m].get(name, 0) for name in folded) for m in labels],
            OTHER_COLOR,
        ))

    return labels, datasets


def monthly_utilization(labels):
    """各月末時点の稼働率（貸出中数 ÷ 保有総数、%）を品目別に算出する。

    貸出と返却をイベントの時系列として並べ、月末までに起きた分を積算して
    その時点の貸出中数を求める。過去の月を再計算しても同じ値になる。

    分母は「現在の」保有総数。備品そのものの増減履歴は保持していないため、
    過去の月についても現在の保有数で割っている点は画面側に注記する。
    """
    if not labels:
        return []

    totals = dict(
        InventoryItem.objects.filter(total_quantity__gt=0)
        .values_list('id', 'total_quantity')
    )
    if not totals:
        return []
    names = dict(InventoryItem.objects.values_list('id', 'name'))

    events: Dict[int, list] = defaultdict(list)  # item_id -> [(日時, 増減)]
    for item_id, rental_date, quantity in Rental.objects.values_list(
        'item_id', 'rental_date', 'quantity'
    ):
        if rental_date:
            events[item_id].append((rental_date, quantity))
    for item_id, returned_at, quantity in ReturnLog.objects.values_list(
        'rental__item_id', 'returned_at', 'returned_quantity'
    ):
        if returned_at:
            events[item_id].append((returned_at, -quantity))

    month_ends = [_month_end(label) for label in labels]

    outstanding: Dict[int, list] = {}
    for item_id in totals:
        timeline = sorted(events.get(item_id, []))
        cursor, running, series = 0, 0, []
        for end in month_ends:
            while cursor < len(timeline) and timeline[cursor][0] <= end:
                running += timeline[cursor][1]
                cursor += 1
            series.append(running)
        outstanding[item_id] = series

    # 稼働率のピークが高い順に表示する。上限を超えた品目は、比率を平均するのでは
    # なく分子と分母をそれぞれ合算して「その他」の稼働率を出す。
    ranked = sorted(
        totals,
        key=lambda i: (-max(outstanding[i]) / totals[i], names.get(i, '')),
    )
    shown, folded = ranked[:MAX_LINE_SERIES], ranked[MAX_LINE_SERIES:]

    datasets = [
        _line_dataset(
            names.get(item_id, ''),
            [round(value / totals[item_id] * 100, 1) for value in outstanding[item_id]],
            CHART_COLORS[idx],
        )
        for idx, item_id in enumerate(shown)
    ]
    if folded:
        denominator = sum(totals[i] for i in folded)
        datasets.append(_line_dataset(
            _folded_label([names.get(i, '') for i in folded]),
            [
                round(sum(outstanding[i][n] for i in folded) / denominator * 100, 1)
                for n in range(len(labels))
            ],
            OTHER_COLOR,
        ))

    return datasets


def monthly_overdue(labels):
    """各月末時点で延滞していた貸出の件数を数える。

    延滞＝その月末の時点で予定返却日を過ぎており、かつ未返却が残っている貸出。
    予定返却日が月末当日の貸出はまだ延滞ではないので数えない。

    台数ではなく件数で数える。1件の貸出に何個含まれるかは運用の重さと
    比例しないため（督促の手間は貸出1件あたりで発生する）。
    """
    if not labels:
        return []

    rentals = list(
        Rental.objects.values_list('id', 'rental_date', 'expected_return_date', 'quantity')
    )
    returns: Dict[int, list] = defaultdict(list)
    for rental_id, returned_at, quantity in ReturnLog.objects.values_list(
        'rental_id', 'returned_at', 'returned_quantity'
    ):
        if returned_at:
            returns[rental_id].append((returned_at, quantity))

    counts = []
    for label in labels:
        month_end = _month_end(label)
        month_end_date = month_end.date()
        overdue = 0

        for rental_id, rental_date, due_date, quantity in rentals:
            if not rental_date or rental_date > month_end:
                continue  # その月末時点ではまだ貸し出されていない
            if not due_date or due_date >= month_end_date:
                continue  # 期限前、または当日
            returned = sum(q for at, q in returns.get(rental_id, []) if at <= month_end)
            if quantity - returned > 0:
                overdue += 1

        counts.append(overdue)

    if not any(counts):
        return []
    return [_area_dataset('延滞件数', counts, CRITICAL_COLOR, CRITICAL_FILL)]


@login_required
@user_passes_test(is_admin)
def admin_dashboard_view(request: HttpRequest) -> HttpResponse:
    rentals = Rental.objects.select_related('item').all()
    labels, datasets = monthly_rental_flow(rentals)

    return render(request, 'inventory/admin_dashboard.html', {
        'labels': labels,
        'datasets': datasets,
        'utilization_datasets': monthly_utilization(labels),
        'overdue_datasets': monthly_overdue(labels),
    })

@login_required
def user_dashboard_view(request: HttpRequest) -> HttpResponse:
    items = with_item_availability(
        InventoryItem.objects.filter(added_by=request.user)
    ).order_by('name')
    rentals = list(with_rental_outstanding(
        Rental.objects.filter(user=request.user).select_related('item')
    ).order_by('-rental_date'))

    # 返却期限までの残日数。グラフより先に見たい情報なので一覧に出す。
    today = timezone.localdate()
    for rental in rentals:
        if rental.outstanding_quantity > 0 and rental.expected_return_date:
            rental.days_until_due = (rental.expected_return_date - today).days
        else:
            rental.days_until_due = None

    labels, datasets = monthly_rental_flow(rentals)

    return render(request, 'inventory/user_dashboard.html', {
        'labels': labels,
        'datasets': datasets,
        'rentals': rentals,
        'items': items,
    })

@login_required
def redirect_after_login(request: HttpRequest) -> HttpResponseRedirect:
    if request.user.is_staff:
        return redirect('admin_dashboard')  
    else:
        return redirect('user_dashboard')

# 一覧表示ビュー
@login_required
def item_list(request: HttpRequest) -> HttpResponse:
    if request.user.is_staff:
        return HttpResponseForbidden("管理者ユーザーはこのページにアクセスできません。")

    form = ItemSearchForm(request.GET or None)  # GETパラメータでフォームを初期化
    # 空き数は保存されていないので導出して付与する
    # ORDER BY を省くと DB の都合で順序が変わる。備品名の昇順で固定する。
    items = with_item_availability(
        InventoryItem.objects.filter(is_available=True)
    ).order_by('name')

    if form.is_valid():
        query = form.cleaned_data.get('query')
        stock_filter = form.cleaned_data.get('stock_filter')

        if query:
            items = items.filter(
                Q(name__icontains=query)
                | Q(category__icontains=query)
                | Q(description__icontains=query)
            )

        if stock_filter == 'in_stock':
            items = items.filter(available_quantity__gt=0)
        elif stock_filter == 'out_of_stock':
            items = items.filter(available_quantity__lte=0)

    context = {
        'form': form,
        'items': items,
    }
    return render(request, 'inventory/item_list.html', context)

# 詳細表示ビュー
@login_required
def item_detail(request, pk):
    if request.user.is_staff:
        return HttpResponseForbidden("管理者ユーザーはこのページにアクセスできません。")
    
    item = get_object_or_404(with_item_availability(InventoryItem.objects.all()), pk=pk)
    return render(request, 'inventory/item_detail.html', {'item': item})

# 登録
@login_required
@user_passes_test(is_general_user)
def item_create(request):
    if request.method == 'POST':
        form = InventoryItemForm(request.POST)
        if form.is_valid():
            item = form.save(commit=False)
            item.added_by = request.user
            item.save()
            return redirect('item_detail', pk=item.pk)  # 備品一覧にリダイレクト
    else:
        form = InventoryItemForm()
    return render(request, 'inventory/item_form.html', {
        'form': form, 'title': '備品の登録', 'submit_label': '登録',
    })

# 編集
@login_required
def item_update(request, pk):
    item = get_object_or_404(InventoryItem, pk=pk, added_by=request.user)
    if request.method == 'POST':
        form = InventoryItemForm(request.POST, instance=item)
        if form.is_valid():
            form.save()
            return redirect('user_dashboard')
    else:
        form = InventoryItemForm(instance=item)
    return render(request, 'inventory/item_form.html', {
        'form': form, 'title': '備品の編集', 'submit_label': '更新',
    })

# 削除（確認画面あり）
@login_required
def item_delete(request, pk):
    item = get_object_or_404(InventoryItem, pk=pk, added_by=request.user)
    if request.method == 'POST':
        item.delete()
        return redirect('user_dashboard')
    return render(request, 'inventory/item_confirm_delete.html', {'item': item})

@login_required
@transaction.atomic
def rental_create(request: HttpRequest, item_id: Optional[int] = None) -> HttpResponse:
    item: Optional[InventoryItem] = None
    if item_id:
        # POST時は行ロックを取得し、在庫チェックと更新の間に他のリクエストが
        # 割り込んで在庫がマイナスになる競合状態を防ぐ
        if request.method == 'POST':
            item = get_object_or_404(InventoryItem.objects.select_for_update(), pk=item_id)
        else:
            item = get_object_or_404(InventoryItem, pk=item_id)

    if request.method == 'POST':
        # item を initial に渡す（cleanメソッドで使用）
        form = RentalForm(request.POST, initial={'item': item})
        if form.is_valid():
            rental = form.save(commit=False)
            rental.item = item
            rental.user = request.user
            rental.status = 'borrowed'

            # 空き数は保存値ではなく導出値。行ロックを取った後に数え直す。
            # フォームの検証を通ってからここに来るまでに、他の人が
            # 借りてしまっている可能性があるため。
            available = available_quantity(item)
            if rental.quantity > available:
                # 画面から追い出さず、入力内容を保ったままエラーを出す
                form.add_error('quantity', f'現在の貸出可能数は {available} 個です。')
            else:
                # 貸出イベントを1件積むだけ。在庫カウンタは持たない。
                rental.save()

                messages.success(
                    request,
                    f"{rental.item.name} を貸し出しました（予定返却日: {rental.expected_return_date}）。"
                )
                return redirect('user_dashboard')
    else:
        # GETリクエスト時にも item を initial に渡す
        form = RentalForm(initial={'item': item})

    return render(request, 'inventory/rental_create.html', {
        'form': form,
        'item': item,
        'available': available_quantity(item) if item else 0,
    })

@login_required
def rental_list(request: HttpRequest) -> HttpResponse:
    rentals = Rental.objects.all().order_by('-rental_date')
    return render(request, 'inventory/rental_list.html', {'rentals': rentals})

@login_required
@transaction.atomic
def return_item(request: HttpRequest, rental_id: int) -> HttpResponseRedirect:
    # 二重返却を防ぐため貸出の行ロックを取ってから未返却数を数え直す
    rental = get_object_or_404(
        Rental.objects.select_for_update(), id=rental_id, user=request.user
    )

    if request.method == 'POST':
        outstanding = outstanding_quantity(rental)

        if outstanding > 0:
            # 返却イベントを1件積む。rental.quantity（＝借りた数）は履歴なので触らない。
            ReturnLog.objects.create(
                rental=rental, returned_quantity=1, returned_by=request.user
            )
            remaining = outstanding - 1

            if remaining == 0:
                rental.status = 'returned'
                # localdate() を使う。now().date() だとUTC日付になり、
                # 日本時間の早朝に返却した分が前日として記録されてしまう。
                rental.return_date = timezone.localdate()
                rental.save(update_fields=['status', 'return_date'])
                messages.success(request, f"{rental.item.name}をすべて返却しました。")
            else:
                messages.success(
                    request,
                    f"{rental.item.name}を1個返却しました。残り{remaining}個貸出中です。"
                )

    return redirect('user_dashboard')

@login_required
def all_rental_history_view(request: HttpRequest) -> HttpResponse:
    if not request.user.is_staff:
        return HttpResponseForbidden("このページは管理者のみアクセス可能です。")
    
    rentals, selected = _apply_history_filters(
        request,
        with_rental_outstanding(Rental.objects.select_related('user', 'item')),
    )

    # 選んでも必ず0件になる選択肢は出さない。貸出実績のある利用者だけに絞る。
    # is_staff で除くのではなく実績で絞るのは、管理者が借りた場合にも
    # 選べるようにするため。並び順も固定する（未指定だと毎回入れ替わりうる）。
    users = User.objects.filter(rental__isnull=False).distinct().order_by('username')
    items = InventoryItem.objects.filter(rental__isnull=False).distinct().order_by('name')

    return render(request, 'inventory/all_rental_history.html', {
        'rentals': rentals.order_by('-rental_date'),
        'users': users,
        'items': items,
        # ダウンロードのリンクに引き継いで、画面と同じ条件で出力させる
        'query_string': request.GET.urlencode(),
        **selected,
    })


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_aware(value: str, days: int = 0):
    """'YYYY-MM-DD' を、現在のタイムゾーンでの日時に直す。

    naive な datetime のまま絞り込むと、Django が警告を出したうえで
    UTCとの時差の分だけ境界がずれる。
    """
    try:
        naive = datetime.strptime(value, '%Y-%m-%d') + timedelta(days=days)
    except (TypeError, ValueError):
        return None
    return make_aware(naive)


def _apply_history_filters(request: HttpRequest, rentals):
    """全貸出履歴の絞り込み。画面と3つのエクスポートで共通に使う。

    片方にしか条件が効かないと、画面で1人分に絞ったのにダウンロードは
    全件、というずれが起きる。ファイルを開くまで気づけないので、
    条件はここ1か所に置く。
    """
    selected = {
        'selected_user': _as_int(request.GET.get('user')),
        'selected_item': _as_int(request.GET.get('item')),
        'selected_status': request.GET.get('status') or '',
        'start_date': request.GET.get('start_date') or '',
        'end_date': request.GET.get('end_date') or '',
    }

    if selected['selected_user']:
        rentals = rentals.filter(user_id=selected['selected_user'])
    if selected['selected_item']:
        rentals = rentals.filter(item_id=selected['selected_item'])
    if selected['selected_status']:
        rentals = rentals.filter(status=selected['selected_status'])

    start = _as_aware(selected['start_date'])
    if start:
        rentals = rentals.filter(rental_date__gte=start)
    # 終了日は「翌日の0:00未満」とし、その日のうちの貸出も対象に含める
    end = _as_aware(selected['end_date'], days=1)
    if end:
        rentals = rentals.filter(rental_date__lt=end)

    return rentals, selected

# ---- 貸出履歴の出力（CSV / Excel / PDF で共通） ----

EXPORT_COLUMNS = ['備品名', '数量', '未返却', '貸出日', '返却予定日', '返却日', 'ステータス']


def _export_rows(rentals, include_user: bool = False):
    """3つの出力形式で共通の表データを作る。

    日付は文字列ではなく date のまま返し、整形は各形式に任せる。
    Excel に文字列として書き込むと、日付での並べ替えや絞り込みが
    できなくなるため。

    「未返却」列を出すのは、3個借りて1個返した状態が貸出数だけでは
    表現できないため。画面には出している情報が出力にだけ無かった。
    """
    headers = (['ユーザー名'] if include_user else []) + EXPORT_COLUMNS
    status_labels = dict(Rental.STATUS_CHOICES)

    rows = []
    for rental in with_rental_outstanding(rentals):
        row = [rental.user.username] if include_user else []
        row += [
            rental.item.name,
            rental.quantity,
            rental.outstanding_quantity,
            localtime(rental.rental_date).date() if rental.rental_date else None,
            rental.expected_return_date,
            rental.return_date,
            status_labels.get(rental.status, rental.status),
        ]
        rows.append(row)
    return headers, rows


def _text_rows(rows, blank: str):
    """CSV と PDF 向けに、各セルを文字列へ直す。

    未返却の行は返却日が None になる。CSV では空欄のままにする
    （「未返却」と書き込むと日付の列でなくなり、表計算ソフト側で
    日付として扱えなくなる）。貸出中かどうかはステータス列と未返却列が
    示すので情報は落ちない。PDF は読むための印刷物なので記号で埋める。
    """
    return [
        [
            value.strftime('%Y/%m/%d') if isinstance(value, date)
            else (blank if value is None else value)
            for value in row
        ]
        for row in rows
    ]


def _csv_response(headers, rows, filename: str) -> HttpResponse:
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.write('﻿')  # Excelでの文字化けを防ぐ

    writer = csv.writer(response)
    writer.writerow(headers)
    for row in _text_rows(rows, blank=''):
        writer.writerow(row)
    return response


def _display_width(value) -> int:
    """全角を2文字分として数えた表示幅。Excelの列幅を決めるのに使う。"""
    if value is None:
        return 0
    text = value.strftime('%Y/%m/%d') if isinstance(value, date) else str(value)
    return sum(2 if unicodedata.east_asian_width(ch) in 'WF' else 1 for ch in text)


def _excel_response(headers, rows, filename: str, sheet_title: str) -> HttpResponse:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_title

    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append(row)  # date はそのまま渡し、日付セルとして書き込ませる

    for column_cells in ws.iter_cols(min_row=2):
        for cell in column_cells:
            if isinstance(cell.value, date):
                cell.number_format = 'yyyy/mm/dd'

    ws.freeze_panes = 'A2'  # 行数が多いので見出し行を固定する

    # 一律20文字だと日本語の備品名が切れるので、中身に合わせて決める
    for index, header in enumerate(headers, start=1):
        widths = [_display_width(header)]
        widths += [_display_width(row[index - 1]) for row in rows]
        ws.column_dimensions[get_column_letter(index)].width = min(max(widths) + 4, 40)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response


def _pdf_font_url() -> str:
    """PDFに埋め込む日本語フォントのURL。

    テンプレートに本番の絶対パスを直書きせず、STATIC_ROOT から組み立てる。
    as_uri() を使うのは、Windows では 'file://' と文字列連結しても
    区切りが \\ のまま残り、正しいURIにならないため。

    この値はテンプレートの <style> に埋める。WeasyPrint は write_pdf() の
    stylesheets= で渡した CSS 内の @font-face を読み込まず、しかも警告を
    出さずに既定のフォントへ差し替えてしまう（日本語が豆腐になる）。
    """
    font_path = Path(settings.STATIC_ROOT) / 'fonts' / 'NotoSansCJKjp-Regular.otf'
    return font_path.as_uri()


def _pdf_response(request, title: str, headers, rows, filename: str) -> HttpResponse:
    base_url = request.build_absolute_uri('/')
    html_string = render_to_string(
        'inventory/rental_export_pdf.html',
        {
            'title': title,
            'headers': headers,
            'rows': _text_rows(rows, blank='―'),
            'font_url': _pdf_font_url(),
        },
    )
    pdf = HTML(string=html_string, base_url=base_url).write_pdf()
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _own_rentals(user):
    # 3形式で同じ並び。順序を指定しないと出力のたびに行順が変わる。
    return (
        Rental.objects.filter(user=user)
        .select_related('item')
        .order_by('-rental_date')
    )


def _all_rentals(request: HttpRequest):
    """全ユーザー分。画面と同じ絞り込みを適用して出力する。"""
    rentals, _ = _apply_history_filters(
        request, Rental.objects.select_related('user', 'item')
    )
    return rentals.order_by('user__username', '-rental_date')


@login_required
def export_rentals_csv(request: HttpRequest) -> HttpResponse:
    headers, rows = _export_rows(_own_rentals(request.user))
    return _csv_response(headers, rows, 'rental_history.csv')


@login_required
def export_rentals_excel(request: HttpRequest) -> HttpResponse:
    headers, rows = _export_rows(_own_rentals(request.user))
    return _excel_response(headers, rows, 'rental_history.xlsx', 'Rental History')


@login_required
def export_rentals_pdf(request: HttpRequest) -> HttpResponse:
    headers, rows = _export_rows(_own_rentals(request.user))
    return _pdf_response(
        request,
        f'{request.user.username}さんの貸出履歴',
        headers, rows, 'rental_history.pdf',
    )


@staff_member_required
def export_all_rentals_csv(request):
    headers, rows = _export_rows(_all_rentals(request), include_user=True)
    return _csv_response(headers, rows, 'all_rental_history.csv')


@staff_member_required
def export_all_rentals_excel(request):
    headers, rows = _export_rows(_all_rentals(request), include_user=True)
    return _excel_response(
        headers, rows, 'all_rental_history.xlsx', 'All Rental History'
    )


@staff_member_required
def export_all_rentals_pdf(request: HttpRequest) -> HttpResponse:
    headers, rows = _export_rows(_all_rentals(request), include_user=True)
    return _pdf_response(
        request, '全ユーザーの貸出履歴', headers, rows, 'all_rental_history.pdf',
    )


def home(request: HttpRequest) -> HttpResponseRedirect:
    if request.user.is_authenticated:
        if request.user.is_staff:
            return redirect('admin_dashboard')
        else:
            return redirect('user_dashboard')
    return redirect('login')

class SignupView(View):
    def dispatch(self, request, *args, **kwargs):
        if not settings.DEBUG:
            return HttpResponseForbidden("本番環境では新規登録できません。")
        return super().dispatch(request, *args, **kwargs)
    