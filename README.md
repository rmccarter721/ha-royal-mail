> **Temporary aggregator backend:** Royal Mail's own APIs are currently not
> working as expected (its tracking lookup is hCaptcha-gated and its sign-in
> POSTs are refused by bot protection). The `parcelsapp` setup mode below is a
> **temporary workaround** that looks up tracking codes through a third-party
> aggregator, with **no Royal Mail account, no captcha and no registration**
> (free keyless tier: one live code per hour per IP, so the integration
> refreshes **one parcel per 65-minute poll**, taking them in turn — the one
> checked longest ago first — and skips parcels that are already delivered).
> It is not the carrier's
> own data and is not intended for the ha-parcel-integrations suite; switch
> back to `account` mode once Royal Mail's APIs work again.

# Royal Mail Parcel Tracker

<!-- ha-marketplace:exclude-start -->
[![Release](https://img.shields.io/github/v/release/rmccarter721/ha-royal-mail.svg)](https://github.com/rmccarter721/ha-royal-mail/releases)
[![Downloads](https://img.shields.io/github/downloads/rmccarter721/ha-royal-mail/total.svg)](https://github.com/rmccarter721/ha-royal-mail/releases)
[![Marketplace](https://img.shields.io/badge/Marketplace-Custom-41BDF5.svg)](https://hacs.xyz)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

> 📦 Part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/), a family of package-tracking integrations for Home Assistant that all publish the same parcel format, statuses and events, so they plug into cross-carrier automations and the optional [Parcel Aggregator](https://github.com/ha-parcel-integrations/ha-parcel-aggregator). Browse the other carriers on the website.
>
> 💬 Questions or feedback? Join the discussion on the [Home Assistant community](https://community.home-assistant.io/t/packages-postnl-dhl-nl-dpd-and-gls-parcel-integration/112433/).

A custom Home Assistant integration that tracks your [Royal Mail](https://www.royalmail.com) parcels in the UK. Sign in with your own Royal Mail account and every parcel it already knows about is imported automatically — Royal Mail's public tracking lookup needs a captcha, so the signed-in account is the only free way to read statuses automatically.

> **Pre-1.0 (0.9.x):** this integration has not yet been followed end-to-end on a real parcel. A few mappings are therefore unconfirmed — notably pickup detection and the collection-point name — and log a one-shot warning with a link to report what you saw. Known gaps are listed under [Troubleshooting](#troubleshooting).

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Options](#options)
- [Removal](#removal)
- [Sensors](#sensors)
- [Parcel status reference](#parcel-status-reference)
- [Events](#events)
- [Services](#services)
- [Examples](#examples)
- [Debugging](#debugging)
- [Troubleshooting](#troubleshooting)
- [Related integrations](#related-integrations)
- [Disclaimer](#disclaimer)
- [Contributing](#contributing)
- [License](#license)

## Features

- Auto-imports every parcel your Royal Mail account already knows about — no per-parcel setup
- Per-parcel sensor with the canonical status (`registered` / `in_transit` / `out_for_delivery` / `delivered` / …), the carrier's own status text and a tracking deep-link
- Summary sensors: incoming parcels, next delivery, recently delivered parcels
- Read-only **Deliveries** calendar (empty, because Royal Mail publishes no expected delivery window)
- A `contents` field on every parcel, set in your own words with the `royal_mail.update_contents` service; a change shows at once, without contacting the carrier
- Events + device triggers for no-code automations (parcel registered, status changed, delivered, delivery time changed)
- Manual refresh button and a diagnostic last-update sensor

## Requirements

- Home Assistant 2025.12 or newer
- A Royal Mail account (the same one you use on the Royal Mail
  website or app)

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

Click the button below to open this repository in the Marketplace, then install **Royal Mail**:

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rmccarter721&repository=ha-royal-mail&category=integration)

Or add it by hand: in the Marketplace, choose the three-dot menu → **Custom repositories**, add `https://github.com/rmccarter721/ha-royal-mail` as an **Integration** and install **Royal Mail**.

Restart Home Assistant if it asks you to.

### Manual

Copy `custom_components/royal_mail` into your `config/custom_components/` folder and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=royal_mail)

Add the integration via **Settings → Devices & Services → Add Integration → Royal Mail** and sign in with your Royal Mail account email and password.

**Setup method** offers two modes:
- `account` (default) — the original integration: sign in and read the account's tracked items
- `parcelsapp` — the temporary workaround: enter tracking codes separated by commas; the integration checks them periodically through ParcelsApp's keyless MCP tool. Add more later with the **Configure** dialog or the `royal_mail.track_parcel` service; remove them with `royal_mail.untrack_parcel`.

If Royal Mail's bot protection refuses sign-ins from your connection (the form reports a refusal), use the **one-time login link** instead: request a "forgotten password" email on royalmail.com, copy the link from that email **without opening it**, and paste it into the *One-time login link* field. Opening the link in your browser would use it up — Home Assistant needs to follow it itself. Royal Mail's reset flow asks you to set a new password, so **the password you enter in this form becomes your Royal Mail password**. The session is saved, so restarts don't repeat this. When the saved session eventually expires, sign in normally again or paste a fresh link.

There is nothing else to set up: every item already in the account's tracked items (the list on the Royal Mail website or app) is imported, and new items appear on the next poll. To track something new, add its tracking code to that list on royalmail.com — the integration then picks it up automatically.

## Options

Open **Configure** on the integration entry:

| Section | Option | Default | Description |
|---|---|---|---|
| Delivered parcels | Filter by / amount | last 7 days | How long delivered parcels stay visible on the delivered sensor. |

Polling isn't one of these settings: the integration polls on a dynamic,
status-driven schedule with nothing to configure.

## Dynamic polling

Polling isn't a setting here — the integration adjusts its own cadence to
what your tracked parcels are actually doing:

- **Quiet hours** — no polling between 00:00–06:00 local time, aside from one
  catch-up check at each end of that window (around midnight and around 6
  AM), so an overnight update is never missed.
- **Hot (every 15 minutes)** — while any tracked parcel is out for delivery
  today, starting an hour before its delivery window opens (or immediately if
  no window is known yet).
- **Normal (every 45 minutes)** — for anything else still on its way.
- **Never fully stops** — with nothing hot or in transit, polling keeps
  running at the normal cadence, since that's also how a new shipment on your
  account gets discovered.
- A small, fixed per-hub offset is added on top, so not every Royal Mail
  hub out there polls at exactly the same second.

Royal Mail's tracked-items API publishes no expected delivery window, so an
out-for-delivery parcel has no window to start the hot tier "an hour before":
it simply polls every 15 minutes for the whole delivery day.

Royal Mail also blocks repeated logins (even correct ones) for tens of minutes
to hours. The integration therefore saves the website session in the config
entry and reuses it across restarts; a login only happens when that session
has really expired.

## Removal

Standard HA removal applies: **Settings → Devices & Services → Royal Mail → ⋮ → Delete**. Nothing is stored on Royal Mail's side.

## Sensors

| Entity | Description |
|---|---|
| `sensor.royal_mail_incoming_parcels` | Number of active tracked parcels, full list under the `parcels` attribute |
| `sensor.royal_mail_parcel_<code>` | One per tracked parcel; state is the canonical status, attributes carry the full normalised parcel |
| `sensor.royal_mail_next_delivery` | Earliest expected delivery moment across all active parcels |
| `sensor.royal_mail_en_route_to_pickup_point` | Incoming parcels on their way to a pickup point that have not arrived yet |
| `sensor.royal_mail_awaiting_pickup` | Incoming parcels that are ready to collect at a pickup point |
| `sensor.royal_mail_delivered_parcels` | Recently delivered parcels (see the retention option) |
| `calendar.royal_mail_deliveries` | Read-only calendar of expected deliveries, no extra API calls |
| `sensor.royal_mail_last_successful_update` | Diagnostic: when Royal Mail was last polled successfully |

A delivered parcel moves from its per-parcel sensor to the delivered sensor automatically.

## Parcel status reference

The `status` field is the carrier-agnostic enum shared by the whole integration family:

| Status | Meaning |
|---|---|
| `registered` | "We're expecting it" — the sender announced it, Royal Mail has not scanned it |
| `in_transit` | In the network, in customs, or ready for delivery at the local office |
| `out_for_delivery` | Due to be delivered today |
| `at_pickup_point` | Waiting for you at a Post Office or collection point |
| `delivered` | Delivered, or collected from a pickup point |
| `returning` | Returned to sender |
| `problem` | Delivery attempted, duplicate, or restricted/prohibited contents |
| `unknown` | Not scanned yet, or a status we have not mapped yet |

Royal Mail describes an item with an event code plus a status category; the
integration uses the code first, falls back to the category, and treats
"returned to sender", "duplicate identified" and "restricted or prohibited
contents" as decisive so their ordinary-looking last event cannot hide them.
The carrier's own human-readable text is always available as `raw_status`.

## Events

The integration fires these on the event bus (also available as device triggers on the Royal Mail device):

| Event | When |
|---|---|
| `royal_mail_parcel_registered` | A new parcel appears in the active list |
| `royal_mail_parcel_status_changed` | A parcel's canonical status changes (`old_status` / `new_status` in the payload), except the final hop to delivered |
| `royal_mail_parcel_delivered` | A parcel is delivered |
| `royal_mail_parcel_delivery_time_changed` | The expected delivery window changes (never fires for Royal Mail: it publishes no windows) |

Every payload is the full normalised parcel plus the hub's `device_id`. Events are suppressed on the first refresh after start-up.

## Services

| Service | Fields | Description |
|---|---|---|
| `royal_mail.update_contents` | `tracking_code`, `contents` | Set what is in a parcel, tracked or not; an empty `contents` clears it. With several accounts it goes to every account that lists the code; name one with the optional `config_entry_id` (needed for a code no account lists yet) |

## Examples

Ready-to-paste automations live in [`examples/`](examples/), including a notification when a parcel goes out for delivery.

### Community Lovelace cards

Third-party cards that work with this integration's sensors:

- [jonisnet/ha-parcel-card](https://github.com/jonisnet/ha-parcel-card)
- [klaptafel/ha-package-tracker-card](https://github.com/klaptafel/ha-package-tracker-card)

## Debugging

```yaml
logger:
  logs:
    custom_components.royal_mail: debug
```

## Troubleshooting

- **A parcel shows `unknown`** — Royal Mail has not scanned it yet (its summary is empty until the first scan), or the code is wrong. It will pick up automatically once scanned.
- **A status logs "Unrecognised Royal Mail status"** — please [open an issue](https://github.com/rmccarter721/ha-royal-mail/issues/new?template=unrecognised_status.yml) with the logged line so the mapping can be extended.
- **Sign-ins keep getting refused ("blocked")** — your connection's IP is flagged by Royal Mail's bot protection (an edge 403 before your credentials are even checked). Stop retrying and use the one-time login link route above; the flag usually decays within hours to a day, after which password sign-ins work again.
- **A log line says "Unconfirmed Royal Mail mapping"** — pre-1.0, a guessed mapping (pickup detection, category fallback, timestamp shape) has not been confirmed on a real parcel yet. Please [open an issue](https://github.com/rmccarter721/ha-royal-mail/issues/new?template=unrecognised_status.yml) with the logged line.
- **No collection-point name yet** — a parcel collected from a Post Office shows as pickup with `pickup_point: null`. The summary's location is the last scan location, which may be a depot rather than the collection point, so the name is only reported once a real parcel confirms it (`pickup_point` is a pending capability).
- **Outgoing parcels** — the tracked-items summary is treated as incoming-only: items you *sent* are not expected to appear. This has not been confirmed either way on a real account; please report it if you see outgoing items listed (or missing ones you expected).

## Related integrations

This integration is part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/) — a family of
parcel-carrier integrations that all publish the same canonical parcel format,
statuses and events.

- [**Parcel Aggregator**](https://github.com/ha-parcel-integrations/ha-parcel-aggregator) rolls every installed carrier
  up into one set of sensors.
- Browse [the organisation](https://ha-parcel-integrations.github.io/) for the current list of supported carriers.

## Disclaimer

This is an independent, community-built project. It is not affiliated with, endorsed by, sponsored by, or supported by Royal Mail, Home Assistant, or any other third party referenced in this project. Please don't contact Royal Mail for support with this integration.

All third-party trademarks, trade names, product names, logos, and other brand assets are the property of their respective owners. References to them are solely to identify the relevant carrier or service and do not imply affiliation, sponsorship, or endorsement. Nothing in this project grants or implies any licence or right to use third-party brand assets.

This integration may rely on public, unofficial, or undocumented carrier interfaces, accessed with your own account or API key where required. These may change or be withdrawn without notice and may be subject to Royal Mail's terms. Data is sent only to Royal Mail's own services or those of its group; this project operates no servers of its own. You are responsible for ensuring that your use complies with applicable law and those terms. Use is at your own risk; see the [licence](LICENSE) for warranty limitations.

This integration signs in to your own Royal Mail account the way the website does and reads the tracked-items list through the same web API the site uses. It does not bypass, or ask you to solve, the captcha that protects Royal Mail's public tracking lookup.

## Contributing

Pull requests and issues are welcome. Please open an issue before
submitting a large change.

## License

[MIT](LICENSE)
