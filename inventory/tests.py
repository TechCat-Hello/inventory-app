import threading
import time
from unittest import skipUnless

from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, Client
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import localtime, make_aware
from .models import InventoryItem, Rental, ReturnLog
from .selectors import available_quantity, outstanding_quantity
from .views import monthly_overdue
from datetime import date, datetime, timedelta


class RentalTestCase(TestCase):
    """貸出・返却機能のテストケース"""
    
    def setUp(self):
        """テスト用のデータをセットアップ"""
        # テストユーザーを作成
        self.user = User.objects.create_user(username='testuser', password='testpass123')
        self.admin_user = User.objects.create_user(username='admin', password='adminpass123', is_staff=True)
        
        # テスト用の備品を作成（保有総数10個）
        self.item = InventoryItem.objects.create(
            name='テスト備品',
            category='電子機器',
            total_quantity=10,
            is_available=True,
            added_by=self.user
        )

        self.client = Client()

    def test_rental_decreases_stock(self):
        """テスト1: 貸出機能：貸出可能数が正しく減る"""
        self.client.login(username='testuser', password='testpass123')

        initial_available = available_quantity(self.item)

        # 3個貸し出す
        response = self.client.post(reverse('rental_create', args=[self.item.id]), {
            'quantity': 3,
            'expected_return_date': (date.today() + timedelta(days=7)).strftime('%Y-%m-%d')
        })

        # 空き数が減ったか確認（保有総数は変わらない）
        self.assertEqual(available_quantity(self.item), initial_available - 3)
        self.item.refresh_from_db()
        self.assertEqual(self.item.total_quantity, 10)

    def test_rental_prevents_overselling(self):
        """テスト2: 貸出機能：在庫不足のチェック"""
        self.client.login(username='testuser', password='testpass123')

        # 在庫以上の数量を借りようとする
        response = self.client.post(reverse('rental_create', args=[self.item.id]), {
            'quantity': 100,  # 在庫は10個なので100個は借りられない
            'expected_return_date': (date.today() + timedelta(days=7)).strftime('%Y-%m-%d')
        }, follow=True)

        # リダイレクトされることを確認
        self.assertEqual(response.status_code, 200)

        # 貸出が作られておらず、空き数も減っていないことを確認
        self.assertFalse(Rental.objects.exists())
        self.assertEqual(available_quantity(self.item), 10)

    def test_return_increases_stock(self):
        """テスト3: 返却機能：貸出可能数が戻り、ステータスが更新される"""
        self.client.login(username='testuser', password='testpass123')

        # 1個だけ借りる（全て返却するとstatusがreturnedになる）
        rental = Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=1,
            status='borrowed',
            expected_return_date=date.today() + timedelta(days=7)
        )
        self.assertEqual(available_quantity(self.item), 9)

        # 返却を実行
        self.client.post(reverse('return_item', args=[rental.id]))

        rental.refresh_from_db()
        self.assertEqual(rental.status, 'returned')
        self.assertIsNotNone(rental.return_date)
        # 借りた数は履歴なので返却しても変わらない
        self.assertEqual(rental.quantity, 1)
        self.assertEqual(outstanding_quantity(rental), 0)

        # 返却イベントが1件記録され、空き数が戻っていること
        self.assertEqual(ReturnLog.objects.filter(rental=rental).count(), 1)
        self.assertEqual(available_quantity(self.item), 10)

    def test_partial_return_keeps_rental_open(self):
        """テスト6: 部分返却：未返却数だけが減り、貸出は開いたままになる"""
        self.client.login(username='testuser', password='testpass123')

        rental = Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=3,
            status='borrowed',
            expected_return_date=date.today() + timedelta(days=7)
        )

        self.client.post(reverse('return_item', args=[rental.id]))

        rental.refresh_from_db()
        self.assertEqual(rental.status, 'borrowed')
        self.assertIsNone(rental.return_date)
        self.assertEqual(rental.quantity, 3)        # 借りた数は不変
        self.assertEqual(outstanding_quantity(rental), 2)
        # 保有10 − 未返却2 = 8
        self.assertEqual(available_quantity(self.item), 8)

    def test_return_cannot_exceed_borrowed_quantity(self):
        """テスト7: 返却しきった貸出をさらに返却しても在庫が増えない"""
        self.client.login(username='testuser', password='testpass123')

        rental = Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=1,
            status='borrowed',
            expected_return_date=date.today() + timedelta(days=7)
        )

        self.client.post(reverse('return_item', args=[rental.id]))
        self.client.post(reverse('return_item', args=[rental.id]))  # 2回目は無効

        self.assertEqual(ReturnLog.objects.filter(rental=rental).count(), 1)
        self.assertEqual(available_quantity(self.item), 10)


