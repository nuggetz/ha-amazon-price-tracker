DOMAIN = "amazon_price_tracker"

# hass.data[DOMAIN] layout
COORDINATORS = "coordinators"
SESSIONS = "sessions"

# Fired when a product's price crosses its alert threshold downwards.
#
# Issue #9: covering every product used to mean triggering an automation on
# `state_changed` and filtering by integration in the condition — which queues a
# run for every state change in the whole instance and drops the real one once
# the queue fills. The integration knows the threshold and knows the crossing,
# so it emits the event itself and the automation triggers on one event type.
EVENT_PRICE_DROP = f"{DOMAIN}_price_drop"

# URL template — marketplace and asin are injected at runtime
BASE_URL = "https://www.{marketplace}/dp/{asin}"
REQUEST_TIMEOUT = 30

BASE_INTERVAL_SECONDS = 4 * 3600
JITTER_SECONDS = 30 * 60

# One shared session per marketplace serialises its requests and spaces them
# out, so N tracked products stop arriving as a synchronised burst from one IP.
MIN_REQUEST_SPACING = 8.0
MAX_REQUEST_SPACING = 15.0

# Pause between the homepage warm-up and the product request that follows it,
# roughly the time a person spends before clicking through.
MIN_WARMUP_PAUSE = 1.5
MAX_WARMUP_PAUSE = 4.0

# After a block, the whole marketplace goes quiet for this long instead of every
# tracked product collecting its own wall in turn.
BLOCK_COOLDOWN_SECONDS = 30 * 60
BLOCK_COOLDOWN_JITTER = 10 * 60

ASIN_PATTERN = r"^[A-Z0-9]{10}$"

# Base HTTP headers — Accept-Language is overridden per marketplace.
# Accept-Encoding is deliberately absent: httpx sets it from the codecs it can
# actually decode, and advertising "br" without brotli installed yields a body
# that decodes to binary garbage.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    # A request that claims to be Chrome should carry the client hints and the
    # fetch metadata a Chrome top-level navigation actually sends; the mismatch
    # is trivial for Amazon to spot.
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# Supported Amazon marketplaces
# european_format: True  → 1.299,99  (dot=thousands, comma=decimal)
# european_format: False → 1,299.99  (comma=thousands, dot=decimal)
DOMAIN_CONFIG: dict[str, dict] = {
    "amazon.it": {"currency": "EUR", "language": "it-IT,it;q=0.9,en;q=0.8", "european_format": True},
    "amazon.de": {"currency": "EUR", "language": "de-DE,de;q=0.9,en;q=0.8", "european_format": True},
    "amazon.fr": {"currency": "EUR", "language": "fr-FR,fr;q=0.9,en;q=0.8", "european_format": True},
    "amazon.es": {"currency": "EUR", "language": "es-ES,es;q=0.9,en;q=0.8", "european_format": True},
    "amazon.nl": {"currency": "EUR", "language": "nl-NL,nl;q=0.9,en;q=0.8", "european_format": True},
    "amazon.com.be": {"currency": "EUR", "language": "fr-BE,fr;q=0.9,nl;q=0.8,en;q=0.7", "european_format": True},
    "amazon.pl": {"currency": "PLN", "language": "pl-PL,pl;q=0.9,en;q=0.8", "european_format": True},
    "amazon.se": {"currency": "SEK", "language": "sv-SE,sv;q=0.9,en;q=0.8", "european_format": True},
    "amazon.co.uk": {"currency": "GBP", "language": "en-GB,en;q=0.9", "european_format": False},
    "amazon.ie": {"currency": "EUR", "language": "en-IE,en;q=0.9", "european_format": False},
    "amazon.com": {"currency": "USD", "language": "en-US,en;q=0.9", "european_format": False},
    "amazon.ca": {"currency": "CAD", "language": "en-CA,en;q=0.9,fr;q=0.8", "european_format": False},
    "amazon.co.jp": {"currency": "JPY", "language": "ja-JP,ja;q=0.9,en;q=0.8", "european_format": False},
    "amazon.com.au": {"currency": "AUD", "language": "en-AU,en;q=0.9", "european_format": False},
    "amazon.com.br": {"currency": "BRL", "language": "pt-BR,pt;q=0.9,en;q=0.8", "european_format": True},
    "amazon.com.mx": {"currency": "MXN", "language": "es-MX,es;q=0.9,en;q=0.8", "european_format": False},
    "amazon.in": {"currency": "INR", "language": "en-IN,en;q=0.9", "european_format": False},
    "amazon.com.tr": {"currency": "TRY", "language": "tr-TR,tr;q=0.9,en;q=0.8", "european_format": True},
    "amazon.ae": {"currency": "AED", "language": "en-AE,en;q=0.9,ar;q=0.8", "european_format": False},
    "amazon.sg": {"currency": "SGD", "language": "en-SG,en;q=0.9", "european_format": False},
}

