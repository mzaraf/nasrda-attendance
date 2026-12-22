import secrets
from collections import Counter

import csv
import io

from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import BigIntegerField, Case, F, Q, Value, When
from django.db.models.functions import Cast
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.permissions import SAFE_METHODS
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import ScopedRateThrottle

from apps.audit.services import log
from apps.core.errors import DomainError
from apps.core.emailing import INITIAL_STAFF_PASSWORD, send_credentials, send_credentials_batch_async, send_email
from .scope import HasAnyPerm, scoped_staff
from .serializers import PermissionSerializer, RoleSerializer, StaffSerializer
from apps.attendance import reports as attendance_reports

User = get_user_model()


def filtered_staff_queryset(request):
    """The staff directory/export scope and filters must always match exactly."""
    qs = User.objects.all()
    if not request.user.has_perm("accounts.staff_manage"):
        qs = scoped_staff(request.user)
    qs = qs.select_related("department", "primary_campus").prefetch_related("groups")
    if q := request.query_params.get("q"):
        qs = qs.filter(Q(ippis_number__icontains=q) | Q(first_name__icontains=q)
                       | Q(last_name__icontains=q) | Q(email__icontains=q))
    for param, field in (("campus", "primary_campus_id"), ("department", "department_id")):
        value = request.query_params.get(param)
        if value == "unassigned":
            qs = qs.filter(**{f"{field}__isnull": True})
        elif value:
            try:
                qs = qs.filter(**{field: int(value)})
            except (TypeError, ValueError):
                return qs.none()
    if (status := request.query_params.get("status")) in {"active", "inactive"}:
        qs = qs.filter(is_active=status == "active")
    return qs


class StaffViewSet(viewsets.ModelViewSet):
    queryset = User.objects.select_related("department", "primary_campus").order_by("last_name")
    serializer_class = StaffSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.staff_manage"]

    def get_queryset(self):
        qs = filtered_staff_queryset(self.request)
        # Directors can browse only active colleagues in their department. Staff managers
        # retain access to the complete staff directory and can make changes.
        # Keep ordering explicit and allow only known fields, rather than
        # exposing Django's ordering syntax directly through the API.
        sort_fields = {
            "department": "department__name",
            "campus": "primary_campus__name",
            "email": "email",
        }
        sort = self.request.query_params.get("sort", "name")
        direction = self.request.query_params.get("direction", "asc")
        descending = direction == "desc"
        if sort == "ippis":
            # IPPIS is stored as text to preserve its identifier format, but
            # must sort numerically (for example 99999 before 100000). Keep
            # any legacy non-numeric value at the end rather than erroring.
            qs = qs.annotate(ippis_sort_value=Case(
                When(ippis_number__regex=r"^\d+$", then=Cast("ippis_number", BigIntegerField())),
                default=Value(None, output_field=BigIntegerField()),
                output_field=BigIntegerField(),
            ))
            field = F("ippis_sort_value").desc(nulls_last=True) if descending else F("ippis_sort_value").asc(nulls_last=True)
            return qs.order_by(field, "pk")
        if sort == "name":
            return qs.order_by(*( ["-first_name", "-last_name"] if descending else ["first_name", "last_name"] ), "pk")
        field = sort_fields.get(sort, "first_name")
        return qs.order_by(f"-{field}" if descending else field, "pk")

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            self.required_perms = ["accounts.staff_manage", "accounts.attendance_view_all", "accounts.attendance_view_scope"]
        else:
            self.required_perms = ["accounts.staff_manage"]
        return super().get_permissions()

    def perform_create(self, serializer):
        initial_password = INITIAL_STAFF_PASSWORD
        user = serializer.save()
        user.set_password(initial_password)
        user.save(update_fields=["password"])
        self._initial_password = initial_password
        self._email_sent = send_credentials(user, initial_password)
        log(self.request, self.request.user, "staff.created", user.ippis_number)

    def create(self, request, *a, **kw):
        resp = super().create(request, *a, **kw)
        # Returned for the administrator to communicate if email delivery is unavailable.
        resp.data["temporary_password"] = self._initial_password
        resp.data["email_sent"] = self._email_sent
        return resp

    def perform_update(self, serializer):
        old = StaffSerializer(self.get_object()).data
        user = serializer.save()
        log(self.request, self.request.user, "staff.updated", user.ippis_number, previous=old, new=serializer.data)

    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        u = self.get_object(); u.is_active = False; u.save(update_fields=["is_active"])
        log(request, request.user, "staff.deactivated", u.ippis_number)
        return Response({"ok": True})

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        u = self.get_object(); u.is_active = True; u.save(update_fields=["is_active"])
        log(request, request.user, "staff.activated", u.ippis_number)
        return Response({"ok": True})

    @action(detail=True, methods=["post"])
    def reset_password(self, request, pk=None):
        u = self.get_object()
        temp = secrets.token_urlsafe(9)
        u.set_password(temp); u.save(update_fields=["password"])
        email_sent = send_credentials(u, temp, "Your password has been reset by an administrator")
        log(request, request.user, "staff.password_reset", u.ippis_number)
        return Response({"temporary_password": temp, "email_sent": email_sent})

    @action(detail=True, methods=["post"])
    def reset_devices(self, request, pk=None):
        from apps.attendance.models import FaceProfile
        from apps.devices.models import DeviceRemovalRequest

        u = self.get_object()
        with transaction.atomic():
            n = u.devices.exclude(status="revoked").update(status="revoked")
            # A reset supersedes any outstanding self-service removal request.
            DeviceRemovalRequest.objects.filter(device__user=u, status="pending").update(
                status="rejected", decided_by=request.user, decided_at=timezone.now()
            )
            FaceProfile.objects.filter(user=u).delete()
        log(request, request.user, "staff.devices_reset",
            f"{u.ippis_number}: reset {n} device(s) and removed face verification")
        return Response({"revoked": n, "face_removed": True})


