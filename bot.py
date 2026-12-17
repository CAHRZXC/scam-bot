import os
import re
import json
import uuid
import asyncio
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import FSInputFile, InputMediaPhoto
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

TOKEN = "8802626648:AAHYegmfNfmTSQoXIYkLL3Mu3Ok-QrEZI2Q"
ADMIN_ID = 8405165103
REPORTS_CHANNEL_ID = -1003725925366
CHANNEL_LINK = "https://t.me/+cowjUfhNz6kzMjNh"

DATA_FILE = "scammers.json"
PENDING_FILE = "pending_reports.json"
ACTION_REQUESTS_FILE = "report_action_requests.json"

LINK_PATTERN = re.compile(r"(https?://\S+|t\.me/\S+|www\.\S+)", re.IGNORECASE)


def load_json(filename):
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def save_json(filename, data):
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


scammers_db = load_json(DATA_FILE)
pending_reports = load_json(PENDING_FILE)
action_requests = load_json(ACTION_REQUESTS_FILE)

media_group_buffer = {}
media_group_tasks = {}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("scam_bot")

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class ReportForm(StatesGroup):
    waiting_target = State()
    waiting_details = State()
    waiting_confirm = State()


class ManageReportsForm(StatesGroup):
    waiting_target = State()


class EditMyReportForm(StatesGroup):
    waiting_new_text = State()


def get_reply_menu():
    builder = ReplyKeyboardBuilder()
    builder.button(text="Подать жалобу")
    builder.button(text="Мои жалобы")
    builder.button(text="Проверить юзер")
    builder.button(text="Статистика")
    builder.button(text="Что за бот")
    builder.adjust(2)
    return builder.as_markup(resize_keyboard=True)


def get_admin_inline_menu():
    builder = InlineKeyboardBuilder()
    builder.button(text="Управление жалобами", callback_data="manage_reports")
    builder.button(text="Список базы", callback_data="list_scammers")
    builder.button(text="Статистика", callback_data="stats")
    builder.adjust(1)
    return builder.as_markup()


def get_moderation_keyboard(report_id: str):
    builder = InlineKeyboardBuilder()
    builder.button(text="Подтвердить жалобу", callback_data=f"approve_rep:{report_id}")
    builder.button(text="Отклонить", callback_data=f"reject_rep:{report_id}")
    builder.adjust(2)
    return builder.as_markup()


def get_draft_confirm_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(text="Подтвердить", callback_data="confirm_draft_rep")
    builder.button(text="Отмена", callback_data="cancel_draft_rep")
    builder.adjust(2)
    return builder.as_markup()


def get_view_report_keyboard(post_url: str):
    builder = InlineKeyboardBuilder()
    builder.button(text="Смотреть жалобу ↗", url=post_url)
    builder.adjust(1)
    return builder.as_markup()


