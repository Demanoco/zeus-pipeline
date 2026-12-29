# Файл: zeus_factory.py
# ВЕРСИЯ: 5.7 "Гефест"
# АРХИТЕКТУРА: Финальная версия с исправлением ошибок S3 (Signature v4),
# Решение проблемы с OCR.

import img2pdf
import shutil
import json
import os
import re
import gc
import shutil
import logging
import tempfile
import time
import uuid
import threading
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from queue import Queue
from datetime import datetime
from dotenv import load_dotenv

# Библиотеки для S3 и веб-сервера
import boto3
from botocore.exceptions import NoCredentialsError
from botocore.config import Config as BotocoreConfig
from flask import Flask, request, render_template_string, jsonify, session, redirect, send_from_directory
from waitress import serve

# Библиотеки для обработки изображений и Selenium
from PIL import Image
from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager
from selenium.common.exceptions import TimeoutException

# --- ЗАГРУЗКА ПЕРЕМЕННЫХ ОКРУЖЕНИЯ ---
# Загружаем переменные из файла .env для удобства разработки
load_dotenv()

# --- ОПРЕДЕЛЕНИЕ АБСОЛЮТНЫХ ПУТЕЙ ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_FOLDER = os.path.join(BASE_DIR, 'downloads')
COMPLETED_BOOKS_FILE = os.path.join(BASE_DIR, "completed_books.json")
PENDING_TASKS_FILE = os.path.join(BASE_DIR, "pending_tasks.json")
RAMDISK_PATH = "/mnt/ramdisk"

# Страниц за один заход: и тянем из браузера, и конвертируем чанками.
# Раньше вся книга (600+ страниц) висела в памяти целиком и на 2 ГБ сервера
# процесс убивал OOM-killer.
CHUNK_SIZE = 40
# Сколько раз повторять задачу после падения сервиса, прежде чем сдаться.
MAX_TASK_ATTEMPTS = 2

# --- ОЦЕНКА ВРЕМЕНИ (для колонки «Примерное время») ---
# Секунд на страницу по замерам на этом сервере (150 DPI, 2 ядра). Нужны, чтобы
# показать оценку ещё до того, как фаза началась, а не только во время неё.
EST_SEC_PER_PAGE_CONVERT = 0.35
EST_SEC_PER_PAGE_OCR = 0.55
EST_OVERHEAD_SEC = 30          # авторизация, сборка PDF, загрузка в S3

# ocrmypdf распаковывает страницы во временный каталог и пишет рядом итоговый
# PDF. По замерам на книгах 220 МБ: вход 220 МБ + распаковка 620 МБ + результат
# 220 МБ ≈ 1.1 ГБ, то есть примерно пятикратный объём книги. Порог нужен, чтобы
# не запускать OCR, который всё равно упадёт в конце (код 15, ENOSPC), потратив
# 5 минут и добив раздел до нуля.
OCR_DISK_FACTOR = 5.0
OCR_DISK_MIN_FREE_MB = 250     # плюс запас на соседние сервисы

# ocrmypdf рисует прогресс через rich, а rich в неинтерактивный поток ничего не
# пишет. Зато с -v 1 он печатает строку на страницу, и строка начинается с её
# номера, выровненного до 5 знаков («    12 Rasterize with png16m...») — из
# этого и считаем прогресс OCR.
OCR_PAGE_RE = re.compile(r'^(?P<pad>\s*)(?P<page>\d{1,5})[ \t]')
OCR_PAGE_PREFIX_WIDTH = 5

# Пытаемся найти ocrmypdf в системе, если нет — берем из venv

OCRMYPDF_PATH = shutil.which("ocrmypdf") or os.path.join(BASE_DIR, 'venv/bin/ocrmypdf')


# --- ГЛОБАЛЬНЫЕ КОМПОНЕНТЫ СИСТЕМЫ ---
app = Flask(__name__)
app.secret_key = os.urandom(24)

# --- НАСТРОЙКИ S3 ---
# Улучшено: добавлено .strip() для защиты от случайных пробелов в .env
S3_CONFIG = {
    "endpoint_url": os.getenv("S3_ENDPOINT", "").strip(),
    "aws_access_key_id": os.getenv("S3_ACCESS_KEY", "").strip(),
    "aws_secret_access_key": os.getenv("S3_SECRET_KEY", "").strip(),
    "region_name": os.getenv("S3_REGION", "us-east-1").strip(),
    "bucket_name": os.getenv("S3_BUCKET", "").strip()
}

task_queue = Queue()
tasks_status = {}
# Очередь дублируется на диск: если сервис упадёт (OOM-killer и т.п.),
# незавершённые задачи вернутся в работу после перезапуска, а не пропадут.
pending_tasks = []
pending_lock = threading.Lock()

# --- НАСТРОЙКИ ПО УМОЛЧАНИЮ ---
DEFAULT_LOGIN = os.getenv("SOURCE_LOGIN", "")
DEFAULT_PASSWORD = os.getenv("SOURCE_PASSWORD", "")

# --- ИНИЦИАЛИЗАЦИЯ И УПРАВЛЕНИЕ СОСТОЯНИЕМ ---
if not os.path.exists(DOWNLOAD_FOLDER):
    os.makedirs(DOWNLOAD_FOLDER)

def cleanup_worker():
    """Раз в час проверяет все задачи и удаляет те, что завершились более часа назад."""
    while True:
        time.sleep(3600)
        logging.info("Запуск фоновой очистки старых задач...")
        # Заодно подчищаем /tmp: упавший Chrome оставляет профиль на 200 МБ, а
        # упавший ocrmypdf — рабочий каталог такого же размера. Без этого диск
        # (14 ГБ) заполняется за считанные дни и OCR начинает падать.
        cleanup_orphan_temp_dirs(max_age_hours=2)
        now = time.time()
        sessions_to_delete = []
        for session_id, user_tasks in list(tasks_status.items()):
            tasks_to_delete = [
                task_id for task_id, details in user_tasks.items()
                if details.get('status') in ['Завершено', 'Ошибка', 'Уже готово']
                and details.get('start_time') and (now - details.get('start_time') > 3600)
            ]
            for task_id in tasks_to_delete:
                logging.info(f"Удаление старой задачи {task_id} из сессии {session_id}.")
                del user_tasks[task_id]
            if not user_tasks:
                sessions_to_delete.append(session_id)
        for session_id in sessions_to_delete:
            logging.info(f"Удаление пустой сессии {session_id}.")
            del tasks_status[session_id]
        logging.info("Фоновая очистка завершена.")

def normalize_title(title):
    """Приводит название книги к виду, безопасному для URL."""
    if not title: return ""
    cleaned_title = re.sub(r'[^\w\s-]', '', title.lower())
    return re.sub(r'\s+', '_', cleaned_title).strip()

# --- КЛАССИФИКАТОР НАПРАВЛЕНИЙ (2026-09-05) ---
# Правила срабатывают по ключевым словам в названии (в порядке приоритета).
# Каждый элемент: (направление, [ключевые подстроки в lowercase])
DIRECTION_RULES = [
    ("Иностранные языки", ["english", "английск", "англ. яз", "deutsch", "немецк", "french", "французск", "китайск", "chinese", "испанск", "spanish"]),
    ("Программирование", ["программировани", "python", "c++", "языке c", "информатик", "алгоритм", "объектно-ориентированн", "программная инженерия", "программном обеспечении", "веб-приложени", "веб-разработк", "web-", "веб-технолог"]),
    ("Математика", ["математик", "эконометрик", "теория игр", "теории игр", "теория вероятност", "статистик", "линейная алгебра", "математическ", "методы оптимизации"]),
    ("Экономика", ["экономик", "микроэкономик", "макроэкономик", "макро-", "национальная экономика", "институциональн"]),
    ("Финансы и инвестиции", ["финанс", "инвестиц", "банковск", "кредит", "бюджет", "капитал", "страхован", "денежное обращение"]),
    ("Управление персоналом и HR", ["персонал", "человеческими ресурсами", "человеческих ресурсов", "кадров", " hr", "hr "]),
    ("Менеджмент", ["менеджмент", "управлени", "управленческ", "логистик", "складск"]),
    ("Маркетинг и продажи", ["маркетинг", "продаж", "реклам", "коммерц", "торгов", "ритейл"]),
    ("Риски и аналитика", ["риск", "анализ", "аналитик", "прогнозирован", "оценка", "аудит", "контроллинг"]),
    ("Инновации и предпринимательство", ["инновац", "предпринимательств", "стартап", "инноватик", "бизнес-информатик", "бизнес-процесс", "бизнес процесс"]),
    ("Государственное и муниципальное управление", ["государственн", "муниципальн", "органах власти", "политик"]),
    ("Проектная деятельность и исследования", ["проектн", "исследовательск", "научн", "методы организации"]),
]
DIRECTION_OTHER = "Прочее"

