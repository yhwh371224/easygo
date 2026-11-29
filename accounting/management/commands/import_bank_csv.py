"""
Import a CommBank (NetBank) CSV export into accounting.Transaction.

CommBank CSV format (NO header row), 4 columns:
    Date, Amount, Description, Balance
"""

import csv
import hashlib
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction as db_transaction

from accounting.models import Transaction, DirectorLoan
from accounting import conf


class Command(BaseCommand):
    help = "Import a CommBank CSV export into accounting.Transaction (expenses only)."

    def add_arguments(self, parser):
        parser.add_argument('csv_path', help="Path to the CommBank CSV export.")
        parser.add_argument(
            '--brand', default='shuttle', choices=['shuttle', 'coaches'],
            help="Brand to tag imported rows with (default: shuttle).",
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help="Parse and report what WOULD happen, without writing anything.",
        )

    @staticmethod
    def _row_hash(date_str, amount_str, description, balance_str):
        raw = f"{date_str}|{amount_str}|{description}|{balance_str}"
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()

    @staticmethod
    def _contains_any(haystack_upper, needles):
        return any(n.upper() in haystack_upper for n in needles)

    def _load_driver_matchers(self):
        """
        Build digit-list and name-regex list from active drivers in DB.
        Called once at the start of handle() — CSV loop uses a single snapshot.

        payment_match_digits guard: empty string is skipped entirely — it would
        be a substring of every description and match everything.
        Name guard: only names ≥ 4 chars with word boundaries to prevent short-
        name false positives (e.g. 'Don' matching DONCASTER, GORDON, DONUT).
        """
        from blog.models import Driver
        match_digits = []
        name_regexes = []
        for d in Driver.objects.filter(is_active=True).values(
                'payment_match_digits', 'driver_name'):
            digits = re.sub(r'\D', '', d['payment_match_digits'] or '')
            if digits:  # ⚠ never add empty string — would match every row
                match_digits.append(digits)
            name = (d['driver_name'] or '').strip()
            if len(name) >= 4:
                name_regexes.append(
                    re.compile(r'\b' + re.escape(name) + r'\b', re.IGNORECASE)
                )
        self._driver_match_digits = match_digits
        self._driver_name_regexes = name_regexes

    def _is_driver_payment(self, description, desc_upper):
        """True if row looks like a driver/subcontractor payout.

        Priority:
        1. 'DRIVER ' prefix pattern — owner tags driver payments with this marker.
        2. conf.DRIVER_PAYOUT_MARKERS — payee names exactly as the bank writes them.
        3. payment_match_digits — digit-normalized PayID / account suffix match
           (tolerates +61 / leading 0 / spaces / hyphens). Skipped if empty.
        4. driver_name fallback — word-boundary regex, 4+ chars only.
        """
        if 'DRIVER ' in desc_upper:
            return True
        if self._contains_any(desc_upper, conf.DRIVER_PAYOUT_MARKERS):
            return True
        desc_digits = re.sub(r'\D', '', description)
        if any(d in desc_digits for d in self._driver_match_digits):
            return True
        return any(rx.search(desc_upper) for rx in self._driver_name_regexes)

    def _is_wage_payment(self, desc_upper):
        """True if row is a director/owner wage transfer (already in PayrollEntry).
        Substring match via _contains_any.
        """
        return self._contains_any(desc_upper, conf.WAGE_SKIP_MARKERS)

    def _is_loan_payment(self, desc_upper):
        """True if row is a director loan contribution/repayment (already in DirectorLoan).
        Substring match via _contains_any.
        """
        return self._contains_any(desc_upper, conf.LOAN_SKIP_MARKERS)

    def _is_super_payment(self, desc_upper):
        """True if row is a super contribution (already in PayrollEntry)."""
        return bool(conf.SUPER_SKIP_MARKERS) and self._contains_any(
            desc_upper, conf.SUPER_SKIP_MARKERS)

    def _is_ato_payment(self, desc_upper):
        """True if row is a payment to the ATO (BAS / PAYG / income tax) — not
        a P&L expense, see conf.ATO_PAYMENT_MARKERS."""
        return (self._contains_any(desc_upper, conf.ATO_PAYMENT_MARKERS)
                or bool(re.search(conf.ATO_PAYMENT_PATTERN, desc_upper)))

    def _estimate_gst(self, description_upper, gross):
        for keywords, code in conf.GST_KEYWORD_RULES:
            if self._contains_any(description_upper, keywords):
                if code == 'gst':
                    gst_amt = (gross / Decimal('11')).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP)
                    return 'gst', gst_amt, True
                return code, Decimal('0.00'), True
        return 'no_gst', Decimal('0.00'), True

    def _category(self, description_upper):
        for keywords, cat in conf.CATEGORY_KEYWORD_RULES:
            if self._contains_any(description_upper, keywords):
                return cat
        return 'uncategorised'

    def handle(self, *args, **opts):
        path = opts['csv_path']
        brand = opts['brand']
        dry_run = opts['dry_run']

        self._load_driver_matchers()

        try:
            fh = open(path, newline='', encoding='utf-8-sig')
        except OSError as e:
            raise CommandError(f"Could not open {path}: {e}")

        created = skipped_income = skipped_driver = skipped_transfer = 0
        skipped_wage = skipped_loan = skipped_super = skipped_dup = errors = held_for_review = 0
        skipped_ato = 0
        personal = 0
        to_create = []

        with fh:
            reader = csv.reader(fh)
            for lineno, row in enumerate(reader, start=1):
                if not row or len(row) < 4:
                    continue
                date_str, amount_str, description, balance_str = (
                    row[0].strip(), row[1].strip(), row[2].strip(), row[3].strip())

                try:
                    amount = Decimal(amount_str.replace(',', ''))
                except Exception:
                    self.stderr.write(f"  line {lineno}: bad amount {amount_str!r} — skipped")
                    errors += 1
                    continue

                if amount >= 0:
                    skipped_income += 1
                    continue

                desc_upper = description.upper()

                if self._contains_any(desc_upper, conf.INTERNAL_TRANSFER_MARKERS):
                    skipped_transfer += 1
                    continue

                # Uber for Business: before the cutoff the Ugo settlement
                # already holds the expense (skip, like any driver payout);
                # from the cutoff the bank row itself is the expense.
                is_uber_business = conf.UBER_BUSINESS_MARKER in desc_upper
                if is_uber_business:
                    try:
                        uber_date = datetime.strptime(date_str, '%d/%m/%Y').date()
                    except ValueError:
                        uber_date = None
                    if uber_date is None or uber_date < conf.UBER_BANK_EXPENSE_FROM:
                        skipped_driver += 1
                        continue
                elif self._is_driver_payment(description, desc_upper):
                    skipped_driver += 1
                    continue

                if self._is_wage_payment(desc_upper):
                    skipped_wage += 1
                    continue

                if self._is_loan_payment(desc_upper):
                    skipped_loan += 1
                    continue

                if self._is_super_payment(desc_upper):
                    skipped_super += 1
                    continue

                if self._is_ato_payment(desc_upper):
                    skipped_ato += 1
                    continue

                try:
                    tx_date = datetime.strptime(date_str, '%d/%m/%Y').date()
                except ValueError:
                    self.stderr.write(f"  line {lineno}: bad date {date_str!r} — skipped")
                    errors += 1
                    continue

                gross = abs(amount)
                row_hash = self._row_hash(date_str, amount_str, description, balance_str)

                if Transaction.objects.filter(import_hash=row_hash).exists():
                    skipped_dup += 1
                    continue

                needs_review = gross >= conf.REVIEW_THRESHOLD
                is_personal = not is_uber_business and self._contains_any(
                    desc_upper, conf.PERSONAL_EXPENSE_MARKERS)

                if is_uber_business:
                    # Subcontracted customer ride (Uber is GST-registered), so
                    # the full charge carries GST at 1/11.
                    gst_code = 'gst'
                    gst_amount = (gross / Decimal('11')).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP)
                    auto_flag = True
                    category = conf.UBER_BUSINESS_CATEGORY
                elif is_personal:
                    # Personal spend on the company account: recorded so the
                    # amount owed back stays visible, but excluded outright —
                    # no GST claim, no deduction, never triaged into P&L.
                    gst_code, gst_amount, auto_flag = 'no_gst', Decimal('0.00'), False
                    needs_review = False
                    category = conf.PERSONAL_EXPENSE_CATEGORY
                    personal += 1
                else:
                    if tx_date >= conf.GST_REGISTRATION_DATE:
                        if self._contains_any(desc_upper, conf.REVIEW_OVERRIDE_KEYWORDS):
                            # insurance / rego: no auto-GST, flag for manual review
                            gst_code, gst_amount, auto_flag = 'no_gst', Decimal('0.00'), False
                            needs_review = True
                        else:
                            gst_code, gst_amount, auto_flag = self._estimate_gst(desc_upper, gross)
                    else:
                        gst_code, gst_amount, auto_flag = 'no_gst', Decimal('0.00'), False

                    category = self._category(desc_upper)

                if needs_review:
                    held_for_review += 1

                to_create.append(Transaction(
                    date=tx_date,
                    direction='expense',
                    brand=brand,
                    description=description[:255],
                    gross_amount=gross,
                    gst_code=gst_code,
                    gst_amount=gst_amount,
                    category=category,
                    source='bank',
                    counterparty='',
                    notes='',
                    import_hash=row_hash,
                    gst_auto_estimated=auto_flag,
                    needs_review=needs_review,
                    excluded=is_personal,
                    is_tax_deductible=category not in conf.NON_TAX_DEDUCTIBLE_CATEGORIES,
                ))
                created += 1

        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING("Bank CSV import summary"))
        self.stdout.write(f"  To import (expenses):            {created}")
        self.stdout.write(f"    of which held (needs_review):    {held_for_review}")
        self.stdout.write(
            f"    of which personal (excluded):    {personal}"
            f"  → {personal} director loan repayment(s)")
        self.stdout.write(f"  Skipped — income rows:           {skipped_income}")
        self.stdout.write(f"  Skipped — driver payments:       {skipped_driver}")
        self.stdout.write(f"  Skipped — wage transfers:        {skipped_wage}")
        self.stdout.write(f"  Skipped — director loan:         {skipped_loan}")
        self.stdout.write(f"  Skipped — super contributions:   {skipped_super}")
        self.stdout.write(f"  Skipped — ATO payments:          {skipped_ato}")
        self.stdout.write(f"  Skipped — internal transfer:     {skipped_transfer}")
        self.stdout.write(f"  Skipped — duplicates:            {skipped_dup}")
        self.stdout.write(f"  Errors (bad row):                {errors}")

        if dry_run:
            self.stdout.write(self.style.WARNING("\nDRY RUN — nothing written."))
            for t in to_create:
                if t.excluded:
                    flag = " [personal — owed back, excluded]"
                elif t.needs_review:
                    flag = " [NEEDS_REVIEW]"
                elif not t.is_tax_deductible:
                    flag = " [non-deductible]"
                elif t.gst_auto_estimated and t.gst_code == 'no_gst':
                    flag = " [gst review]"
                else:
                    flag = ""
                self.stdout.write(
                    f"    {t.date}  -{t.gross_amount:>8}  {t.gst_code:8} "
                    f"{t.category:20} {t.description[:40]}{flag}")
            return

        if to_create:
            loans_created = 0
            with db_transaction.atomic():
                # PostgreSQL populates PKs on bulk_create, which the personal
                # rows need in order to link their DirectorLoan entry.
                Transaction.objects.bulk_create(to_create)
                for t in to_create:
                    if t.category == conf.PERSONAL_EXPENSE_CATEGORY:
                        if DirectorLoan.record_personal_expense(t) is not None:
                            loans_created += 1
            self.stdout.write(self.style.SUCCESS(f"\nImported {created} transactions."))
            from fleet.fuel import match_bank_transactions
            fuel_matched = match_bank_transactions()
            if fuel_matched:
                self.stdout.write(self.style.SUCCESS(
                    f"Matched {fuel_matched} fuel transaction(s) to fleet fuel logs."))
            if loans_created:
                self.stdout.write(self.style.SUCCESS(
                    f"Recorded {loans_created} director loan repayment(s) for "
                    f"personal spend. Loan balance now "
                    f"${DirectorLoan.current_balance()}."))
        else:
            self.stdout.write("\nNothing new to import.")

        review_count = sum(
            1 for t in to_create
            if t.gst_auto_estimated and t.gst_code == 'no_gst')
        if review_count:
            self.stdout.write(self.style.WARNING(
                f"{review_count} row(s) need GST review "
                f"(imported as no_gst, gst_auto_estimated=True)."))
