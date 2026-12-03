"""
Tests for the blog app: models, driver views, and business logic.

Celery tasks use transaction.on_commit which never fires inside TestCase
(the DB transaction is never committed), so email/calendar tasks are safe.
Bird proxy calls are patched where they would run synchronously.
"""
import base64
import datetime
import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch, MagicMock

import pytz
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.base import BaseCommand
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from utils.command_alerts import TelegramAlertMixin
from blog.models import (
    VirtualNumber, Driver, DriverSettlement,
    Inquiry, Post, PaypalPayment, StripePayment, PhoneMapping,
)
from blog.models.driver import DriverSettlementItem
from blog.sms_utils import format_au_phone
from regions.models import Region


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_region(slug='test-region', name='Test Region'):
    # sydney/melbourne are seeded by regions migrations, so reuse those rows.
    region, _ = Region.objects.get_or_create(
        slug=slug,
        defaults=dict(name=name, timezone='Australia/Sydney', phone='0200000000'),
    )
    return region


def make_user(username='testdriver', password='Pass1234!'):
    return User.objects.create_user(username=username, password=password)


def make_driver(user=None, region=None, must_change_password=False):
    if user is None:
        user = make_user()
    return Driver.objects.create(
        user=user,
        driver_name='Test Driver',
        driver_contact='0400000000',
        driver_email='driver@example.com',
        must_change_password=must_change_password,
        region=region,
    )


FUTURE_DATE = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()


# ---------------------------------------------------------------------------
# Model: VirtualNumber
# ---------------------------------------------------------------------------

class VirtualNumberModelTests(TestCase):

    def test_str_flags_a_number_bird_does_not_route(self):
        """The admin picks numbers off this label; an unwired one reaches nobody."""
        vn = VirtualNumber.objects.create(number='+61200000001')
        self.assertEqual(str(vn), '+61200000001 (not wired)')
        self.assertFalse(vn.is_wired)

    def test_str_is_bare_once_wired(self):
        vn = VirtualNumber.objects.create(
            number='+61200000004',
            sms_channel_id='sms-channel',
            voice_channel_id='voice-channel',
        )
        self.assertEqual(str(vn), '+61200000004')
        self.assertTrue(vn.is_wired)

    def test_one_channel_alone_is_not_wired(self):
        vn = VirtualNumber.objects.create(
            number='+61200000005', voice_channel_id='voice-only',
        )
        self.assertFalse(vn.is_wired)

    def test_number_unique(self):
        VirtualNumber.objects.create(number='+61200000002')
        with self.assertRaises(Exception):
            VirtualNumber.objects.create(number='+61200000002')


# ---------------------------------------------------------------------------
# Model: Driver
# ---------------------------------------------------------------------------

class DriverModelTests(TestCase):

    def test_create_driver(self):
        driver = make_driver()
        self.assertEqual(driver.driver_name, 'Test Driver')
        self.assertFalse(driver.must_change_password)

    def test_str_returns_driver_name(self):
        driver = make_driver()
        self.assertEqual(str(driver), 'Test Driver')

    def test_driver_with_virtual_number(self):
        vn = VirtualNumber.objects.create(number='+61200000003')
        driver = make_driver()
        driver.virtual_number = vn
        driver.save()
        self.assertEqual(driver.virtual_number.number, '+61200000003')

    def test_driver_region_nullable(self):
        driver = make_driver()
        self.assertIsNone(driver.region)

    def test_driver_is_default_false_by_default(self):
        driver = make_driver()
        self.assertFalse(driver.is_default)


# ---------------------------------------------------------------------------
# Model: DriverSettlement
# ---------------------------------------------------------------------------

class DriverSettlementModelTests(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin', 'admin@x.com', 'pass')
        self.driver = make_driver()
        self.today = datetime.date.today()

    def _make(self, number, total, **kwargs):
        return DriverSettlement.objects.create(
            driver=self.driver,
            settlement_number=number,
            from_date=self.today,
            to_date=self.today,
            total_amount=Decimal(total),
            settled_by=self.admin,
            **kwargs,
        )

    def test_create_settlement(self):
        s = self._make('TEST-SET-1', '150.00', note='Weekly run')
        self.assertEqual(s.total_amount, Decimal('150.00'))
        self.assertEqual(s.status, 'draft')

    def test_str_contains_number_driver_and_amount(self):
        s = self._make('TEST-SET-2', '75.50')
        self.assertIn('TEST-SET-2', str(s))
        self.assertIn('Test Driver', str(s))
        self.assertIn('75.50', str(s))

    def test_ordering_newest_first(self):
        now = timezone.now()
        s1 = self._make('TEST-SET-3', '10', settled_at=now - datetime.timedelta(hours=1))
        s2 = self._make('TEST-SET-4', '20', settled_at=now)
        qs = list(DriverSettlement.objects.filter(driver=self.driver))
        self.assertEqual([s.pk for s in qs], [s2.pk, s1.pk])

    def test_cascade_delete_with_driver(self):
        self._make('TEST-SET-5', '50')
        driver_pk = self.driver.pk
        self.driver.delete()
        self.assertFalse(DriverSettlement.objects.filter(driver_id=driver_pk).exists())


# ---------------------------------------------------------------------------
# Model: Inquiry
# ---------------------------------------------------------------------------

class InquiryModelTests(TestCase):

    def setUp(self):
        self.region = make_region()

    def test_create_minimal_inquiry(self):
        inq = Inquiry.objects.create(
            name='Alice',
            email='alice@example.com',
            no_of_passenger='2',
        )
        self.assertEqual(inq.name, 'Alice')
        self.assertFalse(inq.is_confirmed)
        self.assertFalse(inq.cancelled)
        self.assertFalse(inq.sent_email)

    def test_inquiry_defaults(self):
        inq = Inquiry.objects.create(name='Bob', email='bob@example.com', no_of_passenger='1')
        self.assertFalse(inq.cash)
        self.assertFalse(inq.cruise)
        self.assertFalse(inq.prepay)
        self.assertFalse(inq.pending)

    def test_inquiry_with_region(self):
        inq = Inquiry.objects.create(
            name='Carol',
            email='carol@example.com',
            no_of_passenger='3',
            region=self.region,
        )
        self.assertEqual(inq.region.slug, 'test-region')

    def test_ordering_newest_first(self):
        i1 = Inquiry.objects.create(name='X', email='x@x.com', no_of_passenger='1')
        i2 = Inquiry.objects.create(name='Y', email='y@y.com', no_of_passenger='1')
        qs = list(Inquiry.objects.all())
        self.assertEqual(qs[0].pk, i2.pk)


# ---------------------------------------------------------------------------
# Model: Post
# ---------------------------------------------------------------------------

class PostModelTests(TestCase):

    def setUp(self):
        self.region = make_region()

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_create_minimal_post(self, mock_close, mock_create):
        post = Post.objects.create(
            name='Dan',
            email='dan@example.com',
            no_of_passenger='2',
            price='100',
        )
        self.assertEqual(post.name, 'Dan')
        self.assertFalse(post.cancelled)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_invoice_name_uses_booker_name_when_set(self, mock_close, mock_create):
        post = Post.objects.create(
            name='Eve',
            booker_name='Corp Booker',
            email='eve@example.com',
            no_of_passenger='1',
            price='80',
        )
        self.assertEqual(post.invoice_name, 'Corp Booker')

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_invoice_name_falls_back_to_name(self, mock_close, mock_create):
        post = Post.objects.create(
            name='Frank',
            email='frank@example.com',
            no_of_passenger='1',
            price='60',
        )
        self.assertEqual(post.invoice_name, 'Frank')

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_ordering_newest_first(self, mock_close, mock_create):
        p1 = Post.objects.create(name='G', email='g@g.com', no_of_passenger='1', price='10')
        p2 = Post.objects.create(name='H', email='h@h.com', no_of_passenger='1', price='10')
        qs = list(Post.objects.all())
        self.assertEqual(qs[0].pk, p2.pk)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_post_with_region(self, mock_close, mock_create):
        post = Post.objects.create(
            name='Ida',
            email='ida@example.com',
            no_of_passenger='2',
            price='120',
            region=self.region,
        )
        self.assertEqual(post.region.slug, 'test-region')

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_phone_numbers_saved_without_spaces(self, mock_close, mock_create):
        post = Post.objects.create(
            name='Jo', email='jo@example.com', no_of_passenger='1', price='10',
            contact=' 0412 345 678 ', booker_contact='+61 400 111 222',
        )
        post.refresh_from_db()
        self.assertEqual(post.contact, '0412345678')
        self.assertEqual(post.booker_contact, '+61400111222')


# ---------------------------------------------------------------------------
# Post.commission_rate autofill
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class PostCommissionRateTests(TestCase):
    """The driver's default rate must be stamped on the booking however the
    driver got assigned, not only through the admin form.

    It was admin-only until 2026-08-17, so every job a driver accepted from
    their own dashboard (driver_accept_job, live 2026-08-09) was booked at 0%
    and settled at the full driver_price — Loly was paid 5% too much on every
    job from 2026-08-11 on.
    """

    def setUp(self):
        self.driver = make_driver()
        self.driver.commission_rate = Decimal('5.00')
        self.driver.save()

    def _post(self, **kw):
        return Post.objects.create(
            name='Pax', email='p@x.com', no_of_passenger='1', price='110',
            driver_price='100', **kw,
        )

    def test_rate_stamped_when_driver_assigned_on_create(self, *_):
        post = self._post(driver=self.driver)
        self.assertEqual(post.commission_rate, Decimal('5.00'))
        self.assertEqual(post.commission_amount, Decimal('5.00'))
        self.assertEqual(post.subcontractor_payout, Decimal('95.00'))

    def test_rate_stamped_when_driver_assigned_later(self, *_):
        post = self._post()
        self.assertEqual(post.commission_rate, Decimal('0'))
        post.driver = self.driver
        post.save()
        self.assertEqual(post.commission_rate, Decimal('5.00'))

    def test_rate_stamped_on_partial_save(self, *_):
        """driver_accept_job saves update_fields=['driver', 'use_proxy'] — the
        rate is worthless if it never reaches the database."""
        post = self._post()
        post.driver = self.driver
        post.use_proxy = True
        post.save(update_fields=['driver', 'use_proxy'])

        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('5.00'))

    def test_hand_typed_rate_is_not_overwritten(self, *_):
        post = self._post(driver=self.driver, commission_rate=Decimal('12.00'))
        post.save()
        self.assertEqual(post.commission_rate, Decimal('12.00'))

    def test_unassigned_post_keeps_zero_rate(self, *_):
        post = self._post()
        self.assertEqual(post.commission_rate, Decimal('0'))
        self.assertEqual(post.commission_amount, Decimal('0'))

    def test_no_commission_on_driver_collected_cash(self, *_):
        """The customer paid the driver directly, so the company never handled
        the money and charges nothing on it. Stamping a rate would only put a
        deduction on the dashboard that no settlement ever collects."""
        post = self._post(driver=self.driver, cash=True)

        self.assertTrue(post.driver_collected_cash)
        self.assertEqual(post.commission_rate, Decimal('0'))
        self.assertEqual(post.commission_amount, Decimal('0'))
        self.assertEqual(post.subcontractor_payout, Decimal('100.00'))

    def _no_commission_driver(self):
        other = make_driver(user=make_user(username='nocomm'))
        self.assertEqual(other.commission_rate, Decimal('0'))
        return other

    def test_rate_cleared_when_moved_to_no_commission_driver(self, *_):
        """A job moved from a 5% driver to Don (0%) kept the 5% and settled
        $3.05 short on 2026-10-25."""
        post = self._post(driver=self.driver)
        post.driver = self._no_commission_driver()
        post.save()

        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('0'))
        self.assertEqual(post.subcontractor_payout, Decimal('100.00'))

    def test_rate_follows_move_to_commission_driver(self, *_):
        post = self._post(driver=self._no_commission_driver())
        self.assertEqual(post.commission_rate, Decimal('0'))
        post.driver = self.driver
        post.save()
        self.assertEqual(post.commission_rate, Decimal('5.00'))

    def test_rate_cleared_when_driver_removed(self, *_):
        """Unassigning must not leave a rate behind for the next driver."""
        post = self._post(driver=self.driver)
        post.driver = None
        post.save()
        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('0'))

        post.driver = self._no_commission_driver()
        post.save()
        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('0'))

    def test_rate_change_reaches_database_on_partial_save(self, *_):
        post = self._post(driver=self.driver)
        post.driver = self._no_commission_driver()
        post.save(update_fields=['driver'])

        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('0'))

    def test_rate_typed_with_driver_change_is_kept(self, *_):
        post = self._post(driver=self.driver)
        post.driver = self._no_commission_driver()
        post.commission_rate = Decimal('12.00')
        post.save()

        post.refresh_from_db()
        self.assertEqual(post.commission_rate, Decimal('12.00'))


# ---------------------------------------------------------------------------
# Calendar event description
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class CalendarEventDescriptionTests(TestCase):

    def _post(self, **kw):
        kw.setdefault('pickup_date', datetime.date.today())
        kw.setdefault('pickup_time', '09:00')
        kw.setdefault('price', '110')
        return Post.objects.create(
            name='Pax', email='p@x.com', no_of_passenger='1', **kw,
        )

    def test_driver_price_in_description(self, *_):
        from utils.calendar_sync import build_event_data

        post = self._post(driver_price='100', driver=make_driver())
        self.assertIn('dp:$100', build_event_data(post)['description'])

    def test_driver_price_omitted_when_blank(self, *_):
        """price is blank too, so Post.save() has nothing to derive it from."""
        from utils.calendar_sync import build_event_data

        post = self._post(price='', driver_price='', driver=make_driver())
        self.assertNotIn('dp:$', build_event_data(post)['description'])

    def test_driver_price_omitted_when_unassigned(self, *_):
        from utils.calendar_sync import build_event_data

        post = self._post(driver_price='100')
        self.assertNotIn('dp:$', build_event_data(post)['description'])

    def test_driver_price_omitted_for_owner_driver(self, *_):
        """sam/sung/peter are the owner on a wage — the title's price is enough."""
        from utils.calendar_sync import build_event_data

        driver = make_driver()
        driver.driver_name = 'Sung'
        driver.save()
        post = self._post(driver_price='100', driver=driver)
        self.assertNotIn('dp:$', build_event_data(post)['description'])

    def test_region_follows_driver_price_in_description(self, *_):
        from utils.calendar_sync import build_event_data

        post = self._post(driver_price='100', driver=make_driver(),
                          region=make_region('test-sydney', 'Sydney'))
        self.assertIn('dp:$100 Sydney', build_event_data(post)['description'])


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class BookingCalendarAdminTests(TestCase):
    """Admin month calendar (PostAdmin.calendar_view) — same title/details
    as the Google company calendar, read from the database."""

    def setUp(self):
        self.client.force_login(User.objects.create_superuser('boss', 'boss@x.com', 'pass'))
        self.url = reverse('admin:blog_post_calendar')

    def _post(self, **kw):
        kw.setdefault('pickup_date', datetime.date.today() + timedelta(days=3))
        kw.setdefault('pickup_time', '09:00')
        kw.setdefault('price', '110')
        kw.setdefault('start_point', 'Sydney Airport')
        return Post.objects.create(name='Pax', email='p@x.com', contact='0412345678', **kw)

    def _query(self, post):
        return {'year': post.pickup_date.year, 'month': post.pickup_date.month}

    @staticmethod
    def _shades(response):
        return [(ev['shade'], ev['color'])
                for week in response.context['weeks'] for day in week for ev in day['events']]

    def test_shows_google_style_title_and_details(self, *_):
        post = self._post(pickup_time='07:30', flight_number='QF1', no_of_passenger='2',
                          driver_price='100', driver=make_driver())
        response = self.client.get(self.url, self._query(post))
        self.assertContains(response, '07:30 QF1 Sydney Airport p2 $110 0412345678')
        self.assertContains(response, 'dp:$100')
        self.assertContains(response, reverse('admin:blog_post_change', args=[post.pk]))

    def test_cancelled_marked_and_hideable(self, *_):
        post = self._post(cancelled=True, pickup_time='10:15')
        response = self.client.get(self.url, self._query(post))
        self.assertContains(response, 'is-cancelled')
        self.assertContains(response, 'data-title="C ')
        response = self.client.get(self.url, {**self._query(post), 'cancelled': '0'})
        self.assertNotContains(response, '10:15')

    def test_driver_filter(self, *_):
        driver = make_driver()
        mine = self._post(pickup_time='08:00', driver=driver)
        self._post(pickup_time='11:00', start_point='Mascot')
        query = self._query(mine)
        for param, shown, hidden in [('', ['08:00', 'Mascot'], []),
                                     ('assigned', ['08:00'], ['Mascot']),
                                     ('none', ['Mascot'], ['08:00 Sydney Airport']),
                                     (str(driver.pk), ['08:00'], ['Mascot'])]:
            response = self.client.get(self.url, {**query, 'driver': param})
            for text in shown:
                self.assertContains(response, text)
            for text in hidden:
                self.assertNotContains(response, text)

    def test_region_filter_sticks_on_month_links(self, *_):
        region = make_region('test-bris', 'Test Bris')
        mine = self._post(pickup_time='08:00', region=region)
        self._post(pickup_time='11:00', start_point='Mascot')
        response = self.client.get(self.url, {**self._query(mine), 'region': 'test-bris', 'cancelled': '0'})
        self.assertContains(response, '08:00')
        self.assertNotContains(response, 'Mascot')
        # Markup is minified (attribute order/format changes), so check context.
        self.assertEqual(response.context['region_param'], 'test-bris')
        self.assertIn('test-bris', [r.slug for r in response.context['regions']])
        self.assertContains(response, 'region=test-bris')
        self.assertEqual(response.context['filter_query'], 'region=test-bris&cancelled=0')

    def test_colour_saved_from_popup_and_painted(self, *_):
        post = self._post(pickup_time='08:00')
        color_url = reverse('admin:blog_post_calendar_color')
        # No Post.save() → no post_save, so no Google re-sync or emails.
        with patch.object(Post, 'save') as save:
            response = self.client.post(color_url, {'post_id': post.pk, 'color': 'basil'})
        self.assertEqual(response.json(), {'ok': True, 'color': 'basil', 'shade': 'basil', 'hex': '#0b8043'})
        save.assert_not_called()
        post.refresh_from_db()
        self.assertEqual(post.calendar_color, 'basil')
        self.assertContains(self.client.get(self.url, self._query(post)), '#0b8043')

        self.client.post(color_url, {'post_id': post.pk, 'color': ''})
        post.refresh_from_db()
        self.assertEqual(post.calendar_color, '')

    def test_driver_colour_unless_booking_has_its_own(self, *_):
        driver = make_driver()
        driver.calendar_color = 'peacock'
        driver.save()
        post = self._post(pickup_time='08:00', driver=driver)
        query = self._query(post)
        self.assertEqual(self._shades(self.client.get(self.url, query)), [('peacock', '#039be5')])

        color_url = reverse('admin:blog_post_calendar_color')
        self.client.post(color_url, {'post_id': post.pk, 'color': 'grape'})
        self.assertEqual(self._shades(self.client.get(self.url, query)), [('grape', '#8e24aa')])

        # Back to default → the driver's colour again.
        response = self.client.post(color_url, {'post_id': post.pk, 'color': ''})
        self.assertEqual(response.json(), {'ok': True, 'color': '', 'shade': 'peacock', 'hex': '#039be5'})

    def test_legend_lists_only_coloured_active_drivers(self, *_):
        Driver.objects.create(driver_name='Sam', is_active=True, calendar_color='peacock')
        Driver.objects.create(driver_name='Plain', is_active=True)
        Driver.objects.create(driver_name='Gone', is_active=False, calendar_color='grape')
        response = self.client.get(self.url)
        self.assertEqual(response.context['legend'], [{'name': 'Sam', 'color': '#039be5'}])
        self.assertNotContains(response, '제목 앞 표시')

    def test_driver_list_shows_colour(self, *_):
        driver = make_driver()
        driver.calendar_color = 'peacock'
        driver.save()
        self.assertContains(self.client.get(reverse('admin:blog_driver_changelist')), '#039be5')

    def test_colour_rejects_bad_input(self, *_):
        post = self._post()
        color_url = reverse('admin:blog_post_calendar_color')
        self.assertEqual(self.client.post(color_url, {'post_id': post.pk, 'color': 'pink'}).status_code, 400)
        self.assertEqual(self.client.post(color_url, {'post_id': 'x', 'color': 'basil'}).status_code, 400)
        self.assertEqual(self.client.get(color_url).status_code, 405)

    def test_bad_month_falls_back(self, *_):
        self.assertEqual(self.client.get(self.url, {'year': 'x', 'month': '13'}).status_code, 200)

    def test_staff_only(self, *_):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_linked_from_booking_list(self, *_):
        self.assertContains(self.client.get(reverse('admin:blog_post_changelist')), self.url)


# ---------------------------------------------------------------------------
# Model: PaypalPayment
# ---------------------------------------------------------------------------

class PaypalPaymentModelTests(TestCase):

    def test_create_paypal_payment(self):
        p = PaypalPayment.objects.create(
            name='Jack',
            email='jack@x.com',
            amount=Decimal('55.00'),
            txn_id='TXN123',
        )
        self.assertFalse(p.is_processed)
        self.assertIsNone(p.processed_at)

    def test_str_pending(self):
        p = PaypalPayment.objects.create(name='Kate', email='k@k.com', amount=Decimal('30'))
        self.assertIn('Pending', str(p))

    def test_str_done(self):
        p = PaypalPayment.objects.create(
            name='Leo', email='l@l.com', amount=Decimal('40'),
            is_processed=True, processed_at=timezone.now()
        )
        self.assertIn('Done', str(p))


# ---------------------------------------------------------------------------
# PayPal IPN: refund vs dispute
# ---------------------------------------------------------------------------

