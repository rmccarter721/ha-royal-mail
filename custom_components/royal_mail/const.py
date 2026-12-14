"""Constants for the Royal Mail parcel tracker integration."""

from enum import StrEnum

from homeassistant.const import Platform

DOMAIN = "royal_mail"


class ParcelStatus(StrEnum):
    """Carrier-agnostic parcel status.

    **Do not extend or rename these members.** Every integration in the parcel
    suite publishes exactly this vocabulary on the ``status`` field of each
    normalised parcel, so cross-carrier automations and the aggregator can
    target ``status: out_for_delivery`` regardless of carrier. Listed in
    roughly the order a parcel moves through.
    """

    REGISTERED = "registered"  # Sender announced the parcel; not handed over yet
    IN_TRANSIT = "in_transit"  # In the carrier's network
    OUT_FOR_DELIVERY = "out_for_delivery"  # On a delivery vehicle today
    AT_PICKUP_POINT = "at_pickup_point"  # Ready to collect at a pickup location
    DELIVERED = "delivered"  # Handed over
    RETURNING = "returning"  # Failed delivery, going back to sender
    PROBLEM = "problem"  # Carrier reports an exception/issue
    UNKNOWN = "unknown"  # Raw status we have not mapped yet


PLATFORMS = [Platform.BUTTON, Platform.CALENDAR, Platform.SENSOR]

# Every optional key the parcel contract defines. CAPABILITIES below must be a
# subset of this — it exists so a typo in CAPABILITIES fails a test instead of
# silently dropping a carrier off a table on the docs site.
KNOWN_CAPABILITIES = frozenset(
    {
        "weight",
        "dimensions",
        "delivery_window",
        "pickup_point",
        "url",
        "history",
        "contents",
    }
)

# Only what Royal Mail's tracked-items summary actually exposes *and* we have
# confirmed on a real parcel is listed here; `pickup_point` stays pending (see
# PENDING_CAPABILITIES below) because the summary's location field names the
# last scan location, which may be a depot rather than the collection point.
#
# Every value not listed here must come back as a literal ``None`` from
# normalize_parcel() in parcels.py (or, for "history", CONF_INCLUDE_HISTORY
# must not be wired to anything real) — never omit the key, just leave it
# empty. The docs site's carrier comparison table is generated straight from
# this constant, so drift here does not stay a local mistake, it becomes a
# wrong claim on the website.
#
#   "weight"           parcel["weight"] is ever non-null
#   "dimensions"        parcel["dimensions"] is ever non-null
#   "delivery_window"   parcel["planned_from"] and/or ["planned_to"] is ever non-null
#   "pickup_point"       parcel["pickup_point"] is ever non-null (beyond the "pickup" bool)
#   "url"                parcel["url"] is ever non-null
#   "history"            the include_history option is implemented and does something
#   "contents"           parcel["contents"] is ever filled by the carrier (user-supplied text does not count)
CAPABILITIES = frozenset({"url"})

# Fields whose support is not confirmed yet — typically a carrier built without
# a real parcel to check against. Leave this empty once the open questions are
# answered. A field is in exactly one of three states: in CAPABILITIES (seen
# populated), in PENDING_CAPABILITIES (docs site shows "awaiting data"), or in
# neither (the API never exposes it). Pending fields must still come back as a
# literal ``None`` from normalize_parcel() until they are confirmed and moved
# into CAPABILITIES. A multi-backend carrier declares
# PENDING_CAPABILITIES_BY_VARIANT with the same keys as its
# CAPABILITIES_BY_VARIANT instead (omit backends with nothing pending).
PENDING_CAPABILITIES: frozenset[str] = frozenset({"pickup_point"})

# If this carrier ever grows a second backend with a genuinely different
# payload shape (a country-specific API, not just a config option), replace
# the single CAPABILITIES above with a CAPABILITIES_BY_VARIANT dict instead:
#
#   CAPABILITIES_BY_VARIANT = {
#       "Germany": frozenset({"pickup_point", "url", "history"}),
#       "Other": frozenset({"weight", "dimensions", "delivery_window",
#                            "pickup_point", "url", "history"}),
#   }
#
# Key order is display order on the docs site's comparison table; label each
# key exactly as the carrier's own country/backend selector does. The docs
# site's generator accepts either shape — don't declare both. Do not add this
# preemptively: a single-backend carrier (the common case) keeps the flat
# CAPABILITIES above.

