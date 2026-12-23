"""Forwards, app attachments, and link previews: built, posted, edited, and rewritten."""

from __future__ import annotations

import copy
import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_HOST", "localhost")
os.environ.setdefault("DATABASE_USER", "root")
os.environ.setdefault("DATABASE_PASSWORD", "test")
os.environ.setdefault("DATABASE_SCHEMA", "syncbot")
os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-0-0")

import pytest  # noqa: E402
from slack_sdk.errors import SlackApiError  # noqa: E402

from federation.deliver import build_remote_envelope  # noqa: E402
from handlers.message import _build_file_context, respond_to_message_event  # noqa: E402
from helpers.message_blocks import (  # noqa: E402
    NOTE_COPY_DIFFERS,
    NOTE_QUOTE_LEFT_OUT,
    append_link_lines,
    build_attachments_for_sync,
    build_content_blocks_for_sync,
    build_share_container_blocks,
    get_share_files,
    rewrite_attachments,
    rewrite_content_blocks,
    text_from_attachments,
)
from helpers.slack_api import post_message  # noqa: E402
from helpers.slack_write import slack_write_create, slack_write_edit  # noqa: E402
from helpers.user_map import rewrite_envelope_channel_refs  # noqa: E402
from tests.event_fixtures import FORWARD_PERMALINK, forwarded_app_post_body  # noqa: E402


def _share(**overrides):
    attachment = copy.deepcopy(forwarded_app_post_body()["event"]["attachments"][0])
    attachment.update(overrides)
    return attachment


def _source_photo(file_id, name, mimetype="image/jpeg"):
    return {
        "id": file_id,
        "name": name,
        "mode": "hosted",
        "mimetype": mimetype,
        "url_private": f"https://files.slack.com/files-pri/T0WORKSPACEA-{file_id}/{name}",
    }


_PDF = _source_photo("F0NOTES001", "notes.pdf", "application/pdf")


def _card():
    return build_attachments_for_sync([_share()])[0]


def _quote_container(blocks):
    return next(block for block in blocks if block.get("type") == "container")


def _quote_title(blocks):
    return _quote_container(blocks)["rich_text_title"]["elements"][0]["elements"][0]


def _quote_place(blocks):
    return blocks[0]


class TestShareCard:
    def test_card_from_the_captured_forward(self):
        cards = build_attachments_for_sync([_share()])

        assert len(cards) == 1
        card = cards[0]
        assert set(card) == {
            "fallback",
            "blocks",
            "author_user_id",
            "author_icon",
            "from_url",
            "message_link",
            "quoted_date",
        }
        assert card["author_user_id"] == ""
        assert not card["fallback"].startswith("[November")
        assert "Report" in card["fallback"]
        assert "Ada Lovelace" not in card["fallback"]
        body = card["blocks"]
        assert card["quoted_date"] == "Nov 4, 2026"
        assert "Ada Lovelace" not in str(body)
        assert FORWARD_PERMALINK not in str(body)
        assert card["from_url"] == FORWARD_PERMALINK
        assert card["author_icon"] == "https://s3-us-west-2.amazonaws.com/slack-files2/bot_icons/2026-03-25/1_48.png"
        assert [block["type"] for block in body] == ["section", "rich_text", "image"]
        assert body[2] == {
            "type": "image",
            "image_url": "https://images.example.com/report.png",
            "alt_text": "Report",
        }

    def test_a_forward_with_only_text_quotes_it_as_a_section(self):
        share = _share(author_name="Ada Lovelace", channel_id="D0DIRECT", text="hello there", blocks=[])
        share.pop("author_subname")

        card = build_attachments_for_sync([share])[0]

        assert card["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "hello there"}}]
        assert "Ada Lovelace" not in str(card)

    def test_message_blocks_are_the_body_when_the_share_has_no_blocks(self):
        rich = {
            "type": "rich_text",
            "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "hi"}]}],
        }
        share = _share(text="", blocks=[], message_blocks=[{"message": {"blocks": [rich]}}])

        blocks = build_attachments_for_sync([share])[0]["blocks"]

        assert blocks[-1] == rich

    def test_broadcasts_in_a_share_do_not_ping(self):
        share = _share(
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": "<!here> read this"}},
                {
                    "type": "rich_text",
                    "elements": [
                        {"type": "rich_text_section", "elements": [{"type": "broadcast", "range": "channel"}]}
                    ],
                },
            ],
            fallback="<!everyone> read this",
        )

        card = build_attachments_for_sync([share])[0]

        assert card["blocks"][0]["text"]["text"] == "@here read this"
        assert card["blocks"][1]["elements"][0]["elements"][0] == {"type": "text", "text": "@channel"}
        assert "<!everyone>" not in card["fallback"]
        assert "@everyone" not in card["fallback"]

    def test_card_words_for_text_only_posts(self):
        words = text_from_attachments([_card()])

        assert "Ada Lovelace" not in words
        assert "<#C0GENERAL>" in words
        assert "*Report! Morning*" in words
        assert "All good." in words
        assert "Slack Conversation" not in words


class TestOtherAttachments:
    def test_image_blocks_keep_only_input_keys(self):
        raw = _share()["blocks"][2]

        assert build_content_blocks_for_sync([raw]) == [
            {"type": "image", "image_url": "https://images.example.com/report.png", "alt_text": "Report"}
        ]

    def test_app_attachment_keeps_documented_fields_and_an_integer_ts(self):
        raw = {
            "pretext": "Deploy",
            "title": "Build 42",
            "title_link": "https://ci.example.com/42",
            "text": "<!here> deployed",
            "fields": [{"title": "Env", "value": "prod", "short": True}],
            "footer": "CI",
            "footer_icon": "https://files.slack.com/files-pri/T1-F1/icon.png",
            "author_icon": "https://ci.example.com/icon.png",
            "color": "good",
            "ts": "1733497200.423469",
            "actions": [{"type": "button", "text": "Retry"}],
            "callback_id": "retry",
        }

        built = build_attachments_for_sync([raw])[0]

        assert built["ts"] == 1733497200
        assert built["text"] == "<!here> deployed"
        assert built["fields"] == [{"title": "Env", "value": "prod", "short": True}]
        assert built["author_icon"] == "https://ci.example.com/icon.png"
        assert "footer_icon" not in built
        assert "actions" not in built
        assert "callback_id" not in built
        assert "ts" not in build_attachments_for_sync([{"text": "x", "ts": "soon"}])[0]

    def test_link_preview_shows_its_service_and_is_not_an_image(self):
        preview = {
            "original_url": "https://example.com/post",
            "from_url": "https://example.com/post",
            "service_name": "Example",
            "service_icon": "https://example.com/favicon.png",
            "title": "A post",
            "title_link": "https://example.com/post",
            "text": "About the post",
            "thumb_url": "https://example.com/thumb.png",
        }
        body = {"event": {"type": "message", "subtype": "message_changed", "message": {"attachments": [preview]}}}

        built = build_attachments_for_sync([preview])[0]
        photo_blocks, _files = _build_file_context(body, MagicMock(), MagicMock())

        assert built["author_name"] == "Example"
        assert built["author_icon"] == "https://example.com/favicon.png"
        assert built["thumb_url"] == "https://example.com/thumb.png"
        assert photo_blocks == []

    def test_giphy_stays_an_image_block(self):
        gif = {"image_url": "https://media.giphy.com/media/x/giphy.gif", "fallback": "cat.gif"}
        body = {"event": {"type": "message", "attachments": [gif]}}

        photo_blocks, _files = _build_file_context(body, MagicMock(), MagicMock())

        assert build_attachments_for_sync([gif]) == []
        assert photo_blocks[0]["image_url"] == "https://media.giphy.com/media/x/giphy.gif"


def _handler_patches(stack: ExitStack, **extra):
    patches = {
        "handlers.message._is_own_bot_message": False,
        "handlers.message.helpers.has_channel_sync": True,
        "handlers.message.helpers.origin_publishes_anywhere": True,
        "handlers.message.helpers.iter_publish_targets": [object()],
        "handlers.message.helpers.post_meta_exists_for_channel_ts": False,
        "handlers.message.helpers.check_pending_event": False,
        "handlers.message.helpers.parse_mentioned_users": [],
    }
    patches.update(extra)
    mocks = {}
    for target, value in patches.items():
        mocks[target] = stack.enter_context(patch(target, return_value=value))
    stack.enter_context(patch("handlers.message.run_claimed", side_effect=lambda _body, fn: fn()))
    mocks["new_post"] = stack.enter_context(patch("handlers.message._handle_new_post"))
    mocks["edit"] = stack.enter_context(patch("handlers.message._handle_message_edit"))
    mocks["notify"] = stack.enter_context(patch("handlers.message.helpers.notify_source_user_error"))
    mocks["warn"] = stack.enter_context(patch("handlers.message.log_warning"))
    return mocks


def _run(body, **extra):
    with ExitStack() as stack:
        mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], []), **extra})
        respond_to_message_event(body, MagicMock(), MagicMock(), {})
    return mocks


def _link_preview_body(text, blocks=None, *, subtype=None):
    """A message holding a link to another message, with Slack's preview of it."""
    body = forwarded_app_post_body(text=text, subtype=subtype)
    event = body["event"]
    preview = event["attachments"][0]
    preview.pop("is_share")
    preview["original_url"] = FORWARD_PERMALINK
    if blocks is not None:
        event["blocks"] = blocks
    if subtype == "message_changed":
        body["event"] = {"type": "message", "subtype": subtype, "channel": event["channel"], "message": event}
    return body


