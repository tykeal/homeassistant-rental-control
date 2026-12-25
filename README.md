<!--- SPDX-License-Identifier: Apache-2.0 -->
<!--- SPDX-FileCopyrightText: 2021 Andrew Grimberg <tykeal@bardicgrove.org. -->

# Rental Control management for Home Assistant

[![pre-commit.ci status](https://results.pre-commit.ci/badge/github/tykeal/homeassistant-rental-control/main.svg)](https://results.pre-commit.ci/latest/github/tykeal/homeassistant-rental-control/main)

Rental Control is a Home Assistant integration that handles custom calendars
and sensors for managing rental properties.

# Table of Contents

- [Features](#features)
    - [Calendar Management](#calendar-management)
    - [Entities Created](#entities-created)
    - [Check-in Tracking](#check-in-tracking)
    - [Keymaster Monitoring Switch](#keymaster-monitoring-switch)
    - [Early Checkout Expiry Switch](#early-checkout-expiry-switch)
    - [Manual Checkout Action](#manual-checkout-action)
    - [Home Assistant Events](#home-assistant-events)
    - [Door Code Generation](#door-code-generation)
    - [Keymaster Integration](#keymaster-integration)
        - [Slot Name Trimming](#slot-name-trimming)
        - [Lock Code Buffer Times](#lock-code-buffer-times)
        - [Keymaster Event Diagnostics](#keymaster-event-diagnostics)
    - [Using Door Codes Without Keymaster](#using-door-codes-without-keymaster)
    - [Protected Registry Recovery and Downgrades](#protected-registry-recovery-and-downgrades)
- [Installation](#installation)
    - [Keymaster (optional)](#keymaster-optional)
    - [Calendar Triggers in Home Assistant 2026.11](#calendar-triggers-in-home-assistant-202611)
- [Setup](#setup)
- [Reconfiguration](#reconfiguration)
- [Downloading Diagnostics](#downloading-diagnostics)
- [Known issues](#known-issues)
- [Frequently Asked Questions](#frequently-asked-questions)
    - [Why does my calendar events say `Reserved` instead of the guest's name?](#why-does-my-calendar-events-say-reserved-instead-of-the-guests-name)
    - [Where can I find my rental calendar's `ics` URL?](#where-can-i-find-my-rental-calendars-ics-url)
    - [How do I use custom calendars?](#how-do-i-use-custom-calendars)
    - [Automation Examples](#automation-examples)
- [Development & Testing](#development--testing)

## Features

### Calendar Management

- Ingests ICS calendars from any HTTPS source that serves a text/calendar file
- Configurable refresh rate from as often as possible to once per day (default
  every 2 minutes)
- Define checkin/checkout times that apply to all-day calendar entries
- Ability to ignore 'Blocked' and 'Not available' events
- Ability to treat a calendar as confirmed bookings only, for feeds like
  Booking.com that no longer name their guests
- Calendars can have their own timezone definition that is separate from the
  Home Assistant instance itself. This is useful for managing properties that
  are in a different timezone from where Home Assistant is
- Events can have a custom prefix to help differentiate between entities if
  you track more than one calendar in an instance
- Submitting a configuration change forces a calendar refresh
- Calendar fetch failure resilience: if a fetch fails the integration
  serves the last good data; if a fetch returns an empty calendar when
  events existed before, it tolerates up to 2 consecutive empty
  responses before allowing the event list to clear

#### Booking-Feed Freshness

The dedicated **Feed freshness** diagnostic sensor exposes feed-health state
separate from the calendar entity's `on`/`off` occupancy state. The sensor state
is the UTC ISO 8601 timestamp of the last successful fetch and parse, or
`unknown` before the first success.

| Attribute | Meaning |
| --------- | ------- |
| `feed_fetch_failed` | Whether the latest fetch or parse attempt failed. |
| `feed_using_cached_calendar` | Whether the published event list retains data from a previous fetch, including empty-feed tolerance. |

The calendar entity remains unchanged and does not expose these diagnostics.

A failed fetch does not advance the successful-fetch timestamp. When cached
data exists, the calendar can remain available while reporting a fetch failure.
An empty cached event list still counts as cached data.

A successful empty feed advances the timestamp even when miss tolerance keeps
older events. In that case `feed_fetch_failed` is `false`, but
`feed_using_cached_calendar` is `true`. Once the tolerance expires, the
integration accepts the empty feed and clears the cache flag. A successful
nonempty feed clears both flags.

These values reset when the coordinator loads: the timestamp starts as `unknown`
and both flags start as `false`: the coordinator has not attempted a fetch or
served cached data. **False flags alone do not establish freshness.** Automations
must also require an available calendar and a recent, known timestamp before
relying on the feed. Choose an age threshold suitable for the configured
refresh interval and the downstream action.

The diagnostics do not change cache retention, booking reconciliation or lock
allocation. They describe feed fetches, not successful completion of every
downstream operation, and contain no booking details or feed URLs.

### Entities Created

For a calendar named **My Calendar** the integration creates the following
entities. Entity IDs follow the pattern `<domain>.<device_name>_<entity_name>`:

- **Event sensors** (one per sensor count):
    - `sensor.my_calendar_rental_control_event_0`
    - `sensor.my_calendar_rental_control_event_1`
    - `sensor.my_calendar_rental_control_event_2`
    - (...)
- **Calendar** entity for use with calendar cards:
    - `calendar.my_calendar_rental_control`
- **Check-in tracking sensor** (always created):
    - `sensor.my_calendar_check_in`
- **Keymaster Monitoring switch** (when Keymaster lock configured):
    - `switch.my_calendar_keymaster_monitoring`
- **Early Checkout Expiry switch** (when Keymaster lock configured):
    - `switch.my_calendar_early_checkout_expiry`

> **Note:** Existing installs keep their original entity IDs. Home
> Assistant caches entity IDs in its entity registry, so only new
> integrations get the updated naming pattern.

- Each event sensor has dynamically added attributes extracted from the event
  description when available:
    - `last_four` -- the last 4 digits of the phone number of the booking guest
    - `number_of_guests` -- the number of guests in the reservation
    - `guest_email` -- the email address of the booking guest
    - `phone_number` -- the phone number of the booking guest
    - `reservation_url` -- the URL to the reservation
    - `booking_id` -- the booking / reservation identifier
    - Other `Field: Value` lines in the description that the above dedicated
      extractors do not capture become attributes with slugified keys
      (e.g., `Check-In Time: 3:00 PM` becomes `check_in_time`)

### Check-in Tracking

The integration creates a **check-in tracking sensor** for each configured
rental that monitors guest occupancy through a four-state state machine.
Configuring a Keymaster lock enables lock-related transitions and behaviors:

| State | Description |
| --- | --- |
| `no_reservation` | No relevant calendar event |
| `awaiting_checkin` | Event identified, waiting for guest arrival |
| `checked_in` | Guest has arrived |
| `checked_out` | Guest has departed, post-checkout linger active |

The sensor declares the **enum** device class so Home Assistant and other
integrations know the full set of valid states.

**Automatic transitions:**

- `no_reservation` → `awaiting_checkin`: when the coordinator picks up a new
  calendar event
- `awaiting_checkin` → `checked_in`: at the configured check-in time
  (automatic) **or** when the guest uses their door code (requires keymaster
  monitoring)
- `checked_in` → `checked_out`: at the configured check-out time (automatic)
  **or** via the manual checkout action
- `checked_out` → `no_reservation` / `awaiting_checkin`: after the cleaning
  window expires (transitions to `awaiting_checkin` if a same-day follow-on
  reservation exists)

**Sensor attributes:**

- `checkin_state`, `summary`, `start`, `end`, `guest_name`
- `checkin_source` (`automatic` or `keymaster`)
- `checkout_source` (`automatic` or `manual`)
- `checkout_time`, `next_transition`

The check-in sensor state **persists across Home Assistant restarts** and
the integration validates stale states on startup automatically.

**Keymaster event diagnostics:** When enabled in the options flow, the
check-in sensor gains a `keymaster_event_diagnostics` attribute
containing a ring buffer of the last 10
`keymaster_lock_state_changed` events seen by the integration. Each
entry includes the timestamp, lock name, slot number, state, and
disposition (e.g., `accepted`, `rejected_state`, `rejected_slot_zero`,
`rejected_out_of_range`). The integration only records events from
monitored locks. This feature defaults to off; enable it in the
options flow.

**Debug action:** The integration provides a `rental_control.set_state`
service action for testing and development. It forces the check-in sensor into
any valid state (`no_reservation`, `awaiting_checkin`, `checked_in`,
`checked_out`). Use this for debugging only — it bypasses the normal state
machine transitions.

### Keymaster Monitoring Switch

When you configure a Keymaster lock the integration creates a **Keymaster
Monitoring** switch entity. Turning it **on** makes Keymaster unlock events on
the configured lock trigger an immediate check-in transition (the sensor moves
from `awaiting_checkin` to `checked_in` the moment the guest uses their door
code). When **off** (the default), time-based automatic check-in applies.

The integration automatically discovers **child locks** associated with the
configured Keymaster parent lock. It monitors unlock events on any child lock
identically to the parent, so a guest unlocking a secondary lock (e.g., a
Z-Wave deadbolt paired with a relay lock) also triggers check-in.

### Early Checkout Expiry Switch

When you configure a Keymaster lock the integration also creates an **Early
Checkout Expiry** switch entity. Turning it **on** and then performing a
manual checkout via the checkout action shortens the lock code expiry time to
the current time plus a 15-minute grace period instead of the original
reservation end time. This prevents a departed guest from re-entering the
property.

### Manual Checkout Action

The integration provides a `rental_control.checkout` service action for use
in automations or the developer tools. It transitions the check-in sensor
from `checked_in` to `checked_out`. The sensor must be in the `checked_in`
state and the current time must fall within the active reservation window.

### Force Reissue Action

The `rental_control.force_reissue` service action lets an operator rotate one
reservation or managed lock slot through the shared code allocator. Target
exactly one reservation with `entity_id`, or target any managed slot with both
`lockname` and `slot`; slot targeting attaches the live reservation when one
occupies the slot and otherwise clears a ghost code. You must pass the optional `force` flag when the
reservation has already checked in, because rotating the code revokes a
credential the guest may be holding. Use `dry_run` to preview the replacement
code without changing locks, sensors, or the shared registry.

An `accepted` response means Rental Control queued the request or committed
the replacement; it does not confirm a Keymaster write. If the refresh already
refused the request, the response is `refused` with a reason.

For a verified Keymaster booking, Rental Control replaces the PIN in the same
slot without first clearing it. Rental Control restores and confirms the
booking's buffered date limits before enabling the slot or writing the new
PIN. The sensor continues to publish the last confirmed code until Keymaster
reports the replacement. If Home Assistant restarts before the allocator
processes a queued request, invoke the service again. Once the registry commits
a replacement, it retains the old code on a hold until a lock read shows the
slot no longer uses it.

### Unreadable Lock Slots

The integration refuses to issue new door codes while any managed Keymaster
slot stays unreadable — a slot whose Keymaster PIN or name entity reports
`unavailable` or `unknown`, or no longer exists at all. Such a slot may still
hold a working guest credential that the integration cannot see, so issuing into that uncertainty risks a code collision or
clobbers a credential a guest relies on. The behaviour deliberately fails
closed.

In that situation the integration raises a persistent notification naming the
config entry, the lock, and the offending slot numbers, and logs a matching
warning. The integration dismisses that notification as soon as every managed
slot reports its state again.

Watch the scope:

- When a slot goes unreadable before Home Assistant starts, or before the
  affected entry finishes one clean adoption cycle, the integration withholds
  codes for **all** Rental Control entries, not just the affected one. Every
  entry shares one door code space, so the integration must know every code
  on every lock before it can safely issue any code. You may then also see a
  `code adoption pending` notification that lists the entries still waiting,
  annotated with their unreadable slot numbers.
- When a slot goes unreadable later, after that entry already adopted its
  codes cleanly, only that entry stops receiving codes.

**Remedy:** restore readable Keymaster entities for the named slot, so that
its PIN and name entities report a real state again. Deleting those Keymaster
entities does **not** clear the condition: Rental Control still watches every
slot in its configured range and treats a slot with missing entities as
unknown, which keeps the freeze in place. When the slot disappears permanently,
reconfigure this entry's start slot or event count so that the managed range
no longer covers it. Once the slot reads correctly, or leaves the
managed range, the next refresh resumes issuance and clears the notification.
When the slot is permanently dead and you cannot reshape the managed range,
exclude it with the slot exclusion action described below.

### When the Integration Withholds Issuance

An unreadable slot is not the only thing that can stop issuance. A readable
managed slot holding a code that matches no current reservation also fails the
gate closed, because the integration will not issue codes while it cannot
account for a code already on the lock.

Whenever the integration withholds issuance, it logs a single warning naming
the config entry, the lock, every slot holding the gate shut, and the reason for
each slot — `unreadable` or `holds a code that matches no current reservation`.
The warning repeats only when the set of blocking slots changes, and an
informational line records the moment that entry's gate reopens. Issuance then
resumes on the next refresh, unless another entry has yet to finish its first
adoption cycle. Until every entry has adopted once, no entry issues codes
while any of those entries still has a managed slot that the integration has
not read, because all entries share one door code space and that slot could
hold any code. Once the integration has read every slot of an entry that still
holds an unmatched code, that entry withholds codes only for itself; the other entries resume
issuing, and none of them receives a code read from its lock.

An unmatched code usually belongs to a booking that has gone away, and clears
itself once Keymaster finishes clearing the slot. If it persists, clear that
code at the lock.

When the integration cannot verify the shared registry history, it enters
protective-unknown mode. It preserves available registry and recovery evidence and withholds new
issuance, code reuse, and release of existing ownership. Reading locks, an
empty-looking slot, an exclusion, or a current state observation does not
reconstruct missing history or prove that the old credential no longer exists.
Lockless
entries can continue calendar and display tracking, but they cannot issue new
codes while the shared safety state is unknown.

Intact first-run and supported v1 upgrade paths follow the normal validation
and adoption gates. If Rental Control cannot verify history, enabling entries
or completing an adoption scan does not clear protective-unknown status.

### Protected Registry Recovery and Downgrades

#### Linking an upgraded entry to its Keymaster lock

Each entry has one **Keymaster lock** setting. Rental Control remembers the
chosen Keymaster entry rather than its lock name, so renaming the lock in
Keymaster needs no action.

After an upgrade, you link each existing Keymaster-backed entry to its
Keymaster lock once. A Home Assistant Repair names the entry, and Rental
Control pauses its door codes until then; calendar tracking keeps working.
Select **Fix** on the Repair (or open the entry's Options): the **Keymaster
lock** field already shows the lock that matches the entry's old setting, so
submitting it confirms the link and keeps the codes already on that lock.
Choose **Decide later** to leave the entry unlinked for now.

If you delete the linked Keymaster entry, a Repair asks you to choose another
lock or calendar only. Door codes stay paused until you do, or until you
restore that Keymaster lock. Rental Control never picks a replacement lock for
you, even one with the same name.

Switching an entry to another lock, or to no lock, stops tracking the codes it
placed on the old lock but does not remove them. A one-time notice reminds you
to remove them in Keymaster if that lock is still in use.

The shared registry protects code ownership, pending operations, and clear
fences. If Rental Control reports that it cannot verify this history:

1. Stop Home Assistant and preserve the current registry, protection marker,
   and any quarantine evidence exactly as found. Do not edit, delete, copy
   over, or restore these files while Home Assistant or Rental Control is
   running.
2. Do **not** accept Home Assistant's generic storage-corruption repair
   prompt as proof of recovery. Home Assistant may quarantine a damaged file
   and create a default or a fresh v1 registry; neither action restores the
   missing safety history.
3. Do not reinstall, reload, or downgrade to try to clear the warning.
   Rental Control has no supported external restore procedure or operator
   override in this release. A matching backup pair, checksum, timestamp,
   current lock state, or operator attestation alone does not establish that
   a backup is complete and current. A markerless v1 backup cannot establish
   completeness. Persistent status explains that issuance, reuse, and release
   may remain blocked indefinitely until a supported recovery method exists.
4. Seek maintainer guidance before any recovery attempt and provide only
   sanitized status information; do not post registry or marker contents,
   paths, PINs, or quarantine contents.

Do not infer whether an unverified code is present, absent, visible, or
reusable. Pending holds and clear work remain until operators can verify the
exact original entry, physical lock, slot, owner, and required fresh evidence.
Confirming an upgraded entry's pre-selected lock records in the protected
registry that the entry's existing codes belong to that lock. That record does
not confirm a clear or hold release. The integration never transfers known
work from one Keymaster entry to another; switching locks releases the entry's
tracking instead.

The integration keeps resolved fence history to preserve evidence that rejects
unsafe owner reuse. Diagnostics report only its count and oldest age; the
integration does not prune history without a proven safe checkpoint.
Registry-size limits remain fail-closed: if the integration cannot safely
commit the complete protected snapshot within its size bound, it stops
protected operations rather than discarding tombstones. This release offers
no operator command to compact or prune that history.

#### Platform availability

Linux/POSIX tests cover the protected registry file and process-lock path.
This release has no native Windows tests for path traversal, ACL or lock
behavior. The integration fails closed for protected registry operations on
Windows.
Code issuance, reuse, release and dependent lock writes remain gated when the
protected store is unavailable, while lockless calendar and display tracking
remain available. This is not a claim of native Windows protected-operation
support.

Rental Control v4.0.3 checks the top-level version-2 header and refuses to
load the new registry format before allocator use, regardless of whether the
inner payload is valid. If the registry contains corrupt JSON, older
Home Assistant/Rental Control storage handling may quarantine it and treat it
as absent; v4.0.3 does not enforce the new protection marker. Do not run that
older version against damaged or quarantined registry state. Reinstalling a
newer version cannot reconstruct missing history. Rolling back both the
registry and marker together can also evade detection; the protocol has no
independent external record that proves the latest pair.

### Slot Exclusion Action

The `rental_control.set_slot_exclusion` service action tells one entry to stop
counting one unreadable slot against the issuance gate, which restores door
code issuance without reshaping the managed range. Target the entry with
`entity_id` or with `lockname`, and name the slot with `slot`. Pass
`excluded: false` to withdraw an exclusion, `reason` to record why you made
it, and `dry_run: true` to see what the action would decide before it decides
it.

The action refuses, and tells you why, when:

- the slot sits outside the entry's managed range,
- the slot currently reads correctly, or
- the entry's own allocator records already claim the slot.

No override exists for any of these refusals. The readable-slot refusal is
what keeps you from excluding a slot that holds a working guest credential.

An exclusion is a standing statement about one slot on one entry, and the
integration re-checks it every refresh. When the slot reads correctly again,
or leaves the managed range, the integration drops the exclusion and dismisses
its notification; nothing you need to remember to undo. While an exclusion
stands, the integration raises a persistent notification naming the entry, the
lock, the slot, and your recorded reason, in place of the unreadable-slot
notification for that slot.

Accept the residual risk before you use it: an excluded slot may still hold a
code the integration cannot read, so a newly issued code could duplicate it.
The integration keeps treating the slot as blocked and never writes to it or
clears it.

Exclusions live in the config entry's stored data rather than in its options,
so **saving the options flow for an entry drops every exclusion it holds** and
returns that entry to the fail-closed behaviour. Invoke the action again if
the slot is still dead.

### Home Assistant Events

The integration fires events on the Home Assistant event bus for use in
automations:

| Event | Fired When |
| --- | --- |
| `rental_control_checkin` | Guest transitions to checked-in |
| `rental_control_checkout` | Guest transitions to checked-out |

Both events include attributes: `summary`, `guest_name`, `entity_id`, `start`,
`end`, and `source`.

### Door Code Generation

- Optional code length starting at 4 digits (requires even number of digits)
- 3 door code generators are available:
    - A check-in/out date based 4 digit (or greater) code using the check-in
      day combined with the check-out day (default and fallback in the case
      another generator fails to produce a code)
        - Codes optionally regenerate when the reservation start or end
          dates are at least 1 day in the future
    - A random 4 digit (or greater) code based on the event description
    - The last 4 digits of the phone number. This works when the event
      description contains '(Last 4 Digits): ' or 'Last 4 Digits: ' followed
      by a 4 digit number. This is the most stable generator, but requires
      the event descriptions to have the needed data. The previous two methods
      can have the codes change if the event makes changes to length or to
      the description.
- All events get a code associated with them. If the criteria to create the
  code are not fulfilled, the check-in/out date based method serves as
  a fallback

### Keymaster Integration

- Integration with [Keymaster](https://github.com/FutureTense/keymaster) to
  control door codes matched to the number of events tracked
- Automatic slot assignment with **deduplication**: the same guest reservation
  never occupies more than one lock code slot even when calendar data shifts
  between refreshes
- **Slot reconciliation**: the integration periodically verifies that all
  populated Keymaster slots match current calendar events. When a reservation
  gets cancelled or removed from the calendar, its slot clears automatically.
  Matching uses guest name, time-range overlap, and UID tiebreaker to handle
  edge cases like same-name guests with different date ranges
- Slot command retry with escalation: if a lock code set/clear command fails
  after 3 attempts the integration creates a persistent notification alerting
  the user to take manual action

#### Bookings-Only Calendars

Booking.com's iCal export no longer identifies guests. Every event
carries the title `CLOSED - Not available`, whether it covers a real
reservation or a date the host blocked. The integration normally skips
events summarised `Blocked` or `Not available`, because Airbnb, Google
Calendar and PMS feeds use those words for genuine blocks, so such a
feed produces no door codes at all.

- **`bookings_only_feed`** (boolean, default: on for `booking.com`
  calendar URLs, off for everything else) — assert that this calendar
  publishes confirmed bookings and nothing else

A Booking.com calendar defaults to bookings-only, whether you added it
before or after this option existed, so its door codes work without
any action from you. Turn the option off in the integration's options
if your feed also exports blocked dates: in Booking.com's extranet
that is the difference between exporting booked dates only and
exporting booked plus closed dates. Every other calendar defaults to
off and keeps the normal `Blocked`/`Not available` filtering.

Leaving the option on for a calendar that does publish blocked dates
issues guest door codes for those blocks, so only turn it on for a
calendar that never publishes them.

When the option is on and an event carries no usable name, the
integration names the slot after a short token derived from the
event's calendar `UID`, for example `Booking A3F9K2`. The token is a
stable hash, so the reservation number itself never reaches the lock,
and the name survives an amendment to the stay: when a booking's dates
move upstream, the reservation keeps its slot and its door code rather
than taking a fresh slot and a new code. A feed that publishes no
usable `UID` falls back to naming the slot after the stay, for example
`Booking 23 Oct - 25 Oct 2026`; such a name does shift with the dates.
The option also takes precedence over
"ignore events that are not standard reservations", which would
otherwise discard the same events.

#### Slot Name Trimming

Some locks (e.g., Schlage via Keymaster) impose a character limit
for slot names. The integration can optionally trim event names to fit
within a configured length on word boundaries. Enable this feature in
the options flow when you configure a Keymaster lock:

- **`trim_names`** (boolean, default: off) — enable slot name trimming
- **`max_name_length`** (integer, default: 16, min: 4) — character
  length cap for slot names

When enabled, the integration trims names on word boundaries. If a
single word exceeds the cap, the integration hard-truncates it. The
event prefix counts toward the limit.

#### Lock Code Buffer Times

Configurable pre/post buffer times control when lock codes activate
and deactivate relative to the reservation schedule:

- **`code_buffer_before`** (integer, default: 0) — minutes before
  check-in to activate the lock code
- **`code_buffer_after`** (integer, default: 0) — minutes after
  checkout to deactivate the lock code

The buffer **only** affects when the physical lock code is valid on
the lock. It does not change calendar event display times, check-in
sensor timing, event override matching, or auto check-in/checkout
scheduling. If a guest arrives during the buffer window and uses
their code, the check-in sensor correctly transitions to `checked_in`
(when you enable Keymaster monitoring).

#### Keymaster Event Diagnostics

An opt-in diagnostic attribute on the check-in tracking sensor records
the last 10 `keymaster_lock_state_changed` events seen by the
integration. Enable it in the options flow:

- **`enable_keymaster_event_diagnostics`** (boolean, default: off)

When enabled, the check-in sensor gains a
`keymaster_event_diagnostics` attribute. Each entry includes the
timestamp, lock name, slot number, state, and disposition. The
integration only records events from monitored locks.

- Custom calendars work as long as they provide a valid ICS file via an HTTPS
  connection.
    - Create rental events as all-day events (the way rental platforms provide
      them)
    - Create maintenance style events with explicit start and end times
    - The event Summary (aka event title) _may_ contain the word Reserved.
      This causes the slot name to generate in one of two ways:
        - When Reserved appears followed by ' - ' and then something else, the
          integration uses the part after the dash
        - When Reserved is _not_ followed by ' - ' then the full summary
          becomes the slot name
        - When the Summary contains nothing else _and_ the Details contain
          something that matches an Airbnb reservation identifier of
          `[A-Z][A-Z0-9]{9}` that is a capital alphabet letter followed by 9
          more characters that are either capital alphabet letters or numbers,
          then the slot will get this
        - If the Summary is _just_ Reserved and there is no Airbnb code in the
          Description, then the integration ignores the event for purposes of
          managing a lock code.
        - Any of the other supported platform event styles for the Summary
          work as long as the Summary conforms to the pattern.
        - The best Summary on a manual calendar is your guest name. The entries
          need unique names over the sensor count worth of events or Rental
          Control will run into issues.
    - The Description of the event can include extra details that the
      integration extracts into sensor attributes.
        - Phone numbers for generating door codes in one of two ways
            - A line in the Description matching this regular expression:
              `\(?Last 4 Digits\)?:\s+(\d{4})` -- This line always takes
              precedence for generating a door code based on last 4 digits.
            - A line in the Description matching this regular expression:
              `Phone(?: Number)?:\s+(\+?[\d\. \-\(\)]{9,})` which will then
              have the "air" squeezed out of it to extract the last 4 digits
              in the number
        - Number of guests
            - A line in the Description that matches: `Guests:\s+(\d+)$`
            - The following lines also work and their values sum together:
                - `Adults:\s+(\d+)$`
                - `Children:\s+(\d+)$`
        - The integration extracts email addresses from the Description by
          matching against: `Email:\s+(\S+@\S+)`
        - Reservation URLs match against the first URL in the Description

### Using Door Codes Without Keymaster

An entry with no Keymaster lock still generates a door code for every
reservation and publishes it on the event sensors. Automations can use
it to drive a lock that Keymaster does not support. Rental Control
never touches such a lock: adding, changing and removing the code is
your automation's job, and the sensor attributes below are its only
input. This section describes what those automations can rely on.

Each event sensor carries these attributes. While the sensor shows
`No reservation`, every one except `summary` is empty (`None`).

| Attribute | Value |
| --- | --- |
| `start` | Timezone-aware datetime when the stay begins, in the calendar's configured timezone. All-day events use the configured check-in time |
| `end` | Timezone-aware datetime when the stay ends, likewise using the configured checkout time |
| `slot_name` | The guest's name as the integration derives it from the event; see [Bookings-Only Calendars](#bookings-only-calendars) for anonymous bookings |
| `slot_code` | The door code, a string of digits of the configured code length. It can start with `0`, so treat it as text |
| `slot_number` | Always empty on an entry without a lock; do not key anything on it |
| `uid` | The event's calendar `UID`, when the feed provides one |
| `summary`, `description`, `location`, `eta_days`, `eta_hours`, `eta_minutes` | Event details and the time until `start` |

The integration guarantees the following:

- **When `slot_code` is present.** From the first refresh after a
  reservation enters the calendar window for as long as its event
  appears in the event sensors, provided the event yields a
  `slot_name`. Checking out does not remove it: when the check-in
  sensor moves to `checked_out` (at the end time, or earlier through
  the manual checkout action), the code stays published until the
  event leaves the sensors at the end of the checkout day. An event
  that yields no slot name, such as a bare `Reserved` with no
  reservation code, never gets one.
- **When `slot_code` is absent.** When the integration declines to
  issue a code, the field is empty and the log carries a warning or
  error saying why. A refresh that fails outright keeps publishing the
  last codes it issued.
- **An empty `slot_code` is not a removal instruction.** It means the
  integration has no code to publish. Drive removal from the stay's
  `end`, or from the lock's own expiry, and cache the code yourself if
  your lock needs the value to delete it.
- **Stability.** A stay's code does not change between refreshes while
  the booking stays the same. A booking whose name, dates or
  description change can receive a new code, depending on the
  [code generator](#door-code-generation), so react to changes in
  `slot_code` rather than reading it once. For anonymous bookings, a
  `slot_name` derived from the calendar `UID` survives date changes;
  one derived from the dates does not.
- **Checkout-day retention.** An event stays in the event sensors and
  in the calendar's event list (calendar cards, `calendar.get_events`)
  for the whole local day on which it ends, until local midnight. A
  noon checkout stays visible for twelve hours after `end`. The
  calendar entity's own state and current-event attributes move on at
  `end`, so do not drive removal from them.
- **A cancelled booking disappears.** Once a reservation leaves the
  feed, its event leaves the sensors, so delete its code from your
  lock through your own records.

> **Warning:** an automation that fires a fixed delay after `end` never
> runs if `end` plus that delay crosses local midnight, because the
> event has gone by then. A 22:00 checkout leaves only two hours. Keep
> the delay short enough for your latest checkout, or record `end` when
> you program the code.

Events sort by start time, so on a turnover day the departing stay
remains in `event_0` until midnight and the arriving guest appears in
`event_1`. Watch every event sensor, and make your lock actions
idempotent per reservation. Key them on `uid` when your feed provides
one, otherwise on `slot_name` together with `start` and `end`: two
stays can share a guest name.

A sketch for a lock that accepts time-bounded codes. It reprograms
the code whenever the code or the stay's dates change. Replace
`script.lock_add_code` and `script.lock_remove_expired_codes` with the
actions your lock provides:

```yaml
- alias: Program guest door code
  mode: queued
  triggers:
    - trigger: state
      entity_id:
        - sensor.my_calendar_rental_control_event_0
        - sensor.my_calendar_rental_control_event_1
      attribute: slot_code
    - trigger: state
      entity_id:
        - sensor.my_calendar_rental_control_event_0
        - sensor.my_calendar_rental_control_event_1
      attribute: start
    - trigger: state
      entity_id:
        - sensor.my_calendar_rental_control_event_0
        - sensor.my_calendar_rental_control_event_1
      attribute: end
  conditions:
    - condition: template
      value_template: >
        {{ trigger.to_state.attributes.slot_code not in [none, ''] }}
  actions:
    - action: script.lock_add_code
      data:
        name: "{{ trigger.to_state.attributes.slot_name }}"
        code: "{{ trigger.to_state.attributes.slot_code }}"
        start: "{{ trigger.to_state.attributes.start }}"
        end: "{{ trigger.to_state.attributes.end }}"

- alias: Remove expired guest door codes
  triggers:
    - trigger: template
      value_template: >
        {% set end = state_attr('sensor.my_calendar_rental_control_event_0',
                                'end') %}
        {{ end is not none and now() >= end + timedelta(hours=3) }}
  actions:
    - action: script.lock_remove_expired_codes
```

## Installation

Rental Control requires Home Assistant 2026.11 or later and is in the
default catalog of the Home Assistant Marketplace.

1. In Home Assistant, go to **Settings** > **Marketplace**, or press the
   following button [![Open your Home Assistant instance and open a
repository inside the Home Assistant
Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tykeal&repository=homeassistant-rental-control&category=integration)
1. Search for `Rental Control` and install it
1. Rental Control has a config flow, so it goes straight to setup with no
   restart. Select **Add Integration** and follow the [Setup](#setup)
   section to finish the configuration

### Keymaster (optional)

[Keymaster](https://github.com/FutureTense/keymaster) is optional. Rental
Control needs it only to program lock slots automatically; see
[Keymaster Integration](#keymaster-integration) and, for Booking.com
feeds, [Bookings-Only Calendars](#bookings-only-calendars). Without
Keymaster, the integration still provides calendars, sensors and door
codes, for example to drive a lock from a blueprint.

Rental Control supports Keymaster v0.8.0 or newer, and CI tests it
against the latest Keymaster release. With an older Keymaster, Home
Assistant shows a Repair noting the version is outside tested support.

### Calendar Triggers in Home Assistant 2026.11

From Home Assistant 2026.11, `calendar.event_started` and
`calendar.event_ended` triggers no longer default to
`offset_type: before`; the sign of the offset now sets the direction.
Check any YAML automation on a Rental Control calendar that uses an
offset without `offset_type`. The change does not affect triggers you
created in the UI. See the
[2026.11 release notes](https://rc.home-assistant.io/blog/2026/10/28/release-202611/)
for details.

## Setup

Set up the integration through the GUI.

- Press the following button to install the `Rental Control` integration
  [![Open your Home Assistant instance and start setting up a new
integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=rental_control)
- Follow the prompts and then press `OK` on the question about installing
  `Rental Control`
- Enter a name for the calendar, and the calendar's `ics` URL (see FAQ)
- By default the integration creates 5 sensors for the 5 next upcoming events
  (sensor.rental_control\_\<calendar_name\>\_event_0 ~ 4). You can adjust this
  to add more or fewer sensors
- The calendar refresh rate defaults to every 2 minutes but you can set it to
  0 for as often as possible (about every 30 seconds) or up to once per day
  (1440). This adjusts in minute increments
- The integration considers events with a start time up to 365 days (1 year)
  into the future by default. You can also adjust this when adding a new
  calendar
- Set your checkin and checkout times. All times use 24 hour format. These
  times apply to all-day calendar events. If the events come in with times
  already attached, the integration uses those times instead of the defaults
- **Honor event times**: enable this option if your calendar source (e.g., a
  PMS like Guesty) provides actual check-in/check-out times in the events.
  When enabled, the integration always uses the calendar-provided times and
  pushes any time changes to Keymaster. When disabled (the default), times
  stored in Keymaster slots take precedence after initial assignment
- The cleaning window (default 6 hours) controls how long the check-in sensor
  stays in the `checked_out` state after a guest departs before transitioning
  to `no_reservation` or `awaiting_checkin` for the next guest. You can set
  this from 0.5 to 48 hours
- For configuration managing a Keymaster controlled lock, choose it in the
  **Keymaster lock** field during initial setup (or later in Options) and set
  the starting slot for the integration.

    - Make sure you have Keymaster fully working before trying to use the slot
      management component of Rental Control.
    - **NOTE:** Rental Control takes full control of the Keymaster slots
      defined for management. Any data in the slots gets overwritten by Rental
      Control when it takes over the slot unless it matches event data for the
      calendar.
    - The following portions of a Keymaster slot will influence (that is
      override) data in the calendar or event sensor (unless you enable
      **Honor event times**, in which case the calendar always wins for
      events with explicit times):
        - Checkin/out TIME (not date) will update the calendar event and also
          the sensor tracked information. **NOTE:** If you use a timezone that
          is _not_ the system timezone on your calendar, you will run into
          weird and unexpected issues as that combination has no support yet!
        - Door code - by default when the integration updates the slot it uses
          the code that the sensor extracted / created. If you need to override
          the code you may do so after the slot update. This is useful if you
          have a non-managed slot that has the same door code (or starting
          code, typically first 4 digits) as the generated code and thus
          causes the slot to not function properly
    - **Slot name trimming**: if your lock has a character limit for slot
      names, enable **`trim_names`** and set **`max_name_length`** (default
      16, min 4). The integration trims names on word boundaries
    - **Lock code buffers**: set **`code_buffer_before`** and
      **`code_buffer_after`** (minutes) to make lock codes activate before
      check-in or stay active after checkout. Buffers only affect the
      physical lock code — not calendar times or sensor transitions
    - **Keymaster event diagnostics**: enable
      **`enable_keymaster_event_diagnostics`** to add a ring buffer of the
      last 10 keymaster events as an attribute on the check-in sensor.
      Useful for debugging lock code issues

## Reconfiguration

This integration supports reconfiguration after initial setup

- Press this button [![Open your Home Assistant instance and show an
integration.](https://my.home-assistant.io/badges/integration.svg)](https://my.home-assistant.io/redirect/integration/?domain=rental_control)
- Select the calendar and then select `Configure`
- Reconfigure as if you were setting it up for the first time

**NOTE:** Changes may not appear right away. The default update cycle checks
for updates every 2 minutes and events refresh around every 30 seconds. To
force a full update right away, select the `...` menu next to `Configure` and
select `Reload`

## Downloading Diagnostics

When reporting a problem — especially "the door code was never
created" — attach a diagnostics download. Open **Settings** >
**Devices & Services** > **Rental Control**, select the `...` menu next
to the affected entry and choose **Download diagnostics**.

The file reports the entry configuration, the shared door-code
allocator state, the latest reconciliation plan, the observed state of
every managed Keymaster slot, and the current reservations. You can
safely attach the file to a public issue. Diagnostics never include a
door code — only whether a slot holds a code, plus its digit count —
and the integration redacts the calendar URL, guest names, calendar
summaries, booking references and the free-form text of lock command
failures and slot exclusion notes. Reservation dates and durations drop
out entirely and reservation identities become per-download tokens,
because a code generator can rebuild a code from either one.

Protected-registry diagnostics also report a fixed `failure_code` when
available, without file contents or exception details.

If a log reports `Stale set token`, its `reason` identifies the safety
check that rejected the write result, without including guest details
or PINs. Include that reason when reporting the warning. Investigate it
even if the booking later appears correct.

## Known issues

While the integration supports reconfiguration, some options may not fully
update after a change. If you have issues with reconfigured options not taking
effect, try reloading the particular integration installation or restart Home
Assistant.

## Frequently Asked Questions

### Why does my calendar events say `Reserved` instead of the guest's name?

AirBnB does not include guest or booking details in the invite. What the `ics`
data includes varies by provider. Calendar `ics` URLs from some 3rd party
tools (e.g. Host Tools and Guesty) do include guest information and will show
that rather than `Reserved` in calendar events.

### Where can I find my rental calendar's `ics` URL?

Each provider has slightly different instructions:

- [AirBnB](https://www.airbnb.com/help/article/99)
- [VRBO](https://help.vrbo.com/articles/Export-your-reservation-calendar)
- [Host Tools](https://help.hosttools.com/en/articles/5128627-how-do-i-export-an-ical-link-from-host-tools)

### How do I use custom calendars?

Custom calendars work as long as they provide a valid ICS file via an HTTPS
connection. You can structure the events on the calendar in different ways.

We recommend that the event Summary (aka event title) contain the guest's name
and not the word `Reserved`. We also strongly recommend that any calendar
entries across the sensor count worth of events have unique names. If the
entries are not unique, Rental Control may run into issues as the event Summary
drives the slot management.

The integration extracts the following data from the Description of the event
(and the match keys):

- Phone numbers for generating door codes in one of two ways
    - A line in the Description matching this regular expression:
      `\(?Last 4 Digits\)?:\s+(\d{4})` -- This line always takes precedence
      for generating a door code based on last 4 digits.
    - A line in the Description matching this regular expression:
      `Phone(?: Number)?:\s+(\+?[\d\. \-\(\)]{9,})` which will then have the
      "air" squeezed out of it to extract the last 4 digits in the number
- Number of guests
    - A line in the Description that matches: `Guests:\s+(\d+)$`
    - The following lines also work and their values sum together:
        - `Adults:\s+(\d+)$`
        - `Children:\s+(\d+)$`
- The integration extracts email addresses from the Description by matching
  against: `Email:\s+(\S+@\S+)`
- Booking IDs match against: `Booking ID:\s*(.+)$`
- Reservation URLs match against the first URL in the Description
- **Dynamic attributes**: other `Field: Value` lines in the description that
  do not match the above patterns become sensor attributes with slugified keys
  (lowercase, spaces and special characters replaced with underscores)

An example calendar entry with this data might look like this:

```
Title: John and Jane Doe
Description:
    Phone: 555-555-5555
    Email: jdoe@example.com
    Guests: 2
    Booking ID: ABC-123456
    Property: Beach House
    https://www.example.com/reservation/123456789
```

The integration extracts the following information from this event:

```
Slot name: John and Jane Doe
Phone number: 555-555-5555
Last four: 5555
Email: jdoe@example.com
Number of guests: 2
Booking ID: ABC-123456
Reservation URL: https://www.example.com/reservation/123456789
Dynamic attribute "property": Beach House
```

### Automation Examples

Here are some examples of automations that work with Rental Control.

> **Note:** The entity IDs below use the current naming pattern. If you
> set up your integration before the naming change, your entity IDs may
> follow the older `sensor.rental_control_<calendar>_event_N` pattern.
> Check your entity registry for exact IDs.

- Manage thermostat for guests and between guests
    ```yaml
    alias: Manage Thermostat for Guests
    mode: single
    triggers:
      - entity_id:
          - sensor.my_calendar_rental_control_event_0
        attribute: description
        trigger: state
        to: 'No reservation'
        for:
          hours: 1
          minutes: 0
          seconds: 0
        id: No Reservations
      - entity_id:
          - sensor.my_calendar_rental_control_event_0
          attribute: eta_days
          for:
            hours: 1
            minutes: 0
            seconds: 0
          above: 1
          id: Between Guests
          trigger: numeric_state
      - entity_id:
          - sensor.my_calendar_rental_control_event_0
        attribute: eta_minutes
        below: 180
        id: Guests
        trigger: numeric_state
      - entity_id:
          - sensor.my_calendar_rental_control_event_1
        attribute: eta_minutes
        below: 180
        id: Guests
        trigger: numeric_state
      - entity_id:
          - calendar.my_calendar_rental_control
          to: 'on'
          id: Guests
          trigger: state
    conditions: []
    actions:
      - choose:
          - conditions:
              - condition: trigger
                  id: No Reservations
              sequence:
              - service: climate.set_temperature
                  target:
                  entity_id: climate.thermostat
                  data:
                  temperature: 65
          - conditions:
              - condition: or
                  conditions:
                    - condition: trigger
                        id: Between Guests
                    - condition: trigger
                        id: Guests
              sequence:
              - service: climate.set_temperature
                  target:
                  entity_id: climate.thermostat
                  data:
                  temperature: 72
    ```

## Development & Testing

### Running Tests

This project uses [pytest](https://docs.pytest.org/) with
[pytest-homeassistant](https://github.com/home-assistant/core/tree/dev/packages/pytest-homeassistant)
for testing.

The Keymaster tests run against real upstream release packages: the pinned
v0.8.0 baseline and the latest Keymaster release. Pytest never downloads
them. Fetch them once with `tests/fixtures/keymaster_releases.py` and point
`RC_UPSTREAM_ARTIFACTS_DIR` at the result; the
[fixture quickstart](specs/025-resolve-keymaster-entities/quickstart.md)
has the exact commands. Fetch again to pick up a new Keymaster release.

```bash
# Run all tests
python -m pytest tests/

# Run with coverage report
python -m pytest tests/ --cov=custom_components.rental_control --cov-report=term-missing

# Run unit tests
python -m pytest -m unit

# Run integration tests
python -m pytest -m integration

# Run a specific test file
python -m pytest tests/unit/test_config_flow.py -v
```

### Test Structure

| Directory | Marker | Description |
| --- | --- | --- |
| `tests/unit/` | `unit` | Fast isolated tests for individual components |
| `tests/integration/` | `integration` | Tests verifying component interactions |
| `tests/fixtures/` | — | Shared test data (ICS calendars, mock entries) |

### Pre-commit Hooks

All commits must pass [pre-commit](https://pre-commit.com/) checks:

```bash
pre-commit install
pre-commit run --all-files
```

### Type Checking

[mypy](https://mypy-lang.org/) checks the integration, its tests and the
helper scripts against the locked dependencies in `uv.lock`. The `mypy`
pre-commit hook runs it for you, and the **Type Check** workflow
enforces it on every pull request. To run it directly:

```bash
uv run --extra test mypy --show-error-codes custom_components/ scripts/ tests/
```

### Release Notes

Release notes live in `releasenotes/notes/` as
[reno](https://docs.openstack.org/reno/latest/) snippets, written in
Markdown. Add one in the same pull request as the change it describes:

```bash
uv run reno new <slug>
uv run reno lint
```

Fill in the sections that apply (`upgrade`, `features`, `fixes`,
`deprecations` or `security`) and delete the rest. A breaking change
(a `Type!:` title or the `breaking-change` label) must add a note. The
draft GitHub release shows every note added since the last release tag,
above the list of pull requests. To preview it:

```bash
uv run python scripts/render_release_notes.py
```