class PaypalPaymentKindTests(TestCase):
    """A dispute pulls money back exactly like a refund does, so only the IPN
    metadata can tell them apart."""

    def test_positive_payment(self):
        p = PaypalPayment(amount=Decimal('100'), payment_status='Completed')
        self.assertEqual(p.kind, PaypalPayment.KIND_PAYMENT)

    def test_refund(self):
        p = PaypalPayment(amount=Decimal('-100'), payment_status='Refunded')
        self.assertEqual(p.kind, PaypalPayment.KIND_REFUND)

    def test_dispute_reversal(self):
        p = PaypalPayment(amount=Decimal('-100'), payment_status='Reversed')
        self.assertEqual(p.kind, PaypalPayment.KIND_DISPUTE)

    def test_case_notification_is_a_dispute(self):
        p = PaypalPayment(amount=Decimal('0'), txn_type='new_case', case_id='PP-R-UKB-1')
        self.assertEqual(p.kind, PaypalPayment.KIND_DISPUTE)

    def test_cancelled_reversal_is_not_a_new_payment(self):
        """Funds coming back are positive, but booking them as a payment would
        mark the bookings paid a second time."""
        p = PaypalPayment(amount=Decimal('100'), payment_status='Canceled_Reversal')
        self.assertEqual(p.kind, PaypalPayment.KIND_DISPUTE_RESOLVED)

    def test_legacy_rows_fall_back_to_the_sign(self):
        """Rows written before the metadata existed must keep behaving as before."""
        self.assertEqual(PaypalPayment(amount=Decimal('-50')).kind, PaypalPayment.KIND_REFUND)
        self.assertEqual(PaypalPayment(amount=Decimal('50')).kind, PaypalPayment.KIND_PAYMENT)


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class PaypalDisputeHandlingTests(TestCase):

    def setUp(self):
        self.payer = PaypalPayment.objects.create(
            name='Sal Collins', email='sal@example.com',
            amount=Decimal('-269.74'), txn_id='REV1',
            payment_status='Reversed', parent_txn_id='PAY1',
            case_id='PP-R-UKB-641959771', reason_code='not_as_described',
        )

    def _booking(self, **kw):
        defaults = dict(
            name='Sal Collins', email='sal@example.com',
            no_of_passenger='2', price='135', paid='135',
            pickup_date=datetime.date.today() + timedelta(days=30),
        )
        defaults.update(kw)
        return Post.objects.create(**defaults)

    @patch('blog.blog_utils.send_telegram_sync')
    def test_dispute_flags_booking_without_emailing_customer(self, mock_tg, *mocks):
        from blog.blog_utils import handle_paypal_dispute

        post = self._booking()
        handle_paypal_dispute(self.payer)
        post.refresh_from_db()

        self.assertEqual(post.paypal_dispute_case_id, 'PP-R-UKB-641959771')
        self.assertIsNotNone(post.paypal_dispute_opened_at)
        self.assertIn('PAYPAL DISPUTE', post.notice)
        # nothing settled yet — refund stays untouched, customer gets no mail
        self.assertEqual(post.refund, Decimal('0'))
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(mock_tg.called)
        self.assertIn('DISPUTE', mock_tg.call_args[0][0])

    @patch('blog.blog_utils.send_telegram_sync')
    def test_dispute_prefers_future_bookings(self, mock_tg, *mocks):
        from blog.blog_utils import handle_paypal_dispute

        past = self._booking(pickup_date=datetime.date.today() - timedelta(days=200))
        future = self._booking()
        handle_paypal_dispute(self.payer)

        past.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(past.paypal_dispute_case_id, '')
        self.assertEqual(future.paypal_dispute_case_id, 'PP-R-UKB-641959771')

    @patch('blog.blog_utils.send_telegram_sync')
    def test_resolution_clears_the_flag(self, mock_tg, *mocks):
        from blog.blog_utils import handle_paypal_dispute, handle_paypal_dispute_resolved

        post = self._booking()
        handle_paypal_dispute(self.payer)

        returned = PaypalPayment.objects.create(
            name='Sal Collins', email='sal@example.com',
            amount=Decimal('269.74'), txn_id='REV2',
            payment_status='Canceled_Reversal', case_id='PP-R-UKB-641959771',
        )
        handle_paypal_dispute_resolved(returned)

        post.refresh_from_db()
        self.assertEqual(post.paypal_dispute_case_id, '')
        self.assertIsNone(post.paypal_dispute_opened_at)
        self.assertIn('DISPUTE resolved', post.notice)

    @patch('blog.blog_utils.send_telegram_sync')
    @patch('blog.blog_utils.send_html_email')
    def test_task_routes_dispute_away_from_the_refund_path(self, mock_mail, mock_tg, *mocks):
        """The whole point: a dispute must not take the refund path, which
        emails the customer that a refund has been processed."""
        from blog.tasks import notify_user_payment_paypal

        post = self._booking()
        notify_user_payment_paypal(self.payer.pk)

        post.refresh_from_db()
        self.payer.refresh_from_db()
        self.assertTrue(self.payer.is_processed)
        self.assertEqual(post.refund, Decimal('0'))
        self.assertFalse(mock_mail.called)
        self.assertIn('DISPUTE', mock_tg.call_args[0][0])

    @patch('blog.blog_utils.send_telegram_sync')
    @patch('blog.blog_utils.send_html_email')
    def test_returned_funds_are_not_booked_as_a_new_payment(self, mock_mail, mock_tg, *mocks):
        from blog.tasks import notify_user_payment_paypal

        post = self._booking(paid='')
        returned = PaypalPayment.objects.create(
            name='Sal Collins', email='sal@example.com',
            amount=Decimal('269.74'), txn_id='REV3',
            payment_status='Canceled_Reversal', case_id='PP-R-UKB-641959771',
        )
        notify_user_payment_paypal(returned.pk)

        post.refresh_from_db()
        self.assertEqual(post.paid or '', '')  # not marked paid all over again


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class PaymentPostMatchingTests(TestCase):
    """A payment goes to the payer's own bookings; same-name bookings under
    another email are only a fallback when the email has nothing upcoming."""

    def _payment(self, amount='100.00', **kw):
        defaults = dict(name='Kuniko Scholberg', email='Kuniko3@bigpond.com',
                        amount=Decimal(amount), txn_id='PAYK1', payment_status='Completed')
        defaults.update(kw)
        return PaypalPayment(**defaults)

    def _booking(self, days=40, **kw):
        defaults = dict(
            name='Kuniko Scholberg', email='kuniko3@bigpond.com',
            no_of_passenger='5', price='100',
            pickup_date=datetime.date.today() + timedelta(days=days),
        )
        defaults.update(kw)
        return Post.objects.create(**defaults)

    def test_same_name_duplicate_under_other_email_is_ignored(self, *mocks):
        from blog.blog_utils import match_posts_for_payment

        own = self._booking()
        self._booking(email='akachaka925@gmail.com', price='106')
        self.assertEqual(list(match_posts_for_payment(self._payment())), [own])

    def test_falls_back_to_name_when_email_has_no_upcoming_booking(self, *mocks):
        from blog.blog_utils import match_posts_for_payment

        past = self._booking(days=-200)
        other = self._booking(email='akachaka925@gmail.com', price='106')
        matched = set(match_posts_for_payment(self._payment()))
        self.assertEqual(matched, {past, other})

    def test_blank_payer_email_matches_by_name_only(self, *mocks):
        from blog.blog_utils import match_posts_for_payment

        self._booking(name='Someone Else', email='')
        named = self._booking(email='akachaka925@gmail.com')
        self.assertEqual(list(match_posts_for_payment(self._payment(email=''))), [named])

    @patch('blog.tasks.send_post_confirmation_email_task')
    @patch('blog.blog_utils.send_telegram_sync')
    @patch('blog.blog_utils.render_email_template', return_value='')
    @patch('blog.blog_utils.send_html_email')
    def test_paid_booking_gets_success_email_not_discrepancy(self, mock_mail, mock_render, mock_tg, mock_confirm, *mocks):
        from blog.tasks import notify_user_payment_paypal

        own = self._booking()
        dup = self._booking(email='akachaka925@gmail.com', price='106')
        payment = self._payment()
        payment.amount = Decimal(str(round(100 * float(payment.surcharge_factor), 2)))
        payment.save()
        notify_user_payment_paypal(payment.pk)

        own.refresh_from_db()
        dup.refresh_from_db()
        self.assertEqual(float(own.paid), 100.0)
        self.assertFalse(dup.paid)
        template = mock_render.call_args[0][0]
        self.assertEqual(template, 'html_email-payment-success.html')


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class CancelStateTelegramAlertTests(TestCase):
    """Cancelling a paid booking, or money landing on a cancelled one, is
    flagged on Telegram so a mistaken admin edit cannot go unnoticed."""

    def _booking(self, **kw):
        defaults = dict(
            name='Rachel Coleman', email='r.j.coleman@xtra.co.nz',
            no_of_passenger='2', price='95', sent_email=True,
            pickup_date=datetime.date.today() + timedelta(days=7),
        )
        defaults.update(kw)
        return Post.objects.create(**defaults)

    def _save(self, post, **fields):
        post = Post.objects.get(pk=post.pk)
        for k, v in fields.items():
            setattr(post, k, v)
        with patch('blog.tasks.send_telegram_task.delay') as tg, \
                self.captureOnCommitCallbacks(execute=True):
            post.save()
        return tg

    def test_cancelling_paid_booking_alerts(self, *mocks):
        post = self._booking(paid='95')
        tg = self._save(post, paid='', cancelled=True)
        tg.assert_called_once()
        self.assertIn('Paid booking cancelled', tg.call_args[0][0])
        self.assertIn('$95 → $0', tg.call_args[0][0])

    def test_cancelling_refunded_booking_does_not_alert(self, *mocks):
        post = self._booking(paid='95')
        tg = self._save(post, cancelled=True, refund=Decimal('95'))
        tg.assert_not_called()

    def test_cancelling_unpaid_booking_does_not_alert(self, *mocks):
        post = self._booking()
        tg = self._save(post, cancelled=True)
        tg.assert_not_called()

    def test_payment_on_cancelled_booking_alerts(self, *mocks):
        post = self._booking(cancelled=True)
        tg = self._save(post, paid='95')
        tg.assert_called_once()
        self.assertIn('Payment landed on a cancelled booking', tg.call_args[0][0])

    @patch('blog.tasks.send_post_confirmation_email_task')
    @patch('blog.blog_utils.render_email_template', return_value='')
    @patch('blog.blog_utils.send_html_email')
    def test_payment_flags_payers_other_cancelled_booking(self, mock_mail, mock_render, mock_confirm, *mocks):
        from blog.tasks import notify_user_payment_paypal

        self._booking(price='10')
        cancelled = self._booking(cancelled=True, pickup_date=datetime.date.today() + timedelta(days=10))
        Post.objects.filter(pk=cancelled.pk).update(paid='')
        payment = PaypalPayment(name='Rachel Coleman', email='r.j.coleman@xtra.co.nz',
                                amount=Decimal('10.00'), txn_id='PAYRC1', payment_status='Completed')
        payment.amount = Decimal(str(round(10 * float(payment.surcharge_factor), 2)))
        payment.save()
        with patch('blog.blog_utils.send_telegram_sync') as tg:
            notify_user_payment_paypal(payment.pk)

        alerts = [c[0][0] for c in tg.call_args_list if 'cancelled upcoming' in c[0][0]]
        self.assertEqual(len(alerts), 1)
        self.assertIn(f'#{cancelled.pk}', alerts[0])

    @patch('blog.tasks.send_post_confirmation_email_task')
    @patch('blog.blog_utils.render_email_template', return_value='')
    @patch('blog.blog_utils.send_html_email')
    def test_payment_skips_payers_refunded_cancelled_booking(self, mock_mail, mock_render, mock_confirm, *mocks):
        from blog.tasks import notify_user_payment_paypal

        self._booking(price='10')
        refunded = self._booking(cancelled=True, pickup_date=datetime.date.today() + timedelta(days=10))
        Post.objects.filter(pk=refunded.pk).update(paid='95', refund=Decimal('95'))
        payment = PaypalPayment(name='Rachel Coleman', email='r.j.coleman@xtra.co.nz',
                                amount=Decimal('10.00'), txn_id='PAYRC4', payment_status='Completed')
        payment.amount = Decimal(str(round(10 * float(payment.surcharge_factor), 2)))
        payment.save()
        with patch('blog.blog_utils.send_telegram_sync') as tg:
            notify_user_payment_paypal(payment.pk)

        self.assertFalse([c for c in tg.call_args_list if 'cancelled upcoming' in c[0][0]])

    @patch('blog.tasks.send_post_confirmation_email_task')
    @patch('blog.blog_utils.render_email_template', return_value='')
    @patch('blog.blog_utils.send_html_email')
    def test_overpayment_alerts_unapplied_amount(self, mock_mail, mock_render, mock_confirm, *mocks):
        from blog.tasks import notify_user_payment_paypal

        post = self._booking()
        payment = PaypalPayment(name='Rachel Coleman', email='r.j.coleman@xtra.co.nz',
                                amount=Decimal('0'), txn_id='PAYRC2', payment_status='Completed')
        payment.amount = Decimal(str(round(120 * float(payment.surcharge_factor), 2)))
        payment.save()
        with patch('blog.blog_utils.send_telegram_sync') as tg:
            notify_user_payment_paypal(payment.pk)

        post.refresh_from_db()
        self.assertEqual(float(post.paid), 95.0)
        alerts = [c[0][0] for c in tg.call_args_list if 'Overpaid' in c[0][0]]
        self.assertEqual(len(alerts), 1)
        self.assertIn('$25 not applied', alerts[0])

    @patch('blog.tasks.send_post_confirmation_email_task')
    @patch('blog.blog_utils.render_email_template', return_value='')
    @patch('blog.blog_utils.send_html_email')
    def test_exact_payment_does_not_alert_overpaid(self, mock_mail, mock_render, mock_confirm, *mocks):
        from blog.tasks import notify_user_payment_paypal

        self._booking()
        payment = PaypalPayment(name='Rachel Coleman', email='r.j.coleman@xtra.co.nz',
                                amount=Decimal('0'), txn_id='PAYRC3', payment_status='Completed')
        payment.amount = Decimal(str(round(95 * float(payment.surcharge_factor), 2)))
        payment.save()
        with patch('blog.blog_utils.send_telegram_sync') as tg:
            notify_user_payment_paypal(payment.pk)

        self.assertFalse([c for c in tg.call_args_list if 'Overpaid' in c[0][0]])


# ---------------------------------------------------------------------------
# Model: StripePayment
# ---------------------------------------------------------------------------

class StripePaymentModelTests(TestCase):

    def test_create_stripe_payment(self):
        p = StripePayment.objects.create(
            name='Mia',
            email='mia@x.com',
            amount=Decimal('99.00'),
            payment_intent_id='pi_abc123',
        )
        self.assertFalse(p.is_processed)

    def test_str_pending(self):
        p = StripePayment.objects.create(
            name='Ned', email='n@n.com', amount=Decimal('50'),
            payment_intent_id='pi_xyz'
        )
        self.assertIn('Pending', str(p))

    def test_payment_intent_id_unique(self):
        StripePayment.objects.create(payment_intent_id='pi_dup', amount=Decimal('10'))
        with self.assertRaises(Exception):
            StripePayment.objects.create(payment_intent_id='pi_dup', amount=Decimal('20'))


class StripeChargeRefundedTests(TestCase):
    """charge.refunded webhook → negative StripePayment per succeeded refund."""

    def _charge(self, pi='pi_orig', billing=None):
        import stripe
        return stripe.StripeObject.construct_from({
            'id': 'ch_1', 'payment_intent': pi, 'amount_refunded': 12250,
            'billing_details': billing or {'name': None, 'email': None},
        }, 'k')

    def _refunds(self, *rows):
        import stripe
        lst = MagicMock()
        lst.auto_paging_iter.return_value = [
            stripe.StripeObject.construct_from(r, 'k') for r in rows
        ]
        return lst

    def _run(self, charge, refunds):
        from basecamp.modules.payment_utils import handle_charge_refunded
        with patch('basecamp.modules.payment_utils.stripe.Refund.list', return_value=refunds):
            handle_charge_refunded(charge)

    def test_partial_refund_uses_original_payer(self):
        StripePayment.objects.create(name='Kate Vose', email='kate@x.com',
                                     amount=Decimal('123.00'), payment_intent_id='pi_orig')
        self._run(self._charge(), self._refunds(
            {'id': 're_1', 'amount': 12250, 'status': 'succeeded'}))
        row = StripePayment.objects.get(payment_intent_id='re_1')
        self.assertEqual(row.amount, Decimal('-122.50'))
        self.assertEqual((row.name, row.email), ('Kate Vose', 'kate@x.com'))

    def test_redelivery_and_second_partial_refund(self):
        StripePayment.objects.create(name='A', email='a@x.com',
                                     amount=Decimal('100'), payment_intent_id='pi_orig')
        first = {'id': 're_1', 'amount': 3000, 'status': 'succeeded'}
        self._run(self._charge(), self._refunds(first))
        self._run(self._charge(), self._refunds(first))   # webhook redelivered
        self._run(self._charge(), self._refunds(
            {'id': 're_2', 'amount': 2000, 'status': 'succeeded'}, first))
        amounts = sorted(StripePayment.objects.filter(amount__lt=0)
                         .values_list('amount', flat=True))
        self.assertEqual(amounts, [Decimal('-30.00'), Decimal('-20.00')])

    def test_skips_unsucceeded_and_falls_back_to_billing(self):
        self._run(self._charge(billing={'name': 'B', 'email': 'b@x.com'}), self._refunds(
            {'id': 're_p', 'amount': 500, 'status': 'pending'},
            {'id': 're_s', 'amount': 700, 'status': 'succeeded'}))
        self.assertFalse(StripePayment.objects.filter(payment_intent_id='re_p').exists())
        row = StripePayment.objects.get(payment_intent_id='re_s')
        self.assertEqual((row.name, row.email, row.amount), ('B', 'b@x.com', Decimal('-7.00')))


# ---------------------------------------------------------------------------
# Model: PhoneMapping
# ---------------------------------------------------------------------------

class PhoneMappingModelTests(TestCase):

    def test_create_phone_mapping(self):
        pm = PhoneMapping.objects.create(
            from_number='+61200000010',
            to_number='+61400000010',
            driver_name='Test Driver',
        )
        self.assertEqual(pm.from_number, '+61200000010')


# ---------------------------------------------------------------------------
# Bird proxy
#
# Regression cover for a live incident: the customer's email advertised the
# shared BIRD_NUMBER while the driver's dashboard showed their pooled virtual
# number, so the two sides dialled different numbers. Worse, the pooled number
# had no Bird webhook at all, so the driver's leg reached nothing and said so
# to no one.
#
# The invariants that keep that from recurring:
#   - every surface resolves the number through one function, so the driver and
#     the customer are never told different things;
#   - a number is only ever advertised once Bird actually routes it to us.
# ---------------------------------------------------------------------------

VOICE_CHANNEL = 'aaaaaaaa-0000-4000-8000-000000000001'
SMS_CHANNEL = 'bbbbbbbb-0000-4000-8000-000000000002'


# Routing tests post unsigned webhooks; signing itself is WebhookSignatureTests'.
@override_settings(BIRD_WEBHOOK_REQUIRE_SIGNATURE=False)
class ProxyNumberTestCase(TestCase):
    """Shared fixture: one driver, one pooled number, one live session."""

    DRIVER_VNUM = '+61485908774'
    CUSTOMER = '+61411111111'
    DRIVER_PHONE = '+61400000001'

    def setUp(self):
        self.vnum = VirtualNumber.objects.create(number=self.DRIVER_VNUM)
        self.driver = make_driver(user=make_user('proxydrv'))
        self.driver.driver_contact = self.DRIVER_PHONE
        self.driver.virtual_number = self.vnum
        self.driver.save()
        # post_save runs create_bird_mapping, which opens the proxy session.
        self.post = Post.objects.create(
            name='Customer', contact=self.CUSTOMER, driver=self.driver,
            pickup_date=datetime.date.today(),
            pickup_time=timezone.localtime().strftime('%H:%M'),
            direction='Pickup from Intl Airport', use_proxy=True,
        )

    def wire(self):
        """What `sync_bird_channels` does once Bird is routing the number."""
        self.vnum.sms_channel_id = SMS_CHANNEL
        self.vnum.voice_channel_id = VOICE_CHANNEL
        self.vnum.save()

    # -- surfaces ----------------------------------------------------------
    def email_number(self):
        from utils.booking_helper import build_reminder_context
        return build_reminder_context(self.post, '10:00 AM', self.driver)['bird_number']

    def calendar_number(self):
        from utils.calendar_sync import _get_contact_display
        return _get_contact_display(self.post)

    def dashboard_number(self):
        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)
        trips = response.context['trips']
        return trips[0]['proxy_number'] if trips else None

    # -- webhooks ----------------------------------------------------------
    def call(self, from_number, channel_id=VOICE_CHANNEL):
        """Drive the voice webhook; return (bridge_url, bridge_payload)."""
        captured = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            captured['url'] = url
            captured['payload'] = json or {}
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            return resp

        path = f'/webhook/bird/voice/{channel_id}/' if channel_id else '/webhook/bird/voice/'
        with patch('blog.bird_webhooks.requests.post', side_effect=fake_post):
            Client().post(
                path,
                data=json.dumps({'payload': {
                    'id': 'call-1', 'from': from_number, 'status': 'starting',
                }}),
                content_type='application/json',
                secure=True,
            )
        return captured.get('url'), captured.get('payload', {})

    def text(self, from_number, channel_id=SMS_CHANNEL):
        """Drive the SMS webhook; return the channel we replied on."""
        captured = {}

        def fake_send(to_number, body, channel_id=None):
            captured['to'] = to_number
            captured['channel_id'] = channel_id
            return {}

        with patch('blog.bird_webhooks.send_bird_sms', side_effect=fake_send):
            Client().post(
                f'/webhook/bird/sms/{channel_id}/',
                data=json.dumps({'payload': {
                    'sender': {'contact': {'identifierValue': from_number}},
                    'body': {'text': {'text': 'hi'}},
                }}),
                content_type='application/json',
                secure=True,
            )
        return captured


class ProxyNumberResolutionTests(ProxyNumberTestCase):

    def test_unwired_number_is_never_advertised(self):
        """A number assigned in the admin but absent from Bird reaches nobody."""
        self.assertFalse(self.vnum.is_wired)
        self.assertEqual(self.calendar_number(), settings.BIRD_NUMBER)
        self.assertEqual(self.dashboard_number(), settings.BIRD_NUMBER)
        self.assertEqual(self.email_number(), format_au_phone(settings.BIRD_NUMBER))

    def test_wired_number_is_used_everywhere(self):
        self.wire()
        self.assertEqual(self.calendar_number(), self.DRIVER_VNUM)
        self.assertEqual(self.dashboard_number(), self.DRIVER_VNUM)
        self.assertEqual(self.email_number(), format_au_phone(self.DRIVER_VNUM))

    def test_driver_and_customer_are_never_told_different_numbers(self):
        """The actual incident: dashboard said one number, email said another."""
        for wired in (False, True):
            with self.subTest(wired=wired):
                if wired:
                    self.wire()
                self.assertEqual(
                    format_au_phone(self.dashboard_number()),
                    self.email_number(),
                )

    def test_driver_without_a_pooled_number_still_gets_a_session(self):
        self.driver.virtual_number = None
        self.driver.save()
        self.assertTrue(PhoneMapping.objects.filter(from_number=self.CUSTOMER).exists())
        self.assertEqual(self.calendar_number(), settings.BIRD_NUMBER)

    def test_overseas_customer_gets_the_real_contact(self):
        """AU proxy numbers aren't reachable from abroad, so don't pretend."""
        self.wire()
        self.post.contact = '+821012345678'
        self.post.save()
        self.assertIsNone(self.email_number())
        self.assertEqual(self.calendar_number(), '+821012345678')

    def test_no_proxy_when_use_proxy_is_off(self):
        self.post.use_proxy = False
        self.post.save()
        self.assertIsNone(self.email_number())
        self.assertEqual(self.calendar_number(), self.CUSTOMER)


DRIVER2_VOICE_CHANNEL = 'cccccccc-0000-4000-8000-000000000003'
DRIVER2_SMS_CHANNEL = 'dddddddd-0000-4000-8000-000000000004'


class SameCustomerConcurrentBookingsTests(ProxyNumberTestCase):
    """A repeat customer with two live bookings must not lose either proxy
    session — and, short of a proxy number, the dashboard falls back to
    showing the customer's real contact (see dashboard.html), so losing the
    mapping isn't just cosmetic, it leaks the customer's number."""

    def _second_booking(self, pickup_time=None, wire=False):
        driver2 = make_driver(user=make_user('proxydrv2'))
        vnum2 = VirtualNumber.objects.create(number='+61485908775')
        driver2.driver_contact = '+61400000002'
        driver2.virtual_number = vnum2
        driver2.save()
        if wire:
            vnum2.voice_channel_id = DRIVER2_VOICE_CHANNEL
            vnum2.sms_channel_id = DRIVER2_SMS_CHANNEL
            vnum2.save()
        post2 = Post.objects.create(
            name='Customer', contact=self.CUSTOMER, driver=driver2,
            pickup_date=datetime.date.today(),
            pickup_time=pickup_time or timezone.localtime().strftime('%H:%M'),
            direction='Pickup from Intl Airport', use_proxy=True,
        )
        return driver2, post2, vnum2

    def test_second_booking_gets_its_own_mapping_not_a_takeover(self):
        _, post2, _ = self._second_booking()
        self.assertEqual(
            PhoneMapping.objects.filter(from_number=self.CUSTOMER).count(), 2,
        )
        self.assertTrue(PhoneMapping.objects.filter(post=self.post).exists())
        self.assertTrue(PhoneMapping.objects.filter(post=post2).exists())

    def test_dashboard_shows_proxy_not_real_number_for_both_drivers(self):
        driver2, _, _ = self._second_booking()

        self.assertIsNotNone(self.dashboard_number())

        client = Client()
        client.force_login(driver2.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)
        trips = response.context['trips']
        self.assertIsNotNone(trips[0]['proxy_number'])
        self.assertNotEqual(trips[0]['proxy_number'], self.CUSTOMER)

    def test_closing_one_booking_leaves_the_others_mapping_alive(self):
        _, post2, _ = self._second_booking()

        self.post.use_proxy = False
        self.post.save()

        self.assertFalse(PhoneMapping.objects.filter(post=self.post).exists())
        self.assertTrue(PhoneMapping.objects.filter(post=post2).exists())

    def _push_first_booking_pickup_far_away(self):
        """Makes booking 1's pickup hours away so the time-proximity fallback
        would always prefer booking 2 (pickup ~now) — an unambiguous baseline
        to prove channel matching, not clock luck, decides the routing."""
        self.post.pickup_time = (
            timezone.localtime() + datetime.timedelta(hours=5)
        ).strftime('%H:%M')
        self.post.save()

    def test_call_on_a_drivers_own_number_wins_over_the_time_heuristic(self):
        self.wire()
        self._push_first_booking_pickup_far_away()
        driver2, post2, vnum2 = self._second_booking(wire=True)

        _, payload = self.call(self.CUSTOMER, channel_id=VOICE_CHANNEL)
        self.assertEqual(payload['to'], self.DRIVER_PHONE)

        _, payload = self.call(self.CUSTOMER, channel_id=DRIVER2_VOICE_CHANNEL)
        self.assertEqual(payload['to'], driver2.driver_contact)

    def test_text_on_a_drivers_own_number_wins_over_the_time_heuristic(self):
        self.wire()
        self._push_first_booking_pickup_far_away()
        driver2, post2, vnum2 = self._second_booking(wire=True)

        captured = self.text(self.CUSTOMER, channel_id=SMS_CHANNEL)
        self.assertEqual(captured['to'], self.DRIVER_PHONE)

        captured = self.text(self.CUSTOMER, channel_id=DRIVER2_SMS_CHANNEL)
        self.assertEqual(captured['to'], driver2.driver_contact)

    def test_shared_channel_still_falls_back_to_the_time_heuristic(self):
        """Neither driver has a wired number, so only caller ID is known —
        the closest-pickup fallback is the best we can do."""
        self._push_first_booking_pickup_far_away()
        driver2, post2, vnum2 = self._second_booking()

        _, payload = self.call(self.CUSTOMER, channel_id=None)
        self.assertEqual(payload['to'], driver2.driver_contact)


class ProxyBridgeTests(ProxyNumberTestCase):

    def test_both_legs_bridge_on_the_channel_the_call_arrived_on(self):
        """A call_id only exists on its own channel; bridging it elsewhere 400s."""
        self.wire()

        url, payload = self.call(self.CUSTOMER)
        self.assertIn(VOICE_CHANNEL, url)
        self.assertEqual(payload['to'], self.DRIVER_PHONE)
        self.assertEqual(payload['from'], self.DRIVER_VNUM)

        url, payload = self.call(self.DRIVER_PHONE)
        self.assertIn(VOICE_CHANNEL, url)
        self.assertEqual(payload['to'], self.CUSTOMER)
        self.assertEqual(payload['from'], self.DRIVER_VNUM)

    def test_shared_channel_bridges_from_the_shared_number(self):
        url, payload = self.call(self.CUSTOMER, channel_id=None)
        self.assertIn(settings.BIRD_VOICE_CHANNEL_ID, url)
        self.assertEqual(payload['from'], settings.BIRD_NUMBER)

    def test_driver_leg_bridges_when_contact_is_not_stored_as_e164(self):
        """Caller ID always arrives as +61...; driver_contact is free text."""
        for stored in ['0400000001', '0400 000 001', '+61 400 000 001']:
            with self.subTest(driver_contact=stored):
                self.driver.driver_contact = stored
                self.driver.save()
                _, payload = self.call(self.DRIVER_PHONE)
                self.assertEqual(payload.get('to'), self.CUSTOMER)

    def test_unknown_caller_is_not_bridged(self):
        self.assertEqual(self.call('+61499999999'), (None, {}))

    def test_sms_is_answered_on_the_channel_it_arrived_on(self):
        self.wire()
        self.assertEqual(
            self.text(self.CUSTOMER),
            {'to': self.DRIVER_PHONE, 'channel_id': SMS_CHANNEL},
        )
        self.assertEqual(
            self.text(self.DRIVER_PHONE),
            {'to': self.CUSTOMER, 'channel_id': SMS_CHANNEL},
        )


