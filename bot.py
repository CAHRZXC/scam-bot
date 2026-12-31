import os
import re
import sys
import json
import uuid
import asyncio
import logging
import traceback
from datetime import datetime, timezone
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import FSInputFile, InputMediaPhoto
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in environment")
    
ADMIN_ID = 8405165103
REPORTS_CHANNEL_ID = -1003725925366
CHANNEL_LINK = "https://t.me/+cowjUfhNz6kzMjNh"

DATA_FILE = "scammers.json"
PENDING_FILE = "pending_reports.json"
ACTION_REQUESTS_FILE = "report_action_requests.json"
STATS_FILE = "check_stats.json"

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
check_stats = load_json(STATS_FILE)

if not isinstance(check_stats.get("days"), dict):
    check_stats["days"] = {}
if not isinstance(check_stats.get("months"), dict):
    check_stats["months"] = {}
if not isinstance(check_stats.get("total_checks"), int):
    check_stats["total_checks"] = 0


def record_group_check():
    now = datetime.now(timezone.utc)
    day_key = now.strftime("%Y-%m-%d")
    month_key = now.strftime("%Y-%m")

    check_stats["total_checks"] = int(check_stats.get("total_checks", 0)) + 1
    check_stats["days"][day_key] = int(check_stats["days"].get(day_key, 0)) + 1
    check_stats["months"][month_key] = int(check_stats["months"].get(month_key, 0)) + 1
    save_json(STATS_FILE, check_stats)


def format_stats_text() -> str:
    now = datetime.now(timezone.utc)
    day_key = now.strftime("%Y-%m-%d")
    month_key = now.strftime("%Y-%m")

    day_checks = int(check_stats.get("days", {}).get(day_key, 0))
    month_checks = int(check_stats.get("months", {}).get(month_key, 0))
    total_checks = int(check_stats.get("total_checks", 0))

    return (
        f"Записей в базе: {len(scammers_db)}\n"
        f"Проверок в группах за день: {day_checks}\n"
        f"Проверок в группах за месяц: {month_checks}\n"
        f"Всего проверок в группах: {total_checks}"
    )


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
        elif media_type == "voice" and file_id:
            await bot.send_voice(
                chat_id=ADMIN_ID,
                voice=file_id,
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
        elif media_type == "document" and file_id:
            await bot.send_document(
                chat_id=ADMIN_ID,
                document=file_id,
                caption=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )
        else:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=admin_text,
                parse_mode="HTML",
                reply_markup=get_moderation_keyboard(report_id)
            )

        await bot.send_message(
            chat_id=chat_id,
            text=(
                "Жалоба отправлена на рассмотрение.\n"
                f'Канал с жалобами: <a href="{CHANNEL_LINK}">открыть канал</a>'
            ),
            parse_mode="HTML"
        )
    except Exception as e:
        await bot.send_message(chat_id=chat_id, text=f"Ошибка при отправке жалобы на проверку: {e}")

    await state.clear()
async def flush_media_group(group_key: str, state: FSMContext):
    await asyncio.sleep(0.8)
    items = media_group_buffer.pop(group_key, [])
    media_group_tasks.pop(group_key, None)

    if not items:
        return

    first = items[0]
    photo_ids = [m.photo[-1].file_id for m in items if m.photo]
    captions = [m.caption.strip() for m in items if m.caption and m.caption.strip()]
    joined_text = "\n".join(captions)
    proof_link = extract_link(joined_text)

    await show_draft_preview(
        chat_id=first.chat.id,
        state=state,
        sender=first.from_user,
        first_message_id=first.message_id,
        media_type="photo" if photo_ids else None,
        file_id=photo_ids[0] if photo_ids else None,
        photo_ids=photo_ids,
        raw_text=joined_text,
        proof_link=proof_link,
    )


