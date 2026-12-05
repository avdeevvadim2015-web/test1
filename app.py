# App Store Reviews RU — приложение Streamlit
# Запуск: python -m streamlit run app.py
import csv
import io
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, unquote, urljoin, parse_qs
import requests
import pandas as pd
import streamlit as st
from dateutil.parser import parse as parse_date
from dateutil.relativedelta import relativedelta
from lingua import Language, LanguageDetectorBuilder

COUNTRY = 'ru'
MONTHS = 12
TIMEOUT = (10, 30)
RETRIES = 5
MAX_WAIT = 120
RSS_PAGES = 10
LANG_CONFIDENCE = 0.60
LANG_MARGIN = 0.12

FIELDS = ['author','date','rating','title','review','version','country','id']
STATUS_PARTIAL = 'Получена максимально доступная выборка, но полнота не подтверждена.'
STATUS_ERROR = 'Выгрузка прервана из-за технической ошибки.'
STATUS_FULL = 'Полнота выгрузки за установленный период подтверждена.'
# Публичные источники не дают гарантии полноты; STATUS_FULL не присваивается.

class SourceError(Exception):
    def __init__(self, message, blocked=False):
        super().__init__(message)
        self.blocked = blocked


def app_id_from_url(link):
    u = urlsplit(link.strip())
    if u.scheme not in ('http','https') or u.hostname not in ('apps.apple.com','itunes.apple.com'):
        raise ValueError('Нужна ссылка на приложение из Apple App Store.')
    m = re.search(r'/id(\d+)(?:/|$)', unquote(u.path))
    if not m or '/app/' not in u.path:
        raise ValueError('В ссылке не найден App ID вида id123456789.')
    return m.group(1)


def date_utc(value):
    if not value:
        return None
    try:
        d = parse_date(str(value))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def text(value):
    return '' if value is None else str(value)


def make_row(author, date, rating, title, body, version, rid):
    r = text(rating)
    return dict(author=text(author), date=date_utc(date),
                rating=r if r in ('1','2','3','4','5') else '',
                title=text(title), review=text(body), version=text(version),
                country=COUNTRY.upper(), id=text(rid))


def label(obj, key):
    v = obj.get(key, {})
    return v.get('label','') if isinstance(v,dict) else v


def rss_json(response):
    obj = response.json()
    feed = obj.get('feed') if isinstance(obj,dict) else None
    if not isinstance(feed,dict):
        raise ValueError('В JSON нет объекта feed')
    entries = feed.get('entry',[])
    if isinstance(entries,dict): entries = [entries]
    if not isinstance(entries,list): raise ValueError('Некорректный feed.entry')
    rows = []
    for e in entries:
        if not isinstance(e,dict): raise ValueError('Некорректная запись RSS')
        # Запись самого приложения (без автора и рейтинга) не является отзывом.
        if 'im:rating' not in e and 'author' not in e:
            if 'im:name' in e or 'im:artist' in e: continue
            raise ValueError('Неизвестная структура записи RSS')
        author = e.get('author') or {}
        rows.append(make_row(label(author,'name'),label(e,'updated'),label(e,'im:rating'),
                    label(e,'title'),label(e,'content'),label(e,'im:version'),label(e,'id')))
    return rows


def rss_xml(response):
    root = ET.fromstring(response.content)
    if root.tag.split('}')[-1] != 'feed': raise ValueError('Нет XML feed')
    def get(node, path):
        item = node.find(path)
        return '' if item is None else ''.join(item.itertext())
    rows = []
    for e in root.findall('{*}entry'):
        if e.find('{*}rating') is None and e.find('{*}author') is None:
            if e.find('{*}name') is not None or e.find('{*}artist') is not None: continue
            raise ValueError('Неизвестная структура записи XML')
        rows.append(make_row(get(e,'{*}author/{*}name'),get(e,'{*}updated'),
                    get(e,'{*}rating'),get(e,'{*}title'),get(e,'{*}content'),
                    get(e,'{*}version'),get(e,'{*}id')))
    return rows