class DirectContactDriverTests(ProxyNumberTestCase):
    """Driver.direct_contact opts a driver out of the proxy entirely — every
    surface falls back to the real numbers, same as a foreign-number
    customer, and no Bird session bridges."""

    def _make_direct(self):
        self.wire()
        self.driver.direct_contact = True
        self.driver.save()

    def test_all_surfaces_show_real_numbers(self):
        self._make_direct()

        self.assertIsNone(self.email_number())
        self.assertIsNone(self.dashboard_number())
        self.assertEqual(self.calendar_number(), self.CUSTOMER)

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)
        self.assertContains(response, f'href="tel:{self.CUSTOMER}"')

    def test_new_assignment_opens_no_session(self):
        self._make_direct()
        post = Post.objects.create(
            name='Other', contact='+61422222222', driver=self.driver,
            pickup_date=datetime.date.today(),
            pickup_time=timezone.localtime().strftime('%H:%M'),
            direction='Pickup from Intl Airport', use_proxy=True,
        )
        self.assertFalse(PhoneMapping.objects.filter(post=post).exists())
        # use_proxy stays on so the trip keeps showing on the dashboard.
        post.refresh_from_db()
        self.assertTrue(post.use_proxy)

    def test_leftover_session_does_not_bridge(self):
        # Mapping was opened in setUp, before the flag was set.
        self._make_direct()
        self.assertTrue(PhoneMapping.objects.filter(post=self.post).exists())
        self.assertEqual(self.call(self.CUSTOMER), (None, {}))
        self.assertEqual(self.text(self.CUSTOMER), {})


class ProxyWindowTests(ProxyNumberTestCase):
    """Full detail (street address + phone number) only opens up the day
    before pickup and on the day itself — see the `in_window` flag in
    driver_views.py and the pickup_date filter in
    bird_webhooks._get_active_mapping(). Before that, the trip is still
    visible (so the driver can plan around it) but shows suburb-only, no
    phone line at all, and a notice instead."""

    def _push_far_future(self):
        self.post.street = '12 Smith St'
        self.post.suburb = 'Bondi'
        self.post.extra_stop_addresses = ['99 Extra Rd, Somewhere']
        self.post.pickup_date = datetime.date.today() + datetime.timedelta(days=5)
        self.post.save()

    def test_far_future_dashboard_shows_suburb_only_and_no_phone_line(self):
        self._push_far_future()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, 'Bondi')
        self.assertNotContains(response, '12 Smith St')
        self.assertNotContains(response, '99 Extra Rd')
        self.assertContains(response, 'There is an additional stop on the way')
        self.assertContains(response, 'full booking details will only be visible')
        # No phone line at all pre-window — not even a placeholder number,
        # since the real BIRD_NUMBER is live and dialling it could bridge
        # into an unrelated in-window booking.
        self.assertNotContains(response, 'href="tel:')
        self.assertNotContains(response, settings.BIRD_NUMBER)

        trip = response.context['trips'][0]
        self.assertFalse(trip['in_window'])
        self.assertIsNone(trip['proxy_number'])

    def test_far_future_always_show_address_driver_sees_address_not_phone(self):
        self._push_far_future()
        self.driver.always_show_address = True
        self.driver.save()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, '12 Smith St')
        self.assertContains(response, '99 Extra Rd')
        # Phone still waits for the window.
        self.assertContains(response, "customer's phone number will only be visible")
        self.assertNotContains(response, 'full booking details will only be visible')
        self.assertNotContains(response, 'href="tel:')

        trip = response.context['trips'][0]
        self.assertFalse(trip['in_window'])
        self.assertTrue(trip['show_address'])
        self.assertIsNone(trip['proxy_number'])

    def test_far_future_dashboard_shows_admin_curated_extra_stop_area(self):
        self._push_far_future()
        self.post.extra_stop_area = 'Parramatta'
        self.post.save()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, 'There is an additional stop, Parramatta on the way')
        self.assertNotContains(response, '99 Extra Rd')

    def test_far_future_dashboard_hides_paid_cash_badges_shows_only_price(self):
        self._push_far_future()
        self.post.driver_price = '150'
        self.post.paid = '2026-07-01'
        self.post.cash = True
        self.post.driver_refund_deduction = Decimal('10.00')
        self.post.commission_amount_override = Decimal('5.00')
        self.post.save()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, '$150')
        self.assertNotContains(response, '<span class="badge-paid">Paid</span>')
        self.assertNotContains(response, '<span class="badge-cash">Cash</span>')
        self.assertNotContains(response, '<span class="badge-refund">')
        self.assertNotContains(response, '<span class="badge-commission">')

    def test_tomorrow_dashboard_shows_paid_cash_badges(self):
        self.post.pickup_date = datetime.date.today() + datetime.timedelta(days=1)
        self.post.driver_price = '150'
        self.post.cash = True
        self.post.save()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, '<span class="badge-cash">Cash</span>')

    def test_tomorrow_dashboard_shows_full_address_and_live_number(self):
        self.post.street = '12 Smith St'
        self.post.suburb = 'Bondi'
        self.post.pickup_date = datetime.date.today() + datetime.timedelta(days=1)
        self.post.save()

        client = Client()
        client.force_login(self.driver.user)
        response = client.get(reverse('blog:driver_dashboard'), secure=True)

        self.assertContains(response, '12 Smith St')
        self.assertNotContains(response, 'full booking details will only be visible')

        trip = response.context['trips'][0]
        self.assertTrue(trip['in_window'])

    def test_far_future_call_is_not_bridged(self):
        self.wire()
        self._push_far_future()
        self.assertEqual(self.call(self.CUSTOMER), (None, {}))

    def test_far_future_text_is_not_answered(self):
        self.wire()
        self._push_far_future()
        self.assertEqual(self.text(self.CUSTOMER), {})

    def test_reschedule_into_window_opens_it_without_resaving_use_proxy(self):
        """PhoneMapping.pickup_date is a snapshot taken at mapping-creation
        time; only driver/use_proxy changes retrigger create_bird_mapping
        (see signals.py), so a plain reschedule never refreshes it. Routing
        must key off the booking's live pickup_date, not the stale snapshot,
        or a rescheduled-into-window trip would stay silently unbridgeable."""
        self.wire()
        self._push_far_future()
        self.assertEqual(self.call(self.CUSTOMER), (None, {}))

        self.post.pickup_date = datetime.date.today()
        self.post.save()

        _, payload = self.call(self.CUSTOMER)
        self.assertEqual(payload['to'], self.DRIVER_PHONE)


@override_settings(BIRD_NUMBER='+61485922632', BIRD_OWN_NUMBERS=['+61485908774'])
class SyncBirdChannelsTests(TestCase):
    """This command is the only way a number becomes usable, so any number it
    quietly passes over is a number that can never be advertised."""

    # Bird hands out uuids, and the webhook routes only accept uuids.
    SMS_774 = '11111111-1111-4111-8111-111111111111'
    VOICE_774 = '22222222-2222-4222-8222-222222222222'
    SMS_632 = '33333333-3333-4333-8333-333333333333'
    VOICE_632 = '44444444-4444-4444-8444-444444444444'

    CHANNELS = [
        {'id': SMS_774, 'identifier': '+61485908774', 'platformId': 'sms-messagebird'},
        {'id': VOICE_774, 'identifier': '+61485908774', 'platformId': 'voice-messagebird'},
        {'id': SMS_632, 'identifier': '+61485922632', 'platformId': 'sms-messagebird'},
        {'id': VOICE_632, 'identifier': '+61485922632', 'platformId': 'voice-messagebird'},
    ]

    def _run(self, *args):
        def fake_get(url, **kwargs):
            resp = MagicMock()
            resp.json.return_value = {
                'results': self.CHANNELS if url.endswith('/channels') else []
            }
            resp.raise_for_status.return_value = None
            return resp

        module = 'blog.management.commands.sync_bird_channels.requests'
        with patch(f'{module}.get', side_effect=fake_get), patch(f'{module}.post') as post:
            call_command('sync_bird_channels', *args, stdout=StringIO())
        return post

    def test_shared_company_number_is_wired_like_any_other(self):
        """It was special-cased once, on the theory that settings already knew
        about it. The admin then labelled our busiest number '(not wired)' and
        the resolver warned about it on every single lookup."""
        self._run('--apply')
        shared = VirtualNumber.objects.get(number=settings.BIRD_NUMBER)
        self.assertTrue(shared.is_wired)

    def test_pooled_number_gets_its_channels(self):
        self._run('--apply')
        pooled = VirtualNumber.objects.get(number='+61485908774')
        self.assertEqual(pooled.sms_channel_id, self.SMS_774)
        self.assertEqual(pooled.voice_channel_id, self.VOICE_774)

    def test_subscription_is_registered_per_channel(self):
        """The channel in the URL is the only thing telling the webhook which
        number was dialled, so every channel needs its own subscription."""
        post = self._run('--apply')
        urls = [call.kwargs['json']['url'] for call in post.call_args_list]
        self.assertEqual(len(urls), 4)
        for channel_id in [self.SMS_774, self.VOICE_774, self.SMS_632, self.VOICE_632]:
            self.assertTrue(
                any(url.endswith(f'/{channel_id}/') for url in urls),
                f'{channel_id} got no subscription: {urls}',
            )

    def test_dry_run_writes_nothing(self):
        post = self._run()
        self.assertEqual(VirtualNumber.objects.count(), 0)
        self.assertFalse(post.called)

    @override_settings(BIRD_OWN_NUMBERS=[])
    def test_numbers_we_do_not_own_are_left_alone(self):
        """The workspace is shared with BlackGlide. A number missing from
        BIRD_OWN_NUMBERS is theirs: wiring it here would steal their calls."""
        post = self._run('--apply')
        self.assertFalse(VirtualNumber.objects.filter(number='+61485908774').exists())
        urls = [call.kwargs['json']['url'] for call in post.call_args_list]
        self.assertEqual(len(urls), 2)
        for channel_id in [self.SMS_774, self.VOICE_774]:
            self.assertFalse(any(channel_id in url for url in urls), urls)

    @override_settings(BIRD_NUMBER='', BIRD_OWN_NUMBERS=[])
    def test_refuses_to_run_without_knowing_our_numbers(self):
        with self.assertRaises(CommandError):
            self._run('--apply')


@override_settings(
    BIRD_WEBHOOK_SIGNING_KEY='test-signing-key',
    BIRD_WEBHOOK_BASE_URL='https://example.test',
    BIRD_WEBHOOK_REQUIRE_SIGNATURE=True,
)
class WebhookSignatureTests(TestCase):
    """The endpoints bridge calls to arbitrary numbers, so an unsigned POST
    from anyone must not be enough to drive them."""

    PATH = '/webhook/bird/voice/aaaaaaaa-0000-4000-8000-000000000001/'

    def _body(self):
        return json.dumps({'payload': {
            'id': 'call-1', 'from': '+61411111111', 'status': 'starting',
        }})

    def _sign(self, body, timestamp):
        signed = b'\n'.join([
            str(timestamp).encode(),
            f'https://example.test{self.PATH}'.encode(),
            hashlib.sha256(body.encode()).digest(),
        ])
        digest = hmac.new(b'test-signing-key', signed, hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _post(self, headers):
        # Accepted requests run the full view; never let one reach Bird.
        with patch('blog.bird_webhooks.requests.post') as bird:
            response = Client().post(
                self.PATH, data=self._body(),
                content_type='application/json', headers=headers,
                secure=True,
            )
        self.bird_called = bird.called
        return response

    def test_valid_signature_is_accepted(self):
        body, ts = self._body(), int(time.time())
        response = self._post({
            'messagebird-signature': self._sign(body, ts),
            'messagebird-request-timestamp': str(ts),
        })
        self.assertNotEqual(response.status_code, 403)

    def test_unsigned_request_is_rejected(self):
        self.assertEqual(self._post({}).status_code, 403)

    def test_wrong_signature_is_rejected(self):
        response = self._post({
            'messagebird-signature': base64.b64encode(b'nope').decode(),
            'messagebird-request-timestamp': str(int(time.time())),
        })
        self.assertEqual(response.status_code, 403)

    def test_replayed_old_request_is_rejected(self):
        stale = int(time.time()) - 3600
        response = self._post({
            'messagebird-signature': self._sign(self._body(), stale),
            'messagebird-request-timestamp': str(stale),
        })
        self.assertEqual(response.status_code, 403)

    @override_settings(BIRD_WEBHOOK_SIGNING_KEY='')
    def test_verification_is_skipped_when_no_key_configured(self):
        self.assertNotEqual(self._post({}).status_code, 403)

    @override_settings(BIRD_WEBHOOK_REQUIRE_SIGNATURE=False)
    def test_rollout_mode_serves_requests_it_cannot_verify(self):
        """Signatures cover the URL, so a base-URL mismatch would take every
        call down at once. Until enforcement is switched on, log and serve."""
        self.assertNotEqual(self._post({}).status_code, 403)

        response = self._post({
            'messagebird-signature': base64.b64encode(b'nope').decode(),
            'messagebird-request-timestamp': str(int(time.time())),
        })
        self.assertNotEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# View: driver_login
# ---------------------------------------------------------------------------

class DriverLoginViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.url = reverse('blog:driver_login')
        self.user = make_user(username='drv1', password='TestPass1!')
        self.driver = make_driver(user=self.user)

    def test_get_login_page(self):
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'basecamp/driver/login.html')

    def test_redirect_if_already_authenticated(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url, secure=True)
        self.assertRedirects(response, reverse('blog:driver_dashboard'), fetch_redirect_response=False)

    def test_login_with_invalid_credentials(self):
        response = self.client.post(self.url, {
            'username': 'drv1',
            'password': 'wrong',
        }, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Incorrect username or password')

    def test_login_success_redirects_to_dashboard(self):
        response = self.client.post(self.url, {
            'username': 'drv1',
            'password': 'TestPass1!',
        }, secure=True)
        self.assertRedirects(response, reverse('blog:driver_dashboard'), fetch_redirect_response=False)

    def test_login_must_change_password_redirects(self):
        self.driver.must_change_password = True
        self.driver.save()
        response = self.client.post(self.url, {
            'username': 'drv1',
            'password': 'TestPass1!',
        }, secure=True)
        self.assertRedirects(response, reverse('blog:driver_change_password'), fetch_redirect_response=False)

    def test_login_user_without_driver_shows_error(self):
        no_driver_user = make_user(username='nodrvr', password='Pass9999!')
        response = self.client.post(self.url, {
            'username': 'nodrvr',
            'password': 'Pass9999!',
        }, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No driver account')


# ---------------------------------------------------------------------------
# View: driver_logout
# ---------------------------------------------------------------------------

class DriverLogoutViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.user = make_user()
        self.driver = make_driver(user=self.user)
        self.client.force_login(self.user)

    def test_logout_redirects_to_login(self):
        url = reverse('blog:driver_logout')
        response = self.client.post(url, secure=True)
        self.assertRedirects(response, reverse('blog:driver_login'), fetch_redirect_response=False)

    def test_logout_get_not_allowed(self):
        url = reverse('blog:driver_logout')
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 405)


# ---------------------------------------------------------------------------
# View: driver_dashboard
# ---------------------------------------------------------------------------

class DriverDashboardViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.url = reverse('blog:driver_dashboard')

    def test_redirects_unauthenticated(self):
        response = self.client.get(self.url, secure=True)
        self.assertRedirects(response, '/driver/login/?next=/driver/', fetch_redirect_response=False)

    def test_redirects_user_without_driver(self):
        user = make_user(username='nodrv', password='pass1234!')
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertRedirects(response, reverse('blog:driver_login'), fetch_redirect_response=False)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_dashboard_loads_for_driver(self, mock_close, mock_create):
        user = make_user(username='drv2', password='TestPass1!')
        driver = make_driver(user=user)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'basecamp/driver/dashboard.html')

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_dashboard_context_contains_driver(self, mock_close, mock_create):
        user = make_user(username='drv3', password='TestPass1!')
        driver = make_driver(user=user)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.context['driver'], driver)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_dashboard_totals_are_zero_with_no_posts(self, mock_close, mock_create):
        user = make_user(username='drv4', password='TestPass1!')
        make_driver(user=user)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.context['current_total_paid'], Decimal('0'))

    def _past_post(self, driver, days_ago, price='190'):
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
             patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            return Post.objects.create(
                name='Pax', email='p@x.com', no_of_passenger='1',
                price=price, driver=driver, use_proxy=False,
                pickup_date=datetime.date.today() - datetime.timedelta(days=days_ago),
                pickup_time='15:00',
            )

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_luggage_duty_shown_to_new_driver(self, mock_close, mock_create):
        from blog.driver_views import LUGGAGE_DUTY_TRIP_THRESHOLD
        user = make_user(username='drvnew', password='TestPass1!')
        driver = make_driver(user=user)
        for i in range(LUGGAGE_DUTY_TRIP_THRESHOLD - 1):
            self._past_post(driver, days_ago=i + 1)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertTrue(response.context['show_luggage_duty'])
        # Panel is commented out in the template for now.
        self.assertNotContains(response, 'Every trip — no exceptions')

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_luggage_duty_hidden_for_experienced_driver(self, mock_close, mock_create):
        from blog.driver_views import LUGGAGE_DUTY_TRIP_THRESHOLD
        user = make_user(username='drvold', password='TestPass1!')
        driver = make_driver(user=user)
        for i in range(LUGGAGE_DUTY_TRIP_THRESHOLD):
            self._past_post(driver, days_ago=i + 1)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertFalse(response.context['show_luggage_duty'])
        self.assertNotContains(response, 'Every trip — no exceptions')

    def _settle_day(self, driver, post, number):
        """Same-day settlement, the shape create_daily_settlements produces."""
        with patch('blog.services.settlement_service.generate_settlement_number',
                   return_value=number):
            from blog.services.settlement_service import SettlementService
            return SettlementService.create_settlement(
                driver, post.pickup_date, post.pickup_date, user=None,
            )

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_settled_past_trip_stays_in_timeline(self, mock_close, mock_create):
        """A trip must not vanish from the history the night it gets settled.

        create_daily_settlements settles each individual driver's day at 23:55,
        so on the old 'between the last two settlements' window a driver woke up
        to an empty Past Trips list (2026-08 Don). Being settled must not remove
        the row — the history is a record of work done, not of what is owed.
        """
        user = make_user(username='tl1', password='TestPass1!')
        driver = make_driver(user=user)
        post = self._past_post(driver, days_ago=3)
        settlement = self._settle_day(driver, post, 'TEST-TL1-SET-01')
        self.assertIsNotNone(settlement)

        self.client.force_login(user)
        timeline = self.client.get(self.url, secure=True).context['timeline']

        trips = [i for i in timeline if i['type'] == 'trip']
        self.assertEqual([i['data'].pk for i in trips], [post.pk])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_daily_settlements_do_not_truncate_older_history(self, mock_close, mock_create):
        """Two same-day settlements used to cut history down to the days between
        them — everything older disappeared. All three trips must survive."""
        user = make_user(username='tl2', password='TestPass1!')
        driver = make_driver(user=user)
        old = self._past_post(driver, days_ago=40)
        mid = self._past_post(driver, days_ago=6)
        recent = self._past_post(driver, days_ago=2)
        self._settle_day(driver, mid, 'TEST-TL2-SET-01')
        self._settle_day(driver, recent, 'TEST-TL2-SET-02')

        self.client.force_login(user)
        timeline = self.client.get(self.url, secure=True).context['timeline']

        trips = {i['data'].pk for i in timeline if i['type'] == 'trip'}
        self.assertEqual(trips, {old.pk, mid.pk, recent.pk})

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_unsettled_trip_on_settlement_date_still_owed(self, mock_close, mock_create):
        """A trip added after that day's settlement ran keeps counting as owed —
        the old 'pickup_date > to_date' cut silently dropped it from the balance."""
        user = make_user(username='tl3', password='TestPass1!')
        driver = make_driver(user=user)
        settled = self._past_post(driver, days_ago=2, price='190')
        self._settle_day(driver, settled, 'TEST-TL3-SET-01')
        latecomer = self._past_post(driver, days_ago=2, price='110')
        latecomer.paid = '110'
        latecomer.save()

        self.client.force_login(user)
        context = self.client.get(self.url, secure=True).context

        # driver_price defaults to price − 10 → only the unsettled 110 job counts.
        self.assertEqual(context['to_be_paid'], Decimal('100'))

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_trip_removed_from_period_settlement_still_owed(self, mock_close, mock_create):
        """A trip taken back out of a multi-day settlement keeps counting as owed.

        The cut used to be the last settlement's to_date, so a trip dated inside
        a longer period but removed from it (2026-10 Ugo: the 10/05 job held back
        until the bank showed it) vanished from 'To be paid'."""
        from blog.services.settlement_service import SettlementService, recompute_totals
        user = make_user(username='tl4', password='TestPass1!')
        driver = make_driver(user=user)
        kept = self._past_post(driver, days_ago=5, price='190')
        held_back = self._past_post(driver, days_ago=3, price='110')
        for post in (kept, held_back):
            post.paid = post.price
            post.save()
        with patch('blog.services.settlement_service.generate_settlement_number',
                   return_value='TEST-TL4-SET-01'):
            settlement = SettlementService.create_settlement(
                driver, kept.pickup_date,
                datetime.date.today() - datetime.timedelta(days=1), user=None,
            )
        settlement.items.filter(post=held_back).delete()
        recompute_totals(settlement)

        self.client.force_login(user)
        context = self.client.get(self.url, secure=True).context

        # driver_price defaults to price − 10 → only the held-back 110 job counts.
        self.assertEqual(context['to_be_paid'], Decimal('100'))

    def test_commission_driver_to_be_paid_is_net_of_commission(self):
        """A driver on a commission rate is owed driver_price − commission, the
        same subcontractor_payout the settlement pays, and sees the deduction."""
        user = make_user(username='cm1', password='TestPass1!')
        driver = make_driver(user=user)
        driver.commission_rate = Decimal('5.00')
        driver.save()
        post = self._past_post(driver, days_ago=2, price='210')
        post.paid = '210'
        post.save()

        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        context = response.context

        # driver_price 200 → 5% commission 10 → owed 190.
        self.assertEqual(context['current_total_paid'], Decimal('200'))
        self.assertEqual(context['current_commission'], Decimal('10.00'))
        self.assertEqual(context['to_be_paid'], Decimal('190.00'))
        self.assertEqual(context['to_be_paid'], post.subcontractor_payout)
        self.assertContains(response, '5% Commission')

    def test_cash_ride_is_not_counted_as_owed(self):
        """Cash the driver collected from the customer is already the driver's.
        It stays out of every payable total and shows only as a side note."""
        user = make_user(username='cash1', password='TestPass1!')
        driver = make_driver(user=user)
        paid = self._past_post(driver, days_ago=2, price='210')
        paid.paid = '210'
        paid.save()
        cash = self._past_post(driver, days_ago=1, price='120')
        cash.cash = True
        cash.save()

        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        context = response.context

        self.assertEqual(context['current_total_paid'], Decimal('200'))
        self.assertEqual(context['to_be_paid'], Decimal('200'))
        self.assertEqual(context['current_total_cash'], Decimal(str(cash.driver_price)))
        self.assertNotIn('current_grand_total', context)
        self.assertNotContains(response, 'Grand Total')
        self.assertNotContains(response, 'Cash you collected')
        self.assertNotContains(response, '{#')

    def test_no_commission_row_for_driver_without_rate(self):
        user = make_user(username='cm2', password='TestPass1!')
        driver = make_driver(user=user)
        post = self._past_post(driver, days_ago=2, price='210')
        post.paid = '210'
        post.save()

        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)

        self.assertEqual(response.context['to_be_paid'], Decimal('200'))
        self.assertNotContains(response, '% Commission')
        self.assertNotContains(response, 'Not GST registered')

    def test_unregistered_driver_to_be_paid_is_net_of_non_gst_deduction(self):
        """A driver not registered for GST is paid driver_price − 10%, the same
        subcontractor_payout the settlement pays, and sees the deduction."""
        user = make_user(username='ng1', password='TestPass1!')
        driver = make_driver(user=user)
        self.assertFalse(driver.gst_registered)   # default
        driver.non_gst_deduction = True
        driver.save()
        post = self._past_post(driver, days_ago=2, price='210')
        post.paid = '210'
        post.save()

        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        context = response.context

        # driver_price 200 → 10% deduction 20 → owed 180.
        self.assertEqual(context['current_total_paid'], Decimal('200'))
        self.assertEqual(context['current_non_gst_deduction'], Decimal('20.00'))
        self.assertEqual(context['to_be_paid'], Decimal('180.00'))
        self.assertEqual(context['to_be_paid'], post.subcontractor_payout)
        self.assertContains(response, 'Not GST registered (−10%)')


    def _proxy_post(self, driver, pickup_date):
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
             patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            return Post.objects.create(
                name='Pax', email='p@x.com', no_of_passenger='1',
                price='190', driver=driver, use_proxy=True,
                pickup_date=pickup_date, pickup_time='09:10',
            )

    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_complete_trip_rejected_before_pickup(self, mock_close):
        """Completing tomorrow's trip right after accepting it used to drop it
        off the dashboard — not upcoming (use_proxy=False), not history (future)."""
        user = make_user(username='cmp1', password='TestPass1!')
        driver = make_driver(user=user)
        post = self._proxy_post(driver, datetime.date.today() + datetime.timedelta(days=1))
        self.client.force_login(user)

        response = self.client.post(reverse('blog:driver_complete_trip', args=[post.id]), secure=True)

        self.assertEqual(response.status_code, 400)
        mock_close.assert_not_called()
        response = self.client.get(self.url, secure=True)
        self.assertContains(response, 'Complete after pickup')
        self.assertFalse(response.context['trips'][0]['can_complete'])

    def test_complete_trip_allowed_after_pickup(self):
        user = make_user(username='cmp2', password='TestPass1!')
        driver = make_driver(user=user)
        post = self._proxy_post(driver, datetime.date.today() - datetime.timedelta(days=1))
        self.client.force_login(user)

        with patch('blog.bird_proxy.close_bird_mapping', return_value=True) as mock_close:
            response = self.client.post(reverse('blog:driver_complete_trip', args=[post.id]), secure=True)

        self.assertEqual(response.status_code, 200)
        mock_close.assert_called_once()