def _mention_block(url, label):
    element = {"type": "message_mention", "url": url, "text": label, "channel_id": "C0GENERAL"}
    if label != url:
        element = {"type": "link", "url": url, "text": label}
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [element]}]}


class TestForwardHandler:
    def test_a_forward_keeps_the_comment_as_its_text_and_gets_a_card(self):
        for comment in ("", "please read"):
            mocks = _run(forwarded_app_post_body(text=comment))

            mocks["new_post"].assert_called_once()
            ctx = mocks["new_post"].call_args.args[3]
            assert (ctx["msg_text"] or "").strip() == comment
            assert FORWARD_PERMALINK not in (ctx["msg_text"] or "")
            assert ctx["attachments"][0]["from_url"] == FORWARD_PERMALINK
            mention_text = mocks["handlers.message.helpers.parse_mentioned_users"].call_args.args[0]
            assert "<@U0ADA>" in mention_text
            mocks["notify"].assert_not_called()

    def test_a_rich_text_comment_stays_the_body(self):
        comment = {
            "type": "rich_text",
            "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "please read"}]}],
        }
        body = forwarded_app_post_body(text="please read")
        body["event"]["blocks"] = [comment]

        ctx = _run(body)["new_post"].call_args.args[3]

        assert ctx["content_blocks"] == [comment]
        assert FORWARD_PERMALINK not in str(ctx["content_blocks"])

    def test_an_edited_forward_keeps_the_comment_and_the_card(self):
        body = forwarded_app_post_body(text="please read")
        event = body["event"]
        body["event"] = {"type": "message", "subtype": "message_changed", "channel": event["channel"], "message": event}

        ctx = _run(body)["edit"].call_args.args[2]

        assert ctx["msg_text"] == "please read"
        assert FORWARD_PERMALINK not in ctx["msg_text"]
        assert ctx["attachments"][0]["from_url"] == FORWARD_PERMALINK

    def test_a_bare_message_link_gets_the_same_card_as_a_forward(self):
        text = f"see <{FORWARD_PERMALINK}|{FORWARD_PERMALINK}>"
        forward_card = build_attachments_for_sync([_share()])[0]
        for subtype, handler, ctx_arg in ((None, "new_post", 3), ("message_changed", "edit", 2)):
            body = _link_preview_body(text, [_mention_block(FORWARD_PERMALINK, FORWARD_PERMALINK)], subtype=subtype)

            ctx = _run(body)[handler].call_args.args[ctx_arg]

            assert ctx["attachments"] == [forward_card]
            assert ctx["msg_text"] == text
            assert ctx["msg_text"].count(FORWARD_PERMALINK) == 2

    def test_a_link_with_the_authors_own_words_gets_no_card(self):
        text = f"see <{FORWARD_PERMALINK}|the morning report>"
        body = _link_preview_body(text, [_mention_block(FORWARD_PERMALINK, "the morning report")])

        ctx = _run(body)["new_post"].call_args.args[3]

        assert ctx["attachments"] == []
        assert ctx["msg_text"] == text
        assert ctx["content_blocks"][0]["elements"][0]["elements"][0]["text"] == "the morning report"

    def test_a_link_both_worded_and_bare_keeps_its_card(self):
        text = f"see <{FORWARD_PERMALINK}|the report> and <{FORWARD_PERMALINK}?thread_ts=1.0&cid=C0GENERAL>"
        body = _link_preview_body(text)

        assert len(_run(body)["new_post"].call_args.args[3]["attachments"]) == 1

    def test_a_quote_image_already_downloaded_is_not_added_again(self):
        body = forwarded_app_post_body()
        body["event"]["attachments"][0]["files"] = [_source_photo("F0PHOTO123", "photo.png", "image/png")]
        already = [{"path": "/tmp/photo.png", "name": "photo.png", "slack_file_id": "F0PHOTO123"}]
        with ExitStack() as stack:
            mocks = _handler_patches(
                stack,
                **{"handlers.message._build_file_context": ([], already)},
            )
            download = stack.enter_context(patch("handlers.message._download_forward_files"))
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        download.assert_not_called()
        assert mocks["new_post"].call_args.args[5] == already

    def test_an_edit_downloads_only_the_photos_its_preview_brings(self):
        photo = _source_photo("F0PHOTO123", "photo.jpg")
        body = _link_preview_body(f"see <{FORWARD_PERMALINK}>", subtype="message_changed")
        body["event"]["message"]["attachments"][0]["files"] = [_PDF, photo]
        downloaded = [{"path": "/tmp/photo.jpg", "name": "photo.jpg", "slack_file_id": "F0PHOTO123"}]
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            download = stack.enter_context(patch("handlers.message._download_forward_files", return_value=downloaded))
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        assert download.call_args.args[0] == [photo]
        assert mocks["edit"].call_args.args[4] == downloaded
        assert not mocks["edit"].call_args.args[2].get("files_failed")

    def test_a_quoted_file_no_block_can_show_is_left_to_the_original(self):
        """It is not downloaded, and leaving it out is not a failure the author hears about."""
        body = forwarded_app_post_body(text="please read")
        body["event"]["attachments"][0]["files"] = [_PDF]
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            download = stack.enter_context(patch("handlers.message._download_forward_files"))
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        download.assert_not_called()
        ctx = mocks["new_post"].call_args.args[3]
        assert mocks["new_post"].call_args.args[5] == []
        assert ctx["attachments"][0]["left_out"] is True
        assert not ctx.get("files_failed")
        assert ctx["msg_text"] == "please read"

    @pytest.mark.parametrize("is_edit", [False, True])
    def test_an_edit_reads_the_quotes_photos_and_not_the_messages_own(self, is_edit):
        """The create attached the message's own files to the copy, and an edit leaves them there."""
        own = {"type": "image", "slack_file": {"id": "F0MINE0001"}, "alt_text": "mine"}
        body = forwarded_app_post_body(text="please read")
        event = {**body["event"], "attachments": [_quote_with_inline_image()], "blocks": [own], "subtype": "file_share"}
        if is_edit:
            event = {"type": "message", "subtype": "message_changed", "channel": event["channel"], "message": event}
        body["event"] = event
        client = MagicMock()
        client.files_info.side_effect = lambda file: {"file": _source_photo(file, "photo.jpg")}
        with ExitStack() as stack:
            mocks = _handler_patches(stack)
            stack.enter_context(
                patch(
                    "handlers.message.helpers.download_slack_files",
                    side_effect=lambda files, *_args, **_kwargs: [{"slack_file_id": item["id"]} for item in files],
                )
            )
            respond_to_message_event(body, client, MagicMock(), {})

        files = mocks["edit"].call_args.args[4] if is_edit else mocks["new_post"].call_args.args[5]
        expected = ["F0PHOTO123"] if is_edit else ["F0MINE0001", "F0PHOTO123"]
        assert [item["slack_file_id"] for item in files] == expected
        assert [call.kwargs["file"] for call in client.files_info.call_args_list] == expected

    def test_an_unreadable_preview_photo_on_an_edit_tells_the_author(self):
        body = _link_preview_body(f"see <{FORWARD_PERMALINK}>", subtype="message_changed")
        body["event"]["message"]["attachments"][0]["files"] = [_source_photo("F0PHOTO123", "photo.jpg")]
        with ExitStack() as stack:
            mocks = _handler_patches(
                stack,
                **{
                    "handlers.message._build_file_context": ([], []),
                    "handlers.message.helpers.download_slack_files": [],
                    "handlers.message.helpers.get_user_token": None,
                },
            )
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        ctx = mocks["edit"].call_args.args[2]
        assert ctx["files_failed"] is True
        # The note is for a new copy. An edit keeps the author's words as written.
        assert NOTE_COPY_DIFFERS not in ctx["msg_text"]

    def test_an_unreadable_forward_photo_is_marked_and_the_card_still_posts(self):
        body = forwarded_app_post_body()
        body["event"]["attachments"][0]["files"] = [_source_photo("F0PHOTO123", "photo.jpg")]
        with ExitStack() as stack:
            mocks = _handler_patches(
                stack,
                **{
                    "handlers.message._build_file_context": ([], []),
                    "handlers.message.helpers.download_slack_files": [],
                    "handlers.message.helpers.get_user_token": None,
                },
            )
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        mocks["new_post"].assert_called_once()
        ctx = mocks["new_post"].call_args.args[3]
        assert ctx["files_failed"] is True
        assert ctx["msg_text"].endswith(f"_{NOTE_COPY_DIFFERS}_")
        # The one DM goes out after fan-out, from the post handler.
        mocks["notify"].assert_not_called()

    @pytest.mark.parametrize("known_by", ["id", "url"])
    def test_a_photo_the_bot_cannot_read_is_read_with_the_forwarders_token(self, tmp_path, caplog, known_by):
        """The bot's failed read is not an error in the log, because the photo still reaches the copy."""
        photo = _source_photo("F0PHOTO123", "photo.jpg")
        body = forwarded_app_post_body()
        body["event"]["attachments"][0]["files"] = [photo] if known_by == "url" else []
        body["event"]["attachments"][0]["blocks"] = [
            {"type": "image", "slack_file": {"id": "F0PHOTO123"}, "alt_text": "photo"}
        ]
        bot, person = MagicMock(token="xoxb-bot"), MagicMock(token="xoxp-forwarder")
        bot.files_info.side_effect = SlackApiError("refused", {"ok": False, "error": "file_not_found"})
        person.files_info.return_value = {"file": photo}

        def fetch(_url, *, headers):
            if headers != {"Authorization": "Bearer xoxp-forwarder"}:
                raise PermissionError("not in the Channel")
            return "ab" * 32, 5, str(tmp_path / "photo.jpg")

        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message.helpers.get_user_token": "xoxp-forwarder"})
            web_client = stack.enter_context(patch("handlers.message.WebClient", return_value=person))
            stack.enter_context(patch("helpers.files.lookup_slack_file_id", return_value=None))
            stack.enter_context(patch("helpers.files.remember_slack_file_id"))
            stack.enter_context(patch("helpers.files._download_and_hash", side_effect=fetch))
            respond_to_message_event(body, bot, MagicMock(), {})

        mocks["handlers.message.helpers.get_user_token"].assert_called_once_with("T0WORKSPACEA", "U0ADA")
        web_client.assert_called_once_with(token="xoxp-forwarder")
        mocks["notify"].assert_not_called()
        assert [item["slack_file_id"] for item in mocks["new_post"].call_args.args[5]] == ["F0PHOTO123"]
        assert not mocks["new_post"].call_args.args[3].get("files_failed")
        assert [record.message for record in caplog.records if record.levelname == "ERROR"] == []

    def test_a_photo_nobody_can_read_is_an_error_in_the_log(self, caplog):
        body = forwarded_app_post_body()
        body["event"]["attachments"][0]["blocks"] = [
            {"type": "image", "slack_file": {"id": "F0PHOTO123"}, "alt_text": "photo"}
        ]
        client = MagicMock()
        client.files_info.side_effect = SlackApiError("refused", {"ok": False, "error": "file_not_found"})
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message.helpers.get_user_token": None})
            respond_to_message_event(body, client, MagicMock(), {})

        assert mocks["new_post"].call_args.args[3]["files_failed"] is True
        assert [record.message for record in caplog.records if record.levelname == "ERROR"] == ["file_share_failed"]


