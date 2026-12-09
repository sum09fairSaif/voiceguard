# Security controls

How VoiceGuard maps to [NIST SP 800-53 Rev. 5](https://csrc.nist.gov/pubs/sp/800/53/r5/upd1/final)
security controls and to [NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html)
for authentication. The Moderate baseline was used as a **reference** while
hardening the app; VoiceGuard is a student project and is **not certified** against
either standard, and the list below isn't a complete baseline.

**Status** in each table:

| Status | Means |
|---|---|
| Live | Released to `main`, which app.get-voiceguard.tech and api.get-voiceguard.tech deploy from |
| Partly | Covers part of the control; the row says what's missing |

## Authentication model (NIST SP 800-63B-4)

A sign-in needs two things: **something you know** (a password) and **something
you are** (your voice, read live). SP 800-63B-4 only accepts a biometric as part
of multi-factor authentication when it's bound to a physical authenticator
(something you have), so under 63B-4 a password plus a voice check is not a
two-factor sign-in: the voice check is VoiceGuard's own extra check on top of the
password. The steps below map the parts 63B-4 does cover (the password, email
codes, sessions and reset links).

1. **Password.** At least 15 characters, up to 72 bytes; no rules about which kinds
   of character it must contain. The whole password is checked against a bundled
   list of common and breached passwords, the person's own email name and the app's
   name, and simple repeats and sequences, and the person is told which rule it
   broke. Stored only as a bcrypt hash. *(Live.)*
2. **A confirmed email address.** Signing up emails a 6-digit code; until it's
   entered, the account can't set up a Voice ID, and unconfirmed accounts are
   deleted after 24 hours. With confirmation on, signing up answers the same way
   whether or not the address already has an account. *(Live.)*
3. **A limited session.** A correct password gives a short-lived token (60 minutes)
   that can only start the voice check: ask for a passage, submit it, or set up a
   Voice ID. *(Live.)*
4. **The voice check.** The person reads a random, single-use passage aloud within
   two minutes. Three checks run on the recording: the words match the passage, the
   voice matches the account's voiceprint, and the recording sounds like a live
   person rather than a played-back recording. All three must pass; liveness
   can veto. The answer is only approved, rejected, or incomplete (no Voice ID
   yet), never which check failed, while `VERIFY_CHECK_DETAILS` is off (the default).
   *(Live. Tested on the deployed app on 2026-12-08 with one team member's
   account: every live read passed (6 of 6); of three replays of a recording with logged scores, two were rejected by the liveness check (scores 0.39 and 1.17) and one, a clean recording made to stress-test it, passed it at 1.27 and was rejected by the voice match. Two more replays were rejected by the words check.
   Each liveness model has its own pass mark, chosen from the
   team's own recordings except the fallback's (#232, for #231 and #142). The model trained to tell replays from live
   reads (`aasist-xlsr-tune`) runs in the model service (it reported that model
   on 2026-12-08): on the team's held-out
   recordings it rejected 1 of 20 live reads and let through 1 of 6 replays. It
   hasn't been tested against AI voice clones (see Not tested). If the model
   service is started without `LIVENESS_WEIGHTS`, it falls back to the first model
   (`aasist-first-try`), which can't tell replays from live reads; its pass mark of
   0.5 is a placeholder, not chosen from recordings.)*
5. **A voice-verified session.** Only an approved check gives the token that opens
   the account (15 minutes). It records both factors (`amr: ["pwd", "voice"]`).
   *(Live.)*
6. **Setting up a Voice ID** for the first time is only possible within 30 minutes
   of signing up, or of confirming the email address in the session that confirmed
   it, so nobody who later learns the password can attach their own voice. A
   finished Voice ID can't be replaced with a password alone. *(Live.)* There are two ways
   to replace it later, both needing a 6-digit code emailed to the account's
   address: from Settings, in a voice-verified session, or,
   after repeated rejected voice checks pause the checks, in the signed-in
   password session. The code only allows re-recording; it doesn't open the
   account by itself, which still needs a voice check with the new Voice ID. The
   old voiceprint stays in place until the new one is complete (and works again
   once any pause ends). Every session ends just before the new one is saved and
   again right after it (if the save fails, the old voiceprint stays and the
   sessions have still ended), and the owner is sent an email notice, best effort: a replacement still
   completes if the email can't be sent. A successful replacement also ends the
   pause. *(Live: #234 and #249, for #20 and #236; from Settings, #267 for #252.)*

   **Accepted risk: access to the email inbox can replace the voice factor.**
   Someone with access to the account's email inbox doesn't need the password: a
   reset link (step 9) sets a new one with no voice check. With it they can take
   the paused path: fail voice checks on purpose until they pause, ask for a code,
   record their own voice, and then pass the voice check as the account. The replacement notice goes
   to that same inbox, so the owner may never see it. The Activity screen lists
   replacements, but it opens only after a passed voice check, and once the
   voiceprint is replaced the owner's voice no longer passes, so it isn't a safety
   net here. In practice, the voice check is then only as strong as the account's
   email inbox. The team has accepted this risk because the paused path
   is the only way back in for an owner whose own voice keeps failing (a cold, a
   new microphone, a noisy room), and the app has no other way to prove who
   someone is (no support desk or ID check). What limits it: the code is
   single-use, expires in 15 minutes and works only in the session that asked for
   it, and once confirmed it opens recording for 30 minutes
   (`ENROLL_WINDOW_MINUTES`). The replacement ends every session, but that only
   signs the owner out; it doesn't stop the attacker, who can sign in again with
   the password they set.
7. **Where the session is kept.** The server sets the session as an HttpOnly,
   Secure, SameSite=Strict cookie, which page scripts can't read, and the app
   uses only the cookie (#192). *(Live. `TOKEN_IN_RESPONSE_BODY` is off on the
   live API, so responses carry no token (checked 2026-12-08: `access_token` is
   `null` at sign-in); it's on by default elsewhere. The API also accepts the
   token in an `Authorization: Bearer` header, read before the cookie whatever
   that setting says (`request_token` in `security.py`), so a copied token works
   until it expires.)*
8. **Signing out** ends the whole sign-in on the server: both of its tokens stop
   working everywhere. *(Live.)*
9. **Forgotten password.** A single-use reset link is emailed to the account's
   address; it works for 30 minutes, only the newest one works, and only a hash of
   it is stored. Setting a new password ends every session the account had and
   clears the sign-in lockout. Asking for a link answers the same way whether or
   not the address has an account. *(Live.)*

Voice scores never leave the server (only the decision), so they can't be used to
tune a cloned voice. This holds while `VERIFY_CHECK_DETAILS` is off, which is the
default; turned on for testing, the answer includes each check's result and score.
Recordings are never stored; voiceprints are stored encrypted.

## Access Control (AC)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| AC-3 Access enforcement | Every protected route checks a signed token; the account itself needs a voice-verified one (403 for a password alone) | `security.py` (`get_current_user_id`, `get_verified_user_id`) | `test_tokens.py`, `test_account.py` | Live |
| AC-7 Unsuccessful logon attempts | Repeated wrong passwords lock that client out of the account; a higher per-account ceiling stops guessing spread over many addresses. Repeated rejected voice checks pause voice checks for the account; a completed Voice ID replacement ends that pause early. The lockouts, and the per-address counters for email codes and reset requests, keep each email address only as a keyed hash (HMAC-SHA-256 with a key derived from `JWT_SECRET`, one label per purpose), so a copy of the database can't be matched against a list of addresses (#270); rows from before that change stopped counting at the deploy and expired within about an hour | `routers/auth.py`, `routers/password_reset.py`, `login_lockout.py`, `voice_attempts.py`, `routers/enroll.py`, `keyed_hash.py`, `scripts/clear_address_counters.py` | `test_login.py`, `test_login_lockout.py`, `test_verify.py`, `test_recovery.py`, `test_enroll.py`, `test_keyed_hash.py`, `test_clear_address_counters.py` | Live |
| AC-9 Previous logon notification | After a full sign-in, the account screen shows when the account last signed in, so a sign-in the user doesn't recognise can be spotted | `routers/account.py` (`GET /api/me`), `pages/AccountPage.tsx` | `test_account.py`, `AccountPage.test.tsx` | Live |
| AC-9(1) Unsuccessful logons | An Activity screen lists the account's own security events from the last 30 days (what happened and when, never why), including wrong passwords typed for it by anyone, lockouts, recovery codes sent and Voice ID replacements | `audit.py`, `GET /api/activity`, `pages/ActivityPage.tsx` | `test_activity.py`, `ActivityPage.test.tsx` | Partly: the control asks for a notice at sign-in; the Activity screen lists the attempts but only when the user opens it, and only after a passed voice check, so an owner whose Voice ID was replaced by someone else can't reach it (see Authentication model, step 6) |
| AC-12 Session termination | Tokens expire (60 min limited, 15 min voice-verified); sign-out ends the session on the server; a password reset ends every session the account had, and so does replacing the Voice ID, once before the new one is saved and again after it, and so does deleting the account. A voice check that overlaps a reset or a replacement counts for nothing: it gives no token, and a rejection doesn't pause voice checks | `security.py`, `sessions.py`, `POST /api/auth/logout`, `routers/password_reset.py`, `routers/enroll.py`, `routers/verify.py`, `routers/account.py` | `test_sessions.py`, `test_password_reset.py`, `test_enroll.py`, `test_verify.py`, `test_delete_account.py` | Live |

## Audit and Accountability (AU)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| AU-2 / AU-3 Event logging and content | Sign-ups, email confirmations, sign-ins (success, failure, lockout), sign-outs, password reset requests and resets, enrollment and voice-check decisions, Voice ID recovery and replacement (code sent, code confirmed, voiceprint replaced), account deletions, rate-limit hits (once per limit window, naming the limit) and pause-switch changes (`switch_paused`, `switch_resumed`) are recorded with a time, the event, a user id hashed with a server key, and, where there is one, a reason word (why a sign-in failed or locked, why an enrollment sample was refused, which check decided a voice check). No emails, addresses, passwords, tokens, audio or scores. The same events go to the analytics service for dashboards | `audit.py`; raised in `main.py`, `switches.py` and `routers/auth.py`, `verify.py`, `enroll.py`, `recovery.py`, `password_reset.py`, `account.py` | `test_audit.py`, `test_more_security_events.py`, `test_delete_account.py`, `test_enroll.py`, `test_password_reset.py` | Live |
| AU-9 Protection of audit information | Records can only hold a fixed set of fields; user ids are hashed with a server key, so they can't be traced back without it | `audit.py` | `test_audit.py` | Live |
| AU-11 Audit record retention | The database copy is kept 30 days, then deleted automatically. The copy sent to the analytics service (PostHog, when its key is set) follows PostHog's own retention | `audit.py`, `db.py` (TTL index) | `test_audit.py` | Live |

**Operational events (#278).** Besides the security events, the API sends the
analytics service events about how it is running: each speech-to-text and
model-service call (what it was for, ok / unreadable / unavailable, and how
long it took), each 503 and which part was down (speech-to-text, the voice
model, email, the speech-to-text budget, a missing setting, the database, or a
part paused on purpose),
each email sent or not sent (what it was for and why not), health warnings
(a pause switch unreadable, client addresses missing, a security event not
saved; each at most once every 10 minutes), a passage refused (expired, used,
replaced or not found), a signed-in request refused (expired, invalid, ended,
account gone, a voice check against a replaced Voice ID, or from another
site; refusals and outages at most 60 a minute of each kind, so a flood can't crowd out the security events) and each start of the API with the deployed commit. A voice check's
event also carries, to the analytics service only, whether each of the three
checks passed, how long it took, tries left, whether it paused voice checks,
and the recording's format, size, seconds of speech and share of clipped
audio, so a replay that fails both the words and liveness shows as both.
These go to the analytics service only, never to the database copy or the
Activity screen. Each event takes only listed fields, each a yes/no, a number
or a short code word (checked as it's sent, so an email address, a sentence
or a token can't pass), never a score or a transcript, and only the route as
written in the code, never the path the client sent; the user is the
same keyed stand-in id. Recording never waits on the network or fails a
request (`audit.measure`, `test_operational_events.py`).

## Configuration Management (CM)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| CM-3 Configuration change control | Every change goes through a pull request with CI; `dev` and `main` are protected branches; `dev` needs an approving review and an up-to-date branch | GitHub branch protection, `.github/workflows/ci.yml` | CI on every PR | Live |
| CM-6 Configuration settings | Settings come from the environment with safe defaults; invalid values stop the server at startup rather than running misconfigured | `config.py` | Settings tests across the suite | Live |
| CM-7 Least functionality | Interactive API docs are off unless explicitly turned on; each workflow's token gets only what it needs: read-only for CI, plus writing issues for the uptime check (`uptime.yml`) and writing scan results for CodeQL (`codeql.yml`); the browser may only use the microphone on our own pages | `main.py`, `.github/workflows/*.yml`, `frontend/vercel.json` | `test_hardening.py`, `securityHeaders.test.ts` | Live |

## Contingency Planning (CP)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| CP-2 Contingency plan | A runbook covers where to look, pausing parts of the app, rotating each secret and who to tell | `docs/runbook.md` | n/a | Live |

## Identification and Authentication (IA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| IA-2(2) Multi-factor authentication (non-privileged accounts) | Password plus a voice check with liveness; only both together open the account. Under SP 800-63B-4 a voice match alone doesn't count as a factor (see Authentication model) | `routers/verify.py`, `decision.py`, `security.py` | `test_verify.py`, `test_decision.py`, `test_tokens.py` | Live, including the replay-trained liveness model (tested on the deployed app on 2026-12-08 with one team member's account: every live read passed; of three replays with logged scores, liveness rejected two and the voice match the third; two more failed the words check) |
| IA-5 Authenticator management | A first voiceprint can be set up only right after signing up or confirming the email, so someone who later learns the password can't attach their own voice. Replacing one can't be done with a password alone: it needs a single-use code emailed to the account's own address, plus either a voice-verified session (password and voice, from Settings, as SP 800-63B-4 asks before binding a new authenticator) or, after repeated failed voice checks pause them, the password session. The code works only in the session that asked for it and for the same reason (Settings or paused). The old voiceprint keeps working until the new one is complete; every session ends just before it's saved and again after, and the owner is sent a best-effort email notice. Accepted risk: access to the account's email inbox is enough to replace the voiceprint, since a reset link sets a new password and the paused path then works (see Authentication model, step 6). Reset links are single-use, expire in 30 minutes and are stored only as a hash; email codes expire in 15 minutes with a limited number of tries | `enrollment_window.py`, `routers/enroll.py`, `recovery.py`, `routers/recovery.py`, `password_reset.py`, `email_verification.py` | `test_enrollment_window.py`, `test_enroll.py`, `test_recovery.py`, `test_password_reset.py`, `test_email_verification.py` | Live |
| IA-5(1) Password-based authentication | 15+ characters, no composition rules, whole-password check against common/breached/context words and patterns, reason shown, bcrypt storage | `password_policy.py`, `schemas.py`, `security.py` | `test_password_policy.py`, `test_signup.py` | Live |
| IA-11 Re-authentication | A voice-verified session lasts 15 minutes, then the voice check is needed again | `security.py` | `test_tokens.py` | Live |

## Incident Response (IR)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| IR-4 Incident handling | Sign-ups, voice checks and enrollment can each be paused within 30 seconds, without a redeploy (pausing sign-ups also pauses email confirmation; pausing enrollment also pauses Voice ID recovery codes, so replacements stop too); each change records who and why | `switches.py`, `scripts/switch.py` | `test_switches.py`, `test_switch_script.py` | Live |
| IR-8 Incident response plan | The runbook, plus a team rota kept outside the repo | `docs/runbook.md` | n/a | Live |

## Risk Assessment (RA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| RA-5 Vulnerability monitoring and scanning | Dependabot proposes dependency updates; CI checks every dependency list for known vulnerabilities. For Python (pip-audit) it fails on any that hasn't been accepted with a written reason in `.github/pip-audit-accepted.txt`; for the frontend (`npm audit --audit-level=high`) it fails on high and critical ones, lets low and moderate ones pass, and has no accepted list; CodeQL scans the Python and TypeScript | `.github/dependabot.yml`, `.github/workflows/ci.yml`, `codeql.yml`, `.github/pip-audit-accepted.txt` | CI | Live |

## System and Services Acquisition (SA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SA-11 Developer testing | Every change ships with tests for the normal path and abuse cases; CI runs backend, model-service, ML and frontend tests, lint and build on every PR | `.github/workflows/ci.yml`, `*/tests/` | CI | Live |

## System and Communications Protection (SC)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SC-5 Denial-of-service protection | Request bodies are capped in size and must arrive within 30 seconds; per-client limits on signing up, sending and entering email codes, signing in, new passages, voice checks and enrollment samples; per-account (or per-address) limits on sending email codes, new passages, voice checks (plus a daily cap), enrollment samples and reset requests; an overall cap on sign-ups and on reset requests; a daily cap on paid speech-to-text calls, from voice checks and enrollment alike. Clients are counted, and locked out of sign-in, by their address hashed with a server key (HMAC-SHA-256, a key derived from `JWT_SECRET` under its own label), so neither the counters nor the lockouts keep an address, and one can't be read back from a copy of the database by hashing every IPv4 address (#254). Not limited: checking and using a reset link, the account and activity screens, signing out, enrollment status and clearing samples | `body_limit.py`, `rate_limit.py`, `client_address.py`, `transcription_budget.py`, `routers/*.py` | `test_body_limit.py`, `test_client_address.py`, `test_client_limits.py`, `test_transcription_budget.py` | Live |
| SC-8 Transmission confidentiality | HTTPS only: the hosting platforms terminate TLS, the frontend's host (Vercel) sends HSTS by default (two years), and the page upgrades any plain request. The API's host doesn't send HSTS | Hosting; `frontend/vercel.json` (the upgrade) | `securityHeaders.test.ts` (the upgrade); HSTS checked by hand on the live site | Live |
| SC-13 Cryptographic protection | bcrypt for passwords, HMAC-SHA256 signed tokens, Fernet (AES-128-CBC + HMAC) for stored voiceprints, SHA-256 hashes for reset links | `security.py`, `voiceprints.py`, `password_reset.py` | `test_signup.py`, `test_tokens.py`, `test_voiceprints.py`, `test_password_reset.py` | Live |
| SC-18 Mobile code | A Content Security Policy lets the page run only its own scripts, and connect only to our API and the analytics ingest address; it can't be framed by another site | `frontend/vercel.json` | `securityHeaders.test.ts` | Live |
| SC-23 Session authenticity | Tokens are signed and carry an id, a session id, an issuer and an audience; any edit breaks the signature; signed-out sessions, and those of deleted accounts, are refused. The session cookie is HttpOnly, Secure and SameSite=Strict | `security.py`, `sessions.py`, `session_cookie.py` | `test_tokens.py`, `test_sessions.py`, `test_cookie_session.py` | Live: the app uses only the cookie (#192), and the live API returns no token in response bodies (`TOKEN_IN_RESPONSE_BODY` off, checked 2026-12-08). The API also accepts the token in an `Authorization: Bearer` header whatever that setting says |
| SC-28 Protection of information at rest | Voiceprints are encrypted; recordings are never stored; passwords are hashed | `voiceprints.py`, `audio_upload.py` | `test_voiceprints.py`, `test_enroll.py` | Live |

## System and Information Integrity (SI)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SI-4 System monitoring | Security events and operational events (service outcomes and timings, outages, emails, health warnings, refused sessions and passages, restarts; see Audit and Accountability) feed an analytics dashboard; front-end errors and the sign-up → voice-check funnel are reported under a keyed stand-in id, never the account id, with session recording off and nothing sent when the browser asks not to be tracked | `audit.py`, `frontend/src/posthog.ts` | `test_audit.py`, `test_operational_events.py`, `posthog.test.ts` | Live; operational events in the next release (#278) |
| SI-4(5) System-generated alerts | An outside monitor checks `/health` every 5 minutes and emails an alert when the API stops answering and when it's back; a scheduled GitHub check opens an "API is down" issue as a backup | UptimeRobot, `.github/workflows/uptime.yml` | `test_uptime_check.py` | Live |
| SI-10 Information input validation | Every request body is validated against a schema; uploads are checked for type and size; passages are single-use | `schemas.py`, `audio_upload.py`, `challenges.py` | `test_signup.py`, `test_enroll.py`, `test_challenge.py` | Live |
| SI-11 Error handling | Errors return plain messages without internals; the server's text is never shown as-is in the app | `main.py`, `frontend/src/api/errors.ts` | `test_*` (error cases), `errors.test.ts` | Live |
| SI-12 Information management and retention | An owner can delete their account from Settings, in a voice-verified session with the password typed again (wrong ones count towards the sign-in lockout). The voiceprint goes first, then every per-account record, then the account; every session ends and the owner is emailed. Security events (coded id only) stay until they expire after 30 days; unconfirmed accounts are deleted after 24 hours | `account_deletion.py`, `routers/account.py` (`DELETE /api/account`), `pages/DeleteAccountPage.tsx` | `test_delete_account.py`, `DeleteAccountPage.test.tsx` | Live |

## Not tested

AI voice clones of our own voices. The deployed replay check was done with one
team member's account (see Authentication model, step 4).
