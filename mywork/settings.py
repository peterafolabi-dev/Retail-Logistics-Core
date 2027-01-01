import os
import sys
import dj_database_url
from pathlib import Path
from decouple import config

BASE_DIR = Path(__file__).resolve().parent.parent
IS_TESTING = 'test' in sys.argv

# Treat deployment labels such as "release" as production (DEBUG=False) instead
# of failing during settings loading. Only explicit truthy values enable debug mode.
DEBUG = config('DEBUG', default='False').strip().lower() in {'1', 'true', 'yes', 'on'}

SECRET_KEY = os.environ.get('SECRET_KEY') or config('SECRET_KEY', default='')
if not SECRET_KEY:
    if os.environ.get('RENDER') or os.environ.get('VERCEL'):
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured('SECRET_KEY must be set in the hosting environment.')
    # Local development and the test runner only; deployments must set SECRET_KEY.
    SECRET_KEY = 'django-insecure-local-development-key'

ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='retail-logistics-core.onrender.com,retail-logistics-core-t0xz.onrender.com,localhost,127.0.0.1').split(',')

CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default='https://retail-logistics-core.onrender.com,https://retail-logistics-core-t0xz.onrender.com,http://localhost:3000,http://localhost:8000'
).split(',')

# Render sets this to the service's own address (e.g. my-store-ab12.onrender.com). Trusting it
# automatically means a new or renamed service works without editing hosts by hand.
RENDER_EXTERNAL_HOSTNAME = os.environ.get('RENDER_EXTERNAL_HOSTNAME', '')
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
    CSRF_TRUSTED_ORIGINS.append(f'https://{RENDER_EXTERNAL_HOSTNAME}')

# Vercel sets these to the deployment's own addresses. Trust them so every
# production and preview deployment works without editing hosts by hand.
VERCEL_HOSTNAMES = [h for h in (
    os.environ.get('VERCEL_URL', ''),
    os.environ.get('VERCEL_BRANCH_URL', ''),
    os.environ.get('VERCEL_PROJECT_PRODUCTION_URL', ''),
) if h]
for _host in VERCEL_HOSTNAMES:
    ALLOWED_HOSTS.append(_host)
    CSRF_TRUSTED_ORIGINS.append(f'https://{_host}')

# Origins allowed to read the public catalog API (products/api_v1.py) from the
# browser, e.g. the Next.js storefront on Vercel. Comma-separated.
STOREFRONT_ORIGINS = [o.strip() for o in config(
    'STOREFRONT_ORIGINS', default='http://localhost:3000'
).split(',') if o.strip()]

SECURE_SSL_REDIRECT = not DEBUG and not IS_TESTING
SESSION_COOKIE_SECURE = not DEBUG and not IS_TESTING
CSRF_COOKIE_SECURE = not DEBUG and not IS_TESTING
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

INSTALLED_APPS = [
    'django.contrib.sites',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.humanize',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'products.apps.ProductsConfig',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',
    'allauth.socialaccount.providers.github',
    'import_export',
]


MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'products.middleware.VisitorTrackingMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'products.last_login.LastLoginCookieMiddleware',
]

ROOT_URLCONF = 'mywork.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'products.context_processors.cart_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'mywork.wsgi.application'

if 'DATABASE_URL' in os.environ:
    DATABASES = {
        'default': dj_database_url.config(
            default=os.environ.get('DATABASE_URL'),
            # Serverless functions on Vercel shouldn't hold connections open.
            conn_max_age=0 if os.environ.get('VERCEL') else 600,
            conn_health_checks=True,
        )
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

PASSWORD_RESET_TIMEOUT = 60 * 60 * 24  # reset links expire after 24 hours, as the email says

LOGIN_URL = 'products:login'
LOGIN_REDIRECT_URL = '/products/'
LOGOUT_REDIRECT_URL = '/products/'

ACCOUNT_EMAIL_REQUIRED = True
ACCOUNT_USERNAME_REQUIRED = False
ACCOUNT_AUTHENTICATION_METHOD = 'email'
ACCOUNT_EMAIL_VERIFICATION = 'none'
SOCIALACCOUNT_EMAIL_REQUIRED = False
SOCIALACCOUNT_QUERY_EMAIL = True
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_VERIFICATION = 'none'
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_ADAPTER = 'products.adapters.NoSignupFormAdapter'

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'APP': {
            'client_id': config('GOOGLE_CLIENT_ID', default=''),
            'secret': config('GOOGLE_CLIENT_SECRET', default=''),
        },
        'SCOPE': ['profile', 'email'],
        'AUTH_PARAMS': {
            'access_type': 'online',
            'prompt': 'consent select_account',
        },
    },
    'github': {
        'APP': {
            'client_id': config('GITHUB_CLIENT_ID', default=''),
            'secret': config('GITHUB_CLIENT_SECRET', default=''),
        },
        'SCOPE': ['user:email'],
    },
}

# The Google button only shows when Google sign-in is really set up.
GOOGLE_LOGIN = bool(SOCIALACCOUNT_PROVIDERS['google']['APP']['client_id'])

FIREBASE_PROJECT_ID = os.environ.get('FIREBASE_PROJECT_ID', '')