class TestLinkPreviewWait:
    """A new message with a bare message link waits for Slack's preview, so the link and its quote post together."""

    photo = _source_photo("F0PHOTO123", "photo.jpg")
    address = {"source_team_id": "T0WORKSPACEA", "source_channel_id": "C0ANNOUNCE", "source_ts": "1795670312.814729"}

    def _create(self, stored, *, text=f"see <{FORWARD_PERMALINK}>", late=0.0, attachments=None, **event_fields):
        """Run a create whose message Slack stores as each of *stored* in turn. Returns the mocks and the sleeps."""
        body = forwarded_app_post_body(text=text)
        event = body["event"]
        event.pop("attachments")
        event.update(event_fields)
        if attachments:
            event["attachments"] = attachments
        clock = {"now": float(event["ts"]) + late}
        remembered = []
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        stored = list(stored)
        reads = []

        def read(_client, _channel_id, ts, *, thread_ts=None):
            if ts != event["ts"]:
                return None  # The quoted author's lookup reads the linked message.
            reads.append(thread_ts)
            message = stored.pop(0)
            if isinstance(message, Exception):
                raise message
            return {**event, **message}

        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            stack.enter_context(patch("handlers.message.time", SimpleNamespace(time=lambda: clock["now"], sleep=sleep)))
            stack.enter_context(patch("handlers.message.helpers.fetch_source_message", side_effect=read))
            mocks["download"] = stack.enter_context(
                patch(
                    "handlers.message._download_forward_files",
                    side_effect=lambda files, *_args: [{"name": "photo.jpg", "slack_file_id": f["id"]} for f in files],
                )
            )
            stack.enter_context(
                patch(
                    "handlers.message.helpers.remember_pending_event",
                    side_effect=lambda kind, **address: remembered.append((kind, address)),
                )
            )
            respond_to_message_event(body, MagicMock(), MagicMock(), {})
        mocks["reads"] = reads
        mocks["remembered"] = remembered
        return mocks, sleeps

    def _new_post(self, mocks):
        mocks["new_post"].assert_called_once()
        return mocks["new_post"].call_args.args[3], mocks["new_post"].call_args.args[5]

    def test_the_link_is_copied_with_the_card_and_photos_of_its_preview(self):
        preview = _preview([self.photo], "for sale")

        mocks, sleeps = self._create([{}, {}, {"attachments": [preview]}])

        ctx, files = self._new_post(mocks)
        assert ctx["attachments"] == build_attachments_for_sync([preview])
        assert [file["slack_file_id"] for file in files] == ["F0PHOTO123"]
        assert sleeps == [1, 1]
        assert mocks["remembered"] == [("link_preview", self.address)]

    def test_a_preview_that_came_with_the_message_is_remembered_too(self):
        mocks, _sleeps = self._create([], attachments=[_preview([], "for sale")])

        self._new_post(mocks)
        assert mocks["remembered"] == [("link_preview", self.address)]

    def test_a_preview_still_missing_is_left_for_its_edit(self):
        other = "https://workspace-a.slack.com/archives/C0GENERAL/p1793823790552999"
        one_of_two = [{"attachments": [_preview([], "one")]}] * 20

        mocks, _sleeps = self._create(one_of_two, text=f"<{FORWARD_PERMALINK}> <{other}>")

        ctx, _files = self._new_post(mocks)
        assert len(ctx["attachments"]) == 1
        assert mocks["remembered"] == []

    def test_two_links_wait_for_both_previews(self):
        other = "https://workspace-a.slack.com/archives/C0GENERAL/p1793823790552999"
        one, two = _preview([], "one"), _preview([], "two", other)

        mocks, _sleeps = self._create(
            [{"attachments": [one]}, {"attachments": [one, two]}], text=f"<{FORWARD_PERMALINK}> <{other}>"
        )

        ctx, _files = self._new_post(mocks)
        assert len(ctx["attachments"]) == 2

    def test_a_link_slack_never_previews_is_copied_within_six_seconds(self):
        mocks, sleeps = self._create([{}] * 20)

        ctx, files = self._new_post(mocks)
        assert (ctx["attachments"], files) == ([], [])
        assert 5 <= sum(sleeps) <= 6

    def test_a_message_that_is_already_old_is_read_once_without_a_wait(self):
        mocks, sleeps = self._create([{}], late=60)

        self._new_post(mocks)
        assert len(mocks["reads"]) == 1
        assert sleeps == []

    def test_a_failed_read_copies_the_message_as_it_came(self):
        mocks, sleeps = self._create([SlackApiError("slow", {"ok": False, "error": "ratelimited"})])

        ctx, _files = self._new_post(mocks)
        assert ctx["msg_text"] == f"see <{FORWARD_PERMALINK}>"
        assert sleeps == []
        assert mocks["warn"].call_args.args[0] == "link_preview_read_failed"

    def test_nothing_is_read_when_no_preview_is_missing(self):
        for text, attachments in (
            ("good morning", None),
            (f"see <{FORWARD_PERMALINK}|the morning report>", None),
            (f"see <{FORWARD_PERMALINK}>", [_preview([], "for sale")]),
            ("", [_share()]),
        ):
            mocks, sleeps = self._create([], text=text, attachments=attachments)
            self._new_post(mocks)
            assert mocks["reads"] == []
            assert sleeps == []


class TestCopiedLinkPreview:
    """Slack sends a preview as an edit too. The copy already has it, so that edit does nothing, once."""

    def _edit(self, *, attachments=None, pending=True, **message_fields):
        body = _link_preview_body(f"see <{FORWARD_PERMALINK}>", subtype="message_changed")
        message = body["event"]["message"]
        message.update(message_fields)
        if attachments is not None:
            message["attachments"] = attachments
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            mocks["take"] = stack.enter_context(
                patch("handlers.message.helpers.take_pending_event", return_value=pending)
            )
            mocks["download"] = stack.enter_context(patch("handlers.message._download_forward_files", return_value=[]))
            respond_to_message_event(body, MagicMock(), MagicMock(), {})
        return mocks

    def test_the_preview_edit_is_taken_without_a_download(self):
        mocks = self._edit()

        mocks["take"].assert_called_once_with("link_preview", **TestLinkPreviewWait.address)
        mocks["edit"].assert_not_called()
        mocks["download"].assert_not_called()

    def test_a_late_preview_reaches_the_copy(self):
        self._edit(pending=False)["edit"].assert_called_once()

    def test_an_authors_edit_and_other_previews_always_reach_the_copy(self):
        website = {"original_url": "https://example.com", "service_name": "Example", "title": "Example"}
        for change in (
            {"edited": {"user": "U0ADA", "ts": "1795670320.000000"}},
            {"attachments": [_preview([], "for sale"), website]},
            {"attachments": []},
        ):
            mocks = self._edit(**change)
            mocks["edit"].assert_called_once()
            mocks["take"].assert_not_called()


class TestNothingReadable:
    def _body(self):
        body = forwarded_app_post_body()
        event = body["event"]
        event.pop("attachments")
        event["blocks"] = [
            {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Go"}}]}
        ]
        return body

    def test_posts_the_source_permalink_and_warns(self):
        client = MagicMock()
        client.chat_getPermalink.return_value = {"ok": True, "permalink": FORWARD_PERMALINK}
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            respond_to_message_event(self._body(), client, MagicMock(), {})

        mocks["new_post"].assert_called_once()
        assert mocks["new_post"].call_args.args[3]["msg_text"] == f"{FORWARD_PERMALINK}\n_{NOTE_COPY_DIFFERS}_"
        degraded = [c for c in mocks["warn"].call_args_list if c.args[0] == "message_degraded"]
        assert degraded[0].kwargs["reason"] == "nothing_readable"
        assert degraded[0].kwargs["block_types"] == ["actions"]
        mocks["notify"].assert_not_called()

    def test_without_a_permalink_nothing_posts_and_the_author_hears(self):
        client = MagicMock()
        client.chat_getPermalink.side_effect = SlackApiError("nope", {"ok": False, "error": "channel_not_found"})
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            respond_to_message_event(self._body(), client, MagicMock(), {})

        mocks["new_post"].assert_not_called()
        skips = [c for c in mocks["warn"].call_args_list if c.args[0] == "message_skip"]
        assert skips[0].kwargs["reason"] == "nothing_readable"
        summary = mocks["notify"].call_args.kwargs["summary"]
        assert "could not copy your message to the other Channels." in summary


class TestCanvasAndSubtypes:
    def test_canvas_share_posts_its_link_without_a_dm(self):
        canvas = {
            "id": "F0CANVAS",
            "mode": "quip",
            "permalink": "https://workspace-a.slack.com/docs/T0WORKSPACEA/F0CANVAS",
        }
        body = forwarded_app_post_body(subtype="file_share")
        body["event"].pop("attachments")
        body["event"]["files"] = [canvas]
        with ExitStack() as stack:
            mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        mocks["new_post"].assert_called_once()
        assert canvas["permalink"] in mocks["new_post"].call_args.args[3]["msg_text"]
        mocks["notify"].assert_not_called()

    def test_hosted_file_without_a_url_is_not_a_link(self):
        from helpers.files import get_link_only_file_url

        assert (
            get_link_only_file_url({"mode": "hosted", "permalink": "https://workspace-a.slack.com/files/U/F/a.pdf"})
            is None
        )

    def test_unknown_subtype_posts_with_a_warning_and_hidden_skips(self):
        for hidden, posts in ((False, True), (True, False)):
            body = forwarded_app_post_body(text="hello", subtype="some_new_slack_type")
            body["event"].pop("attachments")
            if hidden:
                body["event"]["hidden"] = True
            with ExitStack() as stack:
                mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
                respond_to_message_event(body, MagicMock(), MagicMock(), {})

            assert mocks["new_post"].called is posts
            event = "message_degraded" if posts else "message_skip"
            warned = [c for c in mocks["warn"].call_args_list if c.args[0] == event]
            assert warned[0].kwargs["reason"] == "unknown_subtype"

    def test_system_subtypes_skip(self):
        for subtype in ("channel_join", "huddle_thread", "bot_add", "message_replied"):
            body = forwarded_app_post_body(text="joined", subtype=subtype)
            with ExitStack() as stack:
                mocks = _handler_patches(stack, **{"handlers.message._build_file_context": ([], [])})
                respond_to_message_event(body, MagicMock(), MagicMock(), {})
            mocks["new_post"].assert_not_called()


def _workspace():
    return SimpleNamespace(id=2, team_id="T_TARGET")


def _sync_channel():
    return SimpleNamespace(id=22, channel_id="C_TARGET", sync_id=7, subscribes=True)


def _envelope(**overrides):
    """An envelope after the origin's rewrite, the way a connected instance gets it."""
    envelope = {
        "kind": "message",
        "action": "create",
        "post_id": "P1",
        "source_workspace_id": 1,
        "source_user_id": "U0ADA",
        "mapped_user_id": None,
        "user_name": "Ada Lovelace",
        "workspace_name": "Workspace A",
        "text": " ",
        "attachments": [_card()],
    }
    envelope.update(overrides)
    with (
        patch("helpers.workspace.lookup_channel_name", return_value="general"),
        patch("helpers.user_map.resolve_workspace_name", return_value="Workspace A"),
    ):
        rewrite_envelope_channel_refs(envelope, MagicMock(), SimpleNamespace(id=1))
    return envelope


def _refused(code="invalid_attachments"):
    return SlackApiError("refused", {"ok": False, "error": code})


def _write_patches(stack: ExitStack, post_side_effect):
    stack.enter_context(patch("helpers.slack_write.get_bot_token", return_value="xoxb-bot"))
    stack.enter_context(patch("helpers.slack_write.get_user_token", return_value=None))
    stack.enter_context(patch("helpers.slack_write.WebClient"))
    stack.enter_context(patch("helpers.workspace.get_workspace_by_id", return_value=None))
    stack.enter_context(
        patch(
            "helpers.slack_write.get_display_name_and_icon_for_synced_message",
            return_value=("Ada Lovelace", "https://example.com/ada.png", False, None),
        )
    )
    return stack.enter_context(patch("helpers.slack_write.post_message", side_effect=post_side_effect))


class TestPostingCards:
    def test_create_posts_the_card(self):
        with ExitStack() as stack:
            post = _write_patches(stack, [{"ts": "9.0"}])
            ts, _posted_as, error = slack_write_create(
                envelope=_envelope(), sync_channel=_sync_channel(), workspace=_workspace()
            )

        assert (ts, error) == ("9.0", None)
        posted = post.call_args.kwargs["blocks"]
        container = next(block for block in posted if block.get("type") == "container")
        title = container["rich_text_title"]["elements"][0]["elements"][0]
        assert title["text"] == "Message"
        assert "Ada Lovelace" not in title["text"]
        assert "url" not in title
        place = post.call_args.kwargs["blocks"][0]
        assert place["type"] == "rich_text"
        assert place["elements"][0]["elements"][0]["url"] == FORWARD_PERMALINK
        assert place["elements"][0]["elements"][0]["text"] == "Message in #general (Workspace A)"
        assert container["subtitle"]["text"] == "Nov 4, 2026"
        assert "attachments" not in post.call_args.kwargs or not post.call_args.kwargs["attachments"]
        assert post.call_args.kwargs["msg_text"].strip() == ""

    def test_a_mapped_quote_author_links_to_the_target_profile(self):
        envelope = _envelope()
        envelope["attachments"][0]["author_user_id"] = "U0SRC"
        with ExitStack() as stack:
            post = _write_patches(stack, [{"ts": "9.0"}])
            stack.enter_context(
                patch(
                    "helpers.slack_write.get_display_name_and_icon_for_synced_message",
                    return_value=("Ada Lovelace", "https://example.com/ada.png", True, "U0ADA"),
                )
            )
            client = stack.enter_context(patch("helpers.slack_write.WebClient")).return_value
            client.team_info.return_value = {"team": {"domain": "workspace-b"}}
            ts, _posted_as, error = slack_write_create(
                envelope=envelope, sync_channel=_sync_channel(), workspace=_workspace()
            )

        assert (ts, error) == ("9.0", None)
        title = _quote_title(post.call_args.kwargs["blocks"])
        assert title == {
            "type": "link",
            "url": "https://workspace-b.slack.com/team/U0ADA",
            "text": "Ada Lovelace",
            "style": {"bold": True},
        }

    def test_refused_card_posts_its_words_as_text(self):
        with ExitStack() as stack:
            post = _write_patches(stack, [_refused(), {"ts": "9.0"}])
            ts, _posted_as, _error = slack_write_create(
                envelope=_envelope(text="please read"), sync_channel=_sync_channel(), workspace=_workspace()
            )

        assert ts == "9.0"
        retry = post.call_args_list[1].kwargs
        assert "attachments" not in retry
        link = f"<{FORWARD_PERMALINK}|Message in #general (Workspace A)>"
        assert retry["msg_text"].startswith(f"please read\n{link}\nMessage\n")
        assert "Ada Lovelace" not in retry["msg_text"]
        assert "All good." in retry["msg_text"]

    def test_a_refused_card_does_not_repeat_a_link_already_in_the_message(self):
        with ExitStack() as stack:
            post = _write_patches(stack, [_refused(), {"ts": "9.0"}])
            slack_write_create(
                envelope=_envelope(text=f"see <{FORWARD_PERMALINK}>"),
                sync_channel=_sync_channel(),
                workspace=_workspace(),
            )

        assert post.call_args_list[1].kwargs["msg_text"].count(FORWARD_PERMALINK) == 1

    def test_edit_keeps_the_card_and_retries_as_text(self):
        meta = SimpleNamespace(ts="10.000000", posted_as_user_id=None)
        with ExitStack() as stack:
            post = _write_patches(stack, [None])
            assert slack_write_edit(
                envelope=_envelope(action="edit"),
                sync_channel=_sync_channel(),
                workspace=_workspace(),
                target_post_meta=meta,
            ) == (True, None)
        posted = post.call_args.kwargs["blocks"]
        container = next(block for block in posted if block.get("type") == "container")
        assert container["rich_text_title"]["elements"][0]["elements"][0]["text"] == "Message"
        assert post.call_args.kwargs["update_ts"] == "10.000000"

        with ExitStack() as stack:
            post = _write_patches(stack, [_refused(), None])
            assert slack_write_edit(
                envelope=_envelope(action="edit"),
                sync_channel=_sync_channel(),
                workspace=_workspace(),
                target_post_meta=meta,
            ) == (True, "invalid_attachments")
        retry = post.call_args_list[1].kwargs
        assert retry["attachments"] == []
        assert retry["msg_text"].startswith(f"<{FORWARD_PERMALINK}|Message in #general (Workspace A)>\n")
        assert "All good." in retry["msg_text"]

    def test_a_forward_with_files_puts_the_card_on_the_upload(self):
        envelope = _envelope(text="please read", file_refs=[{"path": "/tmp/report.pdf", "name": "report.pdf"}])

        def fake_upload(**kwargs):
            kwargs["after_upload"](["F0PDF1"])
            if kwargs.get("after_share_ts"):
                kwargs["after_share_ts"]("20.0")
            return ({"ok": True}, "20.0")

        with ExitStack() as stack:
            post = _write_patches(stack, [{"ts": "20.0"}])
            upload = stack.enter_context(patch("helpers.slack_write.upload_files_to_slack", side_effect=fake_upload))
            ts, _posted_as, _error = slack_write_create(
                envelope=envelope, sync_channel=_sync_channel(), workspace=_workspace()
            )

        assert ts == "20.0"
        assert upload.call_count == 1
        assert upload.call_args.kwargs.get("share", True) is True
        posted_blocks = upload.call_args.kwargs["blocks"]
        assert posted_blocks[0] == {"type": "section", "text": {"type": "mrkdwn", "text": "please read"}}
        place = next(block for block in posted_blocks if block.get("type") == "rich_text")
        container = next(block for block in posted_blocks if block.get("type") == "container")
        assert place["elements"][0]["elements"][0]["text"] == "Message in #general (Workspace A)"
        assert place["elements"][0]["elements"][0]["url"] == FORWARD_PERMALINK
        assert container["rich_text_title"]["elements"][0]["elements"][0]["text"] == "Message"
        assert "Ada Lovelace" not in container["rich_text_title"]["elements"][0]["elements"][0]["text"]
        assert all(child.get("type") != "context" for child in container["child_blocks"])
        post.assert_not_called()

    @pytest.mark.parametrize(
        ("text", "expected"), [("hello", ["hello", "build passed"]), (" ", ["build passed"])], ids=["words", "no-words"]
    )
    def test_a_file_beside_an_attachment_keeps_the_authors_words(self, text, expected):
        envelope = _envelope(
            text=text,
            attachments=[{"text": "build passed"}],
            file_refs=[{"path": "/tmp/report.pdf", "name": "report.pdf"}],
        )
        with ExitStack() as stack:
            _write_patches(stack, [])
            upload = stack.enter_context(
                patch("helpers.slack_write.upload_files_to_slack", return_value=({"ok": True}, "20.0"))
            )
            slack_write_create(envelope=envelope, sync_channel=_sync_channel(), workspace=_workspace())

        assert [block["text"]["text"] for block in upload.call_args.kwargs["blocks"]] == expected
        # Slack drops the blocks when a comment is sent with them.
        assert upload.call_args.kwargs["initial_comment"] is None

    def test_an_app_card_tags_the_person_it_names(self):
        envelope = {
            "kind": "message",
            "action": "create",
            "post_id": "P1",
            "source_workspace_id": 1,
            "source_user_id": None,
            "text": "assigned to <@U0KAT>",
            "people": [{"user_id": "U0KAT", "name": "Kat"}, {"user_id": "U0LINUS", "name": "Linus"}],
            "attachments": [{"author_name": "App", "text": "assigned to <@U0LINUS>"}],
        }
        with ExitStack() as stack:
            post = _write_patches(stack, [{"ts": "9.0"}])
            stack.enter_context(
                patch(
                    "helpers.user_map.resolve_mention_for_workspace",
                    side_effect=lambda **kwargs: f"<@{kwargs['source_user_id']}_T>",
                )
            )
            slack_write_create(
                envelope=envelope,
                sync_channel=_sync_channel(),
                workspace=_workspace(),
                source_client=MagicMock(),
            )

        posted = post.call_args.kwargs
        assert posted["msg_text"] == "assigned to <@U0KAT_T>"
        assert posted["attachments"][0]["text"] == "assigned to <@U0LINUS_T>"

    def test_post_message_omits_blank_text_on_create_and_sends_it_on_update(self):
        card = _card()
        with patch("helpers.slack_api.WebClient") as client_cls:
            client = client_cls.return_value
            client.chat_postMessage.return_value = {"ts": "1.0"}
            post_message(bot_token="xoxb", channel_id="C1", msg_text=" ", attachments=[card])
            post_message(bot_token="xoxb", channel_id="C1", msg_text=" ", update_ts="1.0")

        created = client.chat_postMessage.call_args.kwargs
        assert "text" not in created
        assert created["attachments"] == [card]
        updated = client.chat_update.call_args.kwargs
        assert updated["text"] == ""
        assert updated["attachments"] == []


class TestFederationRewrite:
    def test_origin_rewrites_the_card_and_the_peer_payload_keeps_it(self):
        envelope = _envelope()
        with patch(
            "helpers.user_map.resolve_channel_references",
            side_effect=lambda text, *_a, **_k: text.replace("<#C0GENERAL>", "`#general (Workspace A)`"),
        ):
            rewrite_envelope_channel_refs(envelope, MagicMock(), SimpleNamespace(id=1, name="Workspace A"))

        rewritten = str(envelope["attachments"][0]["blocks"])
        assert "`#general (Workspace A)`" in rewritten
        assert "<#C0GENERAL>" not in rewritten
        remote = build_remote_envelope(envelope, "C_REMOTE")
        assert remote["attachments"] == envelope["attachments"]

    def test_an_appended_link_is_labeled_in_text_and_blocks(self):
        comment = [
            {
                "type": "rich_text",
                "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "hi"}]}],
            }
        ]
        text, blocks = append_link_lines("hi", comment, [FORWARD_PERMALINK, FORWARD_PERMALINK])
        label = f"<{FORWARD_PERMALINK}|Message in #general (Workspace A)>"

        rewritten = rewrite_content_blocks(
            blocks, lambda value: value.replace(FORWARD_PERMALINK, label), lambda uid: uid, lambda uid: uid
        )

        assert text == f"hi\n<{FORWARD_PERMALINK}>"
        assert rewritten[-1]["elements"][0]["elements"] == [
            {"type": "link", "url": FORWARD_PERMALINK, "text": "Message in #general (Workspace A)"}
        ]
        assert append_link_lines(text, blocks, [FORWARD_PERMALINK]) == (text, blocks)

    def test_a_quoted_reply_keeps_its_whole_link_and_says_from_a_thread(self):
        """A reply's permalink has ``?thread_ts=…&cid=…``, which stays in the link."""
        reply_url = (
            "https://workspace-a.slack.com/archives/C0GENERAL/p1733497250123456"
            "?thread_ts=1733497200.423469&cid=C0GENERAL"
        )
        preview = {
            "fallback": "[December 6th, 2024 3:00 PM] Ada Lovelace: I see it!",
            "from_url": reply_url,
            "original_url": reply_url,
            "author_subname": "Ada Lovelace",
            "author_name": "SyncBot",
            "is_msg_unfurl": True,
            "is_reply_unfurl": True,
            "ts": "1733497250.123456",
            "channel_id": "C0GENERAL",
            "text": "I see it!",
            "footer": "Thread in Slack Conversation",
        }

        card = build_attachments_for_sync([preview])[0]
        blocks = build_share_container_blocks(card, "Ada", message_link_label="Message in #general (Workspace A)")

        assert "Ada Lovelace" not in str(card)
        assert "SyncBot" not in str(card)
        assert _quote_place(blocks)["elements"][0]["elements"][0]["url"] == reply_url
        assert _quote_container(blocks)["subtitle"]["text"] == "From a thread · Dec 6, 2024"

    def test_words_of_a_fallback_only_attachment_are_kept(self):
        assert text_from_attachments([{"fallback": "Deploy finished", "color": "good"}]) == "Deploy finished"
        assert text_from_attachments([{"fallback": "Deploy finished", "text": "Build 42 passed"}]) == "Build 42 passed"

    def test_rewrite_attachments_reaches_text_fields_and_blocks(self):
        raw = [
            {
                "text": "hi <@U1>",
                "fallback": "hi <@U1>",
                "fields": [{"title": "Who", "value": "<@U1>"}],
                "blocks": [{"type": "divider"}],
            }
        ]

        out = rewrite_attachments(raw, lambda value: value.replace("<@U1>", "<@U2>"), lambda blocks: blocks + blocks)

        assert out[0]["text"] == "hi <@U2>"
        assert out[0]["fallback"] == "hi <@U2>"
        assert out[0]["fields"][0]["value"] == "<@U2>"
        assert len(out[0]["blocks"]) == 2
        assert raw[0]["text"] == "hi <@U1>"


class TestShareHeaderName:
    def _person_share(self):
        share = _share(author_name="Real Name", text="hello there", blocks=[])
        share.pop("author_subname")
        return share

    def test_a_missing_author_id_is_read_once_on_the_origin(self):
        from handlers.message import _fill_share_card_authors

        client = MagicMock()
        client.conversations_replies.return_value = {"messages": [{"user": "U0SRC", "ts": "1793823790.552479"}]}
        share = self._person_share()
        cards = build_attachments_for_sync([share])
        _fill_share_card_authors([share], cards, client)
        assert cards[0]["author_user_id"] == "U0SRC"
        assert cards[0]["from_url"] == FORWARD_PERMALINK
        client.conversations_replies.assert_called_once()

    def test_an_author_link_keeps_the_user_id_without_reading_the_message(self):
        from handlers.message import _fill_share_card_authors

        share = self._person_share()
        share["author_link"] = "https://workspace-a.slack.com/team/U0ADA"
        client = MagicMock()
        client.users_info.return_value = {"user": {"profile": {"display_name": "Ada", "real_name": "Ada Real"}}}
        cards = build_attachments_for_sync([share])
        _fill_share_card_authors([share], cards, client)
        assert cards[0]["author_user_id"] == "U0ADA"
        assert cards[0]["author_display_name"] == "Ada"
        client.conversations_replies.assert_not_called()

    def test_a_failed_linked_message_read_still_builds_the_card(self):
        from handlers.message import _fill_share_card_authors

        client = MagicMock()
        client.conversations_replies.side_effect = SlackApiError("nope", {"ok": False, "error": "channel_not_found"})
        share = self._person_share()
        cards = build_attachments_for_sync([share])
        _fill_share_card_authors([share], cards, client)
        assert cards[0]["author_user_id"] == ""
        assert cards[0]["blocks"]

    def test_a_stored_source_name_is_the_title_when_nobody_is_mapped(self):
        from helpers.message_blocks import share_card_display_name

        card = {
            "author_user_id": "U0ADA",
            "author_display_name": "Ada",
            "from_url": FORWARD_PERMALINK,
            "quoted_date": "Nov 4, 2026",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "hello"}}],
        }
        name = share_card_display_name(card, lambda _uid: None)
        blocks = build_share_container_blocks(card, name, message_link_label="Message in #general (Workspace A)")
        title = _quote_title(blocks)
        assert title["text"] == "Ada"
        assert "url" not in title
        assert _quote_place(blocks)["elements"][0]["elements"][0]["text"] == "Message in #general (Workspace A)"
        assert _quote_container(blocks)["subtitle"]["text"] == "Nov 4, 2026"

    def test_a_slack_name_is_not_kept_and_the_user_id_is_author_id(self):
        card = build_attachments_for_sync([_share(author_subname="Real Name", author_id="U0SRC")])[0]
        assert card["author_user_id"] == "U0SRC"
        assert "Real Name" not in str(card)

    def test_a_card_without_an_author_id_keeps_no_slack_name(self):
        from helpers.message_blocks import share_card_display_name

        share = self._person_share()
        share["author_subname"] = "Real Name"
        card = build_attachments_for_sync([share])[0]
        assert card["author_user_id"] == ""
        assert "Real Name" not in str(card)
        name = share_card_display_name(card, lambda _uid: None)
        title = _quote_title(build_share_container_blocks(card, name))
        assert title["text"] == "Message"

    def test_a_mapped_name_is_link_text_and_the_id_is_not_posted(self):
        from helpers.message_blocks import share_card_display_name

        share = self._person_share()
        share["author_id"] = "U0SRC"
        card = build_attachments_for_sync([share])[0]
        assert card["author_user_id"] == "U0SRC"

        name = share_card_display_name(card, lambda uid: "Ada Lovelace" if uid == "U0SRC" else None)
        title = _quote_title(build_share_container_blocks(card, name, "https://workspace-b.slack.com/team/U0ADA"))
        assert title == {
            "type": "link",
            "url": "https://workspace-b.slack.com/team/U0ADA",
            "text": "Ada Lovelace",
            "style": {"bold": True},
        }
        assert "<@" not in title["text"]

    def test_an_unmapped_name_keeps_the_workspace_and_no_code_ticks(self):
        from helpers.message_blocks import share_card_display_name

        card = {
            "author_user_id": "U0SRC",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "hello"}}],
        }
        name = share_card_display_name(card, lambda _uid: "Ada Lovelace (Workspace A)")
        title = _quote_title(build_share_container_blocks(card, name))
        assert title["text"] == "Ada Lovelace (Workspace A)"
        assert "url" not in title
        assert "`" not in title["text"]
        assert "<@" not in title["text"]

    def test_a_card_becomes_a_container_with_the_message_link_above_it(self):
        blocks = build_share_container_blocks(
            _card(), "Message", message_link_label="Message in #general (Workspace A)"
        )
        place = _quote_place(blocks)
        container = _quote_container(blocks)

        assert place["type"] == "rich_text"
        assert place["elements"][0]["elements"][0]["url"] == FORWARD_PERMALINK
        assert place["elements"][0]["elements"][0]["text"] == "Message in #general (Workspace A)"
        assert container["type"] == "container"
        assert container["width"] == "standard"
        assert container["rich_text_title"]["elements"][0]["elements"][0]["text"] == "Message"
        assert container["subtitle"]["text"] == "Nov 4, 2026"
        assert container["icon"]["image_url"].startswith("https://")
        assert [child["type"] for child in container["child_blocks"]] == ["section", "rich_text", "image"]
        assert len(blocks) == 2

    def test_a_slack_photo_stays_between_the_quotes_paragraphs(self):
        share = _quote_with_inline_image()

        card = build_attachments_for_sync([share])[0]

        assert [block["type"] for block in card["blocks"]] == ["rich_text", "image", "rich_text"]
        assert card["blocks"][1] == {"type": "image", "slack_file": {"id": "F0PHOTO123"}, "alt_text": "photo"}
        assert get_share_files([share]) == [{"id": "F0PHOTO123"}]

    def test_attached_photos_go_at_the_end_of_the_quote(self):
        inline = _source_photo("F0PHOTO123", "photo.png", "image/png")
        first = _source_photo("F0PHOTO001", "first.jpg")
        share = {**_quote_with_inline_image(), "files": [first, inline]}

        card = build_attachments_for_sync([share])[0]

        assert [block["type"] for block in card["blocks"]] == ["rich_text", "image", "rich_text", "image"]
        assert card["blocks"][3] == {"type": "image", "slack_file": {"id": "F0PHOTO001"}, "alt_text": "first.jpg"}
        assert "left_out" not in card
        assert get_share_files([share]) == [inline, first]

    @pytest.mark.parametrize(
        "file",
        [
            _PDF,
            _source_photo("F0PHOTO003", "third.heic", "image/heic"),
            {**_source_photo("F0DRIVE001", "drive.png", "image/png"), "is_external": True},
        ],
        ids=["pdf", "heic", "outside Slack"],
    )
    def test_a_file_no_block_can_show_is_left_out(self, file):
        preview = _preview([file], "for sale")

        card = build_attachments_for_sync([preview])[0]

        assert [block["type"] for block in card["blocks"]] == ["section"]
        assert card["left_out"] is True
        assert get_share_files([preview]) == []
        remote = build_remote_envelope(_envelope(attachments=[card]), "C_REMOTE")
        assert remote["attachments"][0]["left_out"] is True

    def test_attached_photos_are_cards_in_one_block(self):
        photos = [_source_photo(f"F0PHOTO1{i:02d}", f"photo{i}.jpg") for i in range(3)]

        blocks = build_attachments_for_sync([_preview(photos)])[0]["blocks"]

        images = [{"type": "image", "slack_file": {"id": photo["id"]}, "alt_text": photo["name"]} for photo in photos]
        assert [block["type"] for block in blocks] == ["layout"]
        [row] = blocks[0]["rows"]
        [item] = row["items"]
        assert item["block"] == {
            "type": "carousel",
            "elements": [{"type": "card", "hero_image": image} for image in images],
        }
        assert blocks[0]["fallback"] == images

    def test_photos_among_the_paragraphs_keep_their_places(self):
        before, photo, after = _quote_with_inline_image()["blocks"]
        other = {"type": "image", "slack_file": {"id": "F0PHOTO777"}, "alt_text": "other"}

        card = build_attachments_for_sync([_share(blocks=[before, photo, other, after])])[0]

        assert [block["type"] for block in card["blocks"]] == ["rich_text", "image", "image", "rich_text"]

    def test_a_quote_of_a_copy_keeps_the_names_of_its_photos(self):
        """A quote inside a quote is plain text."""
        photos = [_source_photo("F0PHOTO001", "first.jpg"), _source_photo("F0PHOTO002", "second.jpg")]
        inner = build_attachments_for_sync([_preview(photos, "for sale")])[0]

        words = build_content_blocks_for_sync(build_share_container_blocks(inner, "Ada Lovelace"))

        assert words[0]["text"]["text"].splitlines()[-3:] == ["for sale", "first.jpg", "second.jpg"]

    def test_a_message_that_is_only_a_photo_quotes_the_photo(self):
        card = build_attachments_for_sync([_preview([_source_photo("F0PHOTO001", "first.jpg")])])[0]

        assert [block["type"] for block in card["blocks"]] == ["image"]

    def test_words_slack_sends_only_as_text_go_above_the_photo(self):
        share = _quote_with_inline_image()
        share.update(text="for sale", blocks=[share["blocks"][1]])

        card = build_attachments_for_sync([share])[0]

        assert [block["type"] for block in card["blocks"]] == ["section", "image"]
        assert card["blocks"][0]["text"]["text"] == "for sale"

    def test_a_photo_above_the_words_stays_in_the_quote(self):
        share = _quote_with_inline_image()
        share["blocks"] = share["blocks"][1:]

        card = build_attachments_for_sync([share])[0]

        assert [block["type"] for block in card["blocks"]] == ["image", "rich_text"]

    def test_a_public_picture_stays_between_the_quotes_paragraphs(self):
        share = _quote_with_inline_image()
        share["blocks"][1]["image_url"] = "https://media.giphy.com/cat.gif"

        body = build_attachments_for_sync([share])[0]["blocks"]

        assert [block["type"] for block in body] == ["rich_text", "image", "rich_text"]
        assert get_share_files([share]) == []

    @pytest.mark.parametrize(("lines", "shown"), [(10, 10), (11, 9)])
    def test_a_quote_over_ten_blocks_ends_with_a_note(self, lines, shown):
        card = {
            "author_user_id": "",
            "fallback": "long",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"line {i}"}} for i in range(lines)],
        }
        blocks = build_share_container_blocks(card, "Message")

        assert len(blocks) == 1
        children = blocks[0]["child_blocks"]
        assert len(children) == 10
        assert children[:shown] == card["blocks"][:shown]
        assert children[shown:] == ([] if shown == 10 else [_QUOTE_NOTE])

    def test_names_with_markup_and_two_spaces_stay_intact(self):
        card = _card()
        for name in ("Tom & Jerry", "Ada <3", "Ada  Lovelace"):
            title = _quote_title(build_share_container_blocks(card, name))
            assert title["text"] == name

    def test_a_quoted_container_keeps_its_words(self):
        quoted = {
            "type": "container",
            "rich_text_title": {
                "type": "rich_text",
                "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "Ada Lovelace"}]}],
            },
            "child_blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "inner quote"}}],
        }
        words = build_content_blocks_for_sync([quoted])
        assert words == [{"type": "section", "text": {"type": "mrkdwn", "text": "Ada Lovelace\ninner quote"}}]


