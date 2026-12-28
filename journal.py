"""Publish a bounded, escaped snapshot. SQLite stays outside the web root."""
import html
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

LOCK = threading.Lock()
MSK = timezone(timedelta(hours=3))
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Журнал · Утренняя сводка</title>
<style>
*{box-sizing:border-box}body{background:#f4f6f9;color:#162e43;font:15px/1.5 system-ui;margin:0}
main{max-width:1160px;margin:auto;padding:4vw 3vw}h1{font-size:clamp(24px,4vw,36px);margin:0}
p{color:#53677a;margin:5px 0 24px}a{float:right;color:#135a9a;padding:8px}
article{display:grid;grid-template-columns:165px 1fr 90px;gap:12px;padding:13px 15px;
background:white;border-bottom:1px solid #e1e6ed;align-items:baseline;overflow-wrap:anywhere}
time,small,code{font:13px monospace;color:#526678}small{text-align:right}
details{background:white;border:1px solid #dce5ed;border-radius:12px;margin:12px 0;overflow:hidden}
summary{cursor:pointer;padding:15px;font-weight:600;overflow-wrap:anywhere}
summary code{margin:0 12px}summary time{margin-right:15px}
h2{font-size:20px;margin-top:30px}
b{color:#006d65}.start b{color:#185da0}.error b{color:#b42928}.warn b{color:#91520c}
@media(max-width:730px){article{grid-template-columns:1fr auto;gap:4px}span{grid-column:1/-1}small{grid-row:1;grid-column:2}
small{text-align:left}a{float:none;padding:0}}
</style><main><a href="">Обновить</a><h1>Журнал обработки</h1>
<p>Утренняя сводка · Время московское · Новые события сверху<br>
Раскройте запрос, чтобы увидеть этапы по порядку. Справа — время с начала запроса.</p>"""


def failure(exc):
    status = getattr(exc, 'code', None)
    return type(exc).__name__ + (f' HTTP {status}' if isinstance(status, int) else '')


def write_group(f, rows, expanded):
    _, _, ref, last, note, level, _ = rows[0]
    label = next((r[4] for r in rows if r[3] in ('Получен файл', 'Команда')), rows[-1][3])
    status = last if level != 'start' else 'В процессе'
    if last == 'Telegram · getUpdates' and level == 'ok':
        status = note
    if any(r[5] == 'error' for r in rows):
        level = 'error'
        status += ' · есть ошибки'
    elif any(r[5] == 'warn' for r in rows):
        level = 'warn'
        status += ' · есть предупреждения'
    attr = ' open' if expanded else ''
    f.write(f'<details{attr}><summary class="{level}"><time>{rows[-1][1]}</time>'
            f'{html.escape(label)}<code>{ref}</code><b>{html.escape(status)}</b></summary>')
    for _, ts, _, title, info, kind, sec in reversed(rows):
        f.write(f'<article class="{kind}"><time>{ts}</time>'
                f'<span><b>{html.escape(title)}</b> {html.escape(info)}</span>'
                f'<small>+{sec:.3f} с</small></article>')
    f.write('</details>')


class Trace:
    def __init__(self):
        self.ref = uuid.uuid4().hex[:10]
        self.start = time.monotonic()

    def __call__(self, step, detail='', level='ok'):
        folder = os.getenv('BRIEF_WEB')
        if not folder:
            return
        try:
            with LOCK, closing(sqlite3.connect('/var/lib/market-brief/events.sqlite')) as db:
                stamp = datetime.now(MSK).strftime('%d.%m.%Y %H:%M:%S')
                elapsed = time.monotonic() - self.start
                row = (stamp, self.ref, step, str(detail)[:300], level, elapsed)
                with db:
                    db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, stamp, ref, step, detail, level, elapsed)')
                    db.execute('INSERT INTO events(stamp,ref,step,detail,level,elapsed) VALUES (?,?,?,?,?,?)', row)
                    if step == 'Telegram · getUpdates' and level == 'ok' and 'обновлений 0' in detail:
                        db.execute("""DELETE FROM events WHERE ref IN (
                            SELECT ref FROM events WHERE step=? AND detail LIKE '%обновлений 0%'
                            ORDER BY id DESC LIMIT -1 OFFSET 30)""", (step,))
                    db.execute('DELETE FROM events WHERE id <= (SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET 10000)')
                out = Path(folder) / '.new'
                with out.open('w', encoding='utf8') as f:
                    f.write(PAGE)
                    groups = {}
                    for row in db.execute('SELECT * FROM events ORDER BY id DESC'):
                        groups.setdefault(row[2], []).append(row)
                    polls = []
                    opened = False
                    for ref, rows in groups.items():
                        if rows[0][3] == 'Telegram · getUpdates' and rows[0][5] != 'error':
                            polls.append(rows)
                            continue
                        write_group(f, rows, not opened)
                        opened = True
                    f.write('<h2>Проверки связи · Telegram getUpdates</h2>')
                    for rows in polls[:30]:
                        write_group(f, rows, False)
                    f.write('</main></html>')
                out.chmod(0o640)
                out.replace(Path(folder) / 'index.html')
        except Exception as exc:
            print('Журнал недоступен', failure(exc))
