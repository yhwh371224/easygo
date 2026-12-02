from django.shortcuts import redirect, render
from django.conf import settings
from regions.models import Region
from regions.models.airport import Airport


def sovereign_chauffeurs_v2(request): 
    return render(request, 'basecamp/sovereign_chauffeurs_v2.html')

def blackglide(request):
    # 네비 "Corporate & Business" 페이지: blackglide.com.au 홈 화면 사본 (2026-12-02, 사장님 요청 —
    # 다른 사이트로 넘어가지 않고 여기서 보이게). canonical 은 blackglide.com.au — 중복 콘텐츠는
    # 원본 쪽으로 몰아준다. 폼은 여정만 BlackGlide /inquiry/ 로 넘긴다 (basecamp/blackglide.html).
    return render(request, 'basecamp/blackglide.html')

def about_us(request): 
    # send_notice_email.delay('about_us accessed', 'about_us accessed', RECIPIENT_EMAIL)
    return render(request, 'basecamp/pages/about_us.html', _facts_context())


def _facts_context():
    from basecamp.business_facts import stats
    return {'numbers': stats()}


def company(request):
    """예전 회사 정보 페이지 — About 페이지와 겹쳐서 합쳤다 (2026-11-28)."""
    return redirect('/about_us/#company-information', permanent=True)

def arrival_guide(request): 
    return render(request, 'basecamp/pages/arrival_guide.html')

def booking(request):
    return redirect('/sydney/inquiry/')

def confirmation_multiplebookings(request): 
    return render(request, 'basecamp/confirmation_multiplebookings.html')

def confirm_booking(request):
    return render(request, 'basecamp/booking/confirm_booking.html')

def confirm_booking_prepay(request):
    return render(request, 'basecamp/booking/confirm_booking_prepay.html')

def contact_form(request):
    return render(request, 'basecamp/pages/contact_form.html')

def cruise_inquiry(request):
    return render(request, 'basecamp/booking/cruise_inquiry.html', {
        "active_regions": Region.objects.filter(is_active=True, is_coming_soon=False).order_by('name'),
    })

def error(request): 
    return render(request, 'basecamp/error/error.html')

def email_dispatch(request): 
    return render(request, 'basecamp/email/email_dispatch.html')

def email_error_confirmbooking(request): 
    return render(request, 'basecamp/email/email_error_confirmbooking.html')

def home_error(request): 
    return render(request, 'basecamp/error/home_error.html')

def inquiry_done(request):
    return render(request, 'basecamp/inquiry_done.html')

def information(request): 
    return render(request, 'basecamp/pages/information.html')

def invoice(request): 
    return render(request, 'basecamp/invoice.html')

def invoice_details(request): 
    return render(request, 'basecamp/invoice_details.html')

def meeting_point(request):
    return render(request, 'basecamp/pages/meeting_point.html')

def payment_cancel(request): 
    return render(request, 'basecamp/payments/payment_cancel.html')

def payment_options(request):
    return render(request, 'basecamp/payments/payment_options.html')

def payment_options1(request): 
    return render(request, 'basecamp/payments/payment_options1.html')

def p2p_single(request):
    return render(request, 'basecamp/booking/p2p_single.html')

def privacy(request):
    return render(request, 'basecamp/pages/privacy.html')

def rebook(request):
    return render(request, 'basecamp/pages/rebook.html')

def return_cruise_fields(request): 
    return render(request, 'basecamp/layouts/return_cruise_fields.html')

def return_flight_fields(request): 
    return render(request, 'basecamp/layouts/return_flight_fields.html')

def return_trip(request): 
    return render(request, 'basecamp/booking/return_trip.html')

def sending_email_first(request): 
    return render(request, 'basecamp/email/sending_email_first.html')

def sending_email_second(request): 
    return render(request, 'basecamp/email/sending_email_second.html')

def sending_email_input_data(request): 
    return render(request, 'basecamp/email/sending_email_input_data.html')

def success(request): 
    return render(request, 'basecamp/layouts/success.html')

def sydney_airport_shuttle(request):
    return render(request, 'basecamp/pillars/sydney_airport_shuttle.html')

def sydney_airport_transfer(request):
    return render(request, 'basecamp/pillars/sydney_airport_transfer.html')

def sydney_cruise_transfer(request):
    from easygo_review.review_region import cached_service_reviews
    return render(request, 'basecamp/pillars/sydney_cruise_transfer.html', {
        'reviews': cached_service_reviews('cruise', 'sydney'),
        'reviews_title': 'What our cruise customers say',
    })

def service(request):
    return render(request, 'basecamp/pages/service.html')

def terms(request):
    return render(request, 'basecamp/pages/terms.html')

def wrong_date_today(request): 
    return render(request, 'basecamp/error/wrong_date_today.html')