# VoiceGuard runbook

What to do when VoiceGuard is under heavy or hostile traffic, or something
breaks. Kept short on purpose: find the situation, do the steps, tell the team.
Who is watching, and when, is in the team's own rota (not in this repo).

## Where to look

- **Is it up?** `curl -sI https://api.get-voiceguard.tech/health` should say
  `200`. The free Render instance sleeps when idle: the first request after a
  quiet spell can take about a minute.
- **Down alerts (#167):** two checks watch `/health`:
  - **UptimeRobot** (free plan, Sumehra's account) every 5 minutes. It emails
    Sumehra when the API stops answering and again when it's back; a Gmail
    filter on that inbox forwards the alerts to the rest of the team (#229; the free
    plan has no team members). This is the one to rely on, and it also keeps
    Render from sleeping.
  - **GitHub's Uptime workflow** (`.github/workflows/uptime.yml`) opens an
    "API is down" issue after two failed tries and closes it when it's back.
    GitHub runs it only every few hours in practice, so treat it as a backup.
- **Backend logs:** the Render dashboard (needs the Render account owner). Lines to look for:

  | Log line | Means |
  |---|---|
  | `login_locked` | An account was locked after repeated wrong passwords |
  | `voice_check_rejected` / `voice_check_approved` | A voice check's outcome |
  | `voice_check_unavailable` | Speech-to-text or the voice model service is failing |
  | `transcription_budget_used_up` | The daily speech-to-text budget is spent |
  | `client_address_missing` | Per-client limits can't tell clients apart (check `CLIENT_IP_SOURCE`) |
  | `switch_unreadable` | A pause switch couldn't be read; the last value is kept |
  | `email_unavailable` | Sending email is failing |
  | `audit_not_recorded` | A security event wasn't saved, or didn't reach PostHog |
  | `Server not configured` | A required setting is missing on the server |

- **PostHog** (team project): the backend's events, without personal data
  (#278). Worth checking:

  | Event | Means |
  |---|---|
  | `api_started` | The API started; `version` is the deployed commit, so it shows whether Render runs the latest release |
  | `service_unavailable` | A request got a 503; `part` says why (database, speech_to_text, model_service, email, budget, config, model_mismatch, or `paused_<switch>`: someone turned away by a pause) and `path` which route. `config` is a missing or wrong setting (e.g. `VOICEPRINT_KEY`), not an outage; `model_mismatch` means the model service answered from a build we can't use (too old, or a different model), so check the Space. At most 60 a minute of each part |
  | `speech_to_text_call` / `model_service_call` | Each call's `outcome` (`ok`, `unreadable`, `unavailable` or `error`; the model service also `unusable`: it answered, but with something we can't use, see `model_mismatch` above) and `seconds`, and the model (`model`, `liveness_model`): slow or failing outside services, and which model is really live |
  | `passage_refused` | For a voice check, `reason` `used` is what a replayed request looks like. The app always asks for a new passage after a 503, so a `used` isn't the app retrying after an outage, and a spike of `used` during one still deserves a look; `replaced` and `expired` are ordinary; `used_or_replaced` is a passage handed out before this was recorded (either one, can't tell which), so only right after a release; `not_found` is no such passage for that account; `unknown` means the database couldn't say. For enrollment, `reason` is `expired_or_used` (which one isn't looked up). At most 60 a minute of each reason |
  | `email_not_sent` | An email failed; `purpose` says which kind, `reason` why |
  | `health_warning` | `kind` is `switch_unreadable`, `client_address_missing` or `audit_not_saved` (the same as the log lines above); each problem at most once every 10 minutes |
  | `session_refused` | Refused sessions by `reason` and `path`; a burst of `invalid` or `other_site` may be someone probing. At most 60 a minute of each reason, so that count tops out during a flood while the other reasons still come through |

- **The pause switches:** `python scripts/switch.py status` (see below).

## Pause switches

Three parts of the app can be paused without a code change or redeploy:

| Switch | Pauses |
|---|---|
| `signups` | Creating accounts |
| `voice_checks` | New passages and voice checks (paid speech-to-text) |
| `enrollment` | Adding Voice ID samples (paid speech-to-text and the voice model service) |

Sign-in is never paused. A paused route answers `503` and the app says that part
is paused for now.

**Pause `signups` whenever you pause `enrollment`, and pause it first:** each switch
takes up to 30 seconds to apply, so wait that long before pausing `enrollment`.
A new account can only set up its Voice ID within 30 minutes of signing up, or of
confirming its email when confirmation is on, so anyone whose 30 minutes start
while enrollment is paused misses that window for good (recovery only replaces
a Voice ID that already exists). A `signups` pause holds both signing up and confirming (see below).
Turn them back on the other way round: `enrollment` first, wait 30 seconds, then
`signups`, so no new account starts its 30 minutes while enrollment is still off.
`switch.py` warns when enrollment is off and sign-ups are on.

**Pausing `voice_checks` locks everyone out of their account.** Sign-in still
works, but the account only opens after a passed voice check, so pause it only
for a real emergency (for example, speech-to-text spend running away).

