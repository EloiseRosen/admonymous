#!/usr/bin/env python
"""
Django, Cloud NDB, Google OAuth 2.0 
"""
import sys
import os
import re
import html
import datetime
import urllib.parse
import logging
import django
from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.shortcuts import render, redirect
from django.utils.crypto import constant_time_compare
from django.utils.html import format_html_join
from django.utils.safestring import mark_safe
from django.urls import path
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from google.cloud import ndb
from google.cloud import secretmanager
from django.utils.encoding import force_str, smart_str
from textile import textile
from helpers import activity, email
import nh3
import google_auth_oauthlib.flow
from oauthlib.oauth2 import (
    AccessDeniedError, InvalidGrantError, MismatchingStateError, OAuth2Error,
)
import requests
import time
import hmac
import hashlib
import threading
import unicodedata
from collections import deque
from dataclasses import dataclass
from feedback_topics import (
    MAX_FEEDBACK_TOPICS_INPUT_LENGTH,
    FeedbackTopicsValidationError,
    canonicalize_feedback_topics,
)

PER_PAGE = 10
MAX_PER_PAGE = 100
MAX_FEEDBACK_BODY_LENGTH = 5_000
MAX_FEEDBACK_AUTHOR_LENGTH = 100
MAX_PROFILE_NAME_LENGTH = 100
MAX_USERNAME_LENGTH = 50
MAX_PROFILE_MESSAGE_LENGTH = 2_000
MAX_FEEDBACK_HTML_BYTES = 64 * 1024
MAX_INDEXED_STRING_BYTES = 1_500

# Bump this value to invalidate every existing authenticated signed-cookie
# session. Sessions created before HTTPS enforcement do not contain this value.
AUTH_SESSION_VERSION = 2
OAUTH_STATE_LIFETIME = 15 * 60
OAUTH_TIMEOUT = (3, 5)  # connect, read (seconds), per Google request

FEEDBACK_HTML_TAGS = frozenset({
    'p', 'br', 'strong', 'em', 'b', 'i',
    'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
    'del', 'ins', 'sup', 'sub',
})

# Preserve the existing escaped-text storage format. Only sanitized feedback
# may include formatting tags, both on submission and when reading older data.
TEXT_CLEANER = nh3.Cleaner(tags=set(), attributes={}, link_rel=None)
FEEDBACK_CLEANER = nh3.Cleaner(
    tags=set(FEEDBACK_HTML_TAGS),
    attributes={'*': set()},  # Clear nh3's global attributes, including title and lang.
    url_schemes=set(),
    link_rel=None,
)

FORM_LIMITS = {
    'max_feedback_body_length': MAX_FEEDBACK_BODY_LENGTH,
    'max_feedback_author_length': MAX_FEEDBACK_AUTHOR_LENGTH,
    'max_profile_name_length': MAX_PROFILE_NAME_LENGTH,
    'max_username_length': MAX_USERNAME_LENGTH,
    'max_profile_message_length': MAX_PROFILE_MESSAGE_LENGTH,
}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCOPES = [
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "openid"
]

def get_secret_value(secret_name):
    """
    Returns the secret from Secret Manager.
    """
    project_id = os.environ.get('GCP_PROJECT_ID', 'YOUR_PROJECT_ID')
    sm_client = secretmanager.SecretManagerServiceClient()
    resource_name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
    response = sm_client.access_secret_version(name=resource_name)
    payload = response.payload.data.decode("UTF-8")
    return payload

sendgrid_key_name = os.environ.get('SENDGRID_API_KEY_NAME', 'sendgrid-api-key')
real_sendgrid_key = get_secret_value(sendgrid_key_name)
os.environ['SENDGRID_API_KEY'] = real_sendgrid_key

django_secret_name = os.environ.get('DJANGO_SECRET_KEY_NAME', 'django-secret-key')
django_secret_key = get_secret_value(django_secret_name)

# Production is secure by default. Local HTTP development must be opted into
# explicitly with ADMONYMOUS_ENV=development.
is_local_development = os.environ.get('ADMONYMOUS_ENV') == 'development'

allowed_hosts = ['admonymous.co', 'www.admonymous.co', 'crockersrules-hrd.appspot.com']
if is_local_development:
    allowed_hosts.extend(['localhost', '127.0.0.1', '[::1]'])
if os.environ.get('EXTERNAL_BASE_URL'):
    external_url = urllib.parse.urlsplit(os.environ['EXTERNAL_BASE_URL'])
    if not external_url.hostname or (not is_local_development and external_url.scheme != 'https'):
        raise ValueError('Set EXTERNAL_BASE_URL to a valid HTTPS origin')
    allowed_hosts.append(external_url.hostname)


