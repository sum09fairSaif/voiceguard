import logging
import math
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

import config
import switches
from audit import measure, route_of, track
from body_limit import BodyLimitMiddleware
from email_sender import EmailUnavailable
from identity_check import IdentityUnavailable
from rate_limit import RateLimited
from routers import account, auth, challenge, enroll, password_reset, recovery, verify
from security_headers import SecurityHeadersMiddleware
from session_cookie import OriginCheckMiddleware
from transcription import AudioNotUnderstood, TranscriptionUnavailable
from transcription_budget import BudgetUsedUp
from voice_attempts import VoiceLockedOut

# uvicorn only sets up its own loggers, so without this our info lines
# (one per transcription) would never reach the console or Render's logs.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

logger = logging.getLogger("voiceguard")


def docs_settings(enabled: bool) -> dict:
    """Where FastAPI serves its docs; None turns each one off (404)."""
    if enabled:
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


class VoiceGuardAPI(FastAPI):
    def build_middleware_stack(self):
        # Security headers go outside everything, Starlette's own error
        # handler included, so even an unexpected 500 carries them.
        return SecurityHeadersMiddleware(super().build_middleware_stack())


def deployed_version() -> str:
    """The commit this server runs: the first 7 characters of the one Render
    deployed (RENDER_GIT_COMMIT, which Render sets), or "local"."""
    return os.getenv("RENDER_GIT_COMMIT", "").strip()[:7] or "local"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # One event per start (#278), so the dashboard shows restarts and
    # deploys, and which commit each answer came from.
    measure("api_started", version=deployed_version())
    yield


app = VoiceGuardAPI(
    title="VoiceGuard API", version="0.1.0", lifespan=lifespan, **docs_settings(config.DOCS_ENABLED)
)


def _outage(request: Request, part: str) -> None:
    """Record a 503 the user saw, and which part was down (#278). The route
    as written in the code, never the path the client sent."""
    measure("service_unavailable", part=part, path=route_of(request.scope))


def _missing_setting(exc: Exception) -> bool:
    """A setting the server needs isn't set (OPENAI_API_KEY, the model
    service's address, the email key...), rather than a service that's down.
    Every such error says "... is not set." (transcription.py, voiceprints.py,
    email_sender.py and the routes)."""
    return str(exc).endswith("is not set.")


# Refuses oversized request bodies before anything reads them. Added before
# CORS so CORS wraps it: the frontend can read the 413 like any other error.
app.add_middleware(BodyLimitMiddleware)

# Requests that change something must come from our own pages
# (session_cookie.py): the cross-site request forgery check. Added before
# CORS, so CORS wraps it.
app.add_middleware(OriginCheckMiddleware)

# CORS lets the frontend (a different address) call this API from the
# browser. Only our own frontends are allowed (see config.ALLOWED_ORIGINS),
# and they may send the sign-in cookie (allow_credentials).
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_origin_regex=config.ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Browsers hide most response headers from another site's code. The
    # frontend reads Retry-After to say how long a lockout or rate limit lasts.
    expose_headers=["Retry-After"],
)

app.include_router(auth.router)
app.include_router(password_reset.router)
app.include_router(challenge.router)
app.include_router(enroll.router)
app.include_router(recovery.router)
app.include_router(verify.router)
app.include_router(account.router)


@app.exception_handler(RequestValidationError)
def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Say which field is wrong, but never echo back what was sent:
    # it could be a password.
    errors = [{key: e[key] for key in ("type", "loc", "msg")} for e in exc.errors()]
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content={"detail": errors})


@app.exception_handler(PyMongoError)
def database_error(request: Request, exc: PyMongoError) -> JSONResponse:
    _outage(request, "database")
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "The service is temporarily unavailable. Please try again shortly."},
    )


@app.exception_handler(TranscriptionUnavailable)
@app.exception_handler(IdentityUnavailable)
def voice_check_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # The log says which part failed and why; the user just hears it's down.
    part = "speech-to-text" if isinstance(exc, TranscriptionUnavailable) else "voice-model"
    logger.warning("voice_check_unavailable path=%s part=%s reason=%s", request.url.path, part, exc)
    _outage(request, "not_configured" if _missing_setting(exc) else part.replace("-", "_"))
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Voice checks are temporarily unavailable. Please try again shortly."},
    )


@app.exception_handler(EmailUnavailable)
def email_unavailable(request: Request, exc: EmailUnavailable) -> JSONResponse:
    # The log says what failed (never the key, address or message); the
    # user just hears the email couldn't go.
    logger.warning("email_unavailable path=%s reason=%s", request.url.path, exc)
    _outage(request, "not_configured" if _missing_setting(exc) else "email")
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "We couldn't send the email right now. Please try again shortly."},
    )


@app.exception_handler(AudioNotUnderstood)
def audio_not_understood(request: Request, exc: AudioNotUnderstood) -> JSONResponse:
    # The passage was already used up, so the user needs a fresh one.
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": "We couldn't process that recording. Please get a new passage and record again."},
    )


@app.exception_handler(config.NotConfigured)
def not_configured(request: Request, exc: config.NotConfigured) -> JSONResponse:
    # The log says which setting is missing; the user just hears it's down.
    logger.error("Server not configured: %s", exc)
    _outage(request, "not_configured")
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "The service is temporarily unavailable. Please try again shortly."},
    )


@app.exception_handler(VoiceLockedOut)
def voice_locked_out(request: Request, exc: VoiceLockedOut) -> JSONResponse:
    minutes = math.ceil(exc.retry_after / 60)
    wait = "1 minute" if minutes == 1 else f"{minutes} minutes"
    return JSONResponse(
        status_code=status.HTTP_423_LOCKED,
        content={"detail": f"Too many failed voice checks, so they're paused for now. Please try again in {wait}."},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(switches.Paused)
def paused(request: Request, exc: switches.Paused) -> JSONResponse:
    # "paused" names the switch, so the frontend can say it in its own words.
    # On the dashboard too: a 503 on purpose, told apart from an outage.
    _outage(request, f"paused_{exc.name}")
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": switches.PAUSED_MESSAGES[exc.name], "paused": exc.name},
    )


@app.exception_handler(BudgetUsedUp)
def budget_used_up(request: Request, exc: BudgetUsedUp) -> JSONResponse:
    # Logged so someone can raise the budget if real users hit it.
    logger.warning("transcription_budget_used_up path=%s", request.url.path)
    _outage(request, "transcription_budget")
    # Enrollment shares the budget (#151), so name what the person was doing.
    what = "Voice ID setup is" if request.url.path.startswith("/api/enroll") else "Voice checks are"
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": f"{what} busy right now. Please try again later."},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(RateLimited)
def rate_limited(request: Request, exc: RateLimited) -> JSONResponse:
    # A security event, so the dashboard shows someone hammering the API
    # (#251): which limit, and the account's stand-in when the limit counts
    # by account. Never the address. track() never raises.
    # Once per limit and window, on the first refused request: recording
    # every one would let a flood grow the database and fill the PostHog
    # queue, pushing out the events that matter.
    if exc.first_hit:
        track("rate_limited", exc.account, reason=exc.action)
    minutes = math.ceil(exc.retry_after / 60)
    wait = "1 minute" if minutes == 1 else f"{minutes} minutes"
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": f"Too many attempts. Please try again in {wait}."},
        headers={"Retry-After": str(exc.retry_after)},
    )


# HEAD too: uptime monitors often check with HEAD.
@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok", "service": "voiceguard-api"}
