"""cart_recovery — runnable single-process core of an abandoned-cart recovery system.

Detects abandonment and schedules personalised notification *triggers*; the send itself is
mocked. Module boundaries separate responsibilities and expose infrastructure seams for
the in-memory and SQLite implementations used by the exercise.
"""

import logging

from cart_recovery.config import RecoveryConfig
from cart_recovery.runtime import Runtime

# Library hygiene: never configure logging here — just attach a NullHandler so the package
# stays silent (and avoids the last-resort stderr handler) until the *application*
# configures logging. Components emit via `logging.getLogger(__name__)`.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = ["RecoveryConfig", "Runtime"]