class PermissionTestCase(TestCase):
    """権限チェックのテストケース"""
    
    def setUp(self):
        """テスト用のユーザーをセットアップ"""
        self.general_user = User.objects.create_user(username='generaluser', password='testpass123')
        self.admin_user = User.objects.create_user(username='adminuser', password='adminpass123', is_staff=True)
        self.client = Client()
    
    def test_admin_only_access(self):
        """テスト4: 権限チェック：管理者のみアクセス可能"""
        # 一般ユーザーでログイン
        self.client.login(username='generaluser', password='testpass123')
        
        # 管理者ダッシュボードにアクセス
        response = self.client.get(reverse('admin_dashboard'))
        
        # アクセスが拒否されることを確認（302リダイレクトまたは403エラー）
        self.assertIn(response.status_code, [302, 403])
        
        # 管理者でログイン
        self.client.login(username='adminuser', password='adminpass123')
        response = self.client.get(reverse('admin_dashboard'))
        
        # 管理者はアクセス可能
        self.assertEqual(response.status_code, 200)
    
    def test_login_required(self):
        """テスト5: 認証チェック：未ログインユーザーを弾く"""
        # ログインせずにダッシュボードにアクセス
        response = self.client.get(reverse('user_dashboard'))

        # ログインページにリダイレクトされることを確認
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)


@skipUnless(
    connection.features.has_select_for_update,
    'SELECT ... FOR UPDATE をサポートするDBでのみ意味を持つテスト'
    '（sqliteでは行ロックが無効化されるため必ず失敗する）',
)
class InventoryItemLockingTestCase(TransactionTestCase):
    """rental_create が在庫更新の排他制御に使っている
    select_for_update() が、実際にDBレベルで行ロックとして
    機能することを検証するテスト。

    2つのスレッドでそれぞれ別トランザクションを開始し、
    threading.Event で「先行トランザクションがロックを取得した
    タイミング」「後続トランザクションが読み取りを試みるタイミング」
    を明示的に同期させることで、タイミング依存のない確実な検証を行う。

    先行トランザクションが select_for_update() でロックを保持した
    まま total_quantity=0 に更新してコミットするまで、後続トランザクションの
    select_for_update() はブロックされ、コミット後の最新値(0)を
    読み取れることを確認する。ここで select_for_update() を外すと、
    後続の読み取りはロックされずコミット前の古い値(1)を読んでしまい、
    rental_create の在庫チェックが古い在庫数に基づいて行われる
    (＝同時貸出でオーバーセルが起こる)ことになる。

    注意: sqlite は SELECT ... FOR UPDATE をサポートせず行ロックが
    無効化されるため、このテストは PostgreSQL でのみ意味を持つ。
    sqlite で実行した場合は失敗ではなくスキップになる。
    """

    def setUp(self):
        self.user = User.objects.create_user(username='locker', password='testpass123')
        self.item = InventoryItem.objects.create(
            name='ロックテスト用備品',
            category='テスト',
            total_quantity=1,
            is_available=True,
            added_by=self.user,
        )

    def test_select_for_update_blocks_until_holder_commits(self):
        holder_has_lock = threading.Event()
        release_holder = threading.Event()
        second_read = {}

        # Django のDB接続はスレッドローカルなので、下の2スレッドはそれぞれ
        # 独自の接続を開く。スレッドが終了してもその接続は誰も閉じないため、
        # 明示的に閉じないとテスト終了時の DROP DATABASE が
        # 「database ... is being accessed by other users」で失敗する。
        # sqliteでは本テスト自体がスキップされるのでローカルでは気づけず、
        # PostgreSQLのCIでのみ顕在化した。
        def holder():
            try:
                with transaction.atomic():
                    item = InventoryItem.objects.select_for_update().get(pk=self.item.pk)
                    holder_has_lock.set()
                    release_holder.wait(timeout=5)
                    item.total_quantity = 0
                    item.save()
                # ここでコミットされ、行ロックが解放される
            finally:
                connection.close()

        def waiter():
            try:
                holder_has_lock.wait(timeout=5)
                with transaction.atomic():
                    item = InventoryItem.objects.select_for_update().get(pk=self.item.pk)
                    second_read['quantity'] = item.total_quantity
            finally:
                connection.close()

        t1 = threading.Thread(target=holder)
        t2 = threading.Thread(target=waiter)

        t1.start()
        self.assertTrue(holder_has_lock.wait(timeout=5), "holderがロックを取得できなかった")

        t2.start()
        # t2 が select_for_update() の行ロック待ちでブロックされる猶予を与える
        time.sleep(0.3)
        release_holder.set()

        t1.join(timeout=5)
        t2.join(timeout=5)

        # select_for_update が効いていれば、t2 は holder のコミット後の
        # 最新値(0)しか読めない(古い値の1を読めてしまってはいけない)
        self.assertEqual(second_read.get('quantity'), 0)


