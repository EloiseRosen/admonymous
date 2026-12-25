"""Test operator tools offline, including the stop conditions for retirement."""
from collections import Counter
import json
import logging
from pathlib import Path
import unittest
from unittest.mock import patch

from helpers import activity
from ad_hoc_scripts.handle_counts import summarize
from ad_hoc_scripts import retirement_plan as releases


class ActivityTests(unittest.TestCase):
    def test_success_threshold_and_batched_counts(self):
        with patch.object(activity, '_counts', Counter()), patch.object(activity, '_bucket', 0), \
                patch.object(activity.time, 'time', return_value=100) as clock, \
                patch('builtins.print') as output, patch('logging.warning') as warn:
            activity.count('not-an-operation')
            for _ in range(21):
                activity.count('feedback_accepted')
            output.assert_not_called()
            warn.assert_called_once_with('admonymous_activity_warning event=%s', 'feedback_accepted')
            clock.return_value = 302
            activity.count('mail_reserved')
            self.assertEqual(json.loads(output.call_args.args[0]), {
                'event': 'admonymous_activity', 'start': 0, 'counts': {'feedback_accepted': 21},
            })

    def test_request_logs_omit_private_details(self):
        record = logging.makeLogRecord({'msg': 'secret', 'status_code': 500})
        with patch.object(activity, 'count') as count:
            activity.RequestCounts().emit(record)
            count.assert_called_once_with('request_failed')

    def test_alert_matches_marker(self):
        path = Path(releases.__file__).with_name('activity_policy.json')
        policy = json.loads(path.read_text())
        self.assertIn('admonymous_activity_warning', policy['conditions'][0]['conditionMatchedLog']['filter'])


class OperatorTests(unittest.TestCase):
    def test_aggregate_duplicates(self):
        rows = [{'username': name} for name in ('a', 'a', 'a', 'b', 'b', 'c', None)]
        self.assertEqual(summarize(rows), {'occupied': 3, 'ambiguous': 2, 'affected': 5})

    def inventory(self, live=releases.BEFORE_CLAIMS, split=1.0):
        versions = {'live': live, 'backup': releases.BEFORE_CLAIMS, 'unknown': '?',
                    'retire': next(iter(releases.OLD_SIGN_IN))}
        rows = [{'version': {'id': name, 'servingStatus': 'SERVING'},
                 'traffic_split': split if name == 'live' else 0} for name in versions]
        return [rows] + [{
            'id': name, 'servingStatus': 'SERVING',
            'deployment': {'files': {'main.py': {'sha1Sum': digest}}},
        } for name, digest in versions.items()]

    def test_preserve_live_rollback_and_unknown(self):
        with patch.object(releases, 'metadata', side_effect=self.inventory()):
            self.assertEqual(releases.plan(), ('live', ['retire']))

    def test_split_or_unknown_live_version_stops_plan(self):
        for sample in (self.inventory(split=0.5), self.inventory(live='unknown')):
            with patch.object(releases, 'metadata', side_effect=sample):
                with self.assertRaises(ValueError):
                    releases.plan()
