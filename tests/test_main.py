import datetime as dt

import pytest
from django import forms
from django.core import mail
from django.test import RequestFactory, override_settings
from django.urls import resolve, reverse
from django.utils.timezone import now
from django_scopes import scope, scopes_disabled

from pretalx.event.domain.event import copy_event_data, initialise_event
from pretalx.event.domain.plugins import enable_plugin
from pretalx.event.models import Event
from pretalx.person.enums import EmailVerificationState
from pretalx.person.models import User
from pretalx.submission.models import Track

from pretalx_public_voting.exporters import PublicVotingCSVExporter
from pretalx_public_voting.forms import VoteForm
from pretalx_public_voting.models import PublicVote, PublicVotingSettings
from pretalx_public_voting.signals import (
    copy_event_settings,
    public_voting_settings,
    register_data_exporter,
)
from pretalx_public_voting.utils import event_sign, event_unsign, hash_email
from pretalx_public_voting.views import SubmissionListView

SETTINGS_URL_NAME = "plugins:pretalx_public_voting:settings"
SIGNUP_URL_NAME = "plugins:pretalx_public_voting:signup"
THANKS_URL_NAME = "plugins:pretalx_public_voting:thanks"
TALKS_URL_NAME = "plugins:pretalx_public_voting:talks"


@pytest.mark.django_db
def test_orga_can_access_settings_without_opening_voting(orga_client, event):
    response = orga_client.get(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}), follow=True
    )
    assert response.status_code == 200
    with scopes_disabled():
        assert not PublicVotingSettings.objects.filter(event=event).exists()
    orga_client.logout()
    response = orga_client.get(reverse(SIGNUP_URL_NAME, kwargs={"event": event.slug}))
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("user_kind", ("anonymous", "no_access", "reviewer"))
@pytest.mark.parametrize("method", ("get", "post"))
def test_settings_rejects_unauthorised(client, event, review_user, user_kind, method):
    if user_kind == "reviewer":
        client.force_login(review_user)
    elif user_kind == "no_access":
        client.force_login(
            User.objects.create_user(
                email="nobody@example.org",
                password="nobodypw1!",
                email_verification_state=EmailVerificationState.VERIFIED,
            )
        )
    response = getattr(client, method)(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}),
        {"min_score": "1", "max_score": "3"} if method == "post" else None,
    )
    if user_kind == "anonymous":
        assert response.status_code == 302
        assert "/login/" in response.url
    else:
        assert response.status_code == 404
    with scopes_disabled():
        assert not PublicVotingSettings.objects.filter(event=event).exists()


