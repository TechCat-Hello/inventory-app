"""デモ用の貸出・返却データを、実行した日を基準に過去にさかのぼって作成する。

グラフは「直近12か月」を表示するため、時間が経つと古いデータが表示範囲から
外れていく。このコマンドを実行し直せば、そのときの直近12か月に合わせた
データが入り、グラフの空白が埋まる。

作成されるのは以下の3種類で、管理者ダッシュボードの3つのグラフすべてに
値が出るように配分している。

    - 返却済みの貸出 …… 月別貸出実績に計上される
    - 未返却の貸出 …… 月末時点の稼働率に反映される
    - 期限を過ぎてから返却した貸出 …… 月別延滞件数に計上される

既存のデータは変更も削除もしない。追加した貸出のIDは `--id-file` に記録され、
`--undo` を付けて実行すると、そのIDの貸出だけを削除して元に戻せる
（返却ログは外部キーのカスケードで一緒に消える）。
"""
import json
import random
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from inventory.models import InventoryItem, Rental, ReturnLog

DEFAULT_ID_FILE = '.seed_demo_data.json'


def _aware(value: date, hour: int, minute: int):
    return timezone.make_aware(datetime.combine(value, time(hour, minute)))


def _month_starts(today: date, months: int) -> list:
    """今月を含む直近 months か月分の、各月の初日を古い順に返す。"""
    starts = []
    year, month = today.year, today.month
    for _ in range(months):
        starts.append(date(year, month, 1))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(starts))


def _month_end(start: date) -> date:
    return date(start.year, start.month, monthrange(start.year, start.month)[1])


