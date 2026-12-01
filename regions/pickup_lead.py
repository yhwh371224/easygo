"""서버브 페이지: "이 동네 손님은 비행기 몇 시간 전에 픽업했나" — 실제 예약 기록에서 계산.

공항으로 가는 예약(Drop off to Intl / Domestic Airport)의 비행기 시각 − 픽업 시각을
국제선·국내선 따로 모아 중앙값을 15분 단위로 반올림한다. 같은 이름의 서버브가 다른
도시에도 있어서(Box Hill, Epping …) 예약의 region 으로 거른다.

손님 수·예약 건수는 화면에 내지 않는다 (서버브별 건수는 공개하지 않기로 함).
표본이 MIN_TRIPS 보다 적으면 그 항목은 None — 숫자 몇 개로 일반화하지 않는다.
"""

import re
import statistics

from django.core.cache import cache
from django.db.models import Q

MIN_TRIPS = 8
# 비행기 시각 − 픽업 시각이 이 범위를 벗어나면 입력 실수로 보고 뺀다 (분).
MIN_GAP, MAX_GAP = 60, 330
CACHE_SECONDS = 60 * 60 * 24

_ABBREV = {'Heights': 'Hts', 'North': 'Nth', 'South': 'Sth', 'Mount': 'Mt'}
_TIME = re.compile(r'\s*(\d{1,2}):(\d{2})')


def _minutes(value):
    m = _TIME.match(value or '')
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    return h * 60 + mi if h < 24 and mi < 60 else None


def _name_variants(name):
    variants = {name.strip()}
    for full, short in _ABBREV.items():
        variants |= {v.replace(full, short) for v in list(variants)}
    return variants


def _lead(region, suburb_name, kind):
    from blog.models import Post as Booking

    by_suburb = Q()
    for v in _name_variants(suburb_name):
        by_suburb |= Q(suburb__iexact=v)
    rows = (Booking.objects
            .filter(by_suburb, region=region, cancelled=False,
                    direction__icontains=f'Drop off to {kind}')
            .values_list('pickup_time', 'flight_time'))
    gaps = []
    for pickup, flight in rows:
        a, b = _minutes(pickup), _minutes(flight)
        if a is None or b is None:
            continue
        gap = (b - a) % (24 * 60)
        if MIN_GAP <= gap <= MAX_GAP:
            gaps.append(gap)
    if len(gaps) < MIN_TRIPS:
        return None
    return int(round(statistics.median(gaps) / 15) * 15)


def pickup_lead(region, suburb):
    """{'intl': 분 또는 None, 'domestic': 분 또는 None}. 둘 다 None 이면 None."""
    key = f'suburb_pickup_lead:v1:{region.slug}:{suburb.slug}'
    result = cache.get(key)
    if result is None:
        result = {'intl': _lead(region, suburb.name, 'Intl'),
                  'domestic': _lead(region, suburb.name, 'Domestic')}
        cache.set(key, result, CACHE_SECONDS)
    return result if (result['intl'] or result['domestic']) else None


def as_hours(minutes):
    """240 → '4 hours', 165 → '2 hours 45 minutes', 90 → '1 hour 30 minutes'."""
    h, m = divmod(int(minutes), 60)
    parts = []
    if h:
        parts.append(f'{h} hour' + ('s' if h != 1 else ''))
    if m:
        parts.append(f'{m} minutes')
    return ' '.join(parts)
