import logging
from functools import wraps
from html import escape

from aiogram import F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from database import database as db
from states import AnsweringStates, RegistrationStates

logger = logging.getLogger(__name__)
router = Router()

GENDER_MAP = {"male": "Мужской", "female": "Женский"}
LOOKING_FOR_MAP = {"male": "Мужчин", "female": "Женщин", "all": "Всех"}

# ----------------- ADMIN COMMANDS ----------------- #


def ensure_admin(func):
    @wraps(func)
    async def wrapper(message: types.Message, state: FSMContext, **kwargs):
        if not await db.is_admin(message.from_user.id):
            await message.reply("Доступ запрещён. Только для администраторов.")
            return
        return await func(message, state, **kwargs)

    return wrapper


@router.message(Command("update"))
@ensure_admin
async def cmd_update(message: types.Message, state: FSMContext, sync_worker):
    await message.reply("Синхронизация вопросов из Google Sheets...")
    try:
        questions, answers, ids = await sync_worker.import_from_sheets()
    except Exception as error:  # noqa: BLE001 - sanitize all provider errors.
        logger.warning("Spreadsheet import failed (%s)", type(error).__name__)
        questions = 0
    if not questions:
        await message.reply(
            "Не удалось синхронизировать. Проверьте логи или таблица пуста."
        )
        return
    await message.reply(
        f"Успешно синхронизировано {questions} вопросов и {answers} ответов из таблиц."
    )
    status = await sync_worker.wait_for(ids)
    if status != "done":
        await message.reply(sync_status_message(status))


def sync_status_message(status):
    if status == "failed":
        return "Не удалось обновить Google Sheets. Операция сохранена в очереди."
    return "Изменения сохранены. Бот обновит Google Sheets в фоновом режиме."


@router.message(Command("sync"))
@ensure_admin
async def cmd_sync(message: types.Message, state: FSMContext, sync_worker):
    await message.reply("Запуск пересчёта топов в Google Sheets...")
    job_id = await db.force_match_sync()
    status = await sync_worker.wait_for((job_id,))
    await message.reply(
        "✓ Совпадения успешно пересчитаны и обновлены в таблице."
        if status == "done"
        else sync_status_message(status)
    )


@router.message(Command("unlock"))
@ensure_admin
async def cmd_unlock(message: types.Message, state: FSMContext):
    question, index, version, users = await db.unlock_next_question()
    if question is None:
        await message.reply("Нет больше закрытых вопросов.")
        return
    await message.reply(f"Следующий вопрос разблокирован: {question.text}")
    for user_id in users:
        try:
            await send_question(question, index, version, user_id, bot=message.bot)
        except TelegramAPIError as error:
            logger.warning("Question broadcast failed (%s)", type(error).__name__)


@router.message(Command("lock"))
@ensure_admin
async def cmd_lock(message: types.Message, state: FSMContext):
    await db.lock_all_questions()
    await message.reply("Все вопросы заблокированы.")


@router.message(Command("help"))
async def cmd_help(message: types.Message, state: FSMContext):
    is_admin = await db.is_admin(message.from_user.id)

    help_text = "<i>Если у вас есть вопросы, можете задать их ведущему.</i>"

    if is_admin:
        help_text += (
            "\n\n<b>Команды администратора:</b>\n\n"
            "/unlock - Открыть следующий вопрос\n\n"
            "/update - Синхронизировать вопросы из таблицы\n\n"
            "/sync - Принудительно пересчитать совпадения\n\n"
            "/lock - Заблокировать все вопросы\n\n"
            "/delete &lt;id/username&gt; - Полностью удалить пользователя\n\n"
            "/add_admin &lt;id&gt; &lt;username&gt; - Добавить админа\n\n"
            "/list_admins - Список всех администраторов\n\n"
        )

    await message.answer(help_text, parse_mode="HTML")


