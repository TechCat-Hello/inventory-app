"""グラフの表示期間より古い未返却の貸出に、返却記録を追加する。

未返却のまま残っている古い貸出は、どの月末の時点でも「貸出中」かつ「延滞」と
して数えられる。そのため稼働率と延滞件数のグラフが、12か月すべて同じ値の
直線になる。返却記録を追加すると、その時点以降は数えられなくなり、
グラフに増減が出る。

返却日は貸出日から30〜200日後の範囲に散らす。全件を同じ日に返却させると、
グラフがその月だけ垂直に落ちる形になるため。

既存の貸出は status と return_date だけを書き換え、貸出数や貸出日には
触れない。変更前の値は `--id-file` に記録され、`--undo` で元に戻せる。
"""
import json
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from inventory.models import Rental, ReturnLog
from inventory.selectors import with_rental_outstanding

DEFAULT_ID_FILE = '.close_stale_rentals.json'
MONTHS_SHOWN = 12


def _aware(value: date, hour: int, minute: int):
    return timezone.make_aware(datetime.combine(value, time(hour, minute)))


def _window_start(today: date) -> date:
    """グラフが表示する期間の、最初の月の初日を返す。"""
    year, month = today.year, today.month
    for _ in range(MONTHS_SHOWN - 1):
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return date(year, month, 1)


class Command(BaseCommand):
    help = '指定日より前の未返却の貸出に、返却記録を追加して返却済みにする'

    def add_arguments(self, parser):
        parser.add_argument('--before', type=date.fromisoformat, default=None,
                            help='この日付より前に貸し出された分を対象にする'
                                 '（既定: グラフの表示期間の開始日）')
        parser.add_argument('--seed', type=int, default=20261214,
                            help='乱数シード。同じ値なら同じ返却日になる')
        parser.add_argument('--id-file', default=DEFAULT_ID_FILE,
                            help=f'変更内容の記録先（既定: {DEFAULT_ID_FILE}）')
        parser.add_argument('--dry-run', action='store_true',
                            help='変更せず、対象の一覧だけを表示する')
        parser.add_argument('--undo', action='store_true',
                            help='--id-file の記録をもとに変更を元に戻す')
        parser.add_argument('--yes', action='store_true',
                            help='確認を省略して実行する')

    def handle(self, *args, **options):
        id_file = Path(options['id_file'])

        if options['undo']:
            return self._undo(id_file, options['yes'])

        today = timezone.localdate()
        before = options['before'] or _window_start(today)
        rng = random.Random(options['seed'])

        targets = self._targets(before)
        if not targets:
            self.stdout.write(f'{before} より前の未返却の貸出はありません。')
            return

        plan = [self._plan_return(rental, rng, today) for rental in targets]
        self._report(plan, before)

        if options['dry_run']:
            self.stdout.write(self.style.WARNING('\n--dry-run のため、何も変更していません。'))
            return

        if not self._confirm(options['yes'], len(plan)):
            self.stdout.write('中止しました。')
            return

        record = self._apply(plan)
        id_file.write_text(json.dumps(record), encoding='utf-8')

        self.stdout.write(self.style.SUCCESS(f'\n貸出 {len(record)} 件を返却済みにしました。'))
        self.stdout.write(
            f'元に戻すには: python manage.py close_stale_rentals --undo --id-file {id_file}'
        )

    def _targets(self, before: date) -> list:
        return [
            rental
            for rental in with_rental_outstanding(
                Rental.objects.select_related('item', 'user')
            ).order_by('rental_date')
            if rental.outstanding_quantity > 0
            and rental.rental_date
            and rental.rental_date.date() < before
        ]

    def _plan_return(self, rental, rng, today: date) -> dict:
        borrowed_on = rental.rental_date.date()
        returned_on = borrowed_on + timedelta(days=rng.randint(30, 200))

        # すでにある返却記録より前の日付にはしない
        last = (
            ReturnLog.objects.filter(rental=rental)
            .order_by('-returned_at')
            .values_list('returned_at', flat=True)
            .first()
        )
        if last:
            returned_on = max(returned_on, timezone.localtime(last).date() + timedelta(days=1))

        returned_on = min(returned_on, today)
        return {
            'rental': rental,
            'quantity': rental.outstanding_quantity,
            'returned_at': _aware(returned_on, rng.randint(9, 17), rng.choice([0, 15, 30, 45])),
            'returned_on': returned_on,
        }

    def _report(self, plan, before: date):
        self.stdout.write(f'{before} より前の未返却の貸出 {len(plan)} 件を返却済みにします。\n')
        for entry in plan:
            rental = entry['rental']
            self.stdout.write(
                f"  #{rental.id:3d} {rental.rental_date:%Y-%m-%d} "
                f"{rental.item.name[:22]:24s} {entry['quantity']:2d}個 "
                f"→ {entry['returned_on']} に返却"
            )

        months = {}
        for entry in plan:
            months[entry['returned_on'].strftime('%Y-%m')] = \
                months.get(entry['returned_on'].strftime('%Y-%m'), 0) + 1
        self.stdout.write('\n  返却月の分布: ' + ', '.join(
            f'{k} {v}件' for k, v in sorted(months.items())
        ))

    def _confirm(self, assume_yes, count) -> bool:
        from django.db import connection
        settings_dict = connection.settings_dict
        where = settings_dict.get('HOST') or settings_dict.get('NAME')
        self.stdout.write(self.style.WARNING(
            f'\n接続先: {settings_dict["ENGINE"].split(".")[-1]} / {where}'
        ))
        if assume_yes:
            return True
        answer = input(f'上記の {count} 件を返却済みにします。よろしいですか [y/N]: ')
        return answer.strip().lower() in ('y', 'yes')

    @transaction.atomic
    def _apply(self, plan) -> list:
        record = []
        for entry in plan:
            rental = entry['rental']
            log = ReturnLog.objects.create(
                rental=rental,
                returned_quantity=entry['quantity'],
                returned_by=rental.user,
            )
            # returned_at は auto_now_add のため、作成後に update() で書き換える
            ReturnLog.objects.filter(pk=log.pk).update(returned_at=entry['returned_at'])

            record.append({
                'rental_id': rental.id,
                'log_id': log.pk,
                'prev_status': rental.status,
                'prev_return_date': rental.return_date.isoformat() if rental.return_date else None,
            })

            rental.status = 'returned'
            rental.return_date = entry['returned_on']
            rental.save(update_fields=['status', 'return_date'])

        return record

    @transaction.atomic
    def _undo(self, id_file: Path, assume_yes: bool):
        if not id_file.exists():
            raise CommandError(f'{id_file} がありません。元に戻す対象を特定できません。')

        record = json.loads(id_file.read_text(encoding='utf-8'))
        if not assume_yes:
            answer = input(f'{len(record)} 件の変更を元に戻します。よろしいですか [y/N]: ')
            if answer.strip().lower() not in ('y', 'yes'):
                self.stdout.write('中止しました。')
                return

        restored = 0
        for row in record:
            deleted, _ = ReturnLog.objects.filter(pk=row['log_id']).delete()
            updated = Rental.objects.filter(pk=row['rental_id']).update(
                status=row['prev_status'],
                return_date=(
                    date.fromisoformat(row['prev_return_date'])
                    if row['prev_return_date'] else None
                ),
            )
            restored += 1 if (deleted or updated) else 0

        id_file.unlink()
        self.stdout.write(self.style.SUCCESS(f'{restored} 件を元に戻しました。'))
