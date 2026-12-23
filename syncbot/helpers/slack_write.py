"""Actor that posts, updates, deletes, or uploads on a target Channel."""

from __future__ import annotations

import re
from typing import Any

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from helpers.conversations import get_user_token
from helpers.core import code_ticked_display_name, format_synced_from_line, safe_get
from helpers.files import get_ready_file_types, upload_files_to_slack
from helpers.message_blocks import (
    add_copy_note,
    add_quote_note,
    blocks_include_body,
    body_has_message_link,
    build_photo_blocks,
    build_share_container_blocks,
    clamp_section_text_in_blocks,
    get_quote_photos,
    is_block_image_type,
    is_share_card,
    rewrite_attachments,
    rewrite_content_blocks,
    share_card_display_name,
    text_from_attachments,
    trim_target_blocks,
)
from helpers.pending_events import FILE_ECHO, MESSAGE_ECHO, PENDING_SHARE, remember_pending_event
from helpers.slack_api import delete_message, get_user_info, post_message, slack_error_code
from helpers.slack_ts import slack_message_ts
from helpers.user_map import (
    apply_mentioned_users,
    get_display_name_and_icon_for_synced_message,
    parse_mentioned_users,
    resolve_channel_references,
    resolve_mention_for_workspace,
)
from helpers.workspace import get_bot_token
from logger import log_debug, log_error, log_info, log_warning

_NO_AUTHORIZE_ERRORS = frozenset({"invalid_auth", "not_authed", "token_revoked", "missing_scope", "account_inactive"})
_USER_WRITE_ERRORS = _NO_AUTHORIZE_ERRORS | frozenset({"not_in_channel", "channel_not_found", "restricted_action"})
# Reasons SyncBot gives itself. Any other failure without a Slack code is retried by the pipeline.
_WRITE_REASONS = frozenset({"bot_token_unavailable", "empty_message_create"})
# Slack asking for a later try. Retried by the pipeline, like a failure without a Slack code.
_TRY_AGAIN_ERRORS = frozenset(
    {"ratelimited", "internal_error", "fatal_error", "service_unavailable", "request_timeout"}
)
_BLOCK_ERRORS = frozenset({"invalid_blocks", "invalid_blocks_format", "msg_blocks_too_long", "invalid_attachments"})


def _bot_token_for(workspace) -> str:
    token = get_bot_token(workspace)
    if not token:
        raise ValueError("bot_token_unavailable")
    return token


def pick_write_token(workspace, mapped_user_id: str | None) -> tuple[str, str | None]:
    """Return ``(token, posted_as_user_id)``. Null posted_as means bot customize."""
    if mapped_user_id:
        user_token = get_user_token(workspace.team_id, mapped_user_id)
        if user_token:
            return user_token, mapped_user_id
    return _bot_token_for(workspace), None


def _remember_message_echo(team_id: str | None, user_id: str | None, channel_id: str, ts: str | None) -> None:
    """SyncBot wrote *ts* as *user_id*: remember it, so the events that brings are skipped."""
    remember_pending_event(
        MESSAGE_ECHO, target_team_id=team_id, target_user_id=user_id, target_channel_id=channel_id, target_ts=ts
    )


