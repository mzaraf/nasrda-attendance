import io
import json
import zipfile

import shapefile
from django.test import SimpleTestCase

from .boundary_import import import_geojson, import_shapefile


class BoundaryImportTests(SimpleTestCase):
    def test_geojson_converts_longitude_latitude_to_existing_boundary_format(self):
        raw = json.dumps({
            "type": "Feature",
            "properties": {"name": "NCRS Jos"},
            "geometry": {"type": "Polygon", "coordinates": [[[7.0, 9.0], [7.1, 9.0], [7.1, 9.1], [7.0, 9.0]]]},
        }).encode()

        boundary, attributes = import_geojson(raw)

        self.assertEqual(boundary, [[9.0, 7.0], [9.0, 7.1], [9.1, 7.1]])
        self.assertEqual(attributes["name"], "NCRS Jos")

    def test_zipped_shapefile_returns_boundary_and_attributes(self):
        shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
        writer = shapefile.Writer(shp=shp, shx=shx, dbf=dbf)
        writer.field("NAME", "C")
        # Clockwise exterior ring is the standard shapefile polygon orientation.
        writer.poly([[[7.0, 9.0], [7.1, 9.1], [7.1, 9.0], [7.0, 9.0]]])
        writer.record("NCRS Jos")
        writer.close()
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("campus.shp", shp.getvalue())
            archive.writestr("campus.shx", shx.getvalue())
            archive.writestr("campus.dbf", dbf.getvalue())

        boundary, attributes = import_shapefile(bundle.getvalue())

        self.assertEqual(boundary, [[9.0, 7.0], [9.1, 7.1], [9.0, 7.1]])
        self.assertEqual(attributes["NAME"], "NCRS Jos")

    def test_zipped_shapefile_without_dbf_returns_boundary_without_attributes(self):
        shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
        writer = shapefile.Writer(shp=shp, shx=shx, dbf=dbf)
        writer.field("NAME", "C")
        writer.poly([[[7.0, 9.0], [7.1, 9.1], [7.1, 9.0], [7.0, 9.0]]])
        writer.record("NCRS Jos")
        writer.close()
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("campus.shp", shp.getvalue())
            archive.writestr("campus.shx", shx.getvalue())

        boundary, attributes = import_shapefile(bundle.getvalue())

        self.assertEqual(boundary, [[9.0, 7.0], [9.1, 7.1], [9.0, 7.1]])
        self.assertEqual(attributes, {})

    def test_zipped_shapefile_without_shx_returns_boundary(self):
        shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
        writer = shapefile.Writer(shp=shp, shx=shx, dbf=dbf)
        writer.field("NAME", "C")
        writer.poly([[[7.0, 9.0], [7.1, 9.1], [7.1, 9.0], [7.0, 9.0]]])
        writer.record("NCRS Jos")
        writer.close()
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("campus.shp", shp.getvalue())
            archive.writestr("campus.dbf", dbf.getvalue())

        boundary, attributes = import_shapefile(bundle.getvalue())

        self.assertEqual(boundary, [[9.0, 7.0], [9.1, 7.1], [9.0, 7.1]])
        self.assertEqual(attributes["NAME"], "NCRS Jos")
