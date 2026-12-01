"""
Tests for the regions app: models, views, and business logic.
"""
import datetime
from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.urls import reverse

from regions.models import Region, Country, Airport, Terminal, RegionSuburb, RequestLog
from basecamp.modules.date_utils import parse_date, parse_booking_dates
from basecamp.modules.view_helpers import is_duplicate_submission, get_customer_status
from blog.blog_utils import get_default_driver_for_region


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_region(slug='test-region', name='Test Region', is_active=True, is_coming_soon=False):
    return Region.objects.create(
        slug=slug,
        name=name,
        timezone='Australia/Sydney',
        phone='0200000000',
        is_active=is_active,
        is_coming_soon=is_coming_soon,
        arrival_guide='Step 1\nStep 2\nStep 3',
    )


def make_country(name='Testland'):
    return Country.objects.get_or_create(name=name)[0]


def make_airport(code='TST', city='Test City', country=None):
    if country is None:
        country = make_country()
    return Airport.objects.get_or_create(code=code, defaults={'city': city, 'country': country})[0]


FUTURE = (datetime.date.today() + datetime.timedelta(days=7)).strftime('%Y-%m-%d')
RETURN_FUTURE = (datetime.date.today() + datetime.timedelta(days=14)).strftime('%Y-%m-%d')
PAST = (datetime.date.today() - datetime.timedelta(days=1)).strftime('%Y-%m-%d')


# ---------------------------------------------------------------------------
# Model: Region
# ---------------------------------------------------------------------------

class RegionModelTests(TestCase):

    def test_create_and_str(self):
        region = make_region()
        self.assertEqual(str(region), 'Test Region')

    def test_is_active_default_true(self):
        r = Region.objects.create(slug='test-perth', name='Test Perth', timezone='Australia/Perth', phone='000')
        self.assertTrue(r.is_active)

    def test_is_coming_soon_default_false(self):
        r = make_region(slug='test-not-coming', name='Test Not Coming')
        self.assertFalse(r.is_coming_soon)

    def test_unique_slug(self):
        make_region(slug='test-dup-slug', name='Dup Test City')
        with self.assertRaises(Exception):
            make_region(slug='test-dup-slug', name='Dup Test City 2')

    def test_ordering_by_name(self):
        make_region(slug='zoo', name='Zzz City')
        make_region(slug='aaa', name='Aaa City')
        names = list(Region.objects.values_list('name', flat=True))
        self.assertEqual(names, sorted(names))


# ---------------------------------------------------------------------------
# Model: Country
# ---------------------------------------------------------------------------

class CountryModelTests(TestCase):

    def test_create_and_str(self):
        c = Country.objects.create(name='New Zealand')
        self.assertEqual(str(c), 'New Zealand')

    def test_unique_name(self):
        Country.objects.create(name='Unique Country')
        with self.assertRaises(Exception):
            Country.objects.create(name='Unique Country')


# ---------------------------------------------------------------------------
# Model: Airport
# ---------------------------------------------------------------------------

class AirportModelTests(TestCase):

    def test_create_and_str(self):
        airport = make_airport()
        self.assertIn('TST', str(airport))
        self.assertIn('Test City', str(airport))

    def test_unique_code(self):
        make_airport(code='T99', city='Test 99')
        with self.assertRaises(Exception):
            Airport.objects.create(code='T99', city='Test 99 dup', country=make_country())

    def test_ordering_by_code(self):
        make_airport(code='ZZZ', city='Z City')
        make_airport(code='AAA', city='A City')
        codes = list(Airport.objects.values_list('code', flat=True))
        self.assertEqual(codes, sorted(codes))


# ---------------------------------------------------------------------------
# Model: Terminal
# ---------------------------------------------------------------------------

class TerminalModelTests(TestCase):

    def setUp(self):
        self.airport = make_airport()

    def test_create_terminal(self):
        t = Terminal.objects.create(
            airport=self.airport,
            name='T1',
            type=Terminal.TerminalType.INTL,
        )
        self.assertIn('TST', str(t))
        self.assertIn('T1', str(t))

    def test_unique_together(self):
        Terminal.objects.create(airport=self.airport, name='T1', type=Terminal.TerminalType.INTL)
        with self.assertRaises(Exception):
            Terminal.objects.create(airport=self.airport, name='T1', type=Terminal.TerminalType.INTL)

    def test_different_type_allowed(self):
        Terminal.objects.create(airport=self.airport, name='T1', type=Terminal.TerminalType.INTL)
        t2 = Terminal.objects.create(airport=self.airport, name='T1', type=Terminal.TerminalType.DOMESTIC)
        self.assertEqual(t2.type, 'domestic')

    def test_get_type_display(self):
        t = Terminal.objects.create(airport=self.airport, name='T2', type=Terminal.TerminalType.INTL)
        self.assertEqual(t.get_type_display(), 'International')


# ---------------------------------------------------------------------------
# Model: RegionSuburb
# ---------------------------------------------------------------------------

class RegionSuburbModelTests(TestCase):

    def setUp(self):
        self.region = make_region()

    def test_create_suburb(self):
        s = RegionSuburb.objects.create(
            region=self.region,
            name='Parramatta',
            slug='parramatta',
            price=65.00,
            zone='Zone 2',
        )
        self.assertEqual(str(s), 'Test Region — Parramatta')

    def test_unique_together_region_slug(self):
        RegionSuburb.objects.create(region=self.region, name='CBD', slug='cbd', price=50, zone='Z1')
        with self.assertRaises(Exception):
            RegionSuburb.objects.create(region=self.region, name='CBD2', slug='cbd', price=60, zone='Z1')

    def test_same_slug_different_regions(self):
        region2 = make_region(slug='test-region-2', name='Test Region 2')
        RegionSuburb.objects.create(region=self.region, name='CBD', slug='cbd', price=50, zone='Z1')
        s2 = RegionSuburb.objects.create(region=region2, name='CBD', slug='cbd', price=45, zone='Z1')
        self.assertEqual(s2.region.name, 'Test Region 2')

    def test_is_active_default_true(self):
        s = RegionSuburb.objects.create(region=self.region, name='Hills', slug='hills', price=80, zone='Z3')
        self.assertTrue(s.is_active)

    def test_featured_defaults(self):
        s = RegionSuburb.objects.create(region=self.region, name='Ryde', slug='ryde', price=70, zone='Z2')
        self.assertFalse(s.is_featured)
        self.assertEqual(s.featured_order, 999)


