"""Remember which sign-in method a person last used successfully.

The method is decided on the server when Django actually logs the person in (the `user_logged_in` signal) and is
sent back as a cookie on that same response. Nothing is guessed from clicks, form submits or other tabs.
"""
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

COOKIE = 'redcart_last_login'
MAX_AGE = 60 * 60 * 24 * 365
GOOGLE_PATH_PARTS = ('/auth/google/', '/accounts/google/')


def method_for(request):
    path = getattr(request, 'path', '') or ''
    return 'google' if any(part in path for part in GOOGLE_PATH_PARTS) else 'password'


@receiver(user_logged_in)
def note_login_method(sender, request=None, **kwargs):
    if request is not None:
        request._login_method = method_for(request)


class LastLoginCookieMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        method = getattr(request, '_login_method', None)
        if method:
            response.set_cookie(COOKIE, method, max_age=MAX_AGE, samesite='Lax', secure=request.is_secure())
        return response
