import os
import json
import re
import time
import calendar
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request

app = Flask(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
BARBER_ID = int(os.environ.get("BARBER_ID", "0") or "0")
DEVELOPER_ID = int(os.environ.get("DEVELOPER_ID", "0") or "0")
UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
CRON_SECRET = os.environ.get("CRON_SECRET", "")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
LOCAL_TZ = ZoneInfo("Asia/Dushanbe")

DEFAULT_START_HOUR = 10
DEFAULT_END_HOUR = 20
# График хранится по датам в Redis. По умолчанию: 10:00–20:00.
# Важно: end — это время окончания рабочего дня, поэтому при end=20:00 последний слот будет 19:00.
BOOKING_DAYS_AHEAD = 45
ADDRESSES = [
    "📍 ул. Мирзо Турсунзода 24 (UFC MEROS)",
    "📍 ул. Фазлиддина Мухаммаднева 11/7",
]
CONTACT_PHONE = "+992 XX XXX XX XX"

DEFAULT_SERVICES = {
    "1": {"name": "Мужская стрижка", "price": 100, "duration": 60, "photo": ""},
    "2": {"name": "Оформление бороды", "price": 50, "duration": 30, "photo": ""},
    "3": {"name": "Стрижка + борода", "price": 130, "duration": 90, "photo": ""},
    "4": {"name": "Детская стрижка", "price": 70, "duration": 45, "photo": ""},
    "5": {"name": "Окантовка", "price": 20, "duration": 20, "photo": ""},
    "6": {"name": "Стрижка под насадку", "price": 40, "duration": 30, "photo": ""},
}


def now_local():
    return datetime.now(LOCAL_TZ)


def is_admin(user_id):
    return user_id in {BARBER_ID, DEVELOPER_ID}


def redis_cmd(*cmd):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        raise RuntimeError("Upstash env variables are missing")
    r = requests.post(
        UPSTASH_URL,
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}", "Content-Type": "application/json"},
        data=json.dumps(list(cmd)),
        timeout=10,
    )
    r.raise_for_status()
    return r.json().get("result")


def get_json(key, default):
    value = redis_cmd("GET", key)
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


def set_json(key, value, ex=None):
    payload = json.dumps(value, ensure_ascii=False)
    if ex:
        return redis_cmd("SET", key, payload, "EX", str(ex))
    return redis_cmd("SET", key, payload)


def del_key(key):
    try:
        redis_cmd("DEL", key)
    except Exception:
        pass


def state_key(user_id):
    return f"state:{user_id}"


def day_key(date):
    return f"bookings:{date}"


def schedule_key(date):
    return f"schedule:{date}"


def get_services():
    services = get_json("services", None)
    if not services:
        services = DEFAULT_SERVICES
        set_json("services", services)
    changed = False
    for sid, service in list(services.items()):
        if "duration" not in service:
            service["duration"] = 60
            changed = True
        if "photo" not in service:
            service["photo"] = ""
            changed = True
    if changed:
        set_json("services", services)
    return services


def service_duration(service):
    try:
        duration = int(service.get("duration", 60))
    except Exception:
        duration = 60
    return max(15, min(duration, 240))


def booking_status_text(status):
    return {
        "pending": "⏳ Ожидает подтверждения",
        "confirmed": "✅ Подтверждена",
        "active": "✅ Подтверждена",
        "cancelled": "❌ Отменена",
    }.get(status, status or "—")


def set_services(services):
    set_json("services", services)


def get_day_bookings(date):
    return get_json(day_key(date), [])


def set_day_bookings(date, bookings):
    set_json(day_key(date), bookings)


def time_to_minutes(value):
    h, m = map(int, value.split(":"))
    return h * 60 + m


def get_day_schedule(date):
    schedule = get_json(schedule_key(date), None)
    if not schedule:
        return {"start": f"{DEFAULT_START_HOUR:02d}:00", "end": f"{DEFAULT_END_HOUR:02d}:00"}
    return schedule


def set_day_schedule(date, start=None, end=None):
    current = get_day_schedule(date)
    if start:
        current["start"] = start
    if end:
        current["end"] = end
    set_json(schedule_key(date), current)
    return current


def work_hours_for_date(date):
    schedule = get_day_schedule(date)
    start_hour = int(schedule.get("start", "10:00").split(":")[0])
    end_hour = int(schedule.get("end", "20:00").split(":")[0])
    if end_hour <= start_hour:
        return []
    return [f"{h:02d}:00" for h in range(start_hour, end_hour)]


def validate_fio(text):
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) < 2 or len(text) > 60:
        return None
    if re.search(r"[^A-Za-zА-Яа-яЁёҒғҚқӢӣӮӯҲҳҶҷ'’\-\s]", text):
        return None
    if not re.search(r"[A-Za-zА-Яа-яЁёҒғҚқӢӣӮӯҲҳҶҷ]", text):
        return None
    return text


