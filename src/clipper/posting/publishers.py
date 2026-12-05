"""Which platform publishers the worker registers, from the accounts config (CLP-93).

A platform gets a publisher only when at least one enabled account posts to it; due posts
on any other platform stay `scheduled` (the posting stage logs that once). Enabled
commentary accounts (CLP-142) are registered on the YouTube publisher too (CLP-149), so a
commentary Short is uploaded to its own channel; the scheduler keeps creators' clips off
them.
"""

from __future__ import annotations

from clipper.accounts import AccountsConfig
from clipper.config import Secrets
from clipper.posting.models import Publisher
from clipper.posting.youtube import OAuthClient, YouTubePublisher
from clipper.publish.meta import meta_publishers


def build_publishers(accounts: AccountsConfig, secrets: Secrets) -> dict[str, Publisher]:
    publishers: dict[str, Publisher] = {}
    youtube = [a for a in accounts.accounts if a.platform == "youtube" and a.enabled]
    if youtube:
        client_id = secrets.youtube_oauth_client_id
        publishers["youtube"] = YouTubePublisher(
            account_ids=[a.id for a in youtube],
            commentary_ids=[a.id for a in youtube if a.content == "commentary"],
            channel_ids={a.id: a.channel_id for a in youtube if a.channel_id},
            client=OAuthClient(
                client_id=client_id.get_secret_value() if client_id else "",
                client_secret=secrets.youtube_oauth_client_secret,
            ),
        )
    # Facebook Page Reels and Instagram Reels (CLP-94); their tokens are read per
    # account at publish time, from the same CLP-91 secrets.
    publishers.update(meta_publishers(accounts.accounts))
    return publishers