@dp.message(CommandStart(deep_link=True))
async def cmd_start_deeplink(message: types.Message, state: FSMContext, command: CommandStart):
    await state.clear()
    args = (command.args or "").strip()

    if args.startswith("rep_"):
        raw_query = args[4:].replace("_", " ").strip()
        found_key, found_entry = find_scammer_entry(raw_query)

        if found_key:
            await send_scammer_report_card(message.chat.id, found_key, found_entry)
            return

    await message.answer(
        "Бот проверки пользователей и приёма жалоб.\n"
        "В группах просто отправь @username или ID — я проверю по базе.\n"
        f'Канал с жалобами: <a href="{CHANNEL_LINK}">перейти в канал</a>',
        parse_mode="HTML",
        reply_markup=get_reply_menu() if message.chat.type == "private" else None
    )
    if message.from_user and message.from_user.id == ADMIN_ID:
        await message.answer("Панель администратора:", reply_markup=get_admin_inline_menu())


@dp.message(Command("start", "menu"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    if message.chat.type == "private":
        await message.answer(
            "Бот проверки пользователей и приёма жалоб.\n"
            "В группах просто отправь @username или ID — я проверю по базе.\n"
            f'Канал с жалобами: <a href="{CHANNEL_LINK}">перейти в канал</a>',
            parse_mode="HTML",
            reply_markup=get_reply_menu()
        )
    if message.from_user and message.from_user.id == ADMIN_ID:
        await message.answer("Панель администратора:", reply_markup=get_admin_inline_menu())


@dp.message(F.text == "Что за бот")
async def btn_about(message: types.Message):
    await message.answer(
        "Бот проверяет пользователей и ID по базе жалоб.\n"
        "Чтобы подать жалобу — нажми «Подать жалобу» или напиши /report.\n"
        f'Канал с жалобами: <a href="{CHANNEL_LINK}">перейти в канал</a>',
        parse_mode="HTML",
        reply_markup=get_reply_menu() if message.chat.type == "private" else None
    )


@dp.message(F.text == "Статистика")
async def btn_stats(message: types.Message):
    await message.answer(format_stats_text())


@dp.message(F.text == "Проверить юзер")
async def btn_check_prompt(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отправь @username или ID пользователя для проверки.")


@dp.message(F.text == "Подать жалобу")
@dp.message(Command("report"))
async def start_user_report(message: types.Message, state: FSMContext):
    await state.clear()
    await state.set_state(ReportForm.waiting_target)
    await message.answer("Введите логин (@username) или ID пользователя (можно сразу оба через пробел):")


@dp.message(ReportForm.waiting_target, F.text)
async def process_report_target(message: types.Message, state: FSMContext):
    target = message.text.strip()
    if not target:
        await message.answer("Введите логин или ID пользователя:")
        return
    await state.update_data(report_target=target)
    await state.set_state(ReportForm.waiting_details)
    await message.answer(
        "Опишите ситуацию и отправьте скрины/ссылки одним сообщением:\n\n"
        "❗️ Пожалуйста, убедитесь, что все личные данные зарисованы, прежде чем отправлять. "
        "В противном случае жалоба будет отклонена.\n\n"
        "❗️ Отправьте не более 10 скриншотов одним сообщением."
    )


@dp.message(ReportForm.waiting_details)
async def process_report_details(message: types.Message, state: FSMContext):
    if message.media_group_id:
        group_key = f"{message.chat.id}_{message.media_group_id}"
        media_group_buffer.setdefault(group_key, []).append(message)
        if group_key not in media_group_tasks:
            media_group_tasks[group_key] = asyncio.create_task(flush_media_group(group_key, state))
        return

    media_type = None
    file_id = None
    photo_ids = []

    if message.photo:
        media_type = "photo"
        file_id = message.photo[-1].file_id
        photo_ids = [file_id]
    elif message.video:
        media_type = "video"
        file_id = message.video.file_id
    elif message.voice:
        media_type = "voice"
        file_id = message.voice.file_id
    elif message.video_note:
        media_type = "video_note"
        file_id = message.video_note.file_id
    elif message.document:
        media_type = "document"
        file_id = message.document.file_id

    raw_text = message.caption or message.text or ""
    proof_link = extract_link(raw_text)

    if not media_type and not proof_link:
        await message.answer("Жалобы без пруфов не принимаются")
        return

    await show_draft_preview(
        chat_id=message.chat.id,
        state=state,
        sender=message.from_user,
        first_message_id=message.message_id,
        media_type=media_type,
        file_id=file_id,
        photo_ids=photo_ids,
        raw_text=raw_text,
        proof_link=proof_link,
    )


@dp.callback_query(F.data == "confirm_draft_rep")
async def confirm_draft_report(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    draft = data.get("draft_report")
    if not draft:
        await callback.answer("Черновик жалобы не найден.", show_alert=True)
        return

    await callback.answer("Отправляем на проверку...")
    try:
        if callback.message.caption is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        elif callback.message.text:
            await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await finalize_report_submission(
        chat_id=callback.message.chat.id,
        state=state,
        draft=draft,
    )


@dp.callback_query(F.data == "cancel_draft_rep")
async def cancel_draft_report(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Отменено.")
    try:
        if callback.message.caption is not None:
            await callback.message.edit_caption(caption="❌ Отправка жалобы отменена.", reply_markup=None)
        elif callback.message.text:
            await callback.message.edit_text("❌ Отправка жалобы отменена.", reply_markup=None)
    except Exception:
        await callback.message.answer("❌ Отправка жалобы отменена.")
def build_my_reports_keyboard(user_items: list[dict]):
    builder = InlineKeyboardBuilder()
    for pos, item in enumerate(user_items, start=1):
        comp_id = item["complaint"].get("id", f"idx_{pos - 1}")
        req_id = f"myr_{uuid.uuid4().hex[:8]}"
        action_requests[req_id] = {
            "kind": "view",
            "scammer_key": item["scammer_key"],
            "complaint_id": comp_id,
        }
        short_reason = str(item["complaint"].get("reason", "Без описания")).strip().replace("\n", " ")
        if len(short_reason) > 26:
            short_reason = short_reason[:26] + "…"
        builder.button(
            text=f"#{pos} {item['scammer_key']} — {short_reason}",
            callback_data=f"my_open:{req_id}"
        )
    save_json(ACTION_REQUESTS_FILE, action_requests)
    builder.adjust(1)
    return builder.as_markup()


@dp.message(F.text == "Мои жалобы")
async def btn_my_reports(message: types.Message, state: FSMContext):
    await state.clear()
    if not message.from_user:
        return

    user_items = get_user_own_complaints(message.from_user)
    if not user_items:
        await message.answer("У вас пока нет подтверждённых жалоб в базе.")
        return

    await message.answer(
        f"📂 <b>Ваши жалобы в базе ({len(user_items)}):</b>\nВыберите жалобу, чтобы изменить или удалить:",
        parse_mode="HTML",
        reply_markup=build_my_reports_keyboard(user_items),
    )


@dp.callback_query(F.data.startswith("my_open:"))
async def open_my_report(callback: types.CallbackQuery):
    req_id = callback.data.split(":", 1)[1]
    meta = action_requests.get(req_id)
    if not meta:
        await callback.answer("Кнопка устарела. Откройте «Мои жалобы» заново.", show_alert=True)
        return

    scammer_key = meta["scammer_key"]
    comp_id = meta["complaint_id"]
    found_entry = scammers_db.get(scammer_key)
    if not found_entry:
        await callback.answer("Жалоба уже удалена из базы.", show_alert=True)
        return

    complaints = normalize_entry_complaints(found_entry)
    comp = next((c for c in complaints if c.get("id") == comp_id), None)
    if not comp:
        await callback.answer("Жалоба не найдена.", show_alert=True)
        return

    edit_token = f"act_{uuid.uuid4().hex[:8]}"
    del_token = f"act_{uuid.uuid4().hex[:8]}"
    action_requests[edit_token] = {
        "scammer_key": scammer_key,
        "complaint_id": comp_id,
        "requester_id": callback.from_user.id,
        "requester_info": f"@{callback.from_user.username}" if callback.from_user.username else f"ID {callback.from_user.id}",
    }
    action_requests[del_token] = dict(action_requests[edit_token])
    save_json(ACTION_REQUESTS_FILE, action_requests)

    builder = InlineKeyboardBuilder()
    builder.button(text="✏️ Изменить", callback_data=f"req_edit:{edit_token}")
    builder.button(text="🗑 Удалить", callback_data=f"req_del:{del_token}")
    builder.button(text="⬅️ Назад к списку", callback_data="my_back_list")
    builder.adjust(2, 1)

    await callback.message.edit_text(
        f"📄 <b>Жалоба на {scammer_key}</b>\n\n"
        f"📝 <b>Текст:</b> {comp.get('reason', 'Не указана')}",
        parse_mode="HTML",
        reply_markup=builder.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data == "my_back_list")
async def my_reports_back_list(callback: types.CallbackQuery):
    if not callback.from_user:
        return
    user_items = get_user_own_complaints(callback.from_user)
    if not user_items:
        await callback.message.edit_text("У вас пока нет подтверждённых жалоб в базе.")
        await callback.answer()
        return

    await callback.message.edit_text(
        f"📂 <b>Ваши жалобы в базе ({len(user_items)}):</b>\nВыберите жалобу, чтобы изменить или удалить:",
        parse_mode="HTML",
        reply_markup=build_my_reports_keyboard(user_items),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("req_edit:"))
async def start_request_edit(callback: types.CallbackQuery, state: FSMContext):
    token = callback.data.split(":", 1)[1]
    meta = action_requests.get(token)
    if not meta:
        await callback.answer("Запрос устарел.", show_alert=True)
        return

    await state.set_state(EditMyReportForm.waiting_new_text)
    await state.update_data(edit_token=token)
    await callback.message.edit_text(
        f"✏️ Введите новый текст жалобы на <b>{meta['scammer_key']}</b>:",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(EditMyReportForm.waiting_new_text, F.text)
async def send_edit_request_to_admin(message: types.Message, state: FSMContext):
    new_text = message.text.strip()
    if not new_text:
        await message.answer("Текст не может быть пустым. Введите новый текст жалобы:")
        return

    data = await state.get_data()
    token = data.get("edit_token")
    meta = action_requests.get(token)
    await state.clear()

    if not meta:
        await message.answer("Запрос устарел. Откройте «Мои жалобы» заново.")
        return

    scammer_key = meta["scammer_key"]
    comp_id = meta["complaint_id"]
    entry = scammers_db.get(scammer_key)
    complaints = normalize_entry_complaints(entry) if entry else []
    old_comp = next((c for c in complaints if c.get("id") == comp_id), {})
    old_text = old_comp.get("reason", "Не указана")

    mod_token = f"mod_{uuid.uuid4().hex[:8]}"
    action_requests[mod_token] = {
        "action": "edit",
        "scammer_key": scammer_key,
        "complaint_id": comp_id,
        "new_text": new_text,
        "requester_id": message.from_user.id,
    }
    save_json(ACTION_REQUESTS_FILE, action_requests)

    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Разрешить изменение", callback_data=f"adm_act_ok:{mod_token}")
    builder.button(text="❌ Отклонить", callback_data=f"adm_act_no:{mod_token}")
    builder.adjust(1)

    await bot.send_message(
        chat_id=ADMIN_ID,
        text=(
            "✏️ <b>ЗАПРОС НА ИЗМЕНЕНИЕ ЖАЛОБЫ</b>\n\n"
            f"👤 <b>Пользователь:</b> {meta['requester_info']} (<code>{meta['requester_id']}</code>)\n"
            f"🎯 <b>На кого жалоба:</b> {scammer_key}\n"
            f"📄 <b>Было:</b> {old_text}\n"
            f"🆕 <b>Станет:</b> {new_text}"
        ),
        parse_mode="HTML",
        reply_markup=builder.as_markup(),
    )
    await message.answer("Запрос на изменение отправлен администратору на проверку.")


@dp.callback_query(F.data.startswith("req_del:"))
async def send_delete_request_to_admin(callback: types.CallbackQuery):
    token = callback.data.split(":", 1)[1]
    meta = action_requests.get(token)
    if not meta:
        await callback.answer("Запрос устарел.", show_alert=True)
        return

    scammer_key = meta["scammer_key"]
    comp_id = meta["complaint_id"]
    entry = scammers_db.get(scammer_key)
    complaints = normalize_entry_complaints(entry) if entry else []
    comp = next((c for c in complaints if c.get("id") == comp_id), {})
    reason_text = comp.get("reason", "Не указана")

    mod_token = f"mod_{uuid.uuid4().hex[:8]}"
    action_requests[mod_token] = {
        "action": "delete",
        "scammer_key": scammer_key,
        "complaint_id": comp_id,
        "requester_id": meta["requester_id"],
    }
    save_json(ACTION_REQUESTS_FILE, action_requests)

@dp.callback_query(F.data.startswith("approve_rep:"))
async def approve_report(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет прав.", show_alert=True)
        return

    report_id = callback.data.split(":", 1)[1]
    rep = pending_reports.get(report_id)
    if not rep:
        await callback.answer("Жалоба уже обработана или не найдена.", show_alert=True)
        return

    channel_post = (
        "🚨 <b>ПОДТВЕРЖДЁННАЯ ЖАЛОБА</b>\n\n"
        f"👤 <b>Нарушитель:</b> {rep['target']}\n"
        f"📨 <b>Отправитель:</b> {rep['sender_info']} (<code>{rep['sender_id']}</code>)\n"
        f"📝 <b>Описание:</b> {rep['description']}"
    )

    try:
        media_type = rep.get("media_type")
        file_id = rep.get("file_id")
        photo_ids = rep.get("photo_ids") or []
        sent_msg = None

        if len(photo_ids) > 1:
            album = [InputMediaPhoto(media=pid) for pid in photo_ids[:10]]
            sent_group = await bot.send_media_group(chat_id=REPORTS_CHANNEL_ID, media=album)
            sent_msg = await bot.send_message(
                chat_id=REPORTS_CHANNEL_ID,
                text=channel_post,
                parse_mode="HTML"
            )
            if sent_group:
                sent_msg = sent_group[0]
        elif media_type == "photo" and file_id:
            sent_msg = await bot.send_photo(
                chat_id=REPORTS_CHANNEL_ID,
                photo=file_id,
                caption=channel_post,
                parse_mode="HTML"
            )
        elif media_type == "video" and file_id:
            sent_msg = await bot.send_video(
                chat_id=REPORTS_CHANNEL_ID,
                video=file_id,
                caption=channel_post,
                parse_mode="HTML"
            )
        elif media_type == "voice" and file_id:
            sent_msg = await bot.send_voice(
                chat_id=REPORTS_CHANNEL_ID,
                voice=file_id,
                caption=channel_post,
                parse_mode="HTML"
            )
        elif media_type == "video_note" and file_id:
            await bot.send_video_note(
                chat_id=REPORTS_CHANNEL_ID,
                video_note=file_id
            )
            sent_msg = await bot.send_message(
                chat_id=REPORTS_CHANNEL_ID,
                text=channel_post,
                parse_mode="HTML"
            )
        elif media_type == "document" and file_id:
            sent_msg = await bot.send_document(
                chat_id=REPORTS_CHANNEL_ID,
                document=file_id,
                caption=channel_post,
                parse_mode="HTML"
            )
        else:
            sent_msg = await bot.send_message(
                chat_id=REPORTS_CHANNEL_ID,
                text=channel_post,
                parse_mode="HTML"
            )

        post_link = build_channel_post_link(REPORTS_CHANNEL_ID, sent_msg.message_id) if sent_msg else CHANNEL_LINK

        saved_key, _ = add_scammer_to_db(
            raw_target=rep["target"],
            reason=rep["description"],
            proof=rep.get("proof_link") or f"report:{report_id}",
            post_link=post_link,
            author_id=rep.get("sender_id"),
            author_username=rep.get("sender_username"),
        )

        pending_reports.pop(report_id, None)
        save_json(PENDING_FILE, pending_reports)

        updated_text = (
            (callback.message.caption or callback.message.text or "")
            + f"\n\n✅ <b>Подтверждено, отправлено в канал и добавлено в базу ({saved_key})</b>"
        )
        if callback.message.caption is not None:
            await callback.message.edit_caption(caption=updated_text, parse_mode="HTML", reply_markup=None)
        else:
            await callback.message.edit_text(text=updated_text, parse_mode="HTML", reply_markup=None)

        await send_db_backup_to_admin(
            f"Обновлённая база после добавления {saved_key} (записей: {len(scammers_db)})"
        )

        await callback.answer("Опубликовано, добавлено в базу и файл отправлен!")
    except Exception as e:
        await callback.answer(f"Ошибка публикации: {e}", show_alert=True)


@dp.callback_query(F.data.startswith("reject_rep:"))
async def reject_report(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет прав.", show_alert=True)
        return

    report_id = callback.data.split(":", 1)[1]
    pending_reports.pop(report_id, None)
    save_json(PENDING_FILE, pending_reports)

    updated_text = (callback.message.caption or callback.message.text or "") + "\n\n❌ <b>Жалоба отклонена</b>"
    if callback.message.caption is not None:
        await callback.message.edit_caption(caption=updated_text, parse_mode="HTML", reply_markup=None)
    else:
        await callback.message.edit_text(text=updated_text, parse_mode="HTML", reply_markup=None)
    await callback.answer("Жалоба отклонена.")


def build_user_complaints_view(found_key: str, found_entry):
    complaints = normalize_entry_complaints(found_entry)
    scammer_id = found_entry.get("id") if isinstance(found_entry, dict) else None
    id_note = f" (ID: <code>{scammer_id}</code>)" if scammer_id else ""
    lines = [f"📂 <b>Жалобы на {found_key}</b>{id_note} — всего: {len(complaints)}\n"]
    builder = InlineKeyboardBuilder()

    for idx, comp in enumerate(complaints, start=1):
        reason = comp.get("reason", "Не указана")
        comp_id = comp.get("id", f"idx_{idx - 1}")
        lines.append(f"<b>#{idx}</b> — {reason}")
        builder.button(
            text=f"🗑 Удалить #{idx}",
            callback_data=f"instant_del_rep:{found_key}:{comp_id}"
        )

    if len(complaints) > 1:
        builder.button(
            text="🗑 Удалить все",
            callback_data=f"instant_del_all:{found_key}"
        )

    builder.button(text="Назад в панель", callback_data="back_menu")
    builder.adjust(2)
    return "\n".join(lines), builder.as_markup()


@dp.callback_query(F.data == "manage_reports")
async def start_manage_reports(callback: types.CallbackQuery, state: FSMContext):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer()
        return

    await state.set_state(ManageReportsForm.waiting_target)
    builder = InlineKeyboardBuilder()
    builder.button(text="Назад в панель", callback_data="back_menu")

    await callback.message.edit_text(
        "Введите @username или ID пользователя, жалобы которого нужно посмотреть/удалить:",
        reply_markup=builder.as_markup()
    )
    await callback.answer()


@dp.message(ManageReportsForm.waiting_target, F.text)
async def process_manage_reports_target(message: types.Message, state: FSMContext):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    raw_input = message.text.strip()
    found_key, found_entry = find_scammer_entry(raw_input)

    if not found_key:
        builder = InlineKeyboardBuilder()
        builder.button(text="Назад в панель", callback_data="back_menu")
        await message.answer(
            f"Пользователь «{raw_input}» не найден в базе жалоб.\n"
            "Попробуйте другой @username или ID:",
            reply_markup=builder.as_markup()
        )
        return

    await state.clear()
    text, markup = build_user_complaints_view(found_key, found_entry)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@dp.callback_query(F.data.startswith("instant_del_rep:"))
async def instant_delete_single_complaint(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет прав.", show_alert=True)
        return

    _, target_key, comp_id = callback.data.split(":", 2)
    found_key, _ = find_scammer_entry(target_key)
    if not found_key:
        await callback.answer("Запись уже удалена.", show_alert=True)
        return

    ok, status_msg = delete_complaint_immediately(found_key, comp_id)
    if not ok:
        await callback.answer(status_msg, show_alert=True)
        return

    await send_db_backup_to_admin(
        f"База обновлена после удаления жалобы на {found_key} (записей: {len(scammers_db)})"
    )

    updated_entry = scammers_db.get(found_key)
    if updated_entry:
        text, markup = build_user_complaints_view(found_key, updated_entry)
        await callback.message.edit_text(f"✅ {status_msg}\n\n{text}", parse_mode="HTML", reply_markup=markup)
    else:
        await callback.message.edit_text(f"✅ {status_msg}", parse_mode="HTML", reply_markup=get_admin_inline_menu())
    await callback.answer("Удалено!")


@dp.callback_query(F.data.startswith("instant_del_all:"))
async def instant_delete_all_complaints(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет прав.", show_alert=True)
        return

    _, target_key = callback.data.split(":", 1)
    found_key, _ = find_scammer_entry(target_key)
    if not found_key:
        await callback.answer("Запись уже удалена.", show_alert=True)
        return

    ok, status_msg = delete_complaint_immediately(found_key, None)
    if not ok:
        await callback.answer(status_msg, show_alert=True)
        return

    await send_db_backup_to_admin(
        f"База обновлена после удаления всех жалоб на {found_key} (записей: {len(scammers_db)})"
    )
    await callback.message.edit_text(f"✅ {status_msg}", parse_mode="HTML", reply_markup=get_admin_inline_menu())
    await callback.answer("Все жалобы удалены!")


@dp.message(Command("del"))
@dp.message(F.text & F.text.lower().startswith("удалить"))
async def admin_quick_delete_command(message: types.Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    raw = message.text.strip()
    target = extract_target(raw)
    if not target and message.reply_to_message and message.reply_to_message.from_user:
        rep_u = message.reply_to_message.from_user
        target = f"@{rep_u.username}" if rep_u.username else str(rep_u.id)

    if not target:
        await message.reply("Укажи @username или ID: <code>/del @user</code> или <code>удалить 123456789</code>", parse_mode="HTML")
        return

    found_key, found_entry = find_scammer_entry(target)
    if not found_key:
        await message.reply(f"Запись для «{target}» не найдена в базе.")
        return

    complaints = normalize_entry_complaints(found_entry)
    if len(complaints) == 1:
        _, status_msg = delete_complaint_immediately(found_key, None)
        await send_db_backup_to_admin(
            f"База обновлена после удаления {found_key} (записей: {len(scammers_db)})"
        )
        await message.reply(f"✅ {status_msg}", parse_mode="HTML")
    else:
        text, markup = build_user_complaints_view(found_key, found_entry)
        await message.reply(text, parse_mode="HTML", reply_markup=markup)


@dp.callback_query(F.data == "stats")
async def show_stats(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer()
        return
    await callback.message.edit_text(
        format_stats_text(),
        reply_markup=get_admin_inline_menu()
    )
    await callback.answer()


@dp.callback_query(F.data == "list_scammers")
async def show_list(callback: types.CallbackQuery):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer()
        return

    builder = InlineKeyboardBuilder()
    if not scammers_db:
        text = "База пуста."
    else:
        lines = []
        for target, info in list(scammers_db.items())[:15]:
            complaints = normalize_entry_complaints(info)
            reason = complaints[-1].get("reason", "-")
            suffix = f" ({len(complaints)} жал.)" if len(complaints) > 1 else ""
            lines.append(f"• {target}{suffix} — {reason}")
            builder.button(
                text=f"🗑 {target}",
                callback_data=f"instant_del_all:{target}"
            )
        text = "\n".join(lines)

    builder.button(text="Назад", callback_data="back_menu")
    builder.adjust(2)

    await callback.message.edit_text(text, reply_markup=builder.as_markup())
    await callback.answer()


@dp.callback_query(F.data == "back_menu")
async def back_to_menu(callback: types.CallbackQuery, state: FSMContext):
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text("Панель администратора:", reply_markup=get_admin_inline_menu())
    await callback.answer()


@dp.message(
    F.text
    & (
        F.text.lower().startswith("репорт")
        | F.text.lower().startswith("жалоба")
        | F.text.startswith("/add")
    )
)
async def handle_admin_add(message: types.Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    text = message.text.strip()
    for prefix in ["репорт", "жалоба", "/add"]:
        if text.lower().startswith(prefix):
            text = text[len(prefix):].strip()
            break

    args = text.split("|")
    if len(args) < 2:
        await message.reply("Формат: репорт <@username / id> | <причина> [| пруфы]")
        return

    target = args[0].strip()
    reason = args[1].strip()
    proof = args[2].strip() if len(args) > 2 else "-"

    saved_key, _ = add_scammer_to_db(
        target,
        reason,
        proof,
        post_link=CHANNEL_LINK,
        author_id=message.from_user.id,
        author_username=message.from_user.username,
    )
    await message.reply(f"Добавлено: {saved_key}")


@dp.message(F.document)
async def handle_db_file(message: types.Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    doc = message.document
    if not doc.file_name or not doc.file_name.endswith(".json"):
        await message.reply("Нужен файл .json")
        return

    file_info = await bot.get_file(doc.file_id)
    downloaded = await bot.download_file(file_info.file_path)

    try:
        raw_text = downloaded.read().decode("utf-8")
        new_data = json.loads(raw_text)
        if not isinstance(new_data, dict):
            await message.reply("Неверный формат JSON.")
            return

        global scammers_db
        scammers_db = new_data
        save_json(DATA_FILE, scammers_db)
        await message.reply(f"База загружена. Записей: {len(scammers_db)}")
    except Exception as e:
        await message.reply(f"Ошибка: {e}")


@dp.message(F.text)
async def check_scammer(message: types.Message):
    if not message.text:
        return

    if message.from_user:
        author_id = str(message.from_user.id)
        author_uname = f"@{message.from_user.username}" if message.from_user.username else None
        k_by_id, _ = find_scammer_entry(author_id)
        if k_by_id:
            sync_scammer_identity(k_by_id, numeric_id=author_id, new_username=author_uname)
        elif author_uname:
            k_by_u, _ = find_scammer_entry(author_uname)
            if k_by_u:
                sync_scammer_identity(k_by_u, numeric_id=author_id, new_username=author_uname)

    raw = message.text.strip()
    if raw.startswith("/"):
        return

    if raw.lower().startswith(("репорт", "жалоба")) and "|" in raw:
        return

    target = extract_target(raw)
    if not target:
        return

    if message.chat.type in ("group", "supergroup"):
        record_group_check()

    logger.info(f"Проверка цели '{target}' в чате {message.chat.id} от {message.from_user.id if message.from_user else 0}")

    rep_user = message.reply_to_message.from_user if (message.reply_to_message and message.reply_to_message.from_user) else None
    rep_id_str = str(rep_user.id) if rep_user else None
    rep_uname_str = f"@{rep_user.username}" if (rep_user and rep_user.username) else None

    found_key, found_entry = find_scammer_entry(target)

    if not found_key and rep_id_str:
        matches_reply = (
            target == rep_id_str
            or (rep_uname_str and target.lower() == rep_uname_str.lower())
        )
        if matches_reply:
            found_key, found_entry = find_scammer_entry(rep_id_str)
            if found_key and target.startswith("@"):
                sync_scammer_identity(found_key, numeric_id=rep_id_str, new_username=target)
                found_entry = scammers_db.get(found_key, found_entry)

    if found_key and rep_id_str and rep_uname_str and target.lower() == rep_uname_str.lower():
        if sync_scammer_identity(found_key, numeric_id=rep_id_str, new_username=rep_uname_str):
            found_entry = scammers_db.get(found_key, found_entry)

    if found_key:
        complaints = normalize_entry_complaints(found_entry)
        reason = complaints[-1].get("reason", "Не указана")
        id_line = resolve_display_id(found_key, message, found_entry)
        history_block = format_history_block(found_key, found_entry)

        me = await bot.get_me()
        clean_code = re.sub(r"[^A-Za-z0-9_]", "", found_key.lstrip("@"))
        deep_link = f"https://t.me/{me.username}?start=rep_{clean_code}" if me.username and clean_code else CHANNEL_LINK

        reply_text = (
            f"📋 <b>НАЙДЕНА ЖАЛОБА</b>\n\n"
            f"👤 <b>Пользователь:</b> {found_key}\n"
            f"🆔 {id_line}\n"
            f"📌 <b>Статус:</b> ЕСТЬ ЖАЛОБА В БАЗЕ\n"
            f"📝 <b>Причина:</b> {reason}"
            f"{history_block}\n"
            f'🔗 <a href="{deep_link}">Открыть жалобу в боте</a>'
        )
    else:
        id_line = resolve_display_id(target, message, None)
        reply_text = (
            f"✅ <b>ПРОВЕРКА ПРОЙДЕНА</b>\n\n"
            f"👤 <b>Пользователь:</b> {target}\n"
            f"🆔 {id_line}\n"
            f"ℹ️ <b>Статус:</b> Жалоб в базе нет."
        )

    try:
        await message.reply(reply_text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Ошибка ответа на проверку '{target}': {e}")
        try:
            await message.answer(reply_text, parse_mode="HTML")
        except Exception as e2:
            logger.error(f"Повторная ошибка отправки ответа '{target}': {e2}")


async def handle_ping(request):
    return web.Response(text="Bot is running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await start_web_server()
    logging.info("Бот запущен!")
    await dp.start_polling(bot, skip_updates=False)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        raise
