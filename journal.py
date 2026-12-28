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
article{display:grid;grid-template-columns:160px 120px 1fr 90px;gap:12px;padding:13px 15px;
background:white;border-bottom:1px solid #e1e6ed;align-items:baseline;overflow-wrap:anywhere}
time,small,code{font:13px monospace;color:#526678}small{text-align:right}
b{color:#006d65}.error b{color:#b42928}.warn b{color:#91520c}
@media(max-width:730px){article{grid-template-columns:1fr auto;gap:4px}span{grid-column:1/-1}
small{text-align:left}a{float:none;padding:0}}
</style><main><a href="">Обновить</a><h1>Журнал обработки</h1>
<p>Утренняя сводка · Время московское · Новые события сверху<br>
Один код объединяет этапы запроса. Справа указано время с его начала.</p>"""


def failure(exc):
    status = getattr(exc, 'code', None)
    return type(exc).__name__ + (f' HTTP {status}' if isinstance(status, int) else '')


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
                    db.execute('DELETE FROM events WHERE id <= (SELECT max(id)-10000 FROM events)')
                out = Path(folder) / '.new'
                with out.open('w', encoding='utf8') as f:
                    f.write(PAGE)
                    for _, ts, ref, title, info, kind, sec in db.execute('SELECT * FROM events ORDER BY id DESC LIMIT 10000'):
                        f.write(f'<article class="{kind}"><time>{ts}</time><code>{ref}</code>'
                                f'<span><b>{html.escape(title)}</b> {html.escape(info)}</span>'
                                f'<small>+{sec:.2f} с</small></article>')
                    f.write('</main></html>')
                out.chmod(0o640)
                out.replace(Path(folder) / 'index.html')
        except Exception as exc:
            print('Журнал недоступен', failure(exc))