def classify_direction(title):
    """Определяет направление книги по названию. Возвращает строку направления."""
    if not title:
        return DIRECTION_OTHER
    low = " " + title.lower() + " "
    for direction, keywords in DIRECTION_RULES:
        for kw in keywords:
            if kw in low:
                return direction
    return DIRECTION_OTHER

DIRECTIONS_ORDER = [r[0] for r in DIRECTION_RULES] + [DIRECTION_OTHER]

def reclassify_unmatched_books():
    """
    Досчитывает направление у книг, лежащих в «Прочее».

    Направление сохраняется в completed_books.json в момент скачивания, поэтому
    книга, скачанная до появления нового правила, оставалась в «Прочее» навсегда
    («Разработка веб-приложений», «Цифровая логистика»). Пересчитываем только
    «Прочее» — уже определённые направления не трогаем.
    """
    changed = 0
    for title, meta in completed_books.items():
        if not isinstance(meta, dict):
            continue
        if meta.get('direction') and meta['direction'] != DIRECTION_OTHER:
            continue
        direction = classify_direction(title)
        if direction != DIRECTION_OTHER:
            meta['direction'] = direction
            changed += 1
    if changed:
        save_completed_books()
        logging.info(f"Уточнены направления у книг: {changed}")
    return changed

def load_completed_books():
    """Загружает словарь готовых книг из JSON-файла."""
    if not os.path.exists(COMPLETED_BOOKS_FILE): return {}
    try:
        with open(COMPLETED_BOOKS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        logging.error(f"Ошибка загрузки {COMPLETED_BOOKS_FILE}. Будет создан новый файл.")
        return {}

def _atomic_write_json(path, payload):
    """Пишет JSON через временный файл + os.replace: обрыв процесса не рвёт файл."""
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def save_completed_books():
    """Сохраняет словарь готовых книг в JSON-файл."""
    try:
        _atomic_write_json(COMPLETED_BOOKS_FILE, completed_books)
    except IOError as e:
        logging.error(f"Не удалось сохранить {COMPLETED_BOOKS_FILE}: {e}")

completed_books = load_completed_books()

# --- ОЧЕРЕДЬ, ПЕРЕЖИВАЮЩАЯ ПЕРЕЗАПУСК ---
def save_pending_tasks():
    try:
        _atomic_write_json(PENDING_TASKS_FILE, pending_tasks)
    except IOError as e:
        logging.error(f"Не удалось сохранить {PENDING_TASKS_FILE}: {e}")

def add_pending_task(session_id, task_id, task_data):
    """Ставит задачу в очередь и сразу фиксирует её на диске."""
    with pending_lock:
        pending_tasks.append({
            'session_id': session_id, 'task_id': task_id,
            'task_data': task_data, 'attempts': 0
        })
        save_pending_tasks()

def finish_pending_task(task_id):
    """Убирает задачу из очереди на диске (вызывается по завершении обработки)."""
    global pending_tasks
    with pending_lock:
        before = len(pending_tasks)
        pending_tasks = [p for p in pending_tasks if p['task_id'] != task_id]
        if len(pending_tasks) != before:
            save_pending_tasks()

def restore_pending_tasks():
    """Возвращает в очередь задачи, не доехавшие из-за падения сервиса."""
    if not os.path.exists(PENDING_TASKS_FILE):
        return 0
    try:
        with open(PENDING_TASKS_FILE, 'r', encoding='utf-8') as f:
            saved = json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        logging.error(f"Не удалось прочитать {PENDING_TASKS_FILE}: {e}")
        return 0

    restored = 0
    for item in saved:
        attempts = int(item.get('attempts', 0))
        session_id = item.get('session_id')
        task_id = item.get('task_id')
        task_data = item.get('task_data') or {}
        if attempts >= MAX_TASK_ATTEMPTS:
            logging.warning(
                f"Задача {task_id} ({task_data.get('url')}) падала {attempts} раза — больше не повторяем."
            )
            continue
        if not session_id or not task_id or not task_data.get('url'):
            continue
        item['attempts'] = attempts + 1
        pending_tasks.append(item)
        tasks_status.setdefault(session_id, {})[task_id] = {
            'status': 'В очереди', 'url': task_data['url'],
            'book_title': task_data.get('book_title') or task_data['url'],
            'restored_after_restart': True
        }
        task_queue.put((session_id, task_id, task_data))
        restored += 1

    save_pending_tasks()
    if restored:
        logging.info(f"После перезапуска возвращено в очередь задач: {restored}")
    return restored

def cleanup_orphan_temp_dirs(max_age_hours=6):
    """
    Убирает временные каталоги, оставшиеся от убитых процессов (в finally не дошли).

    Кроме каталогов задач (urait_*) чистит профили Chrome (их оставляет каждый
    упавший браузер, а весит такой профиль до 200 МБ) и рабочие каталоги
    ocrmypdf. Возрастной порог обязателен: свежие каталоги принадлежат живым
    задачам, трогать их нельзя. На диске 14 ГБ этот мусор упирал раздел в 98%,
    после чего ocrmypdf падал на «No space left on device».
    """
    root = tempfile.gettempdir()
    prefixes = ('urait_', 'org.chromium.Chromium.scoped_dir.', 'ocrmypdf.io.')
    removed = 0
    freed_bytes = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if not name.startswith(prefixes):
            continue
        path = os.path.join(root, name)
        try:
            if not os.path.isdir(path):
                continue
            if (time.time() - os.path.getmtime(path)) <= max_age_hours * 3600:
                continue
            freed_bytes += _dir_size(path)
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    if removed:
        logging.info(f"Очищено осиротевших временных каталогов: {removed} (~{freed_bytes / 1048576:.0f} МБ)")
    return removed

def _dir_size(path):
    """Суммарный размер каталога; ошибки чтения не считаем фатальными."""
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total

def format_duration(seconds):
    """Секунды в человекочитаемый вид: «45 сек», «3 мин 20 сек», «1 ч 5 мин»."""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} сек"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} мин {sec} сек"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин"

def estimate_book_seconds(total_pages):
    """Грубая оценка полного времени обработки книги — показываем её сразу после
    того, как узнали число страниц, ещё до скачивания."""
    return total_pages * (EST_SEC_PER_PAGE_CONVERT + EST_SEC_PER_PAGE_OCR) + EST_OVERHEAD_SEC

