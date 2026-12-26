"""Support-resources block shown on crisis-flagged journal entries.

Deliberately generic: no phone numbers are hardcoded, because a number
that is wrong for the user's locale (or has been retired) is worse than
none. The block sends the user to their local emergency services and to
verified helpline directories instead. ``findahelpline.org`` was fetched
and confirmed to be a live, verified-helpline directory (175+ countries)
at build time (2026-12-13); ``iasp.info`` is the International
Association for Suicide Prevention, whose site links a crisis-centres
and helplines directory.
"""

from __future__ import annotations

RESOURCES_TEXT = (
    "If you are feeling in crisis or thinking about harming yourself, "
    "you do not have to go through this alone. If you might act on "
    "these urges, please contact your local emergency services or go "
    "to your nearest emergency department now. "
    "Free, confidential crisis helplines are available in many "
    "countries, around the clock: find a verified helpline for your "
    "country at findahelpline.org, or through the International "
    "Association for Suicide Prevention's crisis centres directory at "
    "iasp.info. Reaching out to a trusted person and telling them how "
    "you are feeling can also help."
)

__all__ = ["RESOURCES_TEXT"]
