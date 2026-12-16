from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.core.exceptions import ImmediateHttpResponse
from django.contrib import messages
from django.contrib.auth.models import User
from django.shortcuts import redirect

class NoSignupFormAdapter(DefaultSocialAccountAdapter):

    def is_auto_signup_allowed(self, request, sociallogin):
        return True

    def is_open_for_signup(self, request, sociallogin):
        return True

    def pre_social_login(self, request, sociallogin):
        # Already-linked identities do not need email-based account matching.
        if sociallogin.is_existing:
            return

        email = (sociallogin.user.email or '').strip()
        verified_emails = {
            item.email.strip().casefold()
            for item in (sociallogin.email_addresses or [])
            if item.email and item.verified
        }
        if not email or email.casefold() not in verified_emails:
            messages.error(request, 'Use a social account with a verified email address to sign in.')
            raise ImmediateHttpResponse(redirect('products:login'))

        existing_user = User.objects.filter(email__iexact=email).first()
        if existing_user:
            sociallogin.connect(request, existing_user)