# ---------------------------------------------------------------------------
# View: driver_accept_job
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class DriverAcceptJobViewTests(TestCase):

    def setUp(self):
        self.user = make_user(username='acc1', password='TestPass1!')
        self.driver = make_driver(user=self.user)
        self.post = Post.objects.create(
            name='Pax', email='p@x.com', contact='0412345678', price='110',
            pickup_date=datetime.date.today() + timedelta(days=2), pickup_time='10:00',
        )
        self.post.candidate_drivers.add(self.driver)
        self.client.force_login(self.user)
        self.url = reverse('blog:driver_accept_job', args=[self.post.pk])

    def test_accept_queues_telegram_instead_of_sending_inline(self, *_):
        """Sending inline made the driver wait on api.telegram.org before the
        dashboard could reload."""
        with patch('blog.tasks.send_telegram_task.delay') as queued, \
                patch('utils.telegram.send_telegram_sync') as inline:
            response = self.client.post(self.url, secure=True)

        self.assertEqual(response.json(), {'ok': True})
        self.post.refresh_from_db()
        self.assertEqual(self.post.driver, self.driver)
        inline.assert_not_called()
        queued.assert_called_once()
        self.assertIn(f'confirmed booking #{self.post.pk}', queued.call_args.args[0])

    def test_accept_queues_thanks_to_driver(self, *_):
        with patch('blog.tasks.send_telegram_task.delay'), \
                patch('blog.tasks.notify_driver_accept_thanks_task.delay') as thanks:
            response = self.client.post(self.url, secure=True)
        self.assertEqual(response.json(), {'ok': True})
        thanks.assert_called_once_with(self.driver.pk)

    def test_thanks_task_sends_driver_name(self, *_):
        from blog.tasks import notify_driver_accept_thanks_task
        self.driver.telegram_chat_id = '12345'
        self.driver.save()
        with patch('utils.telegram_driver.is_configured', return_value=True), \
                patch('utils.telegram_driver.send_message') as send:
            notify_driver_accept_thanks_task(self.driver.pk)
        send.assert_called_once_with('12345', f'Thank you! {self.driver.driver_name}')

    def test_thanks_task_skips_unlinked_driver(self, *_):
        from blog.tasks import notify_driver_accept_thanks_task
        with patch('utils.telegram_driver.is_configured', return_value=True), \
                patch('utils.telegram_driver.send_message') as send:
            notify_driver_accept_thanks_task(self.driver.pk)
        send.assert_not_called()

    def test_taken_job_sends_nothing(self, *_):
        self.post.driver = make_driver(user=make_user(username='acc2'))
        self.post.save()
        with patch('blog.tasks.send_telegram_task.delay') as queued, \
                patch('blog.tasks.notify_driver_accept_thanks_task.delay') as thanks:
            response = self.client.post(self.url, secure=True)
        self.assertEqual(response.status_code, 409)
        queued.assert_not_called()
        thanks.assert_not_called()

    def test_task_sends_the_text(self, *_):
        from blog.tasks import send_telegram_task

        with patch('utils.telegram.send_telegram_sync') as inline:
            send_telegram_task('hello')
        inline.assert_called_once_with('hello')

    def test_task_ignores_location_ip_from_old_queued_jobs(self, *_):
        from blog.tasks import send_telegram_task

        with patch('utils.telegram.get_ip_info') as lookup, \
                patch('utils.telegram.send_telegram_sync') as inline:
            send_telegram_task('New inquiry:\n', location_ip='1.2.3.4')
        lookup.assert_not_called()
        inline.assert_called_once_with('New inquiry:\n')


# ---------------------------------------------------------------------------
# View: driver_change_password
# ---------------------------------------------------------------------------

class DriverChangePasswordViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.url = reverse('blog:driver_change_password')

    def test_get_requires_login(self):
        response = self.client.get(self.url, secure=True)
        self.assertRedirects(response, '/driver/login/?next=/driver/change-password/', fetch_redirect_response=False)

    def test_get_renders_form(self):
        user = make_user(username='cp1', password='OldPass1!')
        make_driver(user=user, must_change_password=True)
        self.client.force_login(user)
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)

    def test_password_mismatch_shows_error(self):
        user = make_user(username='cp2', password='OldPass1!')
        make_driver(user=user, must_change_password=True)
        self.client.force_login(user)
        response = self.client.post(self.url, {
            'new_password': 'NewPass99!',
            'confirm_password': 'Different!',
        }, secure=True)
        self.assertContains(response, 'do not match')

    def test_password_change_success_redirects_to_dashboard(self):
        user = make_user(username='cp3', password='OldPass1!')
        driver = make_driver(user=user, must_change_password=True)
        self.client.force_login(user)
        response = self.client.post(self.url, {
            'new_password': 'NewValidP@ss1!',
            'confirm_password': 'NewValidP@ss1!',
        }, secure=True)
        self.assertRedirects(response, reverse('blog:driver_dashboard'), fetch_redirect_response=False)
        driver.refresh_from_db()
        self.assertFalse(driver.must_change_password)


# ---------------------------------------------------------------------------
# View: driver_impersonate (staff-only)
# ---------------------------------------------------------------------------

class DriverImpersonateViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.staff = User.objects.create_superuser('staff', 'staff@x.com', 'StaffPass1!')
        self.user = make_user(username='imp1', password='ImpPass1!')
        self.driver = make_driver(user=self.user)

    def test_non_staff_cannot_impersonate(self):
        regular = make_user(username='reg', password='RegPass1!')
        self.client.force_login(regular)
        url = reverse('blog:driver_impersonate', args=[self.driver.pk])
        response = self.client.get(url, secure=True)
        self.assertNotEqual(response.status_code, 200)

    def test_staff_impersonates_driver(self):
        self.client.force_login(self.staff)
        url = reverse('blog:driver_impersonate', args=[self.driver.pk])
        response = self.client.get(url, secure=True)
        self.assertRedirects(response, reverse('blog:driver_dashboard'), fetch_redirect_response=False)
        self.assertIn('impersonator_id', self.client.session)


# ---------------------------------------------------------------------------
# Non-GST deduction (drivers not registered for GST are paid driver_price − 10%)
# ---------------------------------------------------------------------------

class NonGstDeductionTests(TestCase):

    def _driver(self):
        driver = make_driver()
        driver.non_gst_deduction = True
        driver.save()
        return driver

    def _post(self, driver, pickup_date, price='210'):
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
             patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            return Post.objects.create(
                name='Pax', email='p@x.com', no_of_passenger='1',
                price=price, driver=driver,
                pickup_date=pickup_date, pickup_time='10:00',
            )

    def test_unregistered_driver_deducted(self):
        post = self._post(self._driver(), datetime.date(2026, 7, 1))
        self.assertEqual(post.non_gst_deduction, Decimal('20.00'))
        self.assertEqual(post.subcontractor_payout, Decimal('180.00'))

    def test_registered_driver_not_deducted(self):
        driver = self._driver()
        driver.gst_registered = True
        driver.save()
        post = self._post(driver, datetime.date(2026, 7, 1))
        self.assertEqual(post.non_gst_deduction, Decimal('0'))
        self.assertEqual(post.subcontractor_payout, Decimal('200.00'))

    def test_pickup_before_gst_registration_not_deducted(self):
        # Before 2026-07-01 the customer price had no GST in it.
        post = self._post(self._driver(), datetime.date(2026, 6, 30))
        self.assertEqual(post.non_gst_deduction, Decimal('0'))

    def test_driver_not_switched_on_not_deducted(self):
        # Off by default — staff tick it by hand after checking the ABN.
        driver = make_driver()
        self.assertFalse(driver.non_gst_deduction)
        post = self._post(driver, datetime.date(2026, 7, 1))
        self.assertEqual(post.non_gst_deduction, Decimal('0'))

    def test_settlement_pays_net_amount(self):
        from blog.services.settlement_service import SettlementService
        driver = self._driver()
        pickup = datetime.date(2026, 7, 1)
        self._post(driver, pickup)
        with patch('blog.services.settlement_service.generate_settlement_number',
                   return_value='TEST-NG-SET-01'):
            settlement = SettlementService.create_settlement(driver, pickup, pickup)
        self.assertEqual(settlement.items.get().line_total, Decimal('180.00'))
        self.assertEqual(settlement.paid_total, Decimal('180.00'))


# ---------------------------------------------------------------------------
# Settlement GST (Option A — driver.gst_registered drives GST, not ABN)
# ---------------------------------------------------------------------------

class SettlementGstTests(TestCase):

    def setUp(self):
        from blog.services.settlement_service import SettlementService
        self.SettlementService = SettlementService
        self.admin = User.objects.create_superuser('gstadmin', 'g@x.com', 'pass')
        self.region = make_region()
        self.from_date = datetime.date.today()
        self.to_date = datetime.date.today() + datetime.timedelta(days=6)
        self.pickup = self.from_date + datetime.timedelta(days=1)

    def _make_post(self, driver, price, cash=False):
        # patch bird proxy so Post.save side-effects stay offline
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
             patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            return Post.objects.create(
                name='Pax', email='p@x.com', no_of_passenger='1',
                price=str(price), cash=cash, driver=driver,
                pickup_date=self.pickup, pickup_time='10:00',
            )

    def _settle(self, driver):
        # One-step flow: create_settlement records the expense immediately.
        # settlement-number generation depends on region/airport config that is
        # irrelevant to GST behaviour — stub it with a unique value.
        number = f"TEST-SET-{driver.pk}"
        with patch('blog.services.settlement_service.generate_settlement_number',
                   return_value=number):
            settlement = self.SettlementService.create_settlement(
                driver, self.from_date, self.to_date, user=self.admin
            )
        settlement.refresh_from_db()
        return settlement

    def test_registered_driver_gets_gst_and_gst_transaction(self):
        from accounting.models import Transaction
        driver = make_driver(user=make_user('reg_drv'), region=self.region)
        driver.gst_registered = True
        driver.save()
        self._make_post(driver, '110', cash=False)   # bank-paid → counts toward paid_total

        settlement = self._settle(driver)

        # driver_price defaults to price − 10, so the payout is 100 and the
        # GST extracted from it is 100 / 11.
        item = settlement.items.first()
        self.assertEqual(item.line_total, Decimal('100.00'))
        self.assertEqual(item.gst_amount, Decimal('9.09'))
        self.assertEqual(settlement.gst_total, Decimal('9.09'))

        tx = Transaction.objects.get(category='subcontract',
                                     description=settlement.settlement_number)
        self.assertEqual(tx.gst_code, 'gst')
        self.assertEqual(tx.gst_amount, Decimal('9.09'))
        self.assertEqual(tx.direction, 'expense')
        self.assertEqual(tx.gross_amount, settlement.paid_total)

    def test_flat_commission_override_reduces_payout_and_expense(self):
        # Pascal / Dillon are sometimes paid driver_price − $10: entering 10 in
        # commission_amount_override on that booking must flow through to the
        # settlement line, its GST and the subcontract expense.
        from accounting.models import Transaction
        driver = make_driver(user=make_user('flat_drv'), region=self.region)
        driver.gst_registered = True
        driver.save()
        post = self._make_post(driver, '110', cash=False)   # driver_price 100
        post.commission_amount_override = Decimal('10')
        post.save()

        settlement = self._settle(driver)

        item = settlement.items.first()
        self.assertEqual(item.line_total, Decimal('90.00'))
        self.assertEqual(item.gst_amount, Decimal('8.18'))   # 90 / 11
        tx = Transaction.objects.get(category='subcontract',
                                     description=settlement.settlement_number)
        self.assertEqual(tx.gross_amount, Decimal('90.00'))
        self.assertEqual(tx.gst_amount, Decimal('8.18'))

    def test_unregistered_driver_zero_gst_and_no_gst_transaction(self):
        from accounting.models import Transaction
        driver = make_driver(user=make_user('unreg_drv'), region=self.region)
        self.assertFalse(driver.gst_registered)   # default
        self._make_post(driver, '110', cash=False)

        settlement = self._settle(driver)

        item = settlement.items.first()
        self.assertEqual(item.gst_amount, Decimal('0'))
        self.assertEqual(settlement.gst_total, Decimal('0'))

        tx = Transaction.objects.get(category='subcontract',
                                     description=settlement.settlement_number)
        self.assertEqual(tx.gst_code, 'no_gst')
        self.assertEqual(tx.gst_amount, Decimal('0'))

    def test_driver_collected_cash_excluded_from_settlement(self):
        # Customer paid the driver directly in cash — money never touched the
        # company, so it must not create a settlement item/payout at all.
        driver = make_driver(user=make_user('dcc_drv'), region=self.region)
        post = self._make_post(driver, '130', cash=True)
        post.driver_collected_cash = True
        post.save()

        number = f"TEST-SET-DCC-{driver.pk}"
        with patch('blog.services.settlement_service.generate_settlement_number',
                   return_value=number):
            settlement = self.SettlementService.create_settlement(
                driver, self.from_date, self.to_date, user=self.admin
            )

        self.assertIsNone(settlement)
        self.assertEqual(DriverSettlementItem.objects.filter(post=post).count(), 0)

    def test_resync_creates_single_transaction(self):
        from accounting.models import Transaction
        from blog.services.settlement_service import sync_settlement_expense
        driver = make_driver(user=make_user('dup_drv'), region=self.region)
        driver.gst_registered = True
        driver.save()
        self._make_post(driver, '220', cash=False)

        settlement = self._settle(driver)
        # re-syncing (e.g. after an edit) must upsert, never duplicate.
        sync_settlement_expense(settlement)

        count = Transaction.objects.filter(
            category='subcontract',
            description=settlement.settlement_number,
        ).count()
        self.assertEqual(count, 1)

    def test_resync_owner_driver_books_no_expense(self):
        # A settlement for an owner driver (wage-paid) made/edited via admin
        # must not book a subcontract expense, and keeps old rows excluded.
        from accounting.models import Transaction
        from blog.models import DriverSettlement
        from blog.services.settlement_service import sync_settlement_expense
        driver = make_driver(user=make_user('owner_drv'), region=self.region)
        driver.driver_name = 'Sung'
        driver.save()
        post = self._make_post(driver, '150')
        settlement = DriverSettlement.objects.create(
            driver=driver, from_date=self.from_date, to_date=self.to_date,
            settlement_number='TEST-SET-OWNER',
        )
        DriverSettlementItem.objects.create(
            settlement=settlement, post=post, amount=Decimal('150'),
            line_total=Decimal('150'),
        )
        sync_settlement_expense(settlement)
        self.assertFalse(Transaction.objects.filter(
            category='subcontract', description='TEST-SET-OWNER',
            excluded=False,
        ).exists())


# ---------------------------------------------------------------------------
# Agreement: invoice email
# ---------------------------------------------------------------------------

class AgreementConsentTests(TestCase):
    """The agreement collects the address invoices/receipts are emailed to.
    Nobody who has already signed is re-prompted on their own."""

    def setUp(self):
        from blog.driver_views import _confirmed_agreement
        self._confirmed_agreement = _confirmed_agreement
        self.region = make_region()
        self.driver = make_driver(user=make_user('agr_drv'), region=self.region)
        self.client.force_login(self.driver.user)

    def _sign(self, **extra):
        data = {
            'abn': '11 111 111 111',
            'invoice_email': 'invoices@drv.example.com',
            'item_status_confirmed': 'on',
            'item_liability_confirmed': 'on',
            'item_luggage_confirmed': 'on',
        }
        data.update(extra)
        return self.client.post(
            reverse('blog:driver_agreement'),
            data,
            secure=True,
        )

    def test_signing_records_invoice_email(self):
        self._sign()
        self.assertIsNotNone(self._confirmed_agreement(self.driver))
        self.driver.refresh_from_db()
        self.assertEqual(self.driver.driver_email, 'invoices@drv.example.com')
        self.assertEqual(self.driver.abn, '11 111 111 111')

    def test_invoice_email_required(self):
        response = self._sign(invoice_email='')
        self.assertContains(response, 'email address your invoices should go to')
        self.assertIsNone(self._confirmed_agreement(self.driver))

    def test_invoice_email_must_be_valid(self):
        response = self._sign(invoice_email='not-an-email')
        self.assertContains(response, 'valid email address')
        self.assertIsNone(self._confirmed_agreement(self.driver))

    def test_signed_driver_is_not_re_prompted_when_gst_turned_on(self):
        # Staff ticking GST later must not reopen the agreement — re-collecting
        # consent is done manually (delete the row, send the link).
        self._sign()
        self.driver.gst_registered = True
        self.driver.save(update_fields=['gst_registered'])
        self.assertIsNotNone(self._confirmed_agreement(self.driver))
        response = self.client.get(
            reverse('blog:driver_agreement'),
            secure=True,
        )
        self.assertTemplateUsed(response, 'basecamp/driver/agreement_done.html')


# ---------------------------------------------------------------------------
# Command: arrival_reminder (도착 1시간 전 리마인더)
# ---------------------------------------------------------------------------