def build_channel_post_link(chat_id: int, message_id: int):
    raw_id = str(chat_id)
    if raw_id.startswith("-100"):
        internal_id = raw_id[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return CHANNEL_LINK


def extract_link(text: str):
    if not text:
        return None
    match = LINK_PATTERN.search(text.strip())
    if not match:
        return None
    url = match.group(0).rstrip(".,!?)];\"'")
    if url.lower().startswith(("t.me/", "www.")):
        url = "https://" + url
    return url


def extract_target(text: str):
    if not text:
        return None
    username_match = re.search(r"@[A-Za-z0-9_]{2,}", text)
    if username_match:
        return username_match.group(0)
    id_match = re.search(r"\b\d{5,15}\b", text)
    if id_match:
        return id_match.group(0)
    return None


def parse_target_identifiers(text: str):
    if not text:
        return None, None
    username_match = re.search(r"@[A-Za-z0-9_]{2,}", text)
    id_match = re.search(r"\b\d{5,15}\b", text)
    username = username_match.group(0) if username_match else None
    numeric_id = id_match.group(0) if id_match else None
    return username, numeric_id


def get_entry_usernames(key: str, db_entry) -> list[str]:
    result = []
    if key.startswith("@"):
        result.append(key)
    if isinstance(db_entry, dict) and isinstance(db_entry.get("usernames"), list):
        for u in db_entry["usernames"]:
            if isinstance(u, str) and u.startswith("@") and u.lower() not in [x.lower() for x in result]:
                result.append(u)
    return result


def normalize_entry_complaints(db_entry):
    if isinstance(db_entry, dict):
        if isinstance(db_entry.get("complaints"), list) and db_entry["complaints"]:
            return db_entry["complaints"]
        return [{
            "id": db_entry.get("complaint_id") or "legacy_0",
            "reason": db_entry.get("reason", "Не указана"),
            "proof": db_entry.get("proof", "-"),
            "post_link": db_entry.get("post_link") or CHANNEL_LINK,
        }]
    return [{
        "id": "legacy_0",
        "reason": str(db_entry),
        "proof": "-",
        "post_link": CHANNEL_LINK,
    }]


def sync_entry_summary(found_key: str):
    entry = scammers_db.get(found_key)
    if not isinstance(entry, dict):
        return
    complaints = normalize_entry_complaints(entry)
    if not complaints:
        scammers_db.pop(found_key, None)
        return
    entry["complaints"] = complaints
    entry["reason"] = complaints[-1].get("reason", "Не указана")
    entry["proof"] = complaints[-1].get("proof", "-")
    entry["post_link"] = complaints[-1].get("post_link") or CHANNEL_LINK


def find_scammer_entry(target: str):
    if not target:
        return None, None
    cleaned = (extract_target(target) or target).strip()
    query = cleaned.lower()

    for key, val in scammers_db.items():
        if key.lower() == query:
            return key, val
        if isinstance(val, dict):
            if str(val.get("id", "")).lower() == query:
                return key, val
            for u in get_entry_usernames(key, val):
                if u.lower() == query:
                    return key, val

    if not query.startswith("@") and not query.isdigit():
        at_query = "@" + query
        for key, val in scammers_db.items():
            if key.lower() == at_query:
                return key, val
            if isinstance(val, dict):
                for u in get_entry_usernames(key, val):
                    if u.lower() == at_query:
                        return key, val

    return None, None


def sync_scammer_identity(found_key: str, numeric_id: str | None = None, new_username: str | None = None):
    if found_key not in scammers_db:
        return False

    entry = scammers_db[found_key]
    complaints = normalize_entry_complaints(entry)
    existing_id = str(entry.get("id")) if isinstance(entry, dict) and entry.get("id") else None
    if not existing_id and found_key.isdigit():
        existing_id = found_key

    usernames = get_entry_usernames(found_key, entry)
    changed = False

    if numeric_id and existing_id != str(numeric_id):
        existing_id = str(numeric_id)
        changed = True

    if new_username and new_username.startswith("@"):
        if new_username.lower() not in [u.lower() for u in usernames]:
            usernames.append(new_username)
            changed = True

    if changed:
        scammers_db[found_key] = {
            "id": existing_id,
            "usernames": usernames,
            "reason": complaints[-1]["reason"],
            "proof": complaints[-1]["proof"],
            "post_link": complaints[-1]["post_link"],
            "complaints": complaints,
        }
        save_json(DATA_FILE, scammers_db)

    return changed


def resolve_display_id(target: str, message: types.Message, db_entry):
    if isinstance(db_entry, dict) and db_entry.get("id"):
        return f"<code>{db_entry['id']}</code>"
    if target.isdigit():
        return f"<code>{target}</code>"
    if message.reply_to_message and message.reply_to_message.from_user:
        rep_user = message.reply_to_message.from_user
        if rep_user.username and f"@{rep_user.username.lower()}" == target.lower():
            return f"<code>{rep_user.id}</code>"
    return "<code>Скрыт (еще не писал в группе)</code>"


def add_scammer_to_db(
    raw_target: str,
    reason: str,
    proof: str = "-",
    post_link: str = None,
    author_id: int | None = None,
    author_username: str | None = None,
):
    parsed_user, parsed_id = parse_target_identifiers(raw_target)
    extracted = parsed_user or parsed_id or raw_target.strip()
    key = extracted
    scammer_id = parsed_id or (extracted if extracted.isdigit() else None)
    final_post_link = post_link or CHANNEL_LINK

    new_complaint = {
        "id": uuid.uuid4().hex[:8],
        "reason": reason,
        "proof": proof,
        "post_link": final_post_link,
        "author_id": author_id,
        "author_username": author_username,
    }

    existing_key, existing_val = (None, None)
    if parsed_id:
        existing_key, existing_val = find_scammer_entry(parsed_id)
    if not existing_key and parsed_user:
        existing_key, existing_val = find_scammer_entry(parsed_user)
    if not existing_key:
        existing_key, existing_val = find_scammer_entry(key)

    if existing_key:
        key = existing_key
        complaints = list(normalize_entry_complaints(existing_val))
        complaints.append(new_complaint)
        existing_id = existing_val.get("id") if isinstance(existing_val, dict) else scammer_id
        usernames = get_entry_usernames(key, existing_val)
        if parsed_user and parsed_user.lower() not in [u.lower() for u in usernames]:
            usernames.append(parsed_user)

        scammers_db[key] = {
            "id": existing_id or scammer_id,
            "usernames": usernames,
            "reason": complaints[-1]["reason"],
            "proof": complaints[-1]["proof"],
            "post_link": complaints[-1]["post_link"],
            "complaints": complaints,
        }
    else:
        usernames = [parsed_user] if parsed_user else []
        scammers_db[key] = {
            "id": scammer_id,
            "usernames": usernames,
            "reason": reason,
            "proof": proof,
            "post_link": final_post_link,
            "complaints": [new_complaint],
        }

    save_json(DATA_FILE, scammers_db)
    return key, new_complaint["id"]


def delete_complaint_immediately(found_key: str, comp_id: str | None = None) -> tuple[bool, str]:
    """Мгновенно удаляет конкретную жалобу или всю запись из базы."""
    entry = scammers_db.get(found_key)
    if not entry:
        return False, "Запись не найдена."

    complaints = list(normalize_entry_complaints(entry))
    if comp_id:
        remaining = [c for c in complaints if c.get("id") != comp_id]
        if not remaining:
            scammers_db.pop(found_key, None)
            save_json(DATA_FILE, scammers_db)
            return True, f"Последняя жалоба на <b>{found_key}</b> удалена, запись убрана из базы."
        existing_id = entry.get("id") if isinstance(entry, dict) else None
        usernames = get_entry_usernames(found_key, entry)
        scammers_db[found_key] = {
            "id": existing_id,
            "usernames": usernames,
            "reason": remaining[-1]["reason"],
            "proof": remaining[-1]["proof"],
            "post_link": remaining[-1]["post_link"],
            "complaints": remaining,
        }
        save_json(DATA_FILE, scammers_db)
        return True, f"Жалоба на <b>{found_key}</b> удалена (осталось жалоб: {len(remaining)})."

    scammers_db.pop(found_key, None)
    save_json(DATA_FILE, scammers_db)
    return True, f"Все жалобы на <b>{found_key}</b> удалены из базы."


def get_user_own_complaints(user: types.User) -> list[dict]:
    items = []
    uid_str = str(user.id)
    uname_clean = (user.username or "").lstrip("@").lower()

    for key, val in scammers_db.items():
        complaints = normalize_entry_complaints(val)
        for idx, comp in enumerate(complaints):
            comp_author_id = comp.get("author_id")
            comp_author_uname = str(comp.get("author_username") or "").lstrip("@").lower()
            matched = False
            if comp_author_id is not None and str(comp_author_id) == uid_str:
                matched = True
            elif comp_author_id is None and uname_clean and comp_author_uname == uname_clean:
                matched = True

            if matched:
                items.append({
                    "scammer_key": key,
                    "complaint": comp,
                    "index": idx + 1,
                })
    return items


async def send_db_backup_to_admin(caption: str):
    try:
        db_doc = FSInputFile(DATA_FILE, filename=DATA_FILE)
        await bot.send_document(
            chat_id=ADMIN_ID,
            document=db_doc,
            caption=caption
        )
    except Exception as doc_err:
        logger.error(f"Не удалось отправить файл базы {DATA_FILE}: {doc_err}")


def format_history_block(found_key: str, found_entry) -> str:
    usernames = get_entry_usernames(found_key, found_entry)
    if not usernames:
        return ""
    lines = ["\n📜 <b>История юзернеймов:</b>"]
    for i, uname in enumerate(usernames, start=1):
        lines.append(f"{i}. {uname}")
    return "\n".join(lines)


async def send_scammer_report_card(chat_id: int, found_key: str, found_entry):
    complaints = normalize_entry_complaints(found_entry)
    latest = complaints[-1]
    reason = latest.get("reason", "Не указана")
    post_link = latest.get("post_link") or CHANNEL_LINK
    scammer_id = found_entry.get("id") if isinstance(found_entry, dict) else None
    id_display = f"<code>{scammer_id}</code>" if scammer_id else "<code>Не указан</code>"
    count_line = f"\n📌 <b>Всего жалоб в базе:</b> {len(complaints)}" if len(complaints) > 1 else ""
    history_block = format_history_block(found_key, found_entry)

    text = (
        f"📋 <b>НАЙДЕНА ЖАЛОБА</b>\n\n"
        f"👤 <b>Пользователь:</b> {found_key}\n"
        f"🆔 {id_display}\n"
        f"📌 <b>Статус:</b> ЕСТЬ ЖАЛОБА В БАЗЕ\n"
        f"📝 <b>Причина:</b> {reason}"
        f"{count_line}"
        f"{history_block}"
    )
    await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        reply_markup=get_view_report_keyboard(post_link)
    )


