import random

from django.contrib import messages
from django.core.cache import cache
from django.db.models import Case, Count, OuterRef, Q, Subquery, When
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views.generic.base import TemplateView
from django.views.generic.edit import FormView
from django.views.generic.list import ListView
from django_context_decorator import context

from pretalx.cfp.views.event import EventPageMixin
from pretalx.common.views.mixins import PermissionRequired
from pretalx.submission.models import Submission, SubmissionStates

from .exporters import PublicVotingCSVExporter
from .forms import (
    PublicVotingFilterForm,
    PublicVotingSettingsForm,
    SignupForm,
    VoteForm,
)
from .models import PublicVote, PublicVotingSettings
from .utils import event_unsign, hash_email

# Throttle unauthenticated signups to prevent spam
SIGNUP_RATE_LIMIT_WINDOW = 3600  # seconds
SIGNUP_RATE_LIMIT_THRESHOLD = 3  # confirmation mails per recipient per window


class PublicVotingRequired(EventPageMixin):
    @context
    @cached_property
    def voting_settings(self):
        return PublicVotingSettings.for_event(self.request.event)

    def dispatch(self, request, *args, **kwargs):
        if not self.voting_settings:
            raise Http404
        start = self.voting_settings.start
        end = self.voting_settings.end

        _now = now()
        start_valid = (not start) or _now > start
        end_valid = (not end) or _now < end
        if not start_valid or not end_valid:
            raise Http404
        return super().dispatch(request, *args, **kwargs)


class SignupView(PublicVotingRequired, FormView):
    template_name = "pretalx_public_voting/signup.html"
    form_class = SignupForm

    def get_success_url(self):
        return reverse("plugins:pretalx_public_voting:thanks", kwargs=self.kwargs)

    def get_form_kwargs(self):
        result = super().get_form_kwargs()
        result["event"] = self.request.event
        result["voting_settings"] = self.voting_settings
        result["submission_code"] = self.request.GET.get("submission_code")
        return result

    def form_valid(self, form):
        if not self.is_rate_limited(form.cleaned_data["email"]):
            form.send_email()
        # Report success to prevent leaking the throttle
        return super().form_valid(form)

    def is_rate_limited(self, email):
        key = f"pretalx_public_voting_signup_{self.request.event.pk}_{hash_email(email, self.request.event)}"
        if (cache.get(key) or 0) >= SIGNUP_RATE_LIMIT_THRESHOLD:
            return True
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, SIGNUP_RATE_LIMIT_WINDOW)
        return False


class ThanksView(PublicVotingRequired, TemplateView):
    template_name = "pretalx_public_voting/thanks.html"


