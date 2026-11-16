"""
This module contains the :class:`.SessionFunnel` implementation: a correctable
session funnel over an events table.

Sessions are formed per user from **all** activities: consecutive events (in
time order) belong to the same session as long as the interval between
adjacent events does not exceed a gap threshold. Within each session an
ordered chain of funnel steps is matched, requiring every step of the chain to
fall within a time limit of the chain's first step. A single moment in time
can never advance two steps.

Because late-arriving events can merge sessions and deletions can split them,
a :class:`.SessionFunnel` also supports corrections via :meth:`.SessionFunnel.update`.
Corrections (backfilled events, changed times, users or behaviors, and
deletions) recompute the full history of the affected users only, leaving
every other user's sessions untouched, and produce updated event attribution,
session progress and funnel report together.
"""

import datetime
from collections import OrderedDict
from decimal import Decimal, ROUND_HALF_UP

from agate.data_types import Date, DateTime, Number, Text
from agate.table import Table
from agate.utils import issequence


def _furthest_step(entries, steps, window):
    """
    Find the furthest funnel step reachable within a single session.

    :param entries:
        The session's events as a list of :code:`(time, seq, key, name)`
        tuples, sorted by time and then by arrival sequence.
    :param steps:
        The ordered funnel steps. An event advances the chain when its name
        equals the next unmatched step.
    :param window:
        A :class:`datetime.timedelta`. Every matched step must occur within
        this interval of the chain's first step (inclusive).

    The same moment can never advance two steps: each matched step must be
    strictly later than the previously matched one. When a chain can not be
    extended within the window it is abandoned and matching restarts just
    after the abandoned chain's first event, so a later chain can still be
    found. Returns the number of steps of the longest valid chain.
    """
    n = len(entries)
    n_steps = len(steps)
    best = 0
    step = 0
    chain_start = None
    chain_start_index = None
    last_time = None
    i = 0

    while i < n and step < n_steps:
        t = entries[i][0]
        name = entries[i][3]

        if name != steps[step]:
            i += 1
            continue

        # A single moment can not advance two steps
        if last_time is not None and t <= last_time:
            i += 1
            continue

        if chain_start is not None and t - chain_start > window:
            # The chain can not be completed within the window. Abandon it
            # and restart matching just after its first event.
            i = chain_start_index + 1
            step = 0
            chain_start = None
            last_time = None
            continue

        if chain_start is None:
            chain_start = t
            chain_start_index = i

        last_time = t
        step += 1

        if step > best:
            best = step

        i += 1

    return best