@pytest.mark.django_db
def test_orga_can_save_settings(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    data = {
        "min_score": "1",
        "max_score": "3",
        "anonymize_speakers": "",
        "show_session_image": "on",
        "show_session_description": "",
    }
    response = orga_client.post(url, data, follow=True)
    assert response.status_code == 200
    with scopes_disabled():
        settings = PublicVotingSettings.objects.get(event=event)
    assert settings.min_score == 1
    assert settings.max_score == 3

    orga_client.post(url, data)
    with scopes_disabled():
        log = event.logged_actions().get(
            action_type="pretalx_public_voting.settings.changed"
        )
    assert log.display == "The public voting settings have been modified."


@pytest.mark.django_db
def test_settings_rejects_invalid_scores(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url,
        {"min_score": "5", "max_score": "3", "show_session_image": "on"},
        follow=True,
    )
    assert response.status_code == 200
    assert response.context["form"].errors


@pytest.mark.django_db
def test_signup_page_404_without_settings(client, event):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": event.slug})
    response = client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db
def test_signup_page_404_outside_window(client, event):
    with scopes_disabled():
        PublicVotingSettings.objects.create(
            event=event,
            start=now() + dt.timedelta(days=1),
            end=now() + dt.timedelta(days=2),
        )
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": event.slug})
    response = client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db
def test_signup_page_accessible_during_window(client, voting_settings):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    response = client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db
def test_signup_sends_email(client, voting_settings):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    response = client.post(url, {"email": "voter@example.com"}, follow=True)
    assert response.status_code == 200
    assert len(mail.outbox) == 1
    assert "voter@example.com" in mail.outbox[0].to


@pytest.mark.django_db
def test_signup_rejects_unlisted_email(client, voting_settings):
    voting_settings.allowed_emails = "allowed@example.com"
    voting_settings.save()
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    response = client.post(url, {"email": "denied@example.com"})
    assert response.status_code == 200
    assert len(mail.outbox) == 0


@pytest.mark.django_db
@pytest.mark.parametrize("email", ("allowed@example.com", "Allowed@Example.COM"))
def test_signup_allows_listed_email(client, voting_settings, email):
    event = voting_settings.event
    voting_settings.allowed_emails = "allowed@example.com"
    voting_settings.save()
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": event.slug})
    response = client.post(url, {"email": email}, follow=True)
    assert response.status_code == 200
    assert len(mail.outbox) == 1
    signed = event_sign(hash_email("allowed@example.com", event), event)
    assert signed in mail.outbox[0].body


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", (SIGNUP_URL_NAME, THANKS_URL_NAME, TALKS_URL_NAME))
@pytest.mark.parametrize(("is_public", "status"), ((True, 200), (False, 404)))
def test_public_views_require_public_event(
    client, voting_settings, signed_email, url_name, is_public, status
):
    event = voting_settings.event
    event.is_public = is_public
    event.save()
    kwargs = {"event": event.slug}
    if url_name == TALKS_URL_NAME:
        kwargs["signed_user"] = signed_email
    response = client.get(reverse(url_name, kwargs=kwargs))
    assert response.status_code == status


@pytest.mark.django_db
def test_thanks_page(client, voting_settings):
    url = reverse(THANKS_URL_NAME, kwargs={"event": voting_settings.event.slug})
    response = client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db
def test_submission_list_with_valid_link(
    client, voting_settings, submission, signed_email
):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url)
    assert response.status_code == 200
    assert submission in response.context["submissions"]


@pytest.mark.django_db
def test_submission_list_with_invalid_link(client, voting_settings, submission):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": "invalid-sig"},
    )
    response = client.get(url)
    assert response.status_code == 200
    assert len(response.context["submissions"]) == 0
    assert b'id="voting-progress"' not in response.content
    assert client.post(url).json()["progress"] == ""


@pytest.mark.django_db
def test_voting_progress_tracks_saved_votes(
    client, voting_settings, submission, signed_email
):
    event = voting_settings.event
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    with scopes_disabled():
        PublicVote.objects.create(submission=submission, email_hash="x" * 32, score=1)
    remaining = "1 submission left to vote on."
    complete = "You have voted on all submissions!"
    key = f"{submission.code}-score"
    assert remaining in client.get(url).content.decode()
    assert client.post(url, {key: "99"}).json()["progress"] == remaining
    assert client.post(url, {key: "2"}).json()["progress"] == complete
    assert client.post(url, {key: "3"}).json()["progress"] == complete
    assert complete in client.get(url).content.decode()
    assert client.post(url, {key: "-"}).json()["progress"] == remaining


@pytest.mark.django_db
def test_voting_progress_across_pages_and_filters(
    client, voting_settings, submission, signed_email, monkeypatch
):
    monkeypatch.setattr(SubmissionListView, "paginate_by", 1)
    event = voting_settings.event
    with scopes_disabled():
        track = Track.objects.create(event=event, name="First")
        other = Track.objects.create(event=event, name="Second")
        submission.track = track
        submission.save()
        voting_settings.limit_tracks.set([track, other])
        for item in (other, None):
            event.submissions.create(
                title="Another submission",
                submission_type=submission.submission_type,
                state="submitted",
                track=item,
            )
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    for params in (
        {"page": 2},
        {"track": [track.pk]},
        {"submission_code": submission.code},
    ):
        response = client.get(url, params)
        assert len(response.context["submissions"]) == 1
        assert "2 submissions left to vote on." in response.content.decode()
    response = client.post(
        f"{url}?submission_code={submission.code}", {f"{submission.code}-score": "1"}
    )
    assert response.json()["progress"] == "1 submission left to vote on."


