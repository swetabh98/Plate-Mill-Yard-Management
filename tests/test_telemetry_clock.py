"""Offline tests: no database, no network, no app.py import."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# The production machine provides Flask/SQLAlchemy. Local pure-logic tests use
# small import stubs so they cannot connect to PostgreSQL or start Waitress.
import types
flask_stub = types.ModuleType("flask")
for name in ("Blueprint", "abort", "jsonify", "render_template", "request", "session"):
    setattr(flask_stub, name, object())
sql_stub = types.ModuleType("sqlalchemy")
sql_stub.text = lambda sql: sql
sys.modules.setdefault("flask", flask_stub)
sys.modules.setdefault("sqlalchemy", sql_stub)
import telemetry

UTC = timezone.utc
A = 'a' * 32
B = 'b' * 32


def packet(**changes):
    obj = dict(version=2, timeBasis='server-receipt-v1', eventId=A,
               tabId=B, sequence=1, path='/qr-code-generator',
               activeSeconds=24.0, idleSeconds=6.0, ageSeconds=1.5)
    obj.update(changes)
    return obj

class TelemetryClockTests(unittest.TestCase):
    def test_server_clock_is_not_compared_to_browser_clock(self):
        data=packet(intervalEnd='1994-01-01T00:00:00Z', intervalStart='1993-12-31T23:59:30Z')
        accepted=telemetry.parse_sample(data, now=datetime(2079,1,1,tzinfo=UTC))
        assert accepted['duration_seconds'] == 30.0
        assert 'interval_end' not in accepted
        clock=datetime(2026,10,28,10,30,tzinfo=UTC)
        anchored=telemetry.anchor_sample(accepted, clock)
        self.assertEqual(anchored['interval_end'], clock-timedelta(seconds=1.5))
        self.assertEqual(anchored['interval_start'], clock-timedelta(seconds=31.5))

    def test_old_tracker_rejected_without_false_retimestamping(self):
        with self.assertRaisesRegex(ValueError, 'Clock-independent'):
            telemetry.parse_sample(dict(packet(),timeBasis=None))

    def test_invalid_and_unreasonable_duration(self):
        for value in (-1, float('nan'), float('inf'), 100, 0):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    telemetry.parse_sample(packet(activeSeconds=value,idleSeconds=0))

    def test_sequence_and_age_validation(self):
        for obj in (packet(sequence=0),packet(sequence=1.1), packet(sequence=True),
                    packet(ageSeconds=-1),packet(ageSeconds=91),packet(ageSeconds=float('inf'))):
            with self.subTest(obj=obj):
                with self.assertRaises(ValueError):
                    telemetry.parse_sample(obj)

    def test_ist_date_boundary_based_on_chosen_reporting_clock(self):
        db_clock=datetime(2026,10,27,18,31,tzinfo=UTC) # 28 Oct 00:01 IST
        p,s,e,s_utc,e_utc=telemetry.period_bounds('today',now=db_clock)
        self.assertEqual(s.isoformat(),'2026-10-28')
        self.assertEqual((s_utc.astimezone(telemetry.IST)).hour, 0)
        self.assertEqual((e_utc-s_utc).total_seconds(),86400)

    def test_no_schema_change(self):
        source=Path(telemetry.__file__).read_text(encoding='utf-8')
        self.assertIn('CREATE TABLE IF NOT EXISTS public.telemetry_events_v2',source)
        self.assertNotIn('DROP TABLE',source)
        self.assertNotIn('TRUNCATE ',source)


if __name__ == '__main__':
    unittest.main(verbosity=2)
