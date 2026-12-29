from urllib.parse import urlencode

from django import forms
from django.db.models import Count, Q
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django_scopes.forms import SafeModelMultipleChoiceField
from i18nfield.forms import I18nModelForm

from pretalx.common.forms.renderers import InlineFormLabelRenderer, InlineFormRenderer
from pretalx.common.forms.widgets import (
    EnhancedSelectMultiple,
    HtmlDateTimeInput,
    SelectMultipleWithCount,
)
from pretalx.common.urls import build_absolute_uri
from pretalx.submission.models import SubmissionStates, Track

from .models import PublicVote, PublicVotingSettings
from .utils import event_sign, hash_email


class SignupForm(forms.Form):
    default_renderer = InlineFormLabelRenderer

    email = forms.EmailField(required=True)

    def __init__(
        self, *args, event=None, voting_settings=None, submission_code=None, **kwargs
    ):
        self.event = event
        self.voting_settings = voting_settings
        self.submission_code = submission_code
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data.get("email").strip().lower()
        if not self.voting_settings.allowed_email_list:
            return email
        if email in self.voting_settings.allowed_email_list:
            return email
        raise forms.ValidationError(_("This address is not allowed to cast a vote."))

    def send_email(self):
        event = self.event
        email_hashed = hash_email(self.cleaned_data["email"], event)
        email_signed = event_sign(email_hashed, event)

        # For the email link, sign the hashed email address, so that no one
        # can just randomly create new URLs and pretend to be a user that
        # was validated via email. Credits for the email signing code go
        # to Volker Mische / @vmx
        vote_url = build_absolute_uri(
            "plugins:pretalx_public_voting:talks",
            kwargs={"event": event.slug, "signed_user": email_signed},
        )

        # Preserve 'submission_code' parameter if it exists. The value is
        # attacker-controlled (GET param), so it must be URL-encoded to keep it
        # from breaking out into the surrounding (mark_safe'd) mail markdown.
        if self.submission_code:
            vote_url += "?" + urlencode({"submission_code": self.submission_code})

        from pretalx.mail.domain.send import send_system_mail  # noqa: PLC0415 -- avoid circular import

        mail_text = _(
            """Hi,

you have registered to vote for submissions for {event_name}.
Please confirm that this email address is valid by following this link:

{vote_url}

If you did not register for voting, you can ignore this email.

Thank you for participating in the vote!

The {event_name} organisers
"""
        )
        send_system_mail(
            subject=_("Public voting registration"),
            text=mail_text,
            to=self.cleaned_data["email"],
            event=event,
            locale=event.locale,
            safe_extra_context={
                "vote_url": mark_safe(vote_url)  # noqa: S308 -- internally-built URL
            },
        )


class VoteForm(forms.Form):
    default_renderer = InlineFormRenderer

    def __init__(
        self,
        *args,
        voting_settings=None,
        submission=None,
        hashed_email=None,
        require_score=False,
        **kwargs,
    ):
        self.voting_settings = voting_settings
        self.submission = submission
        self.hashed_email = hashed_email
        super().__init__(*args, **kwargs)
        if self.initial.get("score") is None:
            self.initial["score"] = "-"
        self.min_value = voting_settings.min_score
        self.max_value = voting_settings.max_score
        # Not an empty value: the HTML minifier drops value="", and then a radio
        # without a value attribute submits "on".
        choices = [("-", _("No score"))]
        for counter in range(abs(self.max_value - self.min_value) + 1):
            value = self.min_value + counter
            name = voting_settings.score_names.get(str(value)) or value
            choices.append((str(value), name))
        self.fields["score"] = forms.ChoiceField(
            choices=choices, required=require_score, widget=forms.RadioSelect
        )
        self.fields["score"].widget.attrs["autocomplete"] = "off"

    def clean_score(self):
        score = self.cleaned_data.get("score")
        if score == "-":
            return None
        score = int(score)
        if not self.min_value <= score <= self.max_value:
            raise forms.ValidationError(
                _("Please assign a score between %(min)s and %(max)s!")
                % {"min": self.min_value, "max": self.max_value}
            )
        return score

    def save(self):
        if self.cleaned_data["score"] is None:
            return PublicVote.objects.filter(
                submission=self.submission, email_hash=self.hashed_email
            ).delete()
        return PublicVote.objects.update_or_create(
            submission=self.submission,
            email_hash=self.hashed_email,
            defaults={"score": self.cleaned_data["score"]},
        )


class PublicVotingSettingsForm(I18nModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["limit_tracks"].queryset = self.instance.event.tracks.all()
        self.fields[
            "limit_submission_types"
        ].queryset = self.instance.event.submission_types.all()
        minimum = self.instance.min_score
        maximum = self.instance.max_score
        for number in range(abs(maximum - minimum + 1)):
            index = minimum + number
            self.fields[f"score_name_{index}"] = forms.CharField(
                label=_("Score label ({})").format(index),
                help_text=_(
                    'Human readable explanation of what a score of "{}" actually means, e.g. "great!".'
                ).format(index),
                required=False,
                initial=self.instance.score_names.get(str(index)),
            )

    def clean(self):
        data = self.cleaned_data
        minimum = int(data.get("min_score"))
        maximum = int(data.get("max_score"))
        if minimum >= maximum:
            self.add_error(
                "min_score",
                forms.ValidationError(
                    _("Please assign a minimum score smaller than the maximum score!")
                ),
            )
        return data

    def save(self, *args, **kwargs):
        instance = super().save()
        for number in range(abs(instance.max_score - instance.min_score + 1)):
            index = instance.min_score + number
            instance.score_names[index] = self.cleaned_data.get(f"score_name_{index}")
        instance.save()
        return instance

    class Meta:
        model = PublicVotingSettings
        fields = (
            "start",
            "end",
            "text",
            "anonymize_speakers",
            "show_session_image",
            "show_session_description",
            "show_tracks",
            "limit_tracks",
            "limit_submission_types",
            "allowed_emails",
            "min_score",
            "max_score",
        )
        widgets = {
            "start": HtmlDateTimeInput,
            "end": HtmlDateTimeInput,
            "limit_tracks": EnhancedSelectMultiple(color_field="color"),
            "limit_submission_types": EnhancedSelectMultiple(),
        }
        field_classes = {
            "limit_tracks": SafeModelMultipleChoiceField,
            "limit_submission_types": SafeModelMultipleChoiceField,
        }


class PublicVotingFilterForm(forms.Form):
    track = forms.ModelMultipleChoiceField(
        required=False,
        queryset=Track.objects.none(),
        widget=SelectMultipleWithCount(
            attrs={"title": _("Tracks")}, color_field="color"
        ),
    )

    default_renderer = InlineFormRenderer

    def __init__(self, event, limit_tracks=None, *args, **kwargs):
        self.event = event
        super().__init__(*args, **kwargs)

        if limit_tracks and limit_tracks.exists():
            available_tracks = limit_tracks
        else:
            available_tracks = event.tracks.all()

        # Only show track filter if there are multiple tracks
        if available_tracks.count() > 1:
            self.fields["track"].queryset = available_tracks.annotate(
                count=Count(
                    "submissions",
                    distinct=True,
                    filter=Q(
                        event=event, submissions__state=SubmissionStates.SUBMITTED
                    ),
                )
            ).order_by("-count")
        else:
            self.fields.pop("track", None)

    def filter_queryset(self, qs):
        track = self.cleaned_data.get("track")
        if track:
            qs = qs.filter(track__in=track)
        return qs
