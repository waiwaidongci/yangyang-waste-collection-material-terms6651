"""Build the shift review roster from the live, withdrawal-aware rule library.

The roster is a deterministic sample of the rules an audit shift must re-check.
Rules whose source is currently under a hard ``block`` withdrawal are excluded;
sources restored by a later ``clear`` event are usable again and only carry the
history of that hold, while a softer ``warn`` overlay keeps a rule in the roster
but marks it for caution. Sampling follows each container's share of the usable
library so no container family (paper sacks, hard plastics, staffed drop-offs,
...) can be silently omitted, as happened when a number-based draw returned
paper sacks only.
"""
import json

from ..errors import ServiceError
from . import journal, postings, withdrawals

DEFAULT_SIZE = 30
MAX_SIZE = 100
# The roster must track the declared container mix within three percentage points.
TOLERANCE_PP = 3.0


def setup(db):
    # The roster is a read model over published records and incident events.
    return None


def _restored_records(db, version):
    """Records that once had a hard block, later resolved by a clear event."""
    rows = db.execute('''SELECT DISTINCT f.record
        FROM incident_event AS f
        WHERE f.change='flag' AND f.effect='block' AND EXISTS(
            SELECT 1 FROM incident_event AS c
            WHERE c.incident=f.incident AND c.change='clear'
        ) AND EXISTS(
            SELECT 1 FROM published_record AS p WHERE p.version=? AND p.record=f.record
        )''', (version,))
    return {row['record'] for row in rows}


def _live_rows(db, version):
    return db.execute('''SELECT p.record,p.packet,i.source,p.payload
        FROM published_record AS p
        JOIN intake AS i ON i.packet=p.packet
        WHERE p.version=? ORDER BY p.record''', (version,)).fetchall()


def _eligible(db, version, incidents, restored):
    """All live rules allowed into the roster, grouped by container."""
    grouped = {}
    for row in _live_rows(db, version):
        notes = incidents.get(row['record'], [])
        if any(item.effect == 'block' for item in notes):
            # A source still under suspension never participates in this shift.
            continue
        content = json.loads(row['payload'])
        warning = any(item.effect == 'warn' for item in notes)
        entry = {
            'id': row['record'],
            'container': content['container'],
            'region': content['region'],
            'phrase': ' '.join(content['phrase']),
            'decision': content['decision'],
            'source_packet': row['packet'],
            'source': row['source'],
            'source_status': 'warning' if warning else 'available',
            'restored_source': row['record'] in restored,
            'warnings': [item.explanation() for item in notes],
        }
        grouped.setdefault(content['container'], []).append(entry)
    return grouped


def _lrm_quotas(grouped, take):
    """Largest-remainder allocation for a fixed roster size.

    Every container family competes for seats in proportion to its share of the
    usable library, so a dominant family (paper sacks) can no longer crowd out
    hard plastics and staffed drop-offs. A family rounds to zero seats only when
    its whole-population share is too small to earn one at the roster granularity;
    it is never zero simply because another family is more common.
    """
    total = sum(len(rows) for rows in grouped.values())
    exact = {name: take * len(rows) / total for name, rows in grouped.items()}
    quota = {name: min(int(exact[name]), len(grouped[name])) for name in grouped}
    # Largest fractional remainder first; the container name breaks ties.
    order = sorted(grouped, key=lambda name: (exact[name] - int(exact[name]), name),
                   reverse=True)
    leftover = take - sum(quota.values())
    for name in order:
        if leftover <= 0:
            break
        added = min(len(grouped[name]) - quota[name], leftover)
        quota[name] += added
        leftover -= added
    return quota


def _resolve_quotas(grouped, size):
    """Fill the requested draw (or the whole usable pool when it is smaller).

    The shift asks for a fixed number of rules, so the roster always takes
    ``min(size, eligible_total)`` seats and largest-remainder rounding keeps the
    container share error as small as that granularity allows. The three-point
    bound is reported through ``tolerance_satisfied``: it holds for ordinary
    libraries, and only a roster so small that one seat already exceeds three
    points of weight fails it, in which case the residual is surfaced rather than
    hidden by silently shrinking the draw.
    """
    total = sum(len(rows) for rows in grouped.values())
    take = min(size, total)
    return _lrm_quotas(grouped, take), total, take


def _share(count, whole):
    return round(100.0 * count / whole, 4) if whole else 0.0


def _library_distribution(db, version):
    rows = db.execute('''SELECT json_extract(payload,'$.container') AS container, COUNT(*) AS n
        FROM published_record WHERE version=? GROUP BY container ORDER BY container''', (version,))
    library_total = 0
    result = []
    for row in rows:
        library_total += row['n']
        result.append({'container': row['container'], 'library_count': row['n'],
                       'library_share_pct': 0.0})
    for item in result:
        item['library_share_pct'] = _share(item['library_count'], library_total)
    return result, library_total


def build(db, data):
    version = postings.resolve_version(db, data.get('version'))
    live = journal.current(db)
    if version != live:
        raise ServiceError(409, 'roster_version_stale',
                           f'Rosters only describe the live release (version {live}); '
                           'rebuild after a rule update')
    size = journal.integer(data.get('size', DEFAULT_SIZE), 1, MAX_SIZE, 'size')
    watermark = withdrawals.sequence(db)
    incidents = withdrawals.active(db, watermark)
    restored = _restored_records(db, version)
    grouped = _eligible(db, version, incidents, restored)
    eligible_total = sum(len(rows) for rows in grouped.values())
    if eligible_total == 0:
        raise ServiceError(409, 'no_eligible_rules', 'No usable rules are available for this shift')

    live_ids = {row['record'] for row in _live_rows(db, version)}
    withheld = sorted(
        record for record, notes in incidents.items()
        if record in live_ids and any(item.effect == 'block' for item in notes))

    quota, eligible_total, take = _resolve_quotas(grouped, size)
    roster = []
    by_container = {}
    for name, rows in grouped.items():
        chosen = sorted(rows, key=lambda item: item['id'])[:quota[name]]
        by_container[name] = chosen
        roster.extend(chosen)
    roster.sort(key=lambda item: item['id'])

    library_distribution, library_total = _library_distribution(db, version)
    distribution = []
    for item in library_distribution:
        name = item['container']
        chosen = by_container.get(name, [])
        distribution.append({
            'container': name,
            'library_count': item['library_count'],
            'library_share_pct': item['library_share_pct'],
            'eligible_count': len(grouped.get(name, [])),
            'eligible_share_pct': _share(len(grouped.get(name, [])), eligible_total),
            'roster_count': len(chosen),
            'roster_share_pct': _share(len(chosen), take),
        })

    max_deviation = max(
        (abs(item['roster_share_pct'] - item['eligible_share_pct']) for item in distribution),
        default=0.0,
    )
    roster_ids = {item['id'] for item in roster}
    return {
        'version': version,
        'incident_sequence': watermark,
        'requested_size': size,
        'roster_size': len(roster),
        'capped_by_pool': len(roster) < size,
        'library_total': library_total,
        'eligible_total': eligible_total,
        'withheld_records': withheld,
        'restored_sources': sorted(record for record in restored if record in roster_ids),
        'warning_sources': sorted(
            item['id'] for item in roster if item['source_status'] == 'warning'),
        'container_distribution': distribution,
        'max_share_error_pct': round(max_deviation, 4),
        'tolerance_pct': TOLERANCE_PP,
        'tolerance_satisfied': max_deviation <= TOLERANCE_PP,
        'roster': roster,
    }