DEFAULT_MARKETPLACE = "amazon.it"


def product_key(marketplace: str, asin: str) -> str:
    """What identifies a tracked product: the ASIN *on one marketplace*.

    An ASIN is the same on every Amazon store, so the ASIN alone cannot tell
    the German offer from the Italian one (issue #17). The config entry, the
    entity, the device and the price history are all keyed on this.
    """
    return f"{marketplace}_{asin}"

# The product's own block. Amazon injects other products into the same page —
# the "consider these alternative items" strip above the listing, sponsored
# rows, related-item carousels — and every one of them carries .a-price nodes.
# Any unanchored price lookup must stay inside one of these containers, or it
# will happily return the first alternative item's price (issue #8).
# Ordered narrow → wide: #ppd holds the title column and the buy box and
# nothing else; #dp-container is the last resort before giving up.
PRODUCT_ROOT_SELECTORS = [
    "#ppd",
    "#centerCol",
    "#dp-container",
]

# Price selectors — ordered by reliability (Amazon DOM 2025-2026).
# All of these are anchored to a buy-box element by id, so they are safe to run
# against the whole document.
PRICE_SELECTORS = [
    "#corePriceDisplay_desktop_feature_div span.a-offscreen",
    "#priceToPay span.a-offscreen",
    "#apex_desktop_newAccordionRow span.a-offscreen",
    "#apex_desktop span.a-offscreen",
    "#buybox span.a-price span.a-offscreen",
    "#tp_price_block_total_price_ww span.a-offscreen",
]

# Unanchored last resort: matches any price node, so it is only ever run inside
# a PRODUCT_ROOT_SELECTORS container.
PRICE_FALLBACK_SELECTOR = ".a-price .a-offscreen"

# Amazon sometimes serves a listing with no featured offer: the "price higher
# than typical" notice, a listing whose sellers are all excluded, a variation
# with no default choice. The buy box then carries no price at all, only a
# "See all buying options" button. There is no price to parse in that state —
# the sensor must say so rather than report a number from elsewhere.
NO_FEATURED_OFFER_SELECTORS = [
    "#unqualifiedBuyBox",
    "#buybox-see-all-buying-choices",
    "#buybox-see-all-buying-choices-announce",
    "#buybox a[href*='/gp/offer-listing/']",
]

# Amazon converts prices into the visitor's currency when it thinks they are
# abroad (issue #15: amazon.co.jp from a European IP shows euros). The cookie a
# browser sets when you pick a currency asks for the marketplace's own instead.
CURRENCY_COOKIE = "i18n-prefs"

