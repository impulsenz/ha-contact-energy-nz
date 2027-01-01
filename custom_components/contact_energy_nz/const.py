"""Constants for the Contact Energy NZ integration."""

from datetime import timedelta
from zoneinfo import ZoneInfo

DOMAIN = "contact_energy_nz"
MANUFACTURER = "Contact Energy"

UPDATE_INTERVAL = timedelta(hours=6)

# Contact reports usage in New Zealand time, wherever Home Assistant runs.
NZ_TIME_ZONE = ZoneInfo("Pacific/Auckland")

# Days of hourly usage imported the first time.
BACKFILL_DAYS = 90
# How far back older history is then fetched: 15 months, as on Contact's website.
HISTORY_DAYS = 456
# Days of hourly usage asked for in one request.
RANGE_DAYS = 31
# Config entry key listing the contracts whose older history is complete.
CONF_HISTORY_DONE = "history_done"
# Days before the newest stored hour that are fetched again, because Contact
# publishes late and sometimes revises.
REFETCH_DAYS = 5
# Most days fetched in one update, after a long outage.
MAX_FETCH_DAYS = 365
# Consecutive failing days after which an update gives up.
MAX_FAILED_DAYS = 3
# Updates that get no further with older history before it is left until a restart.
MAX_STALLED_UPDATES = 4
# Pause between daily usage requests, in seconds.
REQUEST_SPACING = 0.2