# ---------------------------------------------------------------------------
# Model: RequestLog
# ---------------------------------------------------------------------------

class RequestLogModelTests(TestCase):

    def test_create_request_log(self):
        region = make_region()
        log = RequestLog.objects.create(
            region=region,
            path='/sydney/booking/',
            ip='1.2.3.4',
            user_agent='Mozilla/5.0',
        )
        self.assertEqual(log.ip, '1.2.3.4')
        self.assertEqual(log.region.slug, 'test-region')

    def test_ordering_newest_first(self):
        region = make_region()
        l1 = RequestLog.objects.create(region=region, path='/a/', ip='1.1.1.1')
        l2 = RequestLog.objects.create(region=region, path='/b/', ip='2.2.2.2')
        qs = list(RequestLog.objects.all())
        self.assertEqual(qs[0].pk, l2.pk)


# ---------------------------------------------------------------------------
# View: region_home
# ---------------------------------------------------------------------------

# Test regions have no hero image, so it can't be in a production manifest.
@override_settings(STORAGES={
    **settings.STORAGES,
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class RegionHomeViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.region = make_region(slug='test-home', name='Test Home City')

    def test_active_region_returns_200(self):
        url = reverse('regions:home', kwargs={'region_slug': 'test-home'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'regions/pages/home.html')

    def test_inactive_region_returns_404(self):
        make_region(slug='test-inactive', name='Inactive City', is_active=False)
        url = reverse('regions:home', kwargs={'region_slug': 'test-inactive'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 404)

    def test_coming_soon_renders_coming_soon_template(self):
        make_region(slug='test-coming', name='Coming City', is_coming_soon=True)
        url = reverse('regions:home', kwargs={'region_slug': 'test-coming'})
        response = self.client.get(url, secure=True)
        self.assertTemplateUsed(response, 'regions/pages/coming_soon.html')

    def test_context_contains_region(self):
        url = reverse('regions:home', kwargs={'region_slug': 'test-home'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.context['region'].slug, 'test-home')

    def test_featured_suburbs_limited_to_seven(self):
        for i in range(10):
            RegionSuburb.objects.create(
                region=self.region,
                name=f'Suburb {i}',
                slug=f'suburb-{i}',
                price=50 + i,
                zone='Z1',
                is_active=True,
                is_featured=True,
                featured_order=i,
            )
        url = reverse('regions:home', kwargs={'region_slug': 'test-home'})
        response = self.client.get(url, secure=True)
        self.assertLessEqual(len(response.context['featured_suburbs']), 7)



# ---------------------------------------------------------------------------
# View: region_confirmation
# ---------------------------------------------------------------------------

class RegionConfirmationViewTests(TestCase):

    def test_confirmation_page_returns_200(self):
        make_region(slug='test-conf', name='Conf City')
        url = reverse('regions:confirmation', kwargs={'region_slug': 'test-conf'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'regions/booking/confirmation.html')


# ---------------------------------------------------------------------------
# View: region_meeting_point
# ---------------------------------------------------------------------------

class RegionMeetingPointViewTests(TestCase):

    def test_meeting_point_returns_200(self):
        make_region(slug='test-mp', name='Meeting Point City')
        url = reverse('regions:region_meeting_point', kwargs={'region_slug': 'test-mp'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'regions/pages/meeting_point.html')

    def test_terminals_in_context(self):
        # Terminals come from the region's airports (Terminal model), not terminal_info.
        region = make_region(slug='test-mp-terms', name='Terminal City')
        airport = make_airport(code='TMP')
        region.airports.add(airport)
        Terminal.objects.create(airport=airport, name='T1', type=Terminal.TerminalType.INTL)
        url = reverse('regions:region_meeting_point', kwargs={'region_slug': 'test-mp-terms'})
        response = self.client.get(url, secure=True)
        self.assertEqual(len(response.context['terminals']), 1)


# ---------------------------------------------------------------------------
# View: region_arrival_guide
# ---------------------------------------------------------------------------

class RegionArrivalGuideViewTests(TestCase):

    def test_arrival_guide_steps_parsed(self):
        region = make_region(slug='test-ag', name='Arrival Guide City')
        url = reverse('regions:arrival_guide', kwargs={'region_slug': 'test-ag'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['steps'], ['Step 1', 'Step 2', 'Step 3'])

    def test_empty_arrival_guide_gives_no_steps(self):
        r = make_region(slug='test-ag-empty', name='Arrival Guide Empty')
        r.arrival_guide = ''
        r.save()
        url = reverse('regions:arrival_guide', kwargs={'region_slug': 'test-ag-empty'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.context['steps'], [])


# ---------------------------------------------------------------------------
# View: airport_shuttle_suburb
# ---------------------------------------------------------------------------

class AirportShuttleSuburbViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.region = make_region(slug='test-suburb-region', name='Suburb Test City')
        self.suburb = RegionSuburb.objects.create(
            region=self.region,
            name='Chatswood',
            slug='chatswood',
            price=75.00,
            zone='North',
            is_active=True,
        )

    def test_valid_suburb_returns_200(self):
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': 'chatswood'
        })
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'regions/pages/airport_shuttle_suburb.html')

    def test_invalid_suburb_returns_404(self):
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': 'nonexistent'
        })
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 404)

    def test_context_contains_suburb(self):
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': 'chatswood'
        })
        response = self.client.get(url, secure=True)
        self.assertEqual(response.context['suburb'].slug, 'chatswood')

    def test_zone_suburbs_excludes_current(self):
        RegionSuburb.objects.create(
            region=self.region, name='Artarmon', slug='artarmon',
            price=70, zone='North', is_active=True
        )
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': 'chatswood'
        })
        response = self.client.get(url, secure=True)
        zone_slugs = [s.slug for s in response.context['zone_suburbs']]
        self.assertNotIn('chatswood', zone_slugs)
        self.assertIn('artarmon', zone_slugs)

    def _rule(self):
        from django.core.cache import cache
        from regions.models import PricingRule
        cache.delete(f'pricing_rule_{self.region.id}')
        return PricingRule.objects.create(
            region=self.region,
            peak_windows=[
                {'type': 'night', 'start': 22, 'end': 23, 'surcharge_rate': 0.15},
                {'type': 'night', 'start': 0, 'end': 3, 'surcharge_rate': 0.15},
                {'type': 'peak', 'start': 7, 'end': 8, 'surcharge_rate': 0.1},
            ],
        )

    def _get(self, slug='chatswood'):
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': slug
        })
        return self.client.get(url, secure=True)

    def test_from_price_is_the_admin_price(self):
        # 견적은 수동이라 admin 의 price 가 실제 시작 가격 — 가격 규칙(40km → $140)이 있어도 $75
        self._rule()
        RegionSuburb.objects.filter(pk=self.suburb.pk).update(distance_km=40)
        response = self._get()
        html = response.content.decode()
        self.assertIn('$75', html)
        self.assertNotIn('$140', html)
        self.assertEqual(response.context['price_table'], [])

    def test_route_facts_shown_when_filled(self):
        self._rule()
        RegionSuburb.objects.filter(pk=self.suburb.pk).update(
            distance_km=40, drive_minutes=38, drive_minutes_peak=55, route_summary='M1 and Southern Cross Drive')
        html = self._get().content.decode()
        self.assertIn('around 38 minutes outside peak hours', html)
        self.assertIn('closer to 55 minutes', html)
        self.assertNotIn('M1 and Southern Cross Drive', html)  # 자동 경로는 숨김 (2026-12-02)
        self.assertIn('How long is the drive from Chatswood', html)

    def test_route_facts_hidden_when_empty(self):
        html = self._get().content.decode()
        self.assertNotIn('Drive time:', html)
        self.assertNotIn('How long is the drive', html)

    def test_zone_code_is_humanised(self):
        RegionSuburb.objects.filter(pk=self.suburb.pk).update(zone='upper_north_shore')
        html = self._get().content.decode()
        self.assertIn('Upper North Shore', html)
        self.assertNotIn('upper_north_shore', html)

    def test_nearby_suburbs_capped_at_twelve_closest(self):
        RegionSuburb.objects.filter(pk=self.suburb.pk).update(distance_km=20)
        for i in range(20):
            RegionSuburb.objects.create(region=self.region, name=f'S{i:02d}', slug=f's{i:02d}',
                                        price=50, zone='North', is_active=True, distance_km=20 + i)
        names = [s.name for s in self._get().context['zone_suburbs']]
        self.assertEqual(len(names), 12)
        self.assertIn('S00', names)
        self.assertNotIn('S19', names)

    def test_inactive_suburb_returns_404(self):
        RegionSuburb.objects.create(
            region=self.region, name='Hidden', slug='hidden',
            price=50, zone='North', is_active=False
        )
        url = reverse('regions:airport_shuttle_suburb', kwargs={
            'region_slug': 'test-suburb-region', 'suburb_slug': 'hidden'
        })
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# View: region_inquiry (GET)
# ---------------------------------------------------------------------------

class RegionInquiryViewTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.region = make_region(slug='iqtest', name='Inquiry Test')

    def test_get_inquiry_page_returns_200(self):
        url = reverse('regions:inquiry', kwargs={'region_slug': 'iqtest'})
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'regions/inquiry/inquiry.html')

    @patch('blog.tasks.send_telegram_task.delay')
    def test_post_creates_inquiry(self, mock_telegram):
        from blog.models import Inquiry
        url = reverse('regions:inquiry_details', kwargs={'region_slug': 'iqtest'})
        data = {
            'name': 'Sara',
            'contact': '0411111111',
            'email': 'sara@example.com',
            'pickup_date': FUTURE,
            'return_pickup_date': '',
            'pickup_time': '08:00',
            'direction': 'Drop off to Intl Terminal',
            'suburb': 'CBD',
            'no_of_passenger': '2',
            'cf-turnstile-response': 'XXXX',
        }
        count_before = Inquiry.objects.count()
        with patch('utils.telegram.get_ip_info') as lookup:
            response = self.client.post(url, data, secure=True)
        self.assertEqual(Inquiry.objects.count(), count_before + 1)
        # Telegram and the ipinfo.io lookup both happen in the worker, not here.
        lookup.assert_not_called()
        mock_telegram.assert_called_once()
        text = mock_telegram.call_args.args[0]
        self.assertIn('New inquiry', text)
        self.assertNotIn('IP', text)                                  # IP 는 알림에 넣지 않는다
        self.assertNotIn('location_ip', mock_telegram.call_args.kwargs)

    @patch('blog.tasks.send_telegram_task.delay')
    def test_return_passenger_count_flows_inquiry_to_post(self, *_):
        """리턴 인원: 폼 → Inquiry → 확정 Post → 자동 생성되는 리턴 Post."""
        from blog.models import Inquiry, Post
        url = reverse('regions:inquiry_details', kwargs={'region_slug': 'iqtest'})
        response = self.client.post(url, {
            'name': 'Rina', 'contact': '0411111111', 'email': 'rina@example.com',
            'pickup_date': FUTURE, 'pickup_time': '08:00',
            'direction': 'Drop off to Intl Airport', 'suburb': 'CBD',
            'no_of_passenger': '4',
            'return_direction': 'Pickup from Intl Airport',
            'return_pickup_date': FUTURE, 'return_pickup_time': '18:00',
            'return_no_of_passenger': '2',
            'cf-turnstile-response': 'XXXX',
        }, secure=True)
        self.assertTrue(Inquiry.objects.filter(email='rina@example.com').exists(), response.content[:300])
        inquiry = Inquiry.objects.get(email='rina@example.com')
        self.assertEqual(inquiry.return_no_of_passenger, '2')

        # 가격이 있어야 리턴 레그가 분리 생성된다.
        Inquiry.objects.filter(pk=inquiry.pk).update(price='200')
        self.client.post(reverse('basecamp:confirm_booking_detail'), {
            'email': 'rina@example.com', 'index': '1', 'cash': 'on',
        }, secure=True)
        outbound = Post.objects.get(email='rina@example.com', direction='Drop off to Intl Airport')
        self.assertEqual(outbound.no_of_passenger, '4')
        self.assertEqual(outbound.return_no_of_passenger, '2')
        return_leg = Post.objects.get(email='rina@example.com', direction='Pickup from Intl Airport')
        self.assertEqual(return_leg.no_of_passenger, '2')


# ---------------------------------------------------------------------------
# Business logic: parse_date / parse_booking_dates
# ---------------------------------------------------------------------------