def page_security(get_response):
    def middleware(request):
        response = get_response(request)
        # Static files are served separately by App Engine.
        response.setdefault('Cache-Control', 'private, no-store')
        response['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response
    return middleware


settings.configure(
    DEBUG=False,
    SECRET_KEY=django_secret_key,
    LOGGING={
        'version': 1,
        'disable_existing_loggers': False,
        'handlers': {'counts': {'class': 'helpers.activity.RequestCounts'}},
        'loggers': {
            name: {'handlers': ['counts'], 'level': 'WARNING', 'propagate': False}
            for name in ('django.request', 'django.security')
        },
    },
    ALLOWED_HOSTS=allowed_hosts,
    ROOT_URLCONF=__name__,
    USE_TZ=False,
    INSTALLED_APPS=[
        'django.contrib.sessions',
        'django.middleware.common',
    ],
    MIDDLEWARE=[
        'django.middleware.security.SecurityMiddleware',
        f'{__name__}.page_security',
        'ndb_middleware.NDBMiddleware',
        'django.middleware.common.CommonMiddleware',
        'django.middleware.csrf.CsrfViewMiddleware',
        'django.middleware.clickjacking.XFrameOptionsMiddleware',
        'django.contrib.sessions.middleware.SessionMiddleware',
    ],
    TEMPLATES=[{
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': False,
        'OPTIONS': {},
    }],
    WSGI_APPLICATION='main.application',
    SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",

    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    SECURE_SSL_REDIRECT=not is_local_development,
    SESSION_COOKIE_SECURE=not is_local_development,
    CSRF_COOKIE_SECURE=not is_local_development,
    SECURE_HSTS_SECONDS=0 if is_local_development else 31_536_000,
    SECURE_HSTS_INCLUDE_SUBDOMAINS=False,
    SECURE_HSTS_PRELOAD=False,
)

django.setup()


class User(ndb.Model): 
    username = ndb.StringProperty()
    deleting = ndb.BooleanProperty(default=False, indexed=False)
    name = ndb.StringProperty()
    google_account_str = ndb.StringProperty() # legacy version google_account, new version google_account_str
    create_date = ndb.DateTimeProperty(auto_now_add=True)
    update_date = ndb.DateTimeProperty(auto_now=True)
    message = ndb.TextProperty()  #
    feedback_topics = ndb.TextProperty()  # one topic per line

    def display_name(self):
        return html.unescape(self.name or '')

    def message_html(self):
        if not self.message:
            return ""
        msg = self.message.replace("\r\n", "\n").replace("\r", "\n")
        return format_html_join(mark_safe('<br/>\n'), '{}',
                                ((html.unescape(line),) for line in msg.split('\n')))

    def feedback_topics_list(self):
        if not self.feedback_topics:
            return []
        topics = self.feedback_topics.replace("\r\n", "\n").replace("\r", "\n")
        return [html.unescape(topic.strip()) for topic in topics.split("\n") if topic.strip()]

    def first_name(self):
        if not self.name:
            return ''
        return self.display_name().split(" ", 1)[0]


class UsernameClaim(ndb.Model):
    # A retired link has no owner. It cannot be assigned to anyone else.
    owner = ndb.KeyProperty(kind=User, indexed=False)


class FeedbackBudget(ndb.Model):
    hour = ndb.IntegerProperty(indexed=False)
    messages = ndb.IntegerProperty(default=0, indexed=False)
    notices = ndb.IntegerProperty(default=0, indexed=False)


class Response(ndb.Model):
    user = ndb.KeyProperty(kind=User)
    create_date = ndb.DateTimeProperty(auto_now_add=True)
    body = ndb.TextProperty()
    author = ndb.StringProperty()
    reveal_datetime = ndb.DateTimeProperty(auto_now_add=True)
    revealed = ndb.BooleanProperty(default= False)

# --- In-memory filter ---

WINDOW_SECONDS = 24 * 60 * 60  # 24 hours
MESSAGE_LIMIT = 2 # allow first 2 identical (>=10 chars), block third+
IP_LIMIT = 10  # allow first 10 from an IP, block 11th+
MAX_TRACKED_IPS = 10_000
MAX_TRACKED_MESSAGES = 10_000

_SALT = os.urandom(32)  # ephemeral per-process salt. nothing persisted

def _canonicalize_text(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()

def _hash_hmac(text):
    return hmac.new(_SALT, text.encode("utf-8", "ignore"), hashlib.sha256).hexdigest()

def get_client_ip(request):
    appengine_ip = request.META.get("HTTP_X_APPENGINE_USER_IP")
    if appengine_ip:
        return appengine_ip.strip() or None
    xff = request.META.get("HTTP_X_FORWARDED_FOR") or request.META.get("X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip() or None
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR") or None

class _SlidingWindow:
    def __init__(
        self,
        window_seconds=WINDOW_SECONDS,
        max_keys=MAX_TRACKED_MESSAGES,
        max_events_per_key=MESSAGE_LIMIT,
        sweep_interval=300,
    ):
        self.window = window_seconds
        self.max_keys = max_keys
        self.max_events_per_key = max_events_per_key
        self.sweep_interval = sweep_interval
        self._by_key = {}
        self._lock = threading.RLock()
        self._last_sweep = 0.0

    def _prune_dq(self, dq, now):
        cutoff = now - self.window
        while dq and dq[0] < cutoff:
            dq.popleft()

    def _maybe_sweep(self, now):
        if now - self._last_sweep < self.sweep_interval:
            return
        for key in list(self._by_key.keys()):
            dq = self._by_key.get(key)
            if dq is None:
                continue
            self._prune_dq(dq, now)
            if not dq:
                self._by_key.pop(key, None)
        self._last_sweep = now

    def increment_and_count(self, key, now=None):
        if now is None:
            now = time.time()
        with self._lock:
            self._maybe_sweep(now)

            dq = self._by_key.get(key)
            if dq is not None:
                self._prune_dq(dq, now)
                if not dq:
                    self._by_key.pop(key, None)
                    dq = None

            if dq is None:
                if len(self._by_key) >= self.max_keys:
                    return self.max_events_per_key + 1
                dq = deque()
                self._by_key[key] = dq

            if len(dq) >= self.max_events_per_key:
                return self.max_events_per_key + 1

            dq.append(now)
            return len(dq)

class Filter:
    def __init__(self, window_seconds=WINDOW_SECONDS, message_limit=MESSAGE_LIMIT, ip_limit=IP_LIMIT):
        self.window = window_seconds
        self.message_limit = message_limit
        self.ip_limit = ip_limit
        self._by_message = _SlidingWindow(
            window_seconds,
            max_keys=MAX_TRACKED_MESSAGES,
            max_events_per_key=message_limit,
        )
        self._by_ip = _SlidingWindow(
            window_seconds,
            max_keys=MAX_TRACKED_IPS,
            max_events_per_key=ip_limit,
        )

    def decide(self, ip, raw_message):
        """
        Returns True if allowed, False if blocked.
        """
        now = time.time()
        ip_key = _hash_hmac(ip) if ip else ""
        if ip_key:
            ip_count = self._by_ip.increment_and_count(ip_key, now=now)
            if ip_count > self.ip_limit:
                return False

        canon = _canonicalize_text(raw_message)
        if len(canon) < 10:
            return True

        msg_key = _hash_hmac(canon)
        msg_count = self._by_message.increment_and_count(msg_key, now=now)
        return msg_count <= self.message_limit

filt = Filter()

def get_bounded_int_value(s, default, lower_bound=None, upper_bound=None):
    try:
        val = int(s)
    except (ValueError, TypeError):
        val = default
    if lower_bound is not None and val < lower_bound:
        val = lower_bound
    if upper_bound is not None and val > upper_bound:
        val = upper_bound
    return val

def prepare_responses_for_display(responses):
    for response in responses:
        response.response_id = response.key.id()
        response.display_author = html.unescape(response.author or 'anonymous')
        response.body_html = mark_safe(sanitize_feedback_html(response.body))
        create_date = response.create_date
        if create_date and create_date.tzinfo is not None:
            create_date = create_date.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        response.create_date_utc_iso = create_date.strftime('%Y-%m-%dT%H:%M:%SZ') if create_date else ''

def get_current_user(request):
    """Return the NDB User object for logged in user (from session)."""
    if request.session.get('auth_session_version') != AUTH_SESSION_VERSION:
        return None
    user_key_urlsafe = request.session.get('user_key')
    if not user_key_urlsafe:
        return None
    key = ndb.Key(urlsafe=user_key_urlsafe)
    user = key.get()
    if user and user.username:
        match = get_user_by_username(user.username)
        user.link_unavailable = not match or match.key != key
    return user

def sanitize_user_input(dirty_text):
    text = dirty_text or ""
    # Preserve the break between pasted paragraphs or list items when their
    # tags are stripped. nh3 still handles all HTML filtering.
    text = re.sub(r'(?i)(</(?:p|div|li)>)(?=\s*<(?:p|div|li)\b)', r'\1\n', text)
    # An unfinished tag at the end of a fragment is discarded by HTML parsers.
    # Keep comparisons like "x<y" as text, including after complete markup.
    prefix, end, tail = text.rpartition('>')
    return TEXT_CLEANER.clean(prefix + end + tail.replace('<', '&lt;'))


def sanitize_single_line_user_input(dirty_text):
    cleaned = sanitize_user_input(dirty_text)
    return re.sub(r'[\x00-\x1f\x7f]+', ' ', cleaned).strip()


def sanitize_feedback_html(dirty_html):
    return FEEDBACK_CLEANER.clean(dirty_html or "")


def normalize_newlines(text):
    """Convert CRLF and lone CR line breaks to LF.

    Browsers count each textarea line break as one character when enforcing
    maxlength, but submit it as CRLF. Normalize before checking lengths so the
    server's limit matches what the browser allowed.
    """
    return text.replace('\r\n', '\n').replace('\r', '\n')


def get_profile_form_values(user):
    return {
        'name_form_value': html.unescape(user.name or ''),
        'username_form_value': (html.unescape(user.username) if user.username else
                                normalize_username(user.display_name(), '-')[:MAX_USERNAME_LENGTH]),
        'message_form_value': html.unescape(user.message or ''),
        'feedback_topics_form_value': html.unescape(user.feedback_topics or ''),
    }


def render_user_template(request, target_user, current_user, status=200, **values):
    template_values = {
        'target_user': target_user,
        'target_user_first_name': target_user.first_name() if target_user else '',
        'user': current_user,
        'feedback_body_form_value': '',
        'feedback_author_form_value': 'anonymous',
    }
    template_values.update(FORM_LIMITS)
    template_values.update(values)
    return render(request, 'user.html', template_values, status=status)


def claim_key(username):
    # The key survives account deletion. Do not copy the literal username to it.
    return ndb.Key(UsernameClaim, hashlib.sha256(username.encode('utf-8')).hexdigest())


def legacy_owners(username):
    # Non-ancestor queries are outside transactions for older Datastore databases.
    # All new assignments and releases must also lock the same claim key.
    return User.query(User.username == username).fetch(2, keys_only=True)


def owns_link(username, key):
    claim = claim_key(username).get(use_cache=False)
    return claim is None or claim.owner == key


def get_user_by_username(username):
    if (not username or len(username.encode('utf-8')) > MAX_INDEXED_STRING_BYTES
            or username in ROUTE_NAMES):
        return None
    owners = legacy_owners(username)
    if len(owners) > 1:
        activity.count('recipient_ambiguous')
        return None
    if not owners:
        # The built-in contact link used to create its recipient on GET.
        # Only create a synthetic row on the first accepted submission.
        if username == 'admonymous':
            key = ndb.Key(User, 'system-contact')
            if owns_link(username, key) and key.get(use_cache=False) is None:
                return User(key=key, username=username, name='Admonymous')
        return None
    key, = owners
    user = key.get(use_cache=False)
    if not user or user.deleting or user.username != username or not owns_link(username, key):
        return None
    if username == 'admonymous' and user.google_account_str:
        return None
    return user


def retire_link(username, key):
    # Retire a legacy duplicate even if another row still uses the same name.
    if username and owns_link(username, key):
        UsernameClaim(key=claim_key(username), owner=None).put()


def save_profile(user, username, name, message, feedback_topics):
    if (not username or username in ROUTE_NAMES or username == 'admonymous'
            or (username == 'admonymous_feedback' and user.username != username)):
        return None
    owners = legacy_owners(username)
    if owners and owners != [user.key]:
        return None

    def save():
        current = user.key.get(use_cache=False)
        if (not current or current.deleting or current.username != user.username
                or not owns_link(username, user.key)):
            return None
        if current.username != username:
            retire_link(current.username, current.key)
        UsernameClaim(key=claim_key(username), owner=current.key).put()
        current.username = username
        current.name = name
        current.message = message
        current.feedback_topics = feedback_topics
        current.put()
        return current

    return ndb.transaction(save)


def delete_account(key):
    def disable():
        current = key.get(use_cache=False)
        if current:
            retire_link(current.username, key)
            recipient_budget_key(key).delete()
            current.deleting = True
            current.put()

    ndb.transaction(disable)
    # Close the inbox first. Leave the account available for a deletion retry
    # if the request is interrupted while removing a large inbox.
    query = Response.query(Response.user == key)
    while batch := query.fetch(200, keys_only=True):
        ndb.delete_multi(batch)
    key.delete()


def normalize_username(value, spacechar='_'):
    slug = re.sub(r'[^\w\s-]', '', value).strip().lower()
    return re.sub(r'\s+', spacechar, slug)


def load_oauth_config():
    client_id_secret_name = os.environ.get('OAUTH_CLIENT_ID_SECRET_NAME', 'my-client-id')
    client_secret_secret_name = os.environ.get('OAUTH_CLIENT_SECRET_NAME', 'my-client-secret')

    real_client_id = get_secret_value(client_id_secret_name)
    real_client_secret = get_secret_value(client_secret_secret_name)

    redirect_uris = [
        "http://localhost:8080/oauth-callback",
        "https://crockersrules-hrd.appspot.com/oauth-callback",
        "https://www.admonymous.co/oauth-callback"
    ]

    config = {
        "web": {
            "client_id": real_client_id,
            "client_secret": real_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": redirect_uris
        }
    }
    return config

def home(request):
    user = get_current_user(request)
    if not user:
        return render(request, 'home.html', {})

    per_page = get_bounded_int_value(request.GET.get('per_page'), PER_PAGE, 1, MAX_PER_PAGE)
    offset = get_bounded_int_value(request.GET.get('offset'), 0, 0)

    query = Response.query(Response.user == user.key).order(-Response.create_date)
    responses = query.fetch(per_page + 1, offset=offset)

    older_offset = None
    newer_offset = None

    if offset > 0:
        older_offset = max(0, offset - per_page)

    if len(responses) == (per_page + 1):
        responses.pop()
        newer_offset = offset + per_page

    prepare_responses_for_display(responses)

    template_values = {
        'user': user,
        'responses': responses,
        'older_offset': older_offset,
        'newer_offset': newer_offset,
    }
    template_values.update(FORM_LIMITS)
    template_values.update(get_profile_form_values(user))

    return render(request, 'home.html', template_values)

@require_POST
def home_post(request):
    user = get_current_user(request)
    if not user:
        return render(request, 'home.html', {'login_url': '/login'})

    raw_name = request.POST.get('name', '')
    raw_username = request.POST.get('username', '')
    raw_message = normalize_newlines(request.POST.get('message', ''))
    raw_feedback_topics = request.POST.get('feedback_topics', '')

    name_error = None
    username_error = None
    message_error = None
    feedback_topics_error = None

    if len(raw_name) > MAX_PROFILE_NAME_LENGTH:
        name_error = f'Name must be {MAX_PROFILE_NAME_LENGTH} characters or fewer.'
    if len(raw_username) > MAX_USERNAME_LENGTH:
        username_error = f'Username must be {MAX_USERNAME_LENGTH} characters or fewer.'
    if len(raw_message) > MAX_PROFILE_MESSAGE_LENGTH:
        message_error = (
            f'Your note must be {MAX_PROFILE_MESSAGE_LENGTH:,} characters or fewer.'
        )

    feedback_topics = None
    try:
        feedback_topics = canonicalize_feedback_topics(
            raw_feedback_topics,
            sanitize_user_input,
        )
    except FeedbackTopicsValidationError as error:
        feedback_topics_error = str(error)

    username = None
    username_taken = False
    success = None
    profile_saved = False

    if not username_error:
        username = normalize_username(raw_username)
        if not username:
            username_error = 'Enter a username containing letters, numbers, underscores, or hyphens.'
        elif len(username) > MAX_USERNAME_LENGTH:
            username_error = f'Username must be {MAX_USERNAME_LENGTH} characters or fewer.'

    has_validation_error = any((
        name_error,
        username_error,
        message_error,
        feedback_topics_error,
    ))

    if not has_validation_error:
        saved = save_profile(user, username, sanitize_single_line_user_input(raw_name),
                             sanitize_user_input(raw_message), feedback_topics)
        if saved is None:
            activity.count('username_conflict')
            username_taken = username
        else:
            activity.count('profile_saved')
            success = True if user.username else None
            user = saved
            profile_saved = True

    if profile_saved:
        form_values = get_profile_form_values(user)
    else:
        form_values = {
            'name_form_value': raw_name[:MAX_PROFILE_NAME_LENGTH],
            'username_form_value': raw_username[:MAX_USERNAME_LENGTH],
            'message_form_value': raw_message[:MAX_PROFILE_MESSAGE_LENGTH],
            'feedback_topics_form_value': raw_feedback_topics[:MAX_FEEDBACK_TOPICS_INPUT_LENGTH],
        }

    template_values = {
        'user': user,
        'success': success,
        'username_taken': username_taken,
        'name_error': name_error,
        'username_error': username_error,
        'message_error': message_error,
        'feedback_topics_error': feedback_topics_error,
    }
    template_values.update(FORM_LIMITS)
    template_values.update(form_values)

    per_page = get_bounded_int_value(request.POST.get('per_page'), PER_PAGE, 1, MAX_PER_PAGE)
    offset = get_bounded_int_value(request.POST.get('offset'), 0, 0)

    query = Response.query(Response.user == user.key).order(-Response.create_date)
    responses = query.fetch(per_page + 1, offset=offset)

    older_offset = None
    newer_offset = None

    if offset > 0:
        older_offset = max(0, offset - per_page)

    if len(responses) == (per_page + 1):
        responses.pop()
        newer_offset = offset + per_page

    prepare_responses_for_display(responses)

    template_values.update({
        'responses': responses,
        'older_offset': older_offset,
        'newer_offset': newer_offset,
    })

    return render(request, 'home.html', template_values)

def user_page(request, username):
    target_user = get_user_by_username(username)

    current_user = get_current_user(request)
    status = 200 if target_user else 404
    return render_user_template(request, target_user, current_user, status=status)


# Fixed UTC hours, across all instances. Only one counter row per recipient
# plus one for the whole site. Nothing here identifies a sender.
RECIPIENT_MESSAGES = 60
SITE_MESSAGES = 500
RECIPIENT_NOTICES = 5
SITE_NOTICES = 100


def recipient_budget_key(user_key):
    return ndb.Key(FeedbackBudget, 'inbox', parent=user_key)


def current_budget(key, hour):
    budget = key.get(use_cache=False)
    if budget is None or budget.hour != hour:
        return FeedbackBudget(key=key, hour=hour)
    return budget


@dataclass(frozen=True)
class Delivery:
    outcome: str
    recipient: str | None = None
    warnings: tuple = ()
    last_notice: bool = False


def reserve_feedback(target):
    # Inside the same transaction as the inbox write. A rename or deletion
    # between the public lookup and this transaction invalidates the request.
    current = target.key.get(use_cache=False)
    new_contact = (current is None and target.username == 'admonymous'
                   and target.key.id() == 'system-contact')
    if new_contact:
        current = target
    if (not current or current.deleting or current.username != target.username
            or not owns_link(target.username, target.key)):
        return Delivery('unavailable')
    recipient = current.google_account_str
    if current.username == 'admonymous':
        if recipient:
            return Delivery('unavailable')
        recipient = 'eloise.rosen@gmail.com'

    hour = int(time.time()) // 3600
    inbox = current_budget(recipient_budget_key(target.key), hour)
    site = current_budget(ndb.Key(FeedbackBudget, 'site'), hour)
    if inbox.messages >= RECIPIENT_MESSAGES or site.messages >= SITE_MESSAGES:
        return Delivery('suppressed')

    warnings = []
    inbox.messages += 1
    site.messages += 1
    if inbox.messages == 15:
        warnings.append('recipient_feedback')
    if site.messages == 50:
        warnings.append('site_feedback')
    outcome = 'saved'
    last_notice = False
    if recipient and inbox.notices < RECIPIENT_NOTICES and site.notices < SITE_NOTICES:
        inbox.notices += 1
        site.notices += 1
        last_notice = inbox.notices == RECIPIENT_NOTICES or site.notices == SITE_NOTICES
        if site.notices == 80:
            warnings.append('site_mail')
    elif recipient:
        recipient = None
        outcome = 'mail_limited'
    if new_contact:
        current.put()
    ndb.put_multi([inbox, site])
    return Delivery(outcome, recipient, tuple(warnings), last_notice)


def store_feedback(target, body, author):
    def save():
        delivery = reserve_feedback(target)
        if delivery.outcome in ('saved', 'mail_limited'):
            Response(body=body, author=author, user=target.key, revealed=True).put()
        return delivery

    # Retries must never send a second email or increment activity counters.
    return ndb.transaction(save)


@require_POST
def user_page_post(request, username):
    target_user = get_user_by_username(username)
    current_user = get_current_user(request)
    if not target_user:
        return render_user_template(request, None, current_user, status=404)

    email_flag = request.POST.get('email', '')
    if email_flag:
        activity.count('feedback_suppressed')
        return render_user_template(
            request,
            target_user,
            current_user,
            success=True,
        )

    author_raw = request.POST.get('author', 'anonymous')
    body_raw = normalize_newlines(request.POST.get('body', ''))

    form_values = {
        'feedback_author_form_value': author_raw[:MAX_FEEDBACK_AUTHOR_LENGTH],
        'feedback_body_form_value': body_raw[:MAX_FEEDBACK_BODY_LENGTH],
    }

    def validation_error(message, field):
        activity.count('feedback_invalid')
        return render_user_template(
            request,
            target_user,
            current_user,
            status=400,
            feedback_error=message,
            feedback_error_field=field,
            **form_values,
        )

    if len(author_raw) > MAX_FEEDBACK_AUTHOR_LENGTH:
        return validation_error(
            f'Your name must be {MAX_FEEDBACK_AUTHOR_LENGTH} characters or fewer.',
            'author',
        )
    if len(body_raw) > MAX_FEEDBACK_BODY_LENGTH:
        return validation_error(
            f'Feedback must be {MAX_FEEDBACK_BODY_LENGTH:,} characters or fewer.',
            'body',
        )
    if not body_raw.strip():
        return validation_error('Enter feedback before submitting.', 'body')

    author = sanitize_single_line_user_input(author_raw) or 'anonymous'
    body_stripped = sanitize_user_input(body_raw)
    if not body_stripped.strip():
        return validation_error('Enter feedback before submitting.', 'body')

    client_ip = get_client_ip(request)
    if not filt.decide(client_ip, body_stripped):
        activity.count('feedback_suppressed')
        return render_user_template(
            request,
            target_user,
            current_user,
            success=True,
        )

    # Textile 4.0.5 treats a leading space as a request to skip paragraph formatting.
    textile_html = force_str(textile(smart_str(body_stripped.strip())))
    processed_body_html = sanitize_feedback_html(textile_html)
    if len(processed_body_html.encode('utf-8')) > MAX_FEEDBACK_HTML_BYTES:
        return validation_error(
            'That feedback creates too much formatted content. Use less formatting.',
            'body',
        )

    visible_body = html.unescape(sanitize_user_input(processed_body_html)).strip()
    if not visible_body:
        return validation_error('Enter feedback before submitting.', 'body')

    delivery = store_feedback(target_user, processed_body_html, author)
    if delivery.outcome == 'unavailable':
        return render_user_template(request, None, current_user, status=404)
    if delivery.outcome == 'suppressed':
        activity.count('feedback_suppressed')
        return render_user_template(request, target_user, current_user, success=True)

    activity.count('feedback_accepted')
    for warning in delivery.warnings:
        activity.warning(warning)
    if delivery.outcome == 'mail_limited':
        activity.count('mail_limited')
    if delivery.recipient:
        activity.count('mail_reserved')
        subject_author = 'Someone' if author == 'anonymous' else author
        notification = email.EmailMessage(
            sender='Admonymous <notify@admonymous.co>',
            to=delivery.recipient,
            subject=f'{subject_author} left you a response on Admonymous'
        )
        accepted = notification.render_and_send('notification', {
            'last_notice': delivery.last_notice,
            'target_user': target_user,
            'author': None if author == 'anonymous' else html.unescape(author),
            'body_html': mark_safe(processed_body_html),
            'body_txt': body_raw
        })
        activity.count('mail_accepted' if accepted else 'mail_failed')

    return render_user_template(
        request,
        target_user,
        current_user,
        success=True,
    )

def contact(request):
    user = get_current_user(request)
    return render(request, 'contact.html', {'user': user})

def suggestions(request):
    user = get_current_user(request)
    args = request.GET.dict()
    all_topics = [
        {'name': 'giving', 'description': 'Giving feedback'},
        {'name': 'receiving', 'description': 'Receiving feedback'},
        {'name': 'anonymity', 'description': 'Maintaining anonymity'},
        {'name': 'faq', 'description': 'Frequently Asked Questions'},
    ]
    return render(request, 'suggestions.html', {
        'user': user,
        'topic': args.keys(),
        'topic_list': all_topics
    })

@require_POST
def delete_response(request):
    user = get_current_user(request)
    if not user:
        return redirect('/')
    resp_id = request.POST.get('response_id')
    if not resp_id:
        return redirect('/')
    try:
        resp_id = int(resp_id)
    except ValueError:
        return redirect('/')
    resp_key = ndb.Key(Response, resp_id)
    resp = resp_key.get()
    if not resp or resp.user != user.key:
        return redirect('/')
    resp.key.delete()
    return redirect('/')

@require_http_methods(["GET", "POST"])
def logout_view(request):
    # Logging out requires a CSRF-protected POST, so another site can't log
    # people out with a link. A GET (old link, new tab, no JavaScript) shows a
    # confirmation form instead.
    if request.method == 'POST':
        request.session.flush()
        return redirect('/')
    user = get_current_user(request)
    if not user:
        return redirect('/')
    return render(request, 'logout.html', {'user': user})

@require_POST
def delete_user(request):
    user = get_current_user(request)
    if not user:
        return redirect('/')
    delete_account(user.key)
    request.session.flush()
    return redirect('/')

def _external_base_url(request):
    """
    Return canonical external base URL.
    Forces https for non-local hosts; allows http only for localhost.
    Can be overridden with EXTERNAL_BASE_URL (e.g., a specific staging host).
    """
    override = os.getenv('EXTERNAL_BASE_URL')
    if override:
        return override.rstrip('/')

    host = request.get_host()
    local_host = urllib.parse.urlsplit('//' + host).hostname in ('localhost', '127.0.0.1', '::1')
    scheme = request.scheme if is_local_development and local_host else 'https'
    return f"{scheme}://{host}"

def _https_absolute_uri(request, path_or_fullpath):
    base = _external_base_url(request)
    if path_or_fullpath.startswith('/'):
        return f"{base}{path_or_fullpath}"
    return f"{base}/{path_or_fullpath.lstrip('/')}"


# Google OAuth 2.0 login flow
@never_cache
@require_GET
def login_view(request):
    config = load_oauth_config()
    flow = google_auth_oauthlib.flow.Flow.from_client_config(
        config, scopes=SCOPES, autogenerate_code_verifier=True,
    )

    flow.redirect_uri = _https_absolute_uri(request, reverse('oauth_callback'))

    # Only the sign-in request needs Google access.
    authorization_url, state_bytes = flow.authorization_url(
        access_type='online'
    )
    if isinstance(state_bytes, bytes):
        state_str = state_bytes.decode('utf-8', errors='ignore')
    else:
        state_str = str(state_bytes)

    request.session['oauth_state'] = state_str
    # The callback builds a new Flow, which needs this sign-in's PKCE verifier.
    request.session['oauth_code_verifier'] = flow.code_verifier
    request.session['oauth_started_at'] = time.time()
    return redirect(authorization_url)


def _signin_retry(request, status=400, *, denied=False):
    activity.count('signin_rejected')
    # The callback URL can contain a code. Keep it out of referrers and analytics.
    response = render(request, 'signin_retry.html', {
        'denied': denied,
        'unavailable': status == 503,
    }, status=status)
    response['Referrer-Policy'] = 'no-referrer'
    return response


@never_cache
@require_GET
def oauth_callback(request):
    state = request.session.get('oauth_state')
    states = request.GET.getlist('state')
    if not state or len(states) != 1 or not constant_time_compare(state, states[0]):
        # A stale tab must not invalidate a newer sign-in in the same browser.
        return _signin_retry(request)

    request.session.pop('oauth_state')
    code_verifier = request.session.pop('oauth_code_verifier', None)
    started_at = request.session.pop('oauth_started_at', 0)
    if not 0 <= time.time() - started_at <= OAUTH_STATE_LIFETIME:
        return _signin_retry(request)
    if 'error' in request.GET:
        return _signin_retry(request, denied=request.GET.get('error') == 'access_denied')
    if not code_verifier or len(request.GET.getlist('code')) != 1 or not request.GET.get('code'):
        return _signin_retry(request)

    config = load_oauth_config()
    flow = google_auth_oauthlib.flow.Flow.from_client_config(
        config, scopes=SCOPES, state=state,
        code_verifier=code_verifier, autogenerate_code_verifier=False,
    )

    flow.redirect_uri = _https_absolute_uri(request, request.path)

    authorization_response = _https_absolute_uri(request, request.get_full_path())
    try:
        flow.fetch_token(authorization_response=authorization_response, timeout=OAUTH_TIMEOUT)
        creds = flow.credentials
        if not creds or not creds.valid:
            return _signin_retry(request)
        userinfo_resp = requests.get(
            'https://www.googleapis.com/oauth2/v3/userinfo',
            headers={'Authorization': f'Bearer {creds.token}'},
            timeout=OAUTH_TIMEOUT,
        )
        userinfo_resp.raise_for_status()
        userinfo = userinfo_resp.json()
    except AccessDeniedError:
        return _signin_retry(request, denied=True)
    except (MismatchingStateError, InvalidGrantError):
        return _signin_retry(request)
    except (OAuth2Error, requests.RequestException, ValueError, KeyError) as error:
        # Provider errors can include the raw response or authorization URL.
        logging.warning("Google sign-in unavailable (%s)", type(error).__name__)
        return _signin_retry(request, status=503)

    # Existing accounts are matched by email, so require Google's verification.
    if (not isinstance(userinfo, dict) or userinfo.get('email_verified') is not True
            or not isinstance(userinfo.get('email'), str) or not userinfo['email'].strip()):
        return _signin_retry(request)
    email = userinfo['email']
    name_raw = force_str(userinfo.get('name') or '')
    bounded_name = name_raw[:MAX_PROFILE_NAME_LENGTH]
    name_clean = sanitize_single_line_user_input(bounded_name)

    existing_user = User.query(User.google_account_str == email).get()
    if not existing_user:
        # A suggestion in the form is private until the user claims it.
        existing_user = User(google_account_str=email, name=name_clean)
        existing_user.put()
        activity.count('signup')

    activity.count('signin')
    request.session.cycle_key()
    request.session['user_key'] = existing_user.key.urlsafe().decode('utf-8')
    request.session['auth_session_version'] = AUTH_SESSION_VERSION
    return redirect('/')


urlpatterns = [
    path('', home, name='home'),
    path('post_home', home_post, name='home_post'),
    path('contact', contact, name='contact'),
    path('suggestions', suggestions, name='suggestions'),
    path('delete_username', delete_user, name='delete_user'),
    path('delete_admonition', delete_response, name='delete_response'),
    path('logout', logout_view, name='logout'),
    path('login', login_view, name='login'),
    path('oauth-callback', oauth_callback, name='oauth_callback'),
    path('<str:username>', user_page, name='user_page'),
    path('<str:username>/post', user_page_post, name='user_page_post'),
]

ROUTE_NAMES = {'static', 'robots.txt', 'favicon.ico'} | {
    str(route.pattern) for route in urlpatterns if '<' not in str(route.pattern)
}

application = get_wsgi_application()

if __name__ == '__main__':
    from django.core.management import execute_from_command_line
    execute_from_command_line(sys.argv)
