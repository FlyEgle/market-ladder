import datetime
import json
import math
from unittest import TestCase, mock

from market_ladder.core import fast_json as codec
from market_ladder.limit.store import encode


class FastJSONTests(TestCase):
    def test_round_trip_and_types(self):
        for obj in ({1: ["股", 0.0, None]}, [2**80, -(2**100)], {1.5: 2}):
            raw = codec.dumps_json_bytes(obj)
            self.assertEqual(codec.loads_json(raw), json.loads(json.dumps(obj)))
        with self.assertRaises(TypeError):
            codec.dumps_json_bytes({"bad": datetime.date.today()})
        self.assertIn("股", codec.dumps_json_str({"名称": "股"}))

    def test_nonfinite_and_optional_backend(self):
        for backend in (None, codec.orjson):
            with mock.patch.object(codec, "orjson", backend):
                for number in (math.inf, -math.inf, math.nan):
                    with self.assertRaises(ValueError):
                        encode({"nested": [None, number]})
                self.assertTrue(math.isnan(codec.loads_json(codec.dumps_json_bytes(math.nan))))