class ArrivalReminderTests(TestCase):
    """도착 손님은 아침 메일을 비행 중이라 못 본다. 이 메일이 그 자리를 대신하므로,
    한 번은 반드시 나가야 하고 두 번은 절대 나가면 안 된다."""

    TZ = pytz.timezone('Australia/Sydney')

    def setUp(self):
        self.region = make_region()
        self.now = self.TZ.localize(datetime.datetime(2026, 8, 2, 9, 0))

    def make_arrival(self, flight_time='10:00', **kwargs):
        fields = dict(
            name='Arriving Guest',
            email='guest@example.com',
            no_of_passenger='2',
            price='100',
            paid='100',  # 미결제 건은 notify_user_post 시그널이 pending=True 로 만들어 대상에서 빠진다
            region=self.region,
            pickup_date=self.now.date(),
            direction='Pickup from Intl Airport',
            flight_number='KE121',
            flight_time=flight_time,
            pickup_time='10:45',
        )
        fields.update(kwargs)
        return Post.objects.create(**fields)

    def run_command(self, *args, now=None):
        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=now or self.now), \
             patch(f'{module}.booking_helper.update_meeting_point_for_arrivals'), \
             patch(f'{module}.assign_default_driver_if_missing', return_value=None), \
             patch(f'{module}.send_telegram_sync'):
            call_command('arrival_reminder', *args, stdout=StringIO())

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_hide_arrival_pickup_time_drops_pickup_time_from_mail(self, *_):
        """체크박스는 시간 문구만 뺀다 — 메일 자체는 그대로 나가야 한다."""
        self.make_arrival(hide_arrival_pickup_time=True)
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)
        html = mail.outbox[0].alternatives[0][0]
        self.assertNotIn('requested pickup time', html)
        self.assertNotIn('Pickup at', html)
        self.assertIn('KE121', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_pickup_time_stays_in_mail_by_default(self, *_):
        self.make_arrival()
        self.run_command()
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn('requested pickup time', html)
        self.assertIn('Pickup at', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_hide_arrival_pickup_time_covers_driver_details_template(self, *_):
        from django.template.loader import render_to_string
        from utils.booking_helper import build_reminder_context

        post = self.make_arrival(hide_arrival_pickup_time=True)
        ctx = build_reminder_context(post, '10:45 AM', None)
        html = render_to_string('emails/driver_details.html', {**ctx, 'post': post})
        self.assertNotIn('requested pickup time', html)
        self.assertIn('Once you have collected your luggage', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_hide_arrival_pickup_time_ignored_for_departure(self, *_):
        """공용 템플릿이라 출발 건이 체크돼 있어도 픽업시간은 빠지면 안 된다."""
        from utils.booking_helper import build_reminder_context

        post = self.make_arrival(direction='Drop off to Intl Airport', hide_arrival_pickup_time=True)
        self.assertFalse(build_reminder_context(post, '10:45 AM', None)['hide_arrival_pickup_time'])

    def _render_departure_today(self, **kwargs):
        from django.template.loader import render_to_string
        from utils.booking_helper import build_reminder_context

        driver = make_driver(region=self.region)
        post = self.make_arrival(direction='Drop off to Intl Airport', driver=driver, **kwargs)
        ctx = build_reminder_context(post, '10:45 AM', driver)
        return render_to_string('basecamp/email/html_email/html_email-today.html', ctx)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_show_driver_details_adds_name_and_phone_to_departure_today_mail(self, *_):
        html = self._render_departure_today(show_driver_details=True)
        self.assertIn('Test Driver', html)
        self.assertIn('0400000000', html)
        self.assertNotIn('Vehicle', html)  # 차량 정보가 비어 있으면 줄 자체가 없다

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_show_driver_details_adds_vehicle_to_departure_today_mail(self, *_):
        from django.template.loader import render_to_string
        from utils.booking_helper import build_reminder_context

        driver = make_driver(region=self.region)
        driver.driver_car = 'Toyota HiAce'
        driver.driver_plate = 'AB12CD'
        driver.save()
        post = self.make_arrival(direction='Drop off to Intl Airport', driver=driver, show_driver_details=True)
        html = render_to_string('basecamp/email/html_email/html_email-today.html',
                                build_reminder_context(post, '10:45 AM', driver))
        self.assertIn('Vehicle: Toyota HiAce', html)
        self.assertIn('Vehicle plate: AB12CD', html)
        self.assertIn('may change without notice', html)

        post.show_driver_details = False
        html = render_to_string('basecamp/email/html_email/html_email-today.html',
                                build_reminder_context(post, '10:45 AM', driver))
        self.assertNotIn('Toyota HiAce', html)
        self.assertNotIn('AB12CD', html)
        self.assertNotIn('may change without notice', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_departure_today_mail_has_no_driver_details_by_default(self, *_):
        html = self._render_departure_today()
        self.assertNotIn('Test Driver', html)
        self.assertNotIn('0400000000', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_sends_one_hour_before_scheduled_arrival(self, *_):
        post = self.make_arrival(flight_time='10:00')  # now=09:00 → 정확히 창 시작
        self.run_command()
        post.refresh_from_db()
        self.assertIsNotNone(post.arrival_reminder_sent_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('guest@example.com', mail.outbox[0].to)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_successful_send_is_reported_to_telegram(self, *_):
        """알림이 실패 때만 오면 '조용함'이 성공인지 크론 중단인지 알 수 없다."""
        post = self.make_arrival(flight_time='10:00')
        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=self.now), \
             patch(f'{module}.booking_helper.update_meeting_point_for_arrivals'), \
             patch(f'{module}.assign_default_driver_if_missing', return_value=None), \
             patch(f'{module}.send_telegram_sync') as tg:
            call_command('arrival_reminder', stdout=StringIO())
        self.assertEqual(tg.call_count, 1)
        msg = tg.call_args.args[0]
        self.assertIn('✅ 도착 리마인더 발송', msg)
        self.assertIn(f'#{post.id}', msg)
        self.assertIn('guest@example.com', msg)
        self.assertIn('📍 만남장소 미지정', msg)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_not_sent_before_the_window_opens(self, *_):
        post = self.make_arrival(flight_time='14:00')  # now=09:00 → 아직 5시간 전
        self.run_command()
        post.refresh_from_db()
        self.assertIsNone(post.arrival_reminder_sent_at)
        self.assertEqual(mail.outbox, [])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_second_run_does_not_resend(self, *_):
        """크론이 10분마다 도니 중복 방지가 깨지면 손님은 하루에 6통을 받는다."""
        self.make_arrival(flight_time='10:00')
        self.run_command()
        self.run_command(now=self.TZ.localize(datetime.datetime(2026, 8, 2, 9, 10)))
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_late_run_still_sends(self, *_):
        """크론이 멈췄다 살아나면 늦게라도 보내야 한다 — 조용히 건너뛰면 안 된다."""
        self.make_arrival(flight_time='10:00')
        self.run_command(now=self.TZ.localize(datetime.datetime(2026, 8, 2, 11, 30)))
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_falls_back_to_pickup_time_when_flight_time_missing(self, *_):
        """flight_time이 비었다고 스킵하면 그 손님은 당일 메일을 아예 못 받는다."""
        self.make_arrival(flight_time='', pickup_time='09:30')
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_pickup_time_fallback_sends_two_hours_before(self, *_):
        """항공편 시각이 없으면 착륙 시각을 몰라 픽업 2시간 전에 보낸다(now=09:00)."""
        self.make_arrival(flight_time='', pickup_time='11:30')
        self.run_command()
        self.assertEqual(mail.outbox, [])
        self.make_arrival(flight_time='', pickup_time='11:00')
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_skips_cancelled_pending_and_opted_out(self, *_):
        # paid 가 있으면 시그널이 cancelled/pending 을 False 로 되돌리므로 저장 후에 직접 세팅한다.
        Post.objects.filter(pk=self.make_arrival().pk).update(cancelled=True)
        Post.objects.filter(pk=self.make_arrival().pk).update(pending=True)
        self.make_arrival(no_email_reminder=True)
        self.run_command()
        self.assertEqual(mail.outbox, [])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_pending_alerts_once_instead_of_sending(self, *_):
        """미결제 건은 메일 대신 텔레그램 — 30분마다 도는 크론이라 창이 열린 첫 실행만."""
        post = self.make_arrival(flight_time='10:00')
        Post.objects.filter(pk=post.pk).update(pending=True)
        module = 'blog.management.commands.arrival_reminder'
        msgs = []
        for hh, mm in ((8, 30), (9, 0), (9, 30), (10, 0)):
            now = self.TZ.localize(datetime.datetime(2026, 8, 2, hh, mm))
            with patch(f'{module}.current_time', return_value=now), \
                 patch(f'{module}.send_telegram_sync') as tg:
                call_command('arrival_reminder', stdout=StringIO())
            msgs += [c.args[0] for c in tg.call_args_list]
        self.assertEqual(mail.outbox, [])
        self.assertEqual(len(msgs), 1)
        self.assertIn('미결제라 도착 리마인더 미발송', msgs[0])
        self.assertIn(f'#{post.id}', msgs[0])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_departures_are_left_to_booking_reminder(self, *_):
        self.make_arrival(direction='Drop off to Intl Airport')
        self.run_command()
        self.assertEqual(mail.outbox, [])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_booking_reminder_no_longer_sends_todays_arrival_mail(self, *_):
        """두 커맨드가 같은 건을 보내면 중복이다 — 당일 도착 상세는 arrival_reminder 전담.
        booking_reminder 는 새벽에 '착륙 후 메일 확인' 안내 한 통만 보낸다."""
        self.make_arrival(pickup_date=timezone.localdate())
        for args in (('--today',), ()):
            mail.outbox = []
            with patch('blog.management.commands.booking_reminder.booking_helper'
                       '.update_meeting_point_for_arrivals'), \
                 patch('blog.management.commands.booking_reminder.send_telegram_sync'):
                call_command('booking_reminder', *args, stdout=StringIO())
            self.assertEqual([m.subject for m in mail.outbox], ['Reminder-Arrival-Today'])
            body = mail.outbox[0].alternatives[0][0]
            self.assertIn('Once your flight lands, please check your email.', body)
            self.assertIn('KE121', body)

    def make_cruise(self, **kwargs):
        fields = dict(direction='Cruise transfers or Point to Point', cruise=True,
                      start_point='Overseas Passenger Terminal', flight_number='',
                      flight_time='', pickup_time='11:00')
        fields.update(kwargs)
        return self.make_arrival(**fields)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_cruise_sends_two_hours_before_pickup_with_driver_details(self, *_):
        """크루즈 건은 픽업 2시간 전에 기사 정보가 든 메일을 받는다(now=09:00)."""
        driver = make_driver(region=self.region)
        self.make_cruise(pickup_time='11:30', driver=driver)
        self.run_command()
        self.assertEqual(mail.outbox, [])
        post = self.make_cruise(pickup_time='11:00', driver=driver)
        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=self.now), \
             patch(f'{module}.booking_helper.update_meeting_point_for_arrivals'), \
             patch(f'{module}.assign_default_driver_if_missing', return_value=driver), \
             patch(f'{module}.send_telegram_sync'):
            call_command('arrival_reminder', stdout=StringIO())
        self.assertEqual(len(mail.outbox), 1)
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn("Driver's details", html)
        self.assertIn('Test Driver', html)
        post.refresh_from_db()
        self.assertIsNotNone(post.arrival_reminder_sent_at)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_cruise_ignores_flight_time(self, *_):
        """공항 도착이 아닌 크루즈 건은 flight_time 이 있어도 픽업시각 기준."""
        self.make_cruise(flight_time='10:00', pickup_time='14:00')
        self.run_command()
        self.assertEqual(mail.outbox, [])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_cruise_departure_also_sent(self, *_):
        """크루즈 터미널로 가는 건도 체크돼 있으면 같은 규칙."""
        self.make_cruise(start_point='10 Military Rd Mosman',
                         end_point='Overseas Passenger Terminal')
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_booking_reminder_skips_cruise_today(self, *_):
        """크루즈 당일 메일은 arrival_reminder 전담 — 새벽 Reminder-Today 와 중복 금지."""
        self.make_cruise(pickup_date=timezone.localdate())
        with patch('blog.management.commands.booking_reminder.booking_helper'
                   '.update_meeting_point_for_arrivals'), \
             patch('blog.management.commands.booking_reminder.send_telegram_sync'):
            call_command('booking_reminder', '--today', stdout=StringIO())
        self.assertEqual(mail.outbox, [])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_arrival_today_notice_skips_departures_pending_and_opted_out(self, *_):
        today = timezone.localdate()
        self.make_arrival(pickup_date=today, direction='Drop off to Intl Airport')
        Post.objects.filter(pk=self.make_arrival(pickup_date=today).pk).update(pending=True)
        self.make_arrival(pickup_date=today, no_email_reminder=True)
        with patch('blog.management.commands.booking_reminder.booking_helper'
                   '.update_meeting_point_for_arrivals'), \
             patch('blog.management.commands.booking_reminder.send_telegram_sync'):
            call_command('booking_reminder', '--today', stdout=StringIO())
        self.assertNotIn('Reminder-Arrival-Today', [m.subject for m in mail.outbox])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_meeting_point_mail_renders(self, *_):
        """미팅포인트가 배정된 건은 driver_details 템플릿으로 나간다 — 실제 도착 손님이
        가장 많이 받는 경로라 렌더링이 깨지면 당일 메일이 통째로 사라진다."""
        from regions.models import Airport, Country, Terminal, TerminalPickupPoint

        # 데이터 마이그레이션이 Australia/SYD 를 미리 만들어 둘 수 있다.
        country, _ = Country.objects.get_or_create(name='Australia')
        airport, _ = Airport.objects.get_or_create(
            code='SYD', defaults={'country': country, 'city': 'Sydney'},
        )
        self.region.airports.add(airport)
        terminal, _ = Terminal.objects.get_or_create(
            airport=airport, name='T1', type=Terminal.TerminalType.INTL,
        )
        point = TerminalPickupPoint.objects.create(
            terminal=terminal, name='Public Pickup', is_default_point=True,
            instruction='Meet the driver at the Public Pickup zone.',
        )
        post = self.make_arrival(terminal_pickup_point=point)

        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=self.now), \
             patch(f'{module}.booking_helper.update_meeting_point_for_arrivals'), \
             patch(f'{module}.assign_default_driver_if_missing', return_value=None), \
             patch(f'{module}.send_telegram_sync') as tg:
            call_command('arrival_reminder', stdout=StringIO())
        post.refresh_from_db()
        self.assertIsNotNone(post.arrival_reminder_sent_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Public Pickup zone', mail.outbox[0].body)
        # 텔레그램 발송 알림에도 만남 장소가 있어야 손님 문의 때 메일을 다시 안 찾아본다.
        self.assertIn('📍 T1 Public Pickup', tg.call_args.args[0])

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_airport_start_point_without_direction_is_an_arrival(self, *_):
        """p2p 폼으로 들어온 공항 출발 건은 direction 이 비어 있다 — 만남 장소 메일이
        픽업 1시간 전에 나가야 하고, 새벽 Reminder-Today 는 받으면 안 된다."""
        from regions.models import Airport, Country, Terminal, TerminalPickupPoint

        country, _ = Country.objects.get_or_create(name='Australia')
        airport, _ = Airport.objects.get_or_create(
            code='SYD', defaults={'country': country, 'city': 'Sydney'},
        )
        self.region.airports.add(airport)
        terminal, _ = Terminal.objects.get_or_create(
            airport=airport, name='T1', type=Terminal.TerminalType.INTL,
        )
        TerminalPickupPoint.objects.create(
            terminal=terminal, name='Public Pickup', is_default_point=True,
            instruction='Meet the driver at the Public Pickup zone.',
        )
        driver = Driver.objects.create(
            driver_name='Tom', driver_contact='0400000000', driver_email='tom@example.com',
        )
        post = self.make_arrival(
            direction=None, start_point='Sydney International Airport',
            end_point='200 Coward Street, Mascot', flight_number=None, flight_time=None,
            pickup_time='10:00', pickup_date=timezone.localdate(), driver=driver,
        )
        now = self.TZ.localize(datetime.datetime.combine(post.pickup_date, datetime.time(9, 0)))

        with patch('blog.management.commands.booking_reminder.send_telegram_sync'):
            call_command('booking_reminder', '--today', stdout=StringIO())
        self.assertEqual([m.subject for m in mail.outbox], ['Reminder-Arrival-Today'])
        self.assertNotIn('None', mail.outbox[0].alternatives[0][0].split('Good day')[1].split('Once your flight')[0])

        mail.outbox = []
        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=now), \
             patch(f'{module}.send_telegram_sync'):
            call_command('arrival_reminder', stdout=StringIO())
        post.refresh_from_db()
        self.assertIsNotNone(post.arrival_reminder_sent_at)
        self.assertEqual(post.terminal_pickup_point.name, 'Public Pickup')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Public Pickup zone', mail.outbox[0].body)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_region_fixed_meeting_point_applies_to_every_arrival(self, *_):
        """Melbourne 은 국내선 손님도 T2 International Groups & Charters 에서 만난다 —
        터미널별 기본값(T1 Qantas)이나 '기사가 알려줌' 문구 대신 그 장소로 배정·안내."""
        from regions.models import Airport, Country, Terminal, TerminalPickupPoint

        mel = make_region('melbourne', 'Melbourne')
        country, _ = Country.objects.get_or_create(name='Australia')
        airport, _ = Airport.objects.get_or_create(
            code='MEL', defaults={'country': country, 'city': 'Melbourne'},
        )
        mel.airports.add(airport)
        t2, _ = Terminal.objects.get_or_create(
            airport=airport, name='T2 International', type=Terminal.TerminalType.INTL,
        )
        t1, _ = Terminal.objects.get_or_create(
            airport=airport, name='T1 Domestic (Qantas)', type=Terminal.TerminalType.DOMESTIC,
        )
        TerminalPickupPoint.objects.create(
            terminal=t1, name='Public Pickup', is_default_point=True, instruction='Qantas public pickup.',
        )
        groups = TerminalPickupPoint.objects.create(
            terminal=t2, name='Groups & Charters', instruction='Look for the Groups & Charters signs.',
        )
        mel.arrival_meeting_point = groups
        mel.save()

        driver = Driver.objects.create(
            driver_name='Dillon', driver_contact='0400000000', driver_email='dillon@example.com',
        )
        post = self.make_arrival(
            region=mel, direction='Pickup from Domestic Airport', flight_number='VA216',
            flight_time='13:15', pickup_time='13:45', pickup_date=timezone.localdate(), driver=driver,
        )
        now = self.TZ.localize(datetime.datetime.combine(post.pickup_date, datetime.time(12, 30)))

        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=now), \
             patch(f'{module}.send_telegram_sync') as tg:
            call_command('arrival_reminder', stdout=StringIO())
        post.refresh_from_db()
        self.assertEqual(post.terminal_pickup_point, groups)
        self.assertEqual(len(mail.outbox), 1)
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn('T2 International — Groups &amp; Charters', html)
        self.assertIn('Groups &amp; Charters signs', html)
        self.assertNotIn('no fixed meeting point', html)
        self.assertNotIn('Qantas public pickup', html)
        self.assertIn('📍 T2 International Groups & Charters', tg.call_args.args[0])

        # 2일 전 안내(배정 전)도 같은 장소를 보여준다.
        from utils.booking_helper import build_reminder_context
        post.terminal_pickup_point = None
        ctx = build_reminder_context(post, '1:45 PM', driver)
        self.assertEqual(ctx['default_pickup_point'], groups)
        self.assertFalse(ctx['driver_directs_meeting'])
        self.assertTrue(ctx['region_fixed_point'])

    def test_two_day_reminder_never_names_a_pickup_point(self):
        """만남 장소는 바뀔 수 있다 — 2일전 메일은 지정 장소가 있든 없든 장소를 알려주지 않고,
        당일 도착 몇 시간 전 메일로만 보낸다."""
        from regions.models import Airport, Country, Terminal, TerminalPickupPoint

        country, _ = Country.objects.get_or_create(name='Australia')
        airport, _ = Airport.objects.get_or_create(
            code='SYD', defaults={'country': country, 'city': 'Sydney'},
        )
        self.region.airports.add(airport)
        t3, _ = Terminal.objects.get_or_create(
            airport=airport, name='T3 Qantas Domestic', type=Terminal.TerminalType.DOMESTIC,
        )
        TerminalPickupPoint.objects.create(
            terminal=t3, name='Public Pickup', is_default_point=True, instruction='Public pickup zone.',
        )
        accessible = TerminalPickupPoint.objects.create(
            terminal=t3, name='Accessible Pickup', instruction='Wait at the accessible pickup bay.',
        )
        post = self.make_arrival(
            direction='Pickup from Domestic Airport', start_point=None,
            pickup_date=timezone.localdate() + datetime.timedelta(days=2),
            terminal_pickup_point=accessible,
        )

        call_command('booking_reminder', stdout=StringIO())
        sent = [m for m in mail.outbox if m.subject == 'Reminder-Arrival-2days']
        self.assertEqual(len(sent), 1)
        html = sent[0].alternatives[0][0]
        self.assertIn('Arrival Guide', html)
        self.assertIn('EasyGo Tips', html)
        self.assertNotIn('meeting-point', html)
        for leaked in ('Accessible Pickup', 'accessible pickup bay', 'Public Pickup', 'Public pickup zone',
                       'Pickup Map', 'sydmap'):
            self.assertNotIn(leaked, html)
        post.refresh_from_db()
        self.assertEqual(post.terminal_pickup_point, accessible)

    def test_arrival_type_matches_the_database_filter(self):
        """파이썬 판별과 DB 필터가 어긋나면 대상에는 뽑히는데 만남 장소가 빠진다."""
        from utils.direction_utils import airport_arrival_q, arrival_type

        cases = [
            (None, 'Sydney International Airport', 'intl'),
            ('', 'SYD INT AIRPORT', 'intl'),
            (None, 'Terminal 1', 'intl'),
            ('cruise or point to point', 'Intl Airport', 'intl'),
            (None, 'Qantas domestic terminal', 'domestic'),
            (None, 'T2 Jetstar', 'domestic'),
            ('Pickup from Domestic Airport', '3 Smith St', 'domestic'),
            (None, 'Sydney Airport', 'unknown'),
            (None, 'Airport', 'unknown'),
            (None, 'Moxy Sydney Airport Hotel', None),
            (None, 'Travelodge Mascot Airport', None),
            (None, 'Novotel International Airport', None),
            (None, 'Overseas Passenger Terminal', None),
            (None, 'International Cruise Terminal', None),
            (None, 'White Bay Cruise Terminal 1', None),
            (None, '41 Terminal 1 Road Hotel', None),
            ('Drop off to Intl Airport', 'International Airport', None),
            (None, None, None),
        ]
        for direction, start_point, expected in cases:
            with self.subTest(direction=direction, start_point=start_point):
                post = self.make_arrival(direction=direction, start_point=start_point)
                self.assertEqual(arrival_type(direction, start_point), expected)
                self.assertEqual(
                    Post.objects.filter(airport_arrival_q(), pk=post.pk).exists(),
                    expected is not None,
                )

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_idle_run_touches_nothing(self, *_):
        """몇 분마다 도는 커맨드다 — 보낼 게 없는 대부분의 실행은 조회만 하고 끝나야
        한다(미팅포인트 갱신은 DB 저장 + 캘린더 동기화를 유발한다)."""
        self.make_arrival(flight_time='14:00')  # now=09:00 → 아직 대상 아님
        module = 'blog.management.commands.arrival_reminder'
        with patch(f'{module}.current_time', return_value=self.now), \
             patch(f'{module}.booking_helper.update_meeting_point_for_arrivals') as update_points, \
             patch(f'{module}.send_telegram_sync'):
            call_command('arrival_reminder', stdout=StringIO())
        update_points.assert_not_called()
        self.assertEqual(mail.outbox, [])


# ---------------------------------------------------------------------------
# 발송 실패 알림 (2026-08-16 SMTP 자격증명 만료로 4시간 40분간 전 메일이
# 조용히 죽은 뒤 추가). 크론 커맨드는 실패해도 로그에만 남아서, 알림이 없으면
# 장애를 며칠씩 모른다.
# ---------------------------------------------------------------------------
class _Boom(Exception):
    pass


class MixinTests(TestCase):
    def _cmd(self, header='테스트 실패'):
        class C(TelegramAlertMixin, BaseCommand):
            alert_header = header

            def handle(self, *a, **kw):
                for m in getattr(self, '_todo', []):
                    self.alerts.append(m)
                if getattr(self, '_raise', False):
                    raise _Boom('db gone')
        return C()

    def test_flush_on_normal_completion(self):
        c = self._cmd()
        c._todo = ['❌ a', '❌ b']
        with patch('utils.command_alerts.send_telegram_sync') as tg:
            c.run_from_argv(['manage.py', 'x'])
        msg = tg.call_args_list[0].args[0]
        print('\n[정상 종료]\n' + msg)
        self.assertIn('⚠️ 테스트 실패 2건', msg)

    def test_no_alert_when_clean(self):
        c = self._cmd()
        with patch('utils.command_alerts.send_telegram_sync') as tg:
            c.run_from_argv(['manage.py', 'x'])
        self.assertEqual(tg.call_count, 0)

    def test_flush_even_when_command_crashes(self):
        c = self._cmd()
        c._todo = ['❌ 먼저 실패한 건']
        c._raise = True
        with patch('utils.command_alerts.send_telegram_sync') as tg:
            with self.assertRaises(_Boom):
                c.run_from_argv(['manage.py', 'x'])
        msg = tg.call_args_list[0].args[0]
        print('\n[커맨드 중단]\n' + msg)
        self.assertIn('먼저 실패한 건', msg)
        self.assertIn('💥 커맨드 중단 | _Boom: db gone', msg)

    def test_lines_capped_and_cleared(self):
        c = self._cmd()
        c._todo = [f'❌ {i}' for i in range(14)]
        with patch('utils.command_alerts.send_telegram_sync') as tg:
            c.run_from_argv(['manage.py', 'x'])
        self.assertIn('…외 4건', tg.call_args_list[0].args[0])
        c.flush_alerts()                       # 두 번째 호출은 조용해야 한다
        self.assertEqual(tg.call_count, 1)

    def test_no_header_keeps_raw_lines(self):
        c = self._cmd(header=None)
        c._todo = ['⏰ 지연 발송 30분']
        with patch('utils.command_alerts.send_telegram_sync') as tg:
            c.run_from_argv(['manage.py', 'x'])
        self.assertEqual(tg.call_args_list[0].args[0], '⏰ 지연 발송 30분')


class ConvertedCommandsTests(TestCase):
    def test_all_targets_have_mixin_and_header(self):
        from importlib import import_module
        names = ['send_final_warning', 'confirm_booking', 'check_detail',
                 'check_flight_no', 'send_arrivals', 'double_check_calendar']
        for n in names:
            cmd = import_module(f'blog.management.commands.{n}').Command
            self.assertTrue(issubclass(cmd, TelegramAlertMixin), n)
            self.assertTrue(cmd.alert_header, n)
        print('\n믹스인 적용 확인:', ', '.join(names))

    def test_confirm_booking_alerts_and_continues(self):
        for n in ('alice', 'bob'):
            Post.objects.create(name=n, email=f'{n}@example.com', no_of_passenger='2',
                                pickup_date=timezone.localdate() + timedelta(days=3))
        with patch('blog.management.commands.confirm_booking.send_template_email',
                   side_effect=Exception('535 BadCredentials')) as se, \
             patch('utils.command_alerts.send_telegram_sync') as tg:
            call_command('confirm_booking')
        msg = tg.call_args_list[0].args[0]
        print('\n[confirm_booking]\n' + msg)
        self.assertEqual(se.call_count, 2)          # 첫 실패로 루프가 끊기지 않는다
        self.assertIn('confirm_booking 실패 2건', msg)


class BookingReminderMissingTests(TestCase):
    def _make(self, name, offset, **kw):
        d = dict(name=name, email=f'{name}@example.com', no_of_passenger='2',
                 pickup_date=timezone.localdate() + timedelta(days=offset),
                 pickup_time='10:00', direction='Drop off to Intl Airport')
        d.update(kw)
        p = Post.objects.create(**d)
        Post.objects.filter(pk=p.pk).update(pending=False)
        return p

    def _run(self):
        with patch('utils.booking_helper.update_meeting_point_for_arrivals'), \
             patch('blog.management.commands.booking_reminder.send_telegram_sync') as tg:
            call_command('booking_reminder')
            return [c.args[0] for c in tg.call_args_list]

    def test_detects_missing_in_every_stage(self):
        self._make('today', 0)
        self._make('tomorrow', 1)
        self._make('review', -5)
        with patch('blog.management.commands.booking_reminder.send_template_email',
                   side_effect=Exception('535 BadCredentials')):
            msgs = self._run()
        joined = '\n'.join(msgs)
        print('\n[전 단계 누락 탐지]\n' + joined)
        self.assertIn('Reminder-Today 누락 1건', joined)
        self.assertIn('Reminder-Tomorrow 누락 1건', joined)
        self.assertIn('Review-EasyGo 누락 1건', joined)

    def test_opted_out_is_not_reported(self):
        self._make('optout', 0, no_email_reminder=True)
        with patch('blog.management.commands.booking_reminder.send_template_email'):
            msgs = self._run()
        print('\n[수신거부 오탐 여부] telegram calls =', len(msgs))
        self.assertEqual(msgs, [])

    def test_silent_when_all_sent(self):
        self._make('ok', 0)
        with patch('blog.management.commands.booking_reminder.send_template_email'):
            msgs = self._run()
        self.assertEqual(msgs, [])

    def test_pending_departure_today_alerts(self):
        paid = self._make('paid_guest', 0)
        unpaid = self._make('unpaid_guest', 0)
        Post.objects.filter(pk=unpaid.pk).update(pending=True)
        msgs = self._run()
        joined = '\n'.join(msgs)
        self.assertIn('미결제라 당일 리마인더 미발송 1건', joined)
        self.assertIn(f'#{unpaid.id}', joined)
        self.assertNotIn(f'#{paid.id} ', joined)


# ---------------------------------------------------------------------------
# Command: create_daily_settlements
# ---------------------------------------------------------------------------

class CreateDailySettlementsTests(TestCase):
    """Only drivers who are actually paid off at the end of each day may be
    auto-settled. Settling a driver who is paid weekly/monthly books money that
    never moved, and the trip then drops out of what their dashboard says they
    are owed (2026-08 Don)."""

    def setUp(self):
        self.today = datetime.date.today()

    def _driver(self, username, **kwargs):
        driver = make_driver(user=make_user(username), region=make_region())
        for field, value in kwargs.items():
            setattr(driver, field, value)
        driver.save()
        return driver

    def _post(self, driver):
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
             patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            return Post.objects.create(
                name='Pax', email='p@x.com', no_of_passenger='1',
                price='190', driver=driver,
                pickup_date=self.today, pickup_time='15:00',
            )

    def _run(self):
        with patch('blog.services.settlement_service.generate_settlement_number',
                   side_effect=lambda d, to_date, seq: f'TEST-{d.pk}-{seq}'):
            call_command('create_daily_settlements', '--date', self.today.isoformat())

    def test_settles_daily_driver(self):
        driver = self._driver('daily_drv', settle_daily=True)
        self._post(driver)
        self._run()
        self.assertEqual(DriverSettlement.objects.filter(driver=driver).count(), 1)

    def test_skips_owner_driver(self):
        """Owner drivers are paid a weekly wage, not per trip."""
        driver = self._driver('owner_drv', settle_daily=True, driver_name='Sung')
        self._post(driver)
        self._run()
        self.assertFalse(DriverSettlement.objects.filter(driver=driver).exists())

    def test_skips_driver_settled_in_batches(self):
        driver = self._driver('monthly_drv', settle_daily=False)
        self._post(driver)
        self._run()
        self.assertFalse(DriverSettlement.objects.filter(driver=driver).exists())

    def test_skips_company(self):
        driver = self._driver('company_drv', is_company=True)
        self._post(driver)
        self._run()
        self.assertFalse(DriverSettlement.objects.filter(driver=driver).exists())

    def test_one_failure_still_settles_others_then_exits_nonzero(self):
        """A per-driver error (e.g. no region, SHOEB 2026-09) must fail the
        command so cronwrap sends a Telegram alert — it used to exit 0 and the
        miss only showed in the log."""
        from django.core.management.base import CommandError
        ok = self._driver('ok_drv', settle_daily=True)
        bad = make_driver(user=make_user('bad_drv'), region=ok.region)
        self._post(ok)
        self._post(bad)

        def number(d, to_date, seq):
            if d.pk == bad.pk:
                raise ValueError('no region')
            return f'TEST-{d.pk}-{seq}'

        with patch('blog.services.settlement_service.generate_settlement_number',
                   side_effect=number):
            with self.assertRaises(CommandError):
                call_command('create_daily_settlements', '--date', self.today.isoformat())
        self.assertEqual(DriverSettlement.objects.filter(driver=ok).count(), 1)
        self.assertFalse(DriverSettlement.objects.filter(driver=bad).exists())

    def test_manual_settlement_warns_already_settled(self):
        """Re-settling a range the daily cron already covered used to say
        'No trips found', which read as if the trips were missing (Pascal 2026-10)."""
        driver = self._driver('resettle_drv', settle_daily=True)
        self._post(driver)
        self._run()
        staff = User.objects.create_superuser('settle_admin', 'a@x.com', 'pass')
        self.client.force_login(staff)
        url = reverse('admin:blog_driversettlement_create')
        day = self.today.isoformat()
        res = self.client.post(url, {'driver': driver.pk, 'from_date': day, 'to_date': day}, follow=True, secure=True)
        self.assertContains(res, 'already settled')
        self.assertNotContains(res, 'No trips found')

        empty = make_driver(user=make_user('empty_drv'), region=driver.region)
        res = self.client.post(url, {'driver': empty.pk, 'from_date': day, 'to_date': day}, follow=True, secure=True)
        self.assertContains(res, 'No trips found')


class BulkInvoiceDunningTests(TestCase):
    """멀티 인보이스 한 장으로 합산 청구하는 부킹(bulk_invoice)은 부킹별 독촉에서
    빠져야 한다 — 부킹 수만큼 독촉 메일이 쏟아지는 걸 막기 위함."""

    def setUp(self):
        self.region = make_region()

    def make_unpaid(self, **kwargs):
        fields = dict(
            name='Corp Guest',
            email='corp@example.com',
            no_of_passenger='2',
            price='100',
            region=self.region,
            pickup_date=datetime.date.today() + timedelta(days=5),
            pickup_time='10:00',
            direction='Pickup from Home',
        )
        fields.update(kwargs)
        return Post.objects.create(**fields)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_no_payment_yet_skips_bulk_invoice_bookings(self, *_):
        normal = self.make_unpaid()
        bulk = self.make_unpaid(email='bulk@example.com', bulk_invoice=True)
        out = StringIO()
        call_command('no_payment_yet', '--dry-run', stdout=out)
        self.assertIn(f'#{normal.id} ', out.getvalue())
        self.assertNotIn(f'#{bulk.id} ', out.getvalue())

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_multi_invoice_does_not_mark_bookings_as_bulk_invoice(self, *_):
        from basecamp.views.payments import _build_multi_context
        inside = self.make_unpaid()
        outside = self.make_unpaid(pickup_date=datetime.date.today() + timedelta(days=40))
        bookings = Post.objects.filter(pk=inside.pk)
        params = {
            'apply_gst_flag': None, 'surcharge_input': None, 'discount_input': None,
            'toll_input': None, 'deposit_percent_input': None,
        }
        _build_multi_context(bookings, params, '1', datetime.date.today(), 'westpac')
        inside.refresh_from_db()
        outside.refresh_from_db()
        self.assertFalse(inside.bulk_invoice)
        self.assertFalse(outside.bulk_invoice)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_multi_invoice_sums_discounts_across_bookings(self, *_):
        from basecamp.views.payments import _build_multi_context
        first = self.make_unpaid(paid='100')
        later = self.make_unpaid(pickup_date=datetime.date.today() + timedelta(days=6),
                                 discount='30', paid='70')
        bookings = Post.objects.filter(pk__in=[first.pk, later.pk]).order_by('pickup_date')
        params = {
            'apply_gst_flag': None, 'surcharge_input': None, 'discount_input': None,
            'toll_input': None, 'deposit_percent_input': None,
        }
        _, ctx = _build_multi_context(bookings, params, '1', datetime.date.today(), 'westpac')
        self.assertEqual(ctx['discount'], 30.0)
        self.assertEqual(ctx['balance'], 0.0)

        params['discount_input'] = '10'
        _, ctx = _build_multi_context(bookings, params, '1', datetime.date.today(), 'westpac')
        self.assertEqual(ctx['discount'], 10.0)

        params['discount_input'] = 'Yes'
        _, ctx = _build_multi_context(bookings, params, '1', datetime.date.today(), 'westpac')
        self.assertEqual(ctx['discount'], 0.0)


class ReturnBookingDunningAmountTests(TestCase):
    """A return booking is two Post rows with half the price each. Unpaid
    reminders name both dates, so they must quote the round-trip amount, not
    one leg's half (Janet Clinton 2026-11-22 got "$71" for a $142 trip)."""

    def setUp(self):
        self.region = make_region()
        today = datetime.date.today()
        common = dict(
            name='Return Guest', email='ret@example.com', no_of_passenger='2',
            price='71', region=self.region, pickup_time='10:00',
            notice='===RETURN=== (Total Price: $142)',
        )
        self.out_date = today + timedelta(days=10)
        self.ret_date = today + timedelta(days=14)
        with patch('blog.bird_proxy.create_bird_mapping', return_value=True), \
                patch('blog.bird_proxy.close_bird_mapping', return_value=True):
            self.outbound = Post.objects.create(
                pickup_date=self.out_date, direction='Pickup from Home',
                return_pickup_date=self.ret_date, return_pickup_time='15:00', **common)
            self.ret = Post.objects.create(
                pickup_date=self.ret_date, direction='Drop off to Home',
                return_pickup_date=self.out_date, return_pickup_time='x', **common)

    def _contexts(self):
        with patch('blog.management.commands.no_payment_yet.send_template_email') as send, \
                patch('blog.management.commands.no_payment_yet.send_telegram_sync'):
            call_command('no_payment_yet', stdout=StringIO())
        return [c.args[2] for c in send.call_args_list]

    def test_both_legs_quote_round_trip_total_and_both_dates_in_order(self):
        contexts = self._contexts()
        self.assertEqual(len(contexts), 2)
        for ctx in contexts:
            self.assertEqual(ctx['price'], '142')
            self.assertEqual(ctx['pickup_date'], self.out_date)
            self.assertEqual(ctx['return_pickup_date'], self.ret_date)

    def test_paid_other_leg_is_not_added(self):
        Post.objects.filter(pk=self.ret.pk).update(paid='71')
        contexts = self._contexts()
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0]['price'], '71')

    def test_cancelled_other_leg_is_ignored(self):
        Post.objects.filter(pk=self.ret.pk).update(cancelled=True)
        contexts = self._contexts()
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0]['price'], '71')
        self.assertIsNone(contexts[0]['return_pickup_date'])

    def _html(self, msg):
        return msg.alternatives[0][0] if msg.alternatives else msg.body

    def test_final_notice_escalation_quotes_round_trip_balance(self):
        """final_notice (last SMS + email) for a short-paid leg adds the other
        leg's unpaid half."""
        today = datetime.date.today()
        Post.objects.filter(pk=self.outbound.pk).update(
            pickup_date=today + timedelta(days=1), return_pickup_date=self.ret_date,
            paid='40', contact='0412345678',
            discrepancy_final_sent_at=timezone.now() - timedelta(hours=13))
        Post.objects.filter(pk=self.ret.pk).update(return_pickup_date=today + timedelta(days=1))
        cmd = 'blog.management.commands.final_notice'
        with patch(f'{cmd}.send_sms_notice', return_value='SM1') as sms, \
                patch(f'{cmd}.SEND_HOUR_START', 0), patch(f'{cmd}.SEND_HOUR_END', 24):
            call_command('final_notice', stdout=StringIO())
        self.assertIn('$102.00', sms.call_args.args[1])
        self.assertEqual(len(mail.outbox), 1)
        html = self._html(mail.outbox[0])
        self.assertIn('$102.00', html)
        self.assertIn(self.ret_date.strftime('%Y-%m-%d'), html)

    def test_pending_nudge_quotes_round_trip_total(self):
        """send_final_warning (far-future pending nudge) uses the same template,
        which now names the return date, so it must quote the round trip too."""
        today = datetime.date.today()
        out_date, ret_date = today + timedelta(days=30), today + timedelta(days=34)
        Post.objects.filter(pk=self.outbound.pk).update(
            pickup_date=out_date, return_pickup_date=ret_date)
        Post.objects.filter(pk=self.ret.pk).update(
            pickup_date=ret_date, return_pickup_date=out_date)
        Post.objects.filter(pk__in=[self.outbound.pk, self.ret.pk]).update(
            reminder=False, created=timezone.now() - timedelta(days=3))
        call_command('send_final_warning', stdout=StringIO())
        customer_mails = [m for m in mail.outbox if 'ret@example.com' in m.to]
        self.assertEqual(len(customer_mails), 2)
        for m in customer_mails:
            html = self._html(m)
            self.assertIn('&#36;142<', html)
            self.assertNotIn('&#36;71<', html)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class FullyBookedDateTests(TestCase):
    def setUp(self):
        from blog.models import FullyBookedDate
        self.Model = FullyBookedDate
        self.Model.clear_cache()
        self.staff = User.objects.create_superuser('fbstaff', 'fb@x.com', 'pass')
        self.client.force_login(self.staff)
        self.toggle_url = reverse('admin:blog_fullybookeddate_toggle')

    def test_toggle_marks_and_unmarks_date(self):
        day = (timezone.localdate() + timedelta(days=3)).isoformat()
        res = self.client.post(self.toggle_url, {'date': day}, secure=True)
        self.assertEqual(res.json(), {'ok': True, 'date': day, 'region': '', 'is_full': True})
        self.assertEqual(self.Model.upcoming_by_region(), {'*': [day]})

        res = self.client.post(self.toggle_url, {'date': day}, secure=True)
        self.assertFalse(res.json()['is_full'])
        self.assertEqual(self.Model.upcoming_by_region(), {})

    def test_toggle_per_region_is_independent(self):
        sydney = make_region('sydney', 'Sydney')
        make_region('melbourne', 'Melbourne')
        day = (timezone.localdate() + timedelta(days=3)).isoformat()
        self.client.post(self.toggle_url, {'date': day, 'region': 'sydney'}, secure=True)
        self.client.post(self.toggle_url, {'date': day, 'region': 'melbourne'}, secure=True)
        self.client.post(self.toggle_url, {'date': day}, secure=True)
        self.assertEqual(
            self.Model.upcoming_by_region(),
            {'sydney': [day], 'melbourne': [day], '*': [day]},
        )
        res = self.client.post(self.toggle_url, {'date': day, 'region': 'melbourne'}, secure=True)
        self.assertFalse(res.json()['is_full'])
        self.assertEqual(set(self.Model.upcoming_by_region()), {'sydney', '*'})
        self.assertTrue(self.Model.objects.filter(region=sydney).exists())

    def test_toggle_rejects_unknown_region(self):
        res = self.client.post(self.toggle_url, {'date': '2030-01-01', 'region': 'nowhere'}, secure=True)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(self.Model.objects.exists())

    def test_region_calendar_shows_region_and_all_region_days(self):
        sydney = make_region('sydney', 'Sydney')
        today = timezone.localdate()
        d1 = today + timedelta(days=1)
        if d1.month != today.month:
            d1 = today
        self.Model.objects.create(date=d1, region=sydney)
        url = reverse('admin:blog_fullybookeddate_changelist')
        res = self.client.get(url, {'region': 'sydney'}, secure=True)
        self.assertContains(res, 'fb-day is-full')
        self.assertNotContains(res, 'class="tag-all"')
        # All regions tab doesn't show a Sydney-only day as full
        res = self.client.get(url, secure=True)
        self.assertNotContains(res, 'fb-day is-full')
        self.Model.objects.create(date=d1, region=None)
        res = self.client.get(url, {'region': 'sydney'}, secure=True)
        self.assertContains(res, 'class="tag-all"')

    def test_toggle_rejects_get_and_bad_date(self):
        self.assertEqual(self.client.get(self.toggle_url, secure=True).status_code, 405)
        self.assertEqual(self.client.post(self.toggle_url, {'date': 'nope'}, secure=True).status_code, 400)

    def test_toggle_requires_staff(self):
        self.client.logout()
        res = self.client.post(self.toggle_url, {'date': '2030-01-01'}, secure=True)
        self.assertEqual(res.status_code, 302)
        self.assertFalse(self.Model.objects.exists())

    def test_calendar_changelist_renders(self):
        self.Model.objects.create(date=timezone.localdate() + timedelta(days=1))
        res = self.client.get(reverse('admin:blog_fullybookeddate_changelist'), secure=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'fb-day is-full')

    def test_upcoming_excludes_past_dates(self):
        today = timezone.localdate()
        self.Model.objects.create(date=today - timedelta(days=1))
        self.Model.objects.create(date=today)
        self.assertEqual(self.Model.upcoming_by_region(), {'*': [today.isoformat()]})

    def test_notice_template_embeds_dates(self):
        from django.template.loader import render_to_string
        day = timezone.localdate() + timedelta(days=5)
        self.Model.objects.create(date=day)
        html = render_to_string('basecamp/layouts/fully_booked_notice.html', {})
        self.assertIn('id="fully-booked-dates"', html)
        self.assertIn(day.isoformat(), html)