def validate_phone(text):
    raw = (text or "").strip()
    if re.search(r"[A-Za-zА-Яа-яЁё]", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 9:
        digits = "992" + digits
    if len(digits) < 11 or len(digits) > 15:
        return None
    return "+" + digits


def booking_datetime(date, time_slot):
    h, m = map(int, time_slot.split(":"))
    y, mo, d = map(int, date.split("-"))
    return datetime(y, mo, d, h, m, tzinfo=LOCAL_TZ)


def is_date_allowed(date):
    try:
        d = datetime.strptime(date, "%Y-%m-%d").date()
    except Exception:
        return False
    today = now_local().date()
    return today <= d <= today + timedelta(days=BOOKING_DAYS_AHEAD)


def booking_interval_minutes(b):
    start = time_to_minutes(b.get("time", "00:00"))
    try:
        duration = int(b.get("duration", 60))
    except Exception:
        duration = 60
    return start, start + max(15, min(duration, 240))


def intervals_overlap(start1, end1, start2, end2):
    return start1 < end2 and end1 > start2


def is_slot_free(date, time_slot, duration=60):
    if not date or not time_slot:
        return False
    if time_slot not in work_hours_for_date(date):
        return False
    schedule = get_day_schedule(date)
    slot_start = time_to_minutes(time_slot)
    slot_end = slot_start + int(duration)
    if slot_start < time_to_minutes(schedule.get("start", "10:00")) or slot_end > time_to_minutes(schedule.get("end", "20:00")):
        return False
    for b in get_day_bookings(date):
        if b.get("status") in {"cancelled"}:
            continue
        if b.get("status") not in {"pending", "confirmed", "active"}:
            continue
        b_start, b_end = booking_interval_minutes(b)
        if intervals_overlap(slot_start, slot_end, b_start, b_end):
            return False
    return True


def get_free_slots(date, duration=60):
    slots = []
    for t in work_hours_for_date(date):
        # На сегодня не показываем прошедшее время.
        if date == now_local().strftime("%Y-%m-%d") and booking_datetime(date, t) <= now_local() + timedelta(minutes=15):
            continue
        if is_slot_free(date, t, duration):
            slots.append(t)
    return slots


def save_booking(booking):
    date = booking["date"]
    if not is_slot_free(date, booking["time"], booking.get("duration", 60)):
        return False
    bookings = get_day_bookings(date)
    bookings.append(booking)
    set_day_bookings(date, bookings)
    return True


def find_booking(booking_id):
    today = now_local().date()
    for i in range(BOOKING_DAYS_AHEAD + 2):
        date = (today + timedelta(days=i)).strftime("%Y-%m-%d")
        bookings = get_day_bookings(date)
        for idx, b in enumerate(bookings):
            if b.get("booking_id") == booking_id:
                return date, bookings, idx, b
    return None, None, None, None


def cancel_booking(booking_id, by_user_id=None, admin=False):
    date, bookings, idx, b = find_booking(booking_id)
    if not b:
        return None
    if not admin and b.get("user_id") != by_user_id:
        return None
    bookings[idx]["status"] = "cancelled"
    bookings[idx]["cancelled_at"] = now_local().isoformat()
    bookings[idx]["cancelled_by"] = by_user_id
    set_day_bookings(date, bookings)
    return bookings[idx]


def tg_post(method, payload):
    r = requests.post(f"{TG_API}/{method}", json=payload, timeout=10)
    return r


def send_message(chat_id, text, reply_markup=None, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return tg_post("sendMessage", payload)


def edit_message(chat_id, message_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("editMessageText", payload)


def send_photo(chat_id, photo, caption=None, reply_markup=None):
    payload = {"chat_id": chat_id, "photo": photo}
    if caption:
        payload["caption"] = caption
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("sendPhoto", payload)


def answer_callback(callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    tg_post("answerCallbackQuery", payload)


def kb(rows):
    return {"inline_keyboard": rows}


def main_menu_keyboard():
    return kb([
        [{"text": "✂️ Записаться", "callback_data": "main_book"}],
        [{"text": "💈 Услуги и цены", "callback_data": "main_services"}],
        [{"text": "📋 Мои записи", "callback_data": "main_my"}],
        [{"text": "📍 Адрес", "callback_data": "main_address"}, {"text": "📞 Связаться", "callback_data": "main_contact"}],
    ])


def nav_rows(back=None):
    rows = []
    line = []
    if back:
        line.append({"text": "⬅️ Назад", "callback_data": back})
    line.append({"text": "🏠 Главное меню", "callback_data": "main_home"})
    rows.append(line)
    return rows


def show_main(chat_id, message_id=None):
    text = (
        "✂️ Барбер Диловар\n\n"
        "Быстрая онлайн-запись без звонков. Выбери услугу, дату и свободное время.\n\n"
        + "\n".join(ADDRESSES)
    )
    if message_id:
        edit_message(chat_id, message_id, text, main_menu_keyboard())
    else:
        send_message(chat_id, text, main_menu_keyboard())


def services_keyboard(prefix="svc", back="main_home"):
    rows = []
    for sid, s in get_services().items():
        rows.append([{"text": f"{s.get('name', 'Услуга')} — {s.get('price', 0)} сомони · {service_duration(s)} мин", "callback_data": f"{prefix}:{sid}"}])
    rows += nav_rows(back)
    return kb(rows)


def show_services(chat_id, message_id=None, prefix="svc", back="main_home"):
    text = "💈 Выбери услугу:"
    if message_id:
        edit_message(chat_id, message_id, text, services_keyboard(prefix, back))
    else:
        send_message(chat_id, text, services_keyboard(prefix, back))


def month_keyboard(prefix, year, month, back="back_services"):
    today = now_local().date()
    first = datetime(year, month, 1).date()
    title = first.strftime("%B %Y")
    rows = [[{"text": title, "callback_data": "noop"}]]
    rows.append([
        {"text": "Пн", "callback_data": "noop"}, {"text": "Вт", "callback_data": "noop"},
        {"text": "Ср", "callback_data": "noop"}, {"text": "Чт", "callback_data": "noop"},
        {"text": "Пт", "callback_data": "noop"}, {"text": "Сб", "callback_data": "noop"},
        {"text": "Вс", "callback_data": "noop"},
    ])
    for week in calendar.monthcalendar(year, month):
        row = []
        for day in week:
            if day == 0:
                row.append({"text": " ", "callback_data": "noop"})
                continue
            current = datetime(year, month, day).date()
            date_str = current.strftime("%Y-%m-%d")
            if current < today or current > today + timedelta(days=BOOKING_DAYS_AHEAD):
                row.append({"text": "·", "callback_data": "noop"})
            else:
                mark = "✅" if get_free_slots(date_str) else "×"
                row.append({"text": f"{day} {mark}", "callback_data": f"cal:{prefix}:{date_str}"})
        rows.append(row)
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    nav = []
    if first > today.replace(day=1):
        nav.append({"text": "⬅️", "callback_data": f"mon:{prefix}:{prev_month.strftime('%Y-%m')}"})
    nav.append({"text": "➡️", "callback_data": f"mon:{prefix}:{next_month.strftime('%Y-%m')}"})
    rows.append(nav)
    rows += nav_rows(back)
    return kb(rows)


def show_calendar(chat_id, message_id, prefix="book", back="back_services"):
    n = now_local()
    edit_message(chat_id, message_id, "📅 Выбери дату. ✅ — есть свободное время, × — всё занято.", month_keyboard(prefix, n.year, n.month, back))


def show_times(chat_id, message_id, date, prefix="time", back="back_calendar", duration=60):
    if not is_date_allowed(date):
        edit_message(chat_id, message_id, "❌ Эту дату выбрать нельзя.", kb(nav_rows(back)))
        return
    slots = get_free_slots(date, duration)
    if not slots:
        edit_message(chat_id, message_id, "❌ На эту дату нет свободных окон.", kb(nav_rows(back)))
        return
    rows = []
    row = []
    for t in slots:
        row.append({"text": t, "callback_data": f"{prefix}:{t}"})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows += nav_rows(back)
    edit_message(chat_id, message_id, f"🕒 Выбери время на {date}:\nДлительность услуги: {duration} мин", kb(rows))


def client_url_button(booking):
    username = (booking.get("username") or "").strip("@")
    if username:
        return {"text": "💬 Открыть чат клиента", "url": f"https://t.me/{username}"}
    uid = booking.get("user_id")
    if uid:
        return {"text": "👤 Открыть профиль клиента", "url": f"tg://user?id={uid}"}
    return None


def booking_line(b):
    title = "🍽 Перерыв" if b.get("type") == "block" else "💇 Запись"
    start = b.get("time", "—")
    duration = b.get("duration", 60)
    try:
        end_min = time_to_minutes(start) + int(duration)
        end_time = f"{end_min // 60:02d}:{end_min % 60:02d}"
        time_text = f"{start}–{end_time}"
    except Exception:
        time_text = start
    return (
        f"{title}\n"
        f"🆔 {b.get('booking_id')}\n"
        f"📌 Статус: {booking_status_text(b.get('status'))}\n"
        f"👤 {b.get('fio', b.get('client_name', 'Клиент'))}\n"
        f"📞 {b.get('phone', '—')}\n"
        f"💈 {b.get('service_name', '—')} — {b.get('price', 0)} сомони\n"
        f"⏱ Длительность: {duration} мин\n"
        f"📅 {b.get('date')}\n"
        f"🕒 {time_text}\n"
        f"💳 {b.get('payment', '—')}"
    )


def notify_admin_new_booking(booking):
    rows = []
    btn = client_url_button(booking)
    if btn:
        rows.append([btn])
    rows.append([
        {"text": "✅ Подтвердить", "callback_data": f"admin_confirm:{booking['booking_id']}"},
        {"text": "❌ Отменить", "callback_data": f"admin_cancel:{booking['booking_id']}"},
    ])
    send_message(BARBER_ID, "🔔 Новая заявка на запись!\n\nПодтверди или отмени запись.\n\n" + booking_line(booking), kb(rows))


def create_booking(user_id, username, fio, phone, service_id, service_name, price, date, time_slot, payment, btype="booking", duration=60, status="pending"):
    booking_id = str(int(time.time())) + str(user_id)[-3:]
    if btype == "block":
        status = "active"
    booking = {
        "booking_id": booking_id,
        "user_id": user_id,
        "username": username or "",
        "fio": fio,
        "phone": phone,
        "service_id": service_id,
        "service_name": service_name,
        "price": price,
        "duration": int(duration),
        "date": date,
        "time": time_slot,
        "payment": payment,
        "type": btype,
        "status": status,
        "created_at": now_local().isoformat(),
        "reminders": {},
    }
    return save_booking(booking), booking


def show_my_bookings(chat_id, user_id, message_id=None):
    today = now_local().date()
    rows = []
    text = "📋 Твои активные записи:"
    found = False
    for i in range(BOOKING_DAYS_AHEAD + 1):
        date = (today + timedelta(days=i)).strftime("%Y-%m-%d")
        for b in get_day_bookings(date):
            if b.get("user_id") == user_id and b.get("status") != "cancelled" and b.get("type") != "block":
                found = True
                text += f"\n\n📅 {b['date']} {b['time']}\n📌 {booking_status_text(b.get('status'))}\n💈 {b['service_name']} — {b['price']} сомони\n⏱ {b.get('duration', 60)} мин\n📞 {b['phone']}"
                rows.append([{"text": f"❌ Отменить {b['date']} {b['time']}", "callback_data": f"cancel:{b['booking_id']}"}])
    if not found:
        text = "У тебя нет активных записей."
    rows += nav_rows("main_home")
    if message_id:
        edit_message(chat_id, message_id, text, kb(rows))
    else:
        send_message(chat_id, text, kb(rows))


def admin_menu(chat_id, message_id=None):
    rows = [
        [{"text": "📋 Сегодня", "callback_data": "admin_today"}, {"text": "📅 Неделя", "callback_data": "admin_week"}],
        [{"text": "➕ Записать клиента", "callback_data": "admin_book"}],
        [{"text": "🕒 График сегодня", "callback_data": "admin_schedule_today"}],
        [{"text": "🍽 Закрыть время / обед", "callback_data": "admin_block"}],
        [{"text": "💈 Услуги и цены", "callback_data": "admin_services"}],
    ]
    today = now_local().strftime("%Y-%m-%d")
    sch = get_day_schedule(today)
    text = f"⚙️ Админ-панель\n\nСегодня график: {sch['start']}–{sch['end']}\nМожно смотреть записи, записывать клиента, закрывать время и менять услуги/цены/фото."
    if message_id:
        edit_message(chat_id, message_id, text, kb(rows))
    else:
        send_message(chat_id, text, kb(rows))


def show_admin_day(chat_id, date):
    active = [b for b in get_day_bookings(date) if b.get("status") != "cancelled"]
    if not active:
        send_message(chat_id, f"📅 {date}\nЗаписей нет.")
        return
    for b in sorted(active, key=lambda x: x.get("time", "")):
        rows = []
        btn = client_url_button(b)
        if btn and b.get("type") != "block":
            rows.append([btn])
        if b.get("status") == "pending" and b.get("type") != "block":
            rows.append([{"text": "✅ Подтвердить", "callback_data": f"admin_confirm:{b['booking_id']}"}])
        rows.append([{"text": "❌ Отменить", "callback_data": f"admin_cancel:{b['booking_id']}"}])
        send_message(chat_id, booking_line(b), kb(rows))


def show_admin_week(chat_id):
    text = "📅 Записи на ближайшие 7 дней:\n"
    found = False
    for i in range(7):
        date = (now_local().date() + timedelta(days=i)).strftime("%Y-%m-%d")
        active = [b for b in get_day_bookings(date) if b.get("status") != "cancelled"]
        if active:
            found = True
            text += f"\n📌 {date}:\n"
            for b in sorted(active, key=lambda x: x.get("time", "")):
                name = "🍽 Перерыв" if b.get("type") == "block" else b.get("fio", "Клиент")
                text += f"• {b['time']} — {name} — {b.get('service_name', '—')}\n"
    send_message(chat_id, text if found else "На ближайшие 7 дней записей нет.")


def show_admin_schedule_today(chat_id, message_id=None):
    date = now_local().strftime("%Y-%m-%d")
    schedule = get_day_schedule(date)
    rows = []
    for h in range(12, 23):
        rows.append([{"text": f"Работаю сегодня до {h:02d}:00", "callback_data": f"admin_set_end:{h:02d}:00"}])
    rows += nav_rows("admin_back")
    text = (
        f"🕒 График на сегодня ({date})\n\n"
        f"Сейчас: {schedule['start']}–{schedule['end']}\n\n"
        "Выбери, до скольки сегодня работает барбер. "
        "Например, если выбрать до 20:00, клиент увидит слоты с 10:00 до 19:00."
    )
    if message_id:
        edit_message(chat_id, message_id, text, kb(rows))
    else:
        send_message(chat_id, text, kb(rows))


def show_admin_services(chat_id, message_id=None):
    rows = []
    for sid, s in get_services().items():
        icon = "📸" if s.get("photo") else "▫️"
        rows.append([{"text": f"{icon} {s.get('name')} — {s.get('price')} сомони", "callback_data": f"admin_svc_edit:{sid}"}])
    rows.append([{"text": "➕ Добавить услугу", "callback_data": "admin_svc_add"}])
    rows += nav_rows("admin_back")
    text = "💈 Услуги и цены\n\nВыбери услугу, чтобы изменить название, цену, длительность или фото."
    if message_id:
        edit_message(chat_id, message_id, text, kb(rows))
    else:
        send_message(chat_id, text, kb(rows))


def show_admin_service_edit(chat_id, message_id, sid):
    s = get_services().get(sid)
    if not s:
        edit_message(chat_id, message_id, "❌ Услуга не найдена.")
        return
    rows = [
        [{"text": "✏️ Название", "callback_data": f"admin_svc_name:{sid}"}],
        [{"text": "💰 Цена", "callback_data": f"admin_svc_price:{sid}"}],
        [{"text": "⏱ Длительность", "callback_data": f"admin_svc_duration:{sid}"}],
        [{"text": "📸 Фото", "callback_data": f"admin_svc_photo:{sid}"}],
        [{"text": "🗑 Удалить", "callback_data": f"admin_svc_delete:{sid}"}],
        [{"text": "⬅️ Назад", "callback_data": "admin_services"}],
    ]
    edit_message(chat_id, message_id, f"💈 {s.get('name')}\n💰 {s.get('price')} сомони\n⏱ Длительность: {service_duration(s)} мин\n📸 Фото: {'есть' if s.get('photo') else 'нет'}", kb(rows))


def process_reminders():
    sent_count = 0
    current = now_local()
    for i in range(0, 3):
        date = (current.date() + timedelta(days=i)).strftime("%Y-%m-%d")
        bookings = get_day_bookings(date)
        changed = False
        for b in bookings:
            if b.get("status") not in {"confirmed", "active"} or b.get("type") == "block":
                continue
            dt = booking_datetime(b["date"], b["time"])
            delta = dt - current
            minutes = delta.total_seconds() / 60
            reminders = b.setdefault("reminders", {})
            if 23 * 60 <= minutes <= 25 * 60 and not reminders.get("day_before"):
                send_message(b["user_id"], f"⏰ Напоминание: завтра у вас запись к барберу Диловару.\n\n{booking_line(b)}")
                send_message(BARBER_ID, f"⏰ Завтра клиент записан:\n\n{booking_line(b)}")
                reminders["day_before"] = True
                changed = True
                sent_count += 1
            if 50 <= minutes <= 70 and not reminders.get("hour_before"):
                send_message(b["user_id"], f"⏰ Через 1 час запись к барберу Диловару.\n\n📅 {b['date']}\n🕒 {b['time']}\n💈 {b['service_name']}")
                send_message(BARBER_ID, f"⏰ Через 1 час клиент:\n\n{booking_line(b)}")
                reminders["hour_before"] = True
                changed = True
                sent_count += 1
            if 5 <= minutes <= 15 and not reminders.get("ten_min"):
                send_message(BARBER_ID, f"⚡ Через несколько минут клиент:\n\n{booking_line(b)}")
                reminders["ten_min"] = True
                changed = True
                sent_count += 1
            if -5 <= minutes <= 5 and not reminders.get("started"):
                send_message(b["user_id"], "💈 Ваш мастер Диловар уже ждёт вас. Подойдите, пожалуйста, вовремя.")
                send_message(BARBER_ID, f"✅ Время записи наступило:\n\n{booking_line(b)}")
                reminders["started"] = True
                changed = True
                sent_count += 1
        if changed:
            set_day_bookings(date, bookings)
    return sent_count


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    user = msg.get("from", {})
    user_id = user.get("id")
    username = user.get("username") or ""
    text = (msg.get("text") or "").strip()
    photos = msg.get("photo") or []
    state = get_json(state_key(user_id), {})

    if text == "/start":
        del_key(state_key(user_id))
        show_main(chat_id)
        return
    if text == "/admin":
        if not is_admin(user_id):
            send_message(chat_id, "❌ Только для администратора.")
            return
        del_key(state_key(user_id))
        admin_menu(chat_id)
        return
    if text == "/today" and is_admin(user_id):
        show_admin_day(chat_id, now_local().strftime("%Y-%m-%d"))
        return
    if text == "/weekly" and is_admin(user_id):
        show_admin_week(chat_id)
        return
    if text == "/my":
        show_my_bookings(chat_id, user_id)
        return

    step = state.get("step")

    if step in {"fio", "admin_fio"}:
        fio = validate_fio(text)
        if not fio:
            send_message(chat_id, "❌ ФИО должно быть только буквами. Например: Фируз Мамадшукуров")
            return
        state["fio"] = fio
        state["step"] = "phone" if step == "fio" else "admin_phone"
        set_json(state_key(user_id), state, ex=3600)
        send_message(chat_id, "📞 Напиши номер телефона только цифрами. Пример: 992900000000 или 900000000")
        return

    if step in {"phone", "admin_phone"}:
        phone = validate_phone(text)
        if not phone:
            send_message(chat_id, "❌ Номер должен содержать только цифры. Пример: 992900000000 или 900000000")
            return
        state["phone"] = phone
        if step == "phone":
            state["step"] = "payment"
            set_json(state_key(user_id), state, ex=3600)
            rows = [
                [{"text": "💵 Наличные", "callback_data": "pay:cash"}],
                [{"text": "💳 Карта / перевод", "callback_data": "pay:card"}],
            ] + nav_rows("back_time")
            send_message(chat_id, "💳 Выбери способ оплаты:", kb(rows))
        else:
            services = get_services()
            s = services.get(state.get("service_id"))
            if not s:
                send_message(chat_id, "❌ Услуга не найдена. Начни заново /admin")
                return
            ok, booking = create_booking(
                user_id=0,
                username="",
                fio=state["fio"],
                phone=phone,
                service_id=state["service_id"],
                service_name=s["name"],
                price=s["price"],
                date=state["date"],
                time_slot=state["time"],
                payment="Админ-бронь",
                duration=service_duration(s),
                status="confirmed",
            )
            del_key(state_key(user_id))
            if not ok:
                send_message(chat_id, "❌ Это время уже занято. Выбери другое через /admin")
                return
            send_message(chat_id, "✅ Клиент записан вручную:\n\n" + booking_line(booking))
        return

    if is_admin(user_id) and step == "edit_service_name":
        name = validate_fio(text) or text.strip()
        if len(name) < 2:
            send_message(chat_id, "❌ Название слишком короткое.")
            return
        services = get_services(); sid = state.get("service_id")
        if sid in services:
            services[sid]["name"] = name
            set_services(services)
        del_key(state_key(user_id))
        send_message(chat_id, "✅ Название изменено.")
        show_admin_services(chat_id)
        return

    if is_admin(user_id) and step == "edit_service_price":
        if not re.fullmatch(r"\d{1,5}", text):
            send_message(chat_id, "❌ Цена должна быть только цифрами. Например: 100")
            return
        services = get_services(); sid = state.get("service_id")
        if sid in services:
            services[sid]["price"] = int(text)
            set_services(services)
        del_key(state_key(user_id))
        send_message(chat_id, "✅ Цена изменена.")
        show_admin_services(chat_id)
        return


    if is_admin(user_id) and step == "edit_service_duration":
        if not re.fullmatch(r"\d{1,3}", text):
            send_message(chat_id, "❌ Длительность должна быть цифрами в минутах. Например: 60")
            return
        duration = int(text)
        if duration < 15 or duration > 240:
            send_message(chat_id, "❌ Длительность должна быть от 15 до 240 минут.")
            return
        services = get_services(); sid = state.get("service_id")
        if sid in services:
            services[sid]["duration"] = duration
            set_services(services)
        del_key(state_key(user_id))
        send_message(chat_id, "✅ Длительность услуги изменена.")
        show_admin_services(chat_id)
        return

    if is_admin(user_id) and step == "edit_service_photo":
        photo = ""
        if photos:
            photo = photos[-1].get("file_id", "")
        elif text.lower() in {"убрать", "удалить", "нет", "пропустить"}:
            photo = ""
        else:
            send_message(chat_id, "📸 Отправь фото услуги. Чтобы убрать фото, напиши: убрать")
            return
        services = get_services(); sid = state.get("service_id")
        if sid in services:
            services[sid]["photo"] = photo
            set_services(services)
        del_key(state_key(user_id))
        send_message(chat_id, "✅ Фото обновлено." if photo else "✅ Фото убрано.")
        show_admin_services(chat_id)
        return

    if is_admin(user_id) and step == "add_service_name":
        if len(text) < 2:
            send_message(chat_id, "❌ Напиши нормальное название услуги.")
            return
        state["name"] = text
        state["step"] = "add_service_price"
        set_json(state_key(user_id), state, ex=3600)
        send_message(chat_id, "💰 Теперь напиши цену только цифрами. Например: 100")
        return

    if is_admin(user_id) and step == "add_service_price":
        if not re.fullmatch(r"\d{1,5}", text):
            send_message(chat_id, "❌ Цена должна быть только цифрами.")
            return
        state["price"] = int(text)
        state["step"] = "add_service_duration"
        set_json(state_key(user_id), state, ex=3600)
        send_message(chat_id, "⏱ Теперь напиши длительность услуги в минутах. Например: 60")
        return

    if is_admin(user_id) and step == "add_service_duration":
        if not re.fullmatch(r"\d{1,3}", text):
            send_message(chat_id, "❌ Длительность должна быть цифрами. Например: 60")
            return
        duration = int(text)
        if duration < 15 or duration > 240:
            send_message(chat_id, "❌ Длительность должна быть от 15 до 240 минут.")
            return
        state["duration"] = duration
        state["step"] = "add_service_photo"
        set_json(state_key(user_id), state, ex=3600)
        send_message(chat_id, "📸 Отправь фото услуги или напиши: пропустить")
        return

    if is_admin(user_id) and step == "add_service_photo":
        photo = photos[-1].get("file_id", "") if photos else ""
        if not photo and text.lower() not in {"пропустить", "нет"}:
            send_message(chat_id, "📸 Отправь фото или напиши: пропустить")
            return
        services = get_services()
        sid = str(int(time.time()))
        services[sid] = {"name": state["name"], "price": state["price"], "duration": state.get("duration", 60), "photo": photo}
        set_services(services)
        del_key(state_key(user_id))
        send_message(chat_id, "✅ Услуга добавлена.")
        show_admin_services(chat_id)
        return

    send_message(chat_id, "Нажми /start для записи или /admin для панели администратора.")


def handle_callback(cb):
    answer_callback(cb["id"])
    data = cb.get("data", "")
    msg = cb["message"]
    chat_id = msg["chat"]["id"]
    message_id = msg["message_id"]
    user = cb.get("from", {})
    user_id = user.get("id")
    username = user.get("username") or ""
    state = get_json(state_key(user_id), {})

    if data == "noop":
        return

    if data == "main_home":
        del_key(state_key(user_id))
        show_main(chat_id, message_id)
        return
    if data == "main_book":
        set_json(state_key(user_id), {"step": "service"}, ex=3600)
        show_services(chat_id, message_id, "svc", "main_home")
        return
    if data == "main_services":
        text = "💈 Услуги и цены:\n"
        for s in get_services().values():
            text += f"\n• {s['name']} — {s['price']} сомони"
        edit_message(chat_id, message_id, text, kb(nav_rows("main_home")))
        return
    if data == "main_address":
        edit_message(chat_id, message_id, "\n".join(ADDRESSES), kb(nav_rows("main_home")))
        return
    if data == "main_contact":
        edit_message(chat_id, message_id, f"📞 Связаться с барбером Диловаром:\n{CONTACT_PHONE}", kb(nav_rows("main_home")))
        return
    if data == "main_my":
        show_my_bookings(chat_id, user_id, message_id)
        return

    if data in {"back_services", "back_time", "back_calendar"}:
        if data == "back_services":
            show_services(chat_id, message_id, "svc", "main_home")
        elif data == "back_calendar":
            show_calendar(chat_id, message_id, "book", "back_services")
        elif data == "back_time":
            show_times(chat_id, message_id, state.get("date"), "time", "back_calendar", service_duration(get_services().get(state.get("service_id"), {})))
        return

    if data.startswith("svc:"):
        sid = data.split(":", 1)[1]
        service = get_services().get(sid)
        if not service:
            edit_message(chat_id, message_id, "❌ Услуга не найдена.", kb(nav_rows("main_home")))
            return
        state = {"step": "date", "service_id": sid}
        set_json(state_key(user_id), state, ex=3600)
        if service.get("photo"):
            send_photo(chat_id, service["photo"], f"💈 {service['name']}\n💰 {service['price']} сомони")
        show_calendar(chat_id, message_id, "book", "back_services")
        return

    if data.startswith("mon:"):
        _, prefix, ym = data.split(":")
        y, m = map(int, ym.split("-"))
        back = "admin_back" if prefix.startswith("admin") or prefix == "block" else "back_services"
        edit_message(chat_id, message_id, "📅 Выбери дату. ✅ — есть свободное время, × — всё занято.", month_keyboard(prefix, y, m, back))
        return

    if data.startswith("cal:"):
        _, prefix, date = data.split(":")
        if not is_date_allowed(date):
            edit_message(chat_id, message_id, "❌ Эту дату выбрать нельзя.", kb(nav_rows("main_home")))
            return
        if prefix == "book":
            state["date"] = date
            state["step"] = "time"
            set_json(state_key(user_id), state, ex=3600)
            show_times(chat_id, message_id, date, "time", "back_calendar", service_duration(get_services().get(state.get("service_id"), {})))
        elif prefix == "adminbook":
            state["date"] = date
            state["step"] = "admin_time"
            set_json(state_key(user_id), state, ex=3600)
            show_times(chat_id, message_id, date, "admin_time", "admin_back", service_duration(get_services().get(state.get("service_id"), {})))
        elif prefix == "block":
            state["date"] = date
            state["step"] = "block_time"
            set_json(state_key(user_id), state, ex=3600)
            show_times(chat_id, message_id, date, "block_time", "admin_back", 60)
        return

    if data.startswith("time:"):
        t = data.split(":", 1)[1]
        date = state.get("date")
        if t not in get_free_slots(date, service_duration(get_services().get(state.get("service_id"), {}))):
            edit_message(chat_id, message_id, "❌ Это время уже занято.", kb(nav_rows("back_calendar")))
            return
        state["time"] = t
        state["step"] = "fio"
        set_json(state_key(user_id), state, ex=3600)
        edit_message(chat_id, message_id, "👤 Напиши ФИО только буквами. Например: Фируз Мамадшукуров", kb(nav_rows("back_time")))
        return

    if data.startswith("pay:"):
        method = data.split(":", 1)[1]
        services = get_services()
        s = services.get(state.get("service_id"))
        if not s:
            edit_message(chat_id, message_id, "❌ Услуга не найдена. Начни заново.", kb(nav_rows("main_home")))
            return
        if state.get("time") not in get_free_slots(state.get("date"), service_duration(s)):
            edit_message(chat_id, message_id, "❌ Это время уже занято.", kb(nav_rows("main_home")))
            return
        payment = "Наличные" if method == "cash" else "Карта / перевод"
        ok, booking = create_booking(user_id, username, state["fio"], state["phone"], state["service_id"], s["name"], s["price"], state["date"], state["time"], payment, duration=service_duration(s), status="pending")
        del_key(state_key(user_id))
        if not ok:
            edit_message(chat_id, message_id, "❌ Это время уже занято.", kb(nav_rows("main_home")))
            return
        rows = [[{"text": "📋 Мои записи", "callback_data": "main_my"}], [{"text": "🏠 Главное меню", "callback_data": "main_home"}]]
        edit_message(chat_id, message_id, "✅ Заявка отправлена администратору!\n\nЗапись будет активна после подтверждения барбером.\n\n" + booking_line(booking), kb(rows))
        notify_admin_new_booking(booking)
        return

    if data.startswith("cancel:"):
        booking_id = data.split(":", 1)[1]
        b = cancel_booking(booking_id, by_user_id=user_id, admin=False)
        if not b:
            edit_message(chat_id, message_id, "❌ Запись не найдена или уже отменена.", kb(nav_rows("main_home")))
            return
        edit_message(chat_id, message_id, "✅ Запись отменена. Барбер получил уведомление.", kb(nav_rows("main_home")))
        send_message(BARBER_ID, "❌ Клиент отменил запись:\n\n" + booking_line(b))
        return

    if data.startswith("admin") or data.startswith("block"):
        if not is_admin(user_id):
            edit_message(chat_id, message_id, "❌ Только для администратора.")
            return

    if data == "admin_schedule_today":
        show_admin_schedule_today(chat_id, message_id)
        return
    if data.startswith("admin_set_end:"):
        end_time = data.split(":", 1)[1]
        date = now_local().strftime("%Y-%m-%d")
        schedule = set_day_schedule(date, start="10:00", end=end_time)
        active_after_end = []
        end_min = time_to_minutes(end_time)
        for b in get_day_bookings(date):
            if b.get("status") != "cancelled" and time_to_minutes(b.get("time", "00:00")) >= end_min:
                active_after_end.append(b)
        warning = ""
        if active_after_end:
            warning = "\n\n⚠️ Уже есть записи после нового времени окончания. Они не удалены, проверь /today."
        edit_message(chat_id, message_id, f"✅ График на сегодня обновлён: {schedule['start']}–{schedule['end']}.{warning}", kb(nav_rows("admin_back")))
        return

    if data == "admin_back":
        del_key(state_key(user_id))
        admin_menu(chat_id, message_id)
        return
    if data == "admin_today":
        show_admin_day(chat_id, now_local().strftime("%Y-%m-%d"))
        return
    if data == "admin_week":
        show_admin_week(chat_id)
        return
    if data == "admin_book":
        set_json(state_key(user_id), {"step": "admin_service"}, ex=3600)
        show_services(chat_id, message_id, "admin_svc", "admin_back")
        return
    if data.startswith("admin_svc:"):
        sid = data.split(":", 1)[1]
        set_json(state_key(user_id), {"step": "admin_date", "service_id": sid}, ex=3600)
        show_calendar(chat_id, message_id, "adminbook", "admin_back")
        return
    if data.startswith("admin_time:"):
        t = data.split(":", 1)[1]
        date = state.get("date")
        if t not in get_free_slots(date, service_duration(get_services().get(state.get("service_id"), {}))):
            edit_message(chat_id, message_id, "❌ Это время занято.")
            return
        state["time"] = t
        state["step"] = "admin_fio"
        set_json(state_key(user_id), state, ex=3600)
        edit_message(chat_id, message_id, "👤 Напиши ФИО клиента только буквами:")
        return
    if data == "admin_block":
        set_json(state_key(user_id), {"step": "block_date"}, ex=3600)
        show_calendar(chat_id, message_id, "block", "admin_back")
        return
    if data.startswith("block_time:"):
        t = data.split(":", 1)[1]
        date = state.get("date")
        if t not in get_free_slots(date, 60):
            edit_message(chat_id, message_id, "❌ Это время занято.")
            return
        ok, booking = create_booking(BARBER_ID, "barber", "Обед / перерыв", "—", "block", "Обед / перерыв", 0, date, t, "—", btype="block", duration=60, status="active")
        del_key(state_key(user_id))
        edit_message(chat_id, message_id, f"✅ Время закрыто:\n\n📅 {date}\n🕒 {t}" if ok else "❌ Это время уже занято.")
        return
    if data.startswith("admin_confirm:"):
        booking_id = data.split(":", 1)[1]
        date, bookings, idx, b = find_booking(booking_id)
        if not b or b.get("status") == "cancelled":
            edit_message(chat_id, message_id, "❌ Запись не найдена или уже отменена.")
            return
        bookings[idx]["status"] = "confirmed"
        bookings[idx]["confirmed_at"] = now_local().isoformat()
        bookings[idx]["confirmed_by"] = user_id
        set_day_bookings(date, bookings)
        edit_message(chat_id, message_id, "✅ Запись подтверждена. Клиент получил уведомление.\n\n" + booking_line(bookings[idx]))
        if b.get("user_id"):
            send_message(b["user_id"], "✅ Барбер подтвердил вашу запись!\n\n" + booking_line(bookings[idx]))
        return

    if data.startswith("admin_cancel:"):
        booking_id = data.split(":", 1)[1]
        b = cancel_booking(booking_id, by_user_id=user_id, admin=True)
        edit_message(chat_id, message_id, "✅ Запись отменена администратором." if b else "❌ Запись не найдена.")
        if b and b.get("user_id"):
            send_message(b["user_id"], f"❌ Ваша запись к барберу Диловару отменена администратором.\n\n📅 {b['date']}\n🕒 {b['time']}\n💈 {b['service_name']}")
        return
    if data == "admin_services":
        show_admin_services(chat_id, message_id)
        return
    if data == "admin_svc_add":
        set_json(state_key(user_id), {"step": "add_service_name"}, ex=3600)
        edit_message(chat_id, message_id, "✏️ Напиши название новой услуги:")
        return
    if data.startswith("admin_svc_edit:"):
        show_admin_service_edit(chat_id, message_id, data.split(":", 1)[1])
        return
    if data.startswith("admin_svc_name:"):
        sid = data.split(":", 1)[1]
        set_json(state_key(user_id), {"step": "edit_service_name", "service_id": sid}, ex=3600)
        edit_message(chat_id, message_id, "✏️ Напиши новое название услуги:")
        return
    if data.startswith("admin_svc_price:"):
        sid = data.split(":", 1)[1]
        set_json(state_key(user_id), {"step": "edit_service_price", "service_id": sid}, ex=3600)
        edit_message(chat_id, message_id, "💰 Напиши новую цену только цифрами:")
        return
    if data.startswith("admin_svc_duration:"):
        sid = data.split(":", 1)[1]
        set_json(state_key(user_id), {"step": "edit_service_duration", "service_id": sid}, ex=3600)
        edit_message(chat_id, message_id, "⏱ Напиши длительность услуги в минутах. Например: 60")
        return

    if data.startswith("admin_svc_photo:"):
        sid = data.split(":", 1)[1]
        set_json(state_key(user_id), {"step": "edit_service_photo", "service_id": sid}, ex=3600)
        edit_message(chat_id, message_id, "📸 Отправь фото услуги. Чтобы убрать фото, напиши: убрать")
        return
    if data.startswith("admin_svc_delete:"):
        sid = data.split(":", 1)[1]
        services = get_services()
        if sid in services:
            name = services[sid]["name"]
            del services[sid]
            set_services(services)
            edit_message(chat_id, message_id, f"✅ Услуга удалена: {name}")
            show_admin_services(chat_id)
        return


@app.route("/", methods=["GET"])
def health():
    return {"status": "ok", "bot": "dilovar_barber", "time": now_local().isoformat()}


@app.route("/api/webhook", methods=["POST"])
def webhook():
    update = request.get_json(force=True, silent=True) or {}
    try:
        # Каждый входящий апдейт также проверяет напоминания. Для точных напоминаний нужен внешний cron.
        process_reminders()
        if "message" in update:
            handle_message(update["message"])
        elif "callback_query" in update:
            handle_callback(update["callback_query"])
    except Exception as e:
        print("WEBHOOK_ERROR", str(e))
    return "OK", 200


@app.route("/api/cron", methods=["GET", "POST"])
def cron():
    if CRON_SECRET and request.args.get("secret") != CRON_SECRET:
        return {"ok": False, "error": "bad secret"}, 403
    try:
        count = process_reminders()
        return {"ok": True, "sent": count, "time": now_local().isoformat()}
    except Exception as e:
        print("CRON_ERROR", str(e))
        return {"ok": False, "error": str(e)}, 500
