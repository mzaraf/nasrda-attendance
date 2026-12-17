from django.test import SimpleTestCase

from .views import decode_staff_import_csv, mark_duplicate_import_emails, mark_duplicate_import_ippis, normalize_staff_import_identity, staff_import_email_domain_typo, staff_import_email_is_valid



class StaffImportNormalizationTests(SimpleTestCase):
    def test_identity_fields_are_uppercase_and_trimmed(self):
        row = {
            "first_name": " Mary Ann ",
            "last_name": " O k a f o r ",
            "middle_name": " Ada ",
            "file_number": " FI LE - 01 ",
            "email": " Ada . Okafor@Example.COM ",
            "phone": " 803 123 4567 ",
            "designation": "  Senior   Research   Officer  ",
            "department": "  Space   Science  ",
            "role": "  Staff   Manager  ",
            "grade_level": " GL 08 ",
        }

        normalize_staff_import_identity(row)

        self.assertEqual(row["first_name"], "MARY ANN")
        self.assertEqual(row["last_name"], "O K A F O R")
        self.assertEqual(row["middle_name"], "ADA")
        self.assertEqual(row["file_number"], "FI LE - 01")
        self.assertEqual(row["email"], "ada.okafor@example.com")
        self.assertEqual(row["phone"], "08031234567")
        self.assertEqual(row["designation"], "SENIOR RESEARCH OFFICER")
        self.assertEqual(row["department"], "Space Science")
        self.assertEqual(row["role"], "Staff Manager")
        self.assertEqual(row["grade_level"], "GL08")

    def test_nigerian_country_code_phone_is_converted_to_leading_zero(self):
        row = {"first_name": "Ada", "last_name": "Okafor", "middle_name": "", "file_number": "", "email": "ada@example.com", "phone": "+2348031234567", "designation": "", "grade_level": "09"}

        normalize_staff_import_identity(row)

        self.assertEqual(row["phone"], "08031234567")
        self.assertEqual(row["grade_level"], "GL09")

    def test_email_validation_rejects_malformed_addresses(self):
        self.assertTrue(staff_import_email_is_valid("ada.okafor@nasrda.gov.ng"))
        self.assertFalse(staff_import_email_is_valid("ada.okafor@"))
        self.assertFalse(staff_import_email_is_valid("ada okafor@example.com"))

    def test_common_mistyped_email_domains_are_flagged_with_a_suggestion(self):
        self.assertEqual(staff_import_email_domain_typo("ada@gamil.com"), "gmail.com")
        self.assertEqual(staff_import_email_domain_typo("ada@gmail.co"), "gmail.com")
        self.assertEqual(staff_import_email_domain_typo("ada@yahool.com"), "yahoo.com")
        self.assertEqual(staff_import_email_domain_typo("ada@mail.com"), "gmail.com")
        self.assertEqual(staff_import_email_domain_typo("ada@gnail.com"), "gmail.com")
        self.assertEqual(staff_import_email_domain_typo("ada@outllok.com"), "outlook.com")
        self.assertEqual(staff_import_email_domain_typo("ada@hotmail.cmo"), "hotmail.com")
        self.assertEqual(staff_import_email_domain_typo("ada@icloud.con"), "icloud.com")
        self.assertIsNone(staff_import_email_domain_typo("ada@nasrda.gov.ng"))

    def test_csv_decoder_accepts_windows_encoded_non_breaking_spaces(self):
        decoded = decode_staff_import_csv("First Name,Department\r\nAda,Strategic\u00a0Space\r\n".encode("cp1252"))

        self.assertIn("Strategic\u00a0Space", decoded)

    def test_every_duplicate_ippis_in_file_is_flagged(self):
        rows = [
            {"ippis_number": "1001", "errors": [], "valid": True},
            {"ippis_number": "1002", "errors": [], "valid": True},
            {"ippis_number": "1001", "errors": [], "valid": True},
        ]

        mark_duplicate_import_ippis(rows)

        self.assertFalse(rows[0]["valid"])
        self.assertTrue(rows[1]["valid"])
        self.assertFalse(rows[2]["valid"])
        self.assertIn("Duplicate IPPIS number within this file", rows[0]["errors"])

    def test_every_duplicate_email_in_file_is_flagged(self):
        rows = [
            {"email": "ada@example.com", "errors": [], "valid": True},
            {"email": "bola@example.com", "errors": [], "valid": True},
            {"email": "ada@example.com", "errors": [], "valid": True},
        ]

        mark_duplicate_import_emails(rows)

        self.assertFalse(rows[0]["valid"])
        self.assertTrue(rows[1]["valid"])
        self.assertFalse(rows[2]["valid"])
        self.assertIn("Duplicate email address within this file", rows[2]["errors"])
