import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import generate_ics as scraper


class StateLayoutTests(TestCase):
    def test_read_legacy_state_and_write_outside_public_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "docs" / ".ical_sequence.json"
            old.parent.mkdir()
            old.write_text(json.dumps({"example": {"sequence": 2}}))
            new = root / "data" / "ical_sequence.json"
            with (
                patch.object(scraper, "STATE_FILE", new),
                patch.object(scraper, "LEGACY_STATE_FILE", old),
            ):
                self.assertEqual(scraper.load_state(), {"example": {"sequence": 2}})
                scraper.save_state({"example": {"sequence": 3}})
                self.assertEqual(scraper.load_state(), {"example": {"sequence": 3}})
                self.assertEqual(json.loads(old.read_text()), {"example": {"sequence": 2}})

    def test_read_legacy_geocode_and_write_outside_public_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "docs" / ".geocode.json"
            old.parent.mkdir()
            old.write_text(json.dumps({"example": 1}))
            new = root / "data" / "geocode.json"
            with (
                patch.object(scraper, "GEOCODE_CACHE", new),
                patch.object(scraper, "LEGACY_GEOCODE_CACHE", old),
            ):
                self.assertEqual(scraper._load_geocode_cache(), {"example": 1})
                scraper._save_geocode_cache({"example": 2})
                self.assertEqual(scraper._load_geocode_cache(), {"example": 2})
                self.assertEqual(json.loads(old.read_text()), {"example": 1})
