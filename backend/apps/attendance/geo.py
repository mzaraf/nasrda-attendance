import math
from apps.org.geometry import point_in_polygon
from apps.core.models import get_setting


def haversine_m(lat1, lng1, lat2, lng2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi, dlmb = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def inside_geofence(gf, lat, lng, centre):
    """Returns (is_inside, distance_to_centre_m)."""
    if gf.kind == "circle":
        if centre[0] is None or centre[1] is None:
            return False, None
        dist = haversine_m(lat, lng, *centre)
        return dist <= gf.radius_m, dist
    return point_in_polygon(lat, lng, gf.polygon), None


def resolve_campus(user, lat, lng):
    """Resolve attendance location according to the configured area/building rule."""
    from apps.org.models import Campus, Geofence
    if not user.department_id:
        return None, None, None
    campuses = Campus.objects.filter(id__in=user.allowed_campus_ids(), is_active=True) \
                             .prefetch_related("areas", "geofences__departments")
    for campus in campuses:
        # A campus can have several separate physical areas. Being inside a
        # building alone is never sufficient: the location must also be in one
        # of the campus's active area boundaries.
        matching_area_ids = {area.id for area in campus.areas.all()
                             if area.is_active and point_in_polygon(lat, lng, area.boundary)}
        if not matching_area_ids:
            continue
        if get_setting("attendance_location_scope") == "area":
            # Area access honours the staff member's campus policy but does not
            # require membership of a department building geofence.
            return campus, None, None
        for gf in campus.geofences.all():
            if (not gf.is_active or gf.campus_area_id not in matching_area_ids or
                    not gf.departments.filter(pk=user.department_id).exists()):
                continue
            ok, dist = inside_geofence(gf, lat, lng, (campus.latitude, campus.longitude))
            if ok:
                return campus, gf, dist
    return None, None, None
