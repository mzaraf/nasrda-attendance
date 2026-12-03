import os
import sys
import threading

from django.apps import AppConfig


class AttendanceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.attendance'

    def ready(self):
        # Management commands (migrate, collectstatic, tests, etc.) exit straight
        # after their work. Starting a TensorFlow/OpenCV background thread there
        # can make the native runtime abort while Python is shutting down.
        if os.path.basename(sys.argv[0]) in {"manage.py", "django-admin"} and (
            len(sys.argv) < 2 or sys.argv[1] != "runserver"
        ):
            return
        # Model loading is expensive. Warm the matching model in the background
        # without delaying Django startup or breaking installations without ML.
        if os.environ.get("FACE_MODEL_WARMUP", "true").lower() in {"1", "true", "yes"}:
            from .face import warmup
            threading.Thread(target=warmup, name="face-model-warmup", daemon=True).start()