**Pausing `signups` also pauses confirming an email and sending a new code**
(#217). Confirming opens the 30 minutes in which a new account can set up its
Voice ID, so it waits until sign-ups are back. People waiting to confirm are
told sign-ups are paused; a code they already have keeps working until it
expires (15 minutes), and after that they ask for a new one. An account that
never confirms is deleted after 24 hours, so in a pause longer than that, some
people will need to sign up again.

**Pausing `enrollment` also pauses replacing a Voice ID** (#20, #252). Once
failed voice checks have paused someone's checks, or from Settings, they can
ask for an emailed code and record a new Voice ID; a confirmed code opens 30
minutes for that, so both the code and the recording wait until enrollment is
back. Their old Voice ID keeps working meanwhile.

From `backend/`, with the virtual environment active and the team `.env`:

```
python scripts/switch.py status
python scripts/switch.py signups off --by <your name> --reason "<why>"
python scripts/switch.py signups on  --by <your name> --reason "<why>"
```

The API picks a change up within 30 seconds, as long as it can read the database.
Each change keeps who, when and why, and is also recorded as a security event
(`switch_paused` / `switch_resumed`); the script warns if that event couldn't be
saved or didn't reach PostHog. The switch itself has changed either way. If the database can't be read, the API keeps
the last value it read (`switch_unreadable` in the log), or leaves the part on if
it hasn't read one since it started. Backup for that case: on the server, set
`SIGNUPS_ENABLED`, `VOICE_CHECKS_ENABLED` or `ENROLLMENT_ENABLED` to `false` and
redeploy (a few minutes); that pauses the part whatever the database says, until
the setting is removed and the server redeployed again.

## Situations

**A flood of new accounts.** Pause `signups`. Per-client limits and an overall
cap already slow this down; the switch stops it outright. Turn it back on once
the logs are quiet.

**Speech-to-text spend climbing fast.** Pause `voice_checks`, then `signups`,
then `enrollment` (see above): enrollment samples use the same paid
speech-to-text and the same daily budget. The daily budget stops paid calls when
it runs out; pausing stops new ones within 30 seconds (calls already under way
finish). Check the provider's usage page.

**The daily speech-to-text budget is spent** (`transcription_budget_used_up`).
**This locks everyone out of their account until midnight UTC:** voice checks
and enrollment samples answer `503` "try later", and an account only opens after
a passed voice check. Tell the team at once; raising `TRANSCRIPTION_DAILY_BUDGET`
on the server is the only way to restore sign-in sooner. It redeploys, which
takes a few minutes plus a cold start.
Meanwhile pause `signups`: a new account has only 30 minutes to set up its Voice
ID from signing up, or from confirming its email, so anyone who signs up or
confirms now would miss that window (the `signups` pause holds both). `switch.py`
won't warn here, since the `enrollment` switch is still on. Turn `signups` back
on after midnight UTC, or as soon as a raised budget is live. People who signed
up or confirmed in the 30 minutes before the budget ran out can't set up their
Voice ID either; a raised budget lets those with time left finish.

**The voice model service failing or overloaded** (`voice_check_unavailable`
for the voice model). Pause `signups`, then `enrollment` (see above; enrollment is
the heaviest); if voice checks fail too, pause `voice_checks`. Check the model
service's status page.

**One client hammering the API.** Per-client limits answer `429` to it on their
own. If it gets past them, pause the part it's hitting and tell the team; blocking
an address at the hosting edge needs the hosting account owner.

**A secret may have leaked** (in a commit, a screenshot, a chat):

| Secret | What to do | Side effect |
|---|---|---|
| `JWT_SECRET` | New long random value on the server, redeploy | Everyone is signed out. Email confirmation and Voice ID recovery codes already sent stop working (people ask for a new one). Sign-in lockouts and the per-client and per-email limits start over, and older security events no longer show on anyone's Activity screen (all are keyed with it) |
| Database password | Change it in the database host, then on the server and in the team `.env` | Brief outage while switching |
| Speech-to-text API key | New key in the provider's dashboard, then on the server; delete the old one | None |
| `EMAIL_API_KEY` (email sending) | New key in the email provider's dashboard, then on the server; delete the old one | Emails fail until the new key is set |
| `EMBEDDING_SERVICE_HF_TOKEN` (model service access) | New token in the model host's settings, then on the server; delete the old one | Voice checks fail until the new token is set |
| `EMBEDDING_SERVICE_TOKEN` | New value on both the server and the model service | Voice checks fail until both match |
| `VOICEPRINT_KEY` | **Don't just replace it**: existing voiceprints can't be read with a new key. Re-encrypt them first (there's no tool for this) or everyone must re-enroll | Voice checks fail for enrolled users |

**Something else is wrong and you're not sure.** Pausing is safe and reversible:
pause the part that's misbehaving, then tell the team.

## One-off steps after a deploy

**After the release with #270 (keyed email hashes),** released 2026-12-07 in
#273. Sign-in lockout records and per-address email-code and reset-request
counters from before it were kept under a plain hash of the email address.
They stopped counting at the deploy, when the keys changed, and expired on
their own within about an hour. `scripts/clear_address_counters.py` deletes
any such rows sooner (`--yes` to delete; without it, it only counts them) and
keeps every lockout and counter made since (marked `keyed: true`).

## Who to tell

Post in the team channel straight away: what you saw, what you switched, and the
time. Afterwards, write it up on the issue tracker (what happened, what was done,
what to change).