def _quote_with_inline_image():
    return _share(
        blocks=[
            {
                "type": "rich_text",
                "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "before"}]}],
            },
            {
                "type": "image",
                "image_url": "https://files.slack.com/files-pri/T0WORKSPACEA-F0PHOTO123/photo.png",
                "alt_text": "photo",
            },
            {
                "type": "rich_text",
                "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "after"}]}],
            },
        ]
    )


_QUOTE_NOTE = {"type": "context", "elements": [{"type": "mrkdwn", "text": NOTE_QUOTE_LEFT_OUT}]}


def _preview(files, words="", permalink=FORWARD_PERMALINK):
    """Slack's preview of a pasted message link, which arrives with an edit."""
    share = _share(text=words, blocks=[], files=files, from_url=permalink, original_url=permalink)
    share.pop("is_share")
    return share


class _Refusal(dict):
    status_code = 200
    headers: dict = {}


class _FakeSlack:
    """A target Workspace with Slack's rules for photos in blocks. A container with no children is refused.

    An upload is not processed at once: ``files.info`` shows a blank ``mimetype``
    for *ready_after* seconds, and a block that names the file is refused until then.
    """

    def __init__(
        self,
        stack,
        tmp_path,
        *,
        ready_after=2.4,
        types=None,
        refuse_images=False,
        refuse_quotes=False,
        upload_error=None,
    ):
        self.now = 0.0
        self.ready_after = ready_after
        self.types = types or {}
        self.refuse_images = refuse_images
        self.refuse_quotes = refuse_quotes
        self.upload_error = upload_error
        self.tmp_path = tmp_path
        self.files: dict = {}
        self.posts: list = []
        self.shares: list = []
        client = MagicMock()
        client.files_getUploadURLExternal.side_effect = self._start_upload
        client.files_completeUploadExternal.side_effect = self._complete_upload
        client.files_info.side_effect = lambda file: {"file": {"id": file, "mimetype": self._mimetype(file)}}
        client.chat_update.side_effect = self._post
        client.chat_postMessage.side_effect = self._post
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep, time=lambda: self.now)
        stack.enter_context(patch("helpers.slack_write.get_bot_token", return_value="xoxb-bot"))
        stack.enter_context(patch("helpers.slack_write.get_user_token", return_value=None))
        stack.enter_context(patch("helpers.workspace.get_workspace_by_id", return_value=None))
        stack.enter_context(
            patch(
                "helpers.slack_write.get_display_name_and_icon_for_synced_message",
                return_value=("Ada Lovelace", "https://example.com/ada.png", False, None),
            )
        )
        for target in ("helpers.slack_write.WebClient", "helpers.files.WebClient", "helpers.slack_api.WebClient"):
            stack.enter_context(patch(target, return_value=client))
        stack.enter_context(patch("helpers.files.requests.post", return_value=SimpleNamespace(status_code=200)))
        stack.enter_context(patch("helpers.files._extract_file_message_ts", return_value="20.0"))
        stack.enter_context(patch("helpers.files._time", clock))

    def _sleep(self, seconds):
        self.now += seconds

    def _start_upload(self, *, filename, length):
        if self.upload_error:
            raise SlackApiError("refused", _Refusal(error=self.upload_error))
        file_id = f"F0TARGET{len(self.files) + 1}"
        self.files[file_id] = {"name": filename, "done": None}
        return {"file_id": file_id, "upload_url": "https://files.slack.com/upload/v1/x"}

    def _complete_upload(self, **kwargs):
        self._check_photos(json.loads(kwargs.get("blocks") or "[]"))
        for item in kwargs["files"]:
            self.files[item["id"]]["done"] = self.now
        if kwargs.get("channel_id"):
            self.shares.append(kwargs)
        return {"ok": True, "files": [{"id": item["id"], "mimetype": ""} for item in kwargs["files"]]}

    def _mimetype(self, file_id):
        file = self.files[file_id]
        if self.now - file["done"] < self.ready_after:
            return ""
        return self.types.get(file["name"], "image/jpeg")

    def _check_photos(self, node):
        if isinstance(node, dict) and "child_blocks" in node and (self.refuse_quotes or not node["child_blocks"]):
            raise SlackApiError("refused", _Refusal(error="invalid_blocks"))
        if isinstance(node, dict) and node.get("type") == "carousel" and not 1 <= len(node["elements"]) <= 10:
            raise SlackApiError("refused", _Refusal(error="invalid_blocks"))
        for value in node.values() if isinstance(node, dict) else node:
            if isinstance(value, dict | list):
                self._check_photos(value)
        if isinstance(node, dict) and "slack_file" in node:
            file_id = node["slack_file"]["id"]
            if self.refuse_images or file_id not in self.files or not self._mimetype(file_id):
                raise SlackApiError("refused", _Refusal(error="invalid_blocks"))

    def _post(self, **kwargs):
        self._check_photos(kwargs["blocks"])
        self.posts.append(kwargs)
        return {"ok": True, "ts": "9.0"}

    def refs(self, *files):
        """The source files as the origin downloaded them."""
        refs = []
        for file in files:
            path = self.tmp_path / file["name"]
            path.write_bytes(b"photo")
            refs.append(
                {
                    "path": str(path),
                    "name": file["name"],
                    "mimetype": file["mimetype"],
                    "size": 5,
                    "slack_file_id": file["id"],
                }
            )
        return refs

    def edit(self, attachments, files):
        return slack_write_edit(
            envelope=_envelope(
                action="edit",
                text="see",
                attachments=build_attachments_for_sync(attachments),
                file_refs=self.refs(*files),
            ),
            sync_channel=_sync_channel(),
            workspace=_workspace(),
            target_post_meta=SimpleNamespace(ts="10.000000", posted_as_user_id=None),
        )

    def create(self, attachments, files):
        return slack_write_create(
            envelope=_envelope(
                text="see", attachments=build_attachments_for_sync(attachments), file_refs=self.refs(*files)
            ),
            sync_channel=_sync_channel(),
            workspace=_workspace(),
        )


