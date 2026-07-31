from .base import *
import os

DEBUG = False

# base.py leaves the console email backend for development; production must
# actually send mail (SMTP credentials come from the environment).
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"

PUSH_BACKEND = os.environ.get("PUSH_BACKEND", "fcm")

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB"),
        "USER": os.environ.get("POSTGRES_USER"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD"),
        "HOST": os.environ.get("POSTGRES_HOST"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
    }
}

CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:8080",
    "https://rutineret.c.th.fitfit.dk",
]
