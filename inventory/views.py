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
from django.utils.timezone import localtime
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

# グラフの系列色。系列が増えても色を生成せず、上限を超えた分は「その他」に畳む。
CHART_COLORS = [
    'rgba(255, 99, 132, 0.7)',
    'rgba(54, 162, 235, 0.7)',
    'rgba(255, 206, 86, 0.7)',
    'rgba(75, 192, 192, 0.7)',
    'rgba(153, 102, 255, 0.7)',
    'rgba(255, 159, 64, 0.7)',
    'rgba(199, 199, 199, 0.7)',
    'rgba(83, 102, 255, 0.7)',
]
OTHER_COLOR = 'rgba(140, 140, 140, 0.7)'
MAX_CHART_SERIES = len(CHART_COLORS)


def _month_key(dt) -> str:
    """aware な日時をローカルタイム（Asia/Tokyo）の年月キーに変換する。

    localtime() を挟まないとUTCの月で集計され、月初・月末の貸出が
    隣の月に落ちる。
    """
    return localtime(dt).strftime('%Y-%m')


def _month_range(month_keys) -> list:
    """最小月から最大月までを、データのない月も含めて連続で並べる。"""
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
    return labels


def _dataset(label: str, data: list, color: str) -> Dict[str, Any]:
    return {
        'label': label,
        'data': data,
        'backgroundColor': color,
        'borderColor': color.replace('0.7', '1'),
        'borderWidth': 1,
    }


def monthly_rental_flow(rentals):
    """月別の貸出実績（フロー）を品目別に集計する。

    rental_date の月に rental.quantity を計上する。rental.quantity は
    「借りた数」であって返却では変化しないため、一度確定した月の値は
    あとから何をしても動かない。
    """
    per_month: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    item_totals: Dict[str, int] = defaultdict(int)

    for rental in rentals:
        if not rental.rental_date:
            continue
        month = _month_key(rental.rental_date)
        per_month[month][rental.item.name] += rental.quantity
        item_totals[rental.item.name] += rental.quantity

    labels = _month_range(per_month.keys())

    # 貸出実績の多い順に色を割り当て、上限を超えた品目は「その他」にまとめる
    ranked = sorted(item_totals, key=lambda name: (-item_totals[name], name))
    shown, folded = ranked[:MAX_CHART_SERIES], ranked[MAX_CHART_SERIES:]

    datasets = [
        _dataset(name, [per_month[m].get(name, 0) for m in labels], CHART_COLORS[idx])
        for idx, name in enumerate(shown)
    ]
    if folded:
        datasets.append(_dataset(
            'その他',
            [sum(per_month[m].get(name, 0) for name in folded) for m in labels],
            OTHER_COLOR,
        ))

    totals = [sum(per_month[m].values()) for m in labels]
    return labels, datasets, totals


@login_required
@user_passes_test(is_admin)
def admin_dashboard_view(request: HttpRequest) -> HttpResponse:
    rentals = Rental.objects.select_related('item').all()
    labels, datasets, totals = monthly_rental_flow(rentals)

    return render(request, 'inventory/admin_dashboard.html', {
        'labels': labels,
        'datasets': datasets,
        'data': totals,
    })

@login_required
def user_dashboard_view(request: HttpRequest) -> HttpResponse:
    items = with_item_availability(InventoryItem.objects.filter(added_by=request.user))
    rentals = with_rental_outstanding(
        Rental.objects.filter(user=request.user).select_related('item')
    ).order_by('-rental_date')

    labels, datasets, totals = monthly_rental_flow(rentals)

    return render(request, 'inventory/user_dashboard.html', {
        'labels': labels,
        'datasets': datasets,
        'data': totals,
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
    items = with_item_availability(InventoryItem.objects.filter(is_available=True))

    if form.is_valid():
        query = form.cleaned_data.get('query')
        stock_filter = form.cleaned_data.get('stock_filter')

        if query:
            items = items.filter(
                Q(name__icontains=query) | Q(description__icontains=query)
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
    return render(request, 'inventory/item_form.html', {'form': form, 'title': '備品登録'})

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
    return render(request, 'inventory/item_form.html', {'form': form, 'title': '備品編集'})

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
            available = available_quantity(item)
            if rental.quantity > available:
                messages.error(request, f"在庫数（{available}個）より多くは貸し出せません。")
                return redirect('user_dashboard')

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

    return render(request, 'inventory/rental_create.html', {'form': form, 'item': item})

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

    users = User.objects.all()
    items = InventoryItem.objects.all()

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
    rentals = Rental.objects.filter(user=request.user)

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
    rentals = Rental.objects.filter(user=request.user)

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
    rentals = Rental.objects.filter(user=request.user).order_by('-rental_date')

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
    rentals = Rental.objects.select_related('user', 'item').all()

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
    rentals = Rental.objects.select_related('user', 'item').all()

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
    rentals = Rental.objects.all().order_by('user__username', '-rental_date')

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
    