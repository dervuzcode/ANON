import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import threading
import sqlite3
import time
from datetime import datetime

# ==================== КОНФИГ ====================
BOT_TOKEN = "8683488542:AAFJFiZGl5af_fYuowAnz9Xburd-RGZrI3g"
ADMIN_IDS = [6708567261]  # Вставь свой Telegram ID
DB_PATH = "anonbot.db"
# ================================================

bot = telebot.TeleBot(BOT_TOKEN)

active_chats = {}      # user_id -> partner_id
waiting_queue = []     # очередь поиска
queue_lock = threading.Lock()


# ==================== БАЗА ДАННЫХ ====================

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id     INTEGER PRIMARY KEY,
            username    TEXT,
            name        TEXT,
            gender      TEXT DEFAULT NULL,
            age         INTEGER DEFAULT NULL,
            about       TEXT DEFAULT NULL,
            banned      INTEGER DEFAULT 0,
            ban_reason  TEXT DEFAULT NULL,
            warn_count  INTEGER DEFAULT 0,
            created_at  TEXT DEFAULT (datetime('now')),
            last_seen   TEXT DEFAULT (datetime('now')),
            chat_count  INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS reports (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user    INTEGER,
            on_user      INTEGER,
            reason       TEXT,
            created_at   TEXT DEFAULT (datetime('now')),
            reviewed     INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS bans (
            user_id     INTEGER PRIMARY KEY,
            reason      TEXT,
            banned_by   INTEGER,
            banned_at   TEXT DEFAULT (datetime('now')),
            expires_at  TEXT DEFAULT NULL
        );
    """)
    conn.commit()
    conn.close()

def upsert_user(user):
    conn = get_db()
    conn.execute("""
        INSERT INTO users (user_id, username, name, last_seen)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            name = excluded.name,
            last_seen = datetime('now')
    """, (user.id, user.username or "", user.full_name))
    conn.commit()
    conn.close()

def get_user(user_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return row

def is_banned(user_id):
    conn = get_db()
    row = conn.execute("SELECT banned FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return row and row["banned"] == 1

def ban_user(user_id, reason, admin_id):
    conn = get_db()
    conn.execute("UPDATE users SET banned = 1, ban_reason = ? WHERE user_id = ?", (reason, user_id))
    conn.execute("""
        INSERT OR REPLACE INTO bans (user_id, reason, banned_by)
        VALUES (?, ?, ?)
    """, (user_id, reason, admin_id))
    conn.commit()
    conn.close()

def unban_user(user_id):
    conn = get_db()
    conn.execute("UPDATE users SET banned = 0, ban_reason = NULL WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM bans WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def add_warn(user_id):
    conn = get_db()
    conn.execute("UPDATE users SET warn_count = warn_count + 1 WHERE user_id = ?", (user_id,))
    row = conn.execute("SELECT warn_count FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.commit()
    conn.close()
    return row["warn_count"] if row else 0

def add_report(from_user, on_user, reason):
    conn = get_db()
    conn.execute("""
        INSERT INTO reports (from_user, on_user, reason)
        VALUES (?, ?, ?)
    """, (from_user, on_user, reason))
    conn.commit()
    conn.close()

def get_pending_reports():
    conn = get_db()
    rows = conn.execute("""
        SELECT r.*, u.username, u.name FROM reports r
        LEFT JOIN users u ON r.on_user = u.user_id
        WHERE r.reviewed = 0
        ORDER BY r.created_at DESC LIMIT 20
    """).fetchall()
    conn.close()
    return rows

def mark_report_reviewed(report_id):
    conn = get_db()
    conn.execute("UPDATE reports SET reviewed = 1 WHERE id = ?", (report_id,))
    conn.commit()
    conn.close()

def get_stats():
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"]
    banned = conn.execute("SELECT COUNT(*) as c FROM users WHERE banned = 1").fetchone()["c"]
    reports = conn.execute("SELECT COUNT(*) as c FROM reports WHERE reviewed = 0").fetchone()["c"]
    conn.close()
    return total, banned, reports

def increment_chat_count(user_id):
    conn = get_db()
    conn.execute("UPDATE users SET chat_count = chat_count + 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def update_profile(user_id, field, value):
    allowed = ["gender", "age", "about"]
    if field not in allowed:
        return
    conn = get_db()
    conn.execute(f"UPDATE users SET {field} = ? WHERE user_id = ?", (value, user_id))
    conn.commit()
    conn.close()


# ==================== КЛАВИАТУРЫ ====================

def main_menu():
    m = InlineKeyboardMarkup(row_width=2)
    m.add(
        InlineKeyboardButton("🔍 Найти собеседника", callback_data="find"),
        InlineKeyboardButton("👤 Мой профиль", callback_data="profile"),
    )
    return m

def chat_menu():
    m = InlineKeyboardMarkup(row_width=2)
    m.add(
        InlineKeyboardButton("❌ Завершить", callback_data="stop"),
        InlineKeyboardButton("🚨 Пожаловаться", callback_data="report"),
    )
    return m

def cancel_search_menu():
    m = InlineKeyboardMarkup()
    m.add(InlineKeyboardButton("❌ Отменить поиск", callback_data="cancel_search"))
    return m

def report_reasons_menu():
    m = InlineKeyboardMarkup(row_width=1)
    reasons = ["🔞 Неприемлемый контент", "💬 Спам / реклама", "🤬 Оскорбления", "🤖 Бот / автоответчик", "❌ Отмена"]
    for r in reasons:
        m.add(InlineKeyboardButton(r, callback_data=f"report_reason:{r}"))
    return m

def profile_edit_menu():
    m = InlineKeyboardMarkup(row_width=1)
    m.add(
        InlineKeyboardButton("⚥ Изменить пол", callback_data="edit:gender"),
        InlineKeyboardButton("🎂 Изменить возраст", callback_data="edit:age"),
        InlineKeyboardButton("📝 Изменить описание", callback_data="edit:about"),
        InlineKeyboardButton("◀️ Назад", callback_data="back_main"),
    )
    return m

def gender_menu():
    m = InlineKeyboardMarkup(row_width=2)
    m.add(
        InlineKeyboardButton("👦 Парень", callback_data="set_gender:Парень"),
        InlineKeyboardButton("👧 Девушка", callback_data="set_gender:Девушка"),
        InlineKeyboardButton("🌈 Другое", callback_data="set_gender:Другое"),
    )
    return m

def admin_menu():
    m = InlineKeyboardMarkup(row_width=1)
    m.add(
        InlineKeyboardButton("📊 Статистика", callback_data="admin:stats"),
        InlineKeyboardButton("📋 Жалобы", callback_data="admin:reports"),
        InlineKeyboardButton("🔍 Найти пользователя", callback_data="admin:find_user"),
    )
    return m


# ==================== ХЕЛПЕРЫ ====================

def is_admin(user_id):
    return user_id in ADMIN_IDS

def format_profile(row):
    gender = row["gender"] or "—"
    age = str(row["age"]) if row["age"] else "—"
    about = row["about"] or "—"
    chats = row["chat_count"]
    warns = row["warn_count"]
    return (
        f"👤 *Мой профиль*\n\n"
        f"⚥ Пол: {gender}\n"
        f"🎂 Возраст: {age}\n"
        f"📝 О себе: {about}\n\n"
        f"💬 Диалогов: {chats}\n"
        f"⚠️ Предупреждений: {warns}"
    )

def end_chat(user_id, notify_self=True):
    with queue_lock:
        partner_id = active_chats.pop(user_id, None)
        if partner_id:
            active_chats.pop(partner_id, None)
            try:
                bot.send_message(partner_id, "🔴 Собеседник завершил диалог.", reply_markup=main_menu())
            except:
                pass
    if notify_self:
        try:
            bot.send_message(user_id, "🔴 Диалог завершён.", reply_markup=main_menu())
        except:
            pass


# ==================== СОСТОЯНИЯ ====================

# user_id -> состояние ожидания ввода
user_states = {}


# ==================== ХЭНДЛЕРЫ ====================

@bot.message_handler(commands=["start"])
def start(message):
    user = message.from_user
    upsert_user(user)

    if is_banned(user.id):
        row = get_user(user.id)
        reason = row["ban_reason"] if row else "нарушение правил"
        bot.send_message(user.id, f"🚫 Ты заблокирован.\nПричина: {reason}")
        return

    if user.id in active_chats:
        bot.send_message(user.id, "⚠️ Ты уже в диалоге.", reply_markup=chat_menu())
        return

    bot.send_message(
        user.id,
        "👋 *Добро пожаловать в анонимный чат!*\n\n"
        "Общайся с незнакомцами анонимно — никто не узнает кто ты.\n\n"
        "Нажми кнопку ниже чтобы начать.",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )


@bot.message_handler(commands=["admin"])
def admin_panel(message):
    if not is_admin(message.from_user.id):
        return
    bot.send_message(message.chat.id, "🛡 *Админ панель*", parse_mode="Markdown", reply_markup=admin_menu())


@bot.message_handler(commands=["ban"])
def cmd_ban(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        bot.send_message(message.chat.id, "Использование: /ban <user_id> [причина]")
        return
    try:
        target_id = int(parts[1])
        reason = parts[2] if len(parts) > 2 else "нарушение правил"
        ban_user(target_id, reason, message.from_user.id)
        # Если в чате — выгоняем
        if target_id in active_chats:
            end_chat(target_id)
        bot.send_message(message.chat.id, f"✅ Пользователь {target_id} заблокирован.\nПричина: {reason}")
        try:
            bot.send_message(target_id, f"🚫 Ты заблокирован.\nПричина: {reason}")
        except:
            pass
    except ValueError:
        bot.send_message(message.chat.id, "❌ Неверный user_id")


@bot.message_handler(commands=["unban"])
def cmd_unban(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        bot.send_message(message.chat.id, "Использование: /unban <user_id>")
        return
    try:
        target_id = int(parts[1])
        unban_user(target_id)
        bot.send_message(message.chat.id, f"✅ Пользователь {target_id} разблокирован.")
        try:
            bot.send_message(target_id, "✅ Ты разблокирован! Можешь снова пользоваться ботом.", reply_markup=main_menu())
        except:
            pass
    except ValueError:
        bot.send_message(message.chat.id, "❌ Неверный user_id")


@bot.message_handler(commands=["warn"])
def cmd_warn(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        bot.send_message(message.chat.id, "Использование: /warn <user_id> [причина]")
        return
    try:
        target_id = int(parts[1])
        reason = parts[2] if len(parts) > 2 else "нарушение правил"
        count = add_warn(target_id)
        bot.send_message(message.chat.id, f"⚠️ Пользователь {target_id} получил предупреждение ({count}/3).")
        try:
            bot.send_message(target_id, f"⚠️ Ты получил предупреждение ({count}/3).\nПричина: {reason}")
        except:
            pass
        # Автобан на 3-м варне
        if count >= 3:
            ban_user(target_id, "3 предупреждения", message.from_user.id)
            if target_id in active_chats:
                end_chat(target_id)
            bot.send_message(message.chat.id, f"🚫 Пользователь {target_id} автоматически заблокирован (3 варна).")
            try:
                bot.send_message(target_id, "🚫 Ты заблокирован автоматически за 3 предупреждения.")
            except:
                pass
    except ValueError:
        bot.send_message(message.chat.id, "❌ Неверный user_id")


@bot.message_handler(commands=["user"])
def cmd_user_info(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        bot.send_message(message.chat.id, "Использование: /user <user_id>")
        return
    try:
        target_id = int(parts[1])
        row = get_user(target_id)
        if not row:
            bot.send_message(message.chat.id, "❌ Пользователь не найден.")
            return
        status = "🚫 Заблокирован" if row["banned"] else "✅ Активен"
        text = (
            f"👤 *Пользователь {target_id}*\n\n"
            f"Имя: {row['name']}\n"
            f"Username: @{row['username'] or '—'}\n"
            f"Пол: {row['gender'] or '—'}\n"
            f"Возраст: {row['age'] or '—'}\n"
            f"О себе: {row['about'] or '—'}\n\n"
            f"💬 Диалогов: {row['chat_count']}\n"
            f"⚠️ Варнов: {row['warn_count']}\n"
            f"Статус: {status}\n"
            f"Причина бана: {row['ban_reason'] or '—'}\n"
            f"Регистрация: {row['created_at']}"
        )
        m = InlineKeyboardMarkup(row_width=2)
        if row["banned"]:
            m.add(InlineKeyboardButton("✅ Разбанить", callback_data=f"admin_unban:{target_id}"))
        else:
            m.add(
                InlineKeyboardButton("🚫 Бан", callback_data=f"admin_ban:{target_id}"),
                InlineKeyboardButton("⚠️ Варн", callback_data=f"admin_warn:{target_id}"),
            )
        bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=m)
    except ValueError:
        bot.send_message(message.chat.id, "❌ Неверный user_id")


# ==================== CALLBACK ХЭНДЛЕРЫ ====================

@bot.callback_query_handler(func=lambda c: True)
def handle_callback(call):
    user_id = call.from_user.id
    data = call.data
    bot.answer_callback_query(call.id)

    # --- Поиск ---
    if data == "find":
        if is_banned(user_id):
            bot.send_message(user_id, "🚫 Ты заблокирован и не можешь пользоваться ботом.")
            return
        handle_find(user_id)

    elif data == "cancel_search":
        with queue_lock:
            if user_id in waiting_queue:
                waiting_queue.remove(user_id)
        bot.send_message(user_id, "🚫 Поиск отменён.", reply_markup=main_menu())

    elif data == "stop":
        end_chat(user_id)

    elif data == "back_main":
        bot.send_message(user_id, "Главное меню:", reply_markup=main_menu())

    # --- Профиль ---
    elif data == "profile":
        row = get_user(user_id)
        if not row:
            upsert_user(call.from_user)
            row = get_user(user_id)
        bot.send_message(user_id, format_profile(row), parse_mode="Markdown", reply_markup=profile_edit_menu())

    elif data.startswith("edit:"):
        field = data.split(":")[1]
        if field == "gender":
            bot.send_message(user_id, "⚥ Выбери пол:", reply_markup=gender_menu())
        elif field == "age":
            user_states[user_id] = "awaiting_age"
            bot.send_message(user_id, "🎂 Введи свой возраст (число):")
        elif field == "about":
            user_states[user_id] = "awaiting_about"
            bot.send_message(user_id, "📝 Напиши что-нибудь о себе (до 150 символов):")

    elif data.startswith("set_gender:"):
        gender = data.split(":")[1]
        update_profile(user_id, "gender", gender)
        bot.send_message(user_id, f"✅ Пол сохранён: {gender}", reply_markup=profile_edit_menu())

    # --- Жалобы ---
    elif data == "report":
        partner_id = active_chats.get(user_id)
        if not partner_id:
            bot.send_message(user_id, "⚠️ Ты не в диалоге.")
            return
        bot.send_message(user_id, "🚨 Выбери причину жалобы:", reply_markup=report_reasons_menu())

    elif data.startswith("report_reason:"):
        reason = data.split(":", 1)[1]
        if reason == "❌ Отмена":
            bot.send_message(user_id, "Жалоба отменена.", reply_markup=chat_menu())
            return
        partner_id = active_chats.get(user_id)
        if partner_id:
            add_report(user_id, partner_id, reason)
            bot.send_message(user_id, "✅ Жалоба отправлена. Наши модераторы рассмотрят её.", reply_markup=chat_menu())
            # Уведомить всех админов
            for admin_id in ADMIN_IDS:
                try:
                    bot.send_message(
                        admin_id,
                        f"🚨 *Новая жалоба*\n\n"
                        f"От: {user_id}\n"
                        f"На: {partner_id}\n"
                        f"Причина: {reason}",
                        parse_mode="Markdown",
                        reply_markup=InlineKeyboardMarkup().add(
                            InlineKeyboardButton("🔍 Подробнее", callback_data=f"admin_review:{partner_id}"),
                        )
                    )
                except:
                    pass
        else:
            bot.send_message(user_id, "⚠️ Ты уже не в диалоге.", reply_markup=main_menu())

    # --- Админ панель ---
    elif data == "admin:stats" and is_admin(user_id):
        total, banned, reports = get_stats()
        active = len(active_chats) // 2
        waiting = len(waiting_queue)
        bot.send_message(
            user_id,
            f"📊 *Статистика*\n\n"
            f"👥 Всего пользователей: {total}\n"
            f"🚫 Заблокировано: {banned}\n"
            f"💬 Активных диалогов: {active}\n"
            f"⏳ В очереди: {waiting}\n"
            f"📋 Жалоб на рассмотрении: {reports}",
            parse_mode="Markdown",
            reply_markup=admin_menu()
        )

    elif data == "admin:reports" and is_admin(user_id):
        rows = get_pending_reports()
        if not rows:
            bot.send_message(user_id, "✅ Жалоб нет.", reply_markup=admin_menu())
            return
        for row in rows:
            name = row["name"] or "—"
            uname = f"@{row['username']}" if row["username"] else "—"
            m = InlineKeyboardMarkup(row_width=2)
            m.add(
                InlineKeyboardButton("🚫 Бан", callback_data=f"admin_ban:{row['on_user']}"),
                InlineKeyboardButton("⚠️ Варн", callback_data=f"admin_warn:{row['on_user']}"),
                InlineKeyboardButton("✅ Закрыть", callback_data=f"admin_close_report:{row['id']}"),
            )
            bot.send_message(
                user_id,
                f"📋 *Жалоба #{row['id']}*\n\n"
                f"На: {name} ({uname})\n"
                f"ID: `{row['on_user']}`\n"
                f"Причина: {row['reason']}\n"
                f"Дата: {row['created_at']}",
                parse_mode="Markdown",
                reply_markup=m
            )

    elif data == "admin:find_user" and is_admin(user_id):
        user_states[user_id] = "admin_find_user"
        bot.send_message(user_id, "🔍 Введи user_id пользователя:")

    elif data.startswith("admin_ban:") and is_admin(user_id):
        target_id = int(data.split(":")[1])
        user_states[user_id] = f"awaiting_ban_reason:{target_id}"
        bot.send_message(user_id, f"Введи причину бана для {target_id}:")

    elif data.startswith("admin_unban:") and is_admin(user_id):
        target_id = int(data.split(":")[1])
        unban_user(target_id)
        bot.send_message(user_id, f"✅ Пользователь {target_id} разблокирован.")
        try:
            bot.send_message(target_id, "✅ Ты разблокирован!", reply_markup=main_menu())
        except:
            pass

    elif data.startswith("admin_warn:") and is_admin(user_id):
        target_id = int(data.split(":")[1])
        count = add_warn(target_id)
        bot.send_message(user_id, f"⚠️ Пользователь {target_id} получил варн ({count}/3).")
        try:
            bot.send_message(target_id, f"⚠️ Предупреждение {count}/3 от администрации.")
        except:
            pass
        if count >= 3:
            ban_user(target_id, "3 предупреждения", user_id)
            bot.send_message(user_id, f"🚫 Пользователь {target_id} автоматически заблокирован.")

    elif data.startswith("admin_close_report:") and is_admin(user_id):
        report_id = int(data.split(":")[1])
        mark_report_reviewed(report_id)
        bot.send_message(user_id, f"✅ Жалоба #{report_id} закрыта.")

    elif data.startswith("admin_review:") and is_admin(user_id):
        target_id = int(data.split(":")[1])
        row = get_user(target_id)
        if not row:
            bot.send_message(user_id, "❌ Пользователь не найден.")
            return
        status = "🚫 Заблокирован" if row["banned"] else "✅ Активен"
        m = InlineKeyboardMarkup(row_width=2)
        m.add(
            InlineKeyboardButton("🚫 Бан", callback_data=f"admin_ban:{target_id}"),
            InlineKeyboardButton("⚠️ Варн", callback_data=f"admin_warn:{target_id}"),
        )
        bot.send_message(
            user_id,
            f"👤 *Пользователь {target_id}*\n"
            f"Имя: {row['name']}\nСтатус: {status}\nВарнов: {row['warn_count']}",
            parse_mode="Markdown",
            reply_markup=m
        )


# ==================== ПОИСК ====================

def handle_find(user_id):
    with queue_lock:
        if user_id in active_chats:
            bot.send_message(user_id, "⚠️ Ты уже в диалоге.", reply_markup=chat_menu())
            return
        if user_id in waiting_queue:
            bot.send_message(user_id, "⏳ Ты уже в поиске...")
            return

        if waiting_queue:
            partner_id = waiting_queue.pop(0)
            if partner_id in active_chats:
                waiting_queue.append(user_id)
                bot.send_message(user_id, "⏳ Ищем собеседника...", reply_markup=cancel_search_menu())
                return

            active_chats[user_id] = partner_id
            active_chats[partner_id] = user_id
            increment_chat_count(user_id)
            increment_chat_count(partner_id)

            bot.send_message(partner_id, "✅ *Собеседник найден!* Можешь писать.\n\n_Никто не знает кто ты — оставайся анонимным._", parse_mode="Markdown", reply_markup=chat_menu())
            bot.send_message(user_id, "✅ *Собеседник найден!* Можешь писать.\n\n_Никто не знает кто ты — оставайся анонимным._", parse_mode="Markdown", reply_markup=chat_menu())
        else:
            waiting_queue.append(user_id)
            bot.send_message(user_id, "⏳ Ищем собеседника...", reply_markup=cancel_search_menu())


# ==================== RELAY СООБЩЕНИЙ ====================

@bot.message_handler(content_types=[
    "text", "photo", "video", "audio", "voice",
    "document", "sticker", "animation", "video_note"
])
def relay_message(message):
    user_id = message.from_user.id
    upsert_user(message.from_user)

    if is_banned(user_id):
        bot.send_message(user_id, "🚫 Ты заблокирован.")
        return

    # Обработка состояний ввода
    state = user_states.get(user_id)
    if state and message.content_type == "text":
        text = message.text.strip()

        if state == "awaiting_age":
            if text.isdigit() and 10 <= int(text) <= 100:
                update_profile(user_id, "age", int(text))
                del user_states[user_id]
                bot.send_message(user_id, f"✅ Возраст сохранён: {text}", reply_markup=profile_edit_menu())
            else:
                bot.send_message(user_id, "❌ Введи корректный возраст (10–100).")
            return

        elif state == "awaiting_about":
            if len(text) > 150:
                bot.send_message(user_id, "❌ Слишком длинно, максимум 150 символов.")
            else:
                update_profile(user_id, "about", text)
                del user_states[user_id]
                bot.send_message(user_id, "✅ Описание сохранено!", reply_markup=profile_edit_menu())
            return

        elif state == "admin_find_user" and is_admin(user_id):
            del user_states[user_id]
            if text.isdigit():
                # Эмулируем команду /user
                message.text = f"/user {text}"
                cmd_user_info(message)
            else:
                bot.send_message(user_id, "❌ Введи числовой user_id.")
            return

        elif state and state.startswith("awaiting_ban_reason:") and is_admin(user_id):
            target_id = int(state.split(":")[1])
            del user_states[user_id]
            ban_user(target_id, text, user_id)
            if target_id in active_chats:
                end_chat(target_id)
            bot.send_message(user_id, f"✅ Пользователь {target_id} заблокирован.\nПричина: {text}")
            try:
                bot.send_message(target_id, f"🚫 Ты заблокирован.\nПричина: {text}")
            except:
                pass
            return

    # Пересылка сообщений в чате
    partner_id = active_chats.get(user_id)
    if not partner_id:
        bot.send_message(user_id, "⚠️ Ты не в диалоге.", reply_markup=main_menu())
        return

    try:
        ct = message.content_type
        if ct == "text":
            bot.send_message(partner_id, message.text)
        elif ct == "photo":
            bot.send_photo(partner_id, message.photo[-1].file_id, caption=message.caption)
        elif ct == "video":
            bot.send_video(partner_id, message.video.file_id, caption=message.caption)
        elif ct == "audio":
            bot.send_audio(partner_id, message.audio.file_id, caption=message.caption)
        elif ct == "voice":
            bot.send_voice(partner_id, message.voice.file_id)
        elif ct == "document":
            bot.send_document(partner_id, message.document.file_id, caption=message.caption)
        elif ct == "sticker":
            bot.send_sticker(partner_id, message.sticker.file_id)
        elif ct == "animation":
            bot.send_animation(partner_id, message.animation.file_id, caption=message.caption)
        elif ct == "video_note":
            bot.send_video_note(partner_id, message.video_note.file_id)
    except Exception as e:
        print(f"Relay error: {e}")
        bot.send_message(user_id, "⚠️ Не удалось отправить сообщение.")


# ==================== ЗАПУСК ====================

if __name__ == "__main__":
    init_db()
    print("✅ Бот запущен...")
    bot.infinity_polling()