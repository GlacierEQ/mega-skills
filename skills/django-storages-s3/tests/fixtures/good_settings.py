STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
        "OPTIONS": {
            "location": "media",
            "querystring_auth": True,
            "object_parameters": {"CacheControl": "max-age=3600"},
        },
    },
    "staticfiles": {
        "BACKEND": "storages.backends.s3boto3.S3StaticStorage",
        "OPTIONS": {
            "location": "static",
            "querystring_auth": False,
            "object_parameters": {"CacheControl": "max-age=86400"},
        },
    },
}

AWS_DEFAULT_ACL = None
MEDIA_URL = "https://media.example.com/"
STATIC_URL = "https://static.example.com/"