class MonthlyTotalsImmutabilityTestCase(TestCase):
    """返却しても過去月の貸出実績が書き換わらないことのテスト。

    以前は返却のたびに Rental.quantity を削っていたため、グラフが
    「その月に借りた数」ではなく「今まだ借りている数」を全ての月に
    遡って表示していた。2か月前に3個借りた実績が、返却した瞬間に
    0になってしまう状態だった。コードを読んでも気づきにくく、
    集計方法を変えると簡単に再発するため固定する。
    """

    def setUp(self):
        self.user = User.objects.create_user(username='renter', password='pass12345')
        self.admin = User.objects.create_user(
            username='chief', password='pass12345', is_staff=True
        )
        self.item = InventoryItem.objects.create(
            name='プロジェクター',
            category='AV機器',
            total_quantity=10,
            is_available=True,
            added_by=self.user,
        )
        self.rental = Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=3,
            status='borrowed',
            rental_date=timezone.now() - timedelta(days=62),
            expected_return_date=date.today() + timedelta(days=30),
        )

    def _chart(self, url_name, user):
        """{ '2026-10': 3, ... } の形で、積み上げ棒の月別合計を取り出す。"""
        self.client.force_login(user)
        response = self.client.get(reverse(url_name))
        self.assertEqual(response.status_code, 200)
        labels = response.context['labels']
        datasets = response.context['datasets']
        totals = [sum(ds['data'][i] for ds in datasets) for i in range(len(labels))]
        return dict(zip(labels, totals))

    def test_past_month_total_survives_full_return(self):
        before_user = self._chart('user_dashboard', self.user)
        before_admin = self._chart('admin_dashboard', self.admin)

        rental_month = localtime(self.rental.rental_date).strftime('%Y-%m')
        self.assertEqual(before_user[rental_month], 3)
        self.assertEqual(before_admin[rental_month], 3)

        # 3個すべて返却する
        self.client.force_login(self.user)
        for _ in range(3):
            self.client.post(reverse('return_item', args=[self.rental.id]))

        self.rental.refresh_from_db()
        self.assertEqual(self.rental.status, 'returned')
        self.assertEqual(outstanding_quantity(self.rental), 0)

        # 貸出実績は返却の影響を受けない
        self.assertEqual(self._chart('user_dashboard', self.user), before_user)
        self.assertEqual(self._chart('admin_dashboard', self.admin), before_admin)