@router.message(Command("reset_user", "delete"))
@ensure_admin
async def cmd_reset_user(message: types.Message, state: FSMContext, sync_worker):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply(
            "Использование: /reset_user или /delete <@username или user_id>"
        )
        return

    target = args[1].strip()
    username = target.removeprefix("@").casefold()
    target_user = None
    if target and target != "@":
        users = await db.get_all_users()
        target_user = next(
            (user for user in users if str(user["user_id"]) == target), None
        )
        if target_user is None:
            target_user = next(
                (
                    user
                    for user in users
                    if (user["username"] and user["username"].casefold() == username)
                    or (user["name"] and user["name"].casefold() == target.casefold())
                ),
                None,
            )

    if not target_user:
        await message.reply("Пользователь не найден.")
        return

    jobs = await db.delete_user(target_user["user_id"])
    if not jobs:
        await message.reply("Пользователь не найден.")
        return

    await message.reply(
        f"Пользователь {target_user['name']} удалён из базы. Очистка Google Sheets..."
    )
    status = await sync_worker.wait_for(jobs)
    if status == "done":
        await message.reply(
            f"Готово! Пользователь {target_user['name']} полностью удалён из базы и таблиц. Топ мэтчей обновлён."
        )
    else:
        await message.reply(sync_status_message(status))


@router.message(Command("add_admin"))
@ensure_admin
async def cmd_add_admin(message: types.Message, state: FSMContext):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("Использование: /add_admin <user_id> <username>")
        return
    parts = args[1].split()
    if len(parts) < 2:
        await message.reply("Использование: /add_admin <user_id> <username>")
        return
    try:
        user_id = int(parts[0])
        username = parts[1].replace("@", "")
        await db.add_admin(user_id, username)
        await message.reply(f"Администратор добавлен: ID {user_id} (@{username})")
    except ValueError:
        await message.reply("Неверный формат user ID.")


@router.message(Command("list_admins"))
@ensure_admin
async def cmd_list_admins(message: types.Message, state: FSMContext):
    admins = await db.get_all_admins()
    msg = "Администраторы:\n" + "\n".join(
        [f"- {a['user_id']} (@{a['username']})" for a in admins]
    )
    await message.reply(msg)


# ----------------- USER FLOW ----------------- #


@router.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    user = await db.get_user(message.from_user.id)
    if user:
        if user["status"] == "complete":
            await message.reply(
                "Вы уже завершили анкету. Дальнейших действий не требуется."
            )
            return

        if user.get("name") == "Pending" or not user.get("name"):
            await message.reply(
                "С возвращением! Пожалуйста, введите ваше настоящее имя:"
            )
            await state.set_state(RegistrationStates.waiting_for_name)
            return
        elif not user.get("gender"):
            builder = InlineKeyboardBuilder()
            builder.add(
                types.InlineKeyboardButton(text="Мужской", callback_data="gender_male")
            )
            builder.add(
                types.InlineKeyboardButton(
                    text="Женский", callback_data="gender_female"
                )
            )
            await message.reply("Ваш пол?", reply_markup=builder.as_markup())
            await state.set_state(RegistrationStates.waiting_for_gender)
            return
        elif not user.get("looking_for"):
            builder = InlineKeyboardBuilder()
            builder.add(
                types.InlineKeyboardButton(text="Мужчин", callback_data="looking_male")
            )
            builder.add(
                types.InlineKeyboardButton(
                    text="Женщин", callback_data="looking_female"
                )
            )
            builder.add(
                types.InlineKeyboardButton(text="Всех", callback_data="looking_all")
            )
            builder.adjust(2, 1)
            await message.reply("Кого вы ищете?", reply_markup=builder.as_markup())
            await state.set_state(RegistrationStates.waiting_for_looking_for)
            return
        else:
            await serve_next_question(message, state, message.from_user.id, user=user)
            return

    await db.register_user(message.from_user.id, message.from_user.username)

    await message.reply(
        "Добро пожаловать в Мэтчмейкинг! Пожалуйста, введите ваше настоящее имя:"
    )
    await state.set_state(RegistrationStates.waiting_for_name)


