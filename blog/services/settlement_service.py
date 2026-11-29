from decimal import Decimal
from django.db import transaction
from django.utils import timezone

from accounting.conf import GST_REGISTRATION_DATE
from blog.models import DriverSettlement
from blog.models.booking import BANK_EXPENSED_DRIVER_NAMES, OWNER_DRIVER_NAMES
from accounting.conf import UBER_BANK_EXPENSE_FROM
from blog.models.driver import DriverSettlementItem
from blog.models import Post
from blog.utils.number_generate import generate_settlement_number


class SettlementService:

    @staticmethod
    @transaction.atomic
    def create_settlement(driver, from_date, to_date, user=None):
        """
        1. Post 가져오기
        2. Settlement 생성
        3. Item 생성
        4. totals 계산
        """

        # Owner drivers (Sam / Sung / Peter are all the owner) are paid a weekly
        # wage through PayrollEntry, never per trip. Settling them books a
        # 'subcontract' expense for money that never left the company — the
        # daily cron did exactly that from 2026-08-10 ($6,425 in FY27 Q1).
        if (driver.driver_name or '').strip().lower() in OWNER_DRIVER_NAMES:
            return None

        # 1) posts 조회
        # driver_collected_cash=True 건은 손님이 드라이버에게 직접 현금을 지불해
        # 회사를 거치지 않은 거래이므로(회사 매출/GST 제외 대상과 동일한 이유),
        # 정산 대상에서도 완전히 제외한다 — 회사가 이미 지급된 금액을 또 지급액으로
        # 잡으면 안 되기 때문.
        # 이미 다른 settlement에 포함된 post는 제외 — 자동 일일 정산(cron)과 수동
        # 정산이 같은 기간을 중복 처리해도, 혹은 같은 날짜로 재실행되어도 같은
        # 예약이 두 번 지급되지 않도록 하는 안전장치.
        posts = Post.objects.filter(
            driver=driver,
            pickup_date__gte=from_date,
            pickup_date__lte=to_date,
            cancelled=False,
            driver_collected_cash=False,
        ).exclude(price__isnull=True).exclude(price='').exclude(
            driversettlementitem__isnull=False
        )
        # Uber (Ugo) rides from UBER_BANK_EXPENSE_FROM are expensed from the
        # UBER *BUSINESS bank row; a settlement would count them twice.
        if (driver.driver_name or '').strip().lower() in BANK_EXPENSED_DRIVER_NAMES:
            posts = posts.filter(pickup_date__lt=UBER_BANK_EXPENSE_FROM)

        if not posts.exists():
            return None

        # 2) settlement 생성
        seq = DriverSettlement.objects.filter(
            driver=driver, to_date=to_date
        ).count() + 1
        settlement = DriverSettlement.objects.create(
            driver=driver,
            from_date=from_date,
            to_date=to_date,
            settlement_number=generate_settlement_number(driver, to_date, seq),
            settled_by=user,
            # One-step flow: a settlement is complete the moment it is created.
            # 'paid' keeps the driver-facing RCTI page / PDF visible and makes the
            # expense count immediately. It stays fully editable afterwards.
            status='paid',
        )

        # 3) items 생성 + 계산
        total = Decimal('0')
        cash_total = Decimal('0')
        paid_total = Decimal('0')
        gst_total = Decimal('0')

        seq = 1

        for post in posts:
            # Subcontractor payout = price − company commission (price × rate%).
            # The full price stays untouched in the DB (display-only invoice
            # principle); the commission margin is implicit in price − payout.
            amount = post.subcontractor_payout

            # GST is determined by the driver's registration status, NOT by ABN —
            # an ABN holder may still be unregistered for GST. The customer price
            # is GST-inclusive (from 2026-07-01), so subcontractor_payout is also
            # GST-inclusive. For registered drivers we only EXTRACT the embedded
            # GST (gross ÷ 11) for the RCTI/1B line — we never add it on top, or
            # the driver would be overpaid and the expense overstated.
            # Before GST_REGISTRATION_DATE the company wasn't GST-registered, so
            # the price never had GST embedded in it — nothing to extract.
            if driver.gst_registered and post.pickup_date >= GST_REGISTRATION_DATE:
                gst_amount = (amount / Decimal('11')).quantize(Decimal('0.01'))
            else:
                gst_amount = Decimal('0')

            line_total = amount

            DriverSettlementItem.objects.create(
                settlement=settlement,
                post=post,
                amount=amount,
                gst_amount=gst_amount,
                line_total=line_total,
                description=f"{post.pickup_date} {post.pickup_time}"
            )

            total += line_total
            gst_total += gst_amount

            if post.cash:
                cash_total += line_total
            else:
                paid_total += line_total

            seq += 1

        # 4) totals 업데이트 + 회계 비용 기록 (one-step: 생성 = 완료)
        settlement.total_amount = total
        settlement.cash_total = cash_total
        settlement.paid_total = paid_total
        settlement.gst_total = gst_total
        settlement.save()

        sync_settlement_expense(settlement)

        return settlement