class ParseDateTests(TestCase):

    def test_valid_future_date_parses(self):
        result = parse_date(FUTURE)
        self.assertIsInstance(result, datetime.date)

    def test_past_date_raises_value_error(self):
        with self.assertRaises(ValueError):
            parse_date(PAST)

    def test_invalid_format_raises_value_error(self):
        with self.assertRaises(ValueError):
            parse_date('31/12/2099')

    def test_empty_required_raises_value_error(self):
        with self.assertRaises(ValueError):
            parse_date('', required=True)

    def test_empty_optional_returns_none(self):
        result = parse_date('', required=False)
        self.assertIsNone(result)

    def test_date_object_passes_through(self):
        d = datetime.date.today() + datetime.timedelta(days=5)
        result = parse_date(d)
        self.assertEqual(result, d)


class ParseBookingDatesTests(TestCase):

    def test_pickup_only(self):
        pickup, ret = parse_booking_dates(FUTURE, '')
        self.assertIsNotNone(pickup)
        self.assertIsNone(ret)

    def test_both_valid(self):
        pickup, ret = parse_booking_dates(FUTURE, RETURN_FUTURE)
        self.assertIsNotNone(pickup)
        self.assertIsNotNone(ret)
        self.assertGreater(ret, pickup)

    def test_return_before_pickup_raises(self):
        with self.assertRaises(ValueError):
            parse_booking_dates(RETURN_FUTURE, FUTURE)

    def test_missing_pickup_raises(self):
        with self.assertRaises(ValueError):
            parse_booking_dates('', '')


# ---------------------------------------------------------------------------
# Business logic: is_duplicate_submission
# ---------------------------------------------------------------------------

class IsDuplicateSubmissionTests(TestCase):

    def test_first_call_not_duplicate(self):
        from blog.models import Inquiry
        result = is_duplicate_submission(Inquiry, 'unique1@example.com')
        self.assertFalse(result)

    def test_second_call_is_duplicate(self):
        from blog.models import Inquiry
        is_duplicate_submission(Inquiry, 'dup@example.com')
        result = is_duplicate_submission(Inquiry, 'dup@example.com')
        self.assertTrue(result)

    def test_different_emails_not_duplicate(self):
        from blog.models import Inquiry
        is_duplicate_submission(Inquiry, 'a@example.com')
        result = is_duplicate_submission(Inquiry, 'b@example.com')
        self.assertFalse(result)

    def test_different_region_slugs_not_duplicate(self):
        from blog.models import Inquiry
        is_duplicate_submission(Inquiry, 'c@example.com', region_slug='sydney')
        result = is_duplicate_submission(Inquiry, 'c@example.com', region_slug='melbourne')
        self.assertFalse(result)


# ---------------------------------------------------------------------------
# Business logic: get_default_driver_for_region
# ---------------------------------------------------------------------------

class GetDefaultDriverForRegionTests(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        from blog.models import Driver
        self.region = make_region(slug='drvtest', name='Driver Test Region')
        self.user = User.objects.create_user('drvuser', password='pass1234!')
        self.driver = Driver.objects.create(
            user=self.user,
            driver_name='Default Driver',
            region=self.region,
            is_default=True,
        )

    def test_returns_default_driver_for_region(self):
        driver = get_default_driver_for_region(self.region)
        self.assertEqual(driver, self.driver)

    def test_returns_none_if_no_default_driver(self):
        region2 = make_region(slug='nodrvtest', name='No Driver Region')
        driver = get_default_driver_for_region(region2)
        self.assertIsNone(driver)

    def test_returns_none_if_driver_not_default(self):
        from django.contrib.auth.models import User
        from blog.models import Driver
        region3 = make_region(slug='nondefault', name='Non Default Region')
        user2 = User.objects.create_user('drv2user', password='pass1234!')
        Driver.objects.create(
            user=user2,
            driver_name='Non Default',
            region=region3,
            is_default=False,
        )
        driver = get_default_driver_for_region(region3)
        self.assertIsNone(driver)


# ---------------------------------------------------------------------------
# Honeypot on the confirm-booking pages
# ---------------------------------------------------------------------------
# Local-memory cache so ratelimit counts and the alert de-dupe start clean
# without touching the real Redis cache.
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'honeypot-tests'}})
class ConfirmBookingHoneypotTests(TestCase):

    def test_pages_render_honeypot(self):
        for name in ('confirm_booking', 'confirm_booking_prepay'):
            with self.subTest(page=name):
                response = self.client.get(reverse(f'basecamp:{name}'), secure=True)
                self.assertContains(response, 'name="website"')

    @patch('blog.tasks.send_telegram_task.delay')
    def test_filled_honeypot_looks_like_success_but_does_nothing(self, telegram):
        from blog.models import Inquiry, Post
        Inquiry.objects.create(name='Bot Target', email='target@example.com', price='100',
                               pickup_date=datetime.date.today() + datetime.timedelta(days=5))
        for name in ('confirm_booking_detail', 'confirm_booking_prepay_detail'):
            with self.subTest(view=name):
                response = self.client.post(reverse(f'basecamp:{name}'), {
                    'email': 'target@example.com', 'index': '1', 'cash': 'on',
                    'website': 'http://spam.example',
                }, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'basecamp/inquiry_done.html')
        self.assertFalse(Post.objects.filter(email='target@example.com').exists())
        # Staff hear about it, but only once per IP per hour.
        telegram.assert_called_once()
        alert = telegram.call_args.args[0]
        self.assertIn('target@example.com', alert)
        self.assertIn('http://spam.example', alert)
        self.assertIn('/confirm_booking_detail/', alert)