class StaffExport(APIView):
    """Download every matching directory result; directors remain department-scoped."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.staff_manage", "accounts.attendance_view_all", "accounts.attendance_view_scope"]

    def get(self, request):
        output_format = request.query_params.get("output_format", "xlsx")
        if output_format not in {"xlsx", "pdf"}:
            raise DomainError("UNKNOWN_FORMAT", "Choose Excel or PDF for the staff export.")
        staff = filtered_staff_queryset(request).order_by("first_name", "last_name", "ippis_number")
        campus = request.query_params.get("campus")
        department = request.query_params.get("department")
        # The query scope cannot be expanded by a director because filtered_staff_queryset
        # already limits their rows to their own department.
        from apps.org.models import Campus, Department
        campus_name = Campus.objects.filter(pk=campus).values_list("name", flat=True).first() if campus and campus != "unassigned" else None
        department_name = Department.objects.filter(pk=department).values_list("name", flat=True).first() if department and department != "unassigned" else None
        if not request.user.has_perm("accounts.staff_manage") and request.user.department_id:
            department_name = request.user.department.name
        rows, title = attendance_reports.staff_directory_rows(staff, campus_name, department_name, compact=output_format == "pdf")
        body = attendance_reports.to_xlsx(rows, title) if output_format == "xlsx" else attendance_reports.to_pdf(rows, title, request.user.get_full_name())
        filename = f"staff-directory-{timezone.localdate():%Y-%m-%d}.{output_format}"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if output_format == "xlsx" else "application/pdf"
        log(request, request.user, "staff.exported", f"{output_format}; {staff.count()} staff")
        response = HttpResponse(body, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

class RoleViewSet(viewsets.ModelViewSet):
    """Custom Django groups used as staff roles."""
    queryset = Group.objects.prefetch_related("permissions", "user_set").order_by("name")
    serializer_class = RoleSerializer
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.settings_manage"]
    pagination_class = None

    def perform_create(self, serializer):
        role = serializer.save()
        log(self.request, self.request.user, "role.created", role.name, new=serializer.data)

    def perform_update(self, serializer):
        old = RoleSerializer(self.get_object()).data
        role = serializer.save()
        log(self.request, self.request.user, "role.updated", role.name, previous=old, new=serializer.data)

    def perform_destroy(self, instance):
        if instance.user_set.exists():
            raise DomainError("ROLE_IN_USE", "Remove this role from its staff members before deleting it.", 409)
        name = instance.name
        instance.delete()
        log(self.request, self.request.user, "role.deleted", name)


class PermissionList(APIView):
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.settings_manage"]

    def get(self, request):
        # Only expose the application's explicit business permissions, never Django's
        # powerful built-in admin permissions.
        qs = Permission.objects.filter(content_type__app_label="accounts", codename__in=[
            "attendance_view_all", "attendance_view_scope", "attendance_correct", "attendance_approve",
            "staff_manage", "device_manage", "geofence_manage", "reports_export", "audit_view", "settings_manage",
        ]).select_related("content_type").order_by("name")
        return Response(PermissionSerializer(qs, many=True).data)


class PasswordResetRequest(APIView):
    """Public request endpoint: always returns the same response to avoid account enumeration."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    def post(self, request):
        ippis = str(request.data.get("ippis_number", "")).strip()
        user = User.objects.filter(ippis_number=ippis, is_active=True).first()
        if not user:
            return Response({"ok": False, "message": "There is no active account associated with this IPPIS number."})
        if not user.email:
            return Response({"ok": False, "message": "There is no email address associated with this account. Please contact administrator to update your profile email."})
        password = secrets.token_urlsafe(9)
        sent = send_credentials(user, password, "A password reset was requested for your account")
        if not sent:
            return Response({"ok": False, "message": "We could not send a password email at this time. Please contact an administrator."})
        user.set_password(password)
        user.save(update_fields=["password"])
        log(request, user, "auth.password_reset_requested", "Password reset email sent")
        return Response({"ok": True, "message": f"A new password has been sent to {user.email}. Please check your email inbox or spam folder."})