class SessionFunnel:
    """
    A correctable session funnel computed over an events table.

    Sessions are formed per user from all activities: two adjacent events of a
    user belong to the same session when their interval does not exceed
    :code:`gap`. Within each session, an ordered chain of :code:`steps` is
    matched such that every step occurs within :code:`window` of the chain's
    first step. A single moment in time never advances two steps.

    The results are exposed as native, immutable :class:`.Table` instances
    which preserve the original values and column types:

    * :attr:`events`: the original events with a :code:`session_id` column
      appended (event attribution).
    * :attr:`sessions`: one row per session with its owner, time range and
      the furthest funnel step reached (session progress).
    * :attr:`report`: one row per session start date with the number of
      sessions reaching each step and the conversion rate of each step
      relative to the first step, rounded to :code:`precision` decimal
      places. Sessions are the unit of counting.

    Corrections are applied with :meth:`update`, which returns a new
    :class:`.SessionFunnel` and leaves this one unmodified, so previous
    results remain available as old snapshots (see :attr:`snapshots`).

    :param table:
        The events :class:`.Table`.
    :param user_column:
        The name of the column identifying the user who performed each event.
    :param time_column:
        The name of the column holding each event's time. The column must be
        of type :class:`.DateTime` or :class:`.Date`. Events with a null time
        can not be placed in a session and are attributed a null
        :code:`session_id`.
    :param event_column:
        The name of the column holding each event's behavior, matched against
        :code:`steps`.
    :param steps:
        A sequence of event values naming the funnel steps in order. Values
        are cast with the event column's data type before matching.
    :param gap:
        A :class:`datetime.timedelta`. Two adjacent events of a user belong
        to the same session when their interval is less than or equal to this
        gap; a greater interval starts a new session. All activities
        participate in this division, not only funnel steps.
    :param window:
        A :class:`datetime.timedelta`. Every step of a chain must occur
        within this interval of the chain's first step (inclusive).
    :param id_column:
        The name of a column uniquely identifying each event. Required to
        apply corrections with :meth:`update`. Ids must be unique and not
        null.
    :param precision:
        The number of decimal places conversion rates in the report are
        rounded to (half up). Rates are fractions between 0 and 1.
    """
    def __init__(self, table, user_column, time_column, event_column, steps, gap, window,
                 id_column=None, precision=2):
        column_names = table.column_names
        column_types = table.column_types

        for name, label in ((user_column, 'user_column'), (time_column, 'time_column'),
                            (event_column, 'event_column')):
            if name not in column_names:
                raise ValueError('%s "%s" is not a column of the table.' % (label, name))

        if id_column is not None and id_column not in column_names:
            raise ValueError('id_column "%s" is not a column of the table.' % id_column)

        if 'session_id' in column_names:
            raise ValueError('The events table already has a "session_id" column.')

        indices = {name: i for i, name in enumerate(column_names)}

        self._user_column = user_column
        self._time_column = time_column
        self._event_column = event_column
        self._id_column = id_column

        self._user_index = indices[user_column]
        self._time_index = indices[time_column]
        self._event_index = indices[event_column]
        self._id_index = indices[id_column] if id_column is not None else None

        self._user_type = column_types[self._user_index]
        self._time_type = column_types[self._time_index]
        self._event_type = column_types[self._event_index]
        self._id_type = column_types[self._id_index] if id_column is not None else None

        if not isinstance(self._time_type, (Date, DateTime)):
            raise ValueError('time_column "%s" must be of type Date or DateTime.' % time_column)

        if not issequence(steps) or len(steps) == 0:
            raise ValueError('steps must be a non-empty sequence of event values.')

        self._steps = tuple(self._event_type.cast(step) for step in steps)
        self._step_names = tuple(str(step) for step in steps)

        if not isinstance(gap, datetime.timedelta):
            raise ValueError('gap must be a datetime.timedelta.')

        if not isinstance(window, datetime.timedelta):
            raise ValueError('window must be a datetime.timedelta.')

        if gap < datetime.timedelta(0):
            raise ValueError('gap can not be negative.')

        if window < datetime.timedelta(0):
            raise ValueError('window can not be negative.')

        self._gap = gap
        self._window = window

        if not isinstance(precision, int) or isinstance(precision, bool) or precision < 0:
            raise ValueError('precision must be a non-negative integer.')

        self._precision = precision

        self._column_names = tuple(column_names)
        self._column_types = tuple(column_types)

        # The source event values, in events table order
        self._source_rows = tuple(tuple(row.values()) for row in table.rows)

        # Group the events per user and compute each user's sessions
        grouped = OrderedDict()

        if self._id_column is not None:
            self._user_events = OrderedDict()
            self._id_to_user = {}
            self._event_session = {}

            for row in self._source_rows:
                event_id = row[self._id_index]

                if event_id is None:
                    raise ValueError('Event ids can not be null.')

                if event_id in self._id_to_user:
                    raise ValueError('Duplicate event id "%s". Event ids must be unique.' % (event_id,))

                user = row[self._user_index]
                self._id_to_user[event_id] = user

                if user not in self._user_events:
                    self._user_events[user] = OrderedDict()

                self._user_events[user][event_id] = row

            grouped = self._user_events
        else:
            self._user_events = None
            self._id_to_user = None
            self._event_session = None

            for position, row in enumerate(self._source_rows):
                user = row[self._user_index]

                if user not in grouped:
                    grouped[user] = []

                grouped[user].append((position, row))

        self._user_sessions = OrderedDict()
        row_sessions = [None] * len(self._source_rows)

        for user, events in grouped.items():
            if self._id_column is not None:
                events = list(events.items())

            records, attribution = self._compute_user(user, events)

            if records:
                self._user_sessions[user] = records

            for key, session_id in attribution:
                if self._id_column is not None:
                    self._event_session[key] = session_id
                else:
                    row_sessions[key] = session_id

        if self._id_column is not None:
            row_sessions = [self._event_session.get(row[self._id_index]) for row in self._source_rows]

        self._row_sessions = tuple(row_sessions)
        self._affected_users = frozenset(grouped.keys())
        self._snapshots = ()

        self._build_tables()

    def _compute_user(self, user, events):
        """
        Compute the sessions of a single user from their full event history.

        :param events:
            The user's events as a list of :code:`(key, row)` pairs in
            arrival order, where key is the event id (or row position when
            the funnel has no id column).
        :returns:
            A pair of the user's session records and a list of
            :code:`(key, session_id)` attributions.
        """
        timed = []

        for sequence, (key, row) in enumerate(events):
            t = row[self._time_index]

            if t is None:
                continue

            timed.append((t, sequence, key, row[self._event_index]))

        timed.sort(key=lambda entry: (entry[0], entry[1]))

        # Divide the sessions: all activities participate
        sessions = []
        current = []
        previous_time = None

        for entry in timed:
            t = entry[0]

            if previous_time is not None and t - previous_time > self._gap:
                sessions.append(current)
                current = []

            current.append(entry)
            previous_time = t

        if current:
            sessions.append(current)

        records = []
        attribution = []

        for i, session_entries in enumerate(sessions):
            session_id = '%s:%i' % (user, i + 1)
            step_reached = _furthest_step(session_entries, self._steps, self._window)

            records.append({
                'session_id': session_id,
                'user': user,
                'start': session_entries[0][0],
                'end': session_entries[-1][0],
                'event_count': len(session_entries),
                'step_reached': step_reached,
            })

            for entry in session_entries:
                attribution.append((entry[2], session_id))

        return records, attribution

    def _build_tables(self):
        """
        Build the events, sessions and report tables from the current state.
        """
        # Event attribution: original values and types, plus the session id
        names = list(self._column_names) + ['session_id']
        types = list(self._column_types) + [Text()]
        rows = [row + (session_id,) for row, session_id in zip(self._source_rows, self._row_sessions)]

        self._events_table = Table(rows, names, types)

        # Session progress
        names = ['session_id', self._user_column, 'start', 'end', 'event_count', 'step_reached']
        types = [Text(), self._user_type, self._time_type, self._time_type, Number(), Number()]
        rows = []

        for records in self._user_sessions.values():
            for record in records:
                rows.append((
                    record['session_id'],
                    record['user'],
                    record['start'],
                    record['end'],
                    Decimal(record['event_count']),
                    Decimal(record['step_reached']),
                ))

        self._sessions_table = Table(rows, names, types, row_names='session_id')

        # Funnel report, aggregated by session start date
        counts_by_date = OrderedDict()

        for records in self._user_sessions.values():
            for record in records:
                start = record['start']
                date = start.date() if isinstance(start, datetime.datetime) else start

                if date not in counts_by_date:
                    counts_by_date[date] = [0] * len(self._steps)

                counts = counts_by_date[date]

                for k in range(record['step_reached']):
                    counts[k] += 1

        names = ['date']
        types = [Date()]

        for step_name in self._step_names:
            names.append(step_name)
            types.append(Number())
            names.append('%s_rate' % step_name)
            types.append(Number())

        quant = Decimal(1).scaleb(-self._precision)
        rows = []

        for date in sorted(counts_by_date):
            counts = counts_by_date[date]
            base = counts[0]
            row = [date]

            for count in counts:
                row.append(Decimal(count))

                if base:
                    rate = (Decimal(count) / Decimal(base)).quantize(quant, rounding=ROUND_HALF_UP)
                    row.append(rate)
                else:
                    row.append(None)

            rows.append(row)

        self._report_table = Table(rows, names, types)

    @property
    def events(self):
        """
        The events table with a :code:`session_id` column appended. Original
        columns keep their values and types. Events that can not be placed in
        a session (null time) have a null :code:`session_id`.
        """
        return self._events_table

    @property
    def sessions(self):
        """
        A table with one row per session: :code:`session_id`, the user column
        (with its original name and type), :code:`start`, :code:`end`,
        :code:`event_count` and :code:`step_reached` (the furthest funnel
        step reached, 0 if none). Row names are the session ids.
        """
        return self._sessions_table

    @property
    def report(self):
        """
        The funnel report: one row per session start date with a count of
        sessions reaching each step and each step's conversion rate relative
        to the first step, rounded to the configured precision. Rates are
        null for dates in which no session reached the first step.
        """
        return self._report_table

    @property
    def steps(self):
        """
        The funnel steps, cast with the event column's data type.
        """
        return self._steps

    @property
    def affected_users(self):
        """
        The users whose history was recomputed to produce this result. For
        the initial funnel this is every user; after :meth:`update` it is
        only the users touched by the corrections.
        """
        return self._affected_users

    @property
    def snapshots(self):
        """
        Previous report tables, oldest first. Each :meth:`update` appends the
        report it replaces, so old snapshots remain available.
        """
        return self._snapshots

    def update(self, upserts=None, deletes=None):
        """
        Apply corrections and return a new :class:`.SessionFunnel`. This
        funnel is not modified, so its results remain available as an old
        snapshot.

        Corrections may backfill late events, change an event's time, user or
        behavior, and delete events. Only the users touched by a correction
        have their full history recomputed; every other user's sessions are
        left untouched. Event attribution, session progress and the report
        are updated together.

        Deletes are applied before upserts. Deleting an unknown id is a
        no-op. An upsert whose id already exists replaces that event (moving
        it to another user if the user changed); any other upsert is
        inserted. In the new events table, replaced events keep their
        original row position and inserted events are appended.

        :param upserts:
            Events to insert or replace, as a :class:`.Table` with the same
            columns as the original events table, or as a sequence of row
            sequences in the original column order. Values are cast to the
            original column types.
        :param deletes:
            A sequence of event ids to delete.
        :returns:
            A new :class:`.SessionFunnel`.
        """
        if self._id_column is None:
            raise ValueError('update() requires the funnel to have been created with an id_column.')

        deleted_ids = set()

        if deletes is not None:
            for d in deletes:
                deleted_ids.add(self._id_type.cast(d))

        upsert_rows = self._normalize_upserts(upserts)

        # Apply the corrections to the per-user event histories
        user_events = OrderedDict((user, OrderedDict(events)) for user, events in self._user_events.items())
        id_to_user = dict(self._id_to_user)
        affected = set()

        for event_id in deleted_ids:
            user = id_to_user.pop(event_id, None)

            if user is not None:
                user_events[user].pop(event_id, None)
                affected.add(user)

        upsert_map = OrderedDict()

        for row in upsert_rows:
            upsert_map[row[self._id_index]] = row

        for event_id, row in upsert_map.items():
            new_user = row[self._user_index]
            old_user = id_to_user.get(event_id)

            if old_user is not None and old_user != new_user:
                user_events[old_user].pop(event_id, None)
                affected.add(old_user)

            if new_user not in user_events:
                user_events[new_user] = OrderedDict()

            user_events[new_user][event_id] = row
            id_to_user[event_id] = new_user
            affected.add(new_user)

        # Drop users left without events
        user_events = OrderedDict((user, events) for user, events in user_events.items() if events)

        # Rebuild the source rows: replacements stay in place, deletions are
        # removed and insertions are appended
        remaining = OrderedDict(upsert_map)
        source_rows = []

        for row in self._source_rows:
            event_id = row[self._id_index]

            if event_id in deleted_ids:
                continue

            if event_id in upsert_map:
                source_rows.append(upsert_map[event_id])
                remaining.pop(event_id, None)
            else:
                source_rows.append(row)

        source_rows.extend(remaining.values())

        # Recompute the full history of the affected users only
        user_sessions = OrderedDict(self._user_sessions)
        event_session = dict(self._event_session)

        for user in affected:
            user_sessions.pop(user, None)

            old_events = self._user_events.get(user)

            if old_events:
                for event_id in old_events:
                    event_session.pop(event_id, None)

        for user in affected:
            events = user_events.get(user)

            if not events:
                continue

            records, attribution = self._compute_user(user, list(events.items()))

            if records:
                user_sessions[user] = records

            for event_id, session_id in attribution:
                event_session[event_id] = session_id

        # Order the sessions by first appearance of the user
        user_sessions = OrderedDict(
            (user, user_sessions[user]) for user in user_events if user in user_sessions
        )

        source_rows = tuple(source_rows)
        row_sessions = tuple(event_session.get(row[self._id_index]) for row in source_rows)

        # Spawn the corrected funnel, sharing the immutable configuration
        new = self.__class__.__new__(self.__class__)
        new.__dict__.update(self.__dict__)
        new._source_rows = source_rows
        new._user_events = user_events
        new._id_to_user = id_to_user
        new._user_sessions = user_sessions
        new._event_session = event_session
        new._row_sessions = row_sessions
        new._affected_users = frozenset(affected)
        new._snapshots = self._snapshots + (self._report_table,)

        new._build_tables()

        return new

    def _normalize_upserts(self, upserts):
        """
        Normalize upsert rows to a list of value tuples in the original
        column order, cast to the original column types.
        """
        if upserts is None:
            return []

        if isinstance(upserts, Table):
            missing = [name for name in self._column_names if name not in upserts.column_names]
            extra = [name for name in upserts.column_names if name not in self._column_names]

            if missing or extra:
                raise ValueError(
                    'Upserts must have the same columns as the events table. '
                    'Missing: %s. Extra: %s.' % (missing, extra)
                )

            order = [upserts.column_names.index(name) for name in self._column_names]
            raw_rows = [tuple(row[i] for i in order) for row in upserts.rows]
        else:
            raw_rows = [tuple(row) for row in upserts]

        casts = [column_type.cast for column_type in self._column_types]
        width = len(self._column_names)
        rows = []

        for raw in raw_rows:
            if len(raw) != width:
                raise ValueError(
                    'Upsert row %s has %i values, but the events table has %i columns.'
                    % (raw, len(raw), width)
                )

            row = tuple(casts[i](value) for i, value in enumerate(raw))

            if row[self._id_index] is None:
                raise ValueError('Event ids can not be null.')

            rows.append(row)

        return rows
