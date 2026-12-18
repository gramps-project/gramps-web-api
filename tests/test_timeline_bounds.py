"""Timeline date bounds retain events whose possible dates overlap."""

from unittest.mock import Mock

import pytest
from gramps.gen.datehandler import parser
from gramps.gen.lib import Event, Person

from gramps_webapi.api.resources.timeline import Timeline


@pytest.mark.parametrize(
    "start,end,event_date,included",
    [
        (None, "about 26 April 1699", "24 November 1671", True),
        (None, "about 26 April 1699", "1800", False),
        ("about 1900", None, "1880", True),
        ("about 1900", None, "1800", False),
        ("1900", "1950", "between 1890 and 1910", True),
        ("1900", "1950", "between 1940 and 1960", True),
        ("1900", "1950", "between 1960 and 1970", False),
        ("1900", "1950", "1900", True),
        ("1900", "1950", "1950", True),
    ],
)
def test_timeline_bound_overlap(start, end, event_date, included):
    timeline = Timeline(Mock(get_event_types=Mock(return_value=[])))
    if start:
        timeline.set_start_date(parser.parse(start))
    if end:
        timeline.set_end_date(parser.parse(end))
    event = Event()
    event.handle = "event"
    event.set_date_object(parser.parse(event_date))
    timeline.add_event((event, Person(), "self", "Family"), relative=True)
    assert bool(timeline.timeline) is included
