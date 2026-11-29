DEFAULT_FILE_STORAGE = "storages.backends.s3boto3.S3Boto3Storage"
AWS_DEFAULT_ACL = "public-read"
AWS_QUERYSTRING_AUTH = True
AWS_S3_CUSTOM_DOMAIN = "cdn.example.com"

STORAGES = {
    "default": {
        "BACKEND": "myproject.backends.S3MediaStorage",
        "OPTIONS": {
            "location": "assets/",
            "default_acl": "public-read",
        },
    },
    "staticfiles": {
        "BACKEND": "storages.backends.s3boto3.S3StaticStorage",
        "OPTIONS": {
            "location": "assets/",
        },
    },
}

MEDIA_URL = "https://cdn.example.com/assets/"
STATIC_URL = "https://cdn.example.com/assets/"