class Command(BaseCommand):
    help = '直近Nか月分のデモ用の貸出・返却データを作成する（既存データは変更しない）'

    def add_arguments(self, parser):
        parser.add_argument('--months', type=int, default=12,
                            help='さかのぼる月数（既定: 12）')
        parser.add_argument('--per-month', type=int, default=6,
                            help='1か月あたりに作成する貸出の目安件数（既定: 6）')
        parser.add_argument('--seed', type=int, default=20261213,
                            help='乱数シード。同じ値なら同じデータになる')
        parser.add_argument('--id-file', default=DEFAULT_ID_FILE,
                            help=f'作成した貸出IDの記録先（既定: {DEFAULT_ID_FILE}）')
        parser.add_argument('--dry-run', action='store_true',
                            help='作成せず、作成予定の件数だけを表示する')
        parser.add_argument('--undo', action='store_true',
                            help='--id-file に記録された貸出を削除して元に戻す')
        parser.add_argument('--yes', action='store_true',
                            help='確認を省略して実行する')

    def handle(self, *args, **options):
        id_file = Path(options['id_file'])

        if options['undo']:
            return self._undo(id_file, options['yes'])

        months = options['months']
        if months < 1:
            raise CommandError('--months は1以上を指定してください。')

        items = list(
            InventoryItem.objects.filter(is_available=True, total_quantity__gt=0)
        )
        users = list(User.objects.filter(is_superuser=False))
        if not items:
            raise CommandError('貸出可能な備品がありません。先に備品を登録してください。')
        if not users:
            raise CommandError('一般ユーザーがいません。先にユーザーを作成してください。')

        today = timezone.localdate()
        month_starts = _month_starts(today, months)
        headroom = self._headroom(items, month_starts)

        plan = self._build_plan(
            month_starts, today, items, users, headroom,
            per_month=options['per_month'],
            rng=random.Random(options['seed']),
        )

        self._report_plan(plan, month_starts)

        if options['dry_run']:
            self.stdout.write(self.style.WARNING('\n--dry-run のため、何も作成していません。'))
            return

        if not self._confirm(options['yes'], len(plan)):
            self.stdout.write('中止しました。')
            return

        created_ids = self._create(plan)
        id_file.write_text(json.dumps(created_ids), encoding='utf-8')

        self.stdout.write(self.style.SUCCESS(
            f'\n貸出 {len(created_ids)} 件を作成しました。'
        ))
        self.stdout.write(
            f'元に戻すには: python manage.py seed_demo_data --undo --id-file {id_file}'
        )

    # ------------------------------------------------------------------
    # 在庫の余裕を調べる
    # ------------------------------------------------------------------
    def _headroom(self, items, month_starts) -> dict:
        """品目ごとに、追加で同時に貸し出してよい数を返す。

        既存データの貸出中数が月末時点で最も多かった月を基準にし、
        保有総数からその分を引いた残りを上限とする。こうしないと、
        作成したデータによって稼働率が100%を超える月が出る。
        """
        events = {}
        for item_id, rental_date, quantity in Rental.objects.values_list(
            'item_id', 'rental_date', 'quantity'
        ):
            if rental_date:
                events.setdefault(item_id, []).append((rental_date, quantity))
        for item_id, returned_at, quantity in ReturnLog.objects.values_list(
            'rental__item_id', 'returned_at', 'returned_quantity'
        ):
            if returned_at:
                events.setdefault(item_id, []).append((returned_at, -quantity))

        month_ends = [_aware(_month_end(start), 23, 59) for start in month_starts]

        headroom = {}
        for item in items:
            timeline = sorted(events.get(item.id, []))
            cursor, running, peak = 0, 0, 0
            for end in month_ends:
                while cursor < len(timeline) and timeline[cursor][0] <= end:
                    running += timeline[cursor][1]
                    cursor += 1
                peak = max(peak, running)
            # 現時点の貸出中数も下回らないようにする
            peak = max(peak, running)
            headroom[item.id] = max(0, item.total_quantity - peak)
        return headroom

    # ------------------------------------------------------------------
    # 作成する内容を決める
    # ------------------------------------------------------------------
    def _build_plan(self, month_starts, today, items, users, headroom, per_month, rng):
        """作成する貸出と返却の一覧を組み立てる。DBには書き込まない。

        同じ品目で貸出期間が重なると、その月末の貸出中数が保有総数を超え、
        稼働率が100%を超えた値で表示される。それを避けるため、品目ごとに
        「各月末の時点で何個貸し出したままになるか」を積算しながら、
        上限に収まる候補だけを採用する。
        """
        usable = [item for item in items if headroom[item.id] > 0]
        if not usable:
            raise CommandError(
                '在庫に余裕のある備品がありません。保有総数を増やすか、'
                '未返却の貸出を返却してから実行してください。'
            )

        month_ends = [_aware(_month_end(start), 23, 59) for start in month_starts]
        # 品目ID -> 各月末時点で貸し出したままになる数
        occupancy = {item.id: [0] * len(month_ends) for item in usable}
        plan = []

        for index, start in enumerate(month_starts):
            last_day = monthrange(start.year, start.month)[1]
            # 今月は未来の日付を作らない
            if (start.year, start.month) == (today.year, today.month):
                latest_day = min(last_day, today.day)
            else:
                latest_day = last_day

            for _ in range(max(1, per_month + rng.randint(-2, 2))):
                entry = self._find_room(
                    usable, users, occupancy, headroom, month_ends,
                    index, len(month_starts), start, latest_day, today, rng,
                )
                if entry is not None:
                    plan.append(entry)

        return plan

    def _find_room(self, usable, users, occupancy, headroom, month_ends,
                   index, total_months, start, latest_day, today, rng):
        """在庫の上限に収まる貸出を1件探す。見つからなければ None を返す。"""
        for _ in range(8):
            item = rng.choice(usable)
            free = headroom[item.id]
            if free < 1:
                continue

            outcome = self._pick_outcome(rng, index, total_months)
            borrowed_on = date(start.year, start.month, rng.randint(1, latest_day))
            # 未返却のまま残す分は貸出期間を長めにする。期間が短いと、
            # 作成した直後からすべて延滞として数えられてしまう。
            term = rng.choice([21, 30, 45, 60]) if outcome == 'open' else rng.choice([7, 10, 14, 21])

            entry = {
                'item': item,
                'user': rng.choice(users),
                'quantity': rng.randint(1, min(3, free)),
                'rental_date': _aware(borrowed_on, rng.randint(9, 17), rng.choice([0, 15, 30, 45])),
                'expected_return_date': borrowed_on + timedelta(days=term),
                'returns': [],
            }
            if outcome != 'open':
                self._add_returns(entry, outcome, rng, today)

            held = self._held_at_month_ends(entry, month_ends)
            if any(held[i] + occupancy[item.id][i] > headroom[item.id]
                   for i in range(len(month_ends))):
                continue

            for i in range(len(month_ends)):
                occupancy[item.id][i] += held[i]
            return entry

        return None

    def _held_at_month_ends(self, entry, month_ends) -> list:
        """この貸出が各月末の時点で何個貸し出したままかを返す。"""
        held = []
        for end in month_ends:
            if entry['rental_date'] > end:
                held.append(0)
                continue
            returned = sum(q for at, q in entry['returns'] if at <= end)
            held.append(max(0, entry['quantity'] - returned))
        return held

    def _pick_outcome(self, rng, index, total_months):
        """返却のしかたを決める。

        未返却のまま残すのは直近3か月分だけにする。古い月に未返却を混ぜると、
        その貸出がいつまでも延滞として数え続けられ、延滞件数のグラフが
        右肩上がりに増えるだけの形になるため。古い月は必ず返却まで到達させ、
        一部を期限超過にすることで延滞の増減を作る。
        """
        roll = rng.random()

        if index >= total_months - 3:
            if roll < 0.40:
                return 'open'        # 未返却のまま
            if roll < 0.60:
                return 'partial'     # 一部だけ返却
            return 'returned'

        if roll < 0.30:
            return 'late'            # 期限を過ぎてから返却
        return 'returned'

    def _add_returns(self, entry, outcome, rng, today):
        """返却イベントを entry に追加し、未返却数を entry['outstanding'] に残す。"""
        quantity = entry['quantity']
        due = entry['expected_return_date']

        if outcome == 'late':
            returned_on = due + timedelta(days=rng.randint(20, 55))
        else:
            borrowed_on = entry['rental_date'].date()
            span = max(1, (due - borrowed_on).days)
            returned_on = borrowed_on + timedelta(days=rng.randint(1, span))

        if returned_on > today:
            returned_on = today

        if outcome == 'partial' and quantity >= 2:
            returned_quantity = rng.randint(1, quantity - 1)
        else:
            returned_quantity = quantity

        entry['returns'].append((
            _aware(returned_on, rng.randint(9, 17), rng.choice([0, 15, 30, 45])),
            returned_quantity,
        ))
        entry['outstanding'] = quantity - returned_quantity
        if entry['outstanding'] == 0:
            entry['return_date'] = returned_on

    # ------------------------------------------------------------------
    # 表示と書き込み
    # ------------------------------------------------------------------
    def _report_plan(self, plan, month_starts):
        self.stdout.write('作成予定:')
        by_month = {}
        for entry in plan:
            key = entry['rental_date'].strftime('%Y-%m')
            by_month.setdefault(key, []).append(entry)

        for start in month_starts:
            key = start.strftime('%Y-%m')
            entries = by_month.get(key, [])
            quantity = sum(e['quantity'] for e in entries)
            open_count = sum(1 for e in entries if e.get('outstanding', e['quantity']) > 0)
            self.stdout.write(
                f'  {key}  貸出 {len(entries):2d} 件 / {quantity:3d} 個'
                f'（うち未返却 {open_count} 件）'
            )

    def _confirm(self, assume_yes, count) -> bool:
        from django.db import connection
        target = connection.settings_dict
        where = target.get('HOST') or target.get('NAME')
        self.stdout.write(self.style.WARNING(
            f'\n接続先: {target["ENGINE"].split(".")[-1]} / {where}'
        ))
        if assume_yes:
            return True
        answer = input(f'上記に貸出 {count} 件を作成します。よろしいですか [y/N]: ')
        return answer.strip().lower() in ('y', 'yes')

    @transaction.atomic
    def _create(self, plan) -> list:
        created_ids = []
        for entry in plan:
            outstanding = entry.get('outstanding', entry['quantity'])
            rental = Rental.objects.create(
                item=entry['item'],
                user=entry['user'],
                quantity=entry['quantity'],
                rental_date=entry['rental_date'],
                expected_return_date=entry['expected_return_date'],
                return_date=entry.get('return_date'),
                status='returned' if outstanding == 0 else 'borrowed',
            )
            created_ids.append(rental.id)

            for returned_at, returned_quantity in entry['returns']:
                log = ReturnLog.objects.create(
                    rental=rental,
                    returned_quantity=returned_quantity,
                    returned_by=entry['user'],
                )
                # returned_at は auto_now_add のため、作成時には指定できない。
                # 作成後に update() で直接書き換える（save() では上書きされない）。
                ReturnLog.objects.filter(pk=log.pk).update(returned_at=returned_at)

        return created_ids

    def _undo(self, id_file: Path, assume_yes: bool):
        if not id_file.exists():
            raise CommandError(f'{id_file} がありません。削除対象を特定できません。')

        ids = json.loads(id_file.read_text(encoding='utf-8'))
        existing = Rental.objects.filter(id__in=ids)
        count = existing.count()
        if count == 0:
            self.stdout.write('削除対象の貸出は残っていません。')
            return

        if not assume_yes:
            answer = input(f'貸出 {count} 件を削除します。よろしいですか [y/N]: ')
            if answer.strip().lower() not in ('y', 'yes'):
                self.stdout.write('中止しました。')
                return

        existing.delete()
        id_file.unlink()
        self.stdout.write(self.style.SUCCESS(f'貸出 {count} 件を削除しました。'))
