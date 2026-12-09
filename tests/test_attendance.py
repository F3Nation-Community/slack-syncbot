from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from handlers.message import _record_attendance_from_message

import json
from unittest.mock import MagicMock, call, patch

from helpers.workspace_settings import (
    attendance_downrange_channel_id,
    attendance_local_channel_ids,
)

from helpers.attendance import parse_downrange_post, parse_local_backblast


def test_parse_local_backblast():
    text = """Backblast!
DATE: 2026-11-29
AO: Test AO
Q: <@UQ123>
PAX: <@UQ123> <@UPAX456>
"""

    result = parse_local_backblast(text)

    assert result is not None
    assert result["ao_name"] == "Test AO"
    assert result["pax_user_ids"] == ["UQ123", "UPAX456"]
    assert result["q_user_ids"] == {"UQ123"}
    assert result["event_type"] == "local"


def test_parse_downrange_post():
    text = """Cross-posted from Test Region
DATE: 2026-11-29
REGION: Test Region
AO: Test AO
Q: TestPax
Cross-posted from Test Region for PAX: TestPax
"""

    result = parse_downrange_post(text)

    assert result is not None
    assert result["region"] == "Test Region"
    assert result["ao_name"] == "Test AO"
    assert result["pax_name"] == "TestPax"
    assert result["is_q"] is True
    assert result["event_type"] == "dr"

def test_attendance_local_channel_ids():
    with (
        patch(
            "helpers.workspace_settings._workspace_id_for_team",
            return_value=1,
        ),
        patch(
            "helpers.workspace_settings.get_raw_workspace_setting",
            return_value=json.dumps(["CLOCAL1", "CLOCAL2"]),
        ),
    ):
        result = attendance_local_channel_ids("TTEST")

    assert result == ["CLOCAL1", "CLOCAL2"]


def test_attendance_downrange_channel_id():
    with (
        patch(
            "helpers.workspace_settings._workspace_id_for_team",
            return_value=1,
        ),
        patch(
            "helpers.workspace_settings.get_raw_workspace_setting",
            return_value="CDOWNRANGE",
        ),
    ):
        result = attendance_downrange_channel_id("TTEST")

    assert result == "CDOWNRANGE"


def test_record_local_attendance_from_message():
    ctx = {
        "channel_id": "CLOCAL1",
        "team_id": "TTEST",
        "ts": "123.456",
        "msg_text": (
            "Backblast!\n"
            "DATE: 2026-11-29\n"
            "AO: Test AO\n"
            "Q: <@UQ123>\n"
            "PAX: <@UQ123> <@UPAX456>"
        ),
    }

    workspace = SimpleNamespace(id=7, team_id="TTEST")
    attendance_event = SimpleNamespace(id=99)

    q_pax = SimpleNamespace(
        slack_user_id="UQ123",
        display_name="Test Q",
        real_name="Test Q",
    )
    pax = SimpleNamespace(
        slack_user_id="UPAX456",
        display_name="Test Pax",
        real_name="Test Pax",
    )

    logger = MagicMock()

    with (
        patch(
            "handlers.message.attendance_local_channel_ids",
            return_value=["CLOCAL1"],
        ),
        patch(
            "handlers.message.attendance_downrange_channel_id",
            return_value=None,
        ),
        patch(
            "handlers.message.DbManager.get_record",
            return_value=workspace,
        ),
        patch(
            "handlers.message.DbManager.find_records",
            side_effect=[[q_pax], [pax]],
        ),
        patch(
            "handlers.message.create_attendance_event",
            return_value=attendance_event,
        ) as create_event,
        patch(
            "handlers.message.add_attendance_entry",
        ) as add_entry,
    ):
        _record_attendance_from_message(ctx, logger)

    create_event.assert_called_once()

    assert add_entry.call_count == 2
    assert add_entry.call_args_list == [
        call(
            attendance_event_id=99,
            workspace_id=7,
            slack_user_id="UQ123",
            display_name="Test Q",
            is_q=True,
        ),
        call(
            attendance_event_id=99,
            workspace_id=7,
            slack_user_id="UPAX456",
            display_name="Test Pax",
            is_q=False,
        ),
    ]


def test_record_downrange_attendance_from_message():
    ctx = {
        "channel_id": "CDOWNRANGE",
        "team_id": "TTEST",
        "ts": "456.789",
        "msg_text": (
            "Cross-posted from Test Region\n"
            "DATE: 2026-11-29\n"
            "REGION: Test Region\n"
            "AO: Test AO\n"
            "Q: TestPax\n"
            "Cross-posted from Test Region for PAX: TestPax"
        ),
    }

    workspace = SimpleNamespace(id=7, team_id="TTEST")
    attendance_event = SimpleNamespace(id=101)

    pax = SimpleNamespace(
        slack_user_id="UTESTPAX",
        display_name="TestPax",
        real_name="Test Pax",
    )

    logger = MagicMock()

    with (
        patch(
            "handlers.message.attendance_local_channel_ids",
            return_value=[],
        ),
        patch(
            "handlers.message.attendance_downrange_channel_id",
            return_value="CDOWNRANGE",
        ),
        patch(
            "handlers.message.DbManager.get_record",
            return_value=workspace,
        ),
        patch(
            "handlers.message.find_workspace_pax",
            return_value=pax,
        ),
        patch(
            "handlers.message.create_attendance_event",
            return_value=attendance_event,
        ) as create_event,
        patch(
            "handlers.message.add_attendance_entry",
        ) as add_entry,
    ):
        _record_attendance_from_message(ctx, logger)

    create_event.assert_called_once()

    add_entry.assert_called_once_with(
        attendance_event_id=101,
        workspace_id=7,
        slack_user_id="UTESTPAX",
        display_name="TestPax",
        is_q=True,
    )


def test_unconfigured_channel_does_not_record_attendance():
    ctx = {
        "channel_id": "COTHER",
        "team_id": "TTEST",
        "ts": "789.123",
        "msg_text": (
            "Backblast!\n"
            "DATE: 2026-11-29\n"
            "AO: Test AO\n"
            "PAX: <@UPAX456>"
        ),
    }

    logger = MagicMock()

    with (
        patch(
            "handlers.message.attendance_local_channel_ids",
            return_value=["CLOCAL1"],
        ),
        patch(
            "handlers.message.attendance_downrange_channel_id",
            return_value="CDOWNRANGE",
        ),
        patch(
            "handlers.message.DbManager.get_record",
        ) as get_workspace,
        patch(
            "handlers.message.create_attendance_event",
        ) as create_event,
        patch(
            "handlers.message.add_attendance_entry",
        ) as add_entry,
    ):
        _record_attendance_from_message(ctx, logger)

    get_workspace.assert_not_called()
    create_event.assert_not_called()
    add_entry.assert_not_called()