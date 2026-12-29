import os
from calendar import monthrange
from datetime import date, datetime, timedelta
import secrets
import hashlib
import uuid

from django.contrib.auth import authenticate, get_user_model, login, logout
from django.db import transaction
from django.db.models import Q
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from django.http import HttpResponse
from axes.handlers.proxy import AxesProxyHandler
from .throttling import IppisLoginRateThrottle
from . import reports as rpt
from apps.accounts.scope import HasAnyPerm, attendance_staff, is_attendance_exempt, scoped_staff
from apps.audit.services import log
from apps.core.errors import DomainError
from apps.core.emailing import send_email
from apps.core.models import get_setting
from apps.devices.models import DepartmentKiosk, DeviceRemovalRequest, RegisteredDevice
from apps.org.models import Campus, CampusArea, Geofence
from apps.org.models import Department
from apps.org.boundary_import import import_boundary
from . import absence, face, rules, services, totp
from .models import (ActivityAttachment, ActivityCategory, AttendanceRecord, DailyActivity, AttendanceCorrection, Holiday, LeaveRecord, OfficialDuty, RecurringLeaveSchedule, FaceProfile, FaceVerification, AttendanceEvent, AttendanceEventRecord)
from .serializers import (ActivitySerializer, AttendanceRecordSerializer, CampusAreaSerializer, CampusSerializer,
                          CategorySerializer, GeofenceSerializer, LocationInputSerializer,
                          CorrectionSerializer, HolidaySerializer, LeaveSerializer, OfficialDutySerializer, RecurringLeaveSerializer,
                          AttendanceEventSerializer, AttendanceEventRecordSerializer)


# ---------- Auth ----------
class CanRecallDepartmentRequest(BasePermission):
    """Administrators may recall broadly; directors may recall within their department."""
    def has_permission(self, request, view):
        return (request.user.has_perm("accounts.attendance_approve") or
                (request.user.department_id and request.user.has_perm("accounts.department_request_review")))