def _quote_layout(blocks):
    """Quotes and photos in order. A quote is a list of its blocks, and a photo is its target file id.

    Photos that scroll sideways are a list.
    """

    def shown(block):
        if block["type"] == "layout":
            cards = block["rows"][0]["items"][0]["block"]["elements"]
            photos = [card["hero_image"]["slack_file"]["id"] for card in cards]
            assert [photo["slack_file"]["id"] for photo in block["fallback"]] == photos
            return photos
        if block == _QUOTE_NOTE:
            return "note"
        return block["slack_file"]["id"] if "slack_file" in block else block["type"]

    return [
        [shown(child) for child in block["child_blocks"]] if block["type"] == "container" else shown(block)
        for block in blocks
        if block["type"] == "container" or "slack_file" in block or block == _QUOTE_NOTE
    ]


class TestQuotePhotos:
    """A quote looks the same on a create and on an edit, and nothing of it is outside the container."""

    inline = _source_photo("F0PHOTO123", "photo.png", "image/png")
    first = _source_photo("F0PHOTO001", "first.jpg")
    second = _source_photo("F0PHOTO002", "second.jpg")
    clip = _source_photo("F0VIDEO001", "clip.mp4", "video/mp4")

    @pytest.fixture(params=["create", "edit"])
    def write(self, request, tmp_path):
        """Copy *attachments* with the files the origin reads for them. Returns ``(slack, blocks, error)``."""

        def run(attachments, **slack_options):
            # ``files.info`` reads the one that only a block names.
            files = [self.inline if set(item) == {"id"} else item for item in get_share_files(attachments)]
            with ExitStack() as stack:
                slack = _FakeSlack(stack, tmp_path, **slack_options)
                *_, error = getattr(slack, request.param)(attachments, files)
            assert slack.shares == []
            assert len(slack.posts) == 1
            return slack, slack.posts[0]["blocks"], error

        return run

    def test_a_forward_and_a_pasted_link_show_the_same_quote(self, write):
        forward = {**_quote_with_inline_image(), "files": [_PDF, self.first, self.clip]}
        link = {**forward, "original_url": FORWARD_PERMALINK}
        link.pop("is_share")

        results = [write([attachment]) for attachment in (forward, link)]

        assert results[0][1:] == results[1][1:]
        slack, blocks, error = results[0]
        assert error is None
        assert _quote_layout(blocks) == [["rich_text", "F0TARGET1", "rich_text", "F0TARGET2", "note"]]
        assert [file["name"] for file in slack.files.values()] == ["photo.png", "first.jpg"]

    def test_attached_photos_scroll_sideways_in_one_block(self, write):
        photos = [_source_photo(f"F0PHOTO1{i:02d}", f"photo{i}.jpg") for i in range(4)]
        _slack, blocks, error = write([_preview(photos, "for sale")])

        assert error is None
        assert _quote_layout(blocks) == [["section", [f"F0TARGET{i}" for i in range(1, 5)]]]

    @pytest.mark.parametrize(("count", "note"), [(10, []), (11, ["note"])])
    def test_photos_past_ten_are_not_uploaded(self, write, count, note):
        photos = [_source_photo(f"F0PHOTO1{i:02d}", f"photo{i}.jpg") for i in range(count)]
        slack, blocks, error = write([_preview(photos, "for sale")])

        assert error is None
        assert _quote_layout(blocks) == [["section", [f"F0TARGET{i}" for i in range(1, 11)], *note]]
        assert [file["name"] for file in slack.files.values()] == [f"photo{i}.jpg" for i in range(10)]

    def test_photos_after_ten_blocks_of_words_are_not_uploaded(self, write):
        words = [{"type": "section", "text": {"type": "mrkdwn", "text": f"line {i}"}} for i in range(10)]
        slack, blocks, error = write([{**_preview([self.first, self.second], "long"), "blocks": words}])

        assert error is None
        assert _quote_layout(blocks) == [["section"] * 9 + ["note"]]
        assert slack.files == {}

    def test_a_message_that_is_only_a_pdf_shows_the_note_without_a_wait(self, write):
        slack, blocks, error = write([_preview([_PDF])])

        assert error is None
        assert _quote_layout(blocks) == [["note"]]
        assert slack.now == 0

    def test_each_of_two_links_shows_its_own_photos(self, write):
        other = "https://workspace-a.slack.com/archives/C0GENERAL/p1793823790552999"
        _slack, blocks, error = write([_preview([self.first], "one"), _preview([self.second, _PDF], "two", other)])

        assert error is None
        assert _quote_layout(blocks) == [["section", "F0TARGET1"], ["section", "F0TARGET2", "note"]]

    @pytest.mark.parametrize("words", ["for sale", ""], ids=["with words", "only a photo"])
    @pytest.mark.parametrize(
        ("slack_options", "expected"),
        [
            ({"ready_after": 10_000}, "file_not_ready"),
            ({"types": {"first.jpg": "image/heic"}}, "file_type_not_shown"),
            ({"upload_error": "storage_limit_reached"}, "storage_limit_reached"),
            ({"refuse_images": True}, "invalid_blocks"),
        ],
    )
    def test_a_photo_that_cannot_be_shown_leaves_the_note_and_is_reported(self, write, slack_options, expected, words):
        slack, blocks, error = write([_preview([self.first], words)], **slack_options)

        assert error == expected
        assert _quote_layout(blocks) == [["section", "note"] if words else ["note"]]
        # A connected instance must answer before the sender's 30 seconds are up.
        assert slack.now < 20

    @pytest.mark.parametrize(
        ("names", "expected"),
        [
            (["first.jpg", "second.jpg"], "F0TARGET2"),
            (["first.jpg", "second.jpg", "third.jpg"], ["F0TARGET2", "F0TARGET3"]),
        ],
    )
    def test_one_photo_slack_cannot_show_does_not_take_the_others_with_it(self, write, names, expected):
        photos = [_source_photo(f"F0PHOTO00{i}", name) for i, name in enumerate(names)]
        _slack, blocks, error = write([_preview(photos, "for sale")], types={"first.jpg": "image/heic"})

        assert error == "file_type_not_shown"
        assert _quote_layout(blocks) == [["section", expected, "note"]]

    def test_a_quote_missing_two_things_has_one_note(self, write):
        _slack, blocks, error = write([_preview([self.first, _PDF], "for sale")], upload_error="storage_limit_reached")

        assert error == "storage_limit_reached"
        assert _quote_layout(blocks) == [["section", "note"]]

    def test_a_removed_preview_takes_its_quote(self, tmp_path):
        with ExitStack() as stack:
            slack = _FakeSlack(stack, tmp_path)
            assert slack.edit([], []) == (True, None)

        assert _quote_layout(slack.posts[0]["blocks"]) == []
        assert slack.posts[0]["attachments"] == []


class TestOwnFilesBesideAQuote:
    """The author's own files are attached to the copy, apart from the quote's photos."""

    own = _source_photo("F0MINE0001", "mine.jpg")
    quoted = _source_photo("F0PHOTO001", "first.jpg")

    def _create(self, tmp_path, **slack_options):
        with ExitStack() as stack:
            slack = _FakeSlack(stack, tmp_path, **slack_options)
            ts, _posted_as, error = slack.create([_preview([self.quoted], "for sale")], [self.own, self.quoted])
        assert ts == "20.0"
        assert slack.posts == []
        assert len(slack.shares) == 1
        assert [item["title"] for item in slack.shares[0]["files"]] == ["mine.jpg"]
        return slack, json.loads(slack.shares[0].get("blocks") or "[]"), error

    def test_only_the_authors_own_file_is_attached(self, tmp_path):
        slack, blocks, error = self._create(tmp_path)

        assert error is None
        assert _quote_layout(blocks) == [["section", "F0TARGET1"]]
        assert slack.files["F0TARGET1"]["name"] == "first.jpg"

    def test_a_refused_photo_leaves_the_quote_and_the_own_file(self, tmp_path):
        _slack, blocks, error = self._create(tmp_path, refuse_images=True)

        assert error == "invalid_blocks"
        assert _quote_layout(blocks) == [["section", "note"]]

    def test_a_refused_quote_becomes_text_and_keeps_the_own_file(self, tmp_path):
        slack, blocks, error = self._create(tmp_path, refuse_quotes=True)

        assert (blocks, error) == ([], "invalid_blocks")
        assert "for sale" in slack.shares[0]["initial_comment"]


