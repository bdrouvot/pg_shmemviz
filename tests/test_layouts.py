import unittest

from pg_shmemviz.layouts import decode_value, padding_ranges


class LayoutTest(unittest.TestCase):
    def test_padding_is_inferred_between_and_after_fields(self):
        layout = {
            "size": 12,
            "fields": [
                {"offset": 0, "size": 1},
                {"offset": 4, "size": 4},
            ],
        }

        self.assertEqual(
            padding_ranges(layout),
            [{"offset": 1, "size": 3}, {"offset": 8, "size": 4}],
        )

    def test_overlapping_union_fields_do_not_create_false_gaps(self):
        layout = {
            "size": 8,
            "kind": "union",
            "fields": [
                {"offset": 0, "size": 8},
                {"offset": 0, "size": 4},
            ],
        }

        self.assertEqual(padding_ranges(layout), [])

    def test_pointer_is_normalized_to_snapshot_offset(self):
        value = decode_value(
            (0x1040).to_bytes(8, "little"),
            {"kind": "pointer"},
            "little",
            base_address=0x1000,
            segment_size=0x100,
        )

        self.assertEqual(value["display"], "0x0000000000001040")
        self.assertEqual(value["target_offset"], 0x40)

    def test_flexible_array_reports_inferred_count(self):
        value = decode_value(
            b"",
            {
                "kind": "array",
                "count": 17,
                "element": {"kind": "integer", "name": "int", "size": 4},
            },
            "little",
        )

        self.assertEqual(value["display"], "17 elements")


if __name__ == "__main__":
    unittest.main()

