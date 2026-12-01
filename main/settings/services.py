from decouple import config


# PayPal
PAYPAL_MODE = 'live'
PAYPAL_CLIENT_ID = config('PAYPAL_CLIENT_ID')

# Which provider customer online payment uses: 'paypal' or 'stripe'.
# Drives /payonline/ and the post-confirm (prepay) redirect. Change it in .env
# and restart gunicorn — no code edit needed.
ONLINE_PAYMENT_PROVIDER = config('ONLINE_PAYMENT_PROVIDER', default='paypal').strip().lower()
PAYPAL_CLIENT_SECRET = config('PAYPAL_CLIENT_SECRET')
PAYPAL_RECEIVER_EMAIL = config('PAYPAL_RECEIVER_EMAIL')
# Every PayPal account whose IPNs /paypal_ipn/ should accept; IPNs addressed to
# any other receiver are discarded (PayPal verifies them all as VERIFIED).
# info@easygoshuttle.com.au is the owner's second PayPal account — it sent real
# payment/refund IPNs here (e.g. 2026-09-14), so it stays accepted.
PAYPAL_RECEIVER_EMAILS = [PAYPAL_RECEIVER_EMAIL] + [
    e.strip() for e in config(
        'PAYPAL_EXTRA_RECEIVER_EMAILS', default='info@easygoshuttle.com.au',
    ).split(',') if e.strip()
]
PAYPAL_IPN_URL = 'https://easygoshuttle.com.au/paypal_ipn/'

# Stripe
STRIPE_MODE = 'live'
STRIPE_LIVE_SECRET_KEY = config('STRIPE_LIVE_SECRET_KEY')
STRIPE_WEBHOOK_SECRET = config('STRIPE_WEBHOOK_SECRET')
STRIPE_PUBLIC_KEY = config('STRIPE_PUBLIC_KEY')

# Cloudflare Turnstile
CLOUDFLARE_TURNSTILE_SITE_KEY = config('CLOUDFLARE_TURNSTILE_SITE_KEY')
CLOUDFLARE_TURNSTILE_SECRET_KEY = config('CLOUDFLARE_TURNSTILE_SECRET_KEY')

# Anthropic / AI
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY')
# AI reply drafts only (Gmail watch/classification keep running). Drafts use the current email only (no thread history).
EMAIL_AI_DRAFTS_ENABLED = config('EMAIL_AI_DRAFTS_ENABLED', default=False, cast=bool)
EMAIL_AI_DUAL_MODE = config('EMAIL_AI_DUAL_MODE', default=False, cast=bool)
EMAIL_AI_OPENAI_ONLY = config('EMAIL_AI_OPENAI_ONLY', default=False, cast=bool)
# If True, emails with no airport keywords still get a cheap one-shot AIRPORT/OTHER LLM gate
# before skipping (extra API cost; default off for strict keyword-only gating).
EMAIL_AI_CLASSIFIER_FALLBACK = config('EMAIL_AI_CLASSIFIER_FALLBACK', default=False, cast=bool)