class SubmissionListView(PublicVotingRequired, ListView):
    model = Submission
    template_name = "pretalx_public_voting/submission_list.html"
    paginate_by = 20
    context_object_name = "submissions"

    @context
    @cached_property
    def hashed_email(self):
        signed_user = self.kwargs.get("signed_user")
        return signed_user and event_unsign(signed_user, self.request.event)

    @cached_property
    def filter_form(self):
        limit_tracks = self.voting_settings.limit_tracks.all()
        return PublicVotingFilterForm(
            data=self.request.GET, event=self.request.event, limit_tracks=limit_tracks
        )

    @cached_property
    def eligible_submissions(self):
        # Count the entire ballot, regardless of pagination or voter filters.
        base_qs = self.request.event.submissions.filter(
            state=SubmissionStates.SUBMITTED
        )
        tracks = self.voting_settings.limit_tracks.all()
        if tracks:
            base_qs = base_qs.filter(track__in=tracks)
        submission_types = self.voting_settings.limit_submission_types.all()
        if submission_types:
            base_qs = base_qs.filter(submission_type__in=submission_types)

        votes = PublicVote.objects.filter(
            email_hash=self.hashed_email, submission_id=OuterRef("pk")
        ).values("score")
        return base_qs.annotate(score=Subquery(votes))

    def voting_progress(self):
        if not self.hashed_email:
            return ""
        counts = self.eligible_submissions.aggregate(
            total=Count("pk"), remaining=Count("pk", filter=Q(score__isnull=True))
        )
        if not counts["total"]:
            return ""
        if not counts["remaining"]:
            return _("You have voted on all submissions!")
        return (
            ngettext(
                "%(remaining)d submission left to vote on.",
                "%(remaining)d submissions left to vote on.",
                counts["remaining"],
            )
            % counts
        )

    def get_queryset(self):
        if not self.hashed_email:
            return Submission.objects.none().order_by("pk")

        base_qs = self.eligible_submissions
        submission_code = self.request.GET.get("submission_code")
        if submission_code:
            base_qs = base_qs.filter(code=submission_code)

        # Apply user-selected filters from filter form
        if self.filter_form.is_valid():
            base_qs = self.filter_form.filter_queryset(base_qs)

        # https://stackoverflow.com/a/37648265
        submission_pks = list(base_qs.values_list("pk", flat=True))
        random.seed(self.hashed_email)
        random.shuffle(submission_pks)

        result = base_qs.prefetch_related("speakers", "submission_type", "track")
        if not submission_pks:
            # A Case() without branches renders as ORDER BY NULL, which
            # PostgreSQL rejects, so we order the (empty) result.
            return result.order_by("pk")
        user_order = Case(
            *[When(pk=pk, then=pos) for pos, pk in enumerate(submission_pks)]
        )
        return result.order_by(user_order, "pk")

    def get_form_for_submission(self, submission):
        if self.request.method == "POST":
            return VoteForm(
                data=self.request.POST,
                submission=submission,
                hashed_email=self.hashed_email,
                require_score=True,
                initial={"score": submission.score},
                voting_settings=self.voting_settings,
                prefix=submission.code,
            )
        return VoteForm(
            initial={"score": submission.score},
            voting_settings=self.voting_settings,
            prefix=submission.code,
        )

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        submission_code = self.request.GET.get("submission_code")

        # Provide filter form to template
        result["filter_form"] = self.filter_form
        result["progress"] = self.voting_progress()

        # Check if any filters are active
        if submission_code or (
            self.filter_form.is_valid() and self.filter_form.cleaned_data.get("track")
        ):
            result["filter_active"] = True
            result["remove_filter_url"] = self.request.path
        else:
            result["filter_active"] = False

        # Check if we should show submission types
        result["show_submission_types"] = (
            self.request.event.submission_types.count() > 1
        )

        for submission in result["submissions"]:
            submission.vote_form = self.get_form_for_submission(submission)
        return result

    def post(self, request, *args, **kwargs):
        submissions = {
            submission.code: submission for submission in self.get_queryset()
        }
        for key in self.request.POST:
            if "score" not in key:
                continue
            prefix, __ = key.split("-", maxsplit=1)
            submission = submissions.get(prefix)
            if not submission:
                continue
            form = self.get_form_for_submission(submission)
            if form.is_valid() and submission.score != form.cleaned_data["score"]:
                form.save()
        if request.POST.get("action") == "manual":
            messages.success(self.request, _("Thank you for your vote!"))
            return redirect(self.request.path)
        return JsonResponse({"progress": self.voting_progress()})


class PublicVotingSettingsView(PermissionRequired, FormView):
    form_class = PublicVotingSettingsForm
    permission_required = "event.update_event"
    template_name = "pretalx_public_voting/settings.html"

    def get_success_url(self):
        return self.request.path

    def form_valid(self, form):
        created = not form.instance.pk
        form.save()
        if created or form.has_changed():
            self.request.event.log_action(
                "pretalx_public_voting.settings.changed",
                person=self.request.user,
                orga=True,
                data={key: form.cleaned_data.get(key) for key in form.changed_data},
            )
        return super().form_valid(form)

    def get_object(self):
        return self.request.event

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        settings = PublicVotingSettings.for_event(
            self.request.event
        ) or PublicVotingSettings(event=self.request.event)
        return {"instance": settings, "locales": self.request.event.locales, **kwargs}

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["export_url"] = PublicVotingCSVExporter(
            self.request.event
        ).urls.base.full()
        return result