def web_rows(obj):
    if not isinstance(obj,dict) or not isinstance(obj.get('data'),list):
        raise ValueError('В ответе сайта отсутствует массив data')
    rows = []
    for item in obj['data']:
        a = item.get('attributes')
        if not isinstance(a,dict) or not any(k in a for k in ('review','rating','title')):
            raise ValueError('Неизвестная структура отзыва сайта')
        rows.append(make_row(a.get('userName'),a.get('date'),a.get('rating'),a.get('title'),
                    a.get('review'),a.get('appVersion'),item.get('id')))
    return rows


def russian(title, body, detector):
    s = title + ' ' + body
    # Ссылки удаляются только для анализа языка; оригинал сохраняется.
    s = re.sub(r'https?://\S+|www\.\S+', ' ', s)
    if not re.search(r'[А-Яа-яЁё]', s):
        return 'foreign' if any(c.isalpha() for c in s) else 'unknown'
    values = detector.compute_language_confidence_values(s)
    if not values: return 'unknown'
    best = values[0]
    margin = best.value - (values[1].value if len(values)>1 else 0)
    if best.value < LANG_CONFIDENCE or margin < LANG_MARGIN: return 'unknown'
    return 'ru' if best.language == Language.RUSSIAN else 'foreign'


def retry_after(value):
    try: return max(0,float(value))
    except (TypeError,ValueError):
        try: return max(0,(parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds())
        except (TypeError,ValueError,OverflowError): return 0


class Client:
    def __init__(self, delay=3.0, log=lambda message: None):
        self.delay, self.log = delay, log
        self.session = requests.Session()
        self.session.headers.update({'Accept':'application/json, application/xml',
                                     'User-Agent':'AppStoreReviewExport/1.0'})
        self.last = 0
    def get(self,url,params=None):
        for attempt in range(RETRIES+1):
            time.sleep(max(0,self.delay-(time.monotonic()-self.last)))
            wait = 0
            try:
                self.last = time.monotonic()
                r = self.session.get(url,params=params,timeout=TIMEOUT,allow_redirects=False, headers=({"Origin": "https://apps.apple.com", "Referer": "https://apps.apple.com/"} if url.startswith("https://apps.apple.com/") else None))
                if r.status_code == 200: return r
                code = r.status_code
                if code in (401,403): raise SourceError(f'HTTP {code}: доступ запрещён',True)
                if code not in (408,429,500,502,503,504):
                    raise SourceError(f'HTTP {code}: {url}')
                wait = retry_after(r.headers.get('Retry-After'))
                message = f'HTTP {code}'
                blocked = code == 429
            except requests.RequestException as e:
                message,blocked = str(e),False
            if attempt == RETRIES or wait > MAX_WAIT:
                raise SourceError(f'{message}: повторные запросы прекращены',blocked)
            pause = max(wait, min(MAX_WAIT, self.delay*2**attempt))
            self.log(f'{message}: повтор {attempt+1}/{RETRIES}, пауза {pause:.0f} с')
            time.sleep(pause)


def fallback_key(r):
    return (r['author'],r['date'],r['rating'],r['title'],r['review'])


class Store:
    def __init__(self,start,end,detector):
        self.start,self.end,self.detector = start,end,detector
        self.rows = {}
        self.ids_by_key = {}
        self.count = Counter()
        self.earliest = None
        self.language_cache = {}
    def add(self,r):
        self.count['total'] += 1
        d = r['date']
        if d is not None: self.earliest = min(self.earliest or d,d)
        f = fallback_key(r)
        k = ('id',r['id']) if r['id'] else ('fields',f)
        # Совпадение разных известных ID никогда не объединяется.
        if not r['id'] and len(self.ids_by_key.get(f,set())) == 1:
            k = next(iter(self.ids_by_key[f]))
        if r['id']:
            keys = self.ids_by_key.setdefault(f,set())
            old = ('fields',f)
            if not keys and old in self.rows and k not in self.rows:
                self.rows[k] = self.rows.pop(old)
                self.rows[k]["id"] = r["id"]
            keys.add(k)
        if k in self.rows:
            self.count['duplicate'] += 1
            existing = self.rows[k]
            for field in FIELDS:
                if not existing[field] and r[field]: existing[field] = r[field]
            return
        self.rows[k] = r.copy()
    def selected(self):
        result, stats = [], Counter()
        for r in self.rows.values():
            if r['date'] is None: stats['bad_date'] += 1; continue
            if not self.start <= r['date'] <= self.end: stats['outside'] += 1; continue
            pair = (r['title'],r['review'])
            if pair not in self.language_cache:
                self.language_cache[pair] = russian(*pair,self.detector)
            lang = self.language_cache[pair]
            if lang != 'ru': stats[lang] += 1; continue
            result.append(r)
        return sorted(result,key=lambda r:r['date'],reverse=True),stats


def day(d):
    return d.strftime('%Y-%m-%d') if d else '—'


def collect_web(client, app_id, store, report, notes, max_pages):
    """Публичный веб-интерфейс Apple; не официальный стабильный API."""
    url = f'https://apps.apple.com/api/apps/v1/catalog/{COUNTRY}/apps/{app_id}/reviews'
    offset, page = 0, 0
    seen = set()
    while True:
        report(f'App Store Web • страница {page+1}', store)
        obj = client.get(url, {'platform':'web','limit':20,'sort':'recent','offset':offset}).json()
        rows = web_rows(obj)
        fingerprint = tuple(r['id'] or fallback_key(r) for r in rows)
        if rows and fingerprint in seen:
            raise SourceError('Web: повтор страницы, дальнейший сбор остановлен')
        seen.add(fingerprint)
        for r in rows:
            store.add(r)
        page += 1
        report(f'App Store Web • обработано страниц: {page}', store, processed=True)
        nxt = obj.get('next')
        if not rows and nxt:
            raise SourceError('Web: пустая страница при наличии следующей')
        if not nxt:
            notes.append(f'Web: обработано {page} стр.; следующая страница отсутствует. Полнота истории не доказана.')
            return
        if max_pages and page >= max_pages:
            notes.append(f'Web: достигнут выбранный лимит {max_pages} страниц.')
            return
        # Используем offset из ссылки Apple, если он предоставлен.
        new_offset = offset + len(rows)
        if isinstance(nxt, str):
            parsed = urlsplit(urljoin(url, nxt))
            if parsed.hostname != 'apps.apple.com' or not parsed.path.endswith(f'/catalog/{COUNTRY}/apps/{app_id}/reviews'):
                raise SourceError('Web: неизвестный адрес следующей страницы')
            values = parse_qs(parsed.query).get('offset')
            if values:
                new_offset = int(values[0])
        if new_offset <= offset:
            raise SourceError('Web: смещение следующей страницы не увеличивается')
        offset = new_offset


def collect_rss(client, app_id, store, report, notes):
    failures = 0
    for order in ('mostrecent','mosthelpful'):
        empty = []
        for page in range(1, RSS_PAGES+1):
            report(f'RSS {order} • страница {page}/{RSS_PAGES}', store)
            base = f'https://itunes.apple.com/{COUNTRY}/rss/customerreviews/page={page}/id={app_id}/sortby={order}'
            rows, valid = [], False
            for fmt, parser in [('json',rss_json),('xml',rss_xml)]:
                try:
                    rows = parser(client.get(base+'/'+fmt))
                    valid = True
                    if rows:
                        break
                except SourceError as e:
                    if e.blocked:
                        raise
                    notes.append(f'RSS {order}, стр. {page}, {fmt}: {e}')
                except (ValueError,TypeError,AttributeError,ET.ParseError) as e:
                    notes.append(f'RSS {order}, стр. {page}, {fmt}: {e}')
            if not rows:
                empty.append(page)
            if not valid:
                failures += 1
            for r in rows:
                store.add(r)
            report(f'RSS {order} • обработано {page}/{RSS_PAGES}', store, processed=True)
        if empty:
            notes.append(f'RSS {order}: пустые/недоступные страницы {empty}.')
    if failures:
        raise SourceError(f'RSS: {failures} страниц не удалось прочитать в обоих форматах.')


def csv_bytes(rows):
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=FIELDS, delimiter=';', quoting=csv.QUOTE_ALL)
    writer.writeheader()
    for r in rows:
        writer.writerow({**r, 'date':day(r['date'])})
    return stream.getvalue().encode('utf-8-sig')


