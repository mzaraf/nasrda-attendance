"""Safe, small GIS boundary import helpers for campus setup."""
import io
import json
import zipfile

from apps.core.errors import DomainError


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_BYTES = 30 * 1024 * 1024


def _ring_area(ring):
    return abs(sum(
        ring[index][0] * ring[(index + 1) % len(ring)][1]
        - ring[(index + 1) % len(ring)][0] * ring[index][1]
        for index in range(len(ring))
    ))


def _boundary_from_geometry(geometry):
    if not isinstance(geometry, dict):
        raise DomainError("BOUNDARY_INVALID", "The uploaded file does not contain a boundary geometry.")
    kind, coordinates = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        rings = coordinates[:1] if isinstance(coordinates, list) else []
    elif kind == "MultiPolygon":
        rings = [polygon[0] for polygon in coordinates if isinstance(polygon, list) and polygon]
    else:
        raise DomainError("BOUNDARY_TYPE", "Upload a Polygon or MultiPolygon boundary.")
    if not rings:
        raise DomainError("BOUNDARY_INVALID", "The uploaded boundary has no polygon points.")
    ring = max(rings, key=_ring_area)
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) < 3:
        raise DomainError("BOUNDARY_INVALID", "The uploaded boundary needs at least three points.")
    boundary = []
    for point in ring:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise DomainError("BOUNDARY_INVALID", "The uploaded boundary contains an invalid point.")
        longitude, latitude = point[0], point[1]
        if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
            raise DomainError("BOUNDARY_INVALID", "The uploaded boundary contains a non-numeric point.")
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise DomainError("BOUNDARY_CRS", "Boundary coordinates must use latitude/longitude (WGS84).")
        boundary.append([latitude, longitude])
    return boundary


def _feature(geojson):
    if geojson.get("type") == "FeatureCollection":
        features = geojson.get("features", [])
        if not features:
            raise DomainError("BOUNDARY_INVALID", "The GeoJSON file contains no features.")
        return next((item for item in features if item.get("geometry")), None)
    if geojson.get("type") == "Feature":
        return geojson
    return {"geometry": geojson, "properties": {}}


def import_geojson(raw):
    try:
        item = _feature(json.loads(raw.decode("utf-8-sig")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DomainError("BOUNDARY_FILE_INVALID", "Upload valid GeoJSON or a ZIP shapefile bundle.")
    if not item:
        raise DomainError("BOUNDARY_INVALID", "The GeoJSON file contains no boundary.")
    return _boundary_from_geometry(item.get("geometry")), item.get("properties") or {}


def import_shapefile(raw):
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        members = [info for info in archive.infolist() if not info.is_dir()]
        if sum(info.file_size for info in members) > MAX_ARCHIVE_BYTES:
            raise DomainError("BOUNDARY_FILE_TOO_LARGE", "The uncompressed shapefile bundle is too large.")
        by_extension = {}
        for info in members:
            extension = info.filename.rsplit(".", 1)[-1].lower() if "." in info.filename else ""
            if extension in {"shp", "shx", "dbf", "prj"}:
                by_extension.setdefault(extension, info)
        if "shp" not in by_extension:
            raise DomainError("SHAPEFILE_INCOMPLETE", "The ZIP must include a .shp boundary file.")
        import shapefile
        # The SHX index speeds up random access but is not needed to read a
        # small boundary sequentially. Accept archives that contain only SHP.
        reader_args = {"shp": io.BytesIO(archive.read(by_extension["shp"]))}
        if "shx" in by_extension:
            reader_args["shx"] = io.BytesIO(archive.read(by_extension["shx"]))
        if "dbf" in by_extension:
            reader_args["dbf"] = io.BytesIO(archive.read(by_extension["dbf"]))
        reader = shapefile.Reader(**reader_args)
        if "dbf" in by_extension:
            shape_record = next((record for record in reader.iterShapeRecords() if record.shape.points), None)
            shape = shape_record.shape if shape_record else None
            attributes = shape_record.record.as_dict() if shape_record else {}
        else:
            shape = next((item for item in reader.iterShapes() if item.points), None)
            attributes = {}
        if not shape:
            raise DomainError("BOUNDARY_INVALID", "The shapefile contains no boundary.")
        geometry = shape.__geo_interface__
        if "prj" in by_extension:
            try:
                from pyproj import CRS, Transformer
                source = CRS.from_wkt(archive.read(by_extension["prj"]).decode("utf-8", "ignore"))
                transformer = Transformer.from_crs(source, "EPSG:4326", always_xy=True)
                def transform(coords):
                    return [list(transformer.transform(point[0], point[1])) for point in coords]
                if geometry["type"] == "Polygon": geometry["coordinates"] = [transform(ring) for ring in geometry["coordinates"]]
                elif geometry["type"] == "MultiPolygon": geometry["coordinates"] = [[transform(ring) for ring in polygon] for polygon in geometry["coordinates"]]
            except Exception:
                raise DomainError("BOUNDARY_CRS", "The shapefile coordinate system could not be converted to WGS84.")
        return _boundary_from_geometry(geometry), attributes
    except DomainError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError):
        raise DomainError("BOUNDARY_FILE_INVALID", "Upload a valid ZIP shapefile bundle.")


def import_boundary(upload):
    if upload.size > MAX_UPLOAD_BYTES:
        raise DomainError("BOUNDARY_FILE_TOO_LARGE", "The boundary upload must be 10 MB or smaller.")
    raw = upload.read()
    if upload.name.lower().endswith((".geojson", ".json")):
        return import_geojson(raw)
    if upload.name.lower().endswith(".zip"):
        return import_shapefile(raw)
    raise DomainError("BOUNDARY_FILE_TYPE", "Upload GeoJSON or a ZIP containing a .shp shapefile (with .shx, .dbf, and .prj optional).")
