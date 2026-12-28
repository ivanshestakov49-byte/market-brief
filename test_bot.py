from datetime import date
import io
import json
import sqlite3
import unittest
from unittest.mock import patch, ANY, Mock

import bot
from analysis import read, analyze

SAMPLE = (bot.ROOT / 'sample.csv').read_bytes()


@patch.dict(bot.os.environ, {'GEMINI_API_KEY': '', 'OPENAI_API_KEY': '', 'ALLOWED_CHAT_ID': ''})
class Tests(unittest.TestCase):
    def test_demo(self):
        text = bot.report(SAMPLE)
        for expected in ['166 320 ₽', '222', '12.6%', '20.0%', '5 из 12', '152 500 ₽',
                         'без заказов', '28.0%', '26 → 14', '77.1']:
            self.assertIn(expected, text)

    def test_bad_input(self):
        for raw in [b'', SAMPLE + SAMPLE.splitlines(True)[1], SAMPLE.replace(b'MUG', b'M', 1),
                    SAMPLE.replace(b',12,', b',-1,', 1), SAMPLE.replace(b'10-08', b'10-09')]:
            with self.assertRaises(ValueError):
                read(raw)

    def test_thresholds(self):
        for stock in [70, 600]:
            self.assertFalse(analyze({date(2026,1,1): {'X': (10,100,15,stock)}, date(2026,1,2): {'X': (10,100,15,stock)}})[1])
        self.assertFalse(analyze({date(2026,1,1): {'X': (10,100,15,80)}, date(2026,1,2): {'X': (7,100,15,80)}})[1])

    def test_zero(self):
        text = bot.report(b'date,sku,orders,revenue,ads,stock\n2026-01-01,X,0,0,0,0\n2026-01-02,X,0,0,5,0')
        self.assertIn('нет выручки', text)
        self.assertIn('нет остатков', text)

    @patch('bot.post')
    def test_ai(self, post):
        bot.os.environ['OPENAI_API_KEY'] = 'test'
        valid = [['low',1],['waste',0],['ads',1],['ads',1],['over',0]]
        for choices in [valid, [], [['ads',0]]+valid[1:], [['low',-1]]+valid[1:]]:
            post.return_value = {'choices':[{'message':{'content':json.dumps({'choices':choices})}}]}
            self.assertEqual('переброски' in bot.report(SAMPLE), choices == valid)
        post.side_effect = TimeoutError
        self.assertIn('по правилам', bot.report(SAMPLE))

    @patch('bot.post')
    def test_gemini(self, post):
        bot.os.environ.update(GEMINI_API_KEY='test', OPENAI_API_KEY='unused')
        choices = [['low',0],['waste',0],['ads',0],['ads',1],['over',0]]
        part = {'text': json.dumps({'choices': choices})}
        post.return_value = {'candidates': [{'content': {'parts': [part]}}]}
        text = bot.report(SAMPLE)
        self.assertIn('(Gemini)', text)
        self.assertIn('поисковым запросам', text)
        url, data, headers, timeout = post.call_args.args
        self.assertIn('generativelanguage.googleapis.com', url)
        self.assertEqual(headers, {'x-goog-api-key': 'test'})
        self.assertNotIn('LAMP-01', str(data))
        post.reset_mock()
        post.return_value = {'candidates': []}
        self.assertIn('по правилам', bot.report(SAMPLE))
        self.assertEqual(post.call_count, 2)

    @patch('bot.urlopen')
    @patch('bot.telegram')
    def test_upload_and_history(self, tg, download):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE reports(id INTEGER PRIMARY KEY, chat INTEGER, body TEXT)')
        bot.os.environ['TELEGRAM_BOT_TOKEN'] = 'test'
        tg.return_value = {'file_path':'file.csv'}
        download.return_value = io.BytesIO(SAMPLE)
        chat = {'type':'private','id':1}
        bot.handle({'chat':chat,'document':{'file_name':'f.csv','file_id':'1'}}, db)
        tg.assert_called_with('sendMessage', log=ANY,chat_id=1,text=bot.report(SAMPLE))
        bot.handle({'chat':chat,'text':'/last'}, db)
        self.assertIn('5 из 12', tg.call_args.kwargs['text'])
        chat['id'] = 2
        bot.handle({'chat':chat,'text':'/last'}, db)
        self.assertIn('пока нет', tg.call_args.kwargs['text'])

    @patch('bot.telegram')
    @patch('bot.post')
    def test_quota_message(self, post, tg):
        bot.os.environ['GEMINI_API_KEY'] = 'test'
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE reports(id INTEGER PRIMARY KEY, chat INTEGER, body TEXT)')
        db.execute("INSERT INTO reports(chat,body) VALUES(1,'previous')")
        post.side_effect = bot.HTTPError('https://example.org', 429, 'quota', {}, io.BytesIO())
        chat = {'type':'private','id':1}
        bot.handle({'chat':chat, 'text':'/demo'}, db)
        tg.assert_called_with('sendMessage', log=ANY, chat_id=1,
                              text='Лимиты обращений в Gemini исчерпаны. Попробуйте позже.')
        bot.handle({'chat':chat, 'text':'/last'}, db)
        tg.assert_called_with('sendMessage', log=ANY, chat_id=1, text='previous')
        post.assert_called_once()

    @patch('bot.post')
    def test_service_unavailable(self, post):
        bot.os.environ['GEMINI_API_KEY'] = 'test'
        post.side_effect = bot.HTTPError('https://example.org', 503, 'unavailable', {}, io.BytesIO())
        self.assertIn('по правилам', bot.report(SAMPLE))

    @patch('bot.post')
    def test_timeout_retry(self, post):
        bot.os.environ['GEMINI_API_KEY'] = 'test'
        choices = [['low',0],['waste',0],['ads',0],['ads',1],['over',0]]
        part = {'text': json.dumps({'choices': choices})}
        post.side_effect = [TimeoutError(), {'candidates':[{'content':{'parts':[part]}}]}]
        self.assertIn('(Gemini)', bot.report(SAMPLE))
        self.assertEqual([call.args[-1] for call in post.call_args_list], [30, 30])

    @patch('bot.telegram')
    @patch('bot.report')
    def test_wait_message(self, report, tg):
        import time
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE reports(id INTEGER PRIMARY KEY, chat INTEGER, body TEXT)')
        tg.return_value = {'message_id': 44}
        report.side_effect = lambda *args: time.sleep(5.3) or 'готово'
        bot.handle({'chat':{'type':'private','id':10},'text':'/demo'}, db)
        self.assertEqual(tg.call_count, 2)
        self.assertIn('Обрабатываю', tg.call_args_list[0].kwargs['text'])
        tg.assert_called_with('editMessageText', log=ANY, chat_id=10, message_id=44, text='готово')

    @patch('bot.urlopen')
    def test_api_details(self, network):
        log = Mock()
        response = network.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"ok":true,"result":[]}'
        bot.os.environ['TELEGRAM_BOT_TOKEN'] = 'hidden-token'
        bot.telegram('getUpdates', log=log)
        response.read.return_value = b'{"usageMetadata":{"totalTokenCount":123}}'
        bot.post('https://example.org', {'secret':'hidden-data'}, log=log, operation='Gemini')
        calls = str(log.call_args_list)
        for word in ('HTTP 200', 'getUpdates', 'ok=true', '123', 'мс'):
            self.assertIn(word, calls)
        self.assertNotIn('hidden-', calls)

    @patch('bot.urlopen', side_effect=TimeoutError)
    def test_api_failure(self, network):
        log = Mock()
        with self.assertRaises(TimeoutError):
            bot.post('https://example.org', {}, log=log, operation='Gemini')
        self.assertIn('TimeoutError', str(log.call_args_list))
        self.assertEqual(log.call_args.args[-1], 'error')
