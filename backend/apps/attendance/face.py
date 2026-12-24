"""Self-hosted facial-template and passive-liveness integration.

DeepFace/MiniFASNet are deliberately loaded only when used. This keeps ordinary
Django commands operational if the optional ML runtime is not installed, while
attendance correctly fails closed rather than silently accepting an unverified face.
"""
import base64
import hashlib
import io
import json
import math
import os
import logging
from functools import lru_cache
from typing import Iterable

from django.conf import settings

from apps.core.errors import DomainError

logger = logging.getLogger(__name__)


MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_INFERENCE_DIMENSION = 480


def _env_enabled(name, default="true"):
    return os.environ.get(name, default).lower() in {"1", "true", "yes"}


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise DomainError("FACE_SERVICE_UNAVAILABLE", "Facial verification is temporarily unavailable. Please contact the administrator.", 503)
    key = os.environ.get("FACE_TEMPLATE_KEY")
    if key:
        return Fernet(key.encode())
    # Deployment should provide FACE_TEMPLATE_KEY. This deterministic fallback still
    # keeps database-only exposure from revealing templates, using Django's secret.
    derived = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(derived)


def encrypt_template(embedding: list[float]) -> str:
    return _fernet().encrypt(json.dumps(embedding, separators=(",", ":")).encode()).decode()


def decrypt_template(value: str) -> list[float]:
    try:
        return json.loads(_fernet().decrypt(value.encode()).decode())
    except Exception as error:
        if isinstance(error, DomainError):
            raise
        raise DomainError("FACE_TEMPLATE_INVALID", "Your facial-verification profile must be enrolled again.", 409)


def _image(value: str):
    if not isinstance(value, str):
        raise DomainError("INVALID_FACE_CAPTURE", "A camera image is required.")
    encoded = value.split(",", 1)[-1]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        raise DomainError("INVALID_FACE_CAPTURE", "The camera image could not be read.")
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise DomainError("INVALID_FACE_CAPTURE", "Use a clear camera image smaller than 3 MB.")
    try:
        from PIL import Image
        import numpy as np
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        # Camera frames are often much larger than face models need. Downscale
        # before decoding to NumPy so uploads from web, kiosk, and future native
        # apps take the same fast inference path.
        image.thumbnail((MAX_INFERENCE_DIMENSION, MAX_INFERENCE_DIMENSION))
        return np.asarray(image)
    except Exception:
        raise DomainError("INVALID_FACE_CAPTURE", "The camera image is invalid.")


def _enhance_lighting(image):
    """Apply a conservative gamma/contrast correction only to dark, flat frames.

    This runs on the server as well as the browser so every client (including a
    kiosk or a future native app) receives the same pre-matching treatment.
    It never bypasses face detection, liveness, or the similarity threshold.
    """
    import numpy as np

    source = np.asarray(image)
    pixels = source.astype("float32")
    scale = 1.0 if pixels.max() <= 1.5 else 255.0
    normalised = pixels / scale
    luma = (0.2126 * normalised[..., 0]) + (0.7152 * normalised[..., 1]) + (0.0722 * normalised[..., 2])
    brightness, contrast = float(luma.mean()), float(luma.std())
    if brightness >= 0.40 and contrast >= 0.12:
        # A bright wall/window can make the overall frame look well exposed
        # while leaving the face comparatively flat. Gentle local contrast
        # enhancement makes those details available to the detector without
        # changing the underlying identity features.
        try:
            import cv2
            lab = cv2.cvtColor(source, cv2.COLOR_RGB2LAB)
            light, a, b = cv2.split(lab)
            light = cv2.createCLAHE(clipLimit=1.4, tileGridSize=(8, 8)).apply(light)
            return cv2.cvtColor(cv2.merge((light, a, b)), cv2.COLOR_LAB2RGB)
        except Exception:
            return image
    if brightness < 0.40:
        gamma = max(0.58, min(0.90, math.log(0.55) / math.log(max(brightness, 0.08))))
        normalised = np.power(normalised, gamma)
    if contrast < 0.12:
        mean = normalised.mean(axis=(0, 1), keepdims=True)
        normalised = ((normalised - mean) * 1.12) + mean
    corrected = np.clip(normalised * scale, 0, scale)
    return corrected.astype(source.dtype)


@lru_cache(maxsize=1)
def _deepface():
    try:
        from deepface import DeepFace
        return DeepFace
    except ImportError:
        raise DomainError("FACE_SERVICE_UNAVAILABLE", "Facial verification is temporarily unavailable. Please contact the administrator.", 503)


def warmup() -> None:
    """Load the face-matching model before the first staff verification.

    This is best-effort: a missing optional ML runtime must never stop Django
    starting, and the normal request path still reports a clear service error.
    """
    try:
        _deepface().build_model("ArcFace")
        if _env_enabled("FACE_ANTI_SPOOFING"):
            from deepface.modules import modeling
            modeling.build_model(task="spoofing", model_name="Fasnet")
    except Exception:
        return


def _no_face_error(error: Exception) -> bool:
    """Whether DeepFace rejected an image because it found no usable face."""
    detail = str(error).casefold()
    return any(phrase in detail for phrase in (
        "face could not be detected", "face could not be found", "no face",
    ))