# Telegram
TELEGRAM_BOT_TOKEN = config('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = config('TELEGRAM_CHAT_ID')
# 드라이버 전용 봇(픽업 2시간 전 알림 + 확인 버튼). 관리자 알림 봇과 분리 —
# 드라이버에게 보이는 봇이고, 이 토큰은 공개 webhook 뒤에 있기 때문.
# 비어 있으면 driver_pickup_reminder 는 아무것도 하지 않고 대시보드 연결 버튼도 숨는다.
TELEGRAM_DRIVER_BOT_TOKEN = config('TELEGRAM_DRIVER_BOT_TOKEN', default='')
TELEGRAM_DRIVER_BOT_USERNAME = config('TELEGRAM_DRIVER_BOT_USERNAME', default='')
# setWebhook 의 secret_token. 비어 있으면 webhook 은 모든 요청을 거절한다(fail closed).
TELEGRAM_DRIVER_WEBHOOK_SECRET = config('TELEGRAM_DRIVER_WEBHOOK_SECRET', default='')

# Unsplash
UNSPLASH_ACCESS_KEY = config('UNSPLASH_ACCESS_KEY')
UNSPLASH_SECRET_KEY = config('UNSPLASH_SECRET_KEY')

# OpenAI
OPENAI_API_KEY = config('OPENAI_API_KEY')

# Google My Business
GMB_OAUTH_CLIENT_FILE = config('GMB_OAUTH_CLIENT_FILE', default='')
GMB_TOKEN_FILE = config('GMB_TOKEN_FILE', default='')
GMB_ACCOUNT_NAME = config('GMB_ACCOUNT_NAME', default='')
GMB_LOCATION_NAME = config('GMB_LOCATION_NAME', default='')

# Twilio
TWILIO_ACCOUNT_SID = config('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN = config('TWILIO_AUTH_TOKEN')
TWILIO_MESSAGING_SERVICE_SID = config('TWILIO_MESSAGING_SERVICE_SID')
TWILIO_WHATSAPP_FROM = config('TWILIO_WHATSAPP_FROM')

# Bird
BIRD_API_KEY = config('BIRD_API_KEY')
BIRD_NUMBER = config('BIRD_NUMBER')
BIRD_WORKSPACE_ID = config('BIRD_WORKSPACE_ID')
BIRD_CHANNEL_ID = config('BIRD_CHANNEL_ID')
BIRD_VOICE_CHANNEL_ID = config('BIRD_VOICE_CHANNEL_ID')

# Every number sync_bird_channels may wire to this site (comma-separated
# E.164); BIRD_NUMBER is always included. The Bird workspace is shared with
# BlackGlide, so anything not listed here — BlackGlide's numbers — is left
# alone. A newly bought easygo number must be added here before syncing.
BIRD_OWN_NUMBERS = config(
    'BIRD_OWN_NUMBERS', default='',
    cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
)

# Bird signs each webhook over the URL it was registered with, so subscription
# creation and signature verification must build that URL the same way — both
# read this base. Getting it wrong rejects every webhook, so it is one setting,
# not two.
BIRD_WEBHOOK_BASE_URL = config(
    'BIRD_WEBHOOK_BASE_URL',
    default='https://easygoshuttle.com.au',
).rstrip('/')

# Empty disables verification (endpoints stay open). Set it before running
# `manage.py sync_bird_channels`, which stamps it onto every subscription.
BIRD_WEBHOOK_SIGNING_KEY = config('BIRD_WEBHOOK_SIGNING_KEY', default='')

# Enforcement is a separate switch on purpose. Subscriptions created before the
# key existed send no signature, so turning verification on at the same moment
# the key lands would 403 every call. Deploy with this off, run
# sync_bird_channels, confirm the logs show signatures validating, then turn it
# on. While off, a bad signature is still rejected — only a missing one passes.
BIRD_WEBHOOK_REQUIRE_SIGNATURE = config(
    'BIRD_WEBHOOK_REQUIRE_SIGNATURE', default=False, cast=bool,
)

# Honeypot
HONEYPOT_FIELD_NAME = 'phone_verify'
HONEYPOT_VALUE = ''

# Google
GOOGLE_REVIEW_URL = config('GOOGLE_REVIEW_URL')
GOOGLE_MAPS_API_KEY = config('GOOGLE_MAPS_API_KEY', default='')
# Places API (New) for refresh_google_rating. The Maps key (EasyGo-Calendar
# project, IP-restricted) has Places API (New) enabled, so it is the default.
GOOGLE_PLACES_API_KEY = config('GOOGLE_PLACES_API_KEY', default='') or GOOGLE_MAPS_API_KEY
# Public place ID of the EasyGo Airport Shuttle Business Profile (service-area business).
GOOGLE_PLACE_ID = config('GOOGLE_PLACE_ID', default='ChIJgScpoZGnEmsRo1T_fWF7Ato')

# SEO 실험 스위치 (regions/suburb_merge.py). 기본 꺼짐 — 12월 코어 업데이트 완료 + 1주 뒤에
# vultr .env 에서 켠다. 합치기와 동네 후기는 같은 날 켜지 않는다 (효과를 구분하려고).
SUBURB_MERGE_MEL_GC = config('SUBURB_MERGE_MEL_GC', default=False, cast=bool)
SUBURB_MERGE_SYDNEY_PILOT = config('SUBURB_MERGE_SYDNEY_PILOT', default=False, cast=bool)
# Sydney 전체 shuttle/transfer 합치기 (2026-12-02, 시범 결과를 기다리지 않음). 켜면 PILOT 보다 우선.
SUBURB_MERGE_SYDNEY_ALL = config('SUBURB_MERGE_SYDNEY_ALL', default=False, cast=bool)
SUBURB_LOCAL_REVIEWS = config('SUBURB_LOCAL_REVIEWS', default=False, cast=bool)
# 클릭 없는 서버브 페이지 noindex — 남길 목록은 regions/data/suburb_index_keep.json.
SUBURB_NOINDEX_THIN = config('SUBURB_NOINDEX_THIN', default=False, cast=bool)
