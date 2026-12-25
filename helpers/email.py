import logging
import os
import socket
import time
from urllib.error import URLError
from django.template import loader
from email.utils import parseaddr
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail, From, To, TrackingSettings, ClickTracking


SEND_TIMEOUT = 4
RETRY_DELAYS = (0.5, 1.0)
TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


def _send_with_retries(client, message):
    # Keep the total wait below the worker timeout. A read timeout after sending
    # may mean the email was accepted, so don't resend on an ambiguous result.
    client.client.timeout = SEND_TIMEOUT
    for attempt in range(len(RETRY_DELAYS) + 1):
        connection_failed = False
        try:
            response = client.send(message)
            status = response.status_code
            if 200 <= status < 300:
                return True
            headers = response.headers
        except Exception as error:
            cause = error.reason if isinstance(error, URLError) else error
            status = getattr(error, 'status_code', None) or type(cause).__name__
            headers = getattr(error, 'headers', None)
            connection_failed = isinstance(cause, (ConnectionRefusedError, socket.gaierror))

        if status not in TRANSIENT_STATUSES and not connection_failed:
            break
        if attempt == len(RETRY_DELAYS):
            break
        delay = RETRY_DELAYS[attempt]
        retry_after = (headers or {}).get('Retry-After')
        if retry_after is not None:
            # Don't retry early or block the request for a long provider cooldown.
            if str(retry_after) not in ('0', '1', '2'):
                break
            delay = max(delay, int(retry_after))
        time.sleep(delay)

    # Cloud Monitoring matches this marker. Never include headers, mail or
    # provider error bodies, which can contain the recipient or feedback.
    logging.error("admonymous_notification_failed status=%s attempts=%d", status, attempt + 1)


class EmailMessage(object):
    def __init__(self, sender=None, to=None, subject=None):
        self.sender = sender
        self.to = to
        self.subject = subject
        self.html = None
        self.body =  None

    def render_and_send(self, template_name, additional_template_values):
        DEBUG = os.environ.get('SERVER_SOFTWARE', '').startswith('Dev') # TODO
        
        template_values = {
            'full_width': 620,
            'link_style': 'style="text-decoration:none;color:#000099;"',
        }
        template_values.update(additional_template_values)

        if DEBUG:
            template_values['host_url'] = 'http://localhost:8080'
        else:
            template_values['host_url'] = 'https://www.admonymous.co'

        self.html = loader.render_to_string(f'_email/{template_name}.html', template_values)
        self.body = loader.render_to_string(f'_email/{template_name}.txt', template_values)

        if not DEBUG:
            return self.send()

    def render(self, template_name, additional_template_values):
        """
        If you only want to render templates, not send yet.
        Returns a dict with 'html' and 'txt'.
        """
        DEBUG = os.environ.get('SERVER_SOFTWARE', '').startswith('Dev')
        template_values = {
            'full_width': 620,
            'link_style': 'style="text-decoration:none;color:#000099;"',
        }
        template_values.update(additional_template_values)
        template_values['host_url'] = 'http://localhost:8080' if DEBUG else 'https://www.admonymous.co'

        html_out = loader.render_to_string(f'_email/{template_name}.html', template_values)
        txt_out = loader.render_to_string(f'_email/{template_name}.txt', template_values)
        return {'html': html_out, 'txt': txt_out}

    def send(self):
        """
        use SendGrid to send email
        """
        sg_api_key = os.environ.get('SENDGRID_API_KEY')
        if not sg_api_key:
            logging.error("admonymous_notification_failed status=missing_key attempts=0")
            return

        sg = SendGridAPIClient(sg_api_key)
        from_name, from_email = parseaddr(self.sender or "notify@admonymous.co")
        if not from_email:
            from_email = "notify@admonymous.co"

        to_name, to_email = parseaddr(self.to or "notify@admonymous.co")
        if not to_email:
            to_email = "notify@admonymous.co"

        message = Mail(
            from_email=From(from_email, from_name or None),
            to_emails=[To(to_email, to_name or None)],
            subject=self.subject,
            html_content=self.html,
            plain_text_content=self.body
        )
        # Turn off SendGrid click tracking so links go straight to the site. Tracking
        # rewrites them to http:// links on SendGrid's branded admonymous.co subdomain,
        # which has no HTTPS certificate, so browsers that require secure connections
        # (e.g. Chrome's "Always use secure connections") warn before opening them.
        message.tracking_settings = TrackingSettings(
            click_tracking=ClickTracking(enable=False, enable_text=False))
        return _send_with_retries(sg, message)