def _face_detectors() -> tuple[str, ...]:
    """Return the fast detector plus an optional, more tolerant fallback.

    OpenCV is quick enough for normal check-in. RetinaFace is only invoked after
    OpenCV reports no face, avoiding an unnecessary latency cost for clear
    captures while rescuing many mobile-camera frames with awkward lighting or
    framing. Set FACE_FALLBACK_DETECTOR to an empty value to disable it.
    """
    primary = os.environ.get("FACE_DETECTOR_BACKEND", "opencv").strip() or "opencv"
    fallback = os.environ.get("FACE_FALLBACK_DETECTOR", "retinaface").strip()
    detectors = [primary]
    if fallback and fallback.casefold() != primary.casefold():
        detectors.append(fallback)
    return tuple(detectors)


def _embedding(image) -> list[float]:
    DeepFace = _deepface()
    prepared_image = _enhance_lighting(image)
    faces = None
    detector_used = None

    # A false negative from OpenCV is common on mobile frames captured while
    # autofocus/exposure is settling. Retry just those false negatives with a
    # more robust detector; never use the fallback to relax multi-face or
    # liveness protections.
    for detector in _face_detectors():
        try:
            candidate_faces = DeepFace.extract_faces(
                prepared_image,
                detector_backend=detector,
                enforce_detection=True,
                anti_spoofing=_env_enabled("FACE_ANTI_SPOOFING"),
            )
        except Exception as error:
            if _no_face_error(error):
                continue
            logger.exception("Face extraction failed using %s", detector)
            raise DomainError(
                "FACE_CAPTURE_INVALID",
                "Your camera image could not be processed. Keep your face centred, wait one second for the camera to focus, then try again.",
                422,
            )
        faces = candidate_faces
        detector_used = detector
        break

    if faces is None:
        # This is a normal rejected capture, not a server exception. Keep one
        # concise operational line rather than a Python traceback per attempt.
        logger.warning("Face not detected by %s", " or ".join(_face_detectors()))
        raise DomainError(
            "FACE_NOT_DETECTED",
            "We could not detect one clear face. Centre your face, keep it fully in frame, and avoid a bright window or wall directly behind you.",
            422,
        )

    try:
        if len(faces) != 1:
            raise DomainError("FACE_CAPTURE_INVALID", "Show exactly one face clearly to the camera.")
        if _env_enabled("FACE_ANTI_SPOOFING") and not faces[0].get("is_real", False):
            raise DomainError("LIVENESS_FAILED", "We could not confirm a live face. Please try again without a photo or screen.", 403)
        # A second, small correction on the cropped face deals with backlit
        # selfies where the background made the whole-frame brightness appear OK.
        result = DeepFace.represent(_enhance_lighting(faces[0]["face"]), model_name="ArcFace", detector_backend="skip", enforce_detection=False)
        return [float(value) for value in result[0]["embedding"]]
    except DomainError:
        raise
    except Exception as error:
        # Keep the technical detail in the protected server log, but give staff
        # an instruction that matches the actual failure instead of blaming
        # lighting for every detector/model error.
        logger.exception("Face embedding failed after detection with %s", detector_used)
        detail = str(error).lower()
        if _no_face_error(error):
            raise DomainError("FACE_NOT_DETECTED", "We could not detect one clear face. Centre your face, keep it fully in frame, and avoid a bright window or wall directly behind you.", 422)
        if "spoof" in detail or "real" in detail:
            raise DomainError("LIVENESS_FAILED", "We could not confirm a live face. Look directly at the camera and remove anything blocking your face.", 403)
        raise DomainError("FACE_CAPTURE_INVALID", "Your camera image could not be processed. Keep your face centred, wait one second for the camera to focus, then try again.", 422)


def _distance(a: Iterable[float], b: Iterable[float]) -> float:
    a, b = list(a), list(b)
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    return 1 - dot / max(norm_a * norm_b, 1e-12)


def enroll(images: list[str]) -> str:
    if not isinstance(images, list) or not images:
        raise DomainError("FACE_ENROLLMENT_INCOMPLETE", "Capture one clear, live camera image to enrol your face.")
    # A single straight-on image keeps enrolment quick for staff. The image still
    # goes through the server-side anti-spoofing check and is discarded at once;
    # only the encrypted template is retained.
    return encrypt_template(_embedding(_image(images[0])))


def verify(images: list[str], encrypted_template: str) -> float:
    if not isinstance(images, list) or not images:
        raise DomainError("FACE_VERIFICATION_INCOMPLETE", "Capture one clear, live camera image to continue.")
    template = decrypt_template(encrypted_template)
    distance = _distance(_embedding(_image(images[0])), template)
    threshold = float(os.environ.get("FACE_MATCH_THRESHOLD", "0.42"))
    if not 0.1 <= threshold <= 0.7:
        raise DomainError("FACE_CONFIGURATION_INVALID", "Face-match threshold must be between 0.10 and 0.70.", 503)
    if distance > threshold:
        raise DomainError("FACE_NOT_RECOGNISED", "Your face could not be matched. Look directly at the camera and try again. If this keeps happening, re-enrol your face profile or contact an administrator.", 403)
    return distance