# 손님이 confirm 버튼을 거의 동시에 여러 번 누르면 똑같은 부킹이 여러 개
# 저장됐다. 요청마다 자기 DB 연결이 필요해서 TransactionTestCase + 스레드.
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'confirm-race-tests'}})
class ConfirmBookingConcurrentClickTests(TransactionTestCase):

    def _race(self, view_name, clicks=3):
        import threading
        from django.db import connection
        from blog.blog_utils import resolve_booking_driver
        from blog.models import Inquiry, Post

        Inquiry.objects.create(name='Double Click', email='dbl@example.com', price='85',
                               no_of_passenger='1', direction='Drop off to Domestic Airport',
                               pickup_date=datetime.date.today() + datetime.timedelta(days=5))
        # 모든 요청이 Inquiry 를 읽은 뒤에야 저장 단계로 넘어가게 해서 경합을 재현.
        barrier = threading.Barrier(clicks, timeout=10)

        def wait_then_resolve(*args, **kwargs):
            barrier.wait()
            return resolve_booking_driver(*args, **kwargs)

        statuses = []

        def click():
            try:
                response = Client().post(reverse(f'basecamp:{view_name}'), {
                    'email': 'dbl@example.com', 'index': '1', 'cash': 'on',
                }, secure=True)
                statuses.append(response.status_code)
            finally:
                connection.close()

        with patch('basecamp.views.bookings.resolve_booking_driver', side_effect=wait_then_resolve), \
                patch('basecamp.views.bookings.send_telegram_task.delay'), \
                patch('basecamp.views.bookings.send_post_confirmation_email_task.apply_async'), \
                patch('basecamp.views.payments.stripe.checkout.Session.create',
                      return_value=SimpleNamespace(url='https://checkout.stripe.com/c/pay/test')):
            threads = [threading.Thread(target=click) for _ in range(clicks)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(statuses), clicks)
        self.assertEqual(Post.objects.filter(email='dbl@example.com').count(), 1)
        self.assertFalse(Inquiry.objects.filter(email='dbl@example.com').exists())
        return statuses

    def test_simultaneous_confirm_clicks_save_one_booking(self):
        self.assertEqual(self._race('confirm_booking_detail'), [200, 200, 200])

    def test_simultaneous_prepay_confirm_clicks_save_one_booking(self):
        self.assertEqual(self._race('confirm_booking_prepay_detail'), [302, 302, 302])


# prepay confirm 후 PayPal 대신 금액·이메일이 채워진 Stripe Checkout 으로 보낸다.
@override_settings(ONLINE_PAYMENT_PROVIDER='stripe',
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'prepay-stripe-tests'}})
class ConfirmPrepayStripeRedirectTests(TestCase):

    def _confirm(self, price='85', **inquiry):
        from blog.models import Inquiry
        Inquiry.objects.create(name='Stripe Payer', email='pay@example.com', price=price,
                               no_of_passenger='1', direction='Drop off to Domestic Airport',
                               pickup_date=datetime.date.today() + datetime.timedelta(days=5),
                               **inquiry)
        with patch('basecamp.views.bookings.send_telegram_task.delay'), \
                patch('basecamp.views.bookings.send_post_confirmation_email_task.apply_async'):
            return self.client.post(reverse('basecamp:confirm_booking_prepay_detail'), {
                'email': 'pay@example.com', 'index': '1',
            }, secure=True)

    @patch('basecamp.views.payments.stripe.checkout.Session.create',
           return_value=SimpleNamespace(url='https://checkout.stripe.com/c/pay/cs_test_1'))
    def test_redirects_to_prefilled_stripe_checkout(self, create):
        from blog.models import Post
        response = self._confirm(price='85', toll='10')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://checkout.stripe.com/c/pay/cs_test_1')
        post = Post.objects.get(email='pay@example.com')
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs['customer_email'], 'pay@example.com')
        self.assertEqual(kwargs['line_items'][0]['price_data']['unit_amount'], 9500)
        self.assertEqual(kwargs['line_items'][0]['price_data']['currency'], 'aud')
        self.assertEqual(kwargs['metadata']['post_id'], str(post.pk))

    @patch('basecamp.views.payments.stripe.checkout.Session.create',
           side_effect=Exception('stripe down'))
    def test_stripe_failure_falls_back_to_paypal_page(self, create):
        response = self._confirm(price='85')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/payonline/paypal/?'))
        self.assertIn('amount=85', response['Location'])

    @override_settings(ONLINE_PAYMENT_PROVIDER='paypal')
    @patch('basecamp.views.payments.stripe.checkout.Session.create')
    def test_provider_paypal_skips_stripe(self, create):
        response = self._confirm(price='85')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/payonline/paypal/?'))
        self.assertIn('amount=85', response['Location'])
        create.assert_not_called()

    @patch('basecamp.views.payments.stripe.checkout.Session.create')
    def test_tba_price_skips_stripe(self, create):
        response = self._confirm(price='')
        self.assertTrue(response['Location'].startswith('/payonline/paypal/?'))
        create.assert_not_called()


