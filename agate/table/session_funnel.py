from agate.funnel import SessionFunnel


def session_funnel(self, user_column, time_column, event_column, steps, gap, window,
                   id_column=None, precision=2):
    """
    Compute a correctable session funnel over this table of events.

    Sessions are formed per user from all activities: two adjacent events of a
    user belong to the same session when their interval does not exceed
    :code:`gap`. Within each session an ordered chain of :code:`steps` is
    matched such that every step occurs within :code:`window` of the chain's
    first step. A single moment in time never advances two steps.

    The returned :class:`.SessionFunnel` exposes the results as native
    :class:`.Table` instances: :attr:`.SessionFunnel.events` (event
    attribution), :attr:`.SessionFunnel.sessions` (session progress) and
    :attr:`.SessionFunnel.report` (per-step reach counts and conversion rates
    by session start date, sessions being the unit of counting). Corrections
    (backfilled, changed or deleted events) can be applied with
    :meth:`.SessionFunnel.update`, which recomputes only the affected users.

    :param user_column:
        The name of the column identifying the user who performed each event.
    :param time_column:
        The name of the column holding each event's time. Must be of type
        :class:`.DateTime` or :class:`.Date`.
    :param event_column:
        The name of the column holding each event's behavior, matched against
        :code:`steps`.
    :param steps:
        A sequence of event values naming the funnel steps in order.
    :param gap:
        A :class:`datetime.timedelta`: the maximum interval between adjacent
        events of a user within one session.
    :param window:
        A :class:`datetime.timedelta`: the maximum interval between the first
        and last step of a chain.
    :param id_column:
        The name of a column uniquely identifying each event. Required to
        apply corrections with :meth:`.SessionFunnel.update`.
    :param precision:
        The number of decimal places conversion rates are rounded to.
    :returns:
        A :class:`.SessionFunnel`.
    """
    return SessionFunnel(
        self, user_column, time_column, event_column, steps, gap, window,
        id_column=id_column, precision=precision
    )
