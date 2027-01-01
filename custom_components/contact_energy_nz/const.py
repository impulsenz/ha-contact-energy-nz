"""Constants for the Contact Energy NZ integration."""

from datetime import timedelta
from zoneinfo import ZoneInfo

DOMAIN = "contact_energy_nz"
MANUFACTURER = "Contact Energy"

UPDATE_INTERVAL = timedelta(hours=6)
# How soon to try again after a problem. Doubles each time, up to UPDATE_INTERVAL.
RETRY_INTERVAL = timedelta(minutes=15)
# Least time between updates that someone asks for, in seconds. Anyone who can sign in
# to Home Assistant can ask at any time, and Contact could block a login that is too busy.
REQUEST_COOLDOWN = 5 * 60

# The most accounts and services shown for one login, and the most sensors added for it.
# No home has nearly as many, but a broken or hacked server could otherwise fill Home
# Assistant with them.
MAX_ACCOUNTS = 50
MAX_SERVICES = 100
MAX_ENTITIES = 5000

# Contact reports usage in New Zealand time, wherever Home Assistant runs.
NZ_TIME_ZONE = ZoneInfo("Pacific/Auckland")

# How far back history goes: 15 months, as on Contact's website.
HISTORY_DAYS = 456
# Days of hourly usage asked for in one request.
RANGE_DAYS = 31
# Days read again in every update, because Contact publishes late and sometimes
# revises. Once a day, RANGE_DAYS are read again instead.
RECENT_DAYS = 7
BROADBAND_RECENT_DAYS = 10
# Hours of older history to collect before saving them, about three months. Saving
# rewrites every later total, so it isn't done after each request.
SAVE_HOURS = 2200
# Consecutive failing days after which an update gives up.
MAX_FAILED_DAYS = 3
# Updates that fill in nothing because of errors before trying only once a day.
MAX_STALLED_UPDATES = 4
# Pause between daily usage requests, in seconds.
REQUEST_SPACING = 0.2

# Config entry key listing the contracts with nothing older left to fetch.
CONF_HISTORY_DONE = "history_done"
# Config entry key listing the accounts this login shows.
CONF_ACCOUNTS = "accounts"
# Option for adding GST to usage costs.
CONF_INCLUDE_GST = "include_gst"