# /payonline/ 는 Stripe 카드 결제 폼. 이름·이메일·금액이 채워진 Checkout 으로 보낸다.
@override_settings(ONLINE_PAYMENT_PROVIDER='stripe',
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'payonline-stripe-tests'}})
class PayOnlineStripeTests(TestCase):
    CHECKOUT = 'https://checkout.stripe.com/c/pay/cs_test_po'

    def _post(self, **data):
        return self.client.post(reverse('basecamp:payonline_checkout'), data, secure=True)

    @override_settings(ONLINE_PAYMENT_PROVIDER='paypal')
    def test_payonline_redirects_to_paypal_when_provider_paypal(self):
        response = self.client.get('/payonline/?name=Jane%20Doe&amount=120', secure=True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/payonline/paypal/?name=Jane+Doe&amount=120')

    def test_page_prefills_from_query(self):
        response = self.client.get('/payonline/?name=Jane%20Doe&email=jane@example.com&amount=120',
                                   secure=True)
        self.assertContains(response, 'value="Jane Doe"')
        self.assertContains(response, 'value="jane@example.com"')
        self.assertContains(response, 'value="120"')
        self.assertNotContains(response, 'paypal.com/sdk')

    def test_paypal_page_still_available(self):
        response = self.client.get(reverse('basecamp:payonline_paypal'), secure=True)
        self.assertContains(response, 'paypal.com/sdk')

    @patch('basecamp.views.payments.stripe.checkout.Session.create')
    def test_typed_amount_goes_to_checkout(self, create):
        create.return_value = SimpleNamespace(url=self.CHECKOUT)
        response = self._post(name='Jane Doe', email='jane@example.com', amount='$1,234.50')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], self.CHECKOUT)
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs['customer_email'], 'jane@example.com')
        self.assertEqual(kwargs['metadata']['booking_name'], 'Jane Doe')
        self.assertEqual(kwargs['line_items'][0]['price_data']['unit_amount'], 123450)

    @patch('basecamp.views.payments.stripe.checkout.Session.create')
    def test_blank_amount_charges_upcoming_balance(self, create):
        from blog.models import Post
        create.return_value = SimpleNamespace(url=self.CHECKOUT)
        future = datetime.date.today() + datetime.timedelta(days=3)
        Post.objects.create(name='Jane Doe', email='jane@example.com', price='120', paid='20',
                            pickup_date=future)
        Post.objects.create(name='Jane Doe', email='jane@example.com', price='80', pickup_date=future)
        Post.objects.create(name='Jane Doe', email='jane@example.com', price='99', pickup_date=future,
                            cancelled=True)
        Post.objects.create(name='Jane Doe', email='jane@example.com', price='50',
                            pickup_date=datetime.date.today() - datetime.timedelta(days=3))
        self._post(name='Jane Doe', email='jane@example.com', amount='')
        self.assertEqual(create.call_args.kwargs['line_items'][0]['price_data']['unit_amount'], 18000)

    @patch('basecamp.views.payments.stripe.checkout.Session.create')
    def test_validation_errors_rerender_form(self, create):
        cases = [
            ({'name': '', 'email': 'a@example.com', 'amount': '10'}, 'booking name'),
            ({'name': 'A', 'email': 'nope', 'amount': '10'}, 'email address'),
            ({'name': 'A', 'email': 'a@example.com', 'amount': 'abc'}, 'as a number'),
            ({'name': 'A', 'email': 'a@example.com', 'amount': '0.50'}, 'at least $1.00'),
            ({'name': 'A', 'email': 'a@example.com', 'amount': '20000'}, 'over $10,000'),
            ({'name': 'A', 'email': 'a@example.com', 'amount': ''}, 'outstanding balance'),
        ]
        for data, message in cases:
            with self.subTest(data=data):
                response = self._post(**data)
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, message, status_code=400)
        create.assert_not_called()

    @patch('basecamp.views.payments.stripe.checkout.Session.create', side_effect=Exception('down'))
    def test_stripe_error_shows_message(self, create):
        response = self._post(name='A', email='a@example.com', amount='10')
        self.assertContains(response, 'temporarily unavailable', status_code=502)

    def test_webhook_stores_booking_name_from_metadata(self):
        import stripe
        from blog.models import StripePayment
        from basecamp.modules.payment_utils import handle_checkout_session_completed
        session = stripe.StripeObject.construct_from({
            'customer_details': {'email': 'jane@example.com', 'name': 'J CARDHOLDER'},
            'metadata': {'booking_name': 'Jane Doe'},
            'amount_total': 12000, 'payment_intent': None, 'id': 'cs_test_x',
        }, 'k')
        with patch('blog.tasks.notify_user_payment_stripe.delay', create=True):
            handle_checkout_session_completed(session)
        self.assertEqual(StripePayment.objects.get(payment_intent_id='cs_test_x').name, 'Jane Doe')


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

class CalculateInquiryPriceTests(TestCase):

    def setUp(self):
        from regions.models import PricingRule
        self.region = make_region()
        PricingRule.objects.create(region=self.region, peak_windows=[])
        RegionSuburb.objects.create(
            region=self.region, name='Ryde', slug='ryde', price=0, zone='A',
            distance_km=20,
        )

    def _inquiry(self, **kwargs):
        from blog.models import Inquiry
        fields = dict(suburb='Ryde', pickup_time='12:00', no_of_passenger='1')
        fields.update(kwargs)
        return Inquiry(**fields)

    def _price(self, **kwargs):
        from regions.pricing import calculate_inquiry_price
        return calculate_inquiry_price(self._inquiry(**kwargs), self.region)

    def test_base_fare_is_distance_times_3_plus_20(self):
        self.assertEqual(self._price(), '80')

    def test_under_15km_adds_30_instead_of_20(self):
        RegionSuburb.objects.create(
            region=self.region, name='Mascot', slug='mascot', price=0, zone='A',
            distance_km=10,
        )
        self.assertEqual(self._price(suburb='Mascot'), '60')

    def test_child_seats_and_pram_charge_special_item_fee(self):
        # $80 base + baby/booster/pram at $10 each
        self.assertEqual(self._price(special_items={'baby': 1, 'booster': 1, 'pram': 1}), '110')

    def test_exactly_15km_adds_20(self):
        RegionSuburb.objects.filter(name='Ryde').update(distance_km=15)
        self.assertEqual(self._price(), '65')

    def test_two_passengers_have_no_surcharge(self):
        self.assertEqual(self._price(no_of_passenger='2'), '80')

    def test_total_rounds_to_whole_dollars(self):
        RegionSuburb.objects.filter(name='Ryde').update(distance_km=Decimal('20.3'))
        self.assertEqual(self._price(), '81')
        RegionSuburb.objects.filter(name='Ryde').update(distance_km=Decimal('20.1'))
        self.assertEqual(self._price(), '80')

    def test_surcharge_starts_at_third_passenger(self):
        self.assertEqual(self._price(no_of_passenger='5'), '110')

    def test_return_leg_defaults_to_outbound_passengers(self):
        self.assertEqual(
            self._price(no_of_passenger='5', return_pickup_time='12:00'), '220',
        )

    def test_return_leg_uses_its_own_passenger_count(self):
        self.assertEqual(
            self._price(no_of_passenger='5', return_pickup_time='12:00',
                        return_no_of_passenger='2'),
            '190',
        )