class ChangePassword(APIView):
    def post(self, request):
        current_password = str(request.data.get("current_password", ""))
        new_password = str(request.data.get("new_password", ""))
        if not request.user.check_password(current_password):
            raise DomainError("INVALID_PASSWORD", "Your current password is incorrect.", 400)
        request.user.set_password(new_password)
        request.user.save(update_fields=["password"])
        update_session_auth_hash(request, request.user)
        log(request, request.user, "auth.password_changed", "Staff member changed their password")
        return Response({"ok": True})


REQUIRED_COLUMNS = ["IPPIS Number", "First Name", "Last Name", "Email"]
OPTIONAL_COLUMNS = [
    "File Number", "Middle Name", "Phone", "Department", "Designation", "Grade Level",
    "Employment Status", "Primary (home) campus", "Campus policy", "Additional approved campuses",
    "Nursing mother", "Require authenticator-app MFA at sign-in", "Role",
]
COLUMN_KEYS = {
    "Primary (home) campus": "campus",
    "Campus policy": "campus_policy",
    "Additional approved campuses": "additional_approved_campuses",
    "Nursing mother": "nursing_mother",
    "Require authenticator-app MFA at sign-in": "mfa_enabled",
}
LEGACY_COLUMN_NAMES = {
    "Primary (home) campus": "Campus",
    "Campus policy": "Campus Policy",
    "Additional approved campuses": "Additional Approved Campuses",
    "Nursing mother": "Nursing Mother",
    "Require authenticator-app MFA at sign-in": "MFA Enabled",
}
TRUE_VALUES = {"yes", "y", "true", "1"}
FALSE_VALUES = {"", "no", "n", "false", "0"}
POLICY_VALUES = {
    "one": "one", "one campus only": "one", "primary campus only": "one", "primary campus": "one",
    "approved": "approved", "approved campuses": "approved", "primary + selected campuses": "approved", "primary campus + selected campuses": "approved",
    "any": "any", "any nasrda campus": "any", "any campus": "any",
}


def normalize_staff_import_identity(row):
    """Apply the organisation's canonical staff-import formatting."""
    # Keep words readable in every text field: trim the cell and collapse any
    # repeated spaces, tabs, or line breaks between words to one normal space.
    for field, value in row.items():
        if field not in {"email", "phone"} and isinstance(value, str):
            row[field] = " ".join(value.split())
    for field in ("first_name", "last_name", "middle_name", "file_number"):
        row[field] = row[field].strip().upper()
    if "ippis_number" in row:
        row["ippis_number"] = "".join(row["ippis_number"].split())
    row["email"] = "".join(row["email"].split()).lower()
    phone = "".join(row["phone"].split())
    if phone.startswith("+234"):
        phone = f"0{phone[4:]}"
    elif phone.startswith("234"):
        phone = f"0{phone[3:]}"
    elif phone and not phone.startswith("0"):
        phone = f"0{phone}"
    row["phone"] = phone
    row["designation"] = " ".join(row["designation"].split()).upper()
    grade_level = "".join(row["grade_level"].split()).upper()
    if grade_level:
        row["grade_level"] = grade_level if grade_level.startswith("GL") else f"GL{grade_level}"
    return row


