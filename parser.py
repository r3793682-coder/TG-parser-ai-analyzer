import asyncio
import logging
import os
import re
import sqlite3
import subprocess
from datetime import timezone
from logging.handlers import RotatingFileHandler
from getpass import getpass
from pathlib import Path
from urllib.parse import urlparse

from telethon import TelegramClient
from telethon.errors import (
    PhoneNumberInvalidError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    SessionPasswordNeededError,
    PasswordHashInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    ChannelPrivateError,
    FloodWaitError,
)
from telethon.tl.functions.auth import ResendCodeRequest

# =====================================
# CONFIGURATION
# =====================================

# Получи свои ключи на https://my.telegram.org -> API development tools
# и задай их переменными окружения:
#   export TG_API_ID=12345
#   export TG_API_HASH="abcdef..."
try:
    API_ID = int(os.environ.get("TG_API_ID", "0") or 0)
except ValueError:
    API_ID = 0  # main() выведет подсказку про переменные окружения
API_HASH = os.environ.get("TG_API_HASH", "")

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "database"          # сюда пишутся результаты (.txt)
DB_DIR.mkdir(parents=True, exist_ok=True)

# Сессию и индекс храним в домашней папке Termux, а не в /storage/emulated/0:
# SQLite на общем хранилище Android иногда глючит (блокировки, "database is locked").
DATA_DIR = Path.home() / ".telegram_parser"
DATA_DIR.mkdir(parents=True, exist_ok=True)

SESSION_PATH = str(DATA_DIR / "telegram_parser")
SQLITE_PATH = DATA_DIR / "index.sqlite3"
LOG_PATH = BASE_DIR / "debug.log"

# Если Telegram просит подождать дольше (сек), парсинг останавливается:
# уже сохранённое не теряется, можно запустить позже.
MAX_FLOOD_WAIT = 900


# =====================================
# LOGGING
# =====================================

class ConsoleFilter(logging.Filter):
    """В консоль попадают наши сообщения и только серьёзные сообщения Telethon."""

    def filter(self, record):
        return record.name == "parser" or record.levelno >= logging.WARNING


# Файл не растёт бесконечно: ~1 МБ + 2 архива (debug.log.1, debug.log.2)
file_h = RotatingFileHandler(
    LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
)
file_h.setLevel(logging.INFO)

console_h = logging.StreamHandler()
console_h.setLevel(logging.INFO)
console_h.addFilter(ConsoleFilter())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[file_h, console_h],
)
log = logging.getLogger("parser")

# Telethon: только предупреждения и ошибки (без DEBUG/INFO про каждое обновление)
logging.getLogger("telethon").setLevel(logging.WARNING)

# Эти два сыпят сотнями одинаковых предупреждений, когда телефон «засыпает»
# и после пробуждения сервер присылает пачку старых сообщений. Это не ошибка.
logging.getLogger("telethon.network.mtprotostate").setLevel(logging.ERROR)
logging.getLogger("telethon.network.mtprotosender").setLevel(logging.ERROR)


# =====================================
# DATABASE
# =====================================