def recompute_totals(settlement):
    """Re-derive the four money totals from the current line items.

    Called after a settlement is edited in the admin (items added/changed/
    removed) so the stored header totals always match the items.
    """
    total = Decimal('0')
    cash_total = Decimal('0')
    paid_total = Decimal('0')
    gst_total = Decimal('0')

    for item in settlement.items.select_related('post').all():
        total += item.line_total
        gst_total += item.gst_amount
        if item.post.cash:
            cash_total += item.line_total
        else:
            paid_total += item.line_total

    settlement.total_amount = total
    settlement.cash_total = cash_total
    settlement.paid_total = paid_total
    settlement.gst_total = gst_total
    settlement.save(update_fields=[
        'total_amount', 'cash_total', 'paid_total', 'gst_total',
    ])


@transaction.atomic
def sync_settlement_expense(settlement):
    """Create / update / remove the BAS 1B expense Transaction for a settlement.

    Idempotent upsert keyed on (category='subcontract',
    description=settlement_number) — one expense row per settlement. Safe to
    call on every create and every edit, so the books always match the
    settlement (no lock step needed).

    GST is only claimable when the driver is registered for GST — registered
    drivers get gst_code='gst' with the recomputed GST; unregistered drivers
    still have the expense recorded but with gst_code='no_gst' and zero GST.

    The expense base is recomputed from the settlement items: any post the
    driver collected cash for (post.cash) or the customer paid the driver in
    cash for (post.driver_collected_cash) never passed through the company, so
    it is excluded from both gross_amount and gst_amount. If nothing is
    claimable, any existing expense row is removed.
    """
    from accounting.models import Transaction

    driver = settlement.driver
    description = settlement.settlement_number

    # Owner drivers (Sam / Sung / Peter) are paid a weekly wage, never per
    # trip — create_settlement() refuses them, but a settlement added or edited
    # in admin still lands here. Never book a 'subcontract' expense for them;
    # the old cron-made rows are kept for the record, just held out of P&L/BAS.
    if (driver.driver_name or '').strip().lower() in OWNER_DRIVER_NAMES:
        Transaction.objects.filter(
            category='subcontract', description=description, excluded=False,
        ).update(excluded=True)
        return

    expense_gross = Decimal('0')
    expense_gst   = Decimal('0')
    for item in settlement.items.select_related('post'):
        if item.post.cash or item.post.driver_collected_cash:
            continue
        expense_gross += item.line_total
        expense_gst   += item.gst_amount

    existing = Transaction.objects.filter(
        category='subcontract', description=description,
    ).first()

    # Nothing left to claim (e.g. all rides were cash, or items removed) —
    # drop any stale expense row so the books stay in sync.
    if expense_gross <= Decimal('0'):
        if existing:
            existing.delete()
        return

    # expense_gst can be zero even for a registered driver — every item whose
    # pickup_date predates GST_REGISTRATION_DATE contributes 0, because the
    # customer price had no GST embedded to extract. Saying gst_code='gst' with
    # gst_amount=0 is then actively harmful: build_bas() reads a zero amount as
    # "not filled in" and synthesises gross/11 instead (accounting/reports.py),
    # which claimed GST on pre-registration jobs. Only claim when there is
    # something to claim.
    if driver.gst_registered and expense_gst > Decimal('0'):
        gst_code, gst_amount = 'gst', expense_gst
    else:
        gst_code, gst_amount = 'no_gst', Decimal('0')

    # Book the cost on the day the driver was actually paid.
    #
    # settled_at is NOT that day — it defaults to timezone.now(), so it records
    # when the settlement was *created*. Settling a past period late therefore
    # dated the expense to the day the paperwork was done: an Apr-Jun payout
    # entered in September landed in September's P&L.
    #
    # to_date is the reliable stand-in. Drivers are paid the day the job is
    # done, so for the daily settlements (from_date == to_date) to_date IS the
    # pickup date and the payment date. It also matches the convention already
    # in the data: every backfilled paid_at sits exactly on its to_date.
    #
    # paid_at wins when it is set, for the one case that breaks the rule — a
    # payout deferred to a later date (e.g. Don, whose Apr-Jun jobs were paid
    # on 2026-08-31). localtime() matters there: these are aware datetimes, and
    # .date() on the raw UTC value shifts an early-morning AEST payment back a
    # day.
    #
    # Settlements with no claimable amount return above, so the LEGACY rows
    # carrying a 2020-01-01 sentinel to_date never reach this.
    if settlement.paid_at:
        tx_date = timezone.localtime(settlement.paid_at).date()
    else:
        tx_date = settlement.to_date

    fields = dict(
        date=tx_date,
        direction='expense',
        brand='shuttle',
        gross_amount=expense_gross,
        gst_code=gst_code,
        gst_amount=gst_amount,
        source='bank',
        counterparty=driver.driver_name or '',
    )

    if existing:
        for key, value in fields.items():
            setattr(existing, key, value)
        existing.save()
    else:
        Transaction.objects.create(
            category='subcontract', description=description, **fields,
        )


def delete_settlement_expense(settlement):
    """Remove the expense Transaction tied to a settlement (on delete)."""
    from accounting.models import Transaction

    Transaction.objects.filter(
        category='subcontract', description=settlement.settlement_number,
    ).delete()