"""可変カウンタを廃止し、在庫を貸出・返却イベントから導出する形に移行する。

移行前後で各フィールドの意味が変わる。

    InventoryItem.quantity  … 現在の空き数（貸出で減り、返却で増えていた）
        → InventoryItem.total_quantity … 保有総数（貸出・返却では変化しない）

    Rental.quantity … 残りの貸出中数（返却のたびに削られていた）
        → Rental.quantity … 借りた数（履歴として不変）

空き数は「保有総数 − (貸出数の合計 − 返却数の合計)」として導出されるため、
移行の前後で画面に出る空き数は変わらない。
"""
from collections import defaultdict

from django.db import migrations, models


def restore_immutable_quantities(apps, schema_editor):
    InventoryItem = apps.get_model('inventory', 'InventoryItem')
    Rental = apps.get_model('inventory', 'Rental')
    ReturnLog = apps.get_model('inventory', 'ReturnLog')

    # 1) 保有総数 = 移行前の空き数 + 現在貸し出されている数
    #    Rental.quantity を書き換える前に計算すること。順序が逆だと
    #    返却済みの分まで足してしまい、保有総数が過大になる。
    outstanding_per_item = defaultdict(int)
    for item_id, quantity in Rental.objects.values_list('item_id', 'quantity'):
        outstanding_per_item[item_id] += quantity

    for item in InventoryItem.objects.all():
        item.total_quantity += outstanding_per_item.get(item.id, 0)
        item.save(update_fields=['total_quantity'])

    # 2) 借りた数 = 移行前の残数 + これまでに返却された数
    returned_per_rental = defaultdict(int)
    for rental_id, quantity in ReturnLog.objects.values_list('rental_id', 'returned_quantity'):
        returned_per_rental[rental_id] += quantity

    for rental in Rental.objects.all():
        returned = returned_per_rental.get(rental.id, 0)
        if returned:
            rental.quantity += returned
            rental.save(update_fields=['quantity'])


def collapse_to_counters(apps, schema_editor):
    """逆方向。保存された事実から、移行前の可変カウンタの値を再現する。"""
    InventoryItem = apps.get_model('inventory', 'InventoryItem')
    Rental = apps.get_model('inventory', 'Rental')
    ReturnLog = apps.get_model('inventory', 'ReturnLog')

    returned_per_rental = defaultdict(int)
    for rental_id, quantity in ReturnLog.objects.values_list('rental_id', 'returned_quantity'):
        returned_per_rental[rental_id] += quantity

    # 1) 空き数 = 保有総数 − 未返却数の合計（Rental を戻す前に計算する）
    outstanding_per_item = defaultdict(int)
    for rental_id, item_id, quantity in Rental.objects.values_list('id', 'item_id', 'quantity'):
        outstanding_per_item[item_id] += quantity - returned_per_rental.get(rental_id, 0)

    for item in InventoryItem.objects.all():
        item.total_quantity -= outstanding_per_item.get(item.id, 0)
        item.save(update_fields=['total_quantity'])

    # 2) 残数 = 借りた数 − 返却された数
    for rental in Rental.objects.all():
        returned = returned_per_rental.get(rental.id, 0)
        if returned:
            rental.quantity -= returned
            rental.save(update_fields=['quantity'])


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0018_alter_rental_rental_date'),
    ]

    operations = [
        migrations.RenameField(
            model_name='inventoryitem',
            old_name='quantity',
            new_name='total_quantity',
        ),
        migrations.AlterField(
            model_name='inventoryitem',
            name='total_quantity',
            field=models.PositiveIntegerField(
                help_text='保有している総数。貸出・返却では変化しない。'
                          '空き数は「保有総数 − 貸出中数」として導出する。',
                verbose_name='保有総数',
            ),
        ),
        migrations.AlterField(
            model_name='rental',
            name='quantity',
            field=models.PositiveIntegerField(
                help_text='貸し出した数。返却しても減らさない（履歴として不変）。'
                          '未返却数は「貸出数 − ReturnLog の合計」として導出する。',
                verbose_name='貸出数',
            ),
        ),
        migrations.RunPython(restore_immutable_quantities, collapse_to_counters),
    ]
