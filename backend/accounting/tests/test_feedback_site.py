"""«✅ Fikr olindi» on the site: a feedback taken by phone (no screenshot) or with an
uploaded picture moves the row to «Olindi» — before, only the bot's screenshot did."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from accounting.models import ClientFeedback

pytestmark = pytest.mark.django_db

PERMS = ("accounting.view_clientfeedback", "accounting.change_clientfeedback")


@pytest.fixture
def fb(members):
    return ClientFeedback.objects.create(order_ref="415", client="Aziza", status="asked")


def url(fb):
    return f"/api/v1/finance/feedback/{fb.id}/receive/"


def test_text_only_marks_received_and_tells_admins(api, fb, bot_events):
    client = api(*PERMS, name="Maftuna")
    r = client.post(url(fb), {"text": "Hammasi zo'r, rahmat"}, format="multipart")
    assert r.status_code == 200, r.data
    fb.refresh_from_db()
    assert fb.status == "received" and fb.received_by == "Maftuna"
    assert fb.text == "Hammasi zo'r, rahmat" and fb.received_date is not None
    assert fb.screenshot_url == ""
    ev = bot_events.one("finance.feedback_received")
    assert ev["feedback"]["status"] == "received" and ev["file_id"] == ""
    assert ev["by_name"] == "Maftuna (sayt)" and ev["caption"] == "Hammasi zo'r, rahmat"
    # it is now under «✅ Olindi», no longer under «⏳ Kutilmoqda»
    asked = client.get("/api/v1/finance/feedback/?status=asked").data
    received = client.get("/api/v1/finance/feedback/?status=received").data
    assert asked["count"] == 0 and received["results"][0]["id"] == fb.id


def test_screenshot_is_stored_with_its_extension(api, fb, bot_events, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    client = api(*PERMS)
    pic = SimpleUploadedFile("shot.PNG", b"\x89PNG fake", content_type="image/png")
    r = client.post(url(fb), {"file": pic}, format="multipart")
    assert r.status_code == 200, r.data
    fb.refresh_from_db()
    assert fb.status == "received" and fb.screenshot_url.endswith(".png")
    assert (tmp_path / "finance" / "feedback" / "415.png").read_bytes() == b"\x89PNG fake"


def test_needs_text_or_picture_and_an_image(api, fb, bot_events):
    client = api(*PERMS)
    assert client.post(url(fb), {"text": "  "}, format="multipart").status_code == 400
    doc = SimpleUploadedFile("a.pdf", b"%PDF", content_type="application/pdf")
    assert client.post(url(fb), {"file": doc}, format="multipart").status_code == 400
    fb.refresh_from_db()
    assert fb.status == "asked" and not bot_events


def test_twice_is_refused(api, fb, bot_events):
    client = api(*PERMS)
    assert client.post(url(fb), {"text": "a"}, format="multipart").status_code == 200
    r = client.post(url(fb), {"text": "b"}, format="multipart")
    assert r.status_code == 400
    fb.refresh_from_db()
    assert fb.text == "a"


def test_view_only_user_cannot_mark(api, fb, bot_events):
    client = api("accounting.view_clientfeedback")
    assert client.post(url(fb), {"text": "a"}, format="multipart").status_code == 403
    fb.refresh_from_db()
    assert fb.status == "asked"