@router.message(RegistrationStates.waiting_for_name)
async def process_name(message: types.Message, state: FSMContext):
    new_name = (message.text or "").strip()
    if not new_name or new_name == "Pending":
        await message.reply("Пожалуйста, введите ваше настоящее имя:")
        return
    if not await db.set_name(
        message.from_user.id, new_name, message.from_user.username
    ):
        await message.reply(
            "Такое имя уже есть, напишите как-нибудь по-другому или добавьте цифру"
        )
        return

    builder = InlineKeyboardBuilder()
    builder.add(types.InlineKeyboardButton(text="Мужской", callback_data="gender_male"))
    builder.add(
        types.InlineKeyboardButton(text="Женский", callback_data="gender_female")
    )

    await message.reply("Ваш пол?", reply_markup=builder.as_markup())
    await state.set_state(RegistrationStates.waiting_for_gender)


@router.callback_query(
    RegistrationStates.waiting_for_gender, F.data.startswith("gender_")
)
async def process_gender(callback: types.CallbackQuery, state: FSMContext):
    gender = callback.data.removeprefix("gender_")
    if gender not in GENDER_MAP or not await db.set_gender(
        callback.from_user.id, gender
    ):
        await callback.answer("Эта кнопка больше не активна.", show_alert=False)
        return
    await callback.answer()

    builder = InlineKeyboardBuilder()
    builder.add(types.InlineKeyboardButton(text="Мужчин", callback_data="looking_male"))
    builder.add(
        types.InlineKeyboardButton(text="Женщин", callback_data="looking_female")
    )
    builder.add(types.InlineKeyboardButton(text="Всех", callback_data="looking_all"))
    builder.adjust(2, 1)

    gender_ru = GENDER_MAP.get(gender, gender.capitalize())
    await callback.message.edit_text(
        f"Пол выбран: {gender_ru}\nКого вы ищете?",
        reply_markup=builder.as_markup(),
    )
    await state.set_state(RegistrationStates.waiting_for_looking_for)


@router.callback_query(
    RegistrationStates.waiting_for_looking_for, F.data.startswith("looking_")
)
async def process_looking_for(callback: types.CallbackQuery, state: FSMContext):
    looking_for = callback.data.removeprefix("looking_")
    if looking_for not in LOOKING_FOR_MAP or not await db.set_looking_for(
        callback.from_user.id, looking_for
    ):
        await callback.answer("Эта кнопка больше не активна.", show_alert=False)
        return
    await callback.answer()

    looking_for_ru = LOOKING_FOR_MAP.get(looking_for, looking_for.capitalize())
    await callback.message.edit_text(
        f"Ищу: {looking_for_ru}\nОтлично. Начинаем вопросы."
    )
    await serve_next_question(callback.message, state, callback.from_user.id)


def _profile_ready(user):
    return (
        user
        and user.get("name") not in (None, "", "Pending")
        and user.get("gender")
        and user.get("looking_for")
    )


def _question_text(question, *, html=False):
    encode = escape if html else str
    question_text = encode(question.text)
    if html:
        question_text = f"<b>{question_text}</b>"
    option_text = "\n".join(
        f"{i}. {encode(option)}" for i, option in enumerate(question.options, 1)
    )
    return f"{question_text}\n\n{option_text}"


async def send_question(question, index, version, user_id, *, message=None, bot=None):
    builder = InlineKeyboardBuilder()
    for option in range(len(question.options)):
        builder.add(
            types.InlineKeyboardButton(
                text=str(option + 1), callback_data=f"ans_{index}_{option}_{version}"
            )
        )
    text = _question_text(question, html=True)
    kwargs = {"reply_markup": builder.as_markup(), "parse_mode": "HTML"}
    if message:
        await message.answer(text, **kwargs)
    else:
        await bot.send_message(user_id, text, **kwargs)