# What a price string can tell us about its currency, checked in this order so
# that "R$" is read before "$". A bare "$" is every dollar we serve; a bare
# "¥" is JPY or CNY. Anything not listed is "can't tell", never "foreign".
CURRENCY_MARKERS: list[tuple[str, frozenset[str]]] = [
    ("R$", frozenset({"BRL"})),
    ("S$", frozenset({"SGD"})),
    ("A$", frozenset({"AUD"})),
    ("AU$", frozenset({"AUD"})),
    ("C$", frozenset({"CAD"})),
    ("CA$", frozenset({"CAD"})),
    ("MX$", frozenset({"MXN"})),
    ("US$", frozenset({"USD"})),
    ("€", frozenset({"EUR"})),
    ("£", frozenset({"GBP"})),
    ("￥", frozenset({"JPY", "CNY"})),
    ("¥", frozenset({"JPY", "CNY"})),
    ("₹", frozenset({"INR"})),
    ("₺", frozenset({"TRY"})),
    ("zł", frozenset({"PLN"})),
    ("kr", frozenset({"SEK", "NOK", "DKK"})),
    ("TL", frozenset({"TRY"})),
    ("$", frozenset({"USD", "CAD", "AUD", "MXN", "SGD"})),
]

TITLE_SELECTORS = [
    "#productTitle",
    "#title span",
]

# Markers of an Amazon anti-bot page served with HTTP 200 instead of the
# product. Matched case-insensitively against the raw HTML.
# The first two are locale-independent — the "Continue shopping" interstitial
# and the CAPTCHA wall both post to /errors_page/validateCaptcha in every
# marketplace, so they catch localised variants the English strings miss.
BOT_WALL_SIGNALS = [
    "/errors_page/validatecaptcha",
    "/errors/validatecaptcha",
    "opfcaptcha-prod",
    "api-services-support@amazon.com",
    "robot check",
    "enter the characters you see below",
    "digita i caratteri che vedi",
    "type the characters you see in this image",
]

# Deprecated alias kept for external callers.
CAPTCHA_SIGNALS = BOT_WALL_SIGNALS

# A real product page is hundreds of KB. Anything this small carrying neither a
# title nor a price is an interstitial or error shell, not a product.
MIN_PRODUCT_PAGE_BYTES = 100_000

# Presence of this div means the product is out of stock
OUT_OF_STOCK_SELECTOR = "#outOfStockBuyBox_feature_div"
# Human-readable availability string (e.g. "Solo 3 rimasti in magazzino")
AVAILABILITY_SELECTOR = "#availability span"

# Wishlist — matches both /hz/wishlist/ls/ and legacy /gp/registry/wishlist/ URLs
# Group 1 = marketplace suffix (e.g. "it", "co.uk"), Group 2 = wishlist ID
WISHLIST_ID_RE = r"amazon\.([a-z.]+)/(?:hz/wishlist/ls|gp/registry/wishlist)/([A-Z0-9]{10,})"

# --- Price history ---------------------------------------------------------
#
# One store for the whole integration, not one per product: an entry is a
# single ASIN, so a file each would mean N files and N writes per refresh
# cycle for what is a handful of floats.
STORAGE_KEY = f"{DOMAIN}.history"
STORAGE_VERSION = 1
HISTORY = "history"

# Samples are aggregated to one value per day before they enter the window.
# Six fetches in a day are not six observations — a price barely moves within a
# day — so counting raw samples would read "180 data points" where there are 30.
# Aggregating also means a day with extra fetches (force_refresh, a restart)
# does not weigh more than a quiet one.
HISTORY_WINDOW_DAYS = 30
# Days that must actually carry data before a percentage threshold is armed.
# Only days with a price count: if Amazon walls us for a week, those days do not
# exist and do not bring the threshold closer to arming, which is the point —
# what is missing is information, not elapsed time.
HISTORY_MIN_DAYS = 14

# How the user expressed the alert threshold. Derived from which of the two
# settings is filled in, never stored: one stored mode that could disagree with
# the values is one more thing that can lie.
MODE_ABSOLUTE = "absolute"
MODE_PERCENT = "percent"
# Both set: the alert is whichever of the two is reached first, so the amount
# compared against is the higher of them.
MODE_BOTH = "both"

# extra_state_attributes: why a percentage threshold is or is not active.
STATUS_READY = "ready"
STATUS_COLLECTING = "collecting"
