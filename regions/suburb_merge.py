"""서버브 shuttle / transfer 페이지 합치기 (SEO 실험, 스위치로 켜고 끈다).

같은 서버브에 /airport-shuttle/<slug>/ 와 /airport-transfer/<slug>/ 두 페이지가 거의 같은
내용으로 같은 검색어를 두고 경쟁한다 (2026-11-24 확인: penrith, hornsby, chatswood,
bondi junction 이 두 URL 다 7–10위). 합치면 하나만 남기고 다른 쪽은 남긴 쪽으로 301.

스위치 (vultr .env, 기본 꺼짐 — 2026-11-28 준비만 해 둠):
    SUBURB_MERGE_MEL_GC=True          Melbourne / Gold Coast: transfer → shuttle (shuttle 이 압도적)
    SUBURB_MERGE_SYDNEY_PILOT=True    Sydney 시범 21곳만 (SYDNEY_PILOT_KEEP). 비교 20곳은 그대로.

12월 코어 업데이트 완료 + 1주 뒤에 켠다. 켜는 날을 SEO 변경 기록에 남긴다.
시범 명단: ~/Desktop/SEO/sydney_merge_pilot_2026-11-24.csv (8/13–11/12 GSC, 두 페이지 다
노출 100+ 인 41곳을 클릭 순으로 번갈아 나눔). 남길 쪽 = 클릭이 더 많은 페이지.
"""

from django.conf import settings

SHUTTLE = 'shuttle'
TRANSFER = 'transfer'
SERVICE_PATH = {SHUTTLE: 'airport-shuttle', TRANSFER: 'airport-transfer'}

MEL_GC_REGIONS = ('melbourne', 'gold-coast')

# 시범 그룹 — 서버브 slug → 남길 페이지.
SYDNEY_PILOT_KEEP = {
    'penrith': 'transfer',           # 84 clicks (8/13–11/12)
    'castle-hill': 'transfer',       # 56 clicks (8/13–11/12)
    'chatswood': 'transfer',         # 41 clicks (8/13–11/12)
    'box-hill': 'shuttle',          # 25 clicks (8/13–11/12)
    'marsden-park': 'transfer',      # 23 clicks (8/13–11/12)
    'rouse-hill': 'transfer',        # 22 clicks (8/13–11/12)
    'kellyville': 'transfer',        # 19 clicks (8/13–11/12)
    'st-marys': 'shuttle',          # 16 clicks (8/13–11/12)
    'bondi-junction': 'shuttle',    # 15 clicks (8/13–11/12)
    'thornleigh': 'shuttle',        # 14 clicks (8/13–11/12)
    'st-clair': 'transfer',          # 12 clicks (8/13–11/12)
    'mosman': 'shuttle',            # 12 clicks (8/13–11/12)
    'greystanes': 'shuttle',        # 10 clicks (8/13–11/12)
    'coogee': 'shuttle',            # 9 clicks (8/13–11/12)
    'cremorne': 'shuttle',          # 8 clicks (8/13–11/12)
    'pyrmont': 'shuttle',           # 6 clicks (8/13–11/12)
    'beecroft': 'shuttle',          # 5 clicks (8/13–11/12)
    'artarmon': 'shuttle',          # 5 clicks (8/13–11/12)
    'five-dock': 'transfer',         # 5 clicks (8/13–11/12)
    'eastwood': 'transfer',          # 4 clicks (8/13–11/12)
    'belmore': 'shuttle',           # 0 clicks (8/13–11/12)
}

# 비교(대조) 그룹 — 합치지 않고 그대로 둔다. 시범 그룹과 순위·클릭을 비교할 때 쓴다.
SYDNEY_CONTROL = (
    'hornsby',
    'parramatta',
    'glenwood',
    'baulkham-hills',
    'epping',
    'mt-druitt',
    'macquarie-park',
    'pennant-hills',
    'olympic-park',
    'bankstown',
    'schofields',
    'bondi-beach',
    'rooty-hill',
    'richmond',
    'ryde',
    'north-sydney',
    'marrickville',
    'revesby',
    'normanhurst',
    'rhodes',
)