async def serve_next_question(
    message: types.Message, state: FSMContext, user_id: int, *, user=None
):
    if user is None:
        user = await db.get_user(user_id)
    if not _profile_ready(user):
        await message.answer(
            "Пожалуйста, сначала заполните профиль! Используйте /start для регистрации."
        )
        return

    catalog = await db.question_catalog()
    if not catalog.all:
        await message.answer("Вопросы ещё не настроены.")
        return
    answers = await db.get_user_answers(user_id)
    question = next((q for q in catalog.unlocked if q.text not in answers), None)
    if question is not None:
        await send_question(
            question,
            catalog.indices[question.text],
            catalog.version,
            user_id,
            message=message,
        )
        await state.set_state(AnsweringStates.answering_questions)
    elif catalog.has_locked:
        await message.answer("Следующий вопрос на подходе! Ожидайте.")
    elif user["status"] == "complete" or await db.complete_if_ready(
        user_id, catalog.version
    ):
        await message.answer("Поздравляем! Вы ответили на все вопросы.")
        await state.clear()


# Accept existing answer buttons after a restart, when their question still matches.
@router.callback_query(F.data.startswith("ans_"))
async def process_answer(callback: types.CallbackQuery, state: FSMContext):
    parts = callback.data.split("_")[1:]
    if len(parts) not in (2, 3) or not all(
        part.isascii() and part.isdecimal() for part in parts
    ):
        await callback.answer("Ошибка при получении вопроса.")
        return
    question_index, option_index, *version = map(int, parts)
    catalog = await db.question_catalog()
    if question_index >= len(catalog.all) or (
        version and version[0] != catalog.version
    ):
        await callback.answer("Ошибка при получении вопроса.")
        return
    question = catalog.all[question_index]
    if option_index >= len(question.options) or not question.is_unlocked:
        await callback.answer("Ошибка при получении вопроса.")
        return
    if (
        not version
        and catalog.version
        and getattr(callback.message, "text", None) != _question_text(question)
    ):
        await callback.answer("Эта кнопка больше не активна.", show_alert=False)
        return
    if not isinstance(callback.message, types.Message):
        await callback.answer("Эта кнопка больше не активна.", show_alert=False)
        return

    user_id = callback.from_user.id
    answer_text = question.options[option_index]
    if not await db.save_answer_and_enqueue_sync(
        user_id, question.text, answer_text, catalog_version=catalog.version
    ):
        await callback.answer()
        user = await db.get_user(user_id)
        if not _profile_ready(user):
            await callback.message.answer(
                "Пожалуйста, сначала заполните профиль! Используйте /start для регистрации."
            )
        return

    await callback.answer()
    await callback.message.edit_text(
        f"<i>Ответ на вопрос '{escape(question.text[:15])}...': {escape(answer_text)}</i>",
        parse_mode="HTML",
    )
    await serve_next_question(callback.message, state, user_id)


@router.message(lambda message: True)
async def catch_all(message: types.Message, state: FSMContext):
    user = await db.get_user(message.from_user.id)
    if user and user["status"] == "complete":
        # Ignore
        pass
    elif user and user["status"] == "answering":
        answers = await db.get_user_answers(message.from_user.id)
        catalog = await db.question_catalog()
        answered_unlocked = all(q.text in answers for q in catalog.unlocked)

        if answered_unlocked and catalog.has_locked:
            await message.reply("Следующий вопрос на подходе! Ожидайте.")
            return

    await message.reply(
        "Пожалуйста, используйте кнопки или введите /start для регистрации."
    )


# Fallback: silently answer any stale / unrecognised callback queries so
# Telegram doesn't show a "loading" spinner forever on old inline buttons.
@router.callback_query()
async def catch_all_callbacks(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer("Эта кнопка больше не активна.", show_alert=False)


@router.error()
async def handle_error(event: types.ErrorEvent):
    logger.error("Telegram update failed (%s)", type(event.exception).__name__)
    return True
