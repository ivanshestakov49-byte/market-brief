import csv
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from journal import Trace, failure
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from analysis import ACTIONS, analyze, read, render

ROOT = Path(__file__).resolve().parent
LIMIT = 100_000
PROMPT = """Ты помогаешь менеджеру магазина. Для каждого товара выбери одно
первоочередное действие из его вариантов. При близком дефиците сначала
проверь поставку, при дорогой рекламе и падении спроса проверь запросы.
Верни только JSON вида {"choices":[["low",0],["ads",1]]}, по одной паре
на товар в исходном порядке. В паре ключ сигнала и индекс действия с нуля."""


def post(url, data, headers=None, timeout=30):
    req = Request(url, json.dumps(data).encode(), {'Content-Type': 'application/json', **(headers or {})})
    with urlopen(req, timeout=timeout) as response:
        return json.load(response)


class GeminiQuotaError(Exception):
    pass


def recommend(signals, log):
    for attempt in (1, 2):
        try:
            return choose(signals, log, attempt)
        except Exception as exc:
            status = getattr(exc, 'code', None)
            if isinstance(exc, HTTPError):
                exc.close()
            log('Ошибка модели', failure(exc), 'error')
            if os.getenv('GEMINI_API_KEY') and status == 429:
                raise GeminiQuotaError('Лимиты обращений в Gemini исчерпаны. Попробуйте позже.') from exc
            if (not os.getenv('GEMINI_API_KEY') or attempt == 2 or
                    (status and status < 500 and status != 408)):
                return None
            log('Повтор Gemini', 'Вторая попытка через секунду', 'warn')
            time.sleep(1)


def choose(signals, log, attempt):
    gemini = os.getenv('GEMINI_API_KEY')
    key = gemini or os.getenv('OPENAI_API_KEY')
    if not key or not signals:
        return None
    items = [dict(facts=reasons, options={k: ACTIONS[k] for k in reasons})
             for _, _, _, reasons in signals[:5]]
    log('Gemini' if gemini else 'OpenAI', f'Попытка {attempt} · товаров {len(items)}')
    payload = json.dumps(items, ensure_ascii=False)
    if gemini:
        response = post(
            'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent',
            {'systemInstruction': {'parts': [{'text': PROMPT}]},
             'contents': [{'role': 'user', 'parts': [{'text': payload}]}],
             'generationConfig': {'responseMimeType': 'application/json'}},
            {'x-goog-api-key': gemini}, 30)
        content = response['candidates'][0]['content']['parts'][0]['text']
    else:
        response = post('https://api.openai.com/v1/chat/completions', {
            'model': os.getenv('OPENAI_MODEL', 'gpt-5.4-mini'),
            'messages': [{'role': 'system', 'content': PROMPT},
                         {'role': 'user', 'content': payload}],
            'response_format': {'type': 'json_object'}, 'store': False,
            'reasoning_effort': 'none', 'max_completion_tokens': 400
        }, {'Authorization': 'Bearer ' + key}, 10)
        usage = response.get('usage', {})
        print('Токены вход/выход', usage.get('prompt_tokens'), usage.get('completion_tokens'))
        content = response['choices'][0]['message']['content']
    log('Ответ модели', 'Проверяем число рекомендаций и допустимость выбора')
    result = json.loads(content)['choices']
    if type(result) is not list or len(result) != len(items):
        raise ValueError
    for item, pair in zip(items, result):
        if type(pair) is not list or len(pair) != 2:
            raise ValueError
        code, index = pair
        if code not in item['options'] or type(index) is not int or not 0 <= index < len(ACTIONS[code]):
            raise ValueError
    return result


def report(raw, log=None):
    log = log or Trace()
    log('Проверка CSV', f'{len(raw)} байт')
    days = read(raw)
    log('Данные проверены', f'Дней {len(days)}, товаров {len(days[max(days)])}')
    header, signals = analyze(days)
    log('Расчёт завершён', f'Требуют внимания {len(signals)}, срочных {sum(not x[0] for x in signals)}')
    choices = recommend(signals, log)
    if not signals:
        log('Нет отклонений', 'Модель не вызывается')
    elif choices:
        log('Выбор проверен', f'Рекомендаций {len(choices)}')
    else:
        log('Резервный режим', 'Действия по правилам', 'warn')
    text = render(header, signals, choices)
    if choices and os.getenv('GEMINI_API_KEY'):
        text += ' (Gemini)'
    return text


def telegram(method, **params):
    return post('https://api.telegram.org/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/' + method, params)['result']