def format_report_preview_text(target: str, description: str, photo_count: int, media_type: str | None) -> str:
    media_note = ""
    if photo_count > 1:
        media_note = f"\n🖼 <b>Вложений:</b> альбом ({photo_count} фото)"
    elif media_type:
        media_note = f"\n📎 <b>Вложение:</b> {media_type}"

    return (
        "👁 <b>Вот так будет выглядеть ваша жалоба:</b>\n\n"
        "🚨 <b>ПОДТВЕРЖДЁННАЯ ЖАЛОБА</b>\n\n"
        f"👤 <b>Нарушитель:</b> {target}\n"
        f"📝 <b>Описание:</b> {description}"
        f"{media_note}\n\n"
        "Отправляем жалобу на проверку?"
    )


async def show_draft_preview(
    chat_id: int,
    state: FSMContext,
    sender: types.User | None,
    first_message_id: int,
    media_type: str | None,
    file_id: str | None,
    photo_ids: list[str],
    raw_text: str,
    proof_link: str | None,
):
    data = await state.get_data()
    target = data.get("report_target", "Не указан")
    sender_id = sender.id if sender else 0
    sender_info = f"@{sender.username}" if sender and sender.username else f"ID {sender_id}"
    description = raw_text.strip() if raw_text.strip() else "(без текстового описания)"

    draft = {
        "target": target,
        "sender_info": sender_info,
        "sender_id": sender_id,
        "sender_username": sender.username if sender else None,
        "description": description,
        "proof_link": proof_link,
        "media_type": media_type,
        "file_id": file_id,
        "photo_ids": photo_ids,
        "first_message_id": first_message_id,
    }
    await state.update_data(draft_report=draft)
    await state.set_state(ReportForm.waiting_confirm)

    preview_text = format_report_preview_text(
        target=target,
        description=description,
        photo_count=len(photo_ids),
        media_type=media_type,
    )
    markup = get_draft_confirm_keyboard()

    if len(photo_ids) > 1:
        album = [InputMediaPhoto(media=pid) for pid in photo_ids[:10]]
        await bot.send_media_group(chat_id=chat_id, media=album)
        await bot.send_message(
            chat_id=chat_id,
            text=preview_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    elif media_type == "photo" and file_id:
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=preview_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    elif media_type == "video" and file_id:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=preview_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=preview_text,
            parse_mode="HTML",
            reply_markup=markup,
        )