# Royal Mail's consumer website. The account's tracked-items API is the only
# captcha-free way in: the public "track your item" lookup is gated by an
# hCaptcha (an invisible one, which drops unsigned requests), and the Royal
# Mail app's API sits behind Akamai's mobile bot protection. The signed-in
# history + summary endpoints need a session cookie, not a captcha.
# Where users report an unmapped status or an unseen reply shape. The
# ``?template=`` parameter matters: without it the link opens a blank form and
# the report comes back missing the version and log line we need.
NEW_ISSUE_URL = (
    "https://github.com/rmccarter721/ha-royal-mail/issues/new"
    "?template=unrecognised_status.yml"
)

LOGIN_URL = "https://www.royalmail.com/login"
PARCELS_URL = "https://www.royalmail.com/track-your-item"
TRACKING_URL = (
    "https://www.royalmail.com/track-your-item#/tracking-results/{tracking_code}"
)

# The website session (cookies, JWT, API config) is saved in the config entry
# data so a restart does not need a new sign-in: Royal Mail blocks repeated
# logins for up to hours.
CONF_SESSION = "session"

# Two ways to get parcels. The account backend is the original integration;
# the aggregator backend is a temporary workaround for Royal Mail's broken
# public APIs (see README's "Temporary aggregator backend" section).
BACKEND_ACCOUNT = "account"
BACKEND_PARCELSAPP = "parcelsapp"
CONF_BACKEND = "backend"
CONF_TRACKING_CODES = "tracking_codes"
CONF_LAST_CHECKED = "last_checked"
# Optional destination postcode. The lookup service caches an answer for
# up to ~4 hours unless a request carries extra fields; a postcode makes
# every poll a live carrier check.
CONF_POSTAL_CODE = "postal_code"
# Last known record per code, so the parcels survive a restart instead
# of reappearing one poll at a time (the lookup budget allows one live
# check per poll).
CONF_LAST_RECORDS = "last_records"
# One live aggregator lookup per poll, just over the anonymous tier's
# rolling-hour reset so consecutive polls never collide with it.
PARCELSAPP_POLL_MINUTES = 65
CONF_LOGIN_LINK = "login_link"

# Delivered-parcels retention: keep delivered parcels visible for the last N
# days, or keep only the N most recent — identical across the suite.
CONF_DELIVERED_FILTER_TYPE = "delivered_filter_type"
CONF_DELIVERED_FILTER_AMOUNT = "delivered_filter_amount"
DEFAULT_DELIVERED_FILTER_TYPE = "days"
DEFAULT_DELIVERED_FILTER_AMOUNT = 7

# Dynamic, status-driven polling — unconditional across the suite, no
# user-facing interval option (see CLAUDE.md's "Dynamic polling"
# section for the full algorithm and the reasoning behind it).
#
# Quiet window: no polling between these local hours except the two anchors
# below, for overnight / end-of-day catch-up.
QUIET_WINDOW_START_HOUR = 0
QUIET_WINDOW_END_HOUR = 6

# Cadence while polling is active (minutes). Hot = at least one active parcel
# is out_for_delivery within HOT_LOOKAHEAD_HOURS of its planned_from (or has
# no planned_from at all); mid = anything else still in flight. Unlike the
# barcode-based model, the account-based coordinator never fully stops — the
# mid-tier poll is also how a new shipment gets discovered.
HOT_INTERVAL_MINUTES = 15
MID_INTERVAL_MINUTES = 45
HOT_LOOKAHEAD_HOURS = 1

# Small, stable per-install offset added to every computed interval so
# different installs don't all hit an anchor or tier boundary at the same
# second. Deterministic (hash of the config entry id), not random.
STAGGER_MINUTES = 7

# Per-parcel status history is opt-in and off by default, identical across the
# suite. Keep it off by default: it is a large attribute, and on carriers that
# need a second call per parcel the cost is real.
CONF_INCLUDE_HISTORY = "include_history"
DEFAULT_INCLUDE_HISTORY = False

# Cap each parcel's history to the most recent N events so the attribute stays
# well under HA's ~16 KB state-attribute limit.
HISTORY_MAX_EVENTS = 20

# The user-set parcel contents, and the tracking code the contents action is keyed on.
CONF_CONTENTS = "contents"
CONF_TRACKING_CODE = "tracking_code"
CONF_CONFIG_ENTRY_ID = "config_entry_id"