def run_collection(link, delay, max_pages, supplement, detector, report, log):
    t0 = time.monotonic()
    now = datetime.now(timezone.utc)
    start = now-relativedelta(months=MONTHS)
    app_id = app_id_from_url(link)
    name = app_id
    notes, errors = [], []
    store = Store(start, now, detector)
    client = Client(delay, log)
    try:
        report('Определение названия приложения…', store)
        meta = client.get('https://itunes.apple.com/lookup', {'id':app_id,'country':COUNTRY}).json()
        if not isinstance(meta.get('results'),list):
            raise SourceError('Изменилась структура Lookup API')
        apps = [a for a in meta['results'] if str(a.get('trackId'))==app_id]
        if not apps:
            raise SourceError('Приложение не найдено или недоступно в RU')
        name = apps[0].get('trackName') or app_id
        log(f'Приложение: {name} | ID: {app_id} | RU')
        web_failed = False
        try:
            collect_web(client, app_id, store, report, notes, max_pages)
        except SourceError as e:
            errors.append(f'Web: {e}')
            web_failed = True
            if e.blocked:
                raise  # Не переключаем источник для обхода ограничения доступа.
        except (ValueError, TypeError, AttributeError) as e:
            errors.append(f'Web: некорректный ответ: {e}')
            web_failed = True
        if supplement or web_failed or not store.rows:
            collect_rss(client, app_id, store, report, notes)
    except (Exception, KeyboardInterrupt) as e:
        message = str(e) or 'Остановлено пользователем'
        if message not in errors and not any(x.endswith(message) for x in errors):
            errors.append(message)
    finally:
        client.session.close()
    rows, stats = store.selected()
    safe = re.sub(r'[^\w.-]+','_',str(name)).strip('._')[:100] or app_id
    counts = Counter(r['rating'] for r in rows if r['rating'])
    return dict(name=name, app_id=app_id, start=day(start), end=day(now),
                rows=[{**r,'date':day(r['date'])} for r in rows],
                csv=csv_bytes(rows), filename=f'AppStore_{safe}_RU_{day(now)}.csv',
                stats=dict(stats), total=store.count['total'], duplicates=store.count['duplicate'],
                earliest=day(store.earliest), counts=dict(counts),
                elapsed=time.monotonic()-t0, notes=notes, errors=errors,
                status=STATUS_ERROR if errors else STATUS_PARTIAL)


