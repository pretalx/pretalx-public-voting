from django.utils.translation import gettext_lazy as _

from pretalx.common.exporter import BaseExporter, CSVExporterMixin

from .models import PublicVote


class PublicVotingCSVExporter(CSVExporterMixin, BaseExporter):
    public = False
    icon = "fa-list"
    filename_identifier = "public_votes"
    cors = "*"

    @property
    def verbose_name(self):
        return _("Public Voting CSV")

    def get_csv_data(self, request, **kwargs):
        fieldnames = ["code", "voter", "timestamp", "score"]
        votes = (
            PublicVote.objects.filter(submission__event=self.event)
            .order_by("submission__code")
            .values_list("submission__code", "email_hash", "timestamp", "score")
        )
        data = [
            {
                "code": code,
                "voter": email_hash,
                "timestamp": timestamp.isoformat(),
                "score": score,
            }
            for code, email_hash, timestamp, score in votes
        ]

        return fieldnames, data