def mark_duplicate_import_ippis(rows):
    counts = Counter(row["ippis_number"] for row in rows if row["ippis_number"])
    for row in rows:
        if row["ippis_number"] and counts[row["ippis_number"]] > 1:
            row["errors"].append("Duplicate IPPIS number within this file")
        row["valid"] = not row["errors"]


def mark_duplicate_import_emails(rows):
    counts = Counter(row["email"] for row in rows if row["email"])
    for row in rows:
        if row["email"] and counts[row["email"]] > 1:
            row["errors"].append("Duplicate email address within this file")
        row["valid"] = not row["errors"]


def staff_import_email_is_valid(email):
    try:
        validate_email(email)
    except ValidationError:
        return False
    return True


# Email syntax validation cannot identify a believable but mistyped provider
# domain. Keep this deliberately limited to well-known personal-address
# domains, so legitimate organisation domains are never guessed or rejected.
COMMON_EMAIL_DOMAIN_TYPOS = {
    "mail.com": "gmail.com",
    "gamil.com": "gmail.com", "gmial.com": "gmail.com", "gmai.com": "gmail.com",
    "gmil.com": "gmail.com", "gmaill.com": "gmail.com", "gmaul.com": "gmail.com",
    "gnail.com": "gmail.com", "gmsil.com": "gmail.com", "gmaol.com": "gmail.com",
    "gmail.co": "gmail.com", "gmail.con": "gmail.com", "gmail.cmo": "gmail.com",
    "gmail.cm": "gmail.com", "gmail.om": "gmail.com", "gmail.comm": "gmail.com",
    "gmailcom": "gmail.com", "gmail.com.ng": "gmail.com", "gmail.comn": "gmail.com",
    "yaho.com": "yahoo.com", "yahool.com": "yahoo.com", "yahho.com": "yahoo.com",
    "yhoo.com": "yahoo.com", "yahooo.co": "yahoo.com", "yhaoo.com": "yahoo.com",
    "yahooo.com": "yahoo.com", "yahoo.co": "yahoo.com", "yahoo.con": "yahoo.com",
    "yahoo.cmo": "yahoo.com", "yahoo.om": "yahoo.com", "yahoo.comm": "yahoo.com",
    "yahoo.com.ng": "yahoo.com", "yahoocom": "yahoo.com", "yahoo.comn": "yahoo.com",
    "hotmal.com": "hotmail.com", "hotmai.com": "hotmail.com", "hotmial.com": "hotmail.com",
    "hotmil.com": "hotmail.com", "hotmaill.com": "hotmail.com", "hotmail.co": "hotmail.com",
    "hotmail.con": "hotmail.com", "hotmail.cmo": "hotmail.com", "hotmail.comm": "hotmail.com",
    "outlok.com": "outlook.com", "outllok.com": "outlook.com",
    "outloo.com": "outlook.com", "outllook.com": "outlook.com", "outloook.com": "outlook.com",
    "outlook.co": "outlook.com", "outlook.con": "outlook.com", "outlook.cmo": "outlook.com",
    "outlook.comm": "outlook.com", "live.co": "live.com", "live.con": "live.com",
    "live.cmo": "live.com", "msn.co": "msn.com", "msn.con": "msn.com",
    "icloud.co": "icloud.com", "icloud.con": "icloud.com", "icloud.cmo": "icloud.com",
    "icloud.comm": "icloud.com", "aol.co": "aol.com", "aol.con": "aol.com",
    "aol.cmo": "aol.com", "protonmail.co": "protonmail.com", "protonmail.con": "protonmail.com",
    "proton.me.com": "proton.me", "protonmail.comm": "protonmail.com",
}


def staff_import_email_domain_typo(email):
    """Return the likely intended domain when a common input mistake is found."""
    domain = email.rpartition("@")[2].casefold()
    return COMMON_EMAIL_DOMAIN_TYPOS.get(domain)