def _source_display_name(user_id: str, people: list | None) -> str | None:
    """Display name the origin put on the envelope for *user_id*."""
    for person in people or []:
        if not isinstance(person, dict) or person.get("user_id") != user_id:
            continue
        name = person.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _get_quote_author(
    user_id: str,
    *,
    source_client: WebClient | None,
    target_client: WebClient,
    source_workspace_id: int,
    target_workspace_id: int,
    people: list | None = None,
    workspace_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Name for a quote's title, and the mapped person's target user id.

    Unmapped: the source display name with the Workspace, and no id.
    """
    if not user_id or not target_workspace_id:
        return None, None
    source_name = _source_display_name(user_id, people)
    if source_name is None and source_client is not None:
        source_name, _icon = get_user_info(source_client, user_id)
    mapped_id = None
    try:
        display_name, _icon, is_mapped, mapped_id = get_display_name_and_icon_for_synced_message(
            user_id,
            source_workspace_id,
            source_name,
            None,
            target_client,
            target_workspace_id,
            source_client=source_client,
        )
    except Exception:
        display_name, is_mapped, mapped_id = None, False, None
    name = display_name or source_name
    if not (isinstance(name, str) and name.strip()) or "<@" in name:
        return None, None
    shown = format_synced_from_line(name, None if is_mapped else workspace_name)
    if is_mapped and isinstance(mapped_id, str) and mapped_id:
        return shown, mapped_id
    return shown, None


def _target_profile_url(target_client: WebClient, user_id: str | None) -> str | None:
    """Profile URL for a mapped person in the target workspace."""
    if not user_id:
        return None
    try:
        info = target_client.team_info()
    except Exception:
        return None
    domain = safe_get(info, "team", "domain")
    if not isinstance(domain, str) or not domain.strip():
        return None
    return f"https://{domain.strip()}.slack.com/team/{user_id}"


def _quote_author_lookups(
    *,
    source_client: WebClient | None,
    target_client: WebClient,
    source_workspace_id: int,
    target_workspace_id: int,
    people: list | None,
    workspace_name: str | None,
):
    """Name and profile URL for a quoted person, looked up once per user id."""
    cache: dict[str, tuple[str | None, str | None]] = {}

    def _resolved(user_id: str) -> tuple[str | None, str | None]:
        if user_id not in cache:
            cache[user_id] = _get_quote_author(
                user_id,
                source_client=source_client,
                target_client=target_client,
                source_workspace_id=source_workspace_id,
                target_workspace_id=target_workspace_id,
                people=people,
                workspace_name=workspace_name,
            )
        return cache[user_id]

    def name_for(user_id: str) -> str | None:
        return _resolved(user_id)[0]

    def url_for(user_id: str) -> str | None:
        return _target_profile_url(target_client, _resolved(user_id)[1])

    return name_for, url_for


def build_target_blocks(
    *,
    content_blocks: list[dict],
    photo_blocks: list[dict],
    source_client: WebClient,
    target_client: WebClient,
    source_workspace_id: int,
    target_workspace_id: int,
    source_ws,
    source_workspace_name: str | None,
    mentioned_users: list[dict],
) -> list[dict]:
    """Content blocks rewritten for the target, plus image blocks."""
    if not content_blocks:
        return list(photo_blocks or [])

    def rewrite_mrkdwn(text: str) -> str:
        adapted = resolve_channel_references(text, source_client, source_ws)

        def repl(match: re.Match) -> str:
            return resolve_mention_for_workspace(
                source_client,
                match.group(1),
                source_workspace_id,
                target_client,
                target_workspace_id,
            )

        return re.sub(r"<@(\w+)>", repl, adapted or "")

    resolved_by_uid: dict[str, str] = {}

    def map_user_id(uid: str) -> str | None:
        tag = resolve_mention_for_workspace(
            source_client,
            uid,
            source_workspace_id,
            target_client,
            target_workspace_id,
        )
        resolved_by_uid[uid] = tag
        m = re.fullmatch(r"<@(\w+)>", tag or "")
        return m.group(1) if m else None

    names = {u.get("user_id"): u.get("user_name") for u in mentioned_users or []}

    def unmapped_label(uid: str) -> str:
        tag = resolved_by_uid.get(uid)
        if tag and not re.fullmatch(r"<@\w+>", tag):
            return tag
        return code_ticked_display_name(names.get(uid) or "Someone", source_workspace_name)

    rewritten = rewrite_content_blocks(content_blocks, rewrite_mrkdwn, map_user_id, unmapped_label)
    return trim_target_blocks(rewritten + (photo_blocks or []))


def _blocks_for_file_share(adapted_text: str, target_blocks: list[dict] | None) -> list[dict] | None:
    """Message body for a file share. Slack drops blocks when a comment is also set."""
    blocks = list(target_blocks or [])
    text = (adapted_text or "").strip()
    if text and not blocks_include_body(blocks):
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}, *blocks]
    return blocks or None


def _upload_target_files(
    *,
    token: str,
    channel_id: str,
    files: list,
    initial_comment: str | None,
    thread_ts: str | None,
    reply_broadcast: bool,
    team_id: str | None,
    as_user: str | None,
    post_id: str | None = None,
    sync_channel_id: int | None = None,
    source_user_id: str | None = None,
    source_team_id: str | None = None,
    blocks: list[dict] | None = None,
    username: str | None = None,
    icon_url: str | None = None,
) -> str | None:
    """Upload files on the target; remember echo when posted as a mapped user."""

    uploaded_ids: list[str] = []

    def _remember_files(file_ids) -> None:
        uploaded_ids.extend(str(file_id) for file_id in file_ids if file_id)
        if as_user:
            for file_id in file_ids:
                if file_id:
                    remember_pending_event(
                        FILE_ECHO, target_team_id=team_id, target_user_id=as_user, file_id=str(file_id)
                    )

    def _remember_ts(ts: str) -> None:
        if as_user:
            _remember_message_echo(team_id, as_user, channel_id, ts)

    _, file_ts = upload_files_to_slack(
        bot_token=token,
        channel_id=channel_id,
        files=files,
        initial_comment=initial_comment,
        blocks=blocks,
        username=username,
        icon_url=icon_url,
        thread_ts=thread_ts,
        reply_broadcast=reply_broadcast,
        after_upload=_remember_files,
        after_share_ts=_remember_ts,
    )
    if not file_ts and post_id and team_id and sync_channel_id:
        for file_id in uploaded_ids:
            remember_pending_event(
                PENDING_SHARE,
                target_team_id=team_id,
                target_channel_id=channel_id,
                file_id=file_id,
                post_id=post_id,
                target_sync_channel_id=sync_channel_id,
                source_team_id=source_team_id,
                source_user_id=source_user_id,
                target_user_id=as_user,
            )
        if uploaded_ids:
            log_debug(
                "file_share_ts",
                channel_id=channel_id,
                ts=None,
                source="pending",
                post_id=post_id,
                file_id=uploaded_ids[0],
            )
    return file_ts


def _post_target_text(
    *,
    token: str,
    channel_id: str,
    adapted_text: str,
    target_blocks: list[dict] | None,
    attachments: list[dict] | None,
    thread_ts: str | None,
    reply_broadcast: bool,
    customize: bool,
    name_for_target: str,
    target_icon_url: str | None,
    user_avatar_url: str | None,
    remote_workspace_label: str | None,
    team_id: str | None,
    as_user: str | None,
    post_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Post a target message that has no file."""
    post_kwargs: dict[str, Any] = {
        "bot_token": token,
        "channel_id": channel_id,
        "msg_text": adapted_text,
        "blocks": target_blocks or None,
        "thread_ts": thread_ts,
        "reply_broadcast": reply_broadcast,
        "post_id": post_id,
    }
    if attachments:
        post_kwargs["attachments"] = attachments
    if customize:
        post_kwargs["user_name"] = name_for_target
        post_kwargs["user_profile_url"] = target_icon_url or user_avatar_url
        post_kwargs["workspace_name"] = remote_workspace_label

    res = post_message(**post_kwargs)
    ts = safe_get(res, "ts")
    if as_user and ts:
        _remember_message_echo(team_id, as_user, channel_id, ts)
    return ts, as_user


def _mentioned_users_from_envelope(envelope: dict[str, Any]) -> list[dict]:
    """Mention rows from envelope ``people`` (author excluded)."""
    people = envelope.get("people") or []
    source_user_id = envelope.get("source_user_id")
    out: list[dict] = []
    for person in people:
        uid = person.get("user_id")
        if not uid or uid == source_user_id:
            continue
        out.append(
            {
                "user_id": uid,
                "user_name": person.get("name"),
                "email": person.get("email"),
                "user_profile_url": person.get("avatar_url"),
            }
        )
    return out


def _build_target_attachments(
    envelope: dict[str, Any],
    *,
    source_client: WebClient | None,
    target_client: WebClient,
    source_workspace_id: int,
    target_workspace_id: int,
    source_ws,
    workspace_name: str | None,
    mentioned_users: list[dict],
) -> list[dict]:
    """Envelope attachments with the same rewrites as the message body.

    A peer's envelope was already rewritten on arrival (``_prepare_inbound_envelope``).
    """
    attachments = [item for item in (envelope.get("attachments") or []) if isinstance(item, dict)]
    if not attachments or not source_client:
        return attachments

    def rewrite_mrkdwn(value: str) -> str:
        adapted = apply_mentioned_users(
            value,
            source_client,
            target_client,
            mentioned_users,
            source_workspace_id=source_workspace_id,
            target_workspace_id=target_workspace_id,
        )
        return resolve_channel_references(adapted, source_client, source_ws)

    def rewrite_blocks(blocks: list[dict]) -> list[dict]:
        return build_target_blocks(
            content_blocks=blocks,
            photo_blocks=[],
            source_client=source_client,
            target_client=target_client,
            source_workspace_id=source_workspace_id,
            target_workspace_id=target_workspace_id,
            source_ws=source_ws,
            source_workspace_name=workspace_name,
            mentioned_users=mentioned_users,
        )

    return rewrite_attachments(attachments, rewrite_mrkdwn, rewrite_blocks)


def _build_upload_attachment_blocks(attachments: list[dict]) -> list[dict]:
    """Blocks for attachments on a file share. An upload takes ``blocks``, not ``attachments``."""
    blocks: list[dict] = []
    for attachment in attachments:
        words = text_from_attachments([attachment]).strip()
        if words:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": words}})
    return clamp_section_text_in_blocks(blocks)


def _quote_attachment_words(
    attachments: list[dict], name_for_author, workspace_name: str | None, body_text: str | None
) -> str:
    """Source link, author title, and the quoted words, taken before the card becomes a container.

    The link is left out when *body_text* already has it.
    """
    parts: list[str] = []
    for attachment in attachments:
        if not is_share_card(attachment):
            continue
        label = _get_message_link_label(attachment)
        if label and not body_has_message_link(body_text, None, attachment.get("from_url")):
            parts.append(f"<{attachment['from_url']}|{label}>")
        parts.append(share_card_display_name(attachment, name_for_author, workspace_name=workspace_name))
        words = text_from_attachments([attachment]).strip()
        if words:
            parts.append(words)
    return "\n".join(parts)


def _build_refused_copy_text(text: str | None, quote_words: str, other_words: str) -> str:
    """Text for a copy whose blocks or attachments Slack refused: their words, then the copy note."""
    parts = [(text or "").strip(), (quote_words or "").strip(), (other_words or "").strip()]
    return add_copy_note("\n".join(part for part in parts if part), [])[0] or ""


def _get_quote_photo_ids(attachments: list[dict]) -> set[str]:
    """Source file ids of the photos in the quote cards."""
    cards = [item for item in attachments if is_share_card(item)]
    return {
        photo["slack_file"]["id"]
        for card in cards
        for block in card.get("blocks") or []
        for photo in get_quote_photos(block)
    }


def _place_quote_photos(blocks: list[dict], target_ids: dict[str, str]) -> list[dict]:
    """*blocks* with each photo inside a quote named by its target file id.

    *target_ids* is source file id to target file id. A photo without one is left out,
    and the quote says so.
    """
    placed: list[dict] = []
    for block in blocks:
        if block.get("type") != "container":
            placed.append(block)
            continue
        children: list[dict] = []
        left_out = False
        for child in block["child_blocks"]:
            photos = get_quote_photos(child)
            if not photos:
                children.append(child)
                continue
            shown = [
                {**photo, "slack_file": {"id": target_ids[photo["slack_file"]["id"]]}}
                for photo in photos
                if photo["slack_file"]["id"] in target_ids
            ]
            left_out = left_out or len(shown) < len(photos)
            children.extend(build_photo_blocks(shown))
        if left_out:
            children = add_quote_note(children)
        placed.append({**block, "child_blocks": children})
    return placed


def _get_message_link_label(attachment: dict) -> str | None:
    """``Message in #channel (Workspace)``, from the card's rewritten ``message_link``."""
    link = attachment.get("message_link")
    if not isinstance(link, str) or not link:
        return None
    return link.strip("<>").partition("|")[2] or "Message"


def _blocks_with_quote_cards(
    blocks: list[dict],
    attachments: list[dict],
    name_for_author,
    *,
    workspace_name: str | None = None,
    url_for_author=None,
    body_text: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Move each quote card into the message as a container."""
    kept: list[dict] = []
    quote_blocks: list[dict] = []
    for attachment in attachments:
        if is_share_card(attachment):
            name = share_card_display_name(attachment, name_for_author, workspace_name=workspace_name)
            author_url = None
            user_id = attachment.get("author_user_id")
            if url_for_author and isinstance(user_id, str) and user_id:
                author_url = url_for_author(user_id)
            label = None
            if not body_has_message_link(body_text, blocks, attachment.get("from_url")):
                label = _get_message_link_label(attachment)
            quote_blocks.extend(build_share_container_blocks(attachment, name, author_url, label))
        else:
            kept.append(attachment)
    return trim_target_blocks([*blocks, *quote_blocks]), kept


def _upload_photos_for_blocks(
    *,
    token: str,
    files: list[dict],
    team_id: str | None,
    as_user: str | None,
) -> tuple[dict[str, str], str | None]:
    """Upload the photos in *files* without sharing them into the Channel, for image blocks.

    Returns ``(target_ids, error)``. *target_ids* is source file id to target file id,
    for each photo Slack has processed and can show in a block. *error* is the reason
    when any photo is missing from it. A failed upload never holds back the message.
    """
    photos = [ref for ref in files if is_block_image_type(ref.get("mimetype"))]
    if not photos:
        return {}, None
    uploaded_ids: list[str] = []

    def _remember(file_ids) -> None:
        uploaded_ids.extend(str(file_id) for file_id in file_ids)
        if as_user:
            for file_id in uploaded_ids:
                remember_pending_event(FILE_ECHO, target_team_id=team_id, target_user_id=as_user, file_id=file_id)

    try:
        upload_files_to_slack(bot_token=token, channel_id="", files=photos, share=False, after_upload=_remember)
    except Exception as exc:
        return {}, slack_error_code(exc) or "upload_failed"
    types = get_ready_file_types(token, uploaded_ids)
    target_ids = {
        str(ref.get("slack_file_id")): file_id
        for ref, file_id in zip(photos, uploaded_ids, strict=True)
        if is_block_image_type(types.get(file_id))
    }
    if len(target_ids) == len(photos):
        return target_ids, None
    return target_ids, "file_not_ready" if len(types) < len(uploaded_ids) else "file_type_not_shown"


def slack_write_create(
    *,
    envelope: dict[str, Any],
    sync_channel,
    workspace,
    source_client: WebClient | None = None,
    thread_ts: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Create a message on the target. Returns ``(ts, posted_as, error)``."""
    from helpers.workspace import get_workspace_by_id

    source_workspace_id = envelope.get("source_workspace_id") or 0
    source_user_id = envelope.get("source_user_id")
    user_name = envelope.get("user_name")
    user_avatar_url = envelope.get("user_avatar_url")
    workspace_name = envelope.get("workspace_name")
    msg_text = envelope.get("text") or ""
    reply_broadcast = bool(envelope.get("reply_broadcast"))
    file_refs = []
    seen_files: set[str] = set()
    for item in envelope.get("file_refs") or []:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("slack_file_id") or "")
        if file_id and file_id in seen_files:
            continue
        if file_id:
            seen_files.add(file_id)
        file_refs.append(item)
    content_blocks = list(envelope.get("blocks") or [])
    images = list(envelope.get("images") or [])
    post_id = envelope.get("post_id")

    bot_token = _bot_token_for(workspace)
    target_client = WebClient(token=bot_token)
    target_display_name, target_icon_url, author_is_mapped, mapped_user_id = (
        get_display_name_and_icon_for_synced_message(
            source_user_id or "",
            source_workspace_id,
            user_name,
            user_avatar_url,
            target_client,
            workspace.id,
            source_client=source_client,
            known_mapped_user_id=envelope.get("mapped_user_id"),
        )
    )
    name_for_target = target_display_name or user_name or "Someone"
    remote_workspace_label = None if author_is_mapped else workspace_name

    write_token, posted_as = pick_write_token(workspace, mapped_user_id)
    use_customize = posted_as is None

    mentioned_users = _mentioned_users_from_envelope(envelope)
    if source_client and msg_text and "<@" in msg_text and not mentioned_users:
        mentioned_users = parse_mentioned_users(msg_text, source_client)

    adapted_text = msg_text
    source_ws = get_workspace_by_id(source_workspace_id) if source_workspace_id else None
    if source_client:
        adapted_text = apply_mentioned_users(
            msg_text,
            source_client,
            target_client,
            mentioned_users,
            source_workspace_id=source_workspace_id,
            target_workspace_id=workspace.id,
        )
        adapted_text = resolve_channel_references(adapted_text, source_client, source_ws)

    target_blocks: list[dict] = []
    if source_client and (content_blocks or images):
        target_blocks = build_target_blocks(
            content_blocks=content_blocks,
            photo_blocks=images,
            source_client=source_client,
            target_client=target_client,
            source_workspace_id=source_workspace_id,
            target_workspace_id=workspace.id,
            source_ws=source_ws,
            source_workspace_name=workspace_name,
            mentioned_users=mentioned_users,
        )
    elif content_blocks:
        target_blocks = trim_target_blocks(list(content_blocks) + list(images or []))
    elif images:
        target_blocks = list(images)

    adapted_attachments = _build_target_attachments(
        envelope,
        source_client=source_client,
        target_client=target_client,
        source_workspace_id=source_workspace_id,
        target_workspace_id=workspace.id,
        source_ws=source_ws,
        workspace_name=workspace_name,
        mentioned_users=mentioned_users,
    )

    _quote_name, _quote_url = _quote_author_lookups(
        source_client=source_client,
        target_client=target_client,
        source_workspace_id=source_workspace_id,
        target_workspace_id=workspace.id,
        people=envelope.get("people"),
        workspace_name=workspace_name,
    )

    quote_photo_ids = _get_quote_photo_ids(adapted_attachments)
    quote_words = _quote_attachment_words(adapted_attachments, _quote_name, workspace_name, adapted_text)
    other_words = text_from_attachments([item for item in adapted_attachments if not is_share_card(item)])
    author_has_body = blocks_include_body(target_blocks)
    had_quotes = any(is_share_card(item) for item in adapted_attachments)
    target_blocks, adapted_attachments = _blocks_with_quote_cards(
        target_blocks,
        adapted_attachments,
        _quote_name,
        workspace_name=workspace_name,
        url_for_author=_quote_url,
        body_text=adapted_text,
    )
    if had_quotes and (adapted_text or "").strip() and not author_has_body:
        target_blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": adapted_text.strip()}},
            *target_blocks,
        ]
    refused_text = _build_refused_copy_text(adapted_text, quote_words, other_words)

    quote_photos = [ref for ref in file_refs if ref.get("slack_file_id") in quote_photo_ids]
    own_files = [ref for ref in file_refs if ref.get("slack_file_id") not in quote_photo_ids]
    pending_apply = {
        "sync_channel_id": sync_channel.id,
        "source_user_id": source_user_id or None,
        "source_team_id": envelope.get("source_team_id") or None,
    }

    def _write(
        token: str,
        customize: bool,
        as_user: str | None,
        *,
        blocks: list[dict],
        use_attachments: bool = True,
        text: str | None = None,
    ) -> tuple[str | None, str | None]:
        post_text = adapted_text if text is None else text
        post_attachments = adapted_attachments if use_attachments else []
        # The file share is the message. Blocks and a comment together drop the blocks.
        # Bot customize sets the from line on every share, including file-only.
        if own_files:
            share_blocks = None
            if blocks or post_attachments:
                body = _blocks_for_file_share(post_text, blocks) or []
                share_blocks = trim_target_blocks([*body, *_build_upload_attachment_blocks(post_attachments)]) or None
            ts = _upload_target_files(
                token=token,
                channel_id=sync_channel.channel_id,
                files=own_files,
                initial_comment=None if share_blocks else ((post_text or "").strip() or None),
                blocks=share_blocks,
                username=format_synced_from_line(name_for_target, remote_workspace_label) if customize else None,
                icon_url=(target_icon_url or user_avatar_url) if customize else None,
                thread_ts=thread_ts,
                reply_broadcast=reply_broadcast,
                team_id=workspace.team_id,
                as_user=as_user,
                post_id=post_id,
                **pending_apply,
            )
            return ts, as_user
        if not (post_text or "").strip() and not blocks and not post_attachments:
            raise RuntimeError("empty_message_create")
        return _post_target_text(
            token=token,
            channel_id=sync_channel.channel_id,
            adapted_text=post_text,
            target_blocks=blocks,
            attachments=post_attachments,
            thread_ts=thread_ts,
            reply_broadcast=reply_broadcast,
            customize=customize,
            name_for_target=name_for_target,
            target_icon_url=target_icon_url,
            user_avatar_url=user_avatar_url,
            remote_workspace_label=remote_workspace_label,
            team_id=workspace.team_id,
            as_user=as_user,
            post_id=post_id,
        )

    def _fail_create(exc: Exception) -> tuple[None, None, str]:
        code = slack_error_code(exc) or (str(exc) if str(exc) in _WRITE_REASONS else None)
        log_warning("slack_write_create_failed", channel_id=sync_channel.channel_id, error=code or str(exc))
        if code is None or code in _TRY_AGAIN_ERRORS:
            # Not a final answer from Slack (a timeout, a dropped connection, or a rate limit): the pipeline tries again.
            raise exc
        if file_refs:
            log_error(
                "file_share_failed",
                reason="upload_failed",
                channel_id=sync_channel.channel_id,
                error=code,
                post_id=envelope.get("post_id"),
                thread_post_id=envelope.get("thread_post_id"),
            )
        return None, None, code

    def _write_or_text(token: str, customize: bool, as_user: str | None) -> tuple[str | None, str | None, str | None]:
        """The whole message, then the quotes without their photos, then its words as text.

        Slack refuses the whole message for one block or attachment it will not take,
        and the text already carries those words. The code of a reduced copy tells the
        pipeline, so the author hears about it. Raises what Slack raised otherwise.
        """
        target_ids, photo_error = _upload_photos_for_blocks(
            token=token, files=quote_photos, team_id=workspace.team_id, as_user=as_user
        )
        try:
            ts, posted = _write(token, customize, as_user, blocks=_place_quote_photos(target_blocks, target_ids))
            return ts, posted, (photo_error if ts else None)
        except SlackApiError as exc:
            code = slack_error_code(exc)
            if code not in _BLOCK_ERRORS or not (target_blocks or adapted_attachments):
                raise
            log_warning(
                "slack_write_blocks_refused",
                channel_id=sync_channel.channel_id,
                error=code,
                block_types=sorted({b.get("type") for b in target_blocks if isinstance(b, dict) and b.get("type")}),
            )
        if target_ids:
            try:
                ts, posted = _write(token, customize, as_user, blocks=_place_quote_photos(target_blocks, {}))
                return ts, posted, (code if ts else None)
            except SlackApiError as retry_exc:
                if slack_error_code(retry_exc) not in _BLOCK_ERRORS:
                    raise
        ts, posted = _write(token, customize, as_user, blocks=[], use_attachments=False, text=refused_text)
        return ts, posted, (code if ts else None)

    try:
        return _write_or_text(write_token, use_customize, posted_as)
    except SlackApiError as exc:
        code = slack_error_code(exc)
        # The person's token was refused, on the whole message or on its text: the bot posts it.
        # Only the bot's refusal reaches apply_target, which pauses on it.
        if posted_as and code in _USER_WRITE_ERRORS:
            log_info("slack_write_user_fallback_bot", channel_id=sync_channel.channel_id, error=code)
            try:
                return _write_or_text(bot_token, True, None)
            except Exception as retry_exc:
                return _fail_create(retry_exc)
        return _fail_create(exc)
    except Exception as exc:
        return _fail_create(exc)