class UtilizationChartTestCase(TestCase):
    """月末時点の稼働率が、その月末までに起きたイベントだけで決まることのテスト。

    稼働率は貸出・返却イベントを時系列に積算して各月末の貸出中数を出している。
    境界（月末ちょうど、翌月の返却）を取り違えても画面上は自然な値に見えて
    しまうため、代表的なケースを固定しておく。
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            username='boss', password='pass12345', is_staff=True
        )
        self.user = User.objects.create_user(username='member', password='pass12345')
        self.item = InventoryItem.objects.create(
            name='プロジェクター',
            category='AV機器',
            total_quantity=4,
            is_available=True,
            added_by=self.user,
        )

    def _utilization(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(response.status_code, 200)
        labels = response.context['labels']
        datasets = response.context['utilization_datasets']
        series = {ds['label']: dict(zip(labels, ds['data'])) for ds in datasets}
        return series[self.item.name]

    def test_utilization_reflects_events_up_to_each_month_end(self):
        # 2か月前に2個貸出 → その月末の稼働率は 2/4 = 50%
        two_months_ago = timezone.now() - timedelta(days=62)
        rental = Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=2,
            status='borrowed',
            rental_date=two_months_ago,
            expected_return_date=date.today() + timedelta(days=30),
        )

        rental_month = localtime(rental.rental_date).strftime('%Y-%m')
        series = self._utilization()

        # 貸出月以降はずっと50%のまま（返していないので下がらない）
        self.assertEqual(series[rental_month], 50.0)
        self.assertEqual(list(series.values())[-1], 50.0)

        # 今月1個返すと、今月末だけ25%に下がり、過去の月は50%のまま
        self.client.force_login(self.user)
        self.client.post(reverse('return_item', args=[rental.id]))

        series = self._utilization()
        self.assertEqual(series[rental_month], 50.0, '過去の月の稼働率が書き換わっている')
        self.assertEqual(list(series.values())[-1], 25.0)

    def test_item_with_no_rentals_is_zero(self):
        self.assertEqual(
            Rental.objects.count(), 0,
            '貸出が1件もない場合でも例外にならず、グラフが描けること',
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['labels'], [])
        self.assertEqual(response.context['utilization_datasets'], [])


class ChartWindowTestCase(TestCase):
    """グラフの表示は直近12か月だが、集計はそれ以前のイベントも含むこと。

    稼働率と延滞件数は「その月末時点の残高」なので、表示期間の外で起きた
    貸出も反映されていなければならない。表示期間で貸出を絞り込むような
    「最適化」を入れると、古い貸出が消えて数字が静かに小さくなる。
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            username='chief2', password='pass12345', is_staff=True
        )
        self.user = User.objects.create_user(username='member2', password='pass12345')
        self.item = InventoryItem.objects.create(
            name='書画カメラ',
            category='AV機器',
            total_quantity=4,
            is_available=True,
            added_by=self.user,
        )

    def test_window_is_12_months_but_older_events_still_count(self):
        # 約18か月前に2個借りて、以後返却していない（表示期間の外）
        Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=2,
            status='borrowed',
            rental_date=timezone.now() - timedelta(days=550),
            expected_return_date=date.today() - timedelta(days=500),
        )

        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(response.status_code, 200)

        labels = response.context['labels']
        self.assertEqual(len(labels), 12, '表示は直近12か月に絞られていること')

        # 稼働率: 貸出は表示期間の外だが、残高としては効き続ける
        util = {ds['label']: ds['data'] for ds in response.context['utilization_datasets']}
        self.assertEqual(util[self.item.name][0], 50.0, '最も古い表示月に過去の貸出が反映されていない')
        self.assertEqual(util[self.item.name][-1], 50.0)

        # 延滞件数: 同じく期間外の貸出が延滞として数え続けられる
        overdue = response.context['overdue_datasets'][0]['data']
        self.assertEqual(overdue, [1] * 12)

        # 貸出実績（フロー）: 計上は貸出月なので、表示期間内は0
        flow = response.context['datasets']
        self.assertEqual([sum(ds['data'][i] for ds in flow) for i in range(12)], [0] * 12)


class OverdueChartTestCase(TestCase):
    """月末時点の延滞件数の集計テスト。

    「期限を過ぎているか」「その時点で返却済みか」の2つを月末ごとに判定して
    いる。境界を1日ずらしても画面上はもっともらしい数字に見えてしまうので、
    判定が変わる地点を固定しておく。ラベルを明示的に渡すため、実行日に
    依存しない。
    """

    def setUp(self):
        self.user = User.objects.create_user(username='borrower', password='pass12345')
        self.item = InventoryItem.objects.create(
            name='三脚',
            category='AV機器',
            total_quantity=5,
            is_available=True,
            added_by=self.user,
        )
        self.rented_at = make_aware(datetime(2026, 10, 1, 9, 0))

    def _rental(self, due):
        return Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=1,
            status='borrowed',
            rental_date=self.rented_at,
            expected_return_date=due,
        )

    def test_due_on_last_day_of_month_is_not_yet_overdue(self):
        # 期限が10/31なら、10月末の時点ではまだ当日なので延滞ではない
        self._rental(date(2026, 10, 31))

        datasets = monthly_overdue(['2026-10', '2026-11', '2026-12'])
        self.assertEqual(datasets[0]['data'], [0, 1, 1])

    def test_returned_rental_stops_being_counted(self):
        rental = self._rental(date(2026, 10, 15))
        log = ReturnLog.objects.create(
            rental=rental, returned_quantity=1, returned_by=self.user
        )
        # returned_at は auto_now_add なので、update() で過去の日時に差し替える
        ReturnLog.objects.filter(pk=log.pk).update(
            returned_at=make_aware(datetime(2026, 11, 20, 10, 0))
        )

        datasets = monthly_overdue(['2026-10', '2026-11', '2026-12'])
        # 10月末は延滞、11/20に返したので11月末以降は0
        self.assertEqual(datasets[0]['data'], [1, 0, 0])

    def test_partially_returned_rental_still_counts(self):
        rental = Rental.objects.create(
            item=self.item, user=self.user, quantity=3, status='borrowed',
            rental_date=self.rented_at, expected_return_date=date(2026, 10, 15),
        )
        log = ReturnLog.objects.create(
            rental=rental, returned_quantity=1, returned_by=self.user
        )
        ReturnLog.objects.filter(pk=log.pk).update(
            returned_at=make_aware(datetime(2026, 10, 20, 10, 0))
        )

        datasets = monthly_overdue(['2026-10', '2026-11'])
        # 3個中1個返しただけなので、まだ延滞1件として残る
        self.assertEqual(datasets[0]['data'], [1, 1])

    def test_no_overdue_returns_no_dataset(self):
        self._rental(date(2027, 6, 30))  # 期限がまだ先
        self.assertEqual(monthly_overdue(['2026-10', '2026-11']), [])
        self.assertEqual(monthly_overdue([]), [])


class ItemListAvailabilityTestCase(TestCase):
    """備品一覧で、貸し出せないものに貸出導線を出さないことのテスト。

    この条件はテンプレート側の比較なので、属性名を間違えても Django は
    例外を出さず空文字に解決し、条件が常に False（または常に True）に
    なったまま静かに壊れる。実際に `item.user` と書かれていて削除ボタンが
    一度も表示されていなかった箇所があったため、ここは固定しておく。
    """

    def setUp(self):
        self.user = User.objects.create_user(username='shopper', password='pass12345')
        self.in_stock = InventoryItem.objects.create(
            name='在庫ありの備品', category='AV機器', total_quantity=2,
            is_available=True, added_by=self.user,
        )
        self.out_of_stock = InventoryItem.objects.create(
            name='貸出中の備品', category='AV機器', total_quantity=1,
            is_available=True, added_by=self.user,
        )
        Rental.objects.create(
            item=self.out_of_stock, user=self.user, quantity=1, status='borrowed',
            expected_return_date=date.today() + timedelta(days=7),
        )

    def test_borrow_link_only_for_items_in_stock(self):
        self.client.force_login(self.user)
        body = self.client.get(reverse('item_list')).content.decode()

        self.assertIn(reverse('rental_create', args=[self.in_stock.id]), body)
        self.assertNotIn(reverse('rental_create', args=[self.out_of_stock.id]), body)
        self.assertIn('在庫なし', body)


class ItemListOrderingTestCase(TestCase):
    """備品一覧が備品名の昇順で並ぶことのテスト。

    ORDER BY のないクエリが返す順序は SQL 上保証されない。sqlite では
    たまたま id 順に見えるため手元では気づけず、本番の PostgreSQL だけで
    並びが崩れる（行を更新すると物理位置が変わる）。環境差で出る不具合は
    見つけにくいので、順序をテストで固定する。
    """

    def setUp(self):
        self.user = User.objects.create_user(username='browser', password='pass12345')
        # 登録順とは別の並びになるよう、わざと名前順と逆に作る
        for name in ['Cディスプレイ', 'Aキーボード', 'Bマウス']:
            InventoryItem.objects.create(
                name=name, category='PC周辺機器', total_quantity=1,
                is_available=True, added_by=self.user,
            )

    def test_items_are_listed_in_name_order(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('item_list'))

        names = [item.name for item in response.context['items']]
        self.assertEqual(names, ['Aキーボード', 'Bマウス', 'Cディスプレイ'])


