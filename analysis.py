import csv
import io
import re
from datetime import date, timedelta

FIELDS = 'date sku orders revenue ads stock'.split()
ACTIONS = {
    'empty': ['Уточнить срок поставки и проверить активные объявления.'],
    'low': ['Сверить дату поставки с запасом.', 'Проверить возможность переброски со склада.'],
    'waste': ['Проверить атрибуцию заказов и лимит кампании.'],
    'ads': ['Сверить ставки с маржой товара.', 'Проверить расходы по поисковым запросам.'],
    'drop': ['Сравнить цену и показы со вчерашними.', 'Проверить доступность карточки и динамику показов.'],
    'over': ['Пересмотреть объём следующей поставки.'],
}


def read(raw):
    stream = io.StringIO(raw.decode('utf-8-sig'))
    reader = csv.reader(stream, strict=True)
    if next(reader, None) != FIELDS:
        raise ValueError('Ожидается заголовок ' + ','.join(FIELDS))
    days = {}
    for row in reader:
        if len(row) != 6:
            raise ValueError(f'Строка {reader.line_num} должна содержать 6 полей.')
        day, sku, *values = row
        try:
            d = date.fromisoformat(day)
            valid_sku = re.fullmatch('[A-Za-z0-9_-]{1,24}', sku)
            if not valid_sku or not all(re.fullmatch('[0-9]{1,9}', v) for v in values):
                raise ValueError
            orders, revenue, ads, stock = map(int, values)
            if (orders == 0) != (revenue == 0) or sku in days.setdefault(d, {}):
                raise ValueError
        except ValueError:
            raise ValueError(f'Строка {reader.line_num}. Проверьте дату, SKU, числа и дубли.')
        days[d][sku] = orders, revenue, ads, stock
    if not 2 <= len(days) <= 3 or max(days)-min(days) != timedelta(days=len(days)-1):
        raise ValueError('Нужны 2–3 последовательных дня.')
    if len(days[max(days)]) > 15 or any(day.keys() != days[max(days)].keys() for day in days.values()):
        raise ValueError('Нужен одинаковый набор до 15 SKU каждый день.')
    return days


def money(n):
    return f'{n:,.0f} ₽'.replace(',', ' ')


def analyze(days):
    end = max(days)
    today, prev = days[end], days[end-timedelta(days=1)]
    signals = []
    for sku, (qty, sales, ads, stock) in today.items():
        before = prev[sku][0]
        volume = sum(day[sku][0] for day in days.values())
        cover = stock*len(days)/volume if volume else None
        reasons = {}
        risk = 0
        if not stock:
            reasons['empty'] = 'нет остатков'
        elif cover is not None and cover < 7:
            reasons['low'] = f'запас на {cover:.1f} дн.'
        if 'empty' in reasons or 'low' in reasons:
            turnover = sum(day[sku][1] for day in days.values())
            risk = (7*volume-stock*len(days))*turnover/(len(days)*volume) if volume else 0
            if risk:
                reasons[next(iter(reasons))] += f', под риском за неделю ≈ {money(risk)}'
        if ads and not sales:
            reasons['waste'] = f'реклама {money(ads)} без заказов'
        elif ads*100 > sales*15:
            reasons['ads'] = f'ДРР {100*ads/sales:.1f}%'
        if qty*10 < before*7:
            reasons['drop'] = f'заказы {before} → {qty}'
        if cover is not None and cover > 60:
            reasons['over'] = f'запас на {cover:.1f} дн.'
        if reasons:
            urgent = not stock or 'waste' in reasons or (cover is not None and cover < 3)
            signals.append((not urgent, -risk, sku, reasons))
    signals.sort()
    q, r, a, _ = map(sum, zip(*today.values()))
    pq, pr, *_ = map(sum, zip(*prev.values()))

    def change(n, old):
        return f'{(n-old)*100/old:+.1f}%' if old else 'нет базы'

    ratio = f'{100*a/r:.1f}%' if r else 'нет выручки'
    header = (f'📊 {end:%d.%m.%Y} · к предыдущему дню\n'
              f'Выручка {money(r)} ({change(r, pr)})\n'
              f'Заказы {q} ({change(q, pq)}) · ДРР {ratio}\n'
              f'Требуют внимания {len(signals)} из {len(today)}')
    return header, signals


def render(header, signals, choices):
    lines = [header]
    for i, (normal, _, sku, reasons) in enumerate(signals[:5]):
        key, index = choices[i] if choices else (next(iter(reasons)), 0)
        lines.append(('🟡' if normal else '🔴') + f' {sku} · ' +
                     ', '.join(reasons.values()) + '\n→ ' + ACTIONS[key][index])
    if len(signals) > 5:
        lines.append('Ещё требуют проверки ' + ', '.join(s[2] for s in signals[5:]))
    if signals:
        lines.append('Действия выбрал ИИ' if choices else 'Действия по правилам')
    return '\n\n'.join(lines)