def run_ocr_with_progress(command, log_path, task_id, session_tasks, total_pages, pct_from, pct_to):
    """
    Запускает ocrmypdf и показывает ход распознавания.

    Сам ocrmypdf свой прогресс-бар в файл не пишет (rich не рисует в
    неинтерактивный поток), поэтому запускаем его с -v 1 и читаем построчный
    лог: строки начинаются с номера страницы. Максимальный увиденный номер —
    это и есть прогресс; по нему же считаем скорость и остаток времени.

    Возвращает (код возврата, хвост лога для диагностики).
    """
    started = time.time()
    seen_page = 0
    read_pos = 0
    # Фазу помечаем сразу, не дожидаясь первого номера страницы в логе: даже
    # если разбор лога не сработает, пользователь увидит «Распознавание текста»,
    # а не застывшее «Сборка PDF».
    session_tasks[task_id].update({
        'phase': 'Распознавание текста (OCR)', 'percentage': pct_from,
        'progress_text': f"0/{total_pages} стр." if total_pages else '',
        'eta': f"~ {format_duration(total_pages * EST_SEC_PER_PAGE_OCR)}" if total_pages else 'оценка...',
    })
    log_file = open(log_path, 'w', encoding='utf-8', errors='replace')
    try:
        proc = subprocess.Popen(command, stdout=log_file, stderr=subprocess.STDOUT)
        while proc.poll() is None:
            time.sleep(2)
            chunk = ''
            try:
                # Читаем тем же путём, но отдельным дескриптором: у нашего
                # файлового объекта общий с ребёнком указатель, читать через
                # него нельзя.
                with open(log_path, 'r', encoding='utf-8', errors='replace') as reader:
                    reader.seek(read_pos)
                    chunk = reader.read()
                    read_pos = reader.tell()
            except OSError:
                chunk = ''
            if chunk:
                for line in chunk.splitlines():
                    match = OCR_PAGE_RE.match(line)
                    if not match:
                        continue
                    # Префикс страницы всегда занимает ровно 5 знаков — так
                    # отсекаются строки-продолжения вывода gs, начинающиеся с числа.
                    if len(match.group('pad')) + len(match.group('page')) != OCR_PAGE_PREFIX_WIDTH:
                        continue
                    page_no = int(match.group('page'))
                    if total_pages and page_no > total_pages:
                        continue
                    if page_no > seen_page:
                        seen_page = page_no
            if seen_page and total_pages:
                elapsed = time.time() - started
                sec_per_page = elapsed / seen_page
                eta_seconds = int((total_pages - seen_page) * sec_per_page)
                session_tasks[task_id].update({
                    'phase': 'Распознавание текста (OCR)',
                    'percentage': pct_from + int((pct_to - pct_from) * seen_page / total_pages),
                    'progress_text': f"{seen_page}/{total_pages} стр.",
                    'eta': f"~ {format_duration(eta_seconds)}" if eta_seconds > 0 else "Завершение...",
                })
        return_code = proc.returncode
    finally:
        log_file.close()

    tail = ''
    try:
        with open(log_path, 'r', encoding='utf-8', errors='replace') as reader:
            reader.seek(max(0, os.path.getsize(log_path) - 4000))
            tail = reader.read()
    except OSError:
        pass
    return return_code, tail

def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass

def _rmtree_quietly(path):
    """Удаляет временный каталог и пишет в лог, если не получилось: молча
    оставленный каталог на 300 МБ — это потом упавший OCR на следующей книге."""
    if not path or not os.path.exists(path):
        return
    try:
        shutil.rmtree(path)
    except OSError as e:
        logging.warning(f"Не удалось удалить временный каталог {path}: {e}")

# --- ФУНКЦИИ ДЛЯ РАБОТЫ С S3 ---

def get_s3_client():
    """Централизованная функция для создания клиента S3 с правильными настройками."""
    # Zeus S3 Fix (2026-09-04): botocore >= 1.36 по умолчанию (when_supported)
    # добавляет x-amz-checksum-crc32 / aws-chunked, Beget S3 это ломает —
    # XAmzContentSHA256Mismatch на каждом PutObject. when_required убирает
    # контрольные суммы из запроса; presigned URL проверены, работают.
    botocore_config = BotocoreConfig(
        signature_version='s3v4',
        request_checksum_calculation='when_required',
        response_checksum_validation='when_required'
    )
    session = boto3.session.Session()
    return session.client('s3',
        endpoint_url=S3_CONFIG["endpoint_url"],
        aws_access_key_id=S3_CONFIG["aws_access_key_id"],
        aws_secret_access_key=S3_CONFIG["aws_secret_access_key"],
        region_name=S3_CONFIG["region_name"],
        config=botocore_config)

def upload_private_book_to_s3(local_filepath, s3_key):
    try:
        s3_client = get_s3_client()
        logging.info(f"Попытка загрузки файла {local_filepath} в S3 как {s3_key}")
        
        # Проверяем существование файла
        if not os.path.exists(local_filepath):
            logging.error(f"Файл {local_filepath} не найден!")
            return False
            
        file_size = os.path.getsize(local_filepath)
        logging.info(f"Размер файла: {file_size} байт")
        
        with open(local_filepath, 'rb') as f:
            s3_client.put_object(
                Bucket=S3_CONFIG["bucket_name"], 
                Key=s3_key, 
                Body=f, 
                ContentType='application/pdf'
            )
        logging.info(f"Файл '{s3_key}' успешно загружен в S3.")
        return True
    except Exception as e:
        logging.error(f"Детали ошибки S3: {type(e).__name__}: {e}", exc_info=True)
        return False


def generate_presigned_url(s3_key, expiration=300):
    """Генерирует временную подписанную ссылку для скачивания."""
    try:
        s3_client = get_s3_client()
        
        # Получаем имя файла из ключа S3 для использования в заголовке
        download_filename = os.path.basename(s3_key)
        
        # ВОЗВРАЩАЕМ ResponseContentDisposition, чтобы форсировать скачивание
        response = s3_client.generate_presigned_url('get_object',
            Params={
                'Bucket': S3_CONFIG["bucket_name"], 
                'Key': s3_key,
                'ResponseContentDisposition': f'attachment; filename="{download_filename}"'
            },
            ExpiresIn=expiration)
        return response
    except Exception as e:
        logging.error(f"Не удалось сгенерировать временную ссылку для {s3_key}: {e}", exc_info=True)
        return None


