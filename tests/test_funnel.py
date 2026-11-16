import datetime
from decimal import Decimal

from agate import SessionFunnel, Table
from agate.data_types import Date, DateTime, Number, Text
from agate.testcase import AgateTestCase


class TestSessionFunnel(AgateTestCase):
    def setUp(self):
        self.rows = (
            # u1: one full chain in a single session
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 10), 'cart'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 10, 20), 'buy'),
            # u1: a second session (gap of 90 minutes > 30)
            (4, 'u1', datetime.datetime(2026, 1, 1, 11, 50), 'view'),
            # u2: a non-step event keeps the session alive
            (5, 'u2', datetime.datetime(2026, 1, 1, 9, 0), 'view'),
            (6, 'u2', datetime.datetime(2026, 1, 1, 9, 5), 'other'),
            (7, 'u2', datetime.datetime(2026, 1, 1, 9, 8), 'cart'),
            # u2: a session on another day
            (8, 'u2', datetime.datetime(2026, 1, 2, 8, 0), 'view'),
        )

        self.column_names = ['id', 'user', 'ts', 'event']
        self.column_types = [Number(), Text(), DateTime(), Text()]

        self.table = Table(self.rows, self.column_names, self.column_types)

    def funnel(self, table=None, **kwargs):
        table = table if table is not None else self.table

        args = dict(
            user_column='user',
            time_column='ts',
            event_column='event',
            steps=['view', 'cart', 'buy'],
            gap=datetime.timedelta(minutes=30),
            window=datetime.timedelta(days=1),
            id_column='id',
            precision=2,
        )
        args.update(kwargs)

        return table.session_funnel(**args)

    def test_returns_session_funnel(self):
        funnel = self.funnel()

        self.assertIsInstance(funnel, SessionFunnel)
        self.assertIsInstance(funnel.events, Table)
        self.assertIsInstance(funnel.sessions, Table)
        self.assertIsInstance(funnel.report, Table)

    def test_events_attribution(self):
        funnel = self.funnel()
        events = funnel.events

        self.assertColumnNames(events, ['id', 'user', 'ts', 'event', 'session_id'])
        self.assertColumnTypes(events, [Number, Text, DateTime, Text, Text])

        self.assertSequenceEqual(
            events.columns['session_id'].values(),
            ('u1:1', 'u1:1', 'u1:1', 'u1:2', 'u2:1', 'u2:1', 'u2:1', 'u2:2')
        )

    def test_events_preserve_values_and_types(self):
        funnel = self.funnel()
        events = funnel.events

        for original, attributed in zip(self.table.rows, events.rows):
            self.assertSequenceEqual(attributed.values()[:4], original.values())

        self.assertIsInstance(events.rows[0]['ts'], datetime.datetime)
        self.assertIsInstance(events.rows[0]['id'], Decimal)

    def test_sessions(self):
        funnel = self.funnel()
        sessions = funnel.sessions

        self.assertColumnNames(sessions, ['session_id', 'user', 'start', 'end', 'event_count', 'step_reached'])
        self.assertColumnTypes(sessions, [Text, Text, DateTime, DateTime, Number, Number])
        self.assertRowNames(sessions, ('u1:1', 'u1:2', 'u2:1', 'u2:2'))

        self.assertSequenceEqual(
            sessions.columns['step_reached'].values(),
            (Decimal('3'), Decimal('1'), Decimal('2'), Decimal('1'))
        )
        self.assertSequenceEqual(
            sessions.columns['event_count'].values(),
            (Decimal('3'), Decimal('1'), Decimal('3'), Decimal('1'))
        )

        row = sessions.rows['u1:1']
        self.assertEqual(row['start'], datetime.datetime(2026, 1, 1, 10, 0))
        self.assertEqual(row['end'], datetime.datetime(2026, 1, 1, 10, 20))
        self.assertEqual(row['user'], 'u1')

    def test_report(self):
        funnel = self.funnel()
        report = funnel.report

        self.assertColumnNames(
            report,
            ['date', 'view', 'view_rate', 'cart', 'cart_rate', 'buy', 'buy_rate']
        )
        self.assertColumnTypes(report, [Date, Number, Number, Number, Number, Number, Number])

        self.assertSequenceEqual(
            report.columns['date'].values(),
            (datetime.date(2026, 1, 1), datetime.date(2026, 1, 2))
        )

        day1 = report.rows[0]
        self.assertEqual(day1['view'], Decimal('3'))
        self.assertEqual(day1['cart'], Decimal('2'))
        self.assertEqual(day1['buy'], Decimal('1'))
        self.assertEqual(day1['view_rate'], Decimal('1.00'))
        self.assertEqual(day1['cart_rate'], Decimal('0.67'))
        self.assertEqual(day1['buy_rate'], Decimal('0.33'))

        day2 = report.rows[1]
        self.assertEqual(day2['view'], Decimal('1'))
        self.assertEqual(day2['cart'], Decimal('0'))
        self.assertEqual(day2['cart_rate'], Decimal('0'))

    def test_report_counts_sessions_not_events(self):
        # Two full chains inside a single session still count once
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 5), 'cart'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 10, 10), 'view'),
            (4, 'u1', datetime.datetime(2026, 1, 1, 10, 15), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'cart'])

        row = funnel.report.rows[0]
        self.assertEqual(row['view'], Decimal('1'))
        self.assertEqual(row['cart'], Decimal('1'))

    def test_steps_must_be_ordered(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'cart'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 5), 'view'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'cart'])

        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('1'))

    def test_all_activities_divide_sessions(self):
        # A non-step event extends the session; without it the gap would split
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 20), 'other'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 10, 40), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'cart'])

        self.assertEqual(len(funnel.sessions.rows), 1)
        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))

    def test_gap_boundary_is_inclusive(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 30), 'cart'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 11, 0, 0, 1), 'view'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'cart'])

        # Exactly 30 minutes apart: same session; one microsecond more: split
        self.assertSequenceEqual(
            funnel.events.columns['session_id'].values(),
            ('u1:1', 'u1:1', 'u1:2')
        )

    def test_same_instant_can_not_advance_two_steps(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'cart'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'buy'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table)

        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('1'))

    def test_same_instant_repeated_step(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 10, 1), 'view'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'view'])

        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))

    def test_window_limits_chain(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 31), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(
            table,
            steps=['view', 'cart'],
            gap=datetime.timedelta(hours=1),
            window=datetime.timedelta(minutes=30),
        )

        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('1'))

    def test_window_boundary_is_inclusive(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 30), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(
            table,
            steps=['view', 'cart'],
            gap=datetime.timedelta(hours=1),
            window=datetime.timedelta(minutes=30),
        )

        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))

    def test_window_restart_finds_later_chain(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 50), 'cart'),
            (3, 'u1', datetime.datetime(2026, 1, 1, 11, 0), 'view'),
            (4, 'u1', datetime.datetime(2026, 1, 1, 11, 10), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(
            table,
            steps=['view', 'cart'],
            gap=datetime.timedelta(hours=2),
            window=datetime.timedelta(minutes=30),
        )

        # The first chain dies at 10:50, but a valid chain starts at 11:00
        self.assertEqual(len(funnel.sessions.rows), 1)
        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))

    def test_null_time_event_has_null_session(self):
        rows = self.rows + ((9, 'u1', None, 'view'),)
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table)

        self.assertIsNone(funnel.events.rows[8]['session_id'])
        self.assertEqual(len(funnel.sessions.rows), 4)

    def test_date_time_column(self):
        rows = (
            (1, 'u1', datetime.date(2026, 1, 1), 'view'),
            (2, 'u1', datetime.date(2026, 1, 2), 'cart'),
        )
        table = Table(rows, self.column_names, [Number(), Text(), Date(), Text()])
        funnel = self.funnel(
            table,
            steps=['view', 'cart'],
            gap=datetime.timedelta(days=2),
            window=datetime.timedelta(days=7),
        )

        self.assertColumnTypes(funnel.sessions, [Text, Text, Date, Date, Number, Number])
        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))
        self.assertEqual(funnel.report.rows[0]['date'], datetime.date(2026, 1, 1))

    def test_empty_table(self):
        table = Table([], self.column_names, self.column_types)
        funnel = self.funnel(table)

        self.assertEqual(len(funnel.events.rows), 0)
        self.assertEqual(len(funnel.sessions.rows), 0)
        self.assertEqual(len(funnel.report.rows), 0)
        self.assertColumnNames(
            funnel.report,
            ['date', 'view', 'view_rate', 'cart', 'cart_rate', 'buy', 'buy_rate']
        )

    def test_report_rates_null_without_first_step(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'other'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table)

        row = funnel.report.rows[0]
        self.assertEqual(row['view'], Decimal('0'))
        self.assertIsNone(row['view_rate'])
        self.assertIsNone(row['cart_rate'])

    def test_precision(self):
        rows = tuple(
            (i, 'u%i' % i, datetime.datetime(2026, 1, 1, 10, 0), 'view')
            for i in range(3)
        ) + (
            (10, 'u0', datetime.datetime(2026, 1, 1, 10, 5), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)

        funnel = self.funnel(table, steps=['view', 'cart'], precision=2)
        self.assertEqual(funnel.report.rows[0]['cart_rate'], Decimal('0.33'))

        funnel = self.funnel(table, steps=['view', 'cart'], precision=4)
        self.assertEqual(funnel.report.rows[0]['cart_rate'], Decimal('0.3333'))

    def test_rate_rounded_half_up(self):
        rows = tuple(
            (i, 'u%i' % i, datetime.datetime(2026, 1, 1, 10, 0), 'view')
            for i in range(8)
        ) + (
            (10, 'u0', datetime.datetime(2026, 1, 1, 10, 5), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)
        funnel = self.funnel(table, steps=['view', 'cart'], precision=2)

        # 1/8 = 0.125 rounds half up to 0.13
        self.assertEqual(funnel.report.rows[0]['cart_rate'], Decimal('0.13'))

    def test_steps_cast_to_event_type(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 1),
            (2, 'u1', datetime.datetime(2026, 1, 1, 10, 5), 2),
        )
        table = Table(rows, self.column_names, [Number(), Text(), DateTime(), Number()])
        funnel = self.funnel(table, steps=[1, 2])

        self.assertEqual(funnel.steps, (Decimal('1'), Decimal('2')))
        self.assertEqual(funnel.sessions.rows[0]['step_reached'], Decimal('2'))

    def test_affected_users_initial(self):
        funnel = self.funnel()

        self.assertEqual(funnel.affected_users, frozenset(('u1', 'u2')))

    def test_snapshots_initial(self):
        funnel = self.funnel()

        self.assertSequenceEqual(funnel.snapshots, ())

    def test_invalid_column_names(self):
        with self.assertRaises(ValueError):
            self.funnel(user_column='nope')

        with self.assertRaises(ValueError):
            self.funnel(time_column='nope')

        with self.assertRaises(ValueError):
            self.funnel(event_column='nope')

        with self.assertRaises(ValueError):
            self.funnel(id_column='nope')

    def test_invalid_time_column_type(self):
        with self.assertRaises(ValueError):
            self.funnel(time_column='event')

    def test_invalid_steps(self):
        with self.assertRaises(ValueError):
            self.funnel(steps=[])

        with self.assertRaises(ValueError):
            self.funnel(steps='view')

    def test_invalid_gap_and_window(self):
        with self.assertRaises(ValueError):
            self.funnel(gap=30)

        with self.assertRaises(ValueError):
            self.funnel(window=30)

        with self.assertRaises(ValueError):
            self.funnel(gap=datetime.timedelta(minutes=-1))

        with self.assertRaises(ValueError):
            self.funnel(window=datetime.timedelta(days=-1))

    def test_invalid_precision(self):
        with self.assertRaises(ValueError):
            self.funnel(precision=-1)

        with self.assertRaises(ValueError):
            self.funnel(precision=2.5)

    def test_session_id_column_collision(self):
        table = Table(
            [(1, 'u1', datetime.datetime(2026, 1, 1), 'view', 'x')],
            ['id', 'user', 'ts', 'event', 'session_id'],
            [Number(), Text(), DateTime(), Text(), Text()]
        )

        with self.assertRaises(ValueError):
            self.funnel(table)

    def test_duplicate_event_ids(self):
        rows = (
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
            (1, 'u1', datetime.datetime(2026, 1, 1, 10, 5), 'cart'),
        )
        table = Table(rows, self.column_names, self.column_types)

        with self.assertRaises(ValueError):
            self.funnel(table)

    def test_null_event_id(self):
        rows = (
            (None, 'u1', datetime.datetime(2026, 1, 1, 10, 0), 'view'),
        )
        table = Table(rows, self.column_names, self.column_types)

        with self.assertRaises(ValueError):
            self.funnel(table)

    def test_without_id_column(self):
        funnel = self.funnel(id_column=None)

        self.assertEqual(len(funnel.sessions.rows), 4)
        self.assertSequenceEqual(
            funnel.events.columns['session_id'].values(),
            ('u1:1', 'u1:1', 'u1:1', 'u1:2', 'u2:1', 'u2:1', 'u2:1', 'u2:2')
        )

        with self.assertRaises(ValueError):
            funnel.update(deletes=[1])


class TestSessionFunnelUpdate(AgateTestCase):
    def setUp(self):
        self.rows = (
            # u1: two sessions 70 minutes apart
            (1, 'u1', datetime.datetime(2026, 1, 1, 23, 0), 'view'),
            (2, 'u1', datetime.datetime(2026, 1, 2, 0, 10), 'cart'),
            # u2: one session held together by a middle event
            (3, 'u2', datetime.datetime(2026, 1, 1, 9, 0), 'view'),
            (4, 'u2', datetime.datetime(2026, 1, 1, 9, 20), 'other'),
            (5, 'u2', datetime.datetime(2026, 1, 1, 9, 40), 'cart'),
            # u3: one session, never touched by the corrections below
            (6, 'u3', datetime.datetime(2026, 1, 1, 12, 0), 'view'),
            (7, 'u3', datetime.datetime(2026, 1, 1, 12, 5), 'cart'),
        )

        self.column_names = ['id', 'user', 'ts', 'event']
        self.column_types = [Number(), Text(), DateTime(), Text()]

        self.table = Table(self.rows, self.column_names, self.column_types)

        self.funnel = self.table.session_funnel(
            user_column='user',
            time_column='ts',
            event_column='event',
            steps=['view', 'cart'],
            gap=datetime.timedelta(minutes=30),
            window=datetime.timedelta(days=1),
            id_column='id',
            precision=2,
        )

    def test_initial_state(self):
        self.assertRowNames(
            self.funnel.sessions,
            ('u1:1', 'u1:2', 'u2:1', 'u3:1')
        )
        self.assertSequenceEqual(
            self.funnel.sessions.columns['step_reached'].values(),
            (Decimal('1'), Decimal('0'), Decimal('2'), Decimal('2'))
        )

    def test_backfill_merges_sessions(self):
        # Late-arriving events bridge the gap between u1's two sessions
        updated = self.funnel.update(upserts=[
            (8, 'u1', datetime.datetime(2026, 1, 1, 23, 25), 'other'),
            (9, 'u1', datetime.datetime(2026, 1, 1, 23, 50), 'other'),
        ])

        self.assertRowNames(updated.sessions, ('u1:1', 'u2:1', 'u3:1'))

        session = updated.sessions.rows['u1:1']
        self.assertEqual(session['start'], datetime.datetime(2026, 1, 1, 23, 0))
        self.assertEqual(session['end'], datetime.datetime(2026, 1, 2, 0, 10))
        self.assertEqual(session['event_count'], Decimal('4'))
        self.assertEqual(session['step_reached'], Decimal('2'))

        # The merged session is counted on its start date; the 2026-01-02
        # row is gone rather than merely adjusted
        self.assertSequenceEqual(
            updated.report.columns['date'].values(),
            (datetime.date(2026, 1, 1),)
        )

        row = updated.report.rows[0]
        self.assertEqual(row['view'], Decimal('3'))
        self.assertEqual(row['cart'], Decimal('3'))
        self.assertEqual(row['cart_rate'], Decimal('1.00'))

        # Only the touched user was recomputed
        self.assertEqual(updated.affected_users, frozenset(('u1',)))

        # Inserted events are appended to the events table
        self.assertSequenceEqual(
            updated.events.columns['id'].values(),
            tuple(Decimal(i) for i in (1, 2, 3, 4, 5, 6, 7, 8, 9))
        )
        self.assertSequenceEqual(
            updated.events.columns['session_id'].values(),
            ('u1:1', 'u1:1', 'u2:1', 'u2:1', 'u2:1', 'u3:1', 'u3:1', 'u1:1', 'u1:1')
        )

    def test_delete_splits_session(self):
        # Deleting the middle event splits u2's session in two
        updated = self.funnel.update(deletes=[4])

        self.assertRowNames(updated.sessions, ('u1:1', 'u1:2', 'u2:1', 'u2:2', 'u3:1'))
        self.assertSequenceEqual(
            updated.sessions.columns['step_reached'].values(),
            (Decimal('1'), Decimal('0'), Decimal('1'), Decimal('0'), Decimal('2'))
        )

        row = updated.report.rows[0]
        self.assertEqual(row['view'], Decimal('3'))
        self.assertEqual(row['cart'], Decimal('1'))

        self.assertEqual(updated.affected_users, frozenset(('u2',)))

        # The deleted event is gone from the events table
        self.assertSequenceEqual(
            updated.events.columns['id'].values(),
            tuple(Decimal(i) for i in (1, 2, 3, 5, 6, 7))
        )

    def test_change_time(self):
        # Moving u3's cart event a day later splits its session and moves the
        # new session to another date
        updated = self.funnel.update(upserts=[
            (7, 'u3', datetime.datetime(2026, 1, 2, 12, 5), 'cart'),
        ])

        self.assertRowNames(updated.sessions, ('u1:1', 'u1:2', 'u2:1', 'u3:1', 'u3:2'))
        self.assertSequenceEqual(
            updated.report.columns['date'].values(),
            (datetime.date(2026, 1, 1), datetime.date(2026, 1, 2))
        )

        self.assertEqual(updated.affected_users, frozenset(('u3',)))

        # The replaced event keeps its row position in the events table
        self.assertEqual(updated.events.rows[6]['ts'], datetime.datetime(2026, 1, 2, 12, 5))
        self.assertEqual(updated.events.rows[6]['session_id'], 'u3:2')

    def test_change_user(self):
        # Moving an event to another user recomputes both users
        updated = self.funnel.update(upserts=[
            (2, 'u3', datetime.datetime(2026, 1, 2, 0, 10), 'cart'),
        ])

        self.assertEqual(updated.affected_users, frozenset(('u1', 'u3')))

        self.assertNotIn('u1:2', updated.sessions.rows.keys())
        self.assertEqual(updated.events.rows[1]['user'], 'u3')
        self.assertEqual(updated.events.rows[1]['session_id'], 'u3:2')

        # u2's sessions are untouched
        self.assertEqual(updated.sessions.rows['u2:1']['step_reached'], Decimal('2'))

    def test_change_behavior(self):
        # Changing u1's cart event to a non-step event demotes the session
        updated = self.funnel.update(upserts=[
            (5, 'u2', datetime.datetime(2026, 1, 1, 9, 40), 'other'),
        ])

        self.assertEqual(updated.sessions.rows['u2:1']['step_reached'], Decimal('1'))

        row = updated.report.rows[0]
        self.assertEqual(row['view'], Decimal('3'))
        self.assertEqual(row['cart'], Decimal('1'))

    def test_delete_unknown_id_is_noop(self):
        updated = self.funnel.update(deletes=[999])

        self.assertRowNames(updated.sessions, ('u1:1', 'u1:2', 'u2:1', 'u3:1'))
        self.assertEqual(updated.affected_users, frozenset())

    def test_delete_all_events_of_user(self):
        updated = self.funnel.update(deletes=[6, 7])

        self.assertRowNames(updated.sessions, ('u1:1', 'u1:2', 'u2:1'))
        self.assertNotIn(Decimal('6'), updated.events.columns['id'].values())

        row = updated.report.rows[0]
        self.assertEqual(row['view'], Decimal('2'))
        self.assertEqual(row['cart'], Decimal('1'))
        upserts = Table(
            [('cart', 'u1', datetime.datetime(2026, 1, 1, 23, 20), 8)],
            ['event', 'user', 'ts', 'id'],
            [Text(), Text(), DateTime(), Number()]
        )

        updated = self.funnel.update(upserts=upserts)

        self.assertEqual(updated.sessions.rows['u1:1']['step_reached'], Decimal('2'))
        self.assertEqual(updated.events.rows[7]['session_id'], 'u1:1')

    def test_upserts_cast_to_original_types(self):
        updated = self.funnel.update(upserts=[
            (8, 'u1', '2026-01-01 23:20:00', 'cart'),
        ])

        event = updated.events.rows[7]
        self.assertIsInstance(event['ts'], datetime.datetime)
        self.assertIsInstance(event['id'], Decimal)
        self.assertEqual(event['session_id'], 'u1:1')

    def test_upsert_wrong_width(self):
        with self.assertRaises(ValueError):
            self.funnel.update(upserts=[(8, 'u1')])

    def test_upsert_null_id(self):
        with self.assertRaises(ValueError):
            self.funnel.update(upserts=[(None, 'u1', datetime.datetime(2026, 1, 1), 'view')])

    def test_upsert_table_column_mismatch(self):
        upserts = Table(
            [(8, 'u1')],
            ['id', 'user'],
            [Number(), Text()]
        )

        with self.assertRaises(ValueError):
            self.funnel.update(upserts=upserts)

    def test_delete_then_upsert_same_id(self):
        # Deletes are applied before upserts, so the event is re-inserted
        # (and appended, as a new arrival)
        updated = self.funnel.update(
            deletes=[2],
            upserts=[(2, 'u1', datetime.datetime(2026, 1, 1, 23, 20), 'cart')]
        )

        self.assertEqual(updated.events.rows[6]['id'], Decimal('2'))
        self.assertEqual(updated.sessions.rows['u1:1']['step_reached'], Decimal('2'))

    def test_snapshots_preserved(self):
        before = self.funnel.report

        updated = self.funnel.update(deletes=[4])
        updated_again = updated.update(deletes=[5])

        # The original funnel is unchanged
        self.assertRowNames(self.funnel.sessions, ('u1:1', 'u1:2', 'u2:1', 'u3:1'))
        self.assertIs(self.funnel.report, before)

        # Each update appends the replaced report to the snapshots
        self.assertEqual(len(updated.snapshots), 1)
        self.assertIs(updated.snapshots[0], before)

        self.assertEqual(len(updated_again.snapshots), 2)
        self.assertIs(updated_again.snapshots[0], before)
        self.assertIs(updated_again.snapshots[1], updated.report)

    def test_unaffected_users_keep_session_ids(self):
        updated = self.funnel.update(upserts=[
            (8, 'u1', datetime.datetime(2026, 1, 1, 23, 25), 'other'),
        ])

        # u2 and u3 were not rescanned: their session ids are stable
        self.assertEqual(updated.events.rows[2]['session_id'], 'u2:1')
        self.assertEqual(updated.events.rows[5]['session_id'], 'u3:1')
        self.assertEqual(updated.sessions.rows['u2:1']['start'], datetime.datetime(2026, 1, 1, 9, 0))
        self.assertEqual(updated.sessions.rows['u3:1']['start'], datetime.datetime(2026, 1, 1, 12, 0))

    def test_sequential_updates(self):
        updated = self.funnel.update(upserts=[
            (8, 'u1', datetime.datetime(2026, 1, 1, 23, 25), 'other'),
            (9, 'u1', datetime.datetime(2026, 1, 1, 23, 50), 'other'),
        ])

        self.assertRowNames(updated.sessions, ('u1:1', 'u2:1', 'u3:1'))

        # Splitting the merged session again
        updated = updated.update(deletes=[8, 9])

        self.assertRowNames(updated.sessions, ('u1:1', 'u1:2', 'u2:1', 'u3:1'))
        self.assertSequenceEqual(
            updated.sessions.columns['step_reached'].values(),
            (Decimal('1'), Decimal('0'), Decimal('2'), Decimal('2'))
        )

    def test_update_results_are_native_tables(self):
        updated = self.funnel.update(deletes=[4])

        self.assertIsInstance(updated, SessionFunnel)
        self.assertIsInstance(updated.events, Table)
        self.assertIsInstance(updated.sessions, Table)
        self.assertIsInstance(updated.report, Table)
        self.assertColumnTypes(updated.events, [Number, Text, DateTime, Text, Text])
        self.assertColumnTypes(updated.report, [Date, Number, Number, Number, Number])