class FilteredExportTestCase(TestCase):
    """絞り込んだ条件がダウンロードにも効くことのテスト。

    画面側の絞り込みと、ダウンロードリンクへのクエリ引き継ぎと、
    エクスポート側での条件適用の3つが揃って初めて成立する。
    どれか1つが欠けても画面は正常に見え、ファイルを開くまで
    全件落ちてきていることに気づけない。
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            username='chief', password='pass12345', is_staff=True,
        )
        self.alice = User.objects.create_user(username='alice', password='pass12345')
        self.bob = User.objects.create_user(username='bob', password='pass12345')
        self.item = InventoryItem.objects.create(
            name='共用プロジェクター', category='AV機器', total_quantity=10,
            is_available=True, added_by=self.alice,
        )
        for user in [self.alice, self.bob]:
            Rental.objects.create(
                item=self.item, user=user, quantity=1, status='borrowed',
                expected_return_date=date.today() + timedelta(days=7),
            )

    def _csv_usernames(self, params):
        self.client.force_login(self.admin)
        body = self.client.get(
            reverse('export_all_rentals_csv'), params
        ).content.decode('utf-8-sig')
        return [line.split(',')[0] for line in body.strip().splitlines()[1:]]

    def test_export_without_filters_returns_everyone(self):
        self.assertEqual(sorted(self._csv_usernames({})), ['alice', 'bob'])

    def test_export_applies_the_user_filter(self):
        self.assertEqual(self._csv_usernames({'user': self.alice.id}), ['alice'])

    def test_download_links_carry_the_current_filters(self):
        self.client.force_login(self.admin)
        body = self.client.get(
            reverse('all_rental_history'), {'user': self.alice.id}
        ).content.decode()

        self.assertIn(
            f"{reverse('export_all_rentals_csv')}?user={self.alice.id}", body
        )


class ChartDataEscapingTestCase(TestCase):
    """グラフ用データがスクリプトとして解釈されないことのテスト。

    品目名は一般ユーザーが自由に入力でき、その名前は管理者ダッシュボードの
    集計にも載る。テンプレートがPythonのreprをそのままJSに埋め込んでいると、
    一般ユーザーが登録した品目名で管理者のブラウザ上にスクリプトを実行できる
    （保存型XSS・権限昇格）。json_script によるエスケープを固定する。
    """

    PAYLOAD = '</script><script>window.__pwned = 1;</script>'

    def setUp(self):
        self.user = User.objects.create_user(username='attacker', password='pass12345')
        self.admin = User.objects.create_user(
            username='victim_admin', password='pass12345', is_staff=True
        )
        self.item = InventoryItem.objects.create(
            name=self.PAYLOAD,
            category='電子機器',
            total_quantity=10,
            is_available=True,
            added_by=self.user,
        )
        # グラフの datasets に品目名が載るよう、貸出を1件作る
        Rental.objects.create(
            item=self.item,
            user=self.user,
            quantity=1,
            status='borrowed',
            expected_return_date=date.today() + timedelta(days=7),
        )

    def _assert_not_executable(self, response):
        self.assertEqual(response.status_code, 200)
        body = response.content.decode('utf-8')
        # 品目名が集計に載っていること（テスト自体が素通りしていないことの確認）
        self.assertIn('window.__pwned', body)
        # ただし生の </script> として閉じられていないこと
        self.assertNotIn(self.PAYLOAD, body)

    def test_user_dashboard_escapes_item_name(self):
        self.client.force_login(self.user)
        self._assert_not_executable(self.client.get(reverse('user_dashboard')))

    def test_admin_dashboard_escapes_item_name(self):
        """一般ユーザーが入れた品目名が管理者画面で実行されないこと。"""
        self.client.force_login(self.admin)
        self._assert_not_executable(self.client.get(reverse('admin_dashboard')))