# Модель создаётся один раз на сессию, чтобы не загружать её при каждом клике.
def get_detector():
    if 'language_detector' not in st.session_state:
        st.session_state.language_detector = LanguageDetectorBuilder.from_all_languages().build()
    return st.session_state.language_detector


def render_result(result):
    rows = result['rows']
    counts = result['counts']
    stats = result['stats']
    n = sum(counts.values())
    avg = sum(int(k)*v for k,v in counts.items())/n if n else None
    st.subheader(result['name'])
    st.caption(f"App ID: {result['app_id']} · Россия (RU) · {result['start']} — {result['end']} (UTC)")
    if result['errors']:
        st.warning(result['status'] + ' Уже собранные отзывы доступны ниже.')
    else:
        st.info(result['status'])
    a,b,c,d = st.columns(4)
    a.metric('Получено',result['total'])
    b.metric('Сохранено RU',len(rows))
    c.metric('Дубликаты',result['duplicates'])
    d.metric('Средняя оценка',f'{avg:.2f} / 5' if avg is not None else '—')
    a,b,c,d = st.columns(4)
    a.metric('Иностранные',stats.get('foreign',0))
    b.metric('Язык не определён',stats.get('unknown',0))
    c.metric('Вне периода',stats.get('outside',0))
    d.metric('Без даты',stats.get('bad_date',0))
    st.caption(f"Время: {result['elapsed']:.1f} с · Самый ранний полученный отзыв: {result['earliest']}")
    if rows:
        st.caption(f"Фактический период сохранённых отзывов: {rows[-1]['date']} — {rows[0]['date']}")
    else:
        st.info('Подходящие отзывы не найдены. CSV содержит заголовки столбцов.')
    st.download_button('Скачать CSV для Excel', result['csv'], file_name=result['filename'],
                       mime='text/csv', type='primary', on_click='ignore')
    st.caption('CSV: UTF-8-SIG, разделитель «;». При импорте в Excel назначьте текстовый тип текстовым полям: отзывы могут содержать формулы. Исходный текст не изменяется.')
    st.subheader('Распределение оценок')
    chart = pd.DataFrame({'Оценка':[str(i) for i in range(1,6)], 'Отзывы':[counts.get(str(i),0) for i in range(1,6)]})
    st.bar_chart(chart, x='Оценка', y='Отзывы')
    st.subheader('Просмотр отзывов')
    if rows:
        df = pd.DataFrame(rows, columns=FIELDS)
        rating = st.selectbox('Фильтр по оценке', ['Все','1','2','3','4','5'], key='view_rating')
        search = st.text_input('Поиск по тексту, заголовку или автору', key='view_search')
        if rating != 'Все':
            df = df[df['rating']==rating]
        if search.strip():
            mask = df[['author','title','review']].apply(lambda col: col.str.contains(search.strip(),case=False,regex=False)).any(axis=1)
            df = df[mask]
        st.caption(f'Показано {len(df)} из {len(rows)} отзывов. CSV включает всю выгрузку.')
        st.dataframe(df, hide_index=True, use_container_width=True)
    with st.expander('Подробности сбора и ограничения', expanded=bool(result['errors'])):
        for error in result['errors']:
            st.write('Ошибка:', error)
        for note in result['notes']:
            st.write(note)
        st.write('Публичные источники Apple не гарантируют доступ ко всем отзывам. Версия приложения может отсутствовать; дата RSS иногда отражает обновление отзыва.')