# /book-direct/ — 메일로 문의한 손님에게 보내는 예약 폼. Inquiry 없이 바로 Post.
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'direct-booking-tests'}})
class DirectBookingViewTests(TestCase):

    def setUp(self):
        # 데이터 마이그레이션이 sydney 를 이미 만들어 둔다.
        Region.objects.update_or_create(slug='sydney', defaults={'name': 'Sydney', 'is_active': True})
        # 같은 이메일 중복 제출 차단 키가 캐시에 남아 다음 테스트를 막지 않게.
        from django.core.cache import cache
        cache.clear()

    def _data(self, **overrides):
        data = {
            'name': 'Dana', 'contact': '0411111111', 'email': 'dana@example.com',
            'pickup_date': FUTURE, 'pickup_time': '08:00',
            'direction': 'Drop off to Intl Airport', 'suburb': 'CBD', 'street': '1 George St',
            'no_of_passenger': '2', 'region': 'sydney',
            'cf-turnstile-response': 'XXXX',
        }
        data.update(overrides)
        return data

    def test_get_renders_booking_form_posting_to_itself(self):
        response = self.client.get(reverse('basecamp:direct_booking'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'action="/book-direct/"')
        self.assertContains(response, 'noindex')
        self.assertNotContains(response, 'Booking Inquiry Form')

    def test_inquiry_page_unchanged(self):
        response = self.client.get(reverse('basecamp:inquiry_details'), secure=True)
        self.assertContains(response, 'Booking Inquiry Form')
        self.assertNotContains(response, 'noindex')

    @patch('blog.tasks.send_telegram_task.delay')
    def test_post_saves_marked_post_and_alerts(self, telegram):
        from blog.models import Inquiry, Post
        response = self.client.post(reverse('basecamp:direct_booking'), self._data(), secure=True)
        self.assertEqual(response.status_code, 200)
        post = Post.objects.get(email='dana@example.com')
        self.assertTrue(post.direct_booking)
        self.assertEqual(post.region.slug, 'sydney')
        self.assertEqual(post.street, '1 George St')
        self.assertFalse(Inquiry.objects.filter(email='dana@example.com').exists())
        telegram.assert_called_once()
        alert = telegram.call_args.args[0]
        self.assertIn('DIRECT BOOKING', alert)
        self.assertIn(f'#{post.pk}', alert)
        self.assertIn('dana@example.com', alert)

    @patch('blog.tasks.send_telegram_task.delay')
    def test_alert_flags_open_inquiry_for_same_email(self, telegram):
        from blog.models import Inquiry
        Inquiry.objects.create(name='Dana', email='dana@example.com',
                               pickup_date=datetime.date.today() + datetime.timedelta(days=7))
        self.client.post(reverse('basecamp:direct_booking'), self._data(), secure=True)
        self.assertIn('open inquiry', telegram.call_args.args[0])

    @patch('blog.tasks.send_telegram_task.delay')
    def test_first_time_arrival_requires_prepay(self, telegram):
        from blog.models import Post
        self.client.post(reverse('basecamp:direct_booking'),
                         self._data(direction='Pickup from Intl Airport'), secure=True)
        post = Post.objects.get(email='dana@example.com')
        self.assertTrue(post.prepay)

    @patch('blog.tasks.send_telegram_task.delay')
    def test_return_leg_is_marked_too(self, telegram):
        from blog.models import Post
        with patch('basecamp.views.bookings.calculate_inquiry_price', return_value='200'):
            self.client.post(reverse('basecamp:direct_booking'), self._data(
                return_direction='Pickup from Intl Airport',
                return_pickup_date=RETURN_FUTURE, return_pickup_time='18:00',
            ), secure=True)
        posts = Post.objects.filter(email='dana@example.com')
        self.assertEqual(posts.count(), 2)
        self.assertTrue(all(p.direct_booking for p in posts))

    @patch('blog.tasks.send_telegram_task.delay')
    def test_double_submit_saves_once(self, telegram):
        from blog.models import Post
        url = reverse('basecamp:direct_booking')
        self.client.post(url, self._data(), secure=True)
        response = self.client.post(url, self._data(), secure=True, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(response.json()['success'])
        self.assertEqual(Post.objects.filter(email='dana@example.com').count(), 1)


# 같은 이메일로 가격이 다른 Inquiry 가 있으면 확정 알림 첫 줄부터 경고한다.
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'confirm-price-warning-tests'}})
class ConfirmClickPriceWarningHeaderTests(TestCase):

    def _inquiry(self, price):
        from blog.models import Inquiry
        return Inquiry.objects.create(name='Two Quotes', email='two@example.com', price=price,
                                      no_of_passenger='1', direction='Drop off to Domestic Airport',
                                      pickup_date=datetime.date.today() + datetime.timedelta(days=5))

    def _confirm_message(self):
        with patch('basecamp.views.bookings.send_telegram_task.delay') as tg, \
                patch('basecamp.views.bookings.send_post_confirmation_email_task.delay'):
            self.client.post(reverse('basecamp:confirm_booking_detail'),
                             {'email': 'two@example.com', 'index': '1', 'cash': 'on'}, secure=True)
        return tg.call_args.args[0]

    def test_header_flags_other_inquiry_with_different_price(self):
        self._inquiry('135')
        self._inquiry('148')
        message = self._confirm_message()
        self.assertTrue(message.startswith(
            "Clicked the confirm button > ! Other inquiries with a different price\n"))
        self.assertIn("⚠️ Other inquiries", message)

    def test_header_unchanged_without_price_difference(self):
        self._inquiry('148')
        self.assertTrue(self._confirm_message().startswith("Clicked the confirm button:\n"))


