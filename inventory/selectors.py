"""在庫・貸出状況の導出ロジック。

このアプリが事実として保存するのは次の3つだけで、それ以外は全てここで導出する。

    - InventoryItem.total_quantity … 保有総数
    - Rental (quantity, rental_date) … 貸出イベント
    - ReturnLog (returned_quantity, returned_at) … 返却イベント

「現在の空き数」や「貸出中数」を可変カウンタとして保存しないのは、
カウンタを更新すると過去の集計値まで一緒に書き換わってしまうため。
導出であれば、過去のどの時点を再計算しても同じ値になる。
"""
from django.db.models import F, IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from .models import InventoryItem, Rental, ReturnLog


def _coalesced_subquery(queryset):
    return Coalesce(Subquery(queryset, output_field=IntegerField()), Value(0))


def with_rental_outstanding(queryset):
    """Rental に returned_total と outstanding_quantity を付与する。

    outstanding_quantity = まだ返却されていない数。
    """
    returned = (
        ReturnLog.objects
        .filter(rental=OuterRef('pk'))
        .values('rental')
        .annotate(total=Sum('returned_quantity'))
        .values('total')
    )
    return queryset.annotate(
        returned_total=_coalesced_subquery(returned),
    ).annotate(
        outstanding_quantity=F('quantity') - F('returned_total'),
    )


def with_item_availability(queryset):
    """InventoryItem に貸出中数と空き数を付与する。

    available_quantity = total_quantity - outstanding_quantity

    Rental と ReturnLog を同時に JOIN すると行が重複して合計が狂うため、
    それぞれ独立した相関サブクエリとして集計してから引き算する。
    """
    lent = (
        Rental.objects
        .filter(item=OuterRef('pk'))
        .values('item')
        .annotate(total=Sum('quantity'))
        .values('total')
    )
    returned = (
        ReturnLog.objects
        .filter(rental__item=OuterRef('pk'))
        .values('rental__item')
        .annotate(total=Sum('returned_quantity'))
        .values('total')
    )
    return queryset.annotate(
        lent_total=_coalesced_subquery(lent),
        returned_total=_coalesced_subquery(returned),
    ).annotate(
        outstanding_quantity=F('lent_total') - F('returned_total'),
    ).annotate(
        available_quantity=F('total_quantity') - F('outstanding_quantity'),
    )


def available_quantity(item):
    """1件分の空き数を返す。

    貸出時の在庫チェック用。必ず select_for_update() で item の行ロックを
    取ったあと、同じトランザクション内で呼ぶこと。
    """
    return (
        with_item_availability(InventoryItem.objects.filter(pk=item.pk))
        .values_list('available_quantity', flat=True)
        .first()
    )


def outstanding_quantity(rental):
    """1件の貸出について、まだ返却されていない数を返す。"""
    return (
        with_rental_outstanding(Rental.objects.filter(pk=rental.pk))
        .values_list('outstanding_quantity', flat=True)
        .first()
    )