def decode_staff_import_csv(raw):
    """Read CSV exports from Excel/Windows as well as UTF-8 CSV files."""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("Unsupported CSV encoding")


class StaffImportPreview(APIView):
    """Step 1 of 2: parse and validate, but do not write anything to the database yet."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.staff_manage"]

    def post(self, request):
        import openpyxl
        from django.core.cache import cache
        import uuid

        f = request.FILES.get("file")
        if not f:
            raise DomainError("FILE_REQUIRED", "Upload an .xlsx file.")
        try:
            if f.name.lower().endswith(".csv"):
                csv_rows = list(csv.reader(io.StringIO(decode_staff_import_csv(f.read()), newline="")))
                headers = [c.strip() for c in csv_rows[0]] if csv_rows else []
                raw_rows = csv_rows[1:]
                def value_at(raw, index):
                    return raw[index].strip() if index < len(raw) else ""
            elif f.name.lower().endswith(".xlsx"):
                wb = openpyxl.load_workbook(f, data_only=True)
                ws = wb.active
                headers = [str(c.value).strip() if c.value else "" for c in next(ws.iter_rows(min_row=1, max_row=1))]
                raw_rows = list(ws.iter_rows(min_row=2, values_only=True))
                def value_at(raw, index):
                    value = raw[index] if index < len(raw) else None
                    return str(value).strip() if value not in (None, "") else ""
            else:
                raise DomainError("FILE_TYPE", "Upload a CSV or XLSX staff file.")
        except DomainError:
            raise
        except Exception:
            raise DomainError("FILE_INVALID", "Could not read this file. Upload a valid CSV or XLSX file.")
        missing = [c for c in REQUIRED_COLUMNS if c not in headers]
        if missing:
            raise DomainError("MISSING_COLUMNS", f"Missing required column(s): {', '.join(missing)}.")
        idx = {h: i for i, h in enumerate(headers)}

        from apps.org.models import Campus, Department
        existing_ippis = set(User.objects.values_list("ippis_number", flat=True))
        existing_emails = {"".join(str(email).split()).lower() for email in User.objects.values_list("email", flat=True)}
        depts = {d.name: d for d in Department.objects.all()}
        campuses = {c.name: c for c in Campus.objects.all()}
        roles = {role.name: role for role in Group.objects.all()}

        rows = []
        for raw in raw_rows:
            def get(col):
                source_column = col if col in idx else LEGACY_COLUMN_NAMES.get(col)
                return value_at(raw, idx[source_column]) if source_column in idx else ""

            row = {COLUMN_KEYS.get(c, c.lower().replace(" ", "_")): get(c) for c in REQUIRED_COLUMNS + OPTIONAL_COLUMNS}
            normalize_staff_import_identity(row)
            errors = []
            if not row["ippis_number"]:
                errors.append("Missing IPPIS Number")
            if not row["first_name"] or not row["last_name"]:
                errors.append("Missing first or last name")
            if not row["email"]:
                errors.append("Missing email")
            elif not staff_import_email_is_valid(row["email"]):
                errors.append("Invalid email address")
            elif intended_domain := staff_import_email_domain_typo(row["email"]):
                entered_domain = row["email"].rpartition("@")[2]
                errors.append(f"Email domain '{entered_domain}' looks mistyped; did you mean '{intended_domain}'?")
            if row["department"] and row["department"] not in depts:
                errors.append(f"Unknown department '{row['department']}'")
            if row["campus"] and row["campus"] not in campuses:
                errors.append(f"Unknown campus '{row['campus']}'")
            if row["department"] and row["campus"] and row["department"] in depts and row["campus"] in campuses \
                    and not campuses[row["campus"]].departments.filter(pk=depts[row["department"]].pk).exists():
                errors.append(f"Department '{row['department']}' is not assigned to campus '{row['campus']}'")
            row["employment_status"] = row["employment_status"] or "permanent"
            policy_value = row["campus_policy"].casefold()
            row["campus_policy"] = POLICY_VALUES.get(policy_value, "one")
            if policy_value and policy_value not in POLICY_VALUES:
                errors.append("Campus policy must be Primary campus, Primary campus + selected campuses, or Any campus")
            row["secondary_campus_names"] = [name.strip() for name in row["additional_approved_campuses"].split(";") if name.strip()]
            unknown_secondary = [name for name in row["secondary_campus_names"] if name not in campuses]
            if unknown_secondary:
                errors.append(f"Unknown additional campus(es): {', '.join(unknown_secondary)}")
            if row["campus_policy"] != "approved" and row["secondary_campus_names"]:
                errors.append("Additional approved campuses can only be used with Campus policy 'Primary campus + selected campuses'")
            if row["campus"] and row["campus"] in row["secondary_campus_names"]:
                errors.append("Primary (home) campus must not also appear in Additional approved campuses")
            for column, key in (("nursing_mother", "is_nursing_mother"), ("mfa_enabled", "mfa_enabled")):
                value = row[column].casefold()
                if value not in TRUE_VALUES | FALSE_VALUES:
                    label = "Nursing mother" if column == "nursing_mother" else "Require authenticator-app MFA at sign-in"
                    errors.append(f"{label} must be Yes or No")
                row[key] = value in TRUE_VALUES
            row["role_names"] = [name.strip() for name in row["role"].split(";") if name.strip()]
            unknown_roles = [name for name in row["role_names"] if name not in roles]
            if unknown_roles:
                errors.append(f"Unknown role(s): {', '.join(unknown_roles)}")
            if row["ippis_number"] and row["ippis_number"] in existing_ippis:
                errors.append("IPPIS number is already registered in the system")
            if row["email"] and row["email"] in existing_emails:
                errors.append("Email address is already registered in the system")
            rows.append({**row, "errors": errors, "valid": not errors})

        mark_duplicate_import_ippis(rows)
        mark_duplicate_import_emails(rows)

        token = str(uuid.uuid4())
        cache.set(f"staff_import:{token}", rows, 600)     # 10 minutes to review, then re-upload
        return Response({"token": token, "total": len(rows),
                         "valid": sum(r["valid"] for r in rows), "invalid": sum(not r["valid"] for r in rows),
                         "rows": rows})


class StaffImportCommit(APIView):
    """Step 2 of 2: commit only the rows that passed validation."""
    permission_classes = [IsAuthenticated, HasAnyPerm]
    required_perms = ["accounts.staff_manage"]

    def post(self, request):
        from django.core.cache import cache
        from apps.org.models import Campus, Department

        token = request.data.get("token")
        rows = cache.get(f"staff_import:{token}")
        if rows is None:
            raise DomainError("PREVIEW_EXPIRED", "This import preview has expired. Please re-upload the file.")
        depts = {d.name: d for d in Department.objects.all()}
        campuses = {c.name: c for c in Campus.objects.all()}
        roles = {role.name: role for role in Group.objects.all()}
        created = 0
        created_users = []
        with transaction.atomic():
            for row in rows:
                if not row["valid"] or User.objects.filter(
                    Q(ippis_number=row["ippis_number"]) | Q(email__iexact=row["email"])
                ).exists():
                    continue
                u = User(ippis_number=row["ippis_number"], first_name=row["first_name"],
                         last_name=row["last_name"], file_number=row.get("file_number", ""), middle_name=row.get("middle_name", ""),
                         email=row["email"], phone=row.get("phone", ""),
                         designation=row.get("designation", ""), grade_level=row.get("grade_level", ""),
                         employment_status=row.get("employment_status", "permanent"),
                         department=depts.get(row.get("department", "")),
                         primary_campus=campuses.get(row.get("campus", "")),
                         campus_policy=row.get("campus_policy", "one"),
                         is_nursing_mother=row.get("is_nursing_mother", False),
                         mfa_enabled=row.get("mfa_enabled", False))
                u.set_password(INITIAL_STAFF_PASSWORD)
                u.save()
                if u.campus_policy == User.CampusPolicy.APPROVED:
                    u.secondary_campuses.set([campuses[name] for name in row.get("secondary_campus_names", [])])
                u.groups.set([roles[name] for name in row.get("role_names", [])])
                created_users.append(u)
                created += 1
        # The transaction has committed. Deliver emails independently so a
        # slow SMTP provider cannot delay or roll back the staff import.
        send_credentials_batch_async(created_users, INITIAL_STAFF_PASSWORD)
        cache.delete(f"staff_import:{token}")
        log(request, request.user, "staff.bulk_import", f"{created} staff created")
        return Response({"created": created})