def main():
    st.set_page_config(page_title='App Store Reviews RU', page_icon='📊', layout='wide')
    st.title('App Store Reviews RU')
    st.caption('Сбор русскоязычных отзывов за последние 12 календарных месяцев')
    with st.sidebar:
        st.header('Настройки сбора')
        st.write('Регион: Россия (RU)')
        st.write('Язык: русский')
        st.write('Период: 12 месяцев')
        delay = st.number_input('Пауза между запросами, секунд', min_value=3.0, max_value=30.0, value=3.0, step=1.0)
        max_pages = st.number_input('Лимит страниц Web (0 — без лимита)', min_value=0, max_value=100000, value=0, step=1)
        supplement = st.checkbox('Дополнительно собрать RSS JSON/XML', value=True)
        st.caption('Web — основной источник; RSS — дополнительный или резервный. При отказе в доступе сбор прекращается.')
    with st.form('collect_form'):
        link = st.text_input('Ссылка на приложение в App Store', value='https://apps.apple.com/ru/app/duolingo/id570060128')
        start = st.form_submit_button('Начать сбор отзывов', type='primary')
    if start:
        try:
            app_id_from_url(link)
        except ValueError as e:
            st.error(str(e))
        else:
            st.session_state.pop('result', None)
            status = st.empty()
            metrics = st.empty()
            notice = st.empty()
            page_count = 0
            started = time.monotonic()
            def report(message, store, processed=False):
                nonlocal page_count
                page_count += int(processed)
                status.info(message)
                selected, stats = store.selected()
                metrics.markdown(f"**Страниц:** {page_count} · **Получено:** {store.count['total']} · **RU:** {len(selected)} · **Иностранные:** {stats['foreign']} · **Не определён:** {stats['unknown']} · **Дубли:** {store.count['duplicate']} · **Вне периода:** {stats['outside']}  \nРанний отзыв: {day(store.earliest)} · Прошло {time.monotonic()-started:.0f} с")
            def log(message):
                notice.caption(message)
            try:
                with st.spinner('Сбор отзывов и определение языка…'):
                    st.session_state.result = run_collection(link, float(delay), int(max_pages), supplement, get_detector(), report, log)
                status.empty()
                metrics.empty()
                notice.empty()
            except Exception as e:
                st.error(f'Ошибка запуска или обработки: {e}')
                status.empty()
    if 'result' in st.session_state:
        render_result(st.session_state.result)


if __name__ == '__main__':
    main()
