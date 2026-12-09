from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
import datetime


def default_rental_date():
    return timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

class InventoryItem(models.Model):
    name = models.CharField(max_length=100)
    category = models.CharField(max_length=50)
    total_quantity = models.PositiveIntegerField(
        verbose_name='保有総数',
        help_text='保有している総数。貸出・返却では変化しない。'
                  '空き数は「保有総数 − 貸出中数」として導出する。',
    )
    location = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    is_available = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    added_by = models.ForeignKey(User, on_delete=models.CASCADE) 

    def __str__(self):
        return f"{self.name} (保有{self.total_quantity})"

class Rental(models.Model):
    STATUS_CHOICES = [
        ('borrowed', '貸出中'),
        ('returned', '返却済み'),
    ]

    item = models.ForeignKey('InventoryItem', on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(
        verbose_name='貸出数',
        help_text='貸し出した数。返却しても減らさない（履歴として不変）。'
                  '未返却数は「貸出数 − ReturnLog の合計」として導出する。',
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    expected_return_date = models.DateField(null=False, blank=False)
    rental_date = models.DateTimeField(default=timezone.now)
    return_date = models.DateField(null=True, blank=True) 
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='borrowed')

    def __str__(self):
        # 時刻も含めて表示
        return f"{self.item.name} : {self.user.username} : {self.rental_date.strftime('%Y/%m/%d %H:%M')} :（{self.get_status_display()}）"
    
class ReturnLog(models.Model):
    rental = models.ForeignKey('Rental', on_delete=models.CASCADE, related_name='return_logs')
    returned_quantity = models.PositiveIntegerField()
    returned_at = models.DateTimeField(auto_now_add=True)
    returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    def __str__(self):
        return f"{self.rental.item.name} - {self.returned_quantity}個返却 ({self.returned_at.strftime('%Y/%m/%d %H:%M')})"
    
