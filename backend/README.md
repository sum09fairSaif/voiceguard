# VoiceGuard backend

FastAPI service: accounts, password sign-in and reset, email confirmation,
challenge passages, the voice checks (`/api/verify`), voice enrollment,
replacing a Voice ID (`/api/recovery`), and the account itself (summary,
activity, deletion). See the
[main README](../README.md) for the endpoint list and how the parts fit
together.

## Run locally

Needs **Python 3.11** (CI and Render use it; newer versions may fail to
install the pinned packages).

From the `backend/` folder:

1. Create a virtual environment (an isolated Python for this project):
   - macOS / Linux: `python3.11 -m venv venv`
   - Windows: `py -3.11 -m venv venv`
2. Activate it:
   - macOS / Linux: `source venv/bin/activate`
   - Windows: `venv\Scripts\activate`
3. Install packages, including the test tools: `pip install -r requirements-dev.txt`
4. Make sure there's a `.env` file in the repository root (copied from
   `.env.example`) with at least `MONGO_URI` and `JWT_SECRET` filled in. The
   [main README](../README.md#1-clone-and-create-your-env) says where each
   value comes from. Without them, `/health` works and everything else
   answers 503.
5. Start the server: `uvicorn main:app --reload --port 8000`
6. Check it: open http://localhost:8000/health
   You should see: {"status":"ok","service":"voiceguard-api"}

Interactive API docs are at http://localhost:8000/docs once `DOCS_ENABLED=true`
is set in `.env` (they're off by default, and must stay off on the live server).

Request bodies are capped before anything reads them (`body_limit.py`): 16 KB
for JSON routes, and the 1 MB recording limit plus 64 KB of form overhead for
`/api/verify` and `/api/enroll/samples`. Anything bigger gets a 413. The whole body must arrive within 30 seconds (408 otherwise), so a stalled upload can't hold memory.

## Tests and lint

The tests use a fake in-memory database and stand-ins for OpenAI and the
model service, so they need no `.env`, network or API keys.

```
python -m pytest
ruff check .
```

## Code layout

- `main.py`: creates the app, CORS, and turns errors into clear responses
- `body_limit.py` and `security_headers.py`: refuse oversized requests and add
  security headers to every response
- `routers/`: the endpoints (`auth`, `password_reset`, `challenge`,
  `verify`, `enroll`, `recovery`, `account`)
- `config.py`: every setting, read from the environment with defaults
- `db.py`: MongoDB collections and their indexes
- One module per check or rule: `content_check.py`, `identity_check.py`,
  `liveness_check.py`, `decision.py`, `rate_limit.py`, `login_lockout.py`,
  `voice_attempts.py`, `enrollment.py`, `enrollment_window.py`,
  `transcription_budget.py`, `password_policy.py`
- Accounts and sessions: `security.py` (tokens and passwords), `sessions.py`
  (signing out, ending every session), `session_cookie.py`,
  `email_verification.py`, `password_reset.py`, `recovery.py` (codes to
  replace a Voice ID), `account_deletion.py`
- `schemas.py`: every request and response body (Pydantic models)
- `passages.py` (the random sentences) and `challenges.py` (single-use
  passages with their expiry); `audio_upload.py` checks an uploaded
  recording's type and size
- `voiceprints.py`: encrypted voiceprints, one per account
- `client_address.py`: which client sent a request (`CLIENT_IP_SOURCE`), for
  per-client limits, kept only as a keyed hash. Set `CLIENT_IP_SOURCE=peer`
  locally; the live default reads Cloudflare's `CF-Connecting-IP`
- `keyed_hash.py`: keyed hashes of email addresses for lockouts and limits,
  made with a key from `JWT_SECRET`
- `switches.py`: the pause switches
- `transcription.py` (OpenAI Whisper), `embedding.py` (model service) and
  `email_sender.py` (Resend): calls to outside services
- `audit.py`: the security event record (also sent to PostHog when its key is set)
- `analytics.py`: the API's own health events, sent to PostHog only (#278)
- `posthog_queue.py`: the background queue both use to send to PostHog, the
  keyed stand-in for user ids and the check on what each event may carry
- `scripts/`: `switch.py` (pause switches, see the
  [runbook](../docs/runbook.md)), `clear_address_counters.py` (one-off, after
  #270), `send_test_email.py`, and `save_voiceprint.py` (dev tool to give a
  test account a voiceprint)