def notification_recipients(permission, department=None):
    """Return email addresses for role/direct permission holders, without duplicates."""
    users = get_user_model().objects.filter(is_active=True).filter(
        Q(user_permissions__codename=permission) | Q(groups__permissions__codename=permission)
    )
    if department:
        users = users.filter(department=department)
    return list(users.distinct().exclude(email="").values_list("email", flat=True))


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [IppisLoginRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        ippis_number = str(request.data.get("ippis_number", "")).strip()
        # A clear message avoids making staff repeatedly try credentials for a
        # profile that has not been created. This is an intentional usability
        # choice for the internal staff portal.
        if not get_user_model().objects.filter(ippis_number=ippis_number).exists():
            log(request, None, "auth.login_failed", ippis_number[:32])
            raise DomainError(
                "IPPIS_NOT_FOUND",
                "We could not find a staff profile for this IPPIS number. Please contact your administrator to confirm that your profile has been set up correctly.",
                401,
            )
        # Pass the custom USERNAME_FIELD by its actual name.  django-axes uses
        # this key when it records failures, so passing Django's generic
        # ``username`` argument would leave the IPPIS lockout counter empty.
        user = authenticate(request, ippis_number=ippis_number,
                            password=request.data.get("password", ""))
        if not user:                              # axes counts failures and locks after 5
            if AxesProxyHandler.is_locked(request, credentials={"ippis_number": ippis_number}):
                log(request, None, "auth.login_locked", ippis_number[:32])
                raise DomainError("ACCOUNT_LOCKED", "This account is locked after too many unsuccessful sign-in attempts. Please try again in 30 minutes.", 403)
            log(request, None, "auth.login_failed", ippis_number[:32])
            raise DomainError(
                "INVALID_PASSWORD",
                "The password entered is incorrect. Please check it and try again, or select Forgot password to reset it.",
                401,
            )
        # Require the authenticator code only after staff have completed enrollment.
        # A newly enabled profile may still sign in once to configure the app.
        if user.mfa_enabled and user.mfa_confirmed:
            request.session["mfa_user_id"] = user.pk
            request.session.set_expiry(300)
            return Response({"mfa_required": True})
        login(request, user)
        request.session.set_expiry(60 * 60 * 9)
        log(request, user, "auth.login")
        return Response(me_payload(user, request.data.get("device_token")))


def _active_kiosk(request):
    token = str(request.data.get("device_token", "")).strip()
    if len(token) < 32:
        raise DomainError("KIOSK_NOT_ACTIVATED", "This tablet has not been activated as a department kiosk.", 403)
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    kiosk = DepartmentKiosk.objects.filter(binding_hash=fingerprint, status=DepartmentKiosk.Status.ACTIVE).first()
    if not kiosk:
        raise DomainError("KIOSK_NOT_ACTIVATED", "This tablet is not an active department kiosk. Ask an administrator to activate it.", 403)
    kiosk.last_seen_at = timezone.now()
    kiosk.save(update_fields=["last_seen_at"])
    return kiosk


def _kiosk_staff(kiosk, ippis_number):
    user = get_user_model().objects.filter(ippis_number=ippis_number, is_active=True).first()
    if not user:
        raise DomainError("IPPIS_NOT_FOUND", "We could not find an active staff profile for this IPPIS number. Please contact your administrator.", 404)
    if user.department_id != kiosk.department_id:
        raise DomainError("KIOSK_DEPARTMENT_MISMATCH", "This kiosk is assigned to a different department. Please use your department's attendance kiosk.", 403)
    if kiosk.campus_id not in user.allowed_campus_ids():
        raise DomainError("KIOSK_CAMPUS_MISMATCH", "This kiosk is not assigned to one of your approved campuses.", 403)
    return user


class KioskActivate(APIView):
    """Bind a browser token to an administrator-created kiosk activation code."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        code = str(request.data.get("activation_code", "")).strip()
        token = str(request.data.get("device_token", "")).strip()
        if len(token) < 32:
            raise DomainError("INVALID_DEVICE_TOKEN", "This browser could not create a secure kiosk token. Update the browser and try again.")
        try:
            kiosk = DepartmentKiosk.objects.get(activation_code=code, status=DepartmentKiosk.Status.PENDING)
        except (DepartmentKiosk.DoesNotExist, ValueError):
            raise DomainError("ACTIVATION_CODE_INVALID", "This kiosk activation code is invalid, expired, or has already been used.", 403)
        kiosk.binding_hash = hashlib.sha256(token.encode()).hexdigest()
        kiosk.status, kiosk.activated_at, kiosk.last_seen_at = DepartmentKiosk.Status.ACTIVE, timezone.now(), timezone.now()
        kiosk.save(update_fields=["binding_hash", "status", "activated_at", "last_seen_at"])
        log(request, None, "kiosk.activated", f"{kiosk.department.name}: {kiosk.label}")
        return Response({"label": kiosk.label, "department": kiosk.department.name, "campus": kiosk.campus.name})


class KioskStatus(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        kiosk = _active_kiosk(request)
        return Response({"label": kiosk.label, "department": kiosk.department.name, "campus": kiosk.campus.name})


class KioskAvailability(APIView):
    """Expose the applicable server-time attendance windows to an active kiosk."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        kiosk = _active_kiosk(request)
        user = _kiosk_staff(kiosk, str(request.data.get("ippis_number", "")).strip())
        local = timezone.localtime()
        if reason := absence.non_working_reason(local.date()):
            unavailable = {"available": False, "message": f"Attendance is not required today: {reason}."}
            return Response({"check_in": unavailable, "check_out": unavailable})
        check_in_open = rules.checkin_is_open(local)
        checkout_open = rules.checkout_is_open(local, user)
        check_in = {
            "available": check_in_open,
            "message": "Check-in is available." if check_in_open else f"Check-in closed at {get_setting('checkin_closes_after')}."
        }
        checkout_after = rules.checkout_time_for(user)
        check_out = {
            "available": checkout_open,
            "message": "Check-out is available." if checkout_open else (
                f"Check-out closed at {get_setting('checkout_closes_after')}." if rules.checkout_is_closed(local)
                else f"Check-out opens at {checkout_after}."
            ),
        }
        return Response({"check_in": check_in, "check_out": check_out})


class KioskEnroll(APIView):
    """Create a face profile without creating a personal-device binding."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        kiosk = _active_kiosk(request)
        ippis_number = str(request.data.get("ippis_number", "")).strip()
        user = _kiosk_staff(kiosk, ippis_number)
        profile = FaceProfile.objects.filter(user=user, status="active").first()
        if profile:
            return Response({"already_enrolled": True,
                             "message": "Your face profile is already registered. You may use this department kiosk to check in or check out."})
        authenticated = authenticate(request, ippis_number=ippis_number, password=request.data.get("password", ""))
        if not authenticated:
            raise DomainError("INVALID_PASSWORD", "The password entered is incorrect. Please check it and try again, or select Forgot password to reset it.", 401)
        profile, _ = FaceProfile.objects.get_or_create(user=user)
        profile.template_encrypted = face.enroll(request.data.get("images", []))
        profile.status, profile.enrolled_at = "active", timezone.now()
        profile.enrollment_user_agent = request.META.get("HTTP_USER_AGENT", "")[:300]
        profile.save(update_fields=["template_encrypted", "status", "enrolled_at", "enrollment_user_agent", "updated_at"])
        log(request, user, "face.enrolled", f"Enrolled at department kiosk: {kiosk.label}")
        return Response({"status": "active"}, status=201)


class KioskAttendance(APIView):
    """Verify a staff face and record one attendance event on a shared kiosk."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        kiosk = _active_kiosk(request)
        action = request.data.get("action")
        if action not in ("check-in", "check-out"):
            raise DomainError("INVALID_FACE_ACTION", "Choose check-in or check-out.")
        user = _kiosk_staff(kiosk, str(request.data.get("ippis_number", "")).strip())
        profile = FaceProfile.objects.filter(user=user, status="active").first()
        if not profile:
            raise DomainError("FACE_ENROLLMENT_REQUIRED", "Your face profile has not been registered. Select Register face to set it up on this kiosk.", 409)
        try:
            distance = face.verify(request.data.get("images", []), profile.template_encrypted)
        except DomainError as error:
            FaceVerification.objects.create(user=user, action=action, status="failed", liveness_passed=False,
                                            failure_reason=str(error.detail.get("code", "FACE_VERIFICATION_FAILED"))[:160],
                                            challenge_nonce=secrets.token_urlsafe(32), expires_at=timezone.now() + timedelta(minutes=2))
            raise
        verification = FaceVerification.objects.create(user=user, action=action, status="success", liveness_passed=True,
                                                       match_distance=distance, challenge_nonce=secrets.token_urlsafe(32),
                                                       expires_at=timezone.now() + timedelta(minutes=2))
        data = LocationInputSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        payload = {**data.validated_data, "face_verification_id": verification.pk}
        record = services.check_in(request, user, payload, kiosk=kiosk) if action == "check-in" else services.check_out(request, user, payload, kiosk=kiosk)
        log(request, user, f"kiosk.{action.replace('-', '_')}", kiosk.label, new={"record": record.pk, "kiosk": kiosk.pk})
        return Response(AttendanceRecordSerializer(record).data, status=201)


# ---------- One-off event attendance ----------
def _event_location_is_valid(event, data):
    """Validate the exact area/building selected by the event organiser."""
    from . import geo
    from apps.org.geometry import point_in_polygon

    lat, lng, accuracy = data["latitude"], data["longitude"], data["accuracy"]
    if data.get("mock_location_detected"):
        raise DomainError("MOCK_LOCATION_DETECTED", "This device reported a mocked location. Turn off mock-location tools and try again.", 403)
    if accuracy > get_setting("min_accuracy_m"):
        raise DomainError("ACCURACY_INSUFFICIENT", "Your location accuracy is currently insufficient. Move to an open area and try again.")
    if not event.campus_area.is_active or not point_in_polygon(lat, lng, event.campus_area.boundary):
        raise DomainError("OUTSIDE_EVENT_LOCATION", f"You must be within the {event.campus_area.name} campus area to record this event attendance.", 403)
    if event.location_scope == AttendanceEvent.LocationScope.BUILDING:
        building = event.building
        if not building or not building.is_active:
            raise DomainError("EVENT_LOCATION_UNAVAILABLE", "This event's building boundary is no longer available.", 409)
        inside, _ = geo.inside_geofence(building, lat, lng, (event.campus.latitude, event.campus.longitude))
        if not inside:
            raise DomainError("OUTSIDE_EVENT_LOCATION", f"You must be within {building.name} to record this event attendance.", 403)


class AttendanceEventList(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]

    def get(self, request):
        events = AttendanceEvent.objects.select_related("campus", "campus_area", "building").all()
        payload = []
        for event in events:
            item = AttendanceEventSerializer(event).data
            item["check_in_count"] = event.records.filter(check_in_at__isnull=False).count()
            item["check_out_count"] = event.records.filter(check_out_at__isnull=False).count()
            payload.append(item)
        return Response(payload)

    def post(self, request):
        serializer = AttendanceEventSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event = serializer.save(created_by=request.user)
        log(request, request.user, "event.created", event.name, new=AttendanceEventSerializer(event).data)
        payload = AttendanceEventSerializer(event).data
        payload.update({"check_in_count": 0, "check_out_count": 0})
        return Response(payload, status=201)


class AttendanceEventDetail(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]

    def _event(self, pk):
        event = AttendanceEvent.objects.select_related("campus", "campus_area", "building").filter(pk=pk).first()
        if not event:
            raise DomainError("EVENT_NOT_FOUND", "This event could not be found.", 404)
        return event

    def patch(self, request, pk):
        event = self._event(pk)
        requested_status = request.data.get("status")
        if requested_status:
            transitions = {
                AttendanceEvent.Status.DRAFT: {AttendanceEvent.Status.CHECK_IN_OPEN, AttendanceEvent.Status.COMPLETED},
                AttendanceEvent.Status.CHECK_IN_OPEN: {AttendanceEvent.Status.CHECK_IN_CLOSED},
                AttendanceEvent.Status.CHECK_IN_CLOSED: {AttendanceEvent.Status.CHECK_IN_OPEN, AttendanceEvent.Status.CHECK_OUT_OPEN, AttendanceEvent.Status.COMPLETED},
                AttendanceEvent.Status.CHECK_OUT_OPEN: {AttendanceEvent.Status.COMPLETED},
                AttendanceEvent.Status.COMPLETED: set(),
            }
            if requested_status != event.status and requested_status not in transitions[event.status]:
                raise DomainError("INVALID_EVENT_TRANSITION", "Follow the event sequence: open check-in, close check-in, open check-out, then complete the event.", 409)
        old = AttendanceEventSerializer(event).data
        serializer = AttendanceEventSerializer(event, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        event = serializer.save()
        log(request, request.user, "event.updated", event.name, previous=old, new=AttendanceEventSerializer(event).data)
        payload = AttendanceEventSerializer(event).data
        payload.update({
            "check_in_count": event.records.filter(check_in_at__isnull=False).count(),
            "check_out_count": event.records.filter(check_out_at__isnull=False).count(),
        })
        return Response(payload)

    def delete(self, request, pk):
        event = self._event(pk)
        if event.records.exists():
            raise DomainError("EVENT_HAS_ATTENDANCE", "An event with attendance records cannot be deleted. Mark it completed instead.", 409)
        name = event.name
        event.delete()
        log(request, request.user, "event.deleted", name)
        return Response(status=204)


class AttendanceEventRecords(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]

    def get(self, request, pk):
        if not AttendanceEvent.objects.filter(pk=pk).exists():
            raise DomainError("EVENT_NOT_FOUND", "This event could not be found.", 404)
        records = AttendanceEventRecord.objects.filter(event_id=pk).select_related("user").order_by("user__first_name", "user__last_name")
        return Response(AttendanceEventRecordSerializer(records, many=True).data)


class PublicAttendanceEvent(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def _event(self, token):
        event = AttendanceEvent.objects.select_related("campus", "campus_area", "building").filter(access_token=token).first()
        if not event:
            raise DomainError("EVENT_NOT_FOUND", "This event link is not valid.", 404)
        return event

    def get(self, request, token):
        event = self._event(token)
        get_token(request)  # public QR page also needs a CSRF cookie before its POST
        return Response({"name": event.name, "description": event.description, "status": event.status,
                         "location": event.building.name if event.location_scope == "building" and event.building else event.campus_area.name,
                         "location_scope": event.location_scope})

    def post(self, request, token):
        event = self._event(token)
        action = request.data.get("action")
        required_status = "check_in_open" if action == "check-in" else "check_out_open"
        if action not in ("check-in", "check-out"):
            raise DomainError("INVALID_EVENT_ACTION", "Choose check-in or check-out.")
        if event.status != required_status:
            message = "Check-in is not open for this event yet." if action == "check-in" else "Check-out is not open for this event yet."
            raise DomainError("EVENT_ACTION_UNAVAILABLE", message, 409)
        ippis = str(request.data.get("ippis_number", "")).strip()
        user = get_user_model().objects.filter(ippis_number=ippis, is_active=True).first()
        if not user:
            raise DomainError("IPPIS_NOT_FOUND", "We could not find an active staff profile for this IPPIS number.", 404)
        profile = FaceProfile.objects.filter(user=user, status="active").first()
        if not profile:
            raise DomainError("FACE_ENROLLMENT_REQUIRED", "Your face profile has not been registered. Contact an administrator for assistance.", 409)
        data = LocationInputSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        _event_location_is_valid(event, data.validated_data)
        distance = face.verify(request.data.get("images", []), profile.template_encrypted)
        now = timezone.now()
        with transaction.atomic():
            record, created = AttendanceEventRecord.objects.select_for_update().get_or_create(
                event=event, user=user, defaults={"department": user.department}
            )
            if not created and not record.department_id and user.department_id:
                # Backfill records created before department capture was introduced.
                record.department = user.department
            if action == "check-in":
                if record.check_in_at:
                    raise DomainError("EVENT_ALREADY_CHECKED_IN", "You have already checked in for this event.", 409)
                record.check_in_at, record.check_in_latitude, record.check_in_longitude = now, data.validated_data["latitude"], data.validated_data["longitude"]
                record.check_in_accuracy_m, record.check_in_match_distance = data.validated_data["accuracy"], distance
            else:
                if not record.check_in_at:
                    raise DomainError("EVENT_CHECK_IN_REQUIRED", "Check in to this event before checking out.", 409)
                if record.check_out_at:
                    raise DomainError("EVENT_ALREADY_CHECKED_OUT", "You have already checked out of this event.", 409)
                record.check_out_at, record.check_out_latitude, record.check_out_longitude = now, data.validated_data["latitude"], data.validated_data["longitude"]
                record.check_out_accuracy_m, record.check_out_match_distance = data.validated_data["accuracy"], distance
            record.ip_address = request.META.get("REMOTE_ADDR")
            record.user_agent = request.META.get("HTTP_USER_AGENT", "")[:300]
            record.save()
        log(request, user, f"event.{action.replace('-', '_')}", event.name, new={"event": event.pk, "record": record.pk})
        return Response({"message": f"Event {action} recorded successfully.", "action": action, "recorded_at": now}, status=201)


class AttendanceEventQRCode(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, token):
        if not AttendanceEvent.objects.filter(access_token=token).exists():
            raise DomainError("EVENT_NOT_FOUND", "This event link is not valid.", 404)
        try:
            import qrcode
            from qrcode.image.svg import SvgPathImage
        except ImportError:
            raise DomainError("QR_UNAVAILABLE", "QR-code support is not installed on this server. Install the project requirements and try again.", 503)
        from io import BytesIO
        url = request.build_absolute_uri(f"/event/{token}")
        image = qrcode.make(url, image_factory=SvgPathImage, border=2)
        output = BytesIO(); image.save(output)
        return HttpResponse(output.getvalue(), content_type="image/svg+xml")


class MFAVerifyLogin(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        user_id = request.session.get("mfa_user_id")
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        if not user or not user.mfa_enabled or not user.mfa_confirmed:
            request.session.pop("mfa_user_id", None)
            raise DomainError("MFA_EXPIRED", "Your sign-in verification has expired. Please sign in again.", 401)
        if not totp.verify(user.mfa_secret, request.data.get("code", "")):
            raise DomainError("INVALID_MFA_CODE", "The authenticator code is invalid or has expired. Try the current code.", 401)
        request.session.pop("mfa_user_id", None)
        # This user is reloaded from the temporary MFA session rather than returned
        # by authenticate(), so it has no `backend` attribute. Specify the password
        # backend explicitly because Axes and ModelBackend are both configured.
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        request.session.set_expiry(60 * 60 * 9)
        log(request, user, "auth.login", "Signed in with authenticator MFA")
        return Response(me_payload(user, request.data.get("device_token")))


class MFASetup(APIView):
    def post(self, request):
        if not request.user.mfa_enabled:
            raise DomainError("MFA_DISABLED", "An administrator must enable MFA on your staff profile first.", 403)
        if request.user.mfa_confirmed:
            raise DomainError("MFA_CONFIGURED", "Authenticator MFA is already configured.", 409)
        if not request.user.mfa_secret:
            request.user.mfa_secret = totp.new_secret()
            request.user.save(update_fields=["mfa_secret"])
        return Response({"secret": request.user.mfa_secret,
                         "provisioning_uri": totp.provisioning_uri(request.user.mfa_secret, request.user.ippis_number)})


class MFAConfirmSetup(APIView):
    def post(self, request):
        if not request.user.mfa_enabled or not request.user.mfa_secret:
            raise DomainError("MFA_SETUP_REQUIRED", "Start MFA setup before confirming an authenticator code.", 409)
        if not totp.verify(request.user.mfa_secret, request.data.get("code", "")):
            raise DomainError("INVALID_MFA_CODE", "The authenticator code is invalid or has expired. Try the current code.", 400)
        request.user.mfa_confirmed = True
        request.user.save(update_fields=["mfa_confirmed"])
        log(request, request.user, "mfa.configured", "Authenticator-app MFA configured")
        return Response({"configured": True})


class LogoutView(APIView):
    # Logging out is safe to allow without a CSRF token: it only invalidates the caller's
    # session. Using the underlying Django request avoids SessionAuthentication rejecting
    # this endpoint when a browser has a valid session but its CSRF cookie was cleared.
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        django_request = request._request
        # APIView's empty authentication classes deliberately treat this request as
        # anonymous, but Django's session is still present on the underlying request.
        # logout() flushes that session whether or not a user object was resolved.
        logout(django_request)
        return Response(status=204)


def me_payload(user, device_token=None):
    device_hash = hashlib.sha256(str(device_token).encode()).hexdigest() if device_token else ""
    return {
        "id": user.pk, "name": user.get_full_name(), "first_name": user.first_name, "last_name": user.last_name,
        "ippis_number": user.ippis_number,
        "department": user.department.name if user.department_id else None,
        "primary_campus_id": user.primary_campus_id,
        "can_admin": user.has_perm("accounts.attendance_view_all")
                     or user.has_perm("accounts.attendance_view_scope"),
        "can_manage_staff": user.has_perm("accounts.staff_manage"),
        "can_view_staff": user.has_perm("accounts.attendance_view_all") or user.has_perm("accounts.attendance_view_scope"),
        "can_access_staff": user.has_perm("accounts.staff_manage") or user.has_perm("accounts.attendance_view_all") or user.has_perm("accounts.attendance_view_scope"),
        "can_approve": user.has_perm("accounts.attendance_approve") or user.has_perm("accounts.attendance_correct"),
        "can_manage_devices": user.has_perm("accounts.device_manage"),
        "can_access_approvals": user.has_perm("accounts.attendance_approve") or user.has_perm("accounts.attendance_correct") or user.has_perm("accounts.device_manage") or user.has_perm("accounts.department_request_review"),
        "can_export_reports": user.has_perm("accounts.reports_export"),
        "can_view_audit": user.has_perm("accounts.audit_view"),
        "can_manage_geofence": user.has_perm("accounts.geofence_manage"),
        "can_manage_roles": user.has_perm("accounts.settings_manage"),
        "can_review_department_requests": user.has_perm("accounts.department_request_review"),
        "face_enrolled": FaceProfile.objects.filter(user=user, status="active").exists(),
        "require_face_verification": get_setting("require_face_verification"),
        "has_approved_device": user.devices.filter(status="active", binding_hash__isnull=False).exists(),
        "has_current_approved_device": bool(device_hash) and user.devices.filter(
            status="active", binding_hash=device_hash
        ).exists(),
        "require_approved_device": get_setting("require_approved_device"),
        "mfa_enabled": user.mfa_enabled,
        "mfa_configured": user.mfa_confirmed,
    }


@method_decorator(ensure_csrf_cookie, name="dispatch")
class MeView(APIView):
    permission_classes = [AllowAny]              # also primes the csrftoken cookie

    def get(self, request):
        if not request.user.is_authenticated:
            return Response({"authenticated": False})
        return Response({"authenticated": True, **me_payload(request.user, request.headers.get("X-Attendance-Device-Token"))})


# ---------- Attendance ----------
class FaceStatus(APIView):
    def get(self, request):
        profile = FaceProfile.objects.filter(user=request.user).first()
        return Response({
            "status": profile.status if profile else "not_enrolled",
            "enrolled_at": profile.enrolled_at if profile else None,
            "last_verified_at": profile.last_verified_at if profile else None,
        })


class DeviceBindingList(APIView):
    def get(self, request):
        devices = request.user.devices.filter(binding_hash__isnull=False).prefetch_related("removal_request").order_by("-registered_at")
        return Response([{"id": device.pk, "label": device.label, "status": device.status,
                          "registered_at": device.registered_at, "last_seen_at": device.last_seen_at,
                          "removal_pending": hasattr(device, "removal_request") and device.removal_request.status == "pending"}
                         for device in devices])


class DeviceRemovalRequestView(APIView):
    def post(self, request, pk):
        device = request.user.devices.filter(pk=pk, binding_hash__isnull=False, status="active").first()
        if not device:
            raise DomainError("NOT_FOUND", "Approved device not found.", 404)
        reason = str(request.data.get("reason", "")).strip()
        if len(reason) > 500:
            raise DomainError("REMOVAL_REASON_TOO_LONG", "The removal reason must be 500 characters or fewer.")
        removal, created = DeviceRemovalRequest.objects.get_or_create(
            device=device, defaults={"status": "pending", "reason": reason}
        )
        if not created and removal.status == "pending":
            raise DomainError("REMOVAL_ALREADY_REQUESTED", "This device removal is already awaiting administrator approval.", 409)
        if not created:
            removal.status, removal.reason, removal.decided_by, removal.decided_at = "pending", reason, None, None
            removal.save(update_fields=["status", "reason", "decided_by", "decided_at"])
        log(request, request.user, "device.removal_requested", f"{device.label}: {reason}")
        return Response({"status": "pending"}, status=202)


class DeviceRemovalQueue(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.device_manage"]

    def get(self, request):
        removals = DeviceRemovalRequest.objects.filter(status="pending", device__binding_hash__isnull=False).select_related("device", "device__user").order_by("requested_at")
        return Response([{"id": item.pk, "staff": item.device.user.get_full_name(), "ippis": item.device.user.ippis_number,
                          "device_label": item.device.label, "reason": item.reason, "requested_at": item.requested_at} for item in removals])


class DeviceRemovalDecide(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.device_manage"]

    def post(self, request, pk):
        item = DeviceRemovalRequest.objects.filter(pk=pk, status="pending", device__binding_hash__isnull=False).select_related("device", "device__user").first()
        if not item:
            raise DomainError("NOT_FOUND", "Device-removal request not found or already decided.", 404)
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        item.status, item.decided_by, item.decided_at = decision, request.user, timezone.now()
        item.save(update_fields=["status", "decided_by", "decided_at"])
        if decision == "approved":
            item.device.status = "revoked"
            item.device.save(update_fields=["status"])
            # The biometric template belongs to the approved device binding too.
            # Removing the device therefore removes the encrypted face profile;
            # the staff member must perform a fresh face-and-device setup later.
            FaceProfile.objects.filter(user=item.device.user).delete()
        description = f"{item.device.user.ippis_number}: {item.device.label}"
        if decision == "approved":
            description += "; device revoked and face verification removed"
        log(request, request.user, f"device.removal_{decision}", description)
        return Response({"status": decision})


class KioskAdminList(APIView):
    """Administrator-only provisioning for shared department tablets."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.device_manage"]

    def get(self, request):
        kiosks = DepartmentKiosk.objects.select_related("department", "campus").order_by("department__name", "label")
        return Response([{"id": kiosk.pk, "label": kiosk.label, "department": kiosk.department_id,
                          "department_name": kiosk.department.name, "campus": kiosk.campus_id,
                          "campus_name": kiosk.campus.name, "status": kiosk.status,
                          "activated_at": kiosk.activated_at, "last_seen_at": kiosk.last_seen_at}
                         for kiosk in kiosks])

    def post(self, request):
        label = str(request.data.get("label", "")).strip()[:80]
        department = Department.objects.filter(pk=request.data.get("department")).first()
        campus = Campus.objects.filter(pk=request.data.get("campus"), is_active=True).first()
        if not label or not department or not campus:
            raise DomainError("KIOSK_DETAILS_REQUIRED", "Enter a kiosk name, department, and active campus.")
        if not campus.departments.filter(pk=department.pk).exists():
            raise DomainError("KIOSK_DEPARTMENT_CAMPUS", "The selected department is not assigned to that campus.")
        kiosk = DepartmentKiosk.objects.create(label=label, department=department, campus=campus, created_by=request.user)
        log(request, request.user, "kiosk.created", f"{department.name}: {label}")
        return Response({"id": kiosk.pk, "activation_code": str(kiosk.activation_code),
                         "message": "Open the kiosk page on the tablet and enter this one-time activation code."}, status=201)


class KioskAdminDetail(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.device_manage"]

    def post(self, request, pk):
        kiosk = DepartmentKiosk.objects.filter(pk=pk).first()
        if not kiosk:
            raise DomainError("NOT_FOUND", "Department kiosk not found.", 404)
        action = request.data.get("action")
        if action == "revoke":
            kiosk.status = DepartmentKiosk.Status.REVOKED
            kiosk.save(update_fields=["status"])
            log(request, request.user, "kiosk.revoked", f"{kiosk.department.name}: {kiosk.label}")
            return Response({"status": kiosk.status})
        if action == "delete":
            # A kiosk that has ever been activated may have attendance evidence
            # or audit entries associated with it, so it must be revoked instead.
            if (kiosk.status != DepartmentKiosk.Status.PENDING or kiosk.binding_hash or
                    kiosk.activated_at or kiosk.last_seen_at):
                raise DomainError("KIOSK_DELETE_RESTRICTED", "Only a kiosk that has never been activated can be deleted. Revoke this kiosk to preserve its attendance history.", 409)
            description = f"{kiosk.department.name}: {kiosk.label}"
            kiosk.delete()
            log(request, request.user, "kiosk.deleted", description)
            return Response(status=204)
        if action == "reset":
            kiosk.status, kiosk.binding_hash, kiosk.activated_at = DepartmentKiosk.Status.PENDING, None, None
            kiosk.activation_code = uuid.uuid4()
            kiosk.save(update_fields=["status", "binding_hash", "activated_at", "activation_code"])
            log(request, request.user, "kiosk.reset", f"{kiosk.department.name}: {kiosk.label}")
            return Response({"status": kiosk.status, "activation_code": str(kiosk.activation_code),
                             "message": "Enter this replacement activation code on the tablet."})
        raise DomainError("INVALID_ACTION", "Action must be revoke or reset.")


class FaceEnroll(APIView):
    def post(self, request):
        profile, _ = FaceProfile.objects.get_or_create(user=request.user)
        token = str(request.data.get("device_token", "")).strip()
        label = str(request.data.get("label", "This browser")).strip()[:80]
        if len(token) < 32:
            raise DomainError("INVALID_DEVICE_TOKEN", "This browser could not create a secure device token. Please update your browser and try again.")
        fingerprint = hashlib.sha256(token.encode()).hexdigest()
        # A new user creates a template. An existing user proves their face again
        # before a replacement browser is bound to the account.
        encrypted_template = (profile.template_encrypted if profile.status == "active"
                              else face.enroll(request.data.get("images", [])))
        if profile.status == "active":
            face.verify(request.data.get("images", []), profile.template_encrypted)
        bound_device = RegisteredDevice.objects.filter(user=request.user, binding_hash=fingerprint).first()
        # A device that was previously removed has the same browser token. A fresh
        # successful face verification is the explicit re-registration step, so
        # reactivate that binding rather than leaving the account face-only.
        if bound_device and bound_device.status == RegisteredDevice.Status.REVOKED:
            bound_device.status = RegisteredDevice.Status.ACTIVE
            bound_device.label = label or "This browser"
            bound_device.user_agent = request.META.get("HTTP_USER_AGENT", "")[:300]
            bound_device.save(update_fields=["status", "label", "user_agent"])
        if not bound_device:
            other_owner = RegisteredDevice.objects.filter(binding_hash=fingerprint).exists()
            if other_owner:
                raise DomainError("DEVICE_TOKEN_CONFLICT", "This browser device token is already bound to another account. Clear the app data and try again.", 409)
            count = request.user.devices.filter(binding_hash__isnull=False).exclude(status="revoked").count()
            if count >= get_setting("max_devices"):
                raise DomainError("DEVICE_LIMIT", "You have reached the approved-device limit. Ask an administrator to remove an old device first.", 409)
            bound_device = RegisteredDevice.objects.create(
                user=request.user, label=label or "This browser", binding_hash=fingerprint, status="active",
                user_agent=request.META.get("HTTP_USER_AGENT", "")[:300],
            )
        profile.template_encrypted = encrypted_template
        profile.status = "active"
        if not profile.enrolled_at:
            profile.enrolled_at = timezone.now()
        profile.enrollment_user_agent = request.META.get("HTTP_USER_AGENT", "")[:300]
        profile.save(update_fields=["template_encrypted", "status", "enrolled_at", "enrollment_user_agent", "updated_at"])
        log(request, request.user, "face.enrolled", "Face verification enrolled and device bound",
            new={"device": bound_device.pk, "device_status": bound_device.status})
        return Response({"status": profile.status, "enrolled_at": profile.enrolled_at,
                         "device_status": bound_device.status, "device_label": bound_device.label}, status=201)


class FaceChallenge(APIView):
    """Creates a short-lived, action-bound browser camera liveness challenge."""
    def post(self, request):
        action_name = request.data.get("action")
        if action_name not in ("check-in", "check-out"):
            raise DomainError("INVALID_FACE_ACTION", "Face verification is only available for check-in or check-out.")
        actions = ["Look straight at the camera"]
        challenge = {"nonce": secrets.token_urlsafe(32), "action": action_name, "actions": actions, "expires": (timezone.now() + timedelta(minutes=2)).timestamp()}
        request.session["face_challenge"] = challenge
        return Response({"challenge_id": challenge["nonce"], "steps": actions, "expires_in_seconds": 120})


class FaceVerify(APIView):
    def post(self, request):
        challenge = request.session.get("face_challenge")
        challenge_id = request.data.get("challenge_id", "")
        if not challenge or challenge.get("nonce") != challenge_id or challenge.get("expires", 0) < timezone.now().timestamp():
            raise DomainError("FACE_CHALLENGE_EXPIRED", "Face-verification session expired. Start again.", 409)
        profile = FaceProfile.objects.filter(user=request.user, status="active").first()
        if not profile:
            raise DomainError("FACE_ENROLLMENT_REQUIRED", "Set up face verification before recording attendance.", 409)
        request.session.pop("face_challenge", None)
        action_name = challenge["action"]
        try:
            distance = face.verify(request.data.get("images", []), profile.template_encrypted)
        except DomainError as error:
            error_code = str(error.detail.get("code", "FACE_VERIFICATION_FAILED"))
            FaceVerification.objects.create(user=request.user, action=action_name, status="failed", liveness_passed=False,
                                            failure_reason=error_code[:160], challenge_nonce=challenge_id,
                                            expires_at=timezone.now() + timedelta(minutes=2))
            log(request, request.user, "face.verification_failed", error_code)
            raise
        result = FaceVerification.objects.create(user=request.user, action=action_name, status="success", liveness_passed=True,
                                                 match_distance=distance, challenge_nonce=challenge_id,
                                                 expires_at=timezone.now() + timedelta(minutes=2))
        log(request, request.user, "face.verified", action_name, new={"verification": str(result.pk), "distance": round(distance, 4)})
        return Response({"verification_id": str(result.pk), "expires_in_seconds": 120})


class CheckIn(APIView):
    def post(self, request):
        s = LocationInputSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        rec = services.check_in(request, request.user, s.validated_data)
        return Response(AttendanceRecordSerializer(rec).data, status=201)


class CheckOut(APIView):
    def post(self, request):
        s = LocationInputSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        rec = services.check_out(request, request.user, s.validated_data)
        return Response(AttendanceRecordSerializer(rec).data)


class Today(APIView):
    def get(self, request):
        now = timezone.now()
        services.finalize_expired_open_records(now)
        today = timezone.localdate(now)
        rec = AttendanceRecord.objects.filter(user=request.user, date=today).first()
        state = "not_checked_in" if not rec else ("checked_out" if rec.check_out_at else "checked_in")
        return Response({"state": state, "server_time": now,
                         "checkout_allowed_after": rules.checkout_time_for(request.user),
                         "checkout_closes_after": get_setting("checkout_closes_after"),
                         "checkin_late_after": get_setting("checkin_late_after"),
                         "checkin_closes_after": get_setting("checkin_closes_after"),
                         "checkin_open": rules.checkin_is_open(timezone.localtime(now)),
                         "is_working_day": absence.is_working_day(today),
                         "non_working_reason": absence.non_working_reason(today),
                         "record": AttendanceRecordSerializer(rec).data if rec else None})


class History(APIView):
    def get(self, request):
        month = request.query_params.get("month")
        try:
            year, month_number = (map(int, month.split("-")) if month else
                                  (timezone.localdate().year, timezone.localdate().month))
            first_day = date(year, month_number, 1)
        except (TypeError, ValueError):
            raise DomainError("INVALID_MONTH", "Month must be in YYYY-MM format.")

        qs = (AttendanceRecord.objects.filter(user=request.user, date__year=year, date__month=month_number)
              .select_related("campus"))
        qs = qs.order_by("-date")[:100]
        records = list(qs)
        if is_attendance_exempt(request.user):
            return Response({
                "records": AttendanceRecordSerializer(records, many=True).data,
                "summary": {"days_present": None, "days_absent": None},
                "not_applicable": True,
            })
        present_dates = {record.date for record in records}
        # Future dates must never be counted as absent. Approved requests are
        # evaluated against every elapsed working day, so a late approval also
        # corrects the staff member's past-month absence total automatically.
        last_day = min(date(year, month_number, monthrange(year, month_number)[1]), timezone.localdate())
        working_dates = []
        current = first_day
        while current <= last_day:
            if absence.is_working_day(current):
                working_dates.append(current)
            current += timedelta(days=1)
        excused_days = sum(
            request.user.pk in (absence.on_approved_leave(day) | absence.on_official_duty(day) | absence.on_recurring_leave(day))
            and day not in present_dates
            for day in working_dates
        )
        eligible_days = max(len(working_dates) - excused_days, 0)
        present = len(present_dates & set(working_dates))
        return Response({
            "records": AttendanceRecordSerializer(records, many=True).data,
            "summary": {"days_present": present, "days_absent": max(eligible_days - present, 0)},
        })


# ---------- Activities ----------
def _open_record(user):
    rec = AttendanceRecord.objects.filter(user=user, date=timezone.localdate()).first()
    if not rec:
        raise DomainError("NOT_CHECKED_IN", "Check in before adding activities.", 409)
    if rec.check_out_at:
        raise DomainError("ALREADY_CHECKED_OUT", "You have already checked out today.", 409)
    return rec


class TodayActivities(APIView):
    def get(self, request):
        rec = AttendanceRecord.objects.filter(user=request.user, date=timezone.localdate()).first()
        acts = rec.activities.all() if rec else []
        return Response(ActivitySerializer(acts, many=True).data)

    def post(self, request):
        rec = _open_record(request.user)
        s = ActivitySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        act = s.save(record=rec)
        log(request, request.user, "activity.created", act.title)
        return Response(ActivitySerializer(act).data, status=201)


class ActivityDetail(APIView):
    def delete(self, request, pk):
        rec = _open_record(request.user)
        deleted, _ = DailyActivity.objects.filter(pk=pk, record=rec).delete()   # own record only
        return Response(status=204 if deleted else 404)


ALLOWED_EXT = {".pdf", ".docx", ".xlsx", ".jpg", ".jpeg", ".png"}
MAX_BYTES = 5 * 1024 * 1024


class AttachmentUpload(APIView):
    parser_classes = [MultiPartParser]

    def post(self, request, pk):
        rec = _open_record(request.user)
        act = DailyActivity.objects.filter(pk=pk, record=rec).first()
        f = request.FILES.get("file")
        if not act or not f:
            raise DomainError("NOT_FOUND", "Activity or file missing.", 404)
        ext = os.path.splitext(f.name)[1].lower()
        if ext not in ALLOWED_EXT:
            raise DomainError("FILE_TYPE", "Allowed types: PDF, DOCX, XLSX, JPG, PNG.")
        if f.size > MAX_BYTES:
            raise DomainError("FILE_SIZE", "File must be 5 MB or smaller.")
        # Production: sniff magic bytes (python-magic) and scan with ClamAV before saving.
        att = ActivityAttachment.objects.create(activity=act, file=f, original_name=f.name[:200])
        log(request, request.user, "activity.attachment_added", att.original_name)
        return Response({"id": att.pk}, status=201)


class Categories(APIView):
    def get(self, request):
        # Ensure a fresh production database always has usable categories, even if
        # the optional seed command was not run during deployment.
        defaults = ["Official Assignment", "Meeting", "Field Work", "Project Development", "Research",
                    "Training", "Administrative Work", "Inspection", "Documentation",
                    "Stakeholder Engagement", "Travel", "Other"]
        for name in defaults:
            ActivityCategory.objects.get_or_create(name=name)
        return Response(CategorySerializer(ActivityCategory.objects.filter(is_active=True), many=True).data)


# ---------- Admin ----------
class AdminDashboard(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_view_all", "accounts.attendance_view_scope"]

    def get(self, request):
        today = timezone.localdate()
        services.finalize_expired_open_records()
        all_staff = scoped_staff(request.user)
        staff = attendance_staff(request.user)
        recs = AttendanceRecord.objects.filter(user__in=staff, date=today)
        total, present = all_staff.count(), recs.count()
        checked_out = recs.filter(check_out_at__isnull=False).count()
        on_duty_ids = absence.on_official_duty(today) & set(staff.values_list("id", flat=True))
        on_leave_ids = (absence.on_approved_leave(today) | absence.on_recurring_leave(today)) & set(staff.values_list("id", flat=True))
        # Approved leave/duty removes a person from absence only when they have not
        # already checked in; avoid subtracting an already-present person twice.
        present_ids = set(recs.values_list("user_id", flat=True))
        excused_absences = (on_duty_ids | on_leave_ids) - present_ids
        working_day = absence.is_working_day(today)
        return Response({
            "is_holiday": absence.is_holiday(today), "is_working_day": working_day,
            "non_working_reason": absence.non_working_reason(today),
            "total_staff": total, "present": present,
            "on_time": recs.filter(check_in_status="on_time").count(),
            "late": recs.filter(check_in_status="late").count(),
            "checked_out": checked_out, "on_site": present - checked_out,
            "absent": max(total - present - len(excused_absences), 0) if working_day and not rules.checkin_is_open(timezone.localtime()) else 0, "official_duty": len(on_duty_ids),
            "on_leave": len(on_leave_ids),
            "early_departures": recs.filter(check_out_status="early_departure").count(),
            "exceptions": recs.filter(review_status="review_required").count(),
        })


class AdminLive(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_view_all", "accounts.attendance_view_scope"]

    def get(self, request):
        services.finalize_expired_open_records()
        qs = (AttendanceRecord.objects.filter(user__in=attendance_staff(request.user),
                                              date=timezone.localdate())
              .select_related("user", "user__department", "campus").order_by("-check_in_at"))
        if dept := request.query_params.get("department"):
            qs = qs.filter(user__department_id=dept)
        if campus := request.query_params.get("campus"):
            qs = qs.filter(campus_id=campus)
        if query := request.query_params.get("q"):
            qs = qs.filter(Q(user__ippis_number__icontains=query) | Q(user__first_name__icontains=query) |
                           Q(user__last_name__icontains=query))
        if st := request.query_params.get("status"):
            qs = qs.filter(check_in_status=st)
        try:
            page = max(int(request.query_params.get("page", 1)), 1)
        except (TypeError, ValueError):
            page = 1
        page_size = 50
        total = qs.count()
        records = qs[(page - 1) * page_size:page * page_size]
        return Response({"count": total, "page": page, "page_size": page_size, "results": [{
            "id": r.pk, "name": r.user.get_full_name(), "ippis": r.user.ippis_number,
            "department": r.user.department.name if r.user.department_id else "",
            "check_in_at": r.check_in_at, "check_out_at": r.check_out_at,
            "status": r.check_in_status, "campus": r.campus.name,
            "review": r.review_status,
        } for r in records]})


class AdminLiveFilters(APIView):
    """Filter choices restricted to the same staff scope as the live board."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_view_all", "accounts.attendance_view_scope"]

    def get(self, request):
        staff = attendance_staff(request.user)
        departments = Department.objects.filter(
            pk__in=staff.exclude(department_id=None).values("department_id")
        ).prefetch_related("campuses").order_by("name")
        if request.user.has_perm("accounts.attendance_view_all"):
            campuses = Campus.objects.filter(is_active=True).order_by("name")
        else:
            campuses = Campus.objects.filter(pk__in=staff.exclude(primary_campus_id=None).values("primary_campus_id"), is_active=True).order_by("name")
        return Response({"campuses": [{"id": item.pk, "name": item.name} for item in campuses],
                         "departments": [{"id": item.pk, "name": item.name,
                                          "campus_ids": list(item.campuses.values_list("id", flat=True))}
                                         for item in departments]})


class CampusViewSet(viewsets.ModelViewSet):
    queryset = Campus.objects.prefetch_related("areas", "geofences__departments")
    serializer_class = CampusSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]
    pagination_class = None

    def perform_update(self, s):
        old = CampusSerializer(self.get_object()).data
        obj = s.save()
        log(self.request, self.request.user, "campus.updated", obj.name, previous=old, new=s.data)

    def perform_destroy(self, instance):
        expected_confirmation = f"DELETE {instance.name}"
        if self.request.data.get("confirmation") != expected_confirmation:
            raise DomainError(
                "CONFIRM_CAMPUS_DELETION",
                f'Type "{expected_confirmation}" exactly to delete this campus.',
            )
        # Deletion is intentionally limited to unused campuses. This prevents
        # accidental loss of geofencing configuration or historical attendance.
        if instance.areas.exists() or instance.geofences.exists():
            raise DomainError(
                "CAMPUS_HAS_GEOFENCING",
                "Remove this campus's areas and buildings before deleting the campus.",
            )
        if instance.primary_staff.exists() or instance.secondary_staff.exists():
            raise DomainError(
                "CAMPUS_ASSIGNED_TO_STAFF",
                "Remove this campus from assigned staff profiles before deleting it.",
            )
        if AttendanceRecord.objects.filter(campus=instance).exists():
            raise DomainError(
                "CAMPUS_HAS_ATTENDANCE",
                "A campus with attendance records cannot be deleted. Disable it instead to preserve its history.",
            )
        name = instance.name
        instance.delete()
        log(self.request, self.request.user, "campus.deleted", name)


class CampusAreaBoundaryImport(APIView):
    """Read a GIS boundary before the client creates a physical campus area."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]
    parser_classes = [MultiPartParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            raise DomainError("BOUNDARY_FILE_REQUIRED", "Choose a GeoJSON file or ZIP shapefile bundle.")
        boundary, attributes = import_boundary(upload)
        name = next((str(value).strip() for key, value in attributes.items()
                     if key.lower() in {"name", "campus_name", "campus", "site_name"} and str(value).strip()), "")
        return Response({"boundary": boundary, "suggested_name": name, "attributes": attributes})


class CampusAreaViewSet(viewsets.ModelViewSet):
    queryset = CampusArea.objects.select_related("campus").prefetch_related("geofences")
    serializer_class = CampusAreaSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]
    pagination_class = None

    def perform_create(self, s):
        obj = s.save()
        log(self.request, self.request.user, "campus_area.created", f"{obj.name} at {obj.campus.name}", new=s.data)

    def perform_update(self, s):
        old = CampusAreaSerializer(self.get_object()).data
        obj = s.save()
        log(self.request, self.request.user, "campus_area.updated", f"{obj.name} at {obj.campus.name}", previous=old, new=s.data)

    def perform_destroy(self, instance):
        if instance.geofences.exists():
            raise DomainError("CAMPUS_AREA_HAS_BUILDINGS", "Remove or move the buildings in this campus area before removing it.")
        description = f"{instance.name} at {instance.campus.name}"
        instance.delete()
        log(self.request, self.request.user, "campus_area.deleted", description)


class CampusAreaReorder(APIView):
    """Persist the administrator's display order for one campus's physical areas."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]

    def post(self, request):
        campus_id, area_ids = request.data.get("campus"), request.data.get("area_ids")
        if not isinstance(area_ids, list) or not area_ids or len(area_ids) != len(set(area_ids)):
            raise DomainError("INVALID_AREA_ORDER", "Provide each campus area once in the new order.")
        areas = list(CampusArea.objects.filter(campus_id=campus_id, pk__in=area_ids))
        if len(areas) != len(area_ids) or CampusArea.objects.filter(campus_id=campus_id).count() != len(area_ids):
            raise DomainError("INVALID_AREA_ORDER", "The area order must include every area for this campus.")
        with transaction.atomic():
            for position, area_id in enumerate(area_ids):
                CampusArea.objects.filter(pk=area_id).update(position=position)
        campus = Campus.objects.get(pk=campus_id)
        log(request, request.user, "campus_area.reordered", campus.name,
            new={"area_order": area_ids})
        return Response({"ok": True})


class GeofenceViewSet(viewsets.ModelViewSet):
    queryset = Geofence.objects.all()
    serializer_class = GeofenceSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.geofence_manage"]
    pagination_class = None

    def perform_create(self, s):
        obj = s.save()
        log(self.request, self.request.user, "geofence.created", f"{obj.name} at {obj.campus.name}", new=s.data)

    def perform_update(self, s):
        old = GeofenceSerializer(self.get_object()).data
        obj = s.save()
        log(self.request, self.request.user, "geofence.updated", f"{obj.name} at {obj.campus.name}", previous=old, new=s.data)

    def perform_destroy(self, instance):
        description = f"{instance.name} at {instance.campus.name}"
        instance.delete()
        log(self.request, self.request.user, "geofence.deleted", description)

# ---- Staff self-service: request a correction ----
class CorrectionRequest(APIView):
    def post(self, request):
        s = CorrectionSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        rec = s.validated_data["record"]
        if rec.user_id != request.user.id:
            raise DomainError("FORBIDDEN", "You can only request corrections on your own attendance.", 403)
        corr = s.save(requested_by=request.user)
        log(request, request.user, "attendance.correction_requested", f"record {rec.pk}", new=s.data)
        return Response(CorrectionSerializer(corr).data, status=201)


class MyCorrections(APIView):
    def get(self, request):
        qs = AttendanceCorrection.objects.filter(requested_by=request.user).order_by("-created_at")
        return Response(CorrectionSerializer(qs, many=True).data)


# ---- Admin: review queue ----
class CorrectionQueue(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve"]

    def get(self, request):
        qs = (AttendanceCorrection.objects.filter(status="pending", director_status="approved", requested_by__in=scoped_staff(request.user))
              .select_related("record", "requested_by").order_by("created_at"))
        return Response(CorrectionSerializer(qs, many=True).data)


class CorrectionDecide(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve"]

    def post(self, request, pk):
        corr = (AttendanceCorrection.objects.select_related("record")
                .filter(pk=pk, status="pending", director_status="approved", requested_by__in=scoped_staff(request.user)).first())
        if not corr:
            raise DomainError("NOT_FOUND", "Correction request not found or already decided.", 404)
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        old_value = getattr(corr.record, corr.field)
        if decision == "approved":
            setattr(corr.record, corr.field, corr.requested_value)
            if corr.field == "check_out_at":
                corr.record.check_out_status = "normal"
            corr.record.save()
        corr.status, corr.reviewed_by = decision, request.user
        corr.reviewed_at, corr.review_note = timezone.now(), request.data.get("note", "")[:500]
        corr.save()
        log(request, request.user, "attendance.correction_decided", decision,
            previous={"value": str(old_value)}, new={"correction": corr.pk, "decision": decision})
        return Response(CorrectionSerializer(corr).data)


# ---- Leave, official duty, holidays ----
class CancelMyRequest(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, kind, pk):
        models = {"leave": LeaveRecord, "official-duty": OfficialDuty, "recurring-leave": RecurringLeaveSchedule}
        model = models.get(kind)
        if model is None:
            raise DomainError("INVALID_REQUEST_TYPE", "Unknown request type.", 404)
        with transaction.atomic():
            rec = model.objects.select_for_update().filter(pk=pk, user=request.user).first()
            if rec is None:
                raise DomainError("NOT_FOUND", "Request not found.", 404)
            if rec.status != "pending" or rec.director_status != "pending":
                raise DomainError("CANCEL_UNAVAILABLE", "Only requests awaiting Director approval can be cancelled.", 409)
            rec.status = "cancelled"
            rec.save(update_fields=["status"])
            log(request, request.user, f"{kind}.cancelled", "Staff cancelled pending request", new={"request": rec.pk})
        return Response({"status": "cancelled"})


class MyLeave(APIView):
    def get(self, request):
        return Response(LeaveSerializer(request.user.leave_records.select_related("director_reviewed_by", "approved_by").order_by("-created_at"), many=True).data)

    def post(self, request):
        active_kind, active = absence.active_approved_absence(request.user)
        if active:
            raise DomainError(
                "ACTIVE_REQUEST_EXISTS",
                f"You have approved {active_kind} until {active.end_date:%d %b %Y}. You cannot submit another leave or official-duty request until it ends or you are recalled.",
                409,
            )
        s = LeaveSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        rec = s.save(user=request.user)
        log(request, request.user, "leave.requested", rec.kind)
        send_email(
            "Leave request awaiting your approval",
            f"{request.user.get_full_name()} has submitted a {rec.get_kind_display()} request "
            f"from {rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y}.\n\n"
            "Please review it in NASRDA Staff Attendance.",
            notification_recipients("department_request_review", request.user.department),
        )
        return Response(LeaveSerializer(rec).data, status=201)


class MyOfficialDuty(APIView):
    """Staff self-service official-duty requests; approval happens in the admin queue."""
    def get(self, request):
        return Response(OfficialDutySerializer(request.user.official_duties.select_related("director_reviewed_by", "approved_by").order_by("-created_at"), many=True).data)

    def post(self, request):
        active_kind, active = absence.active_approved_absence(request.user)
        if active:
            raise DomainError(
                "ACTIVE_REQUEST_EXISTS",
                f"You have approved {active_kind} until {active.end_date:%d %b %Y}. You cannot submit another leave or official-duty request until it ends or you are recalled.",
                409,
            )
        s = OfficialDutySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        rec = s.save(user=request.user)
        log(request, request.user, "official_duty.requested", rec.location)
        send_email(
            "Official-duty request awaiting your approval",
            f"{request.user.get_full_name()} has submitted an official-duty request at {rec.location} "
            f"from {rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y}.\n\n"
            "Please review it in NASRDA Staff Attendance.",
            notification_recipients("department_request_review", request.user.department),
        )
        return Response(OfficialDutySerializer(rec).data, status=201)


class MyRecurringLeave(APIView):
    """Staff-requested long-running part-time/recurring leave arrangement."""
    def get(self, request):
        schedules = request.user.recurring_leave_schedules.select_related("director_reviewed_by", "approved_by").order_by("-created_at")
        return Response(RecurringLeaveSerializer(schedules, many=True).data)

    def post(self, request):
        active_kind, active = absence.active_approved_absence(request.user)
        if active:
            raise DomainError(
                "ACTIVE_REQUEST_EXISTS",
                f"You have approved {active_kind} until {active.end_date:%d %b %Y}. You cannot submit another leave or official-duty request until it ends or you are recalled.",
                409,
            )
        serializer = RecurringLeaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rec = serializer.save(user=request.user)
        log(request, request.user, "recurring_leave.requested", "Part-time recurring leave schedule", new={"off_weekdays": rec.off_weekdays})
        send_email(
            "Recurring leave request awaiting your approval",
            f"{request.user.get_full_name()} has requested a recurring leave arrangement from "
            f"{rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y}. Please review it in NASRDA Staff Attendance.",
            notification_recipients("department_request_review", request.user.department),
        )
        return Response(RecurringLeaveSerializer(rec).data, status=201)


class DepartmentReviewQueue(APIView):
    """First-stage review: Directors see only pending requests from their department."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.department_request_review"]

    def get(self, request):
        if not request.user.department_id:
            return Response([])
        corrections = AttendanceCorrection.objects.filter(status="pending", director_status="pending", requested_by__department_id=request.user.department_id).select_related("requested_by")
        leave = LeaveRecord.objects.filter(status="pending", director_status="pending", user__department_id=request.user.department_id).select_related("user")
        duty = OfficialDuty.objects.filter(status="pending", director_status="pending", user__department_id=request.user.department_id).select_related("user")
        recurring_leave = RecurringLeaveSchedule.objects.filter(status="pending", director_status="pending", user__department_id=request.user.department_id).select_related("user")
        today = timezone.localdate()
        active_leave = LeaveRecord.objects.filter(status="approved", director_status="approved", user__department_id=request.user.department_id,
                                                  start_date__lte=today, end_date__gte=today, recall_return_date__isnull=True).select_related("user")
        active_duty = OfficialDuty.objects.filter(status="approved", director_status="approved", user__department_id=request.user.department_id,
                                                  start_date__lte=today, end_date__gte=today, recall_return_date__isnull=True).select_related("user")
        active_recurring_leave = RecurringLeaveSchedule.objects.filter(status="approved", director_status="approved", user__department_id=request.user.department_id,
                                                                        start_date__lte=today, end_date__gte=today, recall_return_date__isnull=True).select_related("user")
        pending_leave = [{**LeaveSerializer(x).data, "type": "leave", "staff": x.user.get_full_name(), "detail": f"{x.kind}: {x.start_date} → {x.end_date} · {x.reason}"} for x in leave]
        pending_duty = [{**OfficialDutySerializer(x).data, "type": "official-duty", "staff": x.user.get_full_name(), "detail": f"{x.location}: {x.start_date} → {x.end_date} · {x.reason}"} for x in duty]
        pending_recurring = [{**RecurringLeaveSerializer(x).data, "type": "recurring-leave", "staff": x.user.get_full_name(), "detail": f"Recurring leave ({', '.join(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][day] for day in x.off_weekdays)} off): {x.start_date} → {x.end_date} · {x.reason}"} for x in recurring_leave]
        return Response(
            [{"id": x.id, "type": "correction", "staff": x.requested_by.get_full_name(), "detail": f"{x.field} → {x.requested_value}: {x.reason}", "created_at": x.created_at} for x in corrections] +
            pending_leave + pending_duty + pending_recurring +
            [{"id": x.id, "type": "leave", "staff": x.user.get_full_name(), "detail": f"Approved leave: {x.kind} · {x.start_date} → {x.end_date}", "recallable": True, "end_date": str(x.end_date), "created_at": x.created_at} for x in active_leave] +
            [{"id": x.id, "type": "official-duty", "staff": x.user.get_full_name(), "detail": f"Approved official duty: {x.location} · {x.start_date} → {x.end_date}", "recallable": True, "end_date": str(x.end_date), "created_at": x.created_at} for x in active_duty]
            + [{"id": x.id, "type": "recurring-leave", "staff": x.user.get_full_name(), "detail": f"Approved recurring leave ({', '.join(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][day] for day in x.off_weekdays)} off): {x.start_date} → {x.end_date}", "recallable": True, "end_date": str(x.end_date), "created_at": x.created_at} for x in active_recurring_leave]
        )


class DepartmentReviewDecide(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.department_request_review"]

    def post(self, request, kind, pk):
        models = {"correction": (AttendanceCorrection, "requested_by"), "leave": (LeaveRecord, "user"), "official-duty": (OfficialDuty, "user"), "recurring-leave": (RecurringLeaveSchedule, "user")}
        if kind not in models:
            raise DomainError("INVALID", "Unknown request type.")
        model, owner = models[kind]
        item = model.objects.select_related(owner).filter(pk=pk, status="pending", director_status="pending", **{f"{owner}__department_id": request.user.department_id}).first()
        if not item:
            raise DomainError("NOT_FOUND", "Request not found or already reviewed.", 404)
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        comment = str(request.data.get("comment", "")).strip()
        if kind in {"leave", "official-duty", "recurring-leave"} and not comment:
            raise DomainError("COMMENT_REQUIRED", "Enter a comment before approving or rejecting this request.")
        item.director_status, item.director_reviewed_by, item.director_reviewed_at = decision, request.user, timezone.now()
        update_fields = ["director_status", "director_reviewed_by", "director_reviewed_at"]
        if kind in {"leave", "official-duty", "recurring-leave"}:
            item.director_comment = comment
            update_fields.append("director_comment")
        if not model.objects.filter(pk=pk, status="pending", director_status="pending").update(
            **{field: getattr(item, field) for field in update_fields}
        ):
            raise DomainError("REQUEST_CHANGED", "This request has already changed.", 409)
        log(request, request.user, f"{kind}.director_{decision}", new={"request": item.pk, **({"comment": comment} if comment else {})})
        staff = getattr(item, owner)
        if decision == "approved":
            send_email(
                f"{kind.replace('-', ' ').title()} request awaiting administrator approval",
                f"{staff.get_full_name()}'s request has been approved by the department director and is awaiting final approval.",
                notification_recipients("attendance_approve"),
            )
        else:
            send_email(
                f"Your {kind.replace('-', ' ')} request was rejected",
                f"Your department director has rejected your request." + (f" Comment: {comment}" if comment else ""),
                [staff.email],
            )
        return Response({"status": decision})


class LeaveApprovalViewSet(viewsets.ModelViewSet):
    """Admin queue: list pending, then POST .../{id}/decide/."""
    queryset = LeaveRecord.objects.select_related("user").order_by("-created_at")
    serializer_class = LeaveSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve"]
    http_method_names = ["get", "post"]
    pagination_class = None

    def get_permissions(self):
        # Directors are allowed only to view the active-recall list and perform a
        # recall; all normal final approval endpoints remain administrator-only.
        if self.action == "recall" or (self.action == "list" and self.request.query_params.get("include_active") == "true"):
            return [IsAuthenticated(), CanRecallDepartmentRequest()]
        return super().get_permissions()

    def get_queryset(self):
        recall_flow = self.action == "recall" or self.request.query_params.get("include_active") == "true"
        if recall_flow and not self.request.user.has_perm("accounts.attendance_approve"):
            qs = super().get_queryset().filter(user__department_id=self.request.user.department_id, director_status="approved")
        else:
            qs = super().get_queryset().filter(user__in=scoped_staff(self.request.user), director_status="approved")
        if self.request.query_params.get("include_active") == "true":
            today = timezone.localdate()
            qs = qs.filter(Q(status="pending") | Q(status="approved", start_date__lte=today, end_date__gte=today,
                                                   recall_return_date__isnull=True))
        elif status_value := self.request.query_params.get("status"):
            qs = qs.filter(status=status_value)
        return qs

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        rec = self.get_object()
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        comment = str(request.data.get("comment", "")).strip()
        if not comment:
            raise DomainError("COMMENT_REQUIRED", "Enter a comment before approving or rejecting this request.")
        if not type(rec).objects.filter(pk=rec.pk, status="pending", director_status="approved").update(
            status=decision, approved_by=request.user, approved_at=timezone.now(), admin_comment=comment
        ):
            raise DomainError("REQUEST_CHANGED", "This request has already changed.", 409)
        rec.refresh_from_db()
        log(request, request.user, "leave.decided", decision, new={"leave": rec.pk, "comment": comment})
        send_email(
            f"Your leave request was {decision}",
            f"Your leave request from {rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y} was {decision} by {request.user.get_full_name()}. Comment: {comment}",
            [rec.user.email],
        )
        return Response(LeaveSerializer(rec).data)

    @action(detail=True, methods=["post"])
    def recall(self, request, pk=None):
        rec = self.get_object()
        try:
            return_date = date.fromisoformat(str(request.data.get("return_date", "")))
        except ValueError:
            raise DomainError("INVALID_RECALL_DATE", "Choose a valid return-to-duty date.")
        reason = str(request.data.get("reason", "")).strip()
        today = timezone.localdate()
        if not reason:
            raise DomainError("RECALL_REASON_REQUIRED", "Provide a reason for the recall.")
        if rec.status != "approved" or rec.start_date > today or rec.end_date < today or rec.recall_return_date:
            raise DomainError("RECALL_UNAVAILABLE", "Only a currently active, approved leave request can be recalled.", 409)
        if return_date < today or return_date > rec.end_date:
            raise DomainError("INVALID_RECALL_DATE", "The return-to-duty date must be today through the request end date.")
        rec.status, rec.recalled_by, rec.recalled_at, rec.recall_return_date, rec.recall_reason = "recalled", request.user, timezone.now(), return_date, reason
        rec.save(update_fields=["status", "recalled_by", "recalled_at", "recall_return_date", "recall_reason"])
        log(request, request.user, "leave.recalled", f"{rec.user.get_full_name()} recalled from leave", new={"leave": rec.pk, "return_date": str(return_date), "reason": reason})
        return Response(LeaveSerializer(rec).data)


class OfficialDutyViewSet(viewsets.ModelViewSet):
    queryset = OfficialDuty.objects.select_related("user").order_by("-created_at")
    serializer_class = OfficialDutySerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve"]
    pagination_class = None

    def get_permissions(self):
        # Directors are allowed only to view the active-recall list and perform a
        # recall; all normal final approval endpoints remain administrator-only.
        if self.action == "recall" or (self.action == "list" and self.request.query_params.get("include_active") == "true"):
            return [IsAuthenticated(), CanRecallDepartmentRequest()]
        return super().get_permissions()

    def get_queryset(self):
        recall_flow = self.action == "recall" or self.request.query_params.get("include_active") == "true"
        if recall_flow and not self.request.user.has_perm("accounts.attendance_approve"):
            qs = super().get_queryset().filter(user__department_id=self.request.user.department_id, director_status="approved")
        else:
            qs = super().get_queryset().filter(user__in=scoped_staff(self.request.user), director_status="approved")
        if self.request.query_params.get("include_active") == "true":
            today = timezone.localdate()
            qs = qs.filter(Q(status="pending") | Q(status="approved", start_date__lte=today, end_date__gte=today,
                                                   recall_return_date__isnull=True))
        elif status_value := self.request.query_params.get("status"):
            qs = qs.filter(status=status_value)
        return qs

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        rec = self.get_object()
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        comment = str(request.data.get("comment", "")).strip()
        if not comment:
            raise DomainError("COMMENT_REQUIRED", "Enter a comment before approving or rejecting this request.")
        if not type(rec).objects.filter(pk=rec.pk, status="pending", director_status="approved").update(
            status=decision, approved_by=request.user, approved_at=timezone.now(), admin_comment=comment
        ):
            raise DomainError("REQUEST_CHANGED", "This request has already changed.", 409)
        rec.refresh_from_db()
        log(request, request.user, "official_duty.decided", decision, new={"duty": rec.pk, "comment": comment})
        send_email(
            f"Your official-duty request was {decision}",
            f"Your official-duty request from {rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y} was {decision} by {request.user.get_full_name()}. Comment: {comment}",
            [rec.user.email],
        )
        return Response(OfficialDutySerializer(rec).data)

    @action(detail=True, methods=["post"])
    def recall(self, request, pk=None):
        rec = self.get_object()
        try:
            return_date = date.fromisoformat(str(request.data.get("return_date", "")))
        except ValueError:
            raise DomainError("INVALID_RECALL_DATE", "Choose a valid return-to-duty date.")
        reason = str(request.data.get("reason", "")).strip()
        today = timezone.localdate()
        if not reason:
            raise DomainError("RECALL_REASON_REQUIRED", "Provide a reason for the recall.")
        if rec.status != "approved" or rec.start_date > today or rec.end_date < today or rec.recall_return_date:
            raise DomainError("RECALL_UNAVAILABLE", "Only a currently active, approved official-duty request can be recalled.", 409)
        if return_date < today or return_date > rec.end_date:
            raise DomainError("INVALID_RECALL_DATE", "The return-to-duty date must be today through the request end date.")
        rec.status, rec.recalled_by, rec.recalled_at, rec.recall_return_date, rec.recall_reason = "recalled", request.user, timezone.now(), return_date, reason
        rec.save(update_fields=["status", "recalled_by", "recalled_at", "recall_return_date", "recall_reason"])
        log(request, request.user, "official_duty.recalled", f"{rec.user.get_full_name()} recalled from official duty", new={"official_duty": rec.pk, "return_date": str(return_date), "reason": reason})
        return Response(OfficialDutySerializer(rec).data)


class RecurringLeaveViewSet(viewsets.ModelViewSet):
    """Administrator approval and Director-scoped recall of part-time leave schedules."""
    queryset = RecurringLeaveSchedule.objects.select_related("user").order_by("-created_at")
    serializer_class = RecurringLeaveSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve"]
    http_method_names = ["get", "post"]
    pagination_class = None

    def get_permissions(self):
        if self.action == "recall" or (self.action == "list" and self.request.query_params.get("include_active") == "true"):
            return [IsAuthenticated(), CanRecallDepartmentRequest()]
        return super().get_permissions()

    def get_queryset(self):
        recall_flow = self.action == "recall" or self.request.query_params.get("include_active") == "true"
        if recall_flow and not self.request.user.has_perm("accounts.attendance_approve"):
            qs = super().get_queryset().filter(user__department_id=self.request.user.department_id, director_status="approved")
        else:
            qs = super().get_queryset().filter(user__in=scoped_staff(self.request.user), director_status="approved")
        if self.request.query_params.get("include_active") == "true":
            # Include approved future arrangements as well: a Director/Admin may end
            # one before it begins, and the schedule becomes recalled immediately.
            qs = qs.filter(Q(status="pending") | Q(status="approved", end_date__gte=timezone.localdate(), recall_return_date__isnull=True))
        elif status_value := self.request.query_params.get("status"):
            qs = qs.filter(status=status_value)
        return qs

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        rec = self.get_object()
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected"):
            raise DomainError("INVALID", "decision must be 'approved' or 'rejected'.")
        comment = str(request.data.get("comment", "")).strip()
        if not comment:
            raise DomainError("COMMENT_REQUIRED", "Enter a comment before approving or rejecting this request.")
        if not type(rec).objects.filter(pk=rec.pk, status="pending", director_status="approved").update(
            status=decision, approved_by=request.user, approved_at=timezone.now(), admin_comment=comment
        ):
            raise DomainError("REQUEST_CHANGED", "This request has already changed.", 409)
        rec.refresh_from_db()
        log(request, request.user, "recurring_leave.decided", decision, new={"recurring_leave": rec.pk, "comment": comment})
        send_email(
            f"Your recurring leave request was {decision}",
            f"Your recurring leave arrangement from {rec.start_date:%d %b %Y} to {rec.end_date:%d %b %Y} was {decision} by {request.user.get_full_name()}. Comment: {comment}",
            [rec.user.email],
        )
        return Response(RecurringLeaveSerializer(rec).data)

    @action(detail=True, methods=["post"])
    def recall(self, request, pk=None):
        rec = self.get_object()
        try:
            return_date = date.fromisoformat(str(request.data.get("return_date", "")))
        except ValueError:
            raise DomainError("INVALID_RECALL_DATE", "Choose a valid return-to-duty date.")
        reason = str(request.data.get("reason", "")).strip()
        today = timezone.localdate()
        if not reason:
            raise DomainError("RECALL_REASON_REQUIRED", "Provide a reason for the recall.")
        if rec.status != "approved" or rec.end_date < today or rec.recall_return_date:
            raise DomainError("RECALL_UNAVAILABLE", "Only an unexpired, approved recurring leave schedule can be recalled.", 409)
        if return_date < today or return_date > rec.end_date:
            raise DomainError("INVALID_RECALL_DATE", "The return-to-duty date must be today through the schedule end date.")
        rec.status, rec.recalled_by, rec.recalled_at = "recalled", request.user, timezone.now()
        rec.recall_return_date, rec.recall_reason = return_date, reason
        rec.save(update_fields=["status", "recalled_by", "recalled_at", "recall_return_date", "recall_reason"])
        log(request, request.user, "recurring_leave.recalled", f"{rec.user.get_full_name()} recalled from recurring leave", new={"recurring_leave": rec.pk, "return_date": str(return_date), "reason": reason})
        send_email(
            "Your recurring leave arrangement was recalled",
            f"Your recurring leave arrangement has been recalled. Return to duty from {return_date:%d %b %Y}. Reason: {reason}",
            [rec.user.email],
        )
        return Response(RecurringLeaveSerializer(rec).data)


class HolidayViewSet(viewsets.ModelViewSet):
    queryset = Holiday.objects.order_by("date")
    serializer_class = HolidaySerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.settings_manage"]
    pagination_class = None


# ---- Anomaly review queue (spec §11, §41) ----
class ReviewQueue(APIView):
    """Records currently flagged review_required, for the admin to clear or confirm."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_correct", "accounts.attendance_view_all"]

    def get(self, request):
        qs = (AttendanceRecord.objects.filter(review_status="review_required", user__in=scoped_staff(request.user))
              .select_related("user", "campus").order_by("-date")[:100])
        return Response([{
            "id": r.pk, "staff": r.user.get_full_name(), "date": r.date, "campus": r.campus.name,
            "flags": r.flags,
        } for r in qs])


class ApprovalPendingCounts(APIView):
    """Small, permission-aware counts used for approval navigation badges."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_approve", "accounts.attendance_correct",
                      "accounts.attendance_view_all", "accounts.device_manage",
                      "accounts.department_request_review"]

    def get(self, request):
        counts = {"leave": 0, "official-duty": 0, "recurring-leave": 0,
                  "review": 0, "devices": 0, "department-review": 0}
        staff = scoped_staff(request.user)
        if request.user.has_perm("accounts.attendance_approve"):
            counts["leave"] = LeaveRecord.objects.filter(user__in=staff, director_status="approved", status="pending").count()
            counts["official-duty"] = OfficialDuty.objects.filter(user__in=staff, director_status="approved", status="pending").count()
            counts["recurring-leave"] = RecurringLeaveSchedule.objects.filter(user__in=staff, director_status="approved", status="pending").count()
        if request.user.has_perm("accounts.attendance_correct") or request.user.has_perm("accounts.attendance_view_all"):
            counts["review"] = AttendanceRecord.objects.filter(user__in=staff, review_status="review_required").count()
        if request.user.has_perm("accounts.device_manage"):
            counts["devices"] = DeviceRemovalRequest.objects.filter(status="pending", device__binding_hash__isnull=False).count()
        # Department reviewers see this queue only when they are not also an
        # approval administrator. Mirror the frontend tab visibility so the
        # sidebar badge never counts work hidden from the current user.
        is_approval_admin = (request.user.has_perm("accounts.attendance_approve")
                               or request.user.has_perm("accounts.attendance_correct"))
        if request.user.has_perm("accounts.department_request_review") and request.user.department_id and not is_approval_admin:
            department = request.user.department_id
            counts["department-review"] = (
                AttendanceCorrection.objects.filter(status="pending", director_status="pending", requested_by__department_id=department).count()
                + LeaveRecord.objects.filter(status="pending", director_status="pending", user__department_id=department).count()
                + OfficialDuty.objects.filter(status="pending", director_status="pending", user__department_id=department).count()
                + RecurringLeaveSchedule.objects.filter(status="pending", director_status="pending", user__department_id=department).count()
            )
        counts["total"] = sum(counts.values())
        return Response(counts)


class ReviewDecide(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.attendance_correct", "accounts.attendance_view_all"]

    def post(self, request, pk):
        rec = AttendanceRecord.objects.filter(pk=pk).first()
        if not rec:
            raise DomainError("NOT_FOUND", "Record not found.", 404)
        decision = request.data.get("decision")           # "normal" or "confirmed_issue"
        if decision not in ("normal", "confirmed_issue"):
            raise DomainError("INVALID", "decision must be 'normal' or 'confirmed_issue'.")
        rec.review_status = "normal" if decision == "normal" else "review_required"
        rec.remarks = request.data.get("note", "")[:500]
        rec.save(update_fields=["review_status", "remarks"])
        # Never auto-punish (spec §41): a "confirmed_issue" only leaves a note for HR to act on manually.
        log(request, request.user, "attendance.review_decision", decision, new={"record": pk, "decision": decision})
        return Response({"ok": True})


MIME = {"csv": "text/csv",
       "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
       "pdf": "application/pdf"}


class ReportScope(APIView):
    """Return only the organisation scope the current report user may select."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.reports_export"]

    def get(self, request):
        if request.user.has_perm("accounts.attendance_view_all"):
            departments = Department.objects.prefetch_related("campuses").order_by("name")
            return Response({
                "all_access": True,
                "campuses": list(Campus.objects.filter(is_active=True).values("id", "name")),
                "departments": [{"id": item.id, "name": item.name, "campus_ids": list(item.campuses.values_list("id", flat=True))} for item in departments],
            })
        if not request.user.has_perm("accounts.attendance_view_scope") or not request.user.department_id or not request.user.primary_campus_id:
            raise DomainError("REPORT_SCOPE", "A director must have an assigned primary campus and department to generate reports.", 403)
        return Response({
            "all_access": False,
            "campuses": [{"id": request.user.primary_campus_id, "name": request.user.primary_campus.name}],
            "departments": [{"id": request.user.department_id, "name": request.user.department.name, "campus_ids": [request.user.primary_campus_id]}],
        })


class ReportExport(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.reports_export"]

    def get(self, request):
        # `format` is reserved by Django REST Framework for renderer negotiation.
        # Use `output_format` for the downloadable file type instead.
        report, fmt = request.query_params.get("report", "daily"), request.query_params.get("output_format", "csv")
        if fmt not in MIME:
            raise DomainError("UNKNOWN_FORMAT", "format must be csv, xlsx or pdf.")
        department, campus = request.query_params.get("department"), request.query_params.get("campus")
        # A Director may export reports only for their assigned campus and department.
        # Do not trust either query parameter supplied by the browser.
        if not request.user.has_perm("accounts.attendance_view_all"):
            if not request.user.has_perm("accounts.attendance_view_scope") or not request.user.department_id or not request.user.primary_campus_id:
                raise DomainError("REPORT_SCOPE", "A director must have an assigned primary campus and department to generate reports.", 403)
            department = str(request.user.department_id)
            campus = str(request.user.primary_campus_id)

        # Resolve the friendly scope once so every export format has a clear,
        # auditable heading rather than internal IDs or ambiguous filters.
        campus_name = Campus.objects.filter(pk=campus).values_list("name", flat=True).first() if campus else None
        department_name = Department.objects.filter(pk=department).values_list("name", flat=True).first() if department else None

        if report == "monthly":
            month = request.query_params.get("month", timezone.localdate().strftime("%Y-%m"))
            y, m = month.split("-")
            rows, title = rpt.monthly_summary_rows(
                int(y), int(m), department, campus, campus_name, department_name,
            )
            filename_period = datetime.strptime(month, "%Y-%m").strftime("%b-%Y")
        elif report == "yearly":
            year = int(request.query_params.get("year", timezone.localdate().year))
            rows, title = rpt.yearly_summary_rows(year, department, campus, campus_name, department_name)
            filename_period = str(year)
        else:
            date = request.query_params.get("date", str(timezone.localdate()))
            builder = rpt.REPORT_BUILDERS.get(report)
            if not builder:
                raise DomainError("UNKNOWN_REPORT", "Unknown report type.")
            rows, title = builder(date, department, campus, campus_name, department_name)
            filename_period = datetime.strptime(date, "%Y-%m-%d").strftime("%d-%b-%Y")

        body = {"csv": rpt.to_csv, "xlsx": lambda r: rpt.to_xlsx(r, title),
               "pdf": lambda r: rpt.to_pdf(r, title, request.user.get_full_name())}[fmt](rows)
        log(request, request.user, "reports.exported", f"{report}.{fmt}")
        resp = HttpResponse(body, content_type=MIME[fmt])
        def filename_part(value):
            import re
            return re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-")
        report_name = {"monthly": "monthly-attendance-summary", "yearly": "yearly-attendance-summary", "daily": "daily-attendance"}.get(report, report)
        filename = f"{report_name}-{filename_part(campus_name or 'All-Campuses')}-{filename_part(department_name or 'All-Departments')}-{filename_period}.{fmt}"
        resp["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp
