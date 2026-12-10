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
from weasyprint import HTML, CSS
from django.contrib.admin.views.decorators import staff_member_required
from django.utils.timezone import localtime, make_aware
import calendar
from collections import defaultdict
from django.views import View
from datetime import datetime, timedelta
from django.conf import settings
import os
import logging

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
    
    rentals = Rental.objects.select_related('user', 'item').order_by('-rental_date')

    # フィルター用パラメータを取得
    user_id = request.GET.get('user')
    item_id = request.GET.get('item')
    status = request.GET.get('status')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    if user_id:
        try:
            user_id_int = int(user_id)
            rentals = rentals.filter(user_id=user_id_int)
        except ValueError:
            pass

    if item_id:
        try:
            item_id_int = int(item_id)
            rentals = rentals.filter(item_id=item_id_int)
        except ValueError:
            pass

    if status:
        rentals = rentals.filter(status=status)

    if start_date:
        try:
            start_date_obj = datetime.strptime(start_date, '%Y-%m-%d')
            rentals = rentals.filter(rental_date__gte=start_date_obj)
        except ValueError:
            pass

    if end_date:
        try:
            end_date_obj = datetime.strptime(end_date, '%Y-%m-%d') + timedelta(days=1)
            rentals = rentals.filter(rental_date__lt=end_date_obj)  # "翌日の0:00"未満を対象に含める
        except ValueError:
            pass

    # 絞り込みの選択肢も並び順を固定する（未指定だと表示のたびに入れ替わりうる）
    users = User.objects.order_by('username')
    items = InventoryItem.objects.order_by('name')

    return render(request, 'inventory/all_rental_history.html', {
        'rentals': rentals,
        'users': users,
        'items': items,
        'selected_user': user_id or '',
        'selected_item': item_id or '',
        'selected_status': status or '',
        'start_date': start_date or '',
        'end_date': end_date or '',
    })

@login_required
def export_rentals_csv(request: HttpRequest) -> HttpResponse:
    # PDF版と同じ並び。順序を指定しないと出力のたびに行順が変わる。
    rentals = (
        Rental.objects.filter(user=request.user)
        .select_related('item')
        .order_by('-rental_date')
    )

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="rental_history.csv"'

    response.write('\ufeff')  # Excel用のBOM

    writer = csv.writer(response)
    writer.writerow(['アイテム名', '数量', '貸出日', '返却予定日', '返却日', 'ステータス'])

    for rental in rentals:
        writer.writerow([
            rental.item.name,
            rental.quantity,
            rental.rental_date.strftime('%Y-%m-%d') if rental.rental_date else '',
            rental.expected_return_date.strftime('%Y-%m-%d') if rental.expected_return_date else '',
            rental.return_date.strftime('%Y-%m-%d') if rental.return_date else '未返却',
            dict(Rental.STATUS_CHOICES).get(rental.status, rental.status),
        ])

    return response

@login_required
def export_rentals_excel(request: HttpRequest) -> HttpResponse:
    rentals = (
        Rental.objects.filter(user=request.user)
        .select_related('item')
        .order_by('-rental_date')
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Rental History"

    headers = ['アイテム名', '数量', '貸出日', '返却予定日', '返却日', 'ステータス']
    ws.append(headers)

    for rental in rentals:
        ws.append([
            rental.item.name,
            rental.quantity,
            rental.rental_date.strftime("%Y/%m/%d") if rental.rental_date else '',
            rental.expected_return_date.strftime("%Y/%m/%d") if rental.expected_return_date else '',
            rental.return_date.strftime("%Y/%m/%d") if rental.return_date else '未返却',
            dict(Rental.STATUS_CHOICES).get(rental.status, rental.status),
        ])

    for i in range(1, len(headers)+1):
        ws.column_dimensions[get_column_letter(i)].width = 20

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="rental_history.xlsx"'
    wb.save(response)
    return response

@login_required
def export_rentals_pdf(request: HttpRequest) -> HttpResponse:
    rentals = (
        Rental.objects.filter(user=request.user)
        .select_related('item')
        .order_by('-rental_date')
    )

    base_url = request.build_absolute_uri('/')
    context = {
        'rentals': rentals,
        'user': request.user,
        'base_url': base_url,
    }

    # HTML をテンプレートから生成
    html_string = render_to_string('inventory/rental_history_pdf.html', context)

    # フォントファイルのパス
    font_path = os.path.join(settings.STATIC_ROOT, 'fonts', 'NotoSansCJKjp-Regular.otf')

    # カスタムCSS（フォント埋め込み）
    css = CSS(string=f"""
        @font-face {{
            font-family: 'Noto Sans CJK JP';
            src: url('file://{font_path}') format('opentype');
        }}
        body {{
            font-family: 'Noto Sans CJK JP', sans-serif;
            font-size: 12px;
        }}
        h1 {{
            text-align: center;
            margin-bottom: 20px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
        }}
        th, td {{
            border: 1px solid #000;
            padding: 8px;
            text-align: left;
        }}
        th {{
            background-color: #f2f2f2;
        }}
    """)

    # PDF を生成
    html = HTML(string=html_string, base_url=base_url)
    pdf = html.write_pdf(stylesheets=[css])

    # PDF をレスポンスとして返す
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="rental_history.pdf"'
    return response

@staff_member_required
def export_all_rentals_csv(request):
    # PDF版と同じ「利用者ごと・新しい順」。3つの出力形式で中身を揃える。
    rentals = Rental.objects.select_related('user', 'item').order_by(
        'user__username', '-rental_date'
    )

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="all_rental_history.csv"'
    response.write('\ufeff')  

    writer = csv.writer(response)
    writer.writerow(['ユーザー名', 'アイテム名', '数量', '貸出日', '返却予定日', '返却日', 'ステータス'])

    for rental in rentals:
        writer.writerow([
            rental.user.username,
            rental.item.name,
            rental.quantity,
            rental.rental_date.strftime("%Y/%m/%d") if rental.rental_date else '',
            rental.expected_return_date.strftime("%Y/%m/%d") if rental.expected_return_date else '',
            rental.return_date.strftime("%Y/%m/%d") if rental.return_date else '未返却',
            dict(Rental.STATUS_CHOICES).get(rental.status, rental.status),
        ])

    return response


@staff_member_required
def export_all_rentals_excel(request):
    rentals = Rental.objects.select_related('user', 'item').order_by(
        'user__username', '-rental_date'
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "All Rental History"

    headers = ['ユーザー名', 'アイテム名', '数量', '貸出日', '返却予定日', '返却日', 'ステータス']
    ws.append(headers)

    for rental in rentals:
        ws.append([
            rental.user.username,
            rental.item.name,
            rental.quantity,
            rental.rental_date.strftime("%Y/%m/%d") if rental.rental_date else '',
            rental.expected_return_date.strftime("%Y/%m/%d") if rental.expected_return_date else '',
            rental.return_date.strftime("%Y/%m/%d") if rental.return_date else '未返却',
            dict(Rental.STATUS_CHOICES).get(rental.status, rental.status),
        ])

    for i in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 20

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="all_rental_history.xlsx"'
    wb.save(response)
    return response


@staff_member_required
def export_all_rentals_pdf(request: HttpRequest) -> HttpResponse:
    rentals = Rental.objects.select_related('user', 'item').order_by(
        'user__username', '-rental_date'
    )

    # ベースURLの取得
    base_url = request.build_absolute_uri('/')
    
    context = {
        'rentals': rentals,
        'current_user': request.user,
    }

    # HTMLをテンプレートから生成
    html_string = render_to_string('inventory/all_rentals_pdf.html', context)

    # フォントファイルの絶対パスを取得
    font_path = os.path.join(settings.STATIC_ROOT, 'fonts', 'NotoSansCJKjp-Regular.otf')
    
    # カスタムCSS（日本語フォントの埋め込み）
    css = CSS(string=f"""
        @font-face {{
            font-family: 'Noto Sans CJK JP';
            src: url('file://{font_path}') format('opentype');
        }}
        body {{
            font-family: 'Noto Sans CJK JP', sans-serif;
            font-size: 12px;
        }}
        h2 {{
            text-align: center;
            margin-bottom: 30px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            margin-top: 20px;
        }}
        th, td {{
            border: 1px solid #000;
            padding: 8px;
            text-align: center;
        }}
        th {{
            background-color: #f2f2f2;
        }}
    """)

    # PDFを生成
    html = HTML(string=html_string, base_url=base_url)
    pdf = html.write_pdf(stylesheets=[css])

    # PDFをレスポンスとして返す
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="all_rental_history.pdf"'
    return response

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
    