# 홈 가격조회 → inquiry1: 공항이 없는 지점간이면 Street 한 칸 대신
# 출발/도착 주소를 따로 받아 start/end point 에 합쳐 저장한다.
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'p2p-address-tests'}})
class HomeInquiryPointToPointAddressTests(TestCase):

    def setUp(self):
        from django.core.cache import cache
        from regions.models import CruiseTerminal
        cache.clear()  # 중복 제출 방지가 캐시를 쓰므로 테스트마다 비운다.
        self.region = make_region(slug='p2ptest', name='P2P Test')
        self.airport = make_airport(code='PTP')
        self.airport.regions.add(self.region)
        self.terminal = Terminal.objects.create(airport=self.airport, name='T1',
                                                type=Terminal.TerminalType.INTL)
        self.cruise = CruiseTerminal.objects.create(region=self.region, name='Overseas Passenger Terminal')

    def _price_detail(self, start, end):
        return self.client.post(reverse('regions:price_detail', kwargs={'region_slug': 'p2ptest'}), {
            'pickup_date': FUTURE, 'start_point': start, 'end_point': end, 'no_of_passenger': '2',
        }, secure=True)

    def _inquiry(self, start, end, **extra):
        from blog.models import Inquiry
        data = {
            'pickup_date': FUTURE, 'name': 'Pat', 'contact': '0400000000',
            'email': 'pat@example.com', 'pickup_time': '10:00', 'no_of_passenger': '2',
            'start_point': start, 'end_point': end,
            'original_start_point': start, 'original_end_point': end,
            'cf-turnstile-response': 'XXXX',
        }
        data.update(extra)
        with patch('basecamp.views.inquirys.send_telegram_task.delay'):
            self.client.post(reverse('regions:inquiry_details1', kwargs={'region_slug': 'p2ptest'}),
                             data, secure=True)
        return Inquiry.objects.get(email='pat@example.com')

    def test_suburb_to_suburb_asks_both_addresses(self):
        response = self._price_detail('Kingsgrove', 'Mosman')
        self.assertFalse(response.context['show_street'])
        self.assertTrue(response.context['ask_start_address'])
        self.assertTrue(response.context['ask_end_address'])
        self.assertContains(response, 'name="start_address"')
        self.assertContains(response, 'name="end_address"')
        self.assertNotContains(response, 'name="street"')

    def test_airport_trip_keeps_single_street(self):
        response = self._price_detail(str(self.terminal.pk), 'Mosman')
        self.assertTrue(response.context['show_street'])
        self.assertContains(response, 'name="street"')
        self.assertNotContains(response, 'name="start_address"')

    def test_cruise_to_suburb_asks_only_suburb_side(self):
        response = self._price_detail(f'cruise_{self.cruise.pk}', 'Mosman')
        self.assertFalse(response.context['ask_start_address'])
        self.assertTrue(response.context['ask_end_address'])

    def test_suburb_to_suburb_saves_addresses_into_points(self):
        inquiry = self._inquiry('Kingsgrove', 'Mosman',
                                start_address='59 Picnic Point Rd', end_address='10 Military Rd')
        self.assertEqual(inquiry.start_point, '59 Picnic Point Rd, Kingsgrove')
        self.assertEqual(inquiry.end_point, '10 Military Rd, Mosman')
        self.assertEqual(inquiry.street, '')
        self.assertEqual(inquiry.direction, '')

    def test_cruise_to_suburb_keeps_terminal_name(self):
        inquiry = self._inquiry(f'cruise_{self.cruise.pk}', 'Mosman', end_address='10 Military Rd Mosman')
        self.assertEqual(inquiry.start_point, 'Overseas Passenger Terminal')
        self.assertEqual(inquiry.end_point, '10 Military Rd Mosman')
        self.assertEqual(inquiry.street, '')

    def test_airport_trip_still_saves_street_and_suburb(self):
        inquiry = self._inquiry(str(self.terminal.pk), 'Mosman', street='10 Military Rd')
        self.assertEqual(inquiry.direction, 'Pickup from Intl Airport')
        self.assertEqual(inquiry.suburb, 'Mosman')
        self.assertEqual(inquiry.street, '10 Military Rd')
        self.assertEqual(inquiry.start_point, '')

    def test_child_ages_go_into_message(self):
        inquiry = self._inquiry(str(self.terminal.pk), 'Mosman', street='10 Military Rd',
                                baggage_booster='1', child_ages='4', message='Thanks')
        self.assertEqual(inquiry.message, 'Child age: 4\nThanks')
        self.assertIn('Booster1', inquiry.no_of_baggage)

    def test_step2_includes_hidden_child_ages_field(self):
        response = self._price_detail('Kingsgrove', 'Mosman')
        self.assertContains(response, 'name="child_ages"')
        self.assertContains(response, 'child_ages.js')


class FillSuburbRoutesHelpersTests(TestCase):
    """fill_suburb_routes: 2026-11-24 첫 실행에서 지명이 엉뚱한 곳으로 잡힌 사례들."""

    def setUp(self):
        self.region = make_region(slug='gold-coast', name='Gold Coast')
        self.region.state_code = 'QLD'
        self.region.save()

    def _sub(self, slug, name, km=None):
        return RegionSuburb.objects.create(region=self.region, name=name, slug=slug, price=50,
                                           zone='Airport Surrounds', distance_km=km)

    def test_tweed_is_searched_in_nsw_not_region_state(self):
        from regions.management.commands.fill_suburb_routes import origin_text
        self.assertEqual(origin_text(self._sub('tweed-heads', 'Tweed Heads')), 'Tweed Heads NSW, Australia')
        self.assertEqual(origin_text(self._sub('burleigh-heads', 'Burleigh Heads')), 'Burleigh Heads QLD, Australia')

    def test_hotels_in_cbd_uses_a_real_place(self):
        from regions.management.commands.fill_suburb_routes import origin_text
        self.assertEqual(origin_text(self._sub('hotels-in-cbd', 'Hotels in CBD')), 'Surfers Paradise QLD, Australia')

    def test_main_roads_prefers_names_and_drops_ramps(self):
        from regions.management.commands.fill_suburb_routes import main_roads
        self.assertEqual(main_roads([
            {'name': 'Great Western Highway', 'ref': 'A9', 'distance': 4000},
            {'name': 'Western Motorway', 'ref': 'M4', 'distance': 30000},
            {'name': 'M8 Motorway Tunnel Onramp', 'distance': 500},
        ]), 'Great Western Highway and M4 Western Motorway')

    def test_roads_dropped_when_osrm_started_somewhere_else(self):
        from unittest import mock
        from regions.management.commands.fill_suburb_routes import Command
        s = self._sub('hillside', 'Hillside', km=19)
        airport = mock.Mock(lat=-37.67, lng=144.84)
        geo = mock.Mock(); geo.json.return_value = [{'lat': '-37.9', 'lon': '145.3'}]
        osrm = mock.Mock(); osrm.json.return_value = {'routes': [{'distance': 60000, 'legs': [{'steps': [
            {'name': 'Burwood Highway', 'distance': 30000}, {'name': 'Eastern Freeway', 'ref': 'M3', 'distance': 30000}]}]}]}
        with mock.patch('regions.management.commands.fill_suburb_routes.requests.get', side_effect=[geo, osrm]), \
                mock.patch('regions.management.commands.fill_suburb_routes.time.sleep'):
            self.assertEqual(Command()._roads(s, airport, 'key', road_km=19.2), '')


class BrisbaneClosedRedirectTests(TestCase):
    """Brisbane closed 2026-10-13; since 2026-11-24 every /brisbane/ URL 301s to the home page."""

    def test_brisbane_urls_redirect_home(self):
        for url in ['/brisbane/', '/brisbane/airport-shuttle/', '/brisbane/airport-transfer/brisbane-cbd/',
                    '/brisbane/inquiry/', '/brisbane/maxi-taxi/']:
            r = self.client.get(url, secure=True)
            self.assertEqual(r.status_code, 301, url)
            self.assertEqual(r['Location'], '/', url)

    def test_other_regions_unaffected(self):
        make_region(slug='melbourne', name='Melbourne')
        r = self.client.get('/melbourne/airport-shuttle/', secure=True)
        self.assertNotEqual(r.status_code, 301)