# ---------------------------------------------------------------------------
# accounting.reports.build_pnl — ex-GST
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class BuildPnlExGstTests(TestCase):
    def _post(self, pickup_date, paid):
        return Post.objects.create(
            name='Pax', email='p@x.com', no_of_passenger='1', price=paid, paid=paid,
            pickup_date=pickup_date, pickup_time='09:00',
        )

    def _tx(self, day, gross, gst_code='no_gst', gst_amount='0', category='fuel'):
        from accounting.models import Transaction
        return Transaction.objects.create(
            date=day, direction='expense', description='x', category=category,
            gross_amount=Decimal(gross), gst_code=gst_code, gst_amount=Decimal(gst_amount),
        )

    def test_figures_exclude_gst_after_registration(self, *_):
        from accounting.reports import build_pnl
        day = datetime.date(2026, 8, 1)
        self._post(day, '1100')
        self._tx(day, '110', gst_code='gst', gst_amount='10')           # fuel
        self._tx(day, '220', gst_code='gst', category='tolls')          # gst_amount 0 → ÷11
        self._tx(day, '500', category='subcontract')                    # unregistered driver

        p = build_pnl(datetime.date(2026, 7, 1), datetime.date(2026, 9, 30))

        self.assertEqual(p['income_bookings'], Decimal('1000.00'))
        self.assertEqual(p['expense_total'], Decimal('800.00'))         # 100 + 200 + 500
        self.assertEqual(p['net'], Decimal('200.00'))
        self.assertEqual(p['gst_collected'], Decimal('100.00'))
        self.assertEqual(p['gst_credits'], Decimal('30.00'))
        self.assertEqual(p['gst_net'], Decimal('70.00'))
        self.assertEqual(
            {r['category']: r['subtotal'] for r in p['expense_breakdown']},
            {'fuel': Decimal('100.00'), 'tolls': Decimal('200.00'), 'subcontract': Decimal('500.00')},
        )

    def test_no_gst_taken_out_before_registration(self, *_):
        from accounting.reports import build_pnl
        day = datetime.date(2026, 6, 1)
        self._post(day, '1100')
        self._tx(day, '110', gst_code='gst', gst_amount='10')

        p = build_pnl(datetime.date(2026, 4, 1), datetime.date(2026, 6, 30))

        self.assertEqual(p['income_bookings'], Decimal('1100'))
        self.assertEqual(p['expense_total'], Decimal('110'))
        self.assertEqual(p['gst_net'], Decimal('0'))

    def test_bas_1a_includes_income_transaction_gst(self, *_):
        """Hand-entered income (e.g. coaches, no Post rows) — P&L strips its
        GST, so BAS must collect it in 1A."""
        from accounting.models import Transaction
        from accounting.reports import build_bas
        Transaction.objects.create(
            date=datetime.date(2026, 8, 1), direction='income', brand='coaches',
            description='coach hire', category='coach_income',
            gross_amount=Decimal('550'), gst_code='gst',
        )
        Transaction.objects.create(
            date=datetime.date(2026, 8, 2), direction='income', description='held',
            category='x', gross_amount=Decimal('1100'), gst_code='gst', needs_review=True,
        )

        b = build_bas(2027, 1)

        self.assertEqual(b['other_income_gst'], Decimal('50.00'))
        self.assertEqual(b['gst_1a'], b['sales']['total_gst_1a'] + Decimal('50.00'))

    def _payroll(self, day, gross):
        from accounting.models import PayrollEntry
        return PayrollEntry.objects.create(
            pay_date=day, period_start=day, period_end=day,
            gross_pay=Decimal(gross), net_pay=Decimal(gross),
        )

    def test_shuttle_net_includes_labour_when_no_coaches(self, *_):
        from accounting.reports import build_pnl
        day = datetime.date(2026, 8, 1)
        self._post(day, '1100')
        self._payroll(day, '600')
        q = (datetime.date(2026, 7, 1), datetime.date(2026, 9, 30))

        shuttle = build_pnl(*q, brand='shuttle')

        self.assertTrue(shuttle['labour_in_net'])
        self.assertEqual(shuttle['net'], Decimal('400.00'))      # 1000 − 600
        self.assertEqual(shuttle['net'], build_pnl(*q)['net'])

    def test_shuttle_net_excludes_labour_when_coaches_active(self, *_):
        from accounting.models import Transaction
        from accounting.reports import build_pnl
        day = datetime.date(2026, 8, 1)
        self._post(day, '1100')
        self._payroll(day, '600')
        Transaction.objects.create(
            date=day, direction='expense', brand='coaches', description='x',
            category='fuel', gross_amount=Decimal('50'),
        )

        shuttle = build_pnl(datetime.date(2026, 7, 1), datetime.date(2026, 9, 30), brand='shuttle')

        self.assertFalse(shuttle['labour_in_net'])
        self.assertEqual(shuttle['net'], Decimal('1000.00'))


# ---------------------------------------------------------------------------
# PayPal surcharge rate: 3% until 2026-10-10, 2.5% until 2026-10-18, 1.95% until
# 2026-11-18 09:20 Sydney, 1.45% after
# ---------------------------------------------------------------------------