async def finalize_report_submission(
    chat_id: int,
    state: FSMContext,
    draft: dict,
):
    target = draft.get("target", "Не указан")
    sender_info = draft.get("sender_info", "Неизвестно")
    sender_id = draft.get("sender_id", 0)
    sender_username = draft.get("sender_username")
    description = draft.get("description", "(без текстового описания)")
    proof_link = draft.get("proof_link")
    media_type = draft.get("media_type")
    file_id = draft.get("file_id")
    photo_ids = draft.get("photo_ids") or []
    first_message_id = draft.get("first_message_id", 0)

    report_id = str(first_message_id) + f"_{sender_id}_{uuid.uuid4().hex[:6]}"

    pending_reports[report_id] = {
        "target": target,
        "sender_info": sender_info,
        "sender_id": sender_id,
        "sender_username": sender_username,
        "description": description,
        "proof_link": proof_link,
        "media_type": media_type,
        "file_id": file_id,
        "photo_ids": photo_ids,
    }
    save_json(PENDING_FILE, pending_reports)

    admin_text = (
        "🚨 <b>НОВАЯ ЖАЛОБА НА ПРОВЕРКУ</b>\n\n"
        f"👤 <b>Нарушитель:</b> {target}\n"
        f"📨 <b>Отправитель:</b> {sender_info} (<code>{sender_id}</code>)\n"
        f"📝 <b>Описание:</b> {description}"
    )

    try:
        if len(photo_ids) > 1:
            album = [InputMediaPhoto(media=pid) for pid in photo_ids[:10]]
            await bot.send_media_group(chat_id=ADMIN_ID, media=album)
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )
        elif media_type == "photo" and file_id:
            await bot.send_photo(
                chat_id=ADMIN_ID,
                photo=file_id,
                caption=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )
        elif media_type == "video" and file_id:
            await bot.send_video(
                chat_id=ADMIN_ID,
                video=file_id,
                caption=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )
                elif media_type == "video_note" and file_id:
            await bot.send_video_note(
                chat_id=ADMIN_ID,
                video_note=file_id
            )
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )
