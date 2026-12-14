"""X Web locations, data operations and blocking signals."""

HOME_URL = "https://x.com/home"
MENTIONS_URL = "https://x.com/notifications/mentions"
SEARCH_URL = "https://x.com/search"
COMPOSE_URL = "https://x.com/compose/post"
STATUS_URL = "https://x.com/i/status/{post_id}"
USER_URL = "https://x.com/i/user/{user_id}"
MEDIA_PREFIX = "https://pbs.twimg.com/"

CHAT_URL = HOME_URL.removesuffix("/home") + "/i/chat"
CHAT_CONVERSATION_URL = CHAT_URL + "/{conversation}"
CHAT_PIN_PATHS = ("/i/chat/pin", "/messages/pin")
CHAT_LOCK_MARKERS = ("enter your passcode", "enter passcode", "unlock your messages", "create a passcode",
                     "passcode required")
CHAT_SHADOW_HOST = '[data-testid="xchatEmbedRoute"]'
CHAT_SHADOW_OVERLAYS = '[data-testid="xchatEmbedOverlays"]'
CHAT_INBOX_PANEL = '[data-testid="dm-inbox-panel"]'
CHAT_DROPDOWN_TRIGGER = '[data-testid="dm-inbox-dropdown-trigger"]'
CHAT_DROPDOWN_UNREAD = '[data-testid="dm-inbox-dropdown-unread"]'
CHAT_DROPDOWN_REQUESTS = '[data-testid="dm-inbox-dropdown-requests"]'
CHAT_DROPDOWN_ALL = '[data-testid="dm-inbox-dropdown-all"]'
CHAT_CONVERSATION_PANEL = '[data-testid="dm-conversation-panel"]'
CHAT_MESSAGE_LIST = '[data-testid="dm-message-list"]'
CHAT_MESSAGE_SCROLLER = '[data-testid="dm-message-scroller"]'
CHAT_TEXTAREA = 'textarea[data-testid="dm-composer-textarea"]'
CHAT_FILE_INPUT = 'input[data-testid="dm-composer-file-input"]'
CHAT_SEND_BUTTON = '[data-testid="dm-composer-send-button"], [data-testid="dm-composer-form"] button[type="submit"]'
CHAT_ACCEPT_BUTTON = ('[data-testid="dm-request-accept-button"], [data-testid*="accept-request"], '
                      'button[data-testid*="accept"]')
CHAT_ATTACHMENT_PREVIEW = ('[data-testid="dm-composer-attachment-preview"], '
                           '[data-testid="dm-composer-container"] img[src^="blob:"]')

TEXTAREA = '[data-testid="tweetTextarea_0"]'
FILE_INPUT = 'input[data-testid="fileInput"]'
ATTACHMENT_PREVIEW = '[data-testid="attachments"]'
POST_BUTTON = '[data-testid="tweetButton"]'
REPLY_BUTTON = '[data-testid="tweetButtonInline"], [data-testid="tweetButton"]'
RETWEET_BUTTON = 'article[data-testid="tweet"] [data-testid="retweet"]'
UNRETWEET_BUTTON = 'article[data-testid="tweet"] [data-testid="unretweet"]'
RETWEET_CONFIRM = '[data-testid="retweetConfirm"]'
LIKE_BUTTON = 'article[data-testid="tweet"] [data-testid="like"]'
UNLIKE_BUTTON = 'article[data-testid="tweet"] [data-testid="unlike"]'
FOLLOW_BUTTON = '[data-testid$="-follow"]'
UNFOLLOW_BUTTON = '[data-testid$="-unfollow"]'

CREATE_TWEET = "CreateTweet"
CREATE_RETWEET = "CreateRetweet"
FAVORITE_TWEET = "FavoriteTweet"
CREATE_FRIENDSHIP_WEB = "/i/api/1.1/friendships/create.json"
CREATE_FRIENDSHIP_GQL = "CreateFriendship"
USER_TWEETS = ("UserTweets", "UserTweetsAndReplies", "UserOriginalsTimeline", "UserRepliesTimeline")
TWEET_DETAIL = "TweetDetail"
USER_BY_REST_ID = "UserByRestId"
USER_BY_SCREEN_NAME = "UserByScreenName"
USER_PROFILE = (USER_BY_REST_ID, USER_BY_SCREEN_NAME)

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
    "user_tweets": USER_TWEETS,
}
# URL substring matches need the slash to exclude names like bundle.HomeTimeline.js.
_HOME_WAIT = tuple(f"/{name}" for name in HOME_PATTERNS)
WAIT_PATTERNS = {
    "timeline": _HOME_WAIT,
    "search": tuple(f"/{name}" for name in SEARCH_PATTERNS),
    # Avoid matching unrelated operations such as NotificationsSettings.
    "mentions": ("/NotificationsTimeline", WEB_MENTIONS, "/Notifications?"),
    "check": (f"/{VIEWER}", *_HOME_WAIT, VERIFY_CREDENTIALS),
    "create_tweet": (f"/{CREATE_TWEET}",),
    "create_retweet": (f"/{CREATE_RETWEET}",),
    "favorite_tweet": (f"/{FAVORITE_TWEET}",),
    "create_friendship": (CREATE_FRIENDSHIP_WEB, f"/{CREATE_FRIENDSHIP_GQL}"),
    "user_tweets": tuple(f"/{name}" for name in USER_TWEETS),
    "tweet_detail": (f"/{TWEET_DETAIL}",),
    "user_by_rest_id": tuple(f"/{name}" for name in USER_PROFILE),
}
CAPTURE_PATTERNS = {
    "timeline": (GRAPHQL, SETTINGS),
    "search": (GRAPHQL,),
    "mentions": (WEB_MENTIONS, GRAPHQL),
    "check": (GRAPHQL, SETTINGS, VERIFY_CREDENTIALS),
    "create_tweet": (GRAPHQL, VERIFY_CREDENTIALS),
    "create_retweet": (GRAPHQL, VERIFY_CREDENTIALS),
    "favorite_tweet": (GRAPHQL, VERIFY_CREDENTIALS),
    "create_friendship": (GRAPHQL, VERIFY_CREDENTIALS, CREATE_FRIENDSHIP_WEB),
    "user_tweets": (GRAPHQL,),
    "tweet_detail": (GRAPHQL,),
    "user_by_rest_id": (GRAPHQL,),
}
for _operation in ("chat_inbox", "chat_conversation", "chat_send", "chat_media"):
    WAIT_PATTERNS[_operation] = ()
    CAPTURE_PATTERNS[_operation] = (GRAPHQL, VERIFY_CREDENTIALS)

LOGIN_PATHS = ("/i/flow/login", "/login")
CHALLENGE_PATHS = ("/account/access", "/account/login_challenge", "/i/flow/consent_flow")
CHALLENGE_MARKERS = ("arkoselabs", "funcaptcha", "cf-challenge", "turnstile", "verify your identity",
                     "account suspended", "your account is locked", "unusual login activity")
SENSITIVE_COOKIES = ("auth_token", "ct0", "twid", "kdt", "att")


def post_button(selector: str, post_id: str) -> str:
    # A thread can include ancestors and replies before the intended tweet.
    article, button = selector.split(" ", 1)
    return f'{article}:has(a[href$="/status/{post_id}"]) {button}'


def follow_button(user_id: str) -> str:
    # Exclude follow suggestions in the sidebar.
    return f'{FOLLOW_BUTTON}[data-testid="{user_id}-follow"]'