def slack_write_edit(
    *,
    envelope: dict[str, Any],
    sync_channel,
    workspace,
    target_post_meta,
    source_client: WebClient | None = None,
) -> tuple[bool, str | None]:
    """Edit an existing target message. Sticky token from posted_as_user_id.

    Returns ``(ok, error)``. A refused card retried as text is ``(True, code)``.
    """
    from helpers.workspace import get_workspace_by_id

    posted_as = getattr(target_post_meta, "posted_as_user_id", None)
    update_ts = slack_message_ts(target_post_meta.ts)
    msg_text = envelope.get("text") or ""
    content_blocks = list(envelope.get("blocks") or [])
    images = list(envelope.get("images") or [])
    source_workspace_id = envelope.get("source_workspace_id") or 0
    workspace_name = envelope.get("workspace_name")

    bot_token = _bot_token_for(workspace)
    target_client = WebClient(token=bot_token)
    token = bot_token
    used_user_token = False
    if posted_as:
        user_token = get_user_token(workspace.team_id, posted_as)
        if user_token:
            token = user_token
            used_user_token = True
        else:
            log_info("slack_write_user_fallback_bot", channel_id=sync_channel.channel_id, error="no_user_token")

    mentioned_users: list[dict] = []
    adapted_text = msg_text
    target_blocks: list[dict] = []
    source_ws = get_workspace_by_id(source_workspace_id) if source_workspace_id else None
    if source_client:
        mentioned_users = _mentioned_users_from_envelope(envelope)
        if msg_text and "<@" in msg_text and not mentioned_users:
            mentioned_users = parse_mentioned_users(msg_text, source_client)
        adapted_text = apply_mentioned_users(
            msg_text,
            source_client,
            target_client,
            mentioned_users,
            source_workspace_id=source_workspace_id,
            target_workspace_id=workspace.id,
        )
        adapted_text = resolve_channel_references(adapted_text, source_client, source_ws)
        if content_blocks or images:
            target_blocks = build_target_blocks(
                content_blocks=content_blocks,
                photo_blocks=images,
                source_client=source_client,
                target_client=target_client,
                source_workspace_id=source_workspace_id,
                target_workspace_id=workspace.id,
                source_ws=source_ws,
                source_workspace_name=workspace_name,
                mentioned_users=mentioned_users,
            )
    elif content_blocks:
        target_blocks = trim_target_blocks(list(content_blocks) + list(images or []))
    elif images:
        target_blocks = list(images)
    adapted_attachments = _build_target_attachments(
        envelope,
        source_client=source_client,
        target_client=target_client,
        source_workspace_id=source_workspace_id,
        target_workspace_id=workspace.id,
        source_ws=source_ws,
        workspace_name=workspace_name,
        mentioned_users=mentioned_users,
    )

    _quote_name, _quote_url = _quote_author_lookups(
        source_client=source_client,
        target_client=target_client,
        source_workspace_id=source_workspace_id,
        target_workspace_id=workspace.id,
        people=envelope.get("people"),
        workspace_name=workspace_name,
    )

    quote_photo_ids = _get_quote_photo_ids(adapted_attachments)
    quote_words = _quote_attachment_words(adapted_attachments, _quote_name, workspace_name, adapted_text)
    other_words = text_from_attachments([item for item in adapted_attachments if not is_share_card(item)])
    author_has_body = blocks_include_body(target_blocks)
    had_quotes = any(is_share_card(item) for item in adapted_attachments)
    target_blocks, adapted_attachments = _blocks_with_quote_cards(
        target_blocks,
        adapted_attachments,
        _quote_name,
        workspace_name=workspace_name,
        url_for_author=_quote_url,
        body_text=adapted_text,
    )
    if had_quotes and (adapted_text or "").strip() and not author_has_body:
        target_blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": adapted_text.strip()}},
            *target_blocks,
        ]
    refused_text = _build_refused_copy_text(adapted_text, quote_words, other_words)
    file_refs = [item for item in (envelope.get("file_refs") or []) if isinstance(item, dict)]
    quote_photos = [ref for ref in file_refs if ref.get("slack_file_id") in quote_photo_ids]

    def _update(
        write_token: str,
        as_user: str | None,
        *,
        text_only: bool = False,
        blocks: list[dict] | None = None,
    ) -> None:
        # Text only is the last retry after Slack refused the blocks or attachments.
        use_blocks = [] if text_only else blocks
        post_message(
            bot_token=write_token,
            channel_id=sync_channel.channel_id,
            msg_text=refused_text if text_only else adapted_text,
            update_ts=update_ts,
            blocks=trim_target_blocks(use_blocks) or None,
            attachments=[] if text_only else adapted_attachments,
        )
        if as_user:
            _remember_message_echo(workspace.team_id, as_user, sync_channel.channel_id, update_ts)

    def _update_or_text(write_token: str, as_user: str | None) -> tuple[bool, str | None]:
        """The whole edit, then the quotes without their photos, then its words as text."""
        target_ids, photo_error = _upload_photos_for_blocks(
            token=write_token, files=quote_photos, team_id=workspace.team_id, as_user=as_user
        )
        try:
            _update(write_token, as_user, blocks=_place_quote_photos(target_blocks, target_ids))
            return True, photo_error
        except SlackApiError as exc:
            code = slack_error_code(exc)
            if code not in _BLOCK_ERRORS or not (target_blocks or adapted_attachments):
                raise
            log_warning(
                "slack_write_blocks_refused",
                channel_id=sync_channel.channel_id,
                error=code,
                block_types=sorted({b.get("type") for b in target_blocks if isinstance(b, dict) and b.get("type")}),
            )
        if target_ids:
            try:
                _update(write_token, as_user, blocks=_place_quote_photos(target_blocks, {}))
                return True, code
            except SlackApiError as retry_exc:
                if slack_error_code(retry_exc) not in _BLOCK_ERRORS:
                    raise
        _update(write_token, as_user, text_only=True)
        return True, code

    try:
        return _update_or_text(token, posted_as if used_user_token else None)
    except SlackApiError as exc:
        code = slack_error_code(exc)
        # The person's token was refused, on the whole edit or on its text: try the bot, whose
        # refusal is the one apply_target pauses on.
        if used_user_token and code in _USER_WRITE_ERRORS | {"cant_update_message"}:
            log_info("slack_write_user_fallback_bot", channel_id=sync_channel.channel_id, error=code)
            try:
                return _update_or_text(bot_token, None)
            except SlackApiError as retry_exc:
                retry_code = slack_error_code(retry_exc)
                log_warning(
                    "slack_write_edit_failed", channel_id=sync_channel.channel_id, error=retry_code or str(retry_exc)
                )
                return False, retry_code or "slack_error"
            except Exception as retry_exc:
                log_warning("slack_write_edit_failed", channel_id=sync_channel.channel_id, error=str(retry_exc))
                return False, type(retry_exc).__name__
        log_warning("slack_write_edit_failed", channel_id=sync_channel.channel_id, error=code or str(exc))
        return False, code or "slack_error"
    except Exception as exc:
        log_warning("slack_write_edit_failed", channel_id=sync_channel.channel_id, error=str(exc))
        return False, type(exc).__name__


def slack_write_delete(*, sync_channel, workspace, target_post_meta) -> tuple[bool, str | None]:
    """Delete a target message. Sticky token from posted_as_user_id.

    Returns ``(ok, error)``. A copy that is already gone is ``(True, None)``.
    """
    posted_as = getattr(target_post_meta, "posted_as_user_id", None)
    ts = slack_message_ts(target_post_meta.ts)
    bot_token = _bot_token_for(workspace)
    token = bot_token
    if posted_as:
        user_token = get_user_token(workspace.team_id, posted_as)
        if user_token:
            token = user_token
        else:
            log_warning(
                "slack_write_delete_skip_no_user_token", channel_id=sync_channel.channel_id, posted_as=posted_as
            )
            return False, "no_user_token"
    try:
        delete_message(bot_token=token, channel_id=sync_channel.channel_id, ts=ts)
        if posted_as:
            _remember_message_echo(workspace.team_id, posted_as, sync_channel.channel_id, ts)
        return True, None
    except Exception as exc:
        code = slack_error_code(exc)
        if code == "message_not_found":
            return True, None
        log_warning("slack_write_delete_failed", channel_id=sync_channel.channel_id, error=code or str(exc))
        return False, code or type(exc).__name__
