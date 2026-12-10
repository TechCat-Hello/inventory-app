from datetime import timedelta

from django import forms
from .models import InventoryItem, Rental
from .selectors import available_quantity
from django.utils import timezone

class InventoryItemForm(forms.ModelForm):
    """備品の登録・編集フォーム。

    画面に出る文言はモデルの verbose_name / help_text ではなくここに置く。
    モデル側の記述は「貸出・返却では変化しない」といった不変条件を残した
    開発者向けのもので、利用者に見せる説明とは目的が違うため。
    """

    class Meta:
        model = InventoryItem
        fields = ['name', 'category', 'total_quantity', 'location', 'description', 'is_available']
        labels = {
            'name': '備品名',
            'category': 'カテゴリ',
            'total_quantity': '保有総数',
            'location': '保管場所',
            'description': '説明',
            'is_available': '貸出可能として一覧に表示する',
        }
        help_texts = {
            'total_quantity': '貸出中の数を含めた、保有している総数を入力してください。',
            'is_available': 'チェックを外すと、備品一覧に表示されず貸出もできなくなります。',
        }
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'category': forms.TextInput(attrs={'class': 'form-control'}),
            'total_quantity': forms.NumberInput(attrs={'class': 'form-control', 'min': 1}),
            'location': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 4}),
            'is_available': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

class ItemSearchForm(forms.Form):
    query = forms.CharField(
        required=False,
        label='検索',
        # 何を検索できるかは画面上に出ていないので、プレースホルダで示す
        widget=forms.TextInput(attrs={'placeholder': '備品名・カテゴリ・説明'}),
    )
    stock_filter = forms.ChoiceField(
        required=False,
        label='在庫',
        choices=[
            ('', 'すべて'),         # デフォルト：フィルタなし
            ('in_stock', '在庫あり'),
            ('out_of_stock', '在庫なし')
        ]
    )

class RentalForm(forms.ModelForm):
    # quantity をここで宣言し直しているのは、モデルの PositiveIntegerField から
    # 作ると min_value=0 になり、0個の貸出が通ってしまうため。Meta.widgets で
    # min=1 を指定しても、フィールド側の min_value=0 に上書きされる。
    quantity = forms.IntegerField(
        min_value=1,
        label='数量',
        widget=forms.NumberInput(attrs={'class': 'form-control'}),
    )
    expected_return_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        label='予定返却日',
        required=True,
    )

    class Meta:
        model = Rental
        fields = ['quantity', 'expected_return_date']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        today = timezone.localdate()
        # 過去の日付は clean で弾くが、そもそも選べないようにしておく
        self.fields['expected_return_date'].widget.attrs['min'] = today.isoformat()
        self.initial.setdefault('expected_return_date', today + timedelta(days=7))

        # 何個まで借りられるかを入力欄の制約とヘルプの両方に出す。
        # 画面に書いていないと、超過して初めてエラーで知ることになる。
        item = self.initial.get('item')
        if item is not None:
            available = available_quantity(item)
            self.fields['quantity'].widget.attrs['max'] = available
            self.fields['quantity'].help_text = f'貸出可能: {available} 個'

    def clean(self):
        cleaned_data = super().clean()
        item = self.initial.get('item')  # モデルにない item は initial から取得
        quantity = cleaned_data.get('quantity')

        if item and quantity:
            # 空き数は保存値ではなく導出値
            available = available_quantity(item)
            if quantity > available:
                raise forms.ValidationError(
                    f"在庫数({available})を超える貸し出しはできません。"
                )

        return cleaned_data

    def clean_expected_return_date(self):
        expected_return_date = self.cleaned_data.get('expected_return_date')
        if not expected_return_date:
            raise forms.ValidationError('返却予定日を入力してください。')
        if expected_return_date < timezone.localdate():
            raise forms.ValidationError('返却日は今日以降の日付を指定してください。')
        return expected_return_date
