"""Telegram poetry collection bot. Python 3.11+, aiogram 3.x."""
import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.enums import ChatType

TOKEN = os.getenv('BOT_TOKEN') or os.getenv('TELEGRAM_BOT_TOKEN') or os.getenv('API_TOKEN')
PASSWORD = os.getenv('ADMIN_PASSWORD')
DATABASE_PATH = Path(os.getenv('DATABASE_PATH', '/app/data/bot.db' if Path('/app/data').exists() else 'data/bot.db'))
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('poetry-bot')
router = Router()
# Screen message IDs persist in SQLite, so menus can be cleaned after a restart.
# All UI interactions take place in private chats.


def connect():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def initialize():
    with connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS poems (
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
          text TEXT NOT NULL, image_file_id TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS authorized_users (
          telegram_id INTEGER PRIMARY KEY, authorized_at TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS ui_messages (
          chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
          PRIMARY KEY (chat_id, user_id, message_id))''')


def authorized(uid: int) -> bool:
    with connect() as db:
        return db.execute('SELECT 1 FROM authorized_users WHERE telegram_id=?', (uid,)).fetchone() is not None


def grant(uid: int):
    with connect() as db:
        db.execute('INSERT OR IGNORE INTO authorized_users VALUES (?,?)', (uid, datetime.now(timezone.utc).isoformat()))


def rows():
    with connect() as db:
        return db.execute('SELECT * FROM poems ORDER BY id DESC').fetchall()


def poem(pid: int):
    with connect() as db:
        return db.execute('SELECT * FROM poems WHERE id=?', (pid,)).fetchone()


def save(data: dict, pid: int | None = None):
    stamp = datetime.now(timezone.utc).isoformat()
    with connect() as db:
        if pid is None:
            db.execute('INSERT INTO poems(title,text,image_file_id,created_at,updated_at) VALUES (?,?,?,?,?)',
                       (data['title'], data['text'], data.get('image'), stamp, stamp))
        else:
            db.execute('UPDATE poems SET title=?,text=?,image_file_id=?,updated_at=? WHERE id=?',
                       (data['title'], data['text'], data.get('image'), stamp, pid))


def remove(pid: int):
    with connect() as db:
        db.execute('DELETE FROM poems WHERE id=?', (pid,))


def kb(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=action)] for label, action in buttons
    ])


def short(s: str):
    return (s[:48] + '…') if len(s) > 48 else s


def tracked_ids(chat: int, uid: int) -> list[int]:
    with connect() as db:
        return [r['message_id'] for r in db.execute(
            'SELECT message_id FROM ui_messages WHERE chat_id=? AND user_id=? ORDER BY message_id',
            (chat, uid))]


def track_screen(chat: int, uid: int, ids: list[int]):
    with connect() as db:
        db.executemany('INSERT OR IGNORE INTO ui_messages(chat_id,user_id,message_id) VALUES (?,?,?)',
                       [(chat, uid, mid) for mid in ids])


async def clear_screen(bot: Bot, chat: int, uid: int, extra_ids=()):
    ids = set(tracked_ids(chat, uid)) | set(extra_ids)
    for mid in ids:
        try:
            await bot.delete_message(chat_id=chat, message_id=mid)
        except (TelegramBadRequest, TelegramForbiddenError):
            log.info('Cannot delete prior menu %s in chat %s', mid, chat)
    with connect() as db:
        db.execute('DELETE FROM ui_messages WHERE chat_id=? AND user_id=?', (chat, uid))


async def show(bot: Bot, chat: int, uid: int, text: str, markup=None, image=None):
    """Replace ALL prior screen messages, including ones from before a bot restart.

    Capture sent message IDs immediately so an exception cannot lose references.
    Some poetry views require multiple messages due to Telegram size limits.
    """
    await clear_screen(bot, chat, uid)
    if image:
        try:
            photo = await bot.send_photo(chat, image)
            track_screen(chat, uid, [photo.message_id])
        except (TelegramBadRequest, TelegramForbiddenError):
            log.warning('Could not send preview image', exc_info=True)
    if len(text) > 3900:
        plain = html.unescape(text.replace('<b>', '').replace('</b>', ''))
        parts = [plain[i:i+3900] for i in range(0, len(plain), 3900)]
        for index, chunk in enumerate(parts):
            msg = await bot.send_message(chat, chunk,
                reply_markup=markup if index == len(parts)-1 else None)
            track_screen(chat, uid, [msg.message_id])
    else:
        msg = await bot.send_message(chat, text, parse_mode='HTML', reply_markup=markup)
        track_screen(chat, uid, [msg.message_id])


async def main_menu(bot, chat, uid):
    await show(bot, chat, uid, '📖 <b>Сборник стихотворений</b>\n\nВыберите действие:',
               kb(('📖 Список стихотворений', 'catalog:0'), ('⚙️ Редактирование', 'manage')))


async def catalog(bot, chat, uid, page=0, prefix='view'):
    all_poems = rows()
    pages = max(1, (len(all_poems)+7)//8)
    page = max(0, min(page, pages-1))
    buttons = [(f'📜 {short(p["title"])}', f'{prefix}:{p["id"]}:{page}') for p in all_poems[page*8:(page+1)*8]]
    if page > 0:
        buttons.append(('⬅️ Предыдущая страница', f'list:{prefix}:{page-1}'))
    if page+1 < pages:
        buttons.append(('Следующая страница ➡️', f'list:{prefix}:{page+1}'))
    buttons.append(('⬅️ Назад', 'home' if prefix == 'view' else 'manage'))
    label = {'view':'📖 Выберите стихотворение:', 'edit':'✏️ Выберите стих для изменения:', 'delete':'🗑 Выберите стих для удаления:'}[prefix]
    if not all_poems:
        label += '\n\n📭 Стихотворений пока нет.'
    await show(bot, chat, uid, f'{label}\n\nСтраница {page+1}/{pages}', kb(*buttons))


async def manage(bot, chat, uid):
    if not authorized(uid):
        await show(bot, chat, uid, '🔐 Для редактирования нужен пароль.', kb(('✅ ОК', 'auth:prompt'), ('⬅️ Назад', 'home')))
        return
    await show(bot, chat, uid, '⚙️ <b>Редактирование стихотворений</b>\n\nВыберите действие:',
               kb(('➕ Добавить стих', 'add'), ('✏️ Изменить существующий', 'list:edit:0'),
                  ('🗑 Удалить стих', 'list:delete:0'), ('⬅️ Назад', 'home')))


class Flow(StatesGroup):
    password = State()
    auth_result = State()
    title = State()
    text = State()
    image = State()
    preview = State()


async def preview(bot, chat, uid, state: FSMContext):
    data = await state.get_data()
    title = html.escape(data.get('title', ''))
    text = html.escape(data.get('text', ''))
    image = data.get('image')
    adding = data.get('pid') is None
    await state.set_state(Flow.preview)
    await show(bot, chat, uid, f'📜 <b>{title}</b>\n\n{text}',
               kb(('📝 Изменить название', 'field:title'), ('✏️ Изменить текст', 'field:text'),
                  ('🖼 Изменить изображение' if image else '🖼 Добавить изображение', 'field:image'),
                  ('✅ Сохранить' if adding else '✅ Сохранить изменения', 'commit'),
                  ('❌ Отмена', 'manage')), image)


async def prompt(bot, chat, uid, state, field):
    await state.update_data(field=field)
    await state.set_state({'title': Flow.title, 'text': Flow.text, 'image': Flow.image}[field])
    label = {'title':'📝 Отправьте название стихотворения:',
             'text':'✏️ Отправьте полный текст стихотворения:',
             'image':'🖼 Отправьте одно изображение (фотографию) в чат:'}[field]
    buttons = [('⬅️ Назад / Отмена', 'back:preview')]
    data = await state.get_data()
    if field == 'image' and data.get('image'):
        buttons.insert(0, ('🗑 Удалить изображение', 'image:remove'))
    await show(bot, chat, uid, label, kb(*buttons))


async def delete_user_message(message: Message):
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        log.info('Cannot delete user message %s', message.message_id)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await delete_user_message(message)
    if message.chat.type != ChatType.PRIVATE:
        return
    await main_menu(bot, message.chat.id, message.from_user.id)


@router.callback_query()
async def callbacks(call: CallbackQuery, state: FSMContext, bot: Bot):
    await call.answer()
    if not call.message or not hasattr(call.message, 'chat'):
        return
    uid, chat = call.from_user.id, call.message.chat.id
    if call.message.chat.type != ChatType.PRIVATE:
        return
    # Ignore obsolete buttons. They must never change the current FSM state or screen.
    # A previous bot release may have left untracked menus behind; remove those too.
    active = tracked_ids(chat, uid)
    if call.message.message_id not in active:
        try:
            await bot.delete_message(chat, call.message.message_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        if active:
            return
        # If tracking was lost, allow only a safe return to the main menu.
        await state.clear()
        await main_menu(bot, chat, uid)
        return
    action = call.data or ''
    # When entering a text/photo input state, only explicit navigation actions
    # are valid; arbitrary callbacks from old screens must not modify drafts.
    if action in ('home', 'manage'):
        pending = (await state.get_data()).get('attempts', [])
        for mid in pending:
            try:
                await bot.delete_message(chat_id=chat, message_id=mid)
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
    # All edit operations need access, even if an old keyboard was retained.
    guarded = (action in {'add','commit'} or action.startswith(('field:', 'image:', 'list:edit:', 'list:delete:', 'edit:', 'delete:', 'confirm:')))
    if guarded and not authorized(uid):
        await state.clear()
        await manage(bot, chat, uid)
        return
    if action == 'home':
        await state.clear()
        await main_menu(bot, chat, uid)
    elif action == 'manage':
        await state.clear()
        await manage(bot, chat, uid)
    elif action == 'auth:prompt':
        await state.clear()
        await state.set_state(Flow.password)
        await state.update_data(attempts=[])
        await show(bot, chat, uid, '🔑 Введите пароль сообщением:', kb(('⬅️ Назад', 'home')))
    elif action == 'auth:retry':
        await state.set_state(Flow.password)
        await show(bot, chat, uid, '🔑 Попробуйте ещё раз. Отправьте пароль:', kb(('⬅️ Назад', 'home')))
    elif action == 'auth:ok':
        data = await state.get_data()
        for mid in data.get('attempts', []):
            try:
                await bot.delete_message(chat, mid)
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
        success = data.get('success', False)
        await state.clear()
        if success:
            await manage(bot, chat, uid)
        else:
            await state.set_state(Flow.password)
            await state.update_data(attempts=[])
            await show(bot, chat, uid, '🔑 Введите пароль ещё раз:', kb(('⬅️ Назад', 'home')))
    elif action == 'catalog:0':
        await state.clear()
        await catalog(bot, chat, uid)
    elif action.startswith('list:'):
        _, prefix, number = action.split(':')
        await state.clear()
        await catalog(bot, chat, uid, int(number), prefix)
    elif action.startswith('view:'):
        _, pid, page = action.split(':')
        p = poem(int(pid))
        if not p:
            await catalog(bot, chat, uid, int(page))
        else:
            await show(bot, chat, uid, f'📜 <b>{html.escape(p["title"])}</b>\n\n{html.escape(p["text"])}',
                       kb(('⬅️ Назад к списку', f'list:view:{page}')), p['image_file_id'])
    elif action == 'add':
        await state.clear()
        await state.update_data(pid=None, image=None)
        await prompt(bot, chat, uid, state, 'title')
    elif action.startswith('edit:'):
        pid = int(action.split(':')[1])
        p = poem(pid)
        if p:
            await state.clear()
            await state.update_data(pid=pid, title=p['title'], text=p['text'], image=p['image_file_id'])
            await preview(bot, chat, uid, state)
        else:
            await catalog(bot, chat, uid, prefix='edit')
    elif action.startswith('field:'):
        if await state.get_data() and (await state.get_data()).get('title') is not None:
            await prompt(bot, chat, uid, state, action.split(':')[1])
        else:
            await manage(bot, chat, uid)
    elif action == 'back:preview':
        data = await state.get_data()
        if data.get('title') and data.get('text'):
            await preview(bot, chat, uid, state)
        elif data.get('title'):
            await prompt(bot, chat, uid, state, 'text')
        else:
            await state.clear()
            await manage(bot, chat, uid)
    elif action == 'image:remove':
        await state.update_data(image=None)
        await preview(bot, chat, uid, state)
    elif action == 'commit':
        data = await state.get_data()
        if not str(data.get('title','')).strip() or not str(data.get('text','')).strip():
            await show(bot, chat, uid, '❌ Название и текст обязательны.', kb(('⬅️ Назад', 'back:preview')))
            return
        pid = data.get('pid')
        if pid is not None and not poem(pid):
            await state.clear()
            await show(bot, chat, uid, '❌ Стих уже удалён.', kb(('⬅️ Назад', 'manage')))
            return
        save(data, pid)
        await state.clear()
        await show(bot, chat, uid, '✅ Стихотворение сохранено!', kb(('📖 Список стихотворений', 'catalog:0'), ('⬅️ Редактирование', 'manage')))
    elif action.startswith('delete:'):
        pid = int(action.split(':')[1])
        p = poem(pid)
        if p:
            await show(bot, chat, uid,
                       f'⚠️ <b>Удалить «{html.escape(p["title"])}»?</b>\n\nДействие необратимо.',
                       kb(('🗑 Да, удалить', f'confirm:{pid}'), ('❌ Нет, отмена', 'list:delete:0')))
        else:
            await catalog(bot, chat, uid, prefix='delete')
    elif action.startswith('confirm:'):
        pid = int(action.split(':')[1])
        if poem(pid):
            remove(pid)
        await show(bot, chat, uid, '✅ Стихотворение удалено.', kb(('⬅️ К списку', 'list:delete:0')))
    else:
        await main_menu(bot, chat, uid)


@router.message(Flow.password)
async def password_input(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    attempts = data.get('attempts', []) + [message.message_id]
    # Only ordinary text is a password. Other message types are discarded.
    success = bool(message.text and message.text == PASSWORD)
    if success:
        grant(message.from_user.id)
    await state.update_data(attempts=attempts, success=success)
    # Delete the submitted password immediately, not only after OK.
    await delete_user_message(message)
    await state.set_state(Flow.auth_result)
    txt = '✅ Пароль верный! Нажмите ОК.' if success else '❌ Неверный пароль. Нажмите ОК для новой попытки.'
    await show(bot, message.chat.id, message.from_user.id, txt,
               kb(('✅ ОК', 'auth:ok'), ('⬅️ Назад', 'home')))


@router.message(Flow.auth_result)
async def auth_extra(message: Message, state: FSMContext, bot: Bot):
    # If user sends more secrets before clicking OK, remember and remove them as well.
    data = await state.get_data()
    await state.update_data(attempts=data.get('attempts', [])+[message.message_id])
    await delete_user_message(message)


@router.message(Flow.title)
@router.message(Flow.text)
@router.message(Flow.image)
async def input_field(message: Message, state: FSMContext, bot: Bot):
    current = await state.get_state()
    field = 'title' if current == Flow.title.state else 'text' if current == Flow.text.state else 'image'
    data = await state.get_data()
    valid = (bool(message.text and message.text.strip()) if field != 'image' else bool(message.photo))
    if valid:
        if field == 'image':
            await state.update_data(image=message.photo[-1].file_id)
        else:
            if len(message.text.strip()) > (150 if field == 'title' else 50000):
                valid = False
            else:
                await state.update_data(**{field: message.text.strip()})
    await delete_user_message(message)
    if not valid:
        await show(bot, message.chat.id, message.from_user.id,
                   '❌ Неверный формат или слишком длинный текст. Отправьте ' +
                   ('фотографию.' if field == 'image' else 'текст.'),
                   kb(('⬅️ Назад / Отмена', 'back:preview')))
        return
    if field == 'title' and not data.get('text'):
        await prompt(bot, message.chat.id, message.from_user.id, state, 'text')
    else:
        await preview(bot, message.chat.id, message.from_user.id, state)


@router.message(Flow.preview)
async def preview_input_blocked(message: Message):
    """Preview and menus are button-only: ignore and erase ALL user messages."""
    await delete_user_message(message)


@router.message()
async def unexpected(message: Message):
    """Outside the four requested input stages, the chat is read-only.

    Telegram does not let a bot disable the text composer in a private chat,
    so erase unsolicited text, pictures, stickers, media and commands instead.
    """
    await delete_user_message(message)


async def main():
    if not TOKEN:
        raise RuntimeError('BOT_TOKEN is missing. Set it in Bothost configuration.')
    if not PASSWORD:
        raise RuntimeError('ADMIN_PASSWORD is missing. Set it in Bothost environment variables.')
    initialize()
    bot = Bot(TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