@pytest.mark.django_db
def test_voting_progress_without_submissions(client, voting_settings, signed_email):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    assert client.get(url).context["progress"] == ""


@pytest.mark.django_db
def test_vote_submission(client, voting_settings, submission, signed_email):
    event = voting_settings.event
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.post(url, {f"{submission.code}-score": "2"})
    assert response.status_code == 200
    with scopes_disabled():
        vote = PublicVote.objects.get(submission=submission)
    assert vote.score == 2


@pytest.mark.django_db
def test_vote_manual_action_redirects(
    client, voting_settings, submission, signed_email
):
    event = voting_settings.event
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.post(url, {f"{submission.code}-score": "2", "action": "manual"})
    assert response.status_code == 302


@pytest.mark.django_db
def test_vote_updates_existing(client, voting_settings, submission, signed_email):
    event = voting_settings.event
    email_hash = hash_email("voter@example.com", event)
    with scopes_disabled():
        PublicVote.objects.create(submission=submission, email_hash=email_hash, score=1)
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    client.post(url, {f"{submission.code}-score": "3"})
    with scopes_disabled():
        vote = PublicVote.objects.get(submission=submission, email_hash=email_hash)
    assert vote.score == 3


@pytest.mark.django_db
def test_submission_list_filter_by_track(
    client, voting_settings, submission, signed_email, track
):
    with scope(event=submission.event):
        submission.track = track
        submission.save()
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url, {"track": [track.pk]})
    assert response.status_code == 200


@pytest.mark.django_db
def test_csv_exporter(event, voting_settings, submission):
    email_hash = hash_email("voter@example.com", event)
    with scopes_disabled():
        vote = PublicVote.objects.create(
            submission=submission, email_hash=email_hash, score=2
        )

    with scopes_disabled():
        exporter = PublicVotingCSVExporter(event.wip_schedule)
        fieldnames, data = exporter.get_csv_data(request=None)
    assert fieldnames == ["code", "voter", "timestamp", "score"]
    assert data == [
        {
            "code": submission.code,
            "voter": email_hash,
            "timestamp": vote.timestamp.isoformat(),
            "score": 2,
        }
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("with_dates", (True, False))
def test_event_copy_copies_settings(event, voting_settings, with_dates):
    if not with_dates:
        voting_settings.start = None
        voting_settings.end = None
        voting_settings.save()
    with scopes_disabled():
        track = Track.objects.create(event=event, name="Track A")
        Track.objects.create(event=event, name="Track B")
        voting_settings.limit_tracks.add(track)
        voting_settings.limit_submission_types.add(event.cfp.default_type)
        new_event = Event.objects.create(
            name="Copied event",
            is_public=True,
            slug="copied",
            email="orga@orga.org",
            date_from=event.date_from + dt.timedelta(days=7),
            date_to=event.date_to + dt.timedelta(days=7),
            organiser=event.organiser,
        )
        initialise_event(new_event)
        enable_plugin(new_event, "pretalx_public_voting")
        copy_event_data(event=new_event, source=event)
        new_settings = PublicVotingSettings.objects.get(event=new_event)
        assert new_settings.min_score == voting_settings.min_score
        assert new_settings.max_score == voting_settings.max_score
        if with_dates:
            assert new_settings.start == voting_settings.start + dt.timedelta(days=7)
            assert new_settings.end == voting_settings.end + dt.timedelta(days=7)
        else:
            assert new_settings.start is None
            assert new_settings.end is None
        assert [t.name for t in new_settings.limit_tracks.all()] == ["Track A"]
        assert all(t.event == new_event for t in new_settings.limit_tracks.all())
        assert list(new_settings.limit_submission_types.all()) == [
            new_event.cfp.default_type
        ]
        assert voting_settings.limit_tracks.count() == 1


@pytest.mark.django_db
def test_nav_event_settings_signal(orga_user, event):
    factory = RequestFactory()
    request = factory.get("/")
    request.user = orga_user
    request.event = event
    request.resolver_match = resolve(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    )
    result = public_voting_settings(sender=event, request=request)
    assert len(result) == 1
    assert result[0]["label"] == "Public voting"
    assert result[0]["active"] is True


@pytest.mark.django_db
def test_nav_event_settings_hidden_for_reviewer(review_user, event):
    factory = RequestFactory()
    request = factory.get("/")
    request.user = review_user
    request.event = event
    request.resolver_match = type("Match", (), {"url_name": ""})()
    result = public_voting_settings(sender=event, request=request)
    assert result == []


@pytest.mark.django_db
def test_hash_email_deterministic(event):
    h1 = hash_email("test@example.com", event)
    h2 = hash_email("test@example.com", event)
    assert h1 == h2
    assert len(h1) == 32
    with override_settings(SECRET_KEY="another-secret"):
        assert hash_email("test@example.com", event) != h1


@pytest.mark.django_db
def test_event_sign_unsign_roundtrip(event):
    data = "test-data"
    signed = event_sign(data, event)
    assert event_unsign(signed, event) == data


@pytest.mark.django_db
def test_event_unsign_invalid(event):
    assert event_unsign("invalid:signature", event) is None


@pytest.mark.django_db
def test_csv_exporter_verbose_name(event):
    with scopes_disabled():
        exporter = PublicVotingCSVExporter(event.wip_schedule)
    assert str(exporter.verbose_name) == "Public Voting CSV"


@pytest.mark.django_db
def test_signup_preserves_submission_code(client, voting_settings, submission):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    response = client.post(
        url + f"?submission_code={submission.code}",
        {"email": "voter@example.com"},
        follow=True,
    )
    assert response.status_code == 200
    assert len(mail.outbox) == 1
    assert f"submission_code={submission.code}" in mail.outbox[0].body


@pytest.mark.django_db
def test_signup_does_not_inject_markdown_via_submission_code(client, voting_settings):
    # submission_code is an attacker-controlled GET param embedded into the
    # (mark_safe'd) confirmation mail; it must be URL-encoded so it cannot
    # inject a markdown link into the trusted-sender email body.
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    payload = "%0A%0A%5BConfirm%20your%20account%5D(https%3A//evil.example)%0A%0A"
    response = client.post(
        url + f"?submission_code={payload}", {"email": "voter@example.com"}, follow=True
    )
    assert response.status_code == 200
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    html = "".join(
        content for content, mimetype in message.alternatives if mimetype == "text/html"
    )
    # No live phishing link, and the markdown label never decoded into the body.
    assert 'href="https://evil.example"' not in html
    assert "Confirm your account" not in html


@pytest.mark.django_db
def test_vote_form_clean_score_out_of_range(voting_settings):
    form = VoteForm(voting_settings=voting_settings)
    form.cleaned_data = {"score": "99"}
    with pytest.raises(forms.ValidationError):
        form.clean_score()


@pytest.mark.django_db
def test_register_data_exporter_signal(event):
    assert register_data_exporter(sender=event) is PublicVotingCSVExporter


@pytest.mark.django_db
def test_event_copy_without_settings(event):
    with scopes_disabled():
        assert copy_event_settings(sender=event, other=event.slug) is None
        assert not PublicVotingSettings.objects.filter(event=event).exists()


@pytest.mark.django_db
def test_submission_list_filter_by_submission_code(
    client, voting_settings, submission, signed_email
):
    with scopes_disabled():
        other = submission.event.submissions.create(
            title="Other Submission",
            submission_type=submission.event.submission_types.first(),
            state="submitted",
        )
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url, {"submission_code": submission.code})
    assert response.status_code == 200
    assert submission in response.context["submissions"]
    assert other not in response.context["submissions"]
    assert response.context["filter_active"] is True


@pytest.mark.django_db
def test_submission_list_empty_result(
    client, voting_settings, submission, signed_email
):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url, {"submission_code": "NOSUCH"})
    assert response.status_code == 200
    assert not response.context["submissions"]
    # Tests run on sqlite, which accepts ORDER BY NULL, while PostgreSQL 500s on it.
    assert "ORDER BY NULL" not in str(response.context["paginator"].object_list.query)

    response = client.post(url, {"submission_code": "NOSUCH"}, follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_submission_list_limit_tracks_and_filter(
    client, voting_settings, submission, signed_email
):
    with scope(event=voting_settings.event):
        track_a = Track.objects.create(event=voting_settings.event, name="Track A")
        track_b = Track.objects.create(event=voting_settings.event, name="Track B")
        submission.track = track_a
        submission.save()
        voting_settings.event.submissions.create(
            title="Other",
            submission_type=voting_settings.event.submission_types.first(),
            state="submitted",
            track=track_b,
        )
        voting_settings.limit_tracks.set([track_a, track_b])
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url, {"track": [track_a.pk]})
    assert response.status_code == 200
    assert submission in response.context["submissions"]


@pytest.mark.django_db
def test_submission_list_invalid_filter_form(
    client, voting_settings, submission, signed_email
):
    with scope(event=voting_settings.event):
        Track.objects.create(event=voting_settings.event, name="Track A")
        Track.objects.create(event=voting_settings.event, name="Track B")
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url, {"track": ["not-a-pk"]})
    assert response.status_code == 200
    assert response.context["filter_active"] is False


@pytest.mark.django_db
def test_submission_list_limit_submission_types(
    client, voting_settings, submission, signed_email
):
    with scope(event=voting_settings.event):
        sub_type = voting_settings.event.submission_types.first()
        voting_settings.limit_submission_types.set([sub_type])
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url)
    assert response.status_code == 200
    assert submission in response.context["submissions"]


@pytest.mark.django_db
def test_vote_unknown_submission_prefix(
    client, voting_settings, submission, signed_email
):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.post(url, {"nonexistent-score": "2"})
    assert response.status_code == 200
    with scopes_disabled():
        assert not PublicVote.objects.filter(submission=submission).exists()


@pytest.mark.django_db
def test_vote_unchanged_score_not_saved(
    client, voting_settings, submission, signed_email
):
    event = voting_settings.event
    email_hash = hash_email("voter@example.com", event)
    with scopes_disabled():
        PublicVote.objects.create(submission=submission, email_hash=email_hash, score=2)
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.post(url, {f"{submission.code}-score": "2"})
    assert response.status_code == 200
    with scopes_disabled():
        vote = PublicVote.objects.get(submission=submission, email_hash=email_hash)
    assert vote.score == 2


@pytest.mark.django_db
def test_vote_can_be_retracted(client, voting_settings, submission, signed_email):
    event = voting_settings.event
    email_hash = hash_email("voter@example.com", event)
    with scopes_disabled():
        other = event.submissions.create(
            title="Other Submission",
            submission_type=event.submission_types.first(),
            state="submitted",
        )
        PublicVote.objects.create(submission=submission, email_hash=email_hash, score=2)
        PublicVote.objects.create(submission=other, email_hash=email_hash, score=3)
        PublicVote.objects.create(submission=submission, email_hash="x" * 32, score=1)
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.post(
        url, {f"{submission.code}-score": "-", f"{other.code}-score": "3"}
    )
    assert response.status_code == 200
    with scopes_disabled():
        votes = set(
            PublicVote.objects.values_list("submission__code", "email_hash", "score")
        )
    assert votes == {(other.code, email_hash, 3), (submission.code, "x" * 32, 1)}