class TestQuoteFiles:
    @pytest.mark.parametrize("outcome", ["copied", "left pending", "raises"])
    def test_an_edit_releases_the_quote_photos_it_read(self, outcome):
        """A pinned file is never evicted from the cache, so an edit must not leave one behind."""
        from handlers.message import _handle_message_edit
        from helpers import files

        row = (
            SimpleNamespace(post_id="P1", ts=1.0),
            SimpleNamespace(id=1, channel_id="C1", publishes=True),
            SimpleNamespace(id=1, team_id="T1"),
        )
        ctx = {"team_id": "T1", "channel_id": "C1", "ts": "1.0", "msg_text": "see"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(files, "_pinned", {"ab" * 32}))
            stack.enter_context(
                patch(
                    "handlers.message._get_post_records_or_leave_pending",
                    return_value=[] if outcome == "left pending" else [row],
                )
            )
            stack.enter_context(patch("handlers.message.helpers.resolve_workspace_name", return_value="Workspace A"))
            run = stack.enter_context(patch("handlers.message.helpers.run_sync_pipeline", return_value=[]))
            run.side_effect = RuntimeError("boom") if outcome == "raises" else None
            try:
                _handle_message_edit(MagicMock(), MagicMock(), ctx, [], [{"path": files.hashed_file_path("ab" * 32)}])
            except RuntimeError:
                assert outcome == "raises"
            assert run.called is (outcome != "left pending")
            assert files._pinned == set()

    def test_the_peer_keeps_the_source_file_id(self):
        envelope = _envelope(
            file_refs=[
                {
                    "path": "/tmp/photo.png",
                    "name": "photo.png",
                    "sha256": "abc",
                    "size": 12,
                    "slack_file_id": "F0PHOTO123",
                }
            ]
        )
        remote = build_remote_envelope(envelope, "C_REMOTE")
        assert remote["file_refs"][0]["slack_file_id"] == "F0PHOTO123"
        assert "path" not in remote["file_refs"][0]

    def test_an_unreadable_author_file_still_notifies_when_the_quote_photo_downloads(self):
        body = forwarded_app_post_body(text="please read")
        body["event"]["files"] = [
            {"id": "F0AUTHOR", "mode": "hosted", "url_private": "https://files.slack.com/F0AUTHOR", "name": "mine.pdf"}
        ]
        body["event"]["attachments"][0]["files"] = [_source_photo("F0PHOTO001", "quote.png", "image/png")]
        quote_file = {"path": "/tmp/quote.png", "name": "quote.png", "slack_file_id": "F0PHOTO001"}
        with ExitStack() as stack:
            mocks = _handler_patches(stack)
            stack.enter_context(patch("handlers.message._build_file_context", return_value=([], [])))
            stack.enter_context(patch("handlers.message._download_forward_files", return_value=[quote_file]))
            respond_to_message_event(body, MagicMock(), MagicMock(), {})

        mocks["new_post"].assert_called_once()
        ctx = mocks["new_post"].call_args.args[3]
        assert ctx["files_failed"] is True
        assert mocks["new_post"].call_args.args[5] == [quote_file]