def init_database():
    conn = sqlite3.connect(SQLITE_PATH)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed (
            user_id INTEGER,
            chat_id INTEGER,
            message_id INTEGER,
            PRIMARY KEY (user_id, chat_id, message_id)
        )
    """)

    conn.commit()
    log.info("База индекса: %s", SQLITE_PATH)
    return conn


def secure_permissions():
    """Сессия даёт полный доступ к аккаунту, а database/ содержит личные данные:
    закрываем их от других пользователей системы (700 для папок, 600 для файлов сессии)."""
    try:
        os.chmod(DATA_DIR, 0o700)
        for p in DATA_DIR.iterdir():
            if p.is_file():
                os.chmod(p, 0o600)
        os.chmod(DB_DIR, 0o700)
    except OSError:
        # например, общее хранилище Android не поддерживает chmod
        log.warning("Не удалось выставить права на %s / %s", DATA_DIR, DB_DIR)


# =====================================
# CHAT LINK
# =====================================

def get_chat_name(link):
    link = link.strip()

    if "://" not in link:
        link = "https://" + link

    parsed = urlparse(link)

    if parsed.netloc.lower() not in (
        "t.me", "www.t.me", "telegram.me", "telegram.dog"
    ):
        raise ValueError("Нужна ссылка вида https://t.me/name")

    parts = parsed.path.strip("/").split("/")

    if parts[0] == "s":
        parts = parts[1:]

    if not parts or not parts[0] or parts[0].startswith("+") or parts[0] in ("c", "joinchat"):
        raise ValueError("Поддерживаются публичные ссылки на чаты")

    return parts[0].lstrip("@")


# =====================================
# AUTHORIZATION
# =====================================

async def sign_in_2fa(client):
    log.info("Нужен пароль 2FA")

    while True:
        password = getpass("Пароль 2FA: ")

        try:
            await client.sign_in(password=password)
            log.info("Вход по 2FA успешен")
            return True

        except PasswordHashInvalidError:
            log.warning("Неверный пароль 2FA")
            print("[ERROR] Неверный пароль.")


def _default_qr_path():
    """На Android кладём QR в Download (чтобы выбрать из галереи), иначе в закрытую папку данных."""
    download = Path("/storage/emulated/0/Download")
    try:
        if download.is_dir():
            return download / "tg_qr.png"
    except OSError:
        pass
    return DATA_DIR / "tg_qr.png"


QR_PNG_PATH = Path(os.environ.get("TG_QR_PATH") or _default_qr_path())


def save_qr_png(url):
    """Сохраняет QR как PNG, чтобы выбрать его из галереи в сканере Telegram.
    Нужно: pip install qrcode pypng"""
    try:
        import qrcode
        from qrcode.image.pure import PyPNGImage
    except ImportError:
        log.warning("Не установлены qrcode/pypng: pip install qrcode pypng")
        return False

    try:
        img = qrcode.make(url, image_factory=PyPNGImage, box_size=12, border=4)
        with open(QR_PNG_PATH, "wb") as f:
            img.save(f)
        log.info("QR сохранён: %s", QR_PNG_PATH)
    except Exception:
        log.exception("Не удалось сохранить QR как PNG")
        return False

    # просим Android проиндексировать файл, чтобы он появился в галерее
    # (вне Android команды `am` нет, это не ошибка)
    try:
        subprocess.run(
            ["am", "broadcast",
             "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
             "-d", f"file://{QR_PNG_PATH}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        log.info("Индексация QR в галерее пропущена (нет команды am)")

    return True


def remove_qr_png():
    """В QR зашит токен входа: после авторизации картинку не оставляем на диске."""
    try:
        QR_PNG_PATH.unlink(missing_ok=True)
    except Exception:
        log.warning("Не удалось удалить %s, удали вручную", QR_PNG_PATH)


def print_qr_ascii(url):
    """Рисует QR прямо в терминале. Нужно: pip install qrcode"""
    try:
        import qrcode
    except ImportError:
        log.warning("Не установлен qrcode: pip install qrcode pypng")
        return False

    q = qrcode.QRCode(border=1)
    q.add_data(url)
    q.make()
    q.print_ascii(invert=True)
    return True


async def _authorize_qr(client):
    """Вход через QR: QR показывается здесь, сканируется на втором устройстве,
    где уже выполнен вход в этот аккаунт (Настройки -> Устройства -> Подключить)."""
    log.info("Запрашиваю QR-вход")
    qr = await client.qr_login()

    for attempt in range(1, 11):
        log.info("QR: попытка %d", attempt)
        print(f"\n[QR] Попытка {attempt}/10. Наведи камеру второго устройства:\n")

        if not print_qr_ascii(qr.url):
            print("Установи библиотеку: pip install qrcode pypng")
            return False

        # запасной вариант: та же картинка в Download/tg_qr.png
        if save_qr_png(qr.url):
            print(f"\n(Картинка тоже сохранена: {QR_PNG_PATH})")

        print("\nЕсли QR не влезает на экран, уменьши шрифт щипком двух пальцев.")
        print("На втором устройстве: Настройки -> Устройства -> Подключить устройство.")
        print("У тебя ~30 секунд, потом QR обновится.")

        try:
            await qr.wait(timeout=30)
            log.info("QR-вход успешен")
            print("\n[OK] Авторизация успешна!")
            return True

        except asyncio.TimeoutError:
            log.info("QR истёк, создаю новый")
            await qr.recreate()

        except SessionPasswordNeededError:
            return await sign_in_2fa(client)

        except Exception:
            log.exception("qr.wait упал")
            return False

    log.error("QR-вход не удался за 10 попыток")
    return False


async def authorize_qr(client):
    try:
        return await _authorize_qr(client)
    finally:
        remove_qr_png()


async def authorize(client):
    log.info("Подключаюсь к Telegram...")
    await client.connect()
    log.info("Подключено: %s", client.is_connected())

    if await client.is_user_authorized():
        log.info("Сессия уже авторизована")
        print("\n[OK] Сессия найдена. Повторная авторизация не нужна.")
        return True

    print("\n=== TELEGRAM AUTHORIZATION ===")
    print("Введи номер в формате +380XXXXXXXXX")
    print("или напиши qr для входа через ссылку.\n")

    # ---- шаг 1: запрос кода ----
    while True:
        raw = input("Номер телефона (или qr): ").strip()

        if raw.lower() == "qr":
            return await authorize_qr(client)

        phone = "+" + re.sub(r"\D", "", raw)
        log.info("Номер телефона введён (скрыт в логе)")

        if len(phone) < 11:
            log.warning("Номер слишком короткий")
            print("[ERROR] Номер слишком короткий. Пример: +380501234567")
            continue

        try:
            sent = await client.send_code_request(phone)
            break

        except PhoneNumberInvalidError:
            log.warning("Telegram: неверный номер")
            print("[ERROR] Неверный номер. Попробуй ещё раз.")

        except FloodWaitError as e:
            log.warning("FloodWait %s сек", e.seconds)
            print(f"[WAIT] Подожди {e.seconds} секунд.")

        except Exception:
            log.exception("send_code_request упал")
            print("[ERROR] Не удалось запросить код. Подробности в debug.log")

    log.info("Тип кода: %s", type(sent.type).__name__)
    log.info("Следующий тип: %s",
             type(sent.next_type).__name__ if sent.next_type else None)
    log.info("Таймаут до повтора: %s сек", getattr(sent, "timeout", None))

    print(f"\nКод отправлен. Тип: {type(sent.type).__name__}")
    print("Введи код, r — отправить повторно, qr — войти через ссылку.\n")

    # ---- шаг 2: ввод кода ----
    while True:
        code = input("Код Telegram (r / qr): ").strip()

        if code.lower() == "qr":
            return await authorize_qr(client)

        if code.lower() == "r":
            try:
                sent = await client(
                    ResendCodeRequest(phone, sent.phone_code_hash)
                )
                log.info("Повтор: тип=%s", type(sent.type).__name__)
                print(f"Повторная отправка. Тип: {type(sent.type).__name__}")
            except FloodWaitError as e:
                log.warning("FloodWait при повторе: %s сек", e.seconds)
                print(f"[WAIT] Подожди {e.seconds} секунд.")
            except Exception:
                log.exception("Повторная отправка не удалась")
                print("[ERROR] Повтор не удался. Подробности в debug.log")
            continue

        code = re.sub(r"\D", "", code)

        try:
            await client.sign_in(
                phone=phone,
                code=code,
                phone_code_hash=sent.phone_code_hash,
            )
            log.info("Вход по коду успешен")
            print("\n[OK] Авторизация успешна!")
            return True

        except SessionPasswordNeededError:
            await sign_in_2fa(client)
            print("\n[OK] Авторизация успешна!")
            return True

        except PhoneCodeInvalidError:
            log.warning("Неверный код")
            print("[ERROR] Неверный код. Попробуй ещё раз.")

        except PhoneCodeExpiredError:
            log.warning("Код истёк, запрашиваю новый")
            print("[ERROR] Код истёк. Запрашиваю новый...")

            try:
                sent = await client.send_code_request(phone)
                log.info("Новый код, тип=%s", type(sent.type).__name__)
            except FloodWaitError as e:
                log.warning("FloodWait: %s сек", e.seconds)
                print(f"[WAIT] Подожди {e.seconds} секунд.")
                return False

        except Exception:
            log.exception("sign_in упал")
            print("[ERROR] Ошибка входа. Подробности в debug.log")


# =====================================
# USER ID
# =====================================

def get_user_id():
    while True:
        try:
            user_id = int(input("\nID пользователя: "))

            if user_id > 0:
                return user_id

            print("ID должен быть положительным.")

        except ValueError:
            print("Введи числовой ID.")


# =====================================
# USER RESOLVE
# =====================================

async def resolve_user(client, entity, user_id):
    """Возвращает user_id, если Telegram позволит искать его сообщения на сервере,
    иначе None (тогда придётся перебирать весь чат).

    Голый числовой ID Telegram не принимает: нужен access_hash. Он появляется,
    когда аккаунт «увидел» пользователя, например в списке участников чата.
    """
    try:
        await client.get_input_entity(user_id)
        return user_id
    except ValueError:
        pass

    log.info("Пользователя %s нет в кэше, ищу среди участников чата", user_id)
    print("[..] Ищу пользователя в списке участников чата...")

    try:
        async for member in client.iter_participants(entity):
            if member.id == user_id:
                break
    except FloodWaitError:
        raise
    except Exception:
        # скрытый список участников, канал без прав и т.п.
        log.warning("Не удалось получить участников чата", exc_info=True)

    try:
        await client.get_input_entity(user_id)
        return user_id
    except ValueError:
        return None


# =====================================
# PARSER
# =====================================

async def ask_chats(client):
    """Просит ссылки по одной, пока не придёт пустая строка.
    Возвращает список (chat_name, entity)."""
    chats = []
    seen = set()

    print("\nВставляй ссылки на чаты по одной.")
    print("Пустая строка (просто Enter) — закончить ввод.")

    while True:
        n = len(chats) + 1
        link = input(f"\nСсылка на чат #{n} (пусто — готово): ").strip()

        if not link:
            if chats:
                return chats
            print("[ERROR] Нужна хотя бы одна ссылка.")
            continue

        try:
            chat_name = get_chat_name(link)

            if chat_name.lower() in seen:
                print("[!] Этот чат уже добавлен.")
                continue

            log.info("Ищу чат: %s", chat_name)
            entity = await client.get_entity(chat_name)

        except (
            UsernameInvalidError,
            UsernameNotOccupiedError,
            ChannelPrivateError,
        ):
            log.warning("Чат не найден или недоступен: %s", link)
            print("[ERROR] Чат не найден или недоступен.")
            continue

        except FloodWaitError as e:
            log.warning("FloodWait при поиске чата: %s сек", e.seconds)
            print(f"[WAIT] Подожди {e.seconds} секунд.")
            continue

        except ValueError as e:
            print(f"[ERROR] {e}")
            continue

        seen.add(chat_name.lower())
        chats.append((chat_name, entity))
        print(f"[OK] Добавлен: {chat_name}")


async def scan_chat(client, conn, entity, chat_name, user_id, output_file):
    """Собирает сообщения одного пользователя из одного чата.
    Возвращает (проверено, найдено новых, остановка_из_за_FloodWait)."""
    scanned = 0
    found = 0
    flood_stop = False
    chat_id = entity.id

    log.info("Парсинг: чат=%s (id=%s), user_id=%s", chat_name, chat_id, user_id)
    print(f"\n--- Чат: {chat_name} ---")

    last_id = 0  # id последнего просмотренного сообщения (для продолжения после FloodWait)

    try:
        with open(output_file, "a", encoding="utf-8") as file:

            # Серверный поиск: Telegram сам отдаёт только сообщения этого человека.
            # Если пользователя не удалось найти (например, он уже вышел из чата),
            # откатываемся на полный перебор.
            from_user = await resolve_user(client, entity, user_id)

            if from_user:
                log.info("Фильтр на стороне сервера: from_user=%s", user_id)
                print("[OK] Ищу только сообщения этого пользователя (быстро).")
            else:
                log.warning("Пользователь не найден, полный перебор чата")
                print("[!] Не удалось включить фильтр, проверяю все сообщения (медленнее).")

            while True:
                try:
                    async for message in client.iter_messages(
                        entity, from_user=from_user, reverse=True, min_id=last_id
                    ):
                        last_id = message.id
                        scanned += 1

                        if scanned % 500 == 0:
                            print(
                                f"\rПроверено: {scanned} | Найдено новых: {found}",
                                end="",
                                flush=True,
                            )

                        if message.sender_id != user_id:
                            continue

                        if not message.message:
                            continue

                        cursor = conn.execute(
                            """
                            INSERT OR IGNORE INTO processed
                            (user_id, chat_id, message_id)
                            VALUES (?, ?, ?)
                            """,
                            (user_id, chat_id, message.id),
                        )

                        if cursor.rowcount == 0:
                            continue

                        text = " ".join(message.message.split())

                        # Время храним в UTC (а не в часовом поясе телефона):
                        # так график активности и оценка часового пояса не зависят
                        # от настроек устройства.
                        dt = message.date.astimezone(timezone.utc)
                        date = dt.strftime("%d.%m.%Y %H:%M")

                        file.write(f"{text} ({date}) (группа: {chat_name})\n")
                        file.flush()

                        # Коммит после каждой записи: Android может убить Termux в любой
                        # момент, и тогда при перезапуске в файле не будет дублей.
                        conn.commit()

                        found += 1

                    break  # дошли до конца чата

                except FloodWaitError as e:
                    conn.commit()

                    if e.seconds > MAX_FLOOD_WAIT:
                        log.warning("FloodWait %s сек больше лимита, останавливаюсь", e.seconds)
                        print(f"\n[WAIT] Telegram просит подождать {e.seconds} сек. Это долго.")
                        print("Уже сохранённые сообщения останутся в файле, запусти позже.")
                        flood_stop = True
                        break

                    log.warning("FloodWait при парсинге: %s сек, жду и продолжаю", e.seconds)
                    print(f"\n[WAIT] Telegram ограничил запросы. Жду {e.seconds} сек и продолжаю...")
                    await asyncio.sleep(e.seconds + 1)

    except FloodWaitError as e:
        log.warning("FloodWait при парсинге: %s сек", e.seconds)
        print("\n[WAIT] Telegram ограничил запросы.")
        print(f"Ожидание: {e.seconds} секунд.")
        print("Уже сохранённые сообщения останутся в файле.")
        flood_stop = True

    except Exception:
        # Ошибка в одном чате не должна ломать остальные
        log.exception("Ошибка во время парсинга чата %s", chat_name)
        print(f"\n[ERROR] Чат {chat_name} прерван. Подробности в debug.log")

    finally:
        conn.commit()

    log.info("Чат %s завершён: проверено=%d, найдено=%d", chat_name, scanned, found)
    print(f"\nГотово: проверено {scanned}, найдено новых {found}")

    return scanned, found, flood_stop


async def parse_chat(client, conn):
    chats = await ask_chats(client)
    user_id = get_user_id()

    output_file = DB_DIR / f"{user_id}.txt"

    if not output_file.exists():
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(f"{user_id}\n\n")

    print("\n=== PARSING STARTED ===")
    print(f"Чатов: {len(chats)}")
    print(f"ID пользователя: {user_id}")
    print(f"Результат: {output_file}")
    print("========================")

    total_scanned = 0
    total_found = 0

    for i, (chat_name, entity) in enumerate(chats, start=1):
        print(f"\n[{i}/{len(chats)}]", end="")

        scanned, found, flood_stop = await scan_chat(
            client, conn, entity, chat_name, user_id, output_file
        )

        total_scanned += scanned
        total_found += found

        if flood_stop and i < len(chats):
            print("\n[WAIT] Из-за ограничения Telegram остальные чаты пропущены. Запусти позже.")
            break

    print("\n\n=== PARSING FINISHED ===")
    print(f"Проверено сообщений: {total_scanned}")
    print(f"Найдено новых: {total_found}")
    print(f"Файл: {output_file}")
    print(f"\nГрафик активности: python activity.py {user_id}")
    print(f"AI-анализ:         python analyze.py {user_id}")


# =====================================
# MAIN
# =====================================

async def main():

    if not API_ID or not API_HASH:
        print("[ERROR] Задай переменные окружения TG_API_ID и TG_API_HASH (см. README).")
        return

    client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
    conn = init_database()
    secure_permissions()

    try:
        authorized = await authorize(client)
        secure_permissions()   # файл сессии появляется только после подключения

        if not authorized:
            log.error("Авторизация не удалась")
            return

        while True:
            await parse_chat(client, conn)

            again = input(
                "\nОбработать ещё один чат/пользователя? (y/n): "
            ).strip().lower()

            if again != "y":
                break

    except KeyboardInterrupt:
        print("\n[STOP] Программа остановлена.")

    except Exception:
        log.exception("Необработанная ошибка в main")

    finally:
        conn.close()
        await client.disconnect()
        print("\nСоединение закрыто.")


if __name__ == "__main__":
    asyncio.run(main())

