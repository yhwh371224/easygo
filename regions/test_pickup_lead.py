"""서버브 페이지의 '실제 픽업 시각' 블록 (regions/pickup_lead.py)."""

import datetime

from django.core.cache import cache
from django.test import TestCase

from blog.models import Post as Booking
from regions.models import Region, RegionSuburb
from regions.pickup_lead import MIN_TRIPS, as_hours, pickup_lead


def region(slug, name):
    r, _ = Region.objects.get_or_create(slug=slug, defaults={
        'name': name, 'timezone': 'Australia/Sydney', 'phone': '0200000000', 'is_active': True})
    Region.objects.filter(pk=r.pk).update(is_active=True, is_coming_soon=False)
    return Region.objects.get(pk=r.pk)


class PickupLeadTests(TestCase):
    def setUp(self):
        cache.clear()
        self.syd = region('sydney', 'Sydney')
        self.mel = region('melbourne', 'Melbourne')
        self.sub, _ = RegionSuburb.objects.get_or_create(
            region=self.syd, slug='zz-hornsby', defaults={'name': 'Zz Hornsby', 'price': 100, 'is_active': True})

    def book(self, n, kind, pickup, flight, reg=None, suburb='Zz Hornsby', cancelled=False):
        for i in range(n):
            Booking.objects.create(
                name=f'P{i}', email=f'{kind}{i}@x.com', no_of_passenger='2', price='100',
                suburb=suburb, region=reg or self.syd, cancelled=cancelled,
                direction=f'Drop off to {kind} Airport', pickup_time=pickup, flight_time=flight,
                pickup_date=datetime.date(2026, 10, 1))

    def test_median_lead_rounded_to_15_minutes(self):
        self.book(MIN_TRIPS, 'Intl', '05:00', '09:05')       # 245 → 240
        self.book(MIN_TRIPS, 'Domestic', '06:00', '08:45')   # 165
        self.assertEqual(pickup_lead(self.syd, self.sub), {'intl': 240, 'domestic': 165})

    def test_too_few_trips_hidden(self):
        self.book(MIN_TRIPS - 1, 'Intl', '05:00', '09:00')
        self.assertIsNone(pickup_lead(self.syd, self.sub))

    def test_other_region_cancelled_and_bad_times_ignored(self):
        self.book(MIN_TRIPS, 'Intl', '05:00', '09:00', reg=self.mel)        # 다른 도시 같은 이름
        self.book(MIN_TRIPS, 'Intl', '05:00', '09:00', cancelled=True)
        self.book(MIN_TRIPS, 'Intl', '05:00', '05:20')                       # 20분: 입력 실수
        self.assertIsNone(pickup_lead(self.syd, self.sub))

    def test_overnight_flight(self):
        self.book(MIN_TRIPS, 'Intl', '22:30', '02:30')       # 자정 넘김 → 240
        self.assertEqual(pickup_lead(self.syd, self.sub)['intl'], 240)

    def test_page_shows_block_without_counts(self):
        self.book(MIN_TRIPS + 3, 'Intl', '05:00', '09:00')
        html = self.client.get('/sydney/airport-shuttle/zz-hornsby/', secure=True).content.decode()
        self.assertIn('When Zz Hornsby customers are picked up', html)
        self.assertIn('about 4 hours before departure', html)
        self.assertNotIn('Domestic flights:', html)
        self.assertNotIn(str(MIN_TRIPS + 3), html.split('When Zz Hornsby customers')[1][:600])

    def test_page_without_data_has_no_block(self):
        html = self.client.get('/sydney/airport-shuttle/zz-hornsby/', secure=True).content.decode()
        self.assertNotIn('customers are picked up', html)

    def test_as_hours(self):
        self.assertEqual(as_hours(240), '4 hours')
        self.assertEqual(as_hours(165), '2 hours 45 minutes')
        self.assertEqual(as_hours(60), '1 hour')