# --- HTML ШАБЛОН "ГЕФЕСТ" ---
# (HTML-код остается без изменений, так как он функционален)
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <title>Проект "Олимп" v5.6 "Гефест"</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; background-color: #121212; color: #e0e0e0; margin: 0; padding: 2rem; }
        .container { margin: auto; width: 100%; max-width: 900px; }
        h1 { color: #bb86fc; text-align: center; }
        .form-box, .queue-box { background-color: #1e1e1e; border: 1px solid #333; border-radius: 12px; padding: 2rem; margin-bottom: 2rem; }
        textarea, input, select, button { width: 100%; padding: 0.75rem; margin-bottom: 1rem; border-radius: 6px; border: 1px solid #444; background-color: #2c2c2c; color: #e0e0e0; box-sizing: border-box; font-size: 1rem; }
        button { background: linear-gradient(90deg, #6200ee, #bb86fc); color: white; cursor: pointer; font-weight: bold; border: none; }
        table { width: 100%; border-collapse: collapse; margin-top: 1rem; }
        th, td { padding: 0.75rem; text-align: left; border-bottom: 1px solid #333; }
        th { color: #bb86fc; }
        .progress-bar { width: 100%; background-color: #444; border-radius: 4px; overflow: hidden; margin-top: 5px;}
        .progress-bar-inner { height: 10px; width: 0%; background-color: #03dac6; transition: width 0.5s ease-in-out; }
        a { color: #03dac6; text-decoration: none; }
        a:hover { text-decoration: underline; }
        .error-message { color: #cf6679; }
        .task-note { color: #ffb74d; font-size: 0.85rem; margin-top: 0.25rem; }
        .controls { display: flex; gap: 1rem; margin-bottom: 1rem; flex-wrap: wrap; }
        .controls select, .controls input { flex: 1; min-width: 200px; margin-bottom: 0; }
        .direction-group { margin-bottom: 1.5rem; }
        .direction-group h3 { color: #03dac6; border-bottom: 1px solid #333; padding-bottom: 0.5rem; margin-bottom: 0.5rem; }
        .direction-group h3 .dir-count { color: #888; font-weight: normal; font-size: 0.85em; margin-left: 0.5rem; }
        .book-row { display: flex; justify-content: space-between; align-items: center; padding: 0.5rem 0; border-bottom: 1px solid #2a2a2a; gap: 1rem; }
        .book-row:hover { background-color: #1a1a1a; }
        .book-title { word-break: break-all; flex: 1; }
        .book-link { white-space: nowrap; }
        .direction-tag { display: inline-block; background-color: #2c2c2c; border: 1px solid #444; color: #03dac6; border-radius: 4px; padding: 0.15rem 0.5rem; font-size: 0.8rem; margin-right: 0.5rem; }
        .book-date { display: inline-block; color: #888; font-size: 0.8rem; margin-left: 0.5rem; white-space: nowrap; }
        .form-note { margin-top: 0.75rem; font-size: 0.9rem; }
        .form-note.ok { color: #03dac6; }
        .form-note.warn { color: #cf6679; }
        .none-found { color: #888; padding: 1rem 0; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Проект "Олимп" v5.6 "Гефест"</h1>
        <div class="form-box">
            <form id="addTasksForm">
                <label for="book_urls">URL Книг (каждый с новой строки):</label>
                <textarea id="book_urls" name="book_urls" rows="5" required placeholder="Можно вставлять ссылки вида /book/ и /viewer/"></textarea>
                <label for="login">Логин (оставьте пустым для исп. по умолч.):</label>
                <input type="text" id="login" name="login" placeholder="Используется логин по умолчанию">
                <label for="password">Пароль:</label>
                <input type="password" id="password" name="password" placeholder="••••••••">
                <label for="dpi">Качество (влияет на размер файла):</label>
                <select id="dpi" name="dpi">
                    <option value="300">Максимальное (300 DPI)</option>
                    <option value="200">Высокое (200 DPI)</option>
                    <option value="150" selected>Сбалансированное (150 DPI)</option>
                    <option value="120">Экономное (120 DPI)</option>
                </select>
                <button type="submit">Добавить в очередь</button>
            </form>
            <div id="addTasksResult" class="form-note"></div>
        </div>
        <div class="queue-box">
            <h2>Ваша Очередь Задач</h2>
            <table id="tasksTable">
                <thead><tr><th>Книга</th><th>Статус</th><th>Прогресс</th><th>Время</th></tr></thead>
                <tbody></tbody>
            </table>
        </div>
        <div class="queue-box">
            <h2>Общая Очередь Фабрики (активные задачи)</h2>
            <table id="allTasksTable">
                <thead><tr><th>Книга</th><th>Статус</th><th>Прогресс</th></tr></thead>
                <tbody></tbody>
            </table>
        </div>
        <div class="queue-box">
            <h2>Готовые Книги (доступны всем) — <span id="completedCount">0</span></h2>
            <div class="controls">
                <select id="directionFilter" onchange="applyCompletedFilter()">
                    <option value="">Все направления</option>
                </select>
                <select id="completedSort" onchange="applyCompletedFilter()">
                    <option value="direction">Сортировка: по направлению</option>
                    <option value="date-desc">Дата скачивания: сначала новые</option>
                    <option value="date-asc">Дата скачивания: сначала старые</option>
                    <option value="title-asc">Название: А → Я</option>
                    <option value="title-desc">Название: Я → А</option>
                </select>
                <input type="text" id="completedSearch" placeholder="🔍 Поиск по названию книги..." oninput="applyCompletedFilter()">
            </div>
            <div id="completedBooksContainer"></div>
        </div>
    </div>
    <script>
        const form = document.getElementById('addTasksForm');
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const urls = document.getElementById('book_urls').value.split('\\n').filter(url => url.trim() !== '');
            const data = {
                urls: urls,
                login: document.getElementById('login').value,
                password: document.getElementById('password').value,
                dpi: parseInt(document.getElementById('dpi').value)
            };
            const resp = await fetch('/add_tasks', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data)
            });
            const result = await resp.json();
            const note = document.getElementById('addTasksResult');
            let msg = `Поставлено в очередь: ${result.added}`;
            if (result.already_done) msg += `, уже готово: ${result.already_done}`;
            if (result.failed) msg += `, с ошибкой: ${result.failed}`;
            note.textContent = msg;
            note.className = result.failed ? 'form-note warn' : 'form-note ok';
            document.getElementById('book_urls').value = '';
            updateQueue();
        });

        function updateQueue() {
            fetch('/get_status').then(res => res.json()).then(data => {
                const tbody = document.querySelector('#tasksTable tbody');
                tbody.innerHTML = '';
                for (const taskId in data) {
                    const task = data[taskId];
                    const row = document.createElement('tr');
                    let progressHtml = '---';
                    if (task.status === 'В работе') {
                        progressHtml = `
                            <div>${task.phase || ''} (${task.progress_text || '0/0'})</div>
                            <div class="progress-bar"><div class="progress-bar-inner" style="width:${task.percentage || 0}%"></div></div>
                        `;
                    } else if (task.status === 'Завершено') {
                        progressHtml = `<a href="${task.pdf_path}" target="_blank">Скачать (ссылка на 5 мин)</a>`;
                    } else if (task.status === 'Уже готово') {
                        progressHtml = `<a href="/request_download/${task.normalized_title}" target="_blank">Получить новую ссылку</a>`;
                    } else if (task.status === 'Ошибка') {
                        progressHtml = `<div class="error-message">Ошибка: ${task.phase || 'Неизвестная проблема'}</div>`;
                    }
                    const noteHtml = task.note ? `<div class="task-note">⚠ ${escapeHtml(task.note)}</div>` : '';
                    row.innerHTML = `
                        <td style="word-break: break-all;">${task.book_title || task.url}</td>
                        <td>${task.status}</td>
                        <td>${progressHtml}${noteHtml}</td>
                        <td>${task.eta || '---'}</td>
                    `;
                    tbody.appendChild(row);
                }
            });
        }
        setInterval(updateQueue, 2000);
        updateQueue();

        function updateAllTasks() {
            fetch('/get_all_tasks').then(res => res.json()).then(data => {
                const tbody = document.querySelector('#allTasksTable tbody');
                tbody.innerHTML = '';
                data.forEach(task => {
                    const row = document.createElement('tr');
                    let progressHtml = '---';
                    if (task.status === 'В работе') {
                        progressHtml = `
                            <div>${task.phase || ''} (${task.progress_text || '0/0'})</div>
                            <div class="progress-bar"><div class="progress-bar-inner" style="width:${task.percentage || 0}%"></div></div>
                        `;
                    }
                    const noteHtml = task.note ? `<div class="task-note">⚠ ${escapeHtml(task.note)}</div>` : '';
                    row.innerHTML = `
                        <td style="word-break: break-all;">${task.book_title || task.url}</td>
                        <td>${task.status}</td>
                        <td>${progressHtml}${noteHtml}</td>
                    `;
                    tbody.appendChild(row);
                });
            });
        }
        setInterval(updateAllTasks, 2000);
        updateAllTasks();

        let completedBooksData = {};

        function escapeHtml(text) {
            const div = document.createElement('div');
            div.textContent = text == null ? '' : String(text);
            return div.innerHTML;
        }

        function updateCompletedBooks() {
            fetch('/get_completed_books').then(res => res.json()).then(data => {
                completedBooksData = data;
                populateDirectionFilter(data);
                renderCompletedBooks();
            });
        }

        function populateDirectionFilter(data) {
            const sel = document.getElementById('directionFilter');
            const current = sel.value;
            const dirs = [];
            for (const title in data) {
                const d = data[title].direction || 'Прочее';
                if (!dirs.includes(d)) dirs.push(d);
            }
            sel.innerHTML = '<option value="">Все направления</option>' +
                dirs.map(d => `<option value="${escapeHtml(d)}">${escapeHtml(d)}</option>`).join('');
            if (dirs.includes(current)) sel.value = current;
        }

        function applyCompletedFilter() {
            renderCompletedBooks();
        }

        function renderCompletedBooks() {
            const container = document.getElementById('completedBooksContainer');
            const dirFilter = document.getElementById('directionFilter').value;
            const sortMode = document.getElementById('completedSort').value;
            const query = document.getElementById('completedSearch').value.trim().toLowerCase();

            const items = [];
            for (const title in completedBooksData) {
                const meta = completedBooksData[title];
                const direction = meta.direction || 'Прочее';
                if (dirFilter && direction !== dirFilter) continue;
                if (query && !title.toLowerCase().includes(query)) continue;
                items.push({
                    title: title, normalized: meta.normalized, direction: direction,
                    downloadedAt: meta.downloaded_at || null,
                    downloadedAtText: meta.downloaded_at_text || null
                });
            }

            document.getElementById('completedCount').textContent = items.length;

            if (items.length === 0) {
                container.innerHTML = '<div class="none-found">Ничего не найдено</div>';
                return;
            }

            let html = '';
            if (sortMode === 'direction') {
                // Группировка по направлениям (порядок задаёт сервер)
                const groups = {};
                const order = [];
                for (const it of items) {
                    if (!groups[it.direction]) { groups[it.direction] = []; order.push(it.direction); }
                    groups[it.direction].push(it);
                }
                for (const direction of order) {
                    html += `<div class="direction-group"><h3>${escapeHtml(direction)}<span class="dir-count">${groups[direction].length}</span></h3>`;
                    for (const book of groups[direction]) html += bookRowHtml(book);
                    html += `</div>`;
                }
            } else {
                const desc = sortMode.endsWith('-desc');
                if (sortMode.startsWith('date')) {
                    // Книги без даты (старые записи) всегда уезжают в конец
                    items.sort((a, b) => {
                        const av = a.downloadedAt, bv = b.downloadedAt;
                        if (av == null && bv == null) return a.title.localeCompare(b.title, 'ru');
                        if (av == null) return 1;
                        if (bv == null) return -1;
                        return desc ? (bv - av) : (av - bv);
                    });
                } else {
                    items.sort((a, b) => desc ? b.title.localeCompare(a.title, 'ru') : a.title.localeCompare(b.title, 'ru'));
                }
                html += `<div class="direction-group"><h3>Все книги<span class="dir-count">${items.length}</span></h3>`;
                for (const book of items) html += bookRowHtml(book, true, sortMode.startsWith('date'));
                html += `</div>`;
            }
            container.innerHTML = html;
        }

        function bookRowHtml(book, showDirection, showDate) {
            const tag = showDirection ? `<span class="direction-tag">${escapeHtml(book.direction)}</span>` : '';
            const date = (showDate && book.downloadedAtText)
                ? `<span class="book-date" title="Дата скачивания">🕓 ${escapeHtml(book.downloadedAtText)}</span>`
                : '';
            return `
                <div class="book-row">
                    <div class="book-title">${tag}${escapeHtml(book.title)}${date}</div>
                    <div class="book-link"><a href="/request_download/${encodeURIComponent(book.normalized)}" target="_blank">Получить ссылку</a></div>
                </div>`;
        }
        // Обновляем список готовых книг реже, чтобы не нагружать сервер
        setInterval(updateCompletedBooks, 60000);
        updateCompletedBooks();
    </script>
</body>
</html>
"""

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def get_book_title_from_url(url):
    """
    Возвращает название книги по URL страницы просмотра.

    Раньше здесь поднимался отдельный Chrome на КАЖДЫЙ URL прямо внутри
    обработчика /add_tasks. На пачке из 4 книг это давало 4 запуска браузера
    подряд (по 10-20 с каждый) параллельно с уже работающим браузером воркера —
    память кончалась, процесс убивал OOM-killer, а падение внутри цикла
    обрывало обработку остальных ссылок. Название есть в статичном HTML,
    поэтому хватает обычного HTTP-запроса (~0.3 с, без браузера).
    """
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'
        })
        html = urllib.request.urlopen(req, timeout=20).read().decode('utf-8', 'replace')
    except Exception as e:
        logging.warning(f"Не удалось получить название для URL {url}: {e}")
        return None

    match = re.search(r'id="viewer__header__title"[^>]*>(.*?)</', html, re.S)
    if not match:
        match = re.search(r'<title>(.*?)</title>', html, re.S)
    if not match:
        logging.warning(f"Название не найдено в HTML страницы {url}")
        return None

    title = re.sub(r'\s+', ' ', match.group(1)).strip()
    return title or None

# --- ЛОГИКА "ТИТАНА" (РАБОЧИЙ ПОТОК) ---
def zeus_worker():
    while True:
        session_id, task_id, task_data = (None, None, None)
        driver = None
        temp_dir_path = None
        try:
            session_id, task_id, task_data = task_queue.get()
            session_tasks = tasks_status.setdefault(session_id, {})
            session_tasks[task_id].update({'status': 'В работе', 'start_time': time.time()})
            start_time = time.time()
            
            # Используем временную директорию системы для большей надежности
            temp_dir_path = tempfile.mkdtemp(prefix=f"urait_{task_id[:8]}_")

            logging.info(f"Инициализация драйвера для задачи {task_id}...")
            options = Options()
            options.add_argument("--no-sandbox"); options.add_argument("--headless=new"); options.add_argument("--disable-dev-shm-usage")
            options.add_argument("window-size=1920,1080"); options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
            options.add_argument("--disable-blink-features=AutomationControlled"); options.add_experimental_option("excludeSwitches", ["enable-automation"]); options.add_experimental_option('useAutomationExtension', False)
            service = ChromeService(ChromeDriverManager().install())
            driver = webdriver.Chrome(service=service, options=options)
            wait = WebDriverWait(driver, 30)

            session_tasks[task_id].update({'phase': 'Авторизация', 'percentage': 5})
            login_val = task_data['login'] or DEFAULT_LOGIN
            password_val = task_data['password'] or DEFAULT_PASSWORD
            driver.get("https://urait.ru/login")

            # Zeus Auth Fix (2026-09-02): urait.ru заменил placeholder email-поля
            # с «Введите эл. почту» на «Введите логин». Используем стабильный
            # селектор по id + фоллбэк по placeholder, чтобы пережить следующие
            # переименования DOM.
            email_field = next((
                wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, sel)))
                for sel in ()
            ), None) if False else None  # placeholder, чтобы IDE не подсвечивал
            def _find_clickable(locators):
                last = None
                for by, sel in locators:
                    try:
                        return WebDriverWait(driver, 8, ignored_exceptions=[TimeoutException]).until(
                            EC.element_to_be_clickable((by, sel))
                        )
                    except TimeoutException as e:
                        last = e
                raise last

            def _find_present(locators, w):
                """Как _find_clickable, но для presence_of_element_located.
                Возвращает элемент, не падает на первом таймауте — пробует всю цепочку."""
                last = None
                for by, sel in locators:
                    try:
                        return WebDriverWait(driver, 8, ignored_exceptions=[TimeoutException]).until(
                            EC.presence_of_element_located((by, sel))
                        )
                    except TimeoutException as e:
                        last = e
                raise last

            _find_clickable([
                (By.ID, "auth-email"),
                (By.CSS_SELECTOR, "input[autocomplete='email']"),
                (By.CSS_SELECTOR, "input[type='email']"),
                (By.CSS_SELECTOR, "input[placeholder='Введите логин']"),
                (By.CSS_SELECTOR, "input[placeholder='Введите эл. почту']"),
            ]).send_keys(login_val)
            _find_clickable([
                (By.ID, "auth-password"),
                (By.CSS_SELECTOR, "input[type='password']"),
                (By.CSS_SELECTOR, "input[placeholder='Введите пароль']"),
            ]).send_keys(password_val)
            _find_clickable([
                (By.XPATH, "//button[normalize-space()='Войти']"),
                (By.CSS_SELECTOR, "button[aria-label='Войти']"),
            ]).click()
            # После логина — ждём признак вошедшего (id пользователя в шапке или .user_name)
            try:
                WebDriverWait(driver, 30).until(
                    lambda d: d.find_elements(By.CSS_SELECTOR, ".user_name")
                    or d.find_elements(By.CSS_SELECTOR, "header [data-test='user-info']")
                    or d.find_elements(By.CSS_SELECTOR, "a[href*='/cabinet']")
                )
            except TimeoutException:
                # Фоллбэк: проверим, что URL больше не /login
                WebDriverWait(driver, 30).until(
                    lambda d: "/login" not in d.current_url and "войдите" not in d.page_source.lower()
                )
            logging.info("Авторизация прошла успешно.")

            session_tasks[task_id].update({'phase': 'Получение информации', 'percentage': 10})

            # Zeus Viewer Fix (2026-09-02): urait.ru открывает /viewer в новой
            # сессии и куки логина не всегда прилипают к под-домену/пути.
            # 1) Браузер остаётся тем же, что авторизовался — сессия живая.
            # 2) Если страница редиректит на /login, повторяем логин in-place.
            # 3) Для title/страниц — fallback-цепочка селекторов.
            driver.get(task_data['url'])
            if '/login' in driver.current_url or 'войдите' in driver.page_source.lower():
                logging.warning("Viewer редиректнул на /login — повторная авторизация in-place")
                driver.get("https://urait.ru/login")
                _find_clickable([
                    (By.ID, "auth-email"),
                    (By.CSS_SELECTOR, "input[autocomplete='email']"),
                    (By.CSS_SELECTOR, "input[type='email']"),
                ]).send_keys(login_val)
                _find_clickable([
                    (By.ID, "auth-password"),
                    (By.CSS_SELECTOR, "input[type='password']"),
                ]).send_keys(password_val)
                _find_clickable([
                    (By.XPATH, "//button[normalize-space()='Войти']"),
                    (By.CSS_SELECTOR, "button[aria-label='Войти']"),
                ]).click()
                WebDriverWait(driver, 30).until(
                    lambda d: '/login' not in d.current_url
                )
                driver.get(task_data['url'])

            book_title = _find_present([
                (By.CSS_SELECTOR, "a#viewer__header__title"),
                (By.CSS_SELECTOR, ".viewer__header__title__wrapper a"),
                (By.CSS_SELECTOR, "h1"),
                (By.CSS_SELECTOR, "title"),
            ], wait).text.strip()
            if not book_title or book_title.lower() == 'urait.ru':
                og_title = re.search(r'<title[^>]*>(.*?)</title>', driver.page_source, re.DOTALL | re.IGNORECASE)
                if og_title:
                    book_title = og_title.group(1).strip()

            total_pages = 0
            try:
                total_pages_text = _find_present([
                    (By.CSS_SELECTOR, "span[data-bind*='page_total_count']"),
                    (By.CSS_SELECTOR, "span[data-bind*='page_total']"),
                    (By.CSS_SELECTOR, "#viewer__bar__pages-scale input"),
                ], wait).text
                m_pages = re.search(r'\d+', total_pages_text)
                if m_pages:
                    total_pages = int(m_pages.group(0))
            except TimeoutException:
                pass
            # Если span не дал числа — берём значение из инпута cur_page_total
            if total_pages <= 0:
                try:
                    inp = _find_present([
                        (By.CSS_SELECTOR, "input[data-bind*='cur_page_total']"),
                    ], wait)
                    # Knockout пишет значение в DOM-property, не в атрибут —
                    # get_attribute('value') может вернуть пусто. Поэтому читаем через JS.
                    val = driver.execute_script(
                        "return document.querySelector(\"input[data-bind*='cur_page_total']\")?.value || '';"
                    )
                    if val:
                        total_pages = int(re.search(r'\d+', val).group(0))
                except (TimeoutException, ValueError, AttributeError):
                    pass
            if total_pages <= 0:
                raise Exception("Не удалось определить кол-во страниц книги")
            body_class = driver.find_element(By.TAG_NAME, "body").get_attribute("class")
            book_id = re.search(r'content-([\w\-]+)', body_class).group(1)
            session_tasks[task_id]['book_title'] = book_title

            session_tasks[task_id].update({
                'phase': 'Скачивание страниц', 'percentage': 15,
                'progress_text': f"0/{total_pages}",
                'eta': f"всего ~ {format_duration(estimate_book_seconds(total_pages))}"
            })
            urls = [f"https://urait.ru/viewer/page/{book_id}/{i+1}" for i in range(total_pages  )]
            js_script = "const urls = arguments[0]; const callback = arguments[arguments.length - 1]; async function fetchAll(urls) { const promises = urls.map(url => fetch(url).then(res => res.text())); return await Promise.all(promises); } fetchAll(urls).then(callback);"
            driver.set_script_timeout(600)

            # Страницы тянем и конвертируем чанками, а не всей книгой сразу.
            # На 600+ страницах прежний вариант держал в памяти SVG всей книги
            # (плюс столько же в самом Chrome) и на 2 ГБ сервера процесс убивал
            # OOM-killer — вместе с ним пропадали и оставшиеся задачи в очереди.
            max_workers = max(1, min(2, os.cpu_count() or 1))
            png_paths = []
            done_pages = 0
            for chunk_start in range(0, total_pages, CHUNK_SIZE):
                chunk_urls = urls[chunk_start:chunk_start + CHUNK_SIZE]
                chunk_svg = None
                for attempt in (1, 2):
                    try:
                        chunk_svg = driver.execute_async_script(js_script, chunk_urls)
                        break
                    except Exception as e:
                        logging.warning(
                            f"Чанк страниц {chunk_start + 1}-{chunk_start + len(chunk_urls)} "
                            f"не скачался (попытка {attempt}): {e}"
                        )
                        if attempt == 2:
                            raise
                        time.sleep(3)

                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        executor.submit(process_page, (chunk_start + i + 1, svg, temp_dir_path, task_data['dpi']))
                        for i, svg in enumerate(chunk_svg)
                    ]
                    for future in as_completed(futures):
                        done_pages += 1
                        if result_path := future.result(): png_paths.append(result_path)
                        elapsed_time = time.time() - start_time
                        time_per_page = elapsed_time / done_pages if done_pages > 0 else 0
                        # Остаток считаем по факту (своя скорость), а не по средней
                        # оценке: 300 DPI идёт заметно медленнее 150.
                        left_convert = (total_pages - done_pages) * time_per_page if time_per_page > 0 else 0
                        left_ocr = (total_pages - done_pages) * EST_SEC_PER_PAGE_OCR
                        session_tasks[task_id].update({
                            'phase': 'Конвертация страниц',
                            'percentage': 15 + int(35 * done_pages / total_pages),
                            'progress_text': f"{done_pages}/{total_pages}",
                            'eta': f"~ {format_duration(left_convert + left_ocr + EST_OVERHEAD_SEC)}"
                        })
                chunk_svg = None
                gc.collect()

            driver.quit(); driver = None
            png_paths.sort(key=lambda p: int(re.search(r'page_(\d+)', p).group(1)))
            if not png_paths: raise Exception("Не удалось сконвертировать ни одной страницы.")

            base_safe_title = re.sub(r'[^\w\s-]', '', book_title).strip().replace(' ', '_')
            safe_title = base_safe_title[:100]
            temp_pdf_filepath = os.path.join(temp_dir_path, f"{safe_title}_{task_id[:8]}_temp.pdf")
            session_tasks[task_id].update({
                'phase': 'Сборка PDF', 'percentage': 50, 'progress_text': f"{total_pages}/{total_pages}",
                'eta': f"~ {format_duration(total_pages * EST_SEC_PER_PAGE_OCR + EST_OVERHEAD_SEC)}"
            })
            # outputstream — чтобы готовый PDF не собирался целиком в оперативной памяти
            with open(temp_pdf_filepath, "wb") as f:
                img2pdf.convert(png_paths, outputstream=f)

            # Страницы в PNG больше не нужны, а весят они как сама книга. Удаляем
            # ДО OCR: ocrmypdf распаковывает книгу во временный каталог заново,
            # и без этого освобождения места ему не хватало.
            for png_path in png_paths:
                _remove_quietly(png_path)
            png_paths = []
            gc.collect()

            final_pdf_filename = f"{safe_title}_{task_id[:8]}.pdf"
            final_pdf_filepath = os.path.join(DOWNLOAD_FOLDER, final_pdf_filename)

            ocr_note = ''
            ocr_log_path = os.path.join(temp_dir_path, "ocr_verbose.log")
            try:
                logging.info(f"Запуск OCR для: {final_pdf_filename}")
                free_mb = shutil.disk_usage(DOWNLOAD_FOLDER).free / 1048576
                pdf_mb = os.path.getsize(temp_pdf_filepath) / 1048576
                needed_mb = pdf_mb * OCR_DISK_FACTOR + OCR_DISK_MIN_FREE_MB
                if free_mb < needed_mb:
                    # Лучше не начинать: ocrmypdf всё равно упадёт в конце, но
                    # потратит несколько минут и добьёт раздел до нуля.
                    logging.error(
                        f"Мало места для OCR: свободно {free_mb:.0f} МБ, нужно ~{needed_mb:.0f} МБ "
                        f"(книга {pdf_mb:.0f} МБ) — сохраняю без распознавания."
                    )
                    shutil.copy(temp_pdf_filepath, final_pdf_filepath)
                    ocr_note = f"Мало места на диске (свободно {free_mb:.0f} МБ) — PDF сохранён без текстового слоя"
                else:
                    command = [
                        OCRMYPDF_PATH,
                        '-l', 'rus+eng',         # Русский и английский языки
                        '--jobs', '2',           # 2 процесса: на сервере 2 ядра
                        '--force-ocr',           # Принудительно распознать изображения
                        '-v', '1',               # построчный лог с номером страницы — из него берём прогресс
                        temp_pdf_filepath,
                        final_pdf_filepath
                    ]
                    return_code, ocr_tail = run_ocr_with_progress(
                        command, ocr_log_path, task_id, session_tasks, total_pages,
                        pct_from=50, pct_to=95
                    )
                    if return_code == 0:
                        logging.info(f"OCR успешно завершен для {task_id}.")
                    else:
                        # stdout и stderr у ocrmypdf слиты в один лог: раньше
                        # смотрели только stderr, а traceback rich печатает в
                        # stdout — из-за этого причина падения не была видна.
                        logging.error(f"Ошибка OCR (код {return_code}). Хвост лога:\n{ocr_tail}")
                        logging.warning("Копируем файл без распознавания.")
                        shutil.copy(temp_pdf_filepath, final_pdf_filepath)
                        if 'No space left on device' in ocr_tail:
                            ocr_note = "На сервере кончилось место — PDF сохранён без текстового слоя"
                        else:
                            ocr_note = f"Сбой распознавания (код {return_code}) — PDF сохранён без текстового слоя"
            except Exception as e:
                logging.error(f"Критический сбой вызова ocrmypdf: {e}", exc_info=True)
                shutil.copy(temp_pdf_filepath, final_pdf_filepath)
                ocr_note = f"Сбой распознавания ({e}) — PDF сохранён без текстового слоя"
            finally:
                _remove_quietly(ocr_log_path)
                # Временный PDF (вход OCR) держал ещё один объём книги на диске
                _remove_quietly(temp_pdf_filepath)

            session_tasks[task_id].update({
                'phase': 'Загрузка в облако', 'percentage': 97,
                'progress_text': '', 'eta': 'меньше минуты', 'note': ocr_note
            })
            s3_key = f"download/{final_pdf_filename}"
            upload_success = upload_private_book_to_s3(final_pdf_filepath, s3_key)
            
            if upload_success:
                try:
                    os.remove(final_pdf_filepath)
                    logging.info(f"Локальный файл {final_pdf_filepath} удален.")
                except OSError as e:
                    logging.warning(f"Не удалось удалить локальный файл {final_pdf_filepath}: {e}")
                
                normalized_book_title = normalize_title(book_title)
                completed_books[book_title] = {'key': s3_key, 'normalized': normalized_book_title,
                                               'direction': classify_direction(book_title),
                                               'downloaded_at': time.time()}
                save_completed_books()
                
                temp_url = generate_presigned_url(s3_key)
                session_tasks[task_id].update({
                    'status': 'Завершено', 'phase': 'Готово', 'percentage': 100, 
                    'pdf_path': temp_url if temp_url else "Ошибка генерации ссылки", 'eta': '',
                    'note': ocr_note
                })
            else:
                logging.error(f"Загрузка в S3 не удалась. Книга будет доступна локально.")
                local_url = f'/local_download/{final_pdf_filename}'
                normalized_book_title = normalize_title(book_title)
                completed_books[book_title] = {'key': local_url, 'normalized': normalized_book_title,
                                               'is_local': True, 'direction': classify_direction(book_title),
                                               'downloaded_at': time.time()}
                save_completed_books()
                session_tasks[task_id].update({'status': 'Ошибка', 'phase': 'Сбой загрузки в S3'})

        except Exception as e:
            logging.critical(f"Критическая ошибка в 'Титан' для задачи {task_id}: {e}", exc_info=True)
            if session_id and task_id and session_id in tasks_status and task_id in tasks_status[session_id]:
                tasks_status[session_id][task_id].update({'status': 'Ошибка', 'phase': 'Критический сбой'})
        finally:
            if driver: driver.quit()
            _rmtree_quietly(temp_dir_path)
            task_queue.task_done()
            if task_id: finish_pending_task(task_id)

# --- Эндпоинты Flask ---
@app.route('/')
def index():
    if 'session_id' not in session: session['session_id'] = str(uuid.uuid4())
    return render_template_string(HTML_TEMPLATE)

@app.route('/request_download/<normalized_book_title>')
def request_download(normalized_book_title):
    s3_key = None
    is_local = False
    for title, data in completed_books.items():
        if isinstance(data, dict) and data.get('normalized') == normalized_book_title:
            s3_key = data.get('key')
            is_local = data.get('is_local', False)
            break
    
    if not s3_key:
        return "Книга не найдена", 404
    
    if is_local:
        # Если файл локальный, перенаправляем на локальное скачивание
        return redirect(s3_key)

    presigned_url = generate_presigned_url(s3_key, expiration=300)

    if presigned_url:
        logging.info(f"Сгенерирована временная ссылка для '{normalized_book_title}'")
        return redirect(presigned_url)
    else:
        return "Не удалось создать ссылку для скачивания", 500

@app.route('/local_download/<path:filename>')
def local_download(filename):
    return send_from_directory(DOWNLOAD_FOLDER, filename, as_attachment=True)

@app.route('/add_tasks', methods=['POST'])
def add_tasks():
    if 'session_id' not in session: session['session_id'] = str(uuid.uuid4())
    session_id = session['session_id']
    session_tasks = tasks_status.setdefault(session_id, {})
    data = request.json or {}
    urls_added = 0
    results = []

    normalized_completed = {item['normalized'] for item in completed_books.values()
                            if isinstance(item, dict) and 'normalized' in item}

    for url in data.get('urls', []):
        # Каждая ссылка обрабатывается независимо: раньше одно исключение
        # внутри цикла обрывало всю пачку, и из 4 книг ставилась только первая.
        try:
            clean_url = (url or '').strip()
            if not clean_url:
                continue
            # Ссылку часто копируют прямо из читалки, вместе с якорем #page/12
            clean_url = clean_url.split('#', 1)[0]
            corrected_url = clean_url.replace("/book/", "/viewer/", 1) if "/book/" in clean_url else clean_url
            task_id = str(uuid.uuid4())
            raw_title = get_book_title_from_url(corrected_url)

            if raw_title:
                normalized_new_title = normalize_title(raw_title)
                if normalized_new_title in normalized_completed:
                    session_tasks[task_id] = {
                        'status': 'Уже готово', 'url': corrected_url,
                        'book_title': raw_title, 'normalized_title': normalized_new_title
                    }
                    logging.info(f"Книга '{raw_title}' уже существует. Пользователь может сгенерировать ссылку.")
                    results.append({'url': corrected_url, 'result': 'already_done', 'title': raw_title})
                    continue

            task_data = {'url': corrected_url, 'login': data.get('login'), 'password': data.get('password'),
                         'dpi': data.get('dpi'), 'book_title': raw_title or corrected_url}
            session_tasks[task_id] = {'status': 'В очереди', 'url': corrected_url,
                                      'book_title': raw_title or corrected_url}
            add_pending_task(session_id, task_id, task_data)
            task_queue.put((session_id, task_id, task_data))
            urls_added += 1
            results.append({'url': corrected_url, 'result': 'queued', 'title': raw_title or corrected_url})
        except Exception as e:
            logging.error(f"Не удалось поставить в очередь {url}: {e}", exc_info=True)
            results.append({'url': url, 'result': 'error', 'error': str(e)})

    skipped = [r for r in results if r['result'] == 'already_done']
    failed = [r for r in results if r['result'] == 'error']
    return jsonify({
        "status": "ok",
        "added": urls_added,
        "already_done": len(skipped),
        "failed": len(failed),
        "results": results,
    })

@app.route('/get_status')
def get_status():
    if 'session_id' not in session: return jsonify({})
    return jsonify(tasks_status.get(session['session_id'], {}))

@app.route('/get_completed_books')
def get_completed_books():
    """
    Отправляет на фронтенд словарь в формате
    { "Название книги": {"normalized": "...", "direction": "...", "downloaded_at": <unix ts|null>} }.
    Книги отсортированы по направлению (в порядке DIRECTIONS_ORDER), затем по названию.
    """
    books_for_frontend = {}
    for title, data in completed_books.items():
        # Проверяем, что у записи есть ключ 'normalized' (т.е. это новый формат)
        if isinstance(data, dict) and 'normalized' in data:
            direction = data.get('direction') or classify_direction(title)
            downloaded_at = data.get('downloaded_at')
            books_for_frontend[title] = {
                'normalized': data['normalized'],
                'direction': direction,
                'downloaded_at': downloaded_at,
                'downloaded_at_text': (datetime.fromtimestamp(downloaded_at).strftime('%d.%m.%Y %H:%M')
                                       if isinstance(downloaded_at, (int, float)) else None),
            }

    def sort_key(item):
        title, meta = item
        direction = meta['direction']
        dir_index = DIRECTIONS_ORDER.index(direction) if direction in DIRECTIONS_ORDER else len(DIRECTIONS_ORDER)
        return (dir_index, title.lower())
    books_for_frontend = dict(sorted(books_for_frontend.items(), key=sort_key))
    return jsonify(books_for_frontend)

@app.route('/get_all_tasks')
def get_all_tasks():
    all_tasks = []
    for user_tasks in tasks_status.values():
        for task_id, details in user_tasks.items():
            if details.get('status') not in ['Завершено', 'Уже готово', 'Ошибка']:
                task_info = details.copy()
                task_info['id'] = task_id
                all_tasks.append(task_info)
    all_tasks.sort(key=lambda x: (x.get('status') != 'В работе', x.get('status') != 'В очереди'))
    return jsonify(all_tasks)

# --- Функции конвертации ---
def process_page(page_data):
    """
    Конвертирует ОДНУ страницу из SVG в PNG с помощью системной утилиты rsvg-convert.

    SVG отдаём утилите на stdin, а не через временный файл: раньше рядом с каждым
    PNG лежал ещё и SVG, и временный каталог книги раздувался почти вдвое —
    на тесном диске (14 ГБ) это и упирало раздел в 98%, после чего ocrmypdf
    падал на «No space left on device» и книга сохранялась без текста.
    """
    page_num, svg_content, temp_dir, dpi = page_data

    if not svg_content or len(svg_content) < 100:
        logging.warning(f"Пропущена пустая или поврежденная страница {page_num}.")
        return None

    png_path = os.path.join(temp_dir, f"page_{page_num}.png")

    try:
        command = [
            'rsvg-convert',
            '--dpi-x', str(dpi),
            '--dpi-y', str(dpi),
            '--background-color=white', # Добавляем белый фон для удаления прозрачности
            '-f', 'png',
            '-o', png_path,
            '-'                         # входной SVG читаем из stdin
        ]
        subprocess.run(
            command,
            input=svg_content,
            check=True,
            capture_output=True,
            text=True
        )
        return png_path
    except FileNotFoundError:
        logging.critical(
            "'rsvg-convert' не найден в системе! Это основной метод конвертации. "
            "Пожалуйста, установите его: sudo apt-get install librsvg2-bin"
        )
        # Завершаем работу, так как без этой утилиты ничего не будет работать
        raise
    except subprocess.CalledProcessError as e:
        logging.error(
            f"rsvg-convert не удалось обработать страницу {page_num}. "
            f"Ошибка: {e.stderr}"
        )
        return None
    except Exception as e:
        logging.error(f"Непредвиденная ошибка при конвертации страницы {page_num} через rsvg-convert: {e}")
        return None
    except FileNotFoundError:
        logging.critical(
            "'rsvg-convert' не найден в системе! Это основной метод конвертации. "
            "Пожалуйста, установите его: sudo apt-get install librsvg2-bin"
        )
        # Завершаем работу, так как без этой утилиты ничего не будет работать
        raise
    except subprocess.CalledProcessError as e:
        logging.error(
            f"rsvg-convert не удалось обработать страницу {page_num}. "
            f"Ошибка: {e.stderr}"
        )
        return None
    except Exception as e:
        logging.error(f"Непредвиденная ошибка при конвертации страницы {page_num} через rsvg-convert: {e}")
        return None


if __name__ == '__main__':
    # Настройка логирования для вывода информативных сообщений
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

    try:
        tess_v = subprocess.run(['tesseract', '--version'], capture_output=True, text=True)
        logging.info(f"OCR готов к работе: {tess_v.stdout.splitlines()[0]}")
    except FileNotFoundError:
        logging.error("ВНИМАНИЕ: Tesseract не найден в системе! OCR работать не будет.")
    
    # Проверка наличия ключей S3 при старте
    if not S3_CONFIG["aws_access_key_id"] or not S3_CONFIG["aws_secret_access_key"]:
        logging.critical("КРИТИЧЕСКАЯ ОШИБКА: Ключи S3_ACCESS_KEY и S3_SECRET_KEY не найдены.")
        logging.critical("Пожалуйста, создайте файл .env или установите переменные окружения.")
        exit(1) # Завершаем работу, если ключей нет

    # Запуск фоновых потоков
    import botocore as _botocore
    logging.info(f"S3 config active: endpoint={S3_CONFIG['endpoint_url']}, bucket={S3_CONFIG['bucket_name']}, "
                 f"signature=s3v4, request_checksum_calculation=when_required, botocore={_botocore.__version__}")

    # Убираем временные каталоги, оставшиеся от убитых процессов.
    # На старте задач ещё нет, поэтому порог можно взять поменьше.
    cleanup_orphan_temp_dirs(max_age_hours=2)
    # Книги, скачанные до появления новых правил, могли остаться в «Прочее»
    reclassify_unmatched_books()
    free_mb = shutil.disk_usage(BASE_DIR).free / 1048576
    logging.info(f"Свободно на диске: {free_mb:.0f} МБ"
                 + (" — ВНИМАНИЕ: для OCR этого мало, книги сохранятся без текстового слоя"
                    if free_mb < 1500 else ""))

    worker_thread = threading.Thread(target=zeus_worker, daemon=True)
    worker_thread.start()

    # Возвращаем в работу задачи, не доехавшие из-за предыдущего падения
    restore_pending_tasks()

    cleanup_thread = threading.Thread(target=cleanup_worker, daemon=True)
    cleanup_thread.start()

    logging.info('--- СИСТЕМА "Олимп" v5.6 "Гефест" ЗАПУЩЕНА. ТИТАН-РАБОЧИЙ В РЕЖИМЕ ОЖИДАНИЯ. ---')

    print("\n===============================================================")
    print("Веб-интерфейс 'Верфь' доступен по адресу:")
    # Укажите ваш реальный IP или домен, если он отличается
    print(f"http://{os.getenv('PUBLIC_HOST', 'localhost')}:{os.getenv('ZEUS_PORT', '5000')}")
    print("===============================================================\n")

    # Запускаем сервер, чтобы он слушал ТОЛЬКО локальные запросы (например, от Nginx)
    serve(app, host='127.0.0.1', port=5000)

