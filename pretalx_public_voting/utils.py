from contextlib import suppress

from django.core import signing
from django.utils.crypto import salted_hmac


def hash_email(email, event):
    # Keyed with SECRET_KEY so that the hashes in the CSV export cannot be
    # matched against known email addresses. Truncated to 32 hex characters
    # to fit PublicVote.email_hash.
    return salted_hmac(
        f"pretalx_public_voting.hash_email.{event.pk}", email, algorithm="sha256"
    ).hexdigest()[:32]


def event_sign(data, event):
    signer = signing.Signer(salt=event.slug)
    return signer.sign(data)


def event_unsign(data, event):
    signer = signing.Signer(salt=event.slug)
    with suppress(signing.BadSignature):
        return signer.unsign(data)
