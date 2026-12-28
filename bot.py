import csv
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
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


def recommend(signals):
    gemini = os.getenv('GEMINI_API_KEY')
    key = gemini or os.getenv('OPENAI_API_KEY')
    if not key or not signals:
        return None
    items = [dict(facts=reasons, options={k: ACTIONS[k] for k in reasons})
             for _, _, _, reasons in signals[:5]]
    try:
        payload = json.dumps(items, ensure_ascii=False)
        if gemini:
            response = post(
                'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent',
                {'systemInstruction': {'parts': [{'text': PROMPT}]},
                 'contents': [{'role': 'user', 'parts': [{'text': payload}]}],
                 'generationConfig': {'responseMimeType': 'application/json'}},
                {'x-goog-api-key': gemini}, 10)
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
    except Exception as exc:
        print('Резервный режим', type(exc).__name__, getattr(exc, 'code', ''))
        return None


def reserve_gemini(db, chat):
    """Count attempts before network I/O, including timeouts and API errors."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        db.execute('CREATE TABLE IF NOT EXISTS gemini_calls(chat INTEGER, ts REAL)')
        db.execute('DELETE FROM gemini_calls WHERE ts <= ?', (now - 86400,))
        total, personal, recent = db.execute(
            'SELECT COUNT(*), COUNT(CASE WHEN chat=? THEN 1 END), '
            'COUNT(CASE WHEN ts>? THEN 1 END) FROM gemini_calls',
            (chat, now - 60)).fetchone()
        if personal >= 5 or total >= 30:
            return 'Лимит Gemini за последние 24 часа исчерпан.'
        if recent >= 3:
            return 'Достигнут минутный лимит Gemini.'
        db.execute('INSERT INTO gemini_calls VALUES (?, ?)', (chat, now))
    return None


def report(raw, db=None, chat=0):
    header, signals = analyze(read(raw))
    if signals and db is not None and os.getenv('GEMINI_API_KEY'):
        limit = reserve_gemini(db, chat)
        if limit:
            return render(header, signals, None) + '\n' + limit
    choices = recommend(signals)
    text = render(header, signals, choices)
    if choices and os.getenv('GEMINI_API_KEY'):
        text += ' (Gemini)'
    return text


def telegram(method, **params):
    return post('https://api.telegram.org/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/' + method, params)['result']


def handle(msg, db):
    if msg['chat']['type'] != 'private':
        return
    chat = msg['chat']['id']
    if os.getenv('ALLOWED_CHAT_ID') and str(chat) != os.getenv('ALLOWED_CHAT_ID'):
        return
    cmd = msg.get('text', '')
    doc = msg.get('document', {})
    if cmd == '/last':
        row = db.execute('SELECT body FROM reports WHERE chat=? ORDER BY id DESC LIMIT 1', (chat,)).fetchone()
        body = row[0] if row else 'Сводок пока нет.'
    elif cmd == '/demo' or doc:
        try:
            if cmd == '/demo':
                raw = (ROOT / 'sample.csv').read_bytes()
            else:
                if not doc.get('file_name', '').lower().endswith('.csv') or doc.get('file_size', 0) > LIMIT:
                    raise ValueError('Пришлите CSV до 100 КБ.')
                path = telegram('getFile', file_id=doc['file_id'])['file_path']
                with urlopen('https://api.telegram.org/file/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/' + path,
                             timeout=15) as response:
                    raw = response.read(LIMIT+1)
                if len(raw) > LIMIT:
                    raise ValueError('Файл больше 100 КБ.')
            body = report(raw, db, chat)
            with db:
                db.execute('INSERT INTO reports(chat,body) VALUES (?,?)', (chat, body))
        except (UnicodeError, csv.Error):
            body = 'Проверьте кодировку UTF-8 и формат CSV.'
        except ValueError as exc:
            body = str(exc)
    else:
        body = ('Пришлите CSV за 2–3 дня, до 15 товаров. Заголовок данных\n'
                'date,sku,orders,revenue,ads,stock\n/demo — пример\n/last — последняя сводка')
    telegram('sendMessage', chat_id=chat, text=body)


def main():
    if len(sys.argv) > 1:
        raw = Path(sys.argv[1]).read_bytes()
        if os.getenv('GEMINI_API_KEY'):
            with sqlite3.connect(ROOT / 'history.sqlite') as db:
                print(report(raw, db))
        else:
            print(report(raw))
        return
    if not os.getenv('TELEGRAM_BOT_TOKEN'):
        sys.exit('Задайте TELEGRAM_BOT_TOKEN в .env')
    db = sqlite3.connect(ROOT / 'history.sqlite')
    db.execute('CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, chat INTEGER, body TEXT, created DEFAULT CURRENT_TIMESTAMP)')
    offset = 0
    while True:
        try:
            for update in telegram('getUpdates', offset=offset, timeout=20, allowed_updates=['message']):
                offset = update['update_id']+1
                if 'message' in update:
                    handle(update['message'], db)
        except Exception as exc:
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
