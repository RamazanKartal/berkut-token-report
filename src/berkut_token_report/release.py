"""How old this release is. The program opens no connection to look for a newer one; its age is the hint."""

from __future__ import annotations

from datetime import date

from berkut_token_report import __released__

PAGE = "https://github.com/RamazanKartal/berkut-token-report/releases"
OLD_AFTER_DAYS = 60


def age_days(today: date | None = None) -> int | None:
    """Days since the release; None for a copy that is not a release."""
    if not __released__:
        return None
    return ((today or date.today()) - date.fromisoformat(__released__)).days
