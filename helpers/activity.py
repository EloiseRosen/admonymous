"""Count outcomes without attaching a sender, recipient, URL, or request ID."""
from collections import Counter
import json
import logging
import threading
import time


# Per worker, fixed five-minute UTC windows. Shared limits are in Datastore.
THRESHOLDS = {
    'feedback_accepted': 20,
    'feedback_suppressed': 10,
    'feedback_invalid': 20,
    'mail_reserved': 15,
    'mail_accepted': 15,
    'mail_limited': 5,
    'mail_failed': 1,
    'username_conflict': 10,
    'recipient_ambiguous': 1,
    'profile_saved': 20,
    'signup': 10,
    'signin': 30,
    'signin_rejected': 10,
    'request_rejected': 100,
    'request_failed': 3,
}
SHARED_WARNINGS = {'site_feedback', 'recipient_feedback', 'site_mail'}
_lock = threading.Lock()
_bucket = None
_counts = Counter()


class RequestCounts(logging.Handler):
    # Django request/security warnings may include the raw URL, headers,
    # profile names or an exception body. Keep only the outcome.
    def emit(self, record):
        count('request_failed' if getattr(record, 'status_code', 0) >= 500
              else 'request_rejected')


def warning(event):
    if event in THRESHOLDS or event in SHARED_WARNINGS:
        logging.warning('admonymous_activity_warning event=%s', event)


def count(event):
    if event not in THRESHOLDS:
        return
    global _bucket
    with _lock:
        now = int(time.time()) // 300 * 300
        if now != _bucket:
            if _counts:
                print(json.dumps({'event': 'admonymous_activity', 'start': _bucket,
                                  'counts': dict(_counts)}), flush=True)
                _counts.clear()
            _bucket = now
        _counts[event] += 1
        if _counts[event] == THRESHOLDS[event]:
            warning(event)
