from datetime import datetime, time
import hashlib

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit.services import client_ip, log
from apps.core.errors import DomainError
from apps.core.models import get_setting
from apps.devices.models import RegisteredDevice
from . import absence, geo, rules
from .models import AttendanceLocation, AttendanceRecord, FaceProfile, FaceVerification


def finalize_expired_open_records(now=None):
    """Mark records left open after midnight as early closures.

    This runs whenever attendance data is read or written, so it does not depend on a
    browser remaining open overnight. A scheduled job can call it too if configured.
    """
    now = now or timezone.now()
    local_now = timezone.localtime(now)
    expired = AttendanceRecord.objects.filter(
        date__lt=local_now.date(), check_out_at__isnull=True,
    )
    for record in expired.iterator():
        # The record is closed just before midnight on the day it belongs to,
        # even if it is processed shortly after midnight.
        closing_local = timezone.make_aware(
            datetime.combine(record.date, time(23, 59, 59)), local_now.tzinfo
        )
        record.check_out_at = closing_local
        record.check_out_status = AttendanceRecord.OutStatus.EARLY_CLOSURE
        record.overtime_minutes = 0
        record.remarks = (record.remarks + "\n" if record.remarks else "") + (
            "Automatically closed at 11:59 PM because no check-out was recorded before midnight."
        )
        record.save(update_fields=["check_out_at", "check_out_status", "overtime_minutes", "remarks"])


def _verify_location(request, user, data, action):
    lat, lng, acc = data["latitude"], data["longitude"], data["accuracy"]
    if data.get("mock_location_detected"):
        log(request, user, "location.mock_detected", f"{action}: device reported a mocked location",
            new={"lat": lat, "lng": lng, "accuracy": acc, "action": action})
        raise DomainError(
            "MOCK_LOCATION_DETECTED",
            "Attendance cannot be recorded because this device reported a mocked location. Turn off mock-location tools and try again.",
            403,
        )
    if acc > get_setting("min_accuracy_m"):
        log(request, user, "location.accuracy_insufficient", f"{action}: accuracy {acc:.0f}m")
        raise DomainError("ACCURACY_INSUFFICIENT",
                          "Your location accuracy is currently insufficient. "
                          "Please move to an open area and try again.")
    campus, geofence, dist = geo.resolve_campus(user, lat, lng)
    if not campus:
        scope = get_setting("attendance_location_scope")
        required_location = "approved campus area" if scope == "area" else "assigned department building"
        log(request, user, "geofence.violation", f"{action} outside {required_location}",
            new={"lat": lat, "lng": lng, "accuracy": acc})
        raise DomainError("OUTSIDE_GEOFENCE", f"You must be inside your {required_location} to record attendance.", 403)

    flags = []
    # Values below 0.3m are unusually precise for ordinary consumer GPS and are
    # retained as an audit signal; normal high-quality fixes are not flagged.
    if acc < 0.3:
        flags.append("suspiciously_perfect_accuracy")
    prev = (AttendanceLocation.objects.filter(record__user=user).order_by("-recorded_at").first())
    if prev:
        secs = max((timezone.now() - prev.recorded_at).total_seconds(), 1)
        if geo.haversine_m(prev.latitude, prev.longitude, lat, lng) / secs > get_setting("max_speed_mps"):
            flags.append("impossible_location_jump")
    return campus, geofence, dist, flags


def _evidence(request, record, event, data, campus, geofence, dist, device, method, flags, now, kiosk=None):
    return AttendanceLocation.objects.create(
        record=record, event=event, latitude=data["latitude"], longitude=data["longitude"],
        accuracy_m=data["accuracy"], inside_geofence=True, distance_m=dist, campus=campus, geofence=geofence,
        device=device, kiosk=kiosk, auth_method=method, ip_address=client_ip(request),
        user_agent=request.META.get("HTTP_USER_AGENT", "")[:300], flags=flags, recorded_at=now)


def _require_face_verification(request, user, verification_id, action):
    if not get_setting("require_face_verification"):
        return None, "password_only"
    profile = FaceProfile.objects.filter(user=user, status="active").first()
    if not profile:
        raise DomainError("FACE_ENROLLMENT_REQUIRED", "Set up face verification before recording attendance.", 409)
    if not verification_id:
        raise DomainError("FACE_VERIFICATION_REQUIRED", "Complete face verification before recording attendance.", 403)
    with transaction.atomic():
        result = FaceVerification.objects.select_for_update().filter(
            pk=verification_id, user=user, action=action, status="success", used_at__isnull=True,
            expires_at__gte=timezone.now(),
        ).first()
        if not result:
            raise DomainError("FACE_VERIFICATION_EXPIRED", "Face verification expired. Please verify again.", 403)
        result.used_at = timezone.now()
        result.save(update_fields=["used_at"])
    profile.last_verified_at = result.used_at
    profile.save(update_fields=["last_verified_at"])
    return None, "face_verification"


