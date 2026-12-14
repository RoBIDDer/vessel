"""X Web locations, data operations and blocking signals."""

HOME_URL = "https://x.com/home"
MENTIONS_URL = "https://x.com/notifications/mentions"
SEARCH_URL = "https://x.com/search"
MEDIA_PREFIX = "https://pbs.twimg.com/"

HOME_PATTERNS = ("HomeTimeline", "HomeLatestTimeline")
SEARCH_PATTERNS = ("SearchTimeline",)
WEB_MENTIONS = "/i/api/2/notifications/mentions.json"
MENTIONS_PATTERNS = ("NotificationsTimeline", WEB_MENTIONS, "Notifications")
VIEWER = "Viewer"
VERIFY_CREDENTIALS = "/i/api/1.1/account/verify_credentials.json"
SETTINGS = "/i/api/1.1/account/settings.json"
GRAPHQL = "/i/api/graphql/"

DATA_PATTERNS = {
    "timeline": HOME_PATTERNS,
    "search": SEARCH_PATTERNS,
    "mentions": MENTIONS_PATTERNS,
}
# URL substring matches need the slash to exclude names like bundle.HomeTimeline.js.
_HOME_WAIT = tuple(f"/{name}" for name in HOME_PATTERNS)
WAIT_PATTERNS = {
    "timeline": _HOME_WAIT,
    "search": tuple(f"/{name}" for name in SEARCH_PATTERNS),
    # Avoid matching unrelated operations such as NotificationsSettings.
    "mentions": ("/NotificationsTimeline", WEB_MENTIONS, "/Notifications?"),
    "check": (f"/{VIEWER}", *_HOME_WAIT, VERIFY_CREDENTIALS),
}
CAPTURE_PATTERNS = {
    "timeline": (GRAPHQL, SETTINGS),
    "search": (GRAPHQL,),
    "mentions": (WEB_MENTIONS, GRAPHQL),
    "check": (GRAPHQL, SETTINGS, VERIFY_CREDENTIALS),
}

LOGIN_PATHS = ("/i/flow/login", "/login")
CHALLENGE_PATHS = ("/account/access", "/account/login_challenge", "/i/flow/consent_flow")
CHALLENGE_MARKERS = ("arkoselabs", "funcaptcha", "cf-challenge", "turnstile", "verify your identity",
                     "account suspended", "your account is locked", "unusual login activity")
SENSITIVE_COOKIES = ("auth_token", "ct0", "twid", "kdt", "att")