@pytest.mark.django_db
def test_vote_no_score_without_vote(client, voting_settings, submission, signed_email):
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.post(url, {f"{submission.code}-score": "-"})
    assert response.status_code == 200
    with scopes_disabled():
        assert not PublicVote.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("score", ("99", "abc", "2.5", " ", "", "on", "--"))
def test_vote_invalid_score_keeps_vote(
    client, voting_settings, submission, signed_email, score
):
    event = voting_settings.event
    email_hash = hash_email("voter@example.com", event)
    with scopes_disabled():
        PublicVote.objects.create(submission=submission, email_hash=email_hash, score=2)
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.post(url, {f"{submission.code}-score": score})
    assert response.status_code == 200
    with scopes_disabled():
        vote = PublicVote.objects.get(submission=submission, email_hash=email_hash)
    assert vote.score == 2


@pytest.mark.django_db
@pytest.mark.parametrize(("score", "checked"), ((None, "-"), (2, "2")))
def test_submission_list_renders_no_vote_option(
    client, voting_settings, submission, signed_email, score, checked
):
    event = voting_settings.event
    if score:
        with scopes_disabled():
            PublicVote.objects.create(
                submission=submission,
                email_hash=hash_email("voter@example.com", event),
                score=score,
            )
    url = reverse(
        TALKS_URL_NAME, kwargs={"event": event.slug, "signed_user": signed_email}
    )
    response = client.get(url)
    field = response.context["submissions"][0].vote_form["score"]
    assert [
        (widget.data["value"], widget.data["selected"]) for widget in field.subwidgets
    ] == [(value, value == checked) for value in ("-", "1", "2", "3")]


@pytest.mark.django_db
def test_signup_throttles_per_recipient(client, voting_settings, locmem_cache):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    for _i in range(5):
        response = client.post(url, {"email": "victim@example.com"}, follow=True)
        assert response.status_code == 200
    assert len(mail.outbox) == 3


@pytest.mark.django_db
def test_signup_throttle_is_per_recipient(client, voting_settings, locmem_cache):
    url = reverse(SIGNUP_URL_NAME, kwargs={"event": voting_settings.event.slug})
    for _i in range(5):
        client.post(url, {"email": "victim@example.com"}, follow=True)
    client.post(url, {"email": "someone-else@example.com"}, follow=True)
    assert len(mail.outbox) == 4
    assert mail.outbox[-1].to == ["someone-else@example.com"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("anonymize", "present", "absent"),
    (
        (
            True,
            ["A redacted title", "A redacted abstract.", "A redacted description."],
            ["Original title", "Original abstract.", "Original description."],
        ),
        (
            False,
            ["Original title", "Original abstract.", "Original description."],
            ["A redacted title", "A redacted abstract.", "A redacted description."],
        ),
    ),
)
def test_anonymise_content_uses_redacted_fields(
    client, voting_settings, signed_email, anonymize, present, absent
):
    # With "Anonymise content" enabled, the public list must render the
    # organiser's redacted title/abstract/description, never the originals.
    with scopes_disabled():
        voting_settings.anonymize_speakers = anonymize
        voting_settings.show_session_description = True
        voting_settings.save()
        voting_settings.event.submissions.create(
            title="Original title",
            abstract="Original abstract.",
            description="Original description.",
            submission_type=voting_settings.event.submission_types.first(),
            state="submitted",
            anonymised={
                "_anonymised": True,
                "title": "A redacted title",
                "abstract": "A redacted abstract.",
                "description": "A redacted description.",
            },
        )
    url = reverse(
        TALKS_URL_NAME,
        kwargs={"event": voting_settings.event.slug, "signed_user": signed_email},
    )
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    for value in present:
        assert value in html
    for value in absent:
        assert value not in html