def handle(msg, db, pool=None):
    log = Trace()
    if msg['chat']['type'] != 'private':
        log('Пропуск', 'Групповой чат')
        return
    chat = msg['chat']['id']
    if os.getenv('ALLOWED_CHAT_ID') and str(chat) != os.getenv('ALLOWED_CHAT_ID'):
        log('Пропуск', 'Доступ ограничен')
        return
    cmd = msg.get('text', '')
    doc = msg.get('document', {})
    processing = bool(cmd == '/demo' or doc)
    if doc:
        name = ''.join(c for c in doc.get('file_name', '') if c.isprintable())[:140]
        log('Получен файл', f"{name} · {doc.get('file_size', '?')} байт")
    else:
        log('Команда', cmd if cmd in ('/demo','/last','/start') else 'Инструкция')

    pending = []
    def notice():
        try:
            sent = telegram('sendMessage', chat_id=chat, text='Обрабатываю данные, готовлю сводку…')
            pending.append(sent['message_id'])
            log('Уведомление', 'Обработка дольше 5 секунд')
        except Exception as exc:
            log('Ошибка уведомления', failure(exc), 'error')

    timer = threading.Timer(5, notice) if processing else None
    if timer:
        timer.start()

    def run():
        try:
            if pool:
                with closing(sqlite3.connect(ROOT / 'history.sqlite')) as conn:
                    body = prepare(cmd, doc, chat, conn, log)
            else:
                body = prepare(cmd, doc, chat, db, log)
        except Exception as exc:
            log('Ошибка обработки', failure(exc), 'error')
            body = 'Не удалось обработать запрос. Попробуйте позже.'
        finally:
            if timer:
                timer.cancel()
                timer.join()
        if pending:
            try:
                telegram('editMessageText', chat_id=chat, message_id=pending[0], text=body)
                log('Ответ доставлен', 'Уведомление заменено результатом')
                return
            except Exception as exc:
                log('Ошибка замены', failure(exc), 'warn')
        try:
            telegram('sendMessage', chat_id=chat, text=body)
            log('Ответ доставлен', 'Telegram')
        except Exception as exc:
            log('Ошибка отправки', failure(exc), 'error')
    if pool:
        pool.submit(run)
    else:
        run()


def prepare(cmd, doc, chat, db, log):
    if cmd == '/last':
        row = db.execute('SELECT body FROM reports WHERE chat=? ORDER BY id DESC LIMIT 1', (chat,)).fetchone()
        log('История', 'Найдена сводка' if row else 'Пусто')
        body = row[0] if row else 'Сводок пока нет.'
    elif cmd == '/demo' or doc:
        try:
            if cmd == '/demo':
                log('Пример', 'sample.csv')
                raw = (ROOT / 'sample.csv').read_bytes()
            else:
                if not doc.get('file_name', '').lower().endswith('.csv') or doc.get('file_size', 0) > LIMIT:
                    raise ValueError('Пришлите CSV до 100 КБ.')
                log('Загрузка', 'Запрос файла в Telegram')
                path = telegram('getFile', file_id=doc['file_id'])['file_path']
                with urlopen('https://api.telegram.org/file/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/' + path,
                             timeout=15) as response:
                    raw = response.read(LIMIT+1)
                if len(raw) > LIMIT:
                    raise ValueError('Файл больше 100 КБ.')
            body = report(raw, log)
            with db:
                db.execute('INSERT INTO reports(chat,body) VALUES (?,?)', (chat, body))
            log('Сохранено', 'Сводка записана в SQLite')
        except GeminiQuotaError as exc:
            log('Лимит Gemini', 'HTTP 429', 'warn')
            body = str(exc)
        except (UnicodeError, csv.Error):
            log('Ошибка CSV', 'Кодировка или структура', 'error')
            body = 'Проверьте кодировку UTF-8 и формат CSV.'
        except ValueError as exc:
            log('Ошибка данных', str(exc), 'error')
            body = str(exc)
    else:
        body = ('Пришлите CSV за 2–3 дня, до 15 товаров. Заголовок данных\n'
                'date,sku,orders,revenue,ads,stock\n/demo — пример\n/last — последняя сводка')
    return body


def main():
    if len(sys.argv) > 1:
        try:
            print(report(Path(sys.argv[1]).read_bytes()))
        except GeminiQuotaError as exc:
            sys.exit(str(exc))
        return
    if not os.getenv('TELEGRAM_BOT_TOKEN'):
        sys.exit('Задайте TELEGRAM_BOT_TOKEN в .env')
    db = sqlite3.connect(ROOT / 'history.sqlite')
    db.execute('CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, chat INTEGER, body TEXT, created DEFAULT CURRENT_TIMESTAMP)')
    pool = ThreadPoolExecutor(max_workers=3)
    Trace()('Запуск', 'Бот принимает сообщения')
    offset = 0
    while True:
        try:
            for update in telegram('getUpdates', offset=offset, timeout=20, allowed_updates=['message']):
                offset = update['update_id']+1
                if 'message' in update:
                    handle(update['message'], db, pool)
        except Exception as exc:
            Trace()('Ошибка Telegram', failure(exc), 'error')
            print('Ошибка подключения или обработки', type(exc).__name__, getattr(exc, 'code', ''))
            time.sleep(5)


if __name__ == '__main__':
    os.umask(0o077)
    config = ROOT / '.env'
    if config.exists():
        for line in config.read_text().splitlines():
            if '=' in line and not line.startswith('#'):
                name, value = line.split('=', 1)
                os.environ.setdefault(name.strip(), value.strip())
    main()