def kept_service(region_slug, suburb_slug):
    """합쳐진 서버브면 남길 페이지 ('shuttle'/'transfer'), 아니면 None (두 페이지 다 유지)."""
    if getattr(settings, 'SUBURB_MERGE_MEL_GC', False) and region_slug in MEL_GC_REGIONS:
        return SHUTTLE
    if region_slug == 'sydney':
        if getattr(settings, 'SUBURB_MERGE_SYDNEY_ALL', False):
            # 2026-12-02 사장님 결정: 시범 결과를 기다리지 않고 Sydney 전체를 합친다.
            # 시범 21곳은 그때 정한 쪽, 나머지는 클릭이 더 많은 쪽 (없으면 shuttle).
            return (SYDNEY_PILOT_KEEP.get(suburb_slug)
                    or _sydney_merge_keep().get(suburb_slug, SHUTTLE))
        if getattr(settings, 'SUBURB_MERGE_SYDNEY_PILOT', False):
            return SYDNEY_PILOT_KEEP.get(suburb_slug)
    return None


# Sydney 전체 합치기 (스위치 SUBURB_MERGE_SYDNEY_ALL): 서버브 slug → 남길 페이지.
# regions/data/sydney_merge_keep.json — GSC 2026-08-13~11-12 페이지별 클릭이 더 많은 쪽
# (같으면 shuttle). 클릭 기록이 있는 206곳; 목록에 없는 서버브는 shuttle 을 남긴다.
_SYDNEY_MERGE_KEEP = None


def _sydney_merge_keep():
    global _SYDNEY_MERGE_KEEP
    if _SYDNEY_MERGE_KEEP is None:
        import json
        from pathlib import Path
        with open(Path(__file__).resolve().parent / 'data' / 'sydney_merge_keep.json') as f:
            _SYDNEY_MERGE_KEEP = json.load(f)
    return _SYDNEY_MERGE_KEEP


def suburb_url(region_slug, suburb_slug, service=SHUTTLE):
    """서버브 페이지 주소. 합쳐진 서버브는 남은 페이지 주소를 준다 (301 을 거치지 않게)."""
    service = kept_service(region_slug, suburb_slug) or service
    return f'/{region_slug}/{SERVICE_PATH[service]}/{suburb_slug}/'


def sitemap_services(region_slug, suburb_slug):
    """사이트맵에 넣을 서비스들 — 합쳐진 서버브는 남은 하나만, noindex 페이지는 뺀다."""
    kept = kept_service(region_slug, suburb_slug)
    services = (kept,) if kept else (SHUTTLE, TRANSFER)
    return tuple(s for s in services if is_indexable(region_slug, suburb_slug, s))


# ── 클릭 없는 서버브 페이지 noindex (스위치 SUBURB_NOINDEX_THIN) ──────────────────
# 11월 코어 업데이트 뒤 사이트 전체 순위가 떨어졌다 (2026-11-14~). 거의 같은 서버브 페이지가
# 1,000개 넘게 있어 "대량 템플릿 사이트"로 평가된 것으로 본다. 실제로 클릭이 나는 페이지만
# 색인에 남기고 나머지는 noindex, follow (페이지는 그대로 열리고 링크도 따라간다).
#
# 남길 목록: regions/data/suburb_index_keep.json — GSC 2026-08-13~11-12, 서버브별 클릭 합계
# (shuttle + transfer) 4회 이상인 서버브(클릭의 82%) + Sydney 시범/비교 그룹 41곳 전부.
# Sydney 는 클릭이 1회 이상 난 페이지만 (비교 그룹은 두 페이지 다, 시범 그룹은 남긴 쪽).
# MEL/GC 는 shuttle 페이지 (transfer 는 301). 149곳 200페이지.
_KEEP = None


def _keep_list():
    global _KEEP
    if _KEEP is None:
        import json
        from pathlib import Path
        path = Path(__file__).resolve().parent / 'data' / 'suburb_index_keep.json'
        with open(path) as f:
            _KEEP = json.load(f)
    return _KEEP


def is_indexable(region_slug, suburb_slug, service):
    """이 서버브 페이지를 검색 색인에 남길지. 스위치가 꺼져 있으면 전부 남긴다."""
    if not getattr(settings, 'SUBURB_NOINDEX_THIN', False):
        return True
    listed = _keep_list().get(region_slug, {}).get(suburb_slug)
    if not listed:
        return False
    # 합쳐진 서버브는 목록에 있으면 남은 한 페이지가 색인된다 (어느 쪽을 남겼든).
    kept = kept_service(region_slug, suburb_slug)
    return service == kept if kept else service in listed


def local_reviews_on(region_slug, suburb_slug, service):
    """동네 후기를 이 페이지에 보여줄지. 같은 후기가 shuttle·transfer 두 페이지에 똑같이
    나오지 않게 한 쪽에만 — 합쳐진 서버브는 남은 페이지, 아니면 shuttle 페이지."""
    if not getattr(settings, 'SUBURB_LOCAL_REVIEWS', False):
        return False
    return service == (kept_service(region_slug, suburb_slug) or SHUTTLE)
