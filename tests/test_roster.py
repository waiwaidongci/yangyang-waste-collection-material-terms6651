import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import roster, workflow
from service.errors import ServiceError

CONTAINERS = ['paper-sack', 'hard-plastics', 'residual', 'glass-bell', 'staffed-dropoff']


def rule(rule_id, container, region='east-quay'):
    return {'id': rule_id, 'region': region, 'phrase': f'phrase {rule_id}',
            'container': container, 'decision': 'accept', 'notice': 'folio'}


class ShiftRosterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'roster.sqlite3',
                               workflow.configure, workflow.ACTIONS)

    def publish(self, entries, packet='issue', expected=0, source='Quay folio'):
        self.app.dispatch('stage-collection-vocabulary',
                          {'packet': packet, 'source': source, 'entries': entries})
        return self.app.dispatch('publish-collection-vocabulary',
                                 {'packet': packet, 'expected_version': expected})[0]

    def build(self, **data):
        return self.app.dispatch('build-shift-review-roster', data)[0]

    def mixed_library(self):
        entries = ([rule(f'paper-{i}', 'paper-sack') for i in range(4)]
                   + [rule(f'plastic-{i}', 'hard-plastics') for i in range(3)]
                   + [rule('glass-1', 'glass-bell'), rule('glass-2', 'glass-bell')]
                   + [rule('residual-1', 'residual'), rule('dropoff-1', 'staffed-dropoff')])
        self.publish(entries)
        return entries

    def test_default_draw_is_thirty_and_covers_every_container_family(self):
        entries = [rule(f'e{i:03d}', CONTAINERS[i % len(CONTAINERS)]) for i in range(60)]
        self.publish(entries)
        result = self.build()
        self.assertEqual(result['requested_size'], 30)
        self.assertEqual(result['roster_size'], 30)
        families = {item['container'] for item in result['roster']}
        self.assertEqual(families, set(CONTAINERS))
        # No record appears twice.
        ids = [item['id'] for item in result['roster']]
        self.assertEqual(len(ids), len(set(ids)))

    def test_retry_on_the_same_version_returns_an_identical_roster(self):
        self.mixed_library()
        first = self.build(size=8)
        second = self.build(size=8)
        self.assertEqual(first, second)
        self.assertEqual([item['id'] for item in first['roster']],
                         [item['id'] for item in second['roster']])

    def test_currently_blocked_sources_are_excluded_and_listed_as_withheld(self):
        self.mixed_library()
        self.app.dispatch('flag-evidence', {'incident': 'hold', 'record': 'plastic-2',
                                            'effect': 'block', 'cause': 'review',
                                            'expected_incident_sequence': 0})
        result = self.build()
        self.assertEqual(result['withheld_records'], ['plastic-2'])
        self.assertNotIn('plastic-2', [item['id'] for item in result['roster']])
        self.assertEqual(result['eligible_total'], result['library_total'] - 1)

    def test_restored_source_is_usable_but_carries_its_hold_history(self):
        self.mixed_library()
        self.app.dispatch('flag-evidence', {'incident': 'hold-paper', 'record': 'paper-2',
                                            'effect': 'block', 'cause': 'upstream',
                                            'expected_incident_sequence': 0})
        self.app.dispatch('clear-evidence', {'incident': 'hold-paper', 'cause': 'restored',
                                             'expected_incident_sequence': 1})
        result = self.build()
        self.assertIn('paper-2', result['restored_sources'])
        chosen = next(item for item in result['roster'] if item['id'] == 'paper-2')
        self.assertEqual(chosen['source_status'], 'available')
        self.assertTrue(chosen['restored_source'])
        self.assertNotIn('paper-2', result['withheld_records'])

    def test_warning_overlay_keeps_rule_but_marks_it_for_caution(self):
        self.mixed_library()
        self.app.dispatch('flag-evidence', {'incident': 'doubt', 'record': 'glass-1',
                                            'effect': 'warn', 'cause': 'minor',
                                            'expected_incident_sequence': 0})
        result = self.build()
        self.assertEqual(result['warning_sources'], ['glass-1'])
        chosen = next(item for item in result['roster'] if item['id'] == 'glass-1')
        self.assertEqual(chosen['source_status'], 'warning')
        self.assertTrue(chosen['warnings'])

    def test_distribution_reads_back_library_and_roster_shares_within_tolerance(self):
        entries = ([rule(f'p{i:03d}', 'paper-sack') for i in range(60)]
                   + [rule(f'h{i:03d}', 'hard-plastics') for i in range(25)]
                   + [rule(f'g{i:03d}', 'glass-bell') for i in range(10)]
                   + [rule(f'r{i:03d}', 'residual') for i in range(5)])
        self.publish(entries)
        result = self.build(size=30)
        self.assertEqual(result['library_total'], 100)
        for item in result['container_distribution']:
            self.assertLessEqual(
                abs(item['roster_share_pct'] - item['eligible_share_pct']),
                roster.TOLERANCE_PP)
        self.assertTrue(result['tolerance_satisfied'])
        self.assertLessEqual(result['max_share_error_pct'], roster.TOLERANCE_PP)

    def test_granularity_floor_is_reported_honestly_when_three_points_cannot_hold(self):
        # Five uneven families totalling 100 rules: smallest-remainder rounding of
        # a 30-seat draw cannot seat every family within three points (one seat is
        # already 3.33 points). The draw still fills, and the gap is reported.
        plan = [('paper-sack', 58), ('hard-plastics', 19), ('residual', 10),
                ('glass-bell', 9), ('staffed-dropoff', 4)]
        entries, counter = [], 0
        for container, amount in plan:
            for _ in range(amount):
                entries.append(rule(f'e{counter:03d}', container))
                counter += 1
        self.publish(entries)
        result = self.build(size=30)
        self.assertEqual(result['roster_size'], 30)  # the shift still gets its draw
        self.assertFalse(result['tolerance_satisfied'])
        self.assertGreater(result['max_share_error_pct'], roster.TOLERANCE_PP)

    def test_roster_for_a_superseded_version_is_rejected(self):
        self.mixed_library()
        self.publish([rule('new-1', 'residual')], packet='amendment', expected=1)
        with self.assertRaises(ServiceError) as caught:
            self.build(version=1)
        self.assertEqual(caught.exception.code, 'roster_version_stale')
        # The live version still builds and is stamped with the new head.
        self.assertEqual(self.build()['version'], 2)

    def test_all_rules_withdrawn_leaves_no_eligible_roster(self):
        entries = self.mixed_library_entries()
        self.publish(entries)
        for seq, item in enumerate(entries):
            self.app.dispatch('flag-evidence',
                              {'incident': f'hold-{seq}', 'record': item['id'],
                               'effect': 'block', 'cause': 'x',
                               'expected_incident_sequence': seq})
        with self.assertRaises(ServiceError) as caught:
            self.build()
        self.assertEqual(caught.exception.code, 'no_eligible_rules')

    def mixed_library_entries(self):
        return ([rule(f'paper-{i}', 'paper-sack') for i in range(4)]
                + [rule(f'plastic-{i}', 'hard-plastics') for i in range(3)]
                + [rule('glass-1', 'glass-bell'), rule('glass-2', 'glass-bell')]
                + [rule('residual-1', 'residual'), rule('dropoff-1', 'staffed-dropoff')])

    def test_roster_builds_well_under_300ms(self):
        entries = [rule(f'e{i:04d}', CONTAINERS[i % len(CONTAINERS)]) for i in range(400)]
        # Packets cap at 150 accepted changes, so publish in several releases.
        head = 0
        for chunk, part in enumerate((entries[0:150], entries[150:300], entries[300:400])):
            result = self.publish(part, packet=f'bulk-{chunk}', expected=head)
            head = result['version']
        self.build()  # warm-up
        worst = 0.0
        for _ in range(50):
            begin = time.perf_counter()
            self.build(size=30)
            worst = max(worst, (time.perf_counter() - begin) * 1000)
        self.assertLess(worst, 300.0)

    def test_size_validation_rejects_out_of_range_values(self):
        self.mixed_library()
        for bad in (0, 101):
            with self.assertRaises(ServiceError):
                self.build(size=bad)


if __name__ == '__main__':
    unittest.main()