# ============ EMAIL ============
# Render's free plan blocks outgoing SMTP, so production sends through Brevo's HTTPS API
# whenever BREVO_API_KEY is set. Without it we fall back to Gmail SMTP (fine locally).
SUPPORT_EMAIL = config('SUPPORT_EMAIL', default='afolabiprosper329@gmail.com')
BREVO_API_KEY = config('BREVO_API_KEY', default='')
EMAIL_TIMEOUT = config('EMAIL_TIMEOUT', cast=int, default=15)  # never hang a request on a dead mail server
if IS_TESTING:
    EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
elif BREVO_API_KEY:
    EMAIL_BACKEND = 'anymail.backends.brevo.EmailBackend'
    ANYMAIL = {'BREVO_API_KEY': BREVO_API_KEY, 'REQUESTS_TIMEOUT': EMAIL_TIMEOUT}
else:
    EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
    EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
    EMAIL_PORT = config('EMAIL_PORT', cast=int, default=587)
    EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
    EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
    EMAIL_USE_TLS = config('EMAIL_USE_TLS', cast=bool, default=True)
    EMAIL_USE_SSL = config('EMAIL_USE_SSL', cast=bool, default=False)
# The sender address must be the Gmail address verified in Brevo (or the SMTP login).
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default=f'RedCart <{SUPPORT_EMAIL}>')
SERVER_EMAIL = DEFAULT_FROM_EMAIL
# Shared secret for scheduled jobs (Vercel Cron sends it as a Bearer token).
CRON_SECRET = config('CRON_SECRET', default='')

SITE_URL = config(
    'SITE_URL',
    default=(
        f'https://{RENDER_EXTERNAL_HOSTNAME}' if RENDER_EXTERNAL_HOSTNAME
        else f"https://{os.environ['VERCEL_PROJECT_PRODUCTION_URL']}" if os.environ.get('VERCEL_PROJECT_PRODUCTION_URL')
        else 'http://localhost:8000'
    ),
)

PAYSTACK_PUBLIC_KEY = config('PAYSTACK_PUBLIC_KEY', default='')
PAYSTACK_SECRET_KEY = config('PAYSTACK_SECRET_KEY', default='')
SHODAN_API_KEY = config('SHODAN_API_KEY', default='')
SHODAN_QUERY = config('SHODAN_QUERY', default='ssl.cert.expired:true')
SHODAN_RESULTS_LIMIT = config('SHODAN_RESULTS_LIMIT', cast=int, default=10)

GROK_API_KEY = config('GROK_API_KEY', default='')
GROQ_API_KEY = config('GROQ_API_KEY', default=GROK_API_KEY)
GROQ_MODEL = os.environ.get('GROQ_MODEL', '')
# Comma-separated. Each Groq model has its own free limit, so these are tried in order when one is full.
GROQ_FALLBACK_MODELS = os.environ.get('GROQ_FALLBACK_MODELS', 'openai/gpt-oss-20b,qwen/qwen3.8-27b')

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer',
    }
}

VAPID_PUBLIC_KEY = config('VAPID_PUBLIC_KEY', default='')
VAPID_PRIVATE_KEY = config('VAPID_PRIVATE_KEY', default='')
VAPID_EMAIL = config('VAPID_EMAIL', default=DEFAULT_FROM_EMAIL)

NOTIFICATION_DEFAULT_DURATION = 5000
NOTIFICATION_MAX_PER_USER = 100
NOTIFICATION_CLEANUP_DAYS = 30

NOTIFICATION_SOUNDS = {
    'default': '/static/sounds/notification.mp3',
    'success': '/static/sounds/success.mp3',
    'error': '/static/sounds/error.mp3',
    'warning': '/static/sounds/warning.mp3',
    'order': '/static/sounds/order.mp3',
}

EMAIL_NOTIFICATION_ENABLED = True
EMAIL_NOTIFICATION_BATCH_SIZE = 50
REAL_TIME_NOTIFICATIONS_ENABLED = True

# RedCart's only official WhatsApp presence (a broadcast channel). Shown in the footer and on
# the Stay Safe page so customers can tell it apart from impersonators. Blank hides it.
WHATSAPP_CHANNEL_URL = config('WHATSAPP_CHANNEL_URL', default='https://whatsapp.com/channel/0029Vb8ou1k0wajuuzWo5d1Y')

# Official social profiles. Each one is only shown once its URL is set (Render → Environment).
SOCIAL_LINKS = {
    'facebook': config('FACEBOOK_URL', default=''),
    'instagram': config('INSTAGRAM_URL', default=''),
    'tiktok': config('TIKTOK_URL', default=''),
    'x': config('X_URL', default=''),
    'youtube': config('YOUTUBE_URL', default=''),
    'linkedin': config('LINKEDIN_URL', default=''),
}
# WhatsApp Business number for customer chat, in international format, e.g. 2348031234567.
WHATSAPP_NUMBER = config('WHATSAPP_NUMBER', default='')

# Wallet credit (₦) paid to a referrer when their invited friend's first order is paid.
REFERRAL_REWARD_AMOUNT = config('REFERRAL_REWARD_AMOUNT', cast=float, default=1000)

SYSTEM_ALERT_CHECK_INTERVAL = 300
LOW_STOCK_THRESHOLD = 5
ABANDONED_CART_HOURS = 24

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'unique-snowflake',
    }
}

SITE_ID = 1
ITEMS_PER_PAGE = 12
CURRENCY = 'NGN'
CURRENCY_SYMBOL = '₦'

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Lagos'  # WAT: "today" in analytics and dates shown to customers use Nigerian time
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'frontend', BASE_DIR / 'static']

STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