class PaypalSurchargeRateTests(TestCase):

    def _pm(self, amount, when, **kw):
        pm = PaypalPayment.objects.create(name='Uma', email='u@x.com',
                                          amount=Decimal(amount), **kw)
        PaypalPayment.objects.filter(pk=pm.pk).update(created=when)
        pm.refresh_from_db()
        return pm

    BEFORE = datetime.datetime(2026, 10, 9, 12, tzinfo=datetime.timezone.utc)   # 10-09 23:00 Sydney
    AFTER = datetime.datetime(2026, 10, 9, 14, tzinfo=datetime.timezone.utc)    # 10-10 01:00 Sydney

    def test_rate_switches_at_sydney_midnight(self):
        from accounting.conf import paypal_surcharge_rate
        self.assertEqual(paypal_surcharge_rate(self.BEFORE), Decimal('0.03'))
        self.assertEqual(paypal_surcharge_rate(self.AFTER), Decimal('0.025'))

    def test_rate_switches_to_1_95_on_2026_10_18(self):
        from accounting.conf import paypal_surcharge_rate
        before = datetime.datetime(2026, 10, 17, 12, tzinfo=datetime.timezone.utc)  # 10-17 23:00 Sydney
        after = datetime.datetime(2026, 10, 17, 14, tzinfo=datetime.timezone.utc)   # 10-18 01:00 Sydney
        self.assertEqual(paypal_surcharge_rate(before), Decimal('0.025'))
        self.assertEqual(paypal_surcharge_rate(after), Decimal('0.0195'))

    def test_rate_switches_to_1_45_on_2026_11_18_0920(self):
        from accounting.conf import paypal_surcharge_rate
        before = datetime.datetime(2026, 11, 17, 22, 19, tzinfo=datetime.timezone.utc)  # 11-18 09:19 Sydney
        after = datetime.datetime(2026, 11, 17, 22, 20, tzinfo=datetime.timezone.utc)   # 11-18 09:20 Sydney
        self.assertEqual(paypal_surcharge_rate(before), Decimal('0.0195'))
        self.assertEqual(paypal_surcharge_rate(after), Decimal('0.0145'))

    def test_payment_uses_rate_at_its_own_date(self):
        self.assertEqual(self._pm('103', self.BEFORE, txn_id='A').surcharge_factor, Decimal('1.03'))
        self.assertEqual(self._pm('102.5', self.AFTER, txn_id='B').surcharge_factor, Decimal('1.025'))

    def test_refund_after_switch_uses_original_payment_rate(self):
        self._pm('103', self.BEFORE, txn_id='PAY1')
        refund = self._pm('-103', self.AFTER, txn_id='RF1',
                          payment_status='Refunded', parent_txn_id='PAY1')
        self.assertEqual(refund.surcharge_factor, Decimal('1.03'))

    def test_surcharge_kept_on_base_only_refund(self):
        """From 2026-10-10 a refund returns the booking amount only, so the
        payment's surcharge stays income; earlier refunds net their own share."""
        from accounting.reports import paypal_surcharge_total
        self._pm('112.75', self.AFTER, txn_id='PAY2')
        self._pm('-110', self.AFTER, txn_id='RF2', payment_status='Refunded', parent_txn_id='PAY2')
        total = paypal_surcharge_total(datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
        self.assertEqual(total, Decimal('2.75'))

        self._pm('103', self.BEFORE, txn_id='PAY3')
        self._pm('-103', self.BEFORE, txn_id='RF3', payment_status='Refunded', parent_txn_id='PAY3')
        total = paypal_surcharge_total(datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
        self.assertEqual(total, Decimal('2.75'))

    def test_surcharge_total_mixes_rates(self):
        from accounting.reports import paypal_surcharge_total
        self._pm('103', self.BEFORE, txn_id='A')
        self._pm('102.50', self.AFTER, txn_id='B')
        total = paypal_surcharge_total(datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
        self.assertEqual(total, Decimal('5.50'))


# ---------------------------------------------------------------------------
# Refund → Post.refund auto-fill (return bookings)
# ---------------------------------------------------------------------------

class AutoFillPostRefundTests(TestCase):

    def _booking(self, days, **kw):
        defaults = dict(
            name='Rae Turner', email='rae@example.com',
            no_of_passenger='2', price='100', paid='100',
            pickup_date=datetime.date.today() + timedelta(days=days),
        )
        defaults.update(kw)
        return Post.objects.create(**defaults)

    def _return_booking(self):
        """handle_return_trip splits a $200 return booking into two $100 legs."""
        leg1 = self._booking(10, price='200', paid='200',
                             return_pickup_date=datetime.date.today() + timedelta(days=17),
                             return_pickup_time='10:00')
        leg2 = Post.objects.exclude(pk=leg1.pk).get(email='rae@example.com')
        leg1.refresh_from_db()
        return leg1, leg2

    def _refund(self, amount):
        # Amounts below assume the 3% surcharge, so date the refund before the
        # 2026-10-10 switch to 2.5% (created is auto_now_add, hence update()).
        pm = PaypalPayment.objects.create(
            name='Rae Turner', email='rae@example.com',
            amount=Decimal(amount), txn_id='R1', payment_status='Refunded',
        )
        PaypalPayment.objects.filter(pk=pm.pk).update(
            created=datetime.datetime(2026, 9, 1, 12, tzinfo=datetime.timezone.utc))
        pm.refresh_from_db()
        return pm

    def test_return_booking_partial_refund_is_split_across_legs(self):
        from blog.tasks import _auto_fill_post_refund

        leg1, leg2 = self._return_booking()
        filled, count = _auto_fill_post_refund(self._refund('-51.50'))
        leg1.refresh_from_db()
        leg2.refresh_from_db()

        self.assertEqual(count, 2)
        self.assertEqual([(p.pk, a) for p, a in filled],
                         [(leg2.pk, Decimal('25.00')), (leg1.pk, Decimal('25.00'))])
        self.assertEqual(leg1.refund + leg2.refund, Decimal('50.00'))
        # partial refund: neither leg cancelled, but no review/cancel mail
        self.assertFalse(leg1.cancelled or leg2.cancelled)
        self.assertTrue(leg1.no_review and leg1.sent_email)
        self.assertTrue(leg2.no_review and leg2.sent_email)

    def test_return_booking_odd_cent_goes_to_later_leg(self):
        from blog.tasks import _auto_fill_post_refund

        leg1, leg2 = self._return_booking()
        pm = self._refund('-100.01')
        PaypalPayment.objects.filter(pk=pm.pk).update(
            created=datetime.datetime(2026, 10, 13, 12, tzinfo=datetime.timezone.utc))
        pm.refresh_from_db()
        _auto_fill_post_refund(pm)
        leg1.refresh_from_db()
        leg2.refresh_from_db()

        self.assertEqual(leg1.refund + leg2.refund, Decimal('100.01'))
        self.assertEqual(leg2.refund - leg1.refund, Decimal('0.01'))

    def test_return_leg_found_by_x_marker_when_outbound_return_date_cleared(self):
        """The 'x' marker alone still pairs the legs if the outbound's
        return_pickup_date was edited away in admin."""
        from blog.tasks import _auto_fill_post_refund

        leg1, leg2 = self._return_booking()
        self.assertEqual(leg2.return_pickup_time, 'x')
        Post.objects.filter(pk=leg1.pk).update(return_pickup_date=None)
        _auto_fill_post_refund(self._refund('-51.50'))
        leg1.refresh_from_db()
        leg2.refresh_from_db()

        self.assertEqual(leg1.refund, Decimal('25.00'))
        self.assertEqual(leg2.refund, Decimal('25.00'))

    def test_return_booking_full_refund_cancels_both_legs(self):
        from blog.tasks import _auto_fill_post_refund

        leg1, leg2 = self._return_booking()
        filled, _ = _auto_fill_post_refund(self._refund('-206.00'))
        leg1.refresh_from_db()
        leg2.refresh_from_db()

        self.assertEqual(leg1.refund, Decimal('100.00'))
        self.assertEqual(leg2.refund, Decimal('100.00'))
        self.assertEqual(len(filled), 2)
        self.assertTrue(leg1.cancelled and leg2.cancelled)

    def test_base_only_refund_is_stored_as_is(self):
        """A refund from 2026-10-10 returns the booking amount only — no ÷ surcharge."""
        from blog.tasks import _auto_fill_post_refund

        post = self._booking(10)
        pm = self._refund('-100')
        PaypalPayment.objects.filter(pk=pm.pk).update(
            created=datetime.datetime(2026, 10, 13, 12, tzinfo=datetime.timezone.utc))
        pm.refresh_from_db()
        _auto_fill_post_refund(pm)
        post.refresh_from_db()

        self.assertEqual(post.refund, Decimal('100.00'))
        self.assertTrue(post.cancelled)

    def test_two_unrelated_bookings_are_left_alone(self):
        from blog.tasks import _auto_fill_post_refund

        a = self._booking(10)
        b = self._booking(40)
        filled, count = _auto_fill_post_refund(self._refund('-51.50'))
        a.refresh_from_db()
        b.refresh_from_db()

        self.assertEqual((filled, count), ([], 2))
        self.assertEqual(a.refund, Decimal('0'))
        self.assertEqual(b.refund, Decimal('0'))

    def test_return_booking_with_refund_already_set_is_left_alone(self):
        from blog.tasks import _auto_fill_post_refund

        leg1, leg2 = self._return_booking()
        leg1.refund = Decimal('20')
        leg1.save()
        filled, _ = _auto_fill_post_refund(self._refund('-51.50'))
        leg2.refresh_from_db()

        self.assertEqual(filled, [])
        self.assertEqual(leg2.refund, Decimal('0'))

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    @patch('blog.blog_utils.send_telegram_sync')
    @patch('blog.blog_utils.send_html_email')
    def test_telegram_names_the_filled_leg(self, mock_mail, mock_tg, *mocks):
        from blog.tasks import notify_user_payment_paypal

        leg1, leg2 = self._return_booking()
        notify_user_payment_paypal(self._refund('-51.50').pk)

        msg = mock_tg.call_args[0][0]
        self.assertIn('Return booking', msg)
        self.assertIn(f'#{leg2.pk}', msg)
        self.assertNotIn('enter Post.refund manually', msg)


# ---------------------------------------------------------------------------
# Ugo (Uber 대행 가상 드라이버) — 도착 픽업 메일
# ---------------------------------------------------------------------------

class UgoArrivalEmailTests(TestCase):

    def setUp(self):
        self.ugo = Driver.objects.create(
            driver_name='Ugo', driver_contact='0406783559',
            gst_registered=True, direct_contact=True, is_active=False,
        )

    def _context(self, direction, driver=None):
        from utils.booking_helper import build_reminder_context
        post = Post.objects.create(
            name='Customer', contact='0400000000', driver=driver or self.ugo,
            pickup_date=datetime.date.today(), pickup_time='10:00',
            direction=direction, use_proxy=True,
        )
        return post, build_reminder_context(post, '10:00 AM', driver or self.ugo)

    def test_arrival_email_tells_customer_to_call_ugo_after_luggage(self):
        from django.template.loader import render_to_string

        post, ctx = self._context('Pickup from Intl Airport')
        self.assertTrue(ctx['is_ugo_arrival'])
        self.assertIsNone(ctx['bird_number'])   # direct_contact → real number
        html = render_to_string('emails/driver_details.html', {**ctx, 'post': post})

        self.assertIn('0406783559', html)
        self.assertIn('Your driver today is <strong>Ugo</strong>', html)
        self.assertIn('As soon as you have collected your luggage, you must call or message Ugo', html)
        self.assertNotIn('meeting point listed below', html)

    def test_departure_is_not_ugo_arrival(self):
        _, ctx = self._context('Drop off to Intl Airport')
        self.assertFalse(ctx['is_ugo_arrival'])

    def test_other_driver_is_not_ugo_arrival(self):
        other = make_driver(user=make_user('notugo'))
        _, ctx = self._context('Pickup from Intl Airport', driver=other)
        self.assertFalse(ctx['is_ugo_arrival'])

    def test_settlement_without_region(self):
        """Ugo covers every region, so it has no region — settling must still work.

        Only rides before UBER_BANK_EXPENSE_FROM are settled; later ones are
        expensed from the UBER *BUSINESS bank row instead."""
        from accounting.conf import UBER_BANK_EXPENSE_FROM
        from blog.services.settlement_service import SettlementService

        post, _ = self._context('Pickup from Intl Airport')
        Post.objects.filter(pk=post.pk).update(
            price='120', paid='120', driver_price='100',
            pickup_date=UBER_BANK_EXPENSE_FROM - datetime.timedelta(days=1))
        post.refresh_from_db()
        settlement = SettlementService.create_settlement(
            self.ugo, post.pickup_date, post.pickup_date)

        self.assertEqual(settlement.settlement_number,
                         f"ALL-UGO-{post.pickup_date:%y%m%d}-SET-01")
        self.assertEqual(settlement.total_amount, Decimal('100'))


class FinalNoticeEmailTests(TestCase):
    """final_notice 는 마지막 에스컬레이션 SMS 와 함께 같은 내용의 메일도 보낸다."""

    def setUp(self):
        self.region = make_region()

    def make_post(self, **kwargs):
        fields = dict(
            name='Late Payer',
            email='late@example.com',
            contact='0412345678',
            no_of_passenger='2',
            price='100',
            region=self.region,
            pickup_date=datetime.date.today() + timedelta(days=1),
            pickup_time='10:00',
            direction='Pickup from Home',
            final_notice_sent_at=timezone.now() - timedelta(hours=13),
        )
        fields.update(kwargs)
        return Post.objects.create(**fields)

    def _run(self, sms_result='SM123', hours=(0, 24)):
        cmd = 'blog.management.commands.final_notice'
        with patch(f'{cmd}.send_sms_notice', return_value=sms_result) as sms, \
                patch(f'{cmd}.SEND_HOUR_START', hours[0]), \
                patch(f'{cmd}.SEND_HOUR_END', hours[1]):
            call_command('final_notice', stdout=StringIO())
        return sms

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_unpaid_gets_sms_and_email(self, *_):
        post = self.make_post()
        sms = self._run()
        sms.assert_called_once()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('late@example.com', mail.outbox[0].to)
        self.assertIn('Urgent notice', mail.outbox[0].subject)
        post.refresh_from_db()
        self.assertIsNotNone(post.sms_final_sent_at)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_short_payment_email_shows_balance(self, *_):
        self.make_post(paid='40', final_notice_sent_at=None,
                       discrepancy_final_sent_at=timezone.now() - timedelta(hours=13))
        self._run()
        self.assertEqual(len(mail.outbox), 1)
        html = mail.outbox[0].alternatives[0][0] if mail.outbox[0].alternatives else mail.outbox[0].body
        self.assertIn('$60.00', html)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_sms_failure_sends_no_email_and_retries(self, *_):
        post = self.make_post()
        self._run(sms_result=None)
        self.assertEqual(len(mail.outbox), 0)
        post.refresh_from_db()
        self.assertIsNone(post.sms_final_sent_at)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_no_contact_still_gets_email_once(self, *_):
        post = self.make_post(contact='')
        sms = self._run()
        sms.assert_not_called()
        self.assertEqual(len(mail.outbox), 1)
        self._run()
        self.assertEqual(len(mail.outbox), 1)
        post.refresh_from_db()
        self.assertIsNotNone(post.sms_final_sent_at)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_waits_12h_after_final_notice(self, *_):
        """예고 메일 직후엔 보내지 않고, 12시간 유예 중간에 보낸다."""
        post = self.make_post(final_notice_sent_at=timezone.now() - timedelta(hours=11))
        sms = self._run()
        sms.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)
        post.refresh_from_db()
        self.assertIsNone(post.sms_final_sent_at)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_far_pickup_still_escalated(self, *_):
        """예전엔 오늘·내일 픽업만 봤다 — 도착편(48h 전 취소)은 영영 못 받았다."""
        self.make_post(pickup_date=datetime.date.today() + timedelta(days=3),
                       direction='Pickup from Intl Airport')
        sms = self._run()
        sms.assert_called_once()
        self.assertEqual(len(mail.outbox), 1)

    @patch('blog.bird_proxy.create_bird_mapping', return_value=True)
    @patch('blog.bird_proxy.close_bird_mapping', return_value=True)
    def test_quiet_hours_skip(self, *_):
        post = self.make_post()
        sms = self._run(hours=(0, 0))
        sms.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)
        post.refresh_from_db()
        self.assertIsNone(post.sms_final_sent_at)


# ---------------------------------------------------------------------------
# Round-trip invoice shows the full (both legs) total
# ---------------------------------------------------------------------------

class RoundTripInvoiceTotalTests(TestCase):

    def _legs(self):
        leg1 = Post.objects.create(
            name='Rae Turner', email='rae@example.com', no_of_passenger='2',
            price='165', pickup_date=datetime.date.today() + timedelta(days=10),
            return_pickup_date=datetime.date.today() + timedelta(days=17),
            return_pickup_time='10:00',
        )
        leg2 = Post.objects.exclude(pk=leg1.pk).get(email='rae@example.com')
        leg1.refresh_from_db()
        return leg1, leg2

    def _context(self, booking):
        from basecamp.views.payments import _build_single_context
        params = {
            'email': 'rae@example.com', 'apply_gst_flag': None, 'surcharge_input': None,
            'discount_input': None, 'toll_input': None, 'deposit_percent_input': None,
        }
        users = Post.objects.filter(email__iexact='rae@example.com')
        return _build_single_context(booking, users, params, '1', datetime.date.today(), 'westpac')[1]

    def test_outbound_leg_invoice_shows_full_total(self):
        leg1, leg2 = self._legs()
        self.assertEqual(float(leg1.price), 82.5)
        ctx = self._context(leg1)
        self.assertEqual(ctx['total_price'], 165.0)
        self.assertEqual([r['pickup_date'] for r in ctx['bookings']],
                         [leg1.pickup_date, leg2.pickup_date])

    def test_return_leg_invoice_shows_full_total(self):
        leg1, leg2 = self._legs()
        ctx = self._context(leg2)
        self.assertEqual(ctx['total_price'], 165.0)
        self.assertEqual([r['pickup_date'] for r in ctx['bookings']],
                         [leg1.pickup_date, leg2.pickup_date])

    def test_uses_date_range_invoice_layout(self):
        from basecamp.views.payments import _build_single_context
        from django.template.loader import render_to_string
        leg1, leg2 = self._legs()
        users = Post.objects.filter(email__iexact='rae@example.com')
        params = {
            'email': 'rae@example.com', 'apply_gst_flag': None, 'surcharge_input': None,
            'discount_input': None, 'toll_input': None, 'deposit_percent_input': None,
        }
        template, ctx = _build_single_context(leg1, users, params, '1', datetime.date.today(), 'westpac')
        self.assertEqual(template, 'html_email-multi-invoice.html')
        self.assertEqual(len(ctx['bookings']), 2)
        html = render_to_string(f'basecamp/email/html_email/{template}', ctx)
        self.assertNotIn('===RETURN===', html)

    def test_fixed_toll_and_surcharge_charged_once(self):
        leg1, leg2 = self._legs()
        ctx = self._context_with(leg2, surcharge_input='10', toll_input='20')
        self.assertEqual(ctx['surcharge'], 10.0)
        self.assertEqual(ctx['toll'], 20.0)
        self.assertEqual(ctx['total_price'], 195.0)

    def test_booking_toll_copied_to_both_legs_counts_once(self):
        leg1, leg2 = self._legs()
        Post.objects.filter(pk__in=[leg1.pk, leg2.pk]).update(toll='15')
        leg1.refresh_from_db()
        ctx = self._context(leg1)
        self.assertEqual(ctx['toll'], 15.0)
        self.assertEqual(ctx['total_price'], 180.0)

    def _context_with(self, booking, **overrides):
        from basecamp.views.payments import _build_single_context
        params = {
            'email': 'rae@example.com', 'apply_gst_flag': None, 'surcharge_input': None,
            'discount_input': None, 'toll_input': None, 'deposit_percent_input': None,
            **overrides,
        }
        users = Post.objects.filter(email__iexact='rae@example.com')
        return _build_single_context(booking, users, params, '1', datetime.date.today(), 'westpac')[1]


# ---------------------------------------------------------------------------
# Invoice form Index picks the booking that needs invoicing
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class InvoiceIndexSelectionTests(TestCase):
    email = 'pick@example.com'

    def make(self, days, **kw):
        kw.setdefault('price', '110')
        return Post.objects.create(
            name='Pat', email=self.email, no_of_passenger='2',
            pickup_date=datetime.date.today() + timedelta(days=days), **kw,
        )

    def pick(self, index=0):
        from basecamp.views.payments import _resolve_bookings
        users = Post.objects.filter(email__iexact=self.email)
        bookings, multiple = _resolve_bookings(users, index, None, None, datetime.date.today())
        self.assertFalse(multiple)
        return bookings[0].pk

    def test_upcoming_unpaid_beats_newer_past_booking(self, *_):
        upcoming = self.make(1)
        self.make(-14, paid='110')  # created later, as with Post 8225
        self.assertEqual(self.pick(), upcoming.pk)

    def test_soonest_unpaid_first(self, *_):
        later = self.make(9)
        soon = self.make(2)
        self.assertEqual(self.pick(0), soon.pk)
        self.assertEqual(self.pick(1), later.pk)

    def test_unpaid_beats_sooner_paid(self, *_):
        unpaid = self.make(9)
        self.make(2, paid='110')
        self.assertEqual(self.pick(), unpaid.pk)

    def test_auto_cancelled_unpaid_beats_past_booking(self, *_):
        cancelled = self.make(1)
        Post.objects.filter(pk=cancelled.pk).update(cancelled=True)
        self.make(-14, paid='110')
        self.assertEqual(self.pick(), cancelled.pk)

    def test_active_upcoming_beats_cancelled_upcoming(self, *_):
        cancelled = self.make(1)
        Post.objects.filter(pk=cancelled.pk).update(cancelled=True)
        active = self.make(5, paid='110')
        self.assertEqual(self.pick(), active.pk)

    def test_refunded_cancellation_is_not_prioritised(self, *_):
        refunded = self.make(1)
        Post.objects.filter(pk=refunded.pk).update(cancelled=True, refund=110)
        past = self.make(-14, paid='110')
        self.assertEqual(self.pick(), past.pk)

    def test_all_past_keeps_newest_created_first(self, *_):
        self.make(-30, paid='110')
        newest = self.make(-60, paid='110')
        self.assertEqual(self.pick(), newest.pk)

    def test_out_of_range_index_falls_back_to_first(self, *_):
        only = self.make(1)
        self.assertEqual(self.pick(7), only.pk)
        self.assertEqual(self.pick(-1), only.pk)


# ---------------------------------------------------------------------------
# Multi-booking invoice groups bookings by region
# ---------------------------------------------------------------------------

@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class MultiInvoiceRegionOrderTests(TestCase):
    email = 'multi@example.com'

    def make(self, region, days, time):
        return Post.objects.create(
            name='Vin', email=self.email, no_of_passenger='2', price='100',
            region=region, pickup_time=time,
            pickup_date=datetime.date.today() + timedelta(days=days),
        )

    def resolve(self, first_day, last_day):
        from basecamp.views.payments import _resolve_bookings
        today = datetime.date.today()
        users = Post.objects.filter(email__iexact=self.email)
        bookings, multiple = _resolve_bookings(
            users, 0,
            str(today + timedelta(days=first_day)),
            str(today + timedelta(days=last_day)),
            today,
        )
        self.assertTrue(multiple)
        return bookings

    def test_grouped_by_region_in_order_of_first_trip(self, *_):
        sydney = make_region('sydney', 'Sydney')
        melbourne = make_region('melbourne', 'Melbourne')
        # Created out of order, and a Melbourne trip sits between the Sydney ones
        mel_late = self.make(melbourne, 10, '12:30')
        syd_first = self.make(sydney, 5, '23:45')
        mel_first = self.make(melbourne, 6, '16:00')
        syd_late = self.make(sydney, 8, '10:00')
        bookings = self.resolve(5, 10)
        self.assertEqual([b.pk for b in bookings],
                         [syd_first.pk, syd_late.pk, mel_first.pk, mel_late.pk])

    def test_earlier_region_comes_first_and_same_day_sorts_by_time(self, *_):
        sydney = make_region('sydney', 'Sydney')
        melbourne = make_region('melbourne', 'Melbourne')
        syd = self.make(sydney, 4, '10:00')
        mel_pm = self.make(melbourne, 3, '16:00')
        mel_am = self.make(melbourne, 3, '09:00')
        bookings = self.resolve(1, 9)
        self.assertEqual([b.pk for b in bookings], [mel_am.pk, mel_pm.pk, syd.pk])

    def test_invoice_rows_show_region(self, *_):
        from basecamp.views.payments import _build_multi_context
        from django.template.loader import render_to_string
        self.make(make_region('sydney', 'Sydney'), 5, '10:00')
        self.make(make_region('melbourne', 'Melbourne'), 6, '10:00')
        params = {
            'apply_gst_flag': None, 'surcharge_input': None, 'discount_input': None,
            'toll_input': None, 'deposit_percent_input': None,
        }
        template, ctx = _build_multi_context(self.resolve(5, 6), params, '1', datetime.date.today(), 'westpac')
        self.assertEqual([row['region'] for row in ctx['bookings']], ['Sydney', 'Melbourne'])
        html = render_to_string(f'basecamp/email/html_email/{template}', ctx)
        self.assertIn('Region: Sydney', html)
        self.assertIn('Region: Melbourne', html)


# ---------------------------------------------------------------------------
# Return leg passenger count
# ---------------------------------------------------------------------------

class ReturnPassengerCountTests(TestCase):

    def _return_booking(self, **kw):
        leg1 = Post.objects.create(
            name='Rae Turner', email='rae@example.com',
            no_of_passenger='4', price='200', paid='200',
            pickup_date=datetime.date.today() + timedelta(days=10),
            return_pickup_date=datetime.date.today() + timedelta(days=17),
            return_pickup_time='10:00', **kw,
        )
        return Post.objects.exclude(pk=leg1.pk).get(email='rae@example.com')

    def test_return_leg_uses_return_passenger_count(self):
        leg2 = self._return_booking(return_no_of_passenger='2')
        self.assertEqual(leg2.no_of_passenger, '2')

    def test_return_leg_falls_back_to_outbound_count(self):
        leg2 = self._return_booking()
        self.assertEqual(leg2.no_of_passenger, '4')


class DirectorCardExpenseTests(TestCase):
    """source='dir_card' expenses mirror into DirectorLoan as a contribution."""

    def setUp(self):
        self.admin = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.client.force_login(self.admin)

    def _add(self, **overrides):
        data = {
            'date': '2026-10-19', 'direction': 'expense', 'brand': 'shuttle',
            'description': 'Shell West Ryde', 'gross_amount': '88.00',
            'gst_code': 'gst', 'gst_amount': '8.00', 'category': 'fuel',
            'source': 'dir_card', 'is_tax_deductible': 'on',
        }
        data.update(overrides)
        return self.client.post(reverse('admin:accounting_transaction_add'), data, secure=True)

    def test_admin_save_records_contribution(self):
        from accounting.models import DirectorLoan, Transaction
        self.assertEqual(self._add().status_code, 302)
        tx = Transaction.objects.get()
        loan = DirectorLoan.objects.get(source_transaction=tx)
        self.assertEqual(loan.direction, 'contribution')
        self.assertEqual(loan.amount, Decimal('88.00'))
        self.assertEqual(DirectorLoan.current_balance(), Decimal('88.00'))

    def test_resave_updates_and_source_change_removes(self):
        from accounting.models import DirectorLoan, Transaction
        self._add()
        tx = Transaction.objects.get()
        tx.gross_amount = Decimal('90.00')
        DirectorLoan.sync_director_card_expense(tx)
        self.assertEqual(DirectorLoan.objects.get().amount, Decimal('90.00'))
        tx.source = 'manual'
        DirectorLoan.sync_director_card_expense(tx)
        self.assertFalse(DirectorLoan.objects.exists())

    def test_other_sources_create_no_loan(self):
        from accounting.models import DirectorLoan
        self._add(source='manual')
        self.assertFalse(DirectorLoan.objects.exists())

    def test_exclude_as_personal_drops_contribution(self):
        from accounting.models import DirectorLoan, Transaction
        self._add()
        tx = Transaction.objects.get()
        self.client.post(reverse('admin:accounting_transaction_changelist'), {
            'action': 'exclude_as_personal', '_selected_action': [tx.pk],
        }, secure=True)
        self.assertFalse(DirectorLoan.objects.exists())

    def test_category_help_lists_known_categories(self):
        resp = self.client.get(reverse('admin:accounting_transaction_add'), secure=True)
        self.assertContains(resp, '기존 카테고리')
        self.assertContains(resp, 'vehicle_maintenance')
        self.assertContains(resp, 'subcontract')


# ---------------------------------------------------------------------------
# Quick rebook → return leg
# ---------------------------------------------------------------------------

class QuickRebookReturnTripTests(TestCase):

    def setUp(self):
        cache.clear()
        self.pickup_date = datetime.date.today() + timedelta(days=10)
        self.return_date = datetime.date.today() + timedelta(days=17)

    def _rebook(self, direction):
        previous = Post.objects.create(
            name='Rae Turner', email='rae@example.com', contact='0400000000',
            no_of_passenger='2', price='100', direction='Drop off to Intl Airport',
            suburb='Ryde', pickup_date=datetime.date.today() - timedelta(days=30),
            return_pickup_time='x',
            notice='===RETURN=== (Total Price: $200) | old staff note',
        )
        return self.client.post(reverse('basecamp:quick_rebook_confirm'), {
            'email': 'rae@example.com', 'previous_id': previous.pk,
            'pickup_date': self.pickup_date.isoformat(), 'pickup_time': '10:00',
            'flight_number': 'QF1', 'contact': '0400000000', 'no_of_passenger': '2',
            'direction': direction, 'suburb': 'Ryde',
            'trip_type': 'airport', 'has_return': 'on',
            'return_pickup_date': self.return_date.isoformat(), 'return_pickup_time': '12:00',
            'return_flight_number': 'QF2',
        })

    def test_rebooking_a_return_leg_still_creates_the_return(self):
        """지난 예약이 왕복이면 notice 에 ===RETURN=== 이 남아 있다. 이 문구가 새 예약으로
        넘어오면 handle_return_trip 이 이미 처리된 건으로 보고 리턴을 만들지 않는다."""
        response = self._rebook('Drop off to Intl Airport')

        self.assertEqual(response.status_code, 200)
        outbound = Post.objects.get(pickup_date=self.pickup_date)
        return_leg = Post.objects.get(pickup_date=self.return_date)
        self.assertEqual(float(outbound.price), 100.0)
        self.assertEqual(float(return_leg.price), 100.0)
        self.assertEqual(return_leg.return_pickup_time, 'x')
        self.assertNotIn('old staff note', outbound.notice)
        self.assertNotIn('old staff note', return_leg.notice)

    def test_return_leg_direction_is_the_reverse_of_the_outbound(self):
        for outbound, expected in (
            ('Drop off to Intl Airport', 'Pickup from Intl Airport'),
            ('Drop off to Domestic Airport', 'Pickup from Domestic Airport'),
            ('Pickup from Intl Airport', 'Drop off to Intl Airport'),
            ('Pickup from Domestic Airport', 'Drop off to Domestic Airport'),
        ):
            with self.subTest(outbound=outbound):
                Post.objects.all().delete()
                cache.clear()
                self._rebook(outbound)
                self.assertEqual(Post.objects.get(pickup_date=self.return_date).direction, expected)


class ReturnTripDetailNoticeTests(TestCase):

    def setUp(self):
        cache.clear()
        self.pickup_date = datetime.date.today() + timedelta(days=10)
        self.return_date = datetime.date.today() + timedelta(days=17)
        Post.objects.create(
            name='Rae Turner', email='rae@example.com', contact='0400000000',
            no_of_passenger='2', price='100', direction='Drop off to Intl Airport',
            suburb='Ryde', pickup_date=datetime.date.today() - timedelta(days=30),
            return_pickup_time='x',
            notice='vip client | ===RETURN=== (Total Price: $200) | Total Paid: $200',
        )

    def _post(self, **extra):
        return self.client.post(reverse('basecamp:return_trip_detail'), {
            'email': 'rae@example.com', 'price': '200',
            'pickup_date': self.pickup_date.isoformat(), 'pickup_time': '10:00',
            'direction': 'Drop off to Intl Airport',
            'return_pickup_date': self.return_date.isoformat(), 'return_pickup_time': '12:00',
            'return_direction': 'Pickup from Intl Airport',
            **extra,
        })

    def test_old_return_marker_does_not_block_the_new_return_leg(self):
        self._post()

        outbound = Post.objects.get(pickup_date=self.pickup_date)
        return_leg = Post.objects.get(pickup_date=self.return_date)
        self.assertEqual(float(outbound.price), 100.0)
        self.assertEqual(float(return_leg.price), 100.0)

    def test_only_the_typed_notice_is_saved(self):
        self._post(notice='child seat')

        outbound = Post.objects.get(pickup_date=self.pickup_date)
        return_leg = Post.objects.get(pickup_date=self.return_date)
        self.assertEqual(outbound.notice, 'child seat | ===RETURN=== (Total Price: $200)')
        self.assertEqual(return_leg.notice, outbound.notice)


# ---------------------------------------------------------------------------
# /paypal_ipn/ — receiver check, final-status filter, duplicate guard
# ---------------------------------------------------------------------------
from django.db import IntegrityError


@override_settings(PAYPAL_RECEIVER_EMAILS=['ours@example.com', 'second@example.com'])
@patch('basecamp.views.payments._record_paypal_fee')
@patch('basecamp.views.payments.paypal_ipn_error_email')
@patch('basecamp.views.payments.requests.post')
class PaypalIpnViewTests(TestCase):

    def _post(self, **overrides):
        data = {
            'item_name': 'Jane', 'payer_email': 'jane@example.com', 'mc_gross': '102.00',
            'mc_fee': '2.50', 'txn_id': 'TXN-A', 'payment_status': 'Completed',
            'txn_type': 'express_checkout', 'receiver_email': 'ours@example.com',
        }
        data.update(overrides)
        with patch('blog.signals.notify_user_payment_paypal'):
            return self.client.post('/paypal_ipn/', data, secure=True)

    def _verified(self, post):
        post.return_value = MagicMock(status_code=200, text='VERIFIED')

    def test_completed_payment_to_our_account_is_recorded(self, post, err, fee):
        self._verified(post)
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(PaypalPayment.objects.get().txn_id, 'TXN-A')

    def test_receiver_match_is_case_insensitive_and_allows_extra_accounts(self, post, err, fee):
        self._verified(post)
        self._post(receiver_email='OURS@Example.com')
        self._post(txn_id='TXN-B', receiver_email='second@example.com')
        self.assertEqual(PaypalPayment.objects.count(), 2)

    def test_foreign_receiver_is_discarded(self, post, err, fee):
        self._verified(post)
        self.assertEqual(self._post(receiver_email='stranger@example.com').status_code, 200)
        self.assertFalse(PaypalPayment.objects.exists())
        fee.assert_not_called()
        self.assertIn('Wrong Receiver', err.call_args[0][0])

    def test_missing_receiver_is_discarded(self, post, err, fee):
        self._verified(post)
        self._post(receiver_email='')
        self.assertFalse(PaypalPayment.objects.exists())

    def test_unverified_ipn_is_discarded_before_receiver_check(self, post, err, fee):
        post.return_value = MagicMock(status_code=200, text='INVALID')
        self._post()
        self.assertFalse(PaypalPayment.objects.exists())

    def test_pending_is_not_recorded_and_later_completed_is(self, post, err, fee):
        self._verified(post)
        self._post(payment_status='Pending', pending_reason='echeck')
        self.assertFalse(PaypalPayment.objects.exists())
        fee.assert_not_called()
        err.assert_called_once()
        self._post(payment_status='Completed')
        self.assertEqual(PaypalPayment.objects.get().payment_status, 'Completed')

    def test_denied_after_pending_is_dropped_silently(self, post, err, fee):
        self._verified(post)
        self._post(payment_status='Denied')
        self.assertFalse(PaypalPayment.objects.exists())
        err.assert_not_called()

    def test_refund_reversal_and_cancelled_reversal_are_recorded(self, post, err, fee):
        self._verified(post)
        self._post(txn_id='R1', payment_status='Refunded', mc_gross='-50.00', parent_txn_id='TXN-A')
        self._post(txn_id='R2', payment_status='Reversed', mc_gross='-50.00', parent_txn_id='TXN-A')
        self._post(txn_id='R3', payment_status='Canceled_Reversal', mc_gross='50.00', parent_txn_id='TXN-A')
        self.assertEqual(PaypalPayment.objects.count(), 3)

    def test_case_notification_without_status_is_recorded_once(self, post, err, fee):
        self._verified(post)
        self._post(payment_status='', txn_type='new_case', case_id='PP-R-1', case_type='dispute')
        self._post(payment_status='', txn_type='new_case', case_id='PP-R-1', case_type='dispute')
        self.assertEqual(PaypalPayment.objects.get().amount, 0)

    def test_retried_ipn_is_recorded_once(self, post, err, fee):
        self._verified(post)
        self._post()
        self._post()
        self.assertEqual(PaypalPayment.objects.count(), 1)

    def test_concurrent_duplicate_losing_the_insert_race_returns_200(self, post, err, fee):
        # Both deliveries passed the exists() check; the DB constraint stops the second.
        self._verified(post)
        with patch.object(PaypalPayment, 'save', side_effect=IntegrityError('dup')):
            resp = self._post()
        self.assertEqual(resp.status_code, 200)
        err.assert_not_called()
        fee.assert_not_called()

    def test_reversal_and_cancel_sharing_a_case_id_are_both_recorded_with_amounts(self, post, err, fee):
        self._verified(post)
        self._post(payment_status='', txn_type='new_case', case_id='PP-R-2', mc_gross='50.00')
        self._post(txn_id='RV1', payment_status='Reversed', mc_gross='-50.00', case_id='PP-R-2')
        self._post(txn_id='RV2', payment_status='Canceled_Reversal', mc_gross='50.00', case_id='PP-R-2')
        amounts = dict(PaypalPayment.objects.values_list('payment_status', 'amount'))
        self.assertEqual(amounts, {'': 0, 'Reversed': Decimal('-50.00'),
                                   'Canceled_Reversal': Decimal('50.00')})

    def test_db_rejects_duplicate_txn_id(self, post, err, fee):
        PaypalPayment.objects.create(txn_id='DUP', amount=1)
        with self.assertRaises(IntegrityError):
            PaypalPayment.objects.create(txn_id='DUP', amount=1)

    def test_db_allows_case_row_sharing_original_txn_id(self, post, err, fee):
        PaypalPayment.objects.create(txn_id='ORIG', amount=10)
        PaypalPayment.objects.create(txn_id='ORIG', amount=0, case_id='PP-R-9')
        self.assertEqual(PaypalPayment.objects.filter(txn_id='ORIG').count(), 2)


# ---------------------------------------------------------------------------
# /stripe_webhook/ — only paid Checkout sessions are recorded
# ---------------------------------------------------------------------------
from types import SimpleNamespace as _NS


@patch('basecamp.views.payments.stripe_payment_error_email')
@patch('basecamp.views.payments.handle_checkout_session_completed')
@patch('basecamp.views.payments.stripe.Webhook.construct_event')
class StripeWebhookPaidOnlyTests(TestCase):

    def _send(self, construct, event_type, payment_status):
        session = _NS(id='cs_1', payment_status=payment_status, amount_total=10000,
                      customer_details=_NS(name='Jane', email='jane@example.com'))
        construct.return_value = _NS(type=event_type, data=_NS(object=session))
        return self.client.post('/stripe_webhook/', b'{}', content_type='application/json',
                                HTTP_STRIPE_SIGNATURE='t=1,v1=x', secure=True)

    def test_paid_completed_session_is_recorded(self, construct, handle, err):
        self.assertEqual(self._send(construct, 'checkout.session.completed', 'paid').status_code, 200)
        handle.assert_called_once()
        err.assert_not_called()

    def test_unpaid_completed_session_is_not_recorded(self, construct, handle, err):
        self.assertEqual(self._send(construct, 'checkout.session.completed', 'unpaid').status_code, 200)
        handle.assert_not_called()
        err.assert_called_once()

    def test_async_payment_succeeded_is_recorded(self, construct, handle, err):
        self._send(construct, 'checkout.session.async_payment_succeeded', 'paid')
        handle.assert_called_once()

    def test_async_payment_failed_is_not_recorded(self, construct, handle, err):
        self._send(construct, 'checkout.session.async_payment_failed', 'unpaid')
        handle.assert_not_called()


class ArrivalGuideEmailTests(TestCase):
    """컨펌 메일이 나갈 때 비행기 도착 구간(편도·왕복 리턴 편)이 있으면 Arrival Guide 메일도 나간다."""

    def setUp(self):
        self.region = make_region()
        self.region.arrival_guide = (
            "1. Check your email - Open the reminder email.\r\n\r\n"
            "2. Call or text your driver - Once you have your luggage.\r\n"
        )
        self.region.save()

    def make_post(self, **kwargs):
        fields = dict(
            name='Flyer', email='flyer@example.com', contact='0412345678',
            no_of_passenger='2', price='TBA', region=self.region,
            pickup_date=datetime.date.today() + timedelta(days=3), pickup_time='10:00',
            direction='Drop off to Domestic Airport',
        )
        fields.update(kwargs)
        return Post.objects.create(**fields)

    def test_single_arrival_has_leg(self):
        from utils.post_helper import arrival_legs
        post = self.make_post(direction='Pickup from Intl Airport', flight_number='QF1')
        legs = arrival_legs(post)
        self.assertEqual(len(legs), 1)
        self.assertEqual(legs[0]['flight_number'], 'QF1')

    def test_departure_only_has_no_leg(self):
        from utils.post_helper import arrival_legs
        self.assertEqual(arrival_legs(self.make_post()), [])

    def test_return_trip_arrival_detected(self):
        from utils.post_helper import arrival_legs
        post = self.make_post(
            return_direction='Pickup from Domestic Airport',
            return_pickup_date=datetime.date.today() + timedelta(days=10),
            return_pickup_time='18:00', return_flight_number='VA900',
        )
        legs = arrival_legs(post)
        self.assertEqual([l['flight_number'] for l in legs], ['VA900'])

    def test_return_direction_blank_is_reversed(self):
        from utils.post_helper import arrival_legs
        post = self.make_post(
            return_pickup_date=datetime.date.today() + timedelta(days=10),
            return_pickup_time='18:00',
        )
        self.assertEqual(len(arrival_legs(post)), 1)

    def test_split_return_row_does_not_double_count(self):
        from utils.post_helper import arrival_legs
        post = self.make_post(direction='Pickup from Intl Airport', return_pickup_time='x',
                              return_pickup_date=datetime.date.today())
        self.assertEqual(len(arrival_legs(post)), 1)

    def test_email_contains_region_steps(self):
        from utils.post_helper import send_arrival_guide_email
        post = self.make_post(direction='Pickup from Intl Airport', flight_number='QF1')
        mail.outbox = []
        self.assertTrue(send_arrival_guide_email(post))
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn('flyer@example.com', msg.to)
        html = msg.alternatives[0][0]
        self.assertIn('Check your email', html)
        self.assertIn('Once you have your luggage', html)
        self.assertIn('QF1', html)
        self.assertIn('after your flight lands', html)
        self.assertNotIn('meeting-point', html)
        self.assertNotIn('arrival-guide', html)

    def test_no_email_for_departure_cancelled_or_past(self):
        from utils.post_helper import send_arrival_guide_email
        mail.outbox = []
        self.assertFalse(send_arrival_guide_email(self.make_post()))
        self.assertFalse(send_arrival_guide_email(
            self.make_post(direction='Pickup from Intl Airport', cancelled=True)))
        self.assertFalse(send_arrival_guide_email(
            self.make_post(direction='Pickup from Intl Airport',
                           pickup_date=datetime.date.today() - timedelta(days=1))))
        self.assertEqual(mail.outbox, [])

    @patch('blog.tasks.send_arrival_guide_email_task.apply_async')
    @patch('blog.tasks.send_post_confirmation_email')
    def test_confirmation_task_queues_guide_only_for_arrivals(self, confirm, guide):
        from blog.tasks import send_post_confirmation_email_task
        arrival = self.make_post(direction='Pickup from Intl Airport')
        departure = self.make_post()
        send_post_confirmation_email_task(arrival.pk)
        send_post_confirmation_email_task(departure.pk)
        send_post_confirmation_email_task(arrival.pk)  # 이미 sent_email — 둘 다 안 나감
        self.assertEqual(confirm.call_count, 2)
        guide.assert_called_once_with(args=[arrival.pk], countdown=60)


class QuickRebookChildSeatTests(TestCase):
    """Quick Rebook 도 다른 예약 폼처럼 Baby/Booster 카시트를 고를 수 있다.
    지난 예약 값이 먼저 채워지고, 고객이 바꾸면 바꾼 값으로 저장된다."""

    def setUp(self):
        cache.clear()
        self.pickup_date = datetime.date.today() + timedelta(days=10)
        self.previous = Post.objects.create(
            name='Seat Parent', email='seats@example.com', contact='0400000000',
            no_of_passenger='3', no_of_baggage='L2, S1, Baby1, Booster1, Pram1',
            special_items={'baby': 1, 'pram': 1}, price='100',
            direction='Drop off to Intl Airport', suburb='Ryde',
            pickup_date=datetime.date.today() - timedelta(days=30),
        )

    def test_step2_prefills_previous_luggage_and_seats(self):
        response = self.client.post(reverse('basecamp:quick_rebook_step1'), {
            'email': 'seats@example.com', 'pickup_date': self.pickup_date.isoformat(),
            'pickup_time': '10:00', 'no_of_passenger': '3',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['no_of_baggage'], 'L2, S1, Pram1')
        self.assertEqual(response.context['baby_seats'], 1)
        self.assertEqual(response.context['booster_seats'], 1)
        self.assertContains(response, 'name="baggage_baby"')
        self.assertContains(response, 'name="baggage_booster"')

    def _confirm(self, **overrides):
        data = {
            'email': 'seats@example.com', 'previous_id': self.previous.pk,
            'pickup_date': self.pickup_date.isoformat(), 'pickup_time': '10:00',
            'flight_number': 'QF1', 'contact': '0400000000', 'no_of_passenger': '3',
            'direction': 'Drop off to Intl Airport', 'suburb': 'Ryde', 'trip_type': 'airport',
            'no_of_baggage': 'L2, S1, Pram1', 'baggage_baby': '1', 'baggage_booster': '1',
        }
        data.update(overrides)
        self.client.post(reverse('basecamp:quick_rebook_confirm'), data)
        return Post.objects.get(pickup_date=self.pickup_date)

    def test_unchanged_seats_are_kept(self):
        post = self._confirm()
        self.assertEqual(post.no_of_baggage, 'L2, S1, Baby1, Booster1, Pram1')
        self.assertEqual(post.special_items, {'baby': 1, 'booster': 1, 'pram': 1})

    def test_changed_seats_are_saved(self):
        post = self._confirm(baggage_baby='2', baggage_booster='0')
        self.assertEqual(post.no_of_baggage, 'L2, S1, Baby2, Pram1')
        self.assertEqual(post.special_items, {'baby': 2, 'pram': 1})


class ChildSeatSplitJoinTests(TestCase):

    def test_split_reads_seats_from_baggage_string(self):
        from basecamp.modules.baggage_utils import split_child_seats
        self.assertEqual(split_child_seats('L8, M8, S4, Baby3, Booster1, Pram1', {}),
                         ('L8, M8, S4, Pram1', 3, 1))

    def test_split_falls_back_to_special_items(self):
        from basecamp.modules.baggage_utils import split_child_seats
        self.assertEqual(split_child_seats('4 bags', {'booster': 2}), ('4 bags', 0, 2))
        self.assertEqual(split_child_seats(None, None), ('', 0, 0))

    def test_join_puts_seats_after_bag_sizes(self):
        from basecamp.modules.baggage_utils import join_child_seats
        self.assertEqual(join_child_seats('L1, M1, Surfboard1', 1, 2), 'L1, M1, Baby1, Booster2, Surfboard1')
        self.assertEqual(join_child_seats('2 bags, golf clubs', 1, 0), '2 bags, golf clubs, Baby1')
        self.assertEqual(join_child_seats('L1, Baby5', 0, 0), 'L1')
        self.assertEqual(join_child_seats('', 0, 1), 'Booster1')


class ChildAgesMessageTests(TestCase):
    """카시트를 고르고 아이 나이를 적으면 message 맨 앞에 'Child age: ...' 줄이 붙는다."""

    def _msg(self, message, **post):
        from django.test import RequestFactory
        from basecamp.modules.baggage_utils import message_with_child_ages
        return message_with_child_ages(RequestFactory().post('/', post), message)

    def test_prefixes_ages_when_a_seat_is_selected(self):
        self.assertEqual(self._msg('Late flight', baggage_baby='1', child_ages='1, 4'),
                         'Child age: 1, 4\nLate flight')
        self.assertEqual(self._msg('', baggage_booster='2', child_ages=' 5   and 7 '),
                         'Child age: 5 and 7')

    def test_ignored_without_seats_or_ages(self):
        self.assertEqual(self._msg('Hi', baggage_baby='0', child_ages='3'), 'Hi')
        self.assertEqual(self._msg('Hi', baggage_baby='1', child_ages='  '), 'Hi')

    def test_length_is_capped(self):
        self.assertEqual(self._msg('', baggage_baby='1', child_ages='9' * 80), 'Child age: ' + '9' * 50)

    def test_quick_rebook_saves_child_ages_in_message(self):
        cache.clear()
        pickup_date = datetime.date.today() + timedelta(days=10)
        previous = Post.objects.create(
            name='Age Parent', email='ages@example.com', contact='0400000000',
            no_of_passenger='2', no_of_baggage='L1', price='100',
            direction='Drop off to Intl Airport', suburb='Ryde',
            pickup_date=datetime.date.today() - timedelta(days=30),
        )
        self.client.post(reverse('basecamp:quick_rebook_confirm'), {
            'email': 'ages@example.com', 'previous_id': previous.pk,
            'pickup_date': pickup_date.isoformat(), 'pickup_time': '10:00',
            'contact': '0400000000', 'no_of_passenger': '2',
            'direction': 'Drop off to Intl Airport', 'suburb': 'Ryde', 'trip_type': 'airport',
            'no_of_baggage': 'L1', 'baggage_baby': '1', 'baggage_booster': '0',
            'child_ages': '1', 'message': 'Gate 3 please',
        })
        post = Post.objects.get(pickup_date=pickup_date)
        self.assertEqual(post.message, 'Child age: 1\nGate 3 please')
        self.assertEqual(post.no_of_baggage, 'L1, Baby1')

    def test_quick_rebook_does_not_copy_pickup_point(self):
        from regions.models import Airport, Country, Terminal, TerminalPickupPoint
        cache.clear()
        country, _ = Country.objects.get_or_create(name='Australia')
        airport = Airport.objects.create(country=country, city='Sydney', code='SYX', name='Sydney Test')
        terminal = Terminal.objects.create(airport=airport, name='T3 Qantas Domestic',
                                           type=Terminal.TerminalType.DOMESTIC)
        accessible = TerminalPickupPoint.objects.create(terminal=terminal, name='Accessible Pickup')
        pickup_date = datetime.date.today() + timedelta(days=10)
        previous = Post.objects.create(
            name='Point Rebook', email='point@example.com', contact='0400000000',
            no_of_passenger='2', no_of_baggage='L1', price='100',
            direction='Pickup from Domestic Airport', suburb='Ryde',
            pickup_date=datetime.date.today() - timedelta(days=30),
            terminal_pickup_point=accessible,
        )
        self.client.post(reverse('basecamp:quick_rebook_confirm'), {
            'email': 'point@example.com', 'previous_id': previous.pk,
            'pickup_date': pickup_date.isoformat(), 'pickup_time': '10:00',
            'contact': '0400000000', 'no_of_passenger': '2',
            'direction': 'Pickup from Domestic Airport', 'suburb': 'Ryde', 'trip_type': 'airport',
            'no_of_baggage': 'L1',
        })
        post = Post.objects.get(pickup_date=pickup_date)
        self.assertIsNone(post.terminal_pickup_point)


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class DuplicateRoundTripPaymentTests(TestCase):
    """A round trip booked twice (Isaac Choi 2026-11-26): the payment fills the
    newer booking's two legs, and the duplicate is flagged on Telegram."""

    def _round_trip(self, pickup_time='11:10'):
        today = datetime.date.today()
        return Post.objects.create(
            name='Isaac Choi', email='isaac@example.com', no_of_passenger='8',
            direction='Pickup from Domestic Airport', suburb='Overseas Cruise Terminal',
            pickup_date=today + timedelta(days=5), pickup_time=pickup_time,
            return_direction='Drop off to Domestic Airport',
            return_pickup_date=today + timedelta(days=14), return_pickup_time='08:00',
            price='240',
        )

    def _legs(self, outbound):
        ret = Post.objects.get(return_pickup_time='x', pk__gt=outbound.pk,
                               pickup_date=outbound.return_pickup_date,
                               email=outbound.email, created__gte=outbound.created)
        return Post.objects.get(pk=outbound.pk), ret

    def _pay(self, amount='240.00'):
        from blog.tasks import notify_user_payment_stripe
        payment = StripePayment.objects.create(
            name='Isaac Choi', email='isaac@example.com', amount=Decimal(amount),
            payment_intent_id=f'pi_{Post.objects.count()}_{amount}',
        )
        with patch('blog.tasks.send_post_confirmation_email_task'), \
                patch('blog.blog_utils.send_telegram_sync') as tg, \
                patch('blog.blog_utils.render_email_template', return_value=''), \
                patch('blog.blog_utils.send_html_email'):
            notify_user_payment_stripe(payment.pk)
        return tg

    @staticmethod
    def _dup_alerts(tg):
        return [c[0][0] for c in tg.call_args_list if 'duplicate' in c[0][0]]

    def test_single_round_trip_fills_both_legs(self, *mocks):
        out, ret = self._legs(self._round_trip())
        tg = self._pay()
        out.refresh_from_db(); ret.refresh_from_db()
        self.assertEqual(float(out.paid), 120.0)
        self.assertEqual(float(ret.paid), 120.0)
        self.assertFalse(self._dup_alerts(tg))

    def test_duplicate_round_trip_pays_newest_pair_and_alerts(self, *mocks):
        old_out, old_ret = self._legs(self._round_trip('11:10'))
        new_out, new_ret = self._legs(self._round_trip('11:30'))
        tg = self._pay()
        for p in (old_out, old_ret, new_out, new_ret):
            p.refresh_from_db()
        self.assertEqual(float(new_out.paid), 120.0)
        self.assertEqual(float(new_ret.paid), 120.0)
        self.assertFalse(old_out.paid)
        self.assertFalse(old_ret.paid)
        alerts = self._dup_alerts(tg)
        self.assertEqual(len(alerts), 1)
        text = alerts[0]
        self.assertIn(f'#{old_out.pk}', text)
        self.assertIn(f'#{old_ret.pk}', text)

    def test_pairing_picks_return_leg_created_with_its_outbound(self, *mocks):
        from blog.blog_utils import group_booking_legs
        old_out, old_ret = self._legs(self._round_trip('11:10'))
        new_out, new_ret = self._legs(self._round_trip('11:30'))
        units = group_booking_legs([old_out, new_out, old_ret, new_ret])
        pairs = sorted([sorted(p.pk for p in u) for u in units])
        self.assertEqual(pairs, sorted([[old_out.pk, old_ret.pk], [new_out.pk, new_ret.pk]]))

    def test_creating_a_duplicate_booking_alerts_telegram(self, *mocks):
        first = self._round_trip('11:10')
        with patch('blog.tasks.send_telegram_task.delay') as tg, \
                self.captureOnCommitCallbacks(execute=True):
            second = self._round_trip('11:30')
        tg.assert_called_once()
        text = tg.call_args[0][0]
        self.assertIn(f'#{first.pk}', text)
        self.assertIn(f'#{second.pk}', text)

    def test_first_booking_and_other_dates_do_not_alert(self, *mocks):
        with patch('blog.tasks.send_telegram_task.delay') as tg, \
                self.captureOnCommitCallbacks(execute=True):
            first = self._round_trip()
            Post.objects.create(
                name='Isaac Choi', email='isaac@example.com', no_of_passenger='2',
                pickup_date=first.pickup_date + timedelta(days=30), pickup_time='09:00', price='100',
            )
        tg.assert_not_called()

    def test_cancelled_duplicate_does_not_alert(self, *mocks):
        first = self._round_trip()
        Post.objects.filter(email='isaac@example.com').update(cancelled=True)
        with patch('blog.tasks.send_telegram_task.delay') as tg, \
                self.captureOnCommitCallbacks(execute=True):
            self._round_trip('11:30')
        tg.assert_not_called()


@patch('blog.bird_proxy.create_bird_mapping', return_value=True)
@patch('blog.bird_proxy.close_bird_mapping', return_value=True)
class FlatCommissionTests(TestCase):
    """Pascal and Dillon keep $10 a ride for the company (2026-11-27): the
    amount goes into commission_amount_override when they are assigned."""

    def setUp(self):
        self.flat = make_driver()
        self.other = make_driver(user=make_user('other_flat'))
        self.patcher = patch.dict('blog.models.booking.FLAT_COMMISSION_BY_DRIVER',
                                  {self.flat.pk: Decimal('10')}, clear=True)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _post(self, **kw):
        return Post.objects.create(name='Pax', email='p@x.com', no_of_passenger='1',
                                   price='150', driver_price='125', **kw)

    def test_filled_on_create_and_payout_reduced(self, *_):
        post = self._post(driver=self.flat)
        self.assertEqual(post.commission_amount_override, Decimal('10'))
        self.assertEqual(post.subcontractor_payout, Decimal('115.00'))

    def test_filled_when_assigned_later(self, *_):
        post = self._post()
        self.assertIsNone(post.commission_amount_override)
        post.driver = self.flat
        post.save(update_fields=['driver'])
        post.refresh_from_db()
        self.assertEqual(post.commission_amount_override, Decimal('10'))

    def test_dropped_when_moved_to_other_driver(self, *_):
        post = self._post(driver=self.flat)
        post.driver = self.other
        post.save()
        post.refresh_from_db()
        self.assertIsNone(post.commission_amount_override)
        self.assertEqual(post.subcontractor_payout, Decimal('125.00'))

    def test_hand_typed_amount_kept(self, *_):
        post = self._post(driver=self.flat, commission_amount_override=Decimal('0'))
        self.assertEqual(post.commission_amount_override, Decimal('0'))
        post.driver = self.other
        post.save()
        post.refresh_from_db()
        self.assertEqual(post.commission_amount_override, Decimal('0'))

    def test_other_drivers_untouched(self, *_):
        self.assertIsNone(self._post(driver=self.other).commission_amount_override)

    def test_driver_collected_cash_skipped(self, *_):
        post = self._post(driver=self.flat, driver_collected_cash=True)
        self.assertIsNone(post.commission_amount_override)
