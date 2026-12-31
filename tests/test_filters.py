import unittest

from app.filters import filter_date_range


class DateRangeTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"id": "early", "createdAt": "2026-01-01T10:00:00Z"},
            {"id": "boundary", "createdAt": "2026-01-02T11:00:00+01:00"},
            {"id": "late", "createdAt": "2026-01-03T10:00:00Z"},
        ]

    def test_open_range_and_timezone(self):
        result = filter_date_range(
            self.items, "createdAt", "[2026-01-02T10:00:00Z,]"
        )
        self.assertEqual([item["id"] for item in result], ["boundary", "late"])

    def test_closed_range_includes_both_bounds(self):
        result = filter_date_range(
            self.items,
            "createdAt",
            "[2026-01-01T10:00:00Z,2026-01-02T10:00:00Z]",
        )
        self.assertEqual([item["id"] for item in result], ["early", "boundary"])

    def test_invalid_ranges_are_rejected(self):
        for value in ("[,]", "2026-01-01", "[2026-01-02T10:00:00,]", "[2026-01-03T10:00:00Z,2026-01-01T10:00:00Z]"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                filter_date_range(self.items, "createdAt", value)


if __name__ == "__main__":
    unittest.main()