def _require_approved_device(user, token, kiosk=None):
    if kiosk:
        return None
    if not get_setting("require_approved_device"):
        return None
    if not token:
        raise DomainError("DEVICE_REGISTRATION_REQUIRED", "Set up face verification on this device before recording attendance.", 403)
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    device = RegisteredDevice.objects.filter(user=user, binding_hash=fingerprint, status="active").first()
    if not device:
        raise DomainError("DEVICE_NOT_REGISTERED", "This device is not registered for attendance. Use the device used to set up Face ID, or ask an administrator to reset your device.", 403)
    device.last_seen_at = timezone.now()
    device.save(update_fields=["last_seen_at"])
    return device


def check_in(request, user, data, kiosk=None):
    now = timezone.now()
    local = timezone.localtime(now)
    finalize_expired_open_records(now)
    if reason := absence.non_working_reason(local.date()):
        raise DomainError("NON_WORKING_DAY", f"Attendance is not required today: {reason}", 403)
    if not rules.checkin_is_open(local):
        raise DomainError("CHECKIN_CLOSED", f"Check-in closed at {get_setting('checkin_closes_after')}. You are recorded as absent for today.", 403)
    _, method = _require_face_verification(request, user, data.get("face_verification_id"), "check-in")
    device = _require_approved_device(user, data.get("device_token"), kiosk)
    campus, geofence, dist, flags = _verify_location(request, user, data, "check-in")
    if kiosk and campus.pk != kiosk.campus_id:
        raise DomainError("KIOSK_CAMPUS_MISMATCH", "This kiosk can only record attendance at its assigned campus.", 403)

    # SERVER time: the only time we trust
    try:
        with transaction.atomic():
            record = AttendanceRecord.objects.create(
                user=user, date=local.date(), campus=campus, check_in_at=now,
                check_in_status=rules.classify_check_in(local), flags=flags,
                review_status="review_required" if flags else "normal")
    except IntegrityError:                      # DB-level duplicate protection
        raise DomainError("ALREADY_CHECKED_IN", "You have already checked in today.", 409)

    _evidence(request, record, "in", data, campus, geofence, dist, device, "department_kiosk" if kiosk else method, flags, now, kiosk)
    location_name = geofence.name if geofence else "Campus area"
    log(request, user, "attendance.check_in", f"{campus.name} — {location_name}: {record.check_in_status}",
        new={"record": record.pk, "flags": flags})
    return record


def check_out(request, user, data, kiosk=None):
    now = timezone.now()
    finalize_expired_open_records(now)
    local = timezone.localtime(now)
    checkout_after = rules.checkout_time_for(user)
    if rules.checkout_is_closed(local):
        raise DomainError("CHECKOUT_CLOSED",
                          f"Check-out closed at {get_setting('checkout_closes_after')}.", 403)
    if not rules.checkout_is_open(local, user):
        raise DomainError("CHECKOUT_NOT_OPEN",
                          f"Check-out opens at {checkout_after}.", 403)
    _, method = _require_face_verification(request, user, data.get("face_verification_id"), "check-out")
    device = _require_approved_device(user, data.get("device_token"), kiosk)
    campus, geofence, dist, flags = _verify_location(request, user, data, "check-out")
    if kiosk and campus.pk != kiosk.campus_id:
        raise DomainError("KIOSK_CAMPUS_MISMATCH", "This kiosk can only record attendance at its assigned campus.", 403)

    now = timezone.now()
    local = timezone.localtime(now)
    with transaction.atomic():
        record = (AttendanceRecord.objects.select_for_update()
                  .filter(user=user, date=local.date()).first())
        if not record:
            raise DomainError("NOT_CHECKED_IN", "You have not checked in today.", 409)
        if record.check_out_at:
            raise DomainError("ALREADY_CHECKED_OUT", "You have already checked out today.", 409)
        if not record.activities.exists():          # spec §18: no checkout without activities
            raise DomainError("ACTIVITY_REQUIRED",
                              "Please record at least one activity before checking out.")
        status, overtime = rules.classify_check_out(local, user)
        record.check_out_at, record.check_out_status = now, status
        record.overtime_minutes, record.activity_report_status = overtime, "submitted"
        if flags:
            record.flags = list(set(record.flags) | set(flags))
            record.review_status = "review_required"
        record.save()
        _evidence(request, record, "out", data, campus, geofence, dist, device, "department_kiosk" if kiosk else method, flags, now, kiosk)
    location_name = geofence.name if geofence else "Campus area"
    log(request, user, "attendance.check_out", f"{campus.name} — {location_name}: {status}", new={"record": record.pk})
    return record
