# encoding: utf-8


'''
author: Taehong Kim
email: peppy0510@hotmail.com
'''


import ctypes
import email.utils
import episodecache
import hashlib
import http.client
import json
import math
import mfeats
import os
import radio
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wx
import xml.etree.ElementTree

from macroboxlib import GetPreference
from macroboxlib import MakeMusicFileItem
from macroboxlib import SetPreference
from macroboxlib import is_podcast_file
from utilities import get_user_docapp_path


# podcasts from Apple's directory, episodes from their RSS feeds
SEARCH = 'https://itunes.apple.com/search'
LOOKUP = 'https://itunes.apple.com/lookup'
# charts end at 200 shows and searches at 100, with no next page
CHARTS = 'https://itunes.apple.com/{country}/rss/toppodcasts/limit={limit}{genre}/json'
GENRES = 'https://itunes.apple.com/WebObjects/MZStoreServices.woa/ws/genres'
PODCAST_GENRE = '26'
TIMEOUT = 20
SHOWS_LIMIT = 200
# episodes shown a page at a time, the next page when the list is scrolled to its end
EPISODES_PAGE = 200
EPISODES_LIMIT = 5000
FEED_BYTES = 30 * 1024 * 1024
LISTS_SECONDS = 60 * 60 * 24
# the podcast tabs: subscribed shows and browse, a show opened in its tab as a folder
PODCAST_TITLE = 'Podcasts'
BROWSE_TITLE = 'Podcast Browse'
PODCAST_TABS = {PODCAST_TITLE: 'Subscribed podcasts', BROWSE_TITLE: 'Browse podcasts'}
SHOW_TABS = (PODCAST_TITLE, BROWSE_TITLE)
# the old tab, dropped at start
OLD_EPISODES_TITLE = 'Podcast Episodes'
# the same widths in and out of a show: the header does not jump
SHOW_COLUMNS = (('order', '#', 58), ('cover', '', 30), ('filename', 'podcast', 300),
                ('genre', 'author', 180), ('album', 'categories', 160), ('type', 'country', 60))
EPISODE_COLUMNS = (('order', '#', 58), ('cover', '', 30), ('filename', 'episode', 300),
                   ('genre', 'podcast', 180), ('album', 'date', 160), ('duration', 'length', 60))
# shows and episodes kept for their rows after a restart
SEEN_LIMIT = 5000
CATEGORY_LABEL = 'Category: '
NAME_LABEL = 'Name: '
TRENDING = 'Top podcasts'
MENU_GROUPS = (('Category', CATEGORY_LABEL),)
# stores to choose from: charts, genres and search by the store's country
COUNTRIES = (('au', 'Australia'), ('br', 'Brazil'), ('ca', 'Canada'), ('cn', 'China'),
             ('fr', 'France'), ('de', 'Germany'), ('in', 'India'), ('it', 'Italy'),
             ('jp', 'Japan'), ('kr', 'Korea'), ('mx', 'Mexico'), ('es', 'Spain'),
             ('se', 'Sweden'), ('tw', 'Taiwan'), ('gb', 'United Kingdom'),
             ('us', 'United States'))
EXTENSIONS = {'audio/mpeg': 'mp3', 'audio/mp3': 'mp3', 'audio/mp4': 'm4a',
              'audio/x-m4a': 'm4a', 'audio/m4a': 'm4a', 'audio/aac': 'aac',
              'audio/x-aac': 'aac', 'audio/ogg': 'ogg', 'audio/wav': 'wav',
              'audio/x-wav': 'wav'}
ITUNES = '{http://www.itunes.com/dtds/podcast-1.0.dtd}'


def is_podcast_tab(title):
    return title in PODCAST_TABS


def is_own_tab(title):
    # tabs with their own columns, not a playlist's
    return title in radio.RADIO_TABS or title in PODCAST_TABS


COUNTRY = None


def get_country():
    # chosen, else the Windows region's
    global COUNTRY
    if COUNTRY is None:
        COUNTRY = GetPreference('podcast_country') or get_region() or 'us'
    return COUNTRY


def get_region():
    try:
        buffer = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultGeoName(buffer, 85)\
                and re.fullmatch(r'[A-Za-z]{2}', buffer.value):
            return buffer.value.lower()
    except (AttributeError, OSError):
        pass
    return None


def set_country(code):
    global COUNTRY
    SetPreference('podcast_country', code)
    COUNTRY = code


def read_url(url, query=None, most=None):
    if query:
        url += '?' + urllib.parse.urlencode(query)
    request = urllib.request.Request(url)
    request.add_header('User-Agent', radio.USER_AGENT)
    # once more after a timeout or a server error: a chart's first read can stall
    for again in (True, False):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
                data = resp.read(most + 1) if most else resp.read()
            break
        except urllib.error.HTTPError as e:
            if e.code < 500 or again is False:
                raise
        except urllib.error.URLError as e:
            if not isinstance(e.reason, TimeoutError) or again is False:
                raise
        except TimeoutError:
            if again is False:
                raise
    if most and len(data) > most:
        raise ValueError('the feed is too large')
    return data


def read_json(url, query=None):
    return json.loads(read_url(url, query).decode('utf-8'))


def get_show_entry(v):
    # the genre names but the podcast root's
    genres = [name for name, id in zip(v.get('genres') or [], v.get('genreIds') or [])
              if id != PODCAST_GENRE]
    return dict(kind='show', url=v.get('feedUrl') or '',
                name=(v.get('collectionName') or v.get('trackName') or '').strip(),
                tags=(v.get('artistName') or '').strip(), country=', '.join(genres),
                codec=(v.get('country') or '')[:3], bitrate=0,
                favicon=v.get('artworkUrl600') or v.get('artworkUrl100') or '')


def get_shows(results):
    shows = [get_show_entry(v) for v in results if v.get('kind') == 'podcast']
    shows = [v for v in shows if v['url'].lower().startswith(('http://', 'https://'))]
    return unique_by_url(shows)


def unique_by_url(entries):
    # one row an address, the first kept: next and previous find the row by it
    seen, found = set(), []
    for v in entries:
        if v['url'] in seen:
            continue
        seen.add(v['url'])
        found.append(v)
    return found


def look_up(ids):
    # chart ids to shows, in the chart's order
    if len(ids) == 0:
        return []
    body = read_json(LOOKUP, dict(id=','.join(ids), entity='podcast', country=get_country()))
    by_id = dict((str(v.get('collectionId')), v) for v in body.get('results') or [])
    return get_shows([by_id[v] for v in ids if v in by_id])


def get_chart(country, genre=None):
    body = read_json(CHARTS.format(country=country, limit=SHOWS_LIMIT,
                                   genre=f'/genre={genre}' if genre else ''))
    entries = (body.get('feed') or {}).get('entry') or []
    if isinstance(entries, dict):
        entries = [entries]
    ids = [str(((v.get('id') or {}).get('attributes') or {}).get('im:id')) for v in entries]
    return look_up([v for v in ids if v and v != 'None'])


def find(**query):
    if query.get('q'):
        body = read_json(SEARCH, dict(media='podcast', entity='podcast', term=query['q'],
                                      limit=SHOWS_LIMIT, country=get_country()))
        return get_shows(body.get('results') or [])
    return get_chart(get_country(), query.get('genre'))


def find_name(text):
    return find(q=text)


def get_categories():
    # genres then sub genres, cached a day
    country = get_country()
    path = os.path.join(get_user_docapp_path(), 'podcast_lists.json')
    try:
        if time.time() - os.path.getmtime(path) < LISTS_SECONDS:
            with open(path, encoding='utf-8') as file:
                kept = json.load(file)
            if kept.get('country') == country:
                return [tuple(v) for v in kept['categories']]
    except (OSError, ValueError, KeyError):
        pass
    body = read_json(GENRES, dict(id=PODCAST_GENRE, cc=country))
    top = (body.get(PODCAST_GENRE) or {}).get('subgenres') or {}
    categories = [(k, v.get('name')) for k, v in top.items() if v.get('name')]
    for k, v in top.items():
        categories += [(kk, f'{v.get("name")} / {vv.get("name")}')
                       for kk, vv in (v.get('subgenres') or {}).items() if vv.get('name')]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as file:
            json.dump(dict(country=country, categories=categories), file, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return categories


def get_browse_choices():
    choices = [(TRENDING, dict())]
    choices += [(f'{CATEGORY_LABEL}{name}', dict(genre=id)) for id, name in get_categories()]
    return choices


def get_extension(kind, url):
    ext = EXTENSIONS.get((kind or '').lower().split(';')[0].strip())
    if ext is None:
        ext = os.path.splitext(urllib.parse.urlparse(url).path)[1][1:].lower()
    return ext if ext in ('mp3', 'm4a', 'aac', 'ogg', 'wav', 'mp4') else None


def get_duration_text(value):
    # itunes:duration as seconds or [h:]m:s
    try:
        parts = [float(v) for v in str(value or '').strip().split(':')]
    except ValueError:
        return ''
    seconds = 0.0
    for part in parts:
        if not math.isfinite(part) or part < 0:
            return ''
        seconds = seconds * 60 + part
    if not math.isfinite(seconds):
        return ''
    seconds = int(seconds)
    if seconds <= 0:
        return ''
    return f'{seconds // 60:02d}:{seconds % 60:02d}'


def get_published(text):
    try:
        ts = email.utils.parsedate_to_datetime(text.strip()).timestamp()
        return ts if ts > 0 else 0
    except (AttributeError, TypeError, ValueError, IndexError, OverflowError, OSError):
        return 0


def get_episodes(show):
    # from the RSS feed, newest first
    root = xml.etree.ElementTree.fromstring(read_url(show['url'], most=FEED_BYTES))
    channel = root.find('channel')
    if channel is None:
        raise ValueError('not an RSS feed')
    image = channel.find(f'{ITUNES}image')
    picture = image.get('href') if image is not None else ''
    episodes = []
    for item in channel.findall('item'):
        enclosure = item.find('enclosure')
        if enclosure is None:
            continue
        url = (enclosure.get('url') or '').strip()
        ext = get_extension(enclosure.get('type'), url)
        if ext is None or url.lower().startswith(('http://', 'https://')) is False:
            continue
        published = get_published(item.findtext('pubDate'))
        image = item.find(f'{ITUNES}image')
        episodes.append(dict(
            kind='episode', url=url, name=(item.findtext('title') or '').strip() or url,
            show=show['url'], tags=show.get('name', ''), ext=ext, published=published,
            country=time.strftime('%Y-%m-%d', time.localtime(published)) if published else '',
            codec=ext, bitrate=0, duration=get_duration_text(item.findtext(f'{ITUNES}duration')),
            favicon=(image.get('href') if image is not None else '') or picture
            or show.get('favicon', '')))
    episodes.sort(key=lambda v: v['published'], reverse=True)
    return unique_by_url(episodes)[:EPISODES_LIMIT]


# shows and episodes by address, from the settings
ENTRIES = None


def get_entries():
    global ENTRIES
    if ENTRIES is None:
        ENTRIES = dict(GetPreference('podcast_seen') or {})
        ENTRIES.update((v['url'], v) for v in GetPreference('podcast_subscribed') or [])
    return ENTRIES


def is_episode(url):
    # an episode's address: it ends and can be sought
    return (get_entry(url) or {}).get('kind') == 'episode'


def get_entry(url):
    return get_entries().get(url)


def remember(entries):
    # by address, the latest SEEN_LIMIT; subscribed shows kept apart
    seen = GetPreference('podcast_seen') or {}
    for entry in entries:
        old = seen.pop(entry['url'], None) or {}
        if old.get('file'):
            entry = dict(entry, file=old['file'])
        seen[entry['url']] = dict(entry)
    while len(seen) > SEEN_LIMIT:
        seen.pop(next(iter(seen)))
    SetPreference('podcast_seen', seen)
    global ENTRIES, FILES
    ENTRIES = None
    FILES = None


# downloaded files to their addresses; read every frame by the player's cover
FILES = None


def get_url_of_file(path):
    # None for any other file
    global FILES
    if path is None or path == '':
        return None
    if FILES is None:
        FILES = dict((os.path.normcase(v['file']), url) for url, v in get_entries().items()
                     if v.get('file'))
    return FILES.get(os.path.normcase(path))


def get_file(url):
    # a downloaded episode's file, None when not there
    path = (get_entry(url) or {}).get('file')
    return path if path and os.path.isfile(path) else None


def open_tab(listbox, title):
    index = [i for i, v in enumerate(listbox.innerList) if v.title == title]
    if len(index) == 0:
        selected = listbox.selectedList
        listbox.AddInnerList(title)
        listbox.SetSelectedList(selected)
        index = [len(listbox.innerList) - 1]
    inner = listbox.innerList[index[0]]
    # inside a show: its episode columns stay
    if is_inside_show(inner) is False:
        set_columns(inner, SHOW_COLUMNS)
    return index[0]


def set_columns(inner, wanted):
    if [v.key for v in inner.columns if v.show] == [key for key, _, _ in wanted]:
        return
    old = [v.key for v in inner.columns]
    radio.set_browse_columns(inner, wanted)
    new = [v.key for v in inner.columns]
    if old == new:
        return
    # the rows' values moved with their columns
    move = [old.index(key) for key in new]
    inner.items = [tuple(item[i] for i in move) for item in inner.items]
    if inner.filterCache:
        inner.filterCache = [tuple(item[i] for i in move) for item in inner.filterCache]
    sorted_column = getattr(inner, 'lastSortedColumn', None)
    if sorted_column and sorted_column[0] is not None:
        sorted_column[0] = new.index(old[sorted_column[0]])


def repair_tabs(listbox):
    # rows made again from their address or file
    for inner in listbox.innerList:
        if inner.title not in SHOW_TABS:
            continue
        inner.items = rebuild_rows(inner.items, inner.columns)
        back = getattr(inner, 'podcastBack', None)
        if back and back.get('columns') is not None:
            back['items'] = rebuild_rows(back.get('items') or [], back['columns'])
            back['selected'] = []
        inner.filterCache = None
        inner.filterQuery = None
        inner.selectedItems = []
    listbox.reInitBuffer = True


def rebuild_rows(items, columns):
    keys = [v.key for v in columns]
    rows, order = [], 0
    for item in items:
        values = [v for v in item if isinstance(v, str)]
        if BACK_PATH in values:
            rows.append(make_back_row(keys))
            continue
        url = next((v for v in values if get_entry(v) is not None), None)
        if url is None:
            url = next((get_url_of_file(v) for v in values
                        if is_podcast_file(v) and get_url_of_file(v)), None)
        if url is None:
            continue
        order += 1
        rows.append(make_row(get_entry(url), order, columns))
    return rows


def is_inside_show(inner):
    return inner.title in SHOW_TABS and getattr(inner, 'podcastShow', None) is not None


def is_show_list(inner):
    return inner.title in SHOW_TABS and getattr(inner, 'podcastShow', None) is None


def drop_old_tabs(listbox):
    # shows open in their own tab
    for index in reversed([i for i, v in enumerate(listbox.innerList)
                           if v.title == OLD_EPISODES_TITLE]):
        if len(listbox.innerList) == 1:
            break
        selected = listbox.innerList[listbox.selectedList]
        listbox.innerList.pop(index)
        if selected in listbox.innerList:
            listbox.selectedList = listbox.innerList.index(selected)
        else:
            listbox.selectedList = min(index, len(listbox.innerList) - 1)
    listbox.reInitBuffer = True


def make_row(entry, order, columns):
    # a downloaded episode as its file, else by its address
    path = get_file(entry['url']) if entry.get('kind') == 'episode' else None
    if path is None:
        return tuple(MakeMusicFileItem(entry['url'], order, columns))
    item = MakeMusicFileItem(path, order, columns)
    if item is None:
        return tuple(MakeMusicFileItem(entry['url'], order, columns))
    keys = [v.key for v in columns]
    shown = dict(filename=entry.get('name'), genre=entry.get('tags'),
                 album=entry.get('country'))
    item = list(item)
    for key, value in shown.items():
        if key in keys and value:
            item[keys.index(key)] = value
    return tuple(item)


def show_rows(listbox, title, entries, select=True):
    index = open_tab(listbox, title)
    inner = listbox.innerList[index]
    # a show left: the list replaces it
    if is_inside_show(inner):
        leave_show(inner)
        set_columns(inner, SHOW_COLUMNS)
    inner.items = [make_row(v, order, inner.columns) for order, v in enumerate(entries, 1)]
    inner.filterCache = None
    inner.filterQuery = None
    inner.selectedItems = []
    if select:
        listbox.SetSelectedList(index)
    listbox.reInitBuffer = True
    return inner


def show_found(mainpanel, shows, label):
    remember(shows)
    inner = show_rows(mainpanel.ListBox, BROWSE_TITLE, shows)
    inner.browseLabel = label
    # a new list from its top
    inner.rects.offset.y = 0
    mainpanel.ListTab.TabList.reInitBuffer = True
    radio.tell(mainpanel, f'{label}: {len(shows)} podcasts')


# label of the Browse query on its way: only the latest one is shown
BROWSING = None
BROWSING_SINCE = 0.0


def browse(mainpanel, label, work, query=None):
    # query on a thread, show in the Browse tab
    global BROWSING, BROWSING_SINCE
    BROWSING = label
    BROWSING_SINCE = time.time()
    radio.tell(mainpanel, f'Reading {label} ...')

    def run():
        try:
            shows, error = work(), None
        except (OSError, ValueError, http.client.HTTPException) as e:
            shows, error = None, str(e)
        wx.CallAfter(browsed, mainpanel, label, shows, error)

    threading.Thread(target=run, daemon=True).start()


def browsed(mainpanel, label, shows, error):
    global BROWSING
    if label != BROWSING:
        return
    BROWSING = None
    mainpanel.ListBox.reInitBuffer = True
    if error is not None:
        radio.tell(mainpanel, f'The podcast directory did not answer: {error}', True)
    else:
        show_found(mainpanel, shows, label)


# the row going back out of a show, as a folder's parent
BACK_PATH = 'podcast:back'


# a show's episodes read this session, newest first
EPISODES = {}


def open_show(mainpanel, url):
    # opened at once, its episodes filled in when read
    show = get_entry(url)
    listbox = mainpanel.ListBox
    inner = listbox.innerList[listbox.selectedList]
    if show is None or show.get('kind') != 'show' or is_show_list(inner) is False:
        return
    enter_show(mainpanel, inner, show)
    if url in EPISODES:
        fill_episodes(mainpanel, inner, show, EPISODES[url])
        return
    radio.tell(mainpanel, f'Reading episodes of {show["name"]} ...')
    read_episodes(mainpanel, inner, show)


# shows whose episodes are on their way, by when asked: the list shows a spinner
LOADING = {}
# no spinner for an answer quicker than this
LOADING_SHOWN = 0.15


def is_loading(inner):
    since = LOADING.get(getattr(inner, 'podcastShow', None)) if is_inside_show(inner) else None
    return since is not None and time.time() - since >= LOADING_SHOWN


def is_browsing(inner):
    return inner.title == BROWSE_TITLE and is_show_list(inner) and BROWSING is not None\
        and time.time() - BROWSING_SINCE >= LOADING_SHOWN


def read_episodes(mainpanel, inner, show):
    LOADING[show['url']] = time.time()

    def run():
        try:
            episodes, error = get_episodes(show), None
        except (OSError, ValueError, xml.etree.ElementTree.ParseError) as e:
            episodes, error = None, str(e)
        wx.CallAfter(opened, mainpanel, inner, show, episodes, error)

    threading.Thread(target=run, daemon=True).start()


def enter_show(mainpanel, inner, show):
    # the list kept to go back to; '..' alone till read
    listbox = mainpanel.ListBox
    inner.podcastBack = dict(
        items=list(inner.items), columns=inner.columns, selected=list(inner.selectedItems),
        y=inner.rects.offset.y, label=getattr(inner, 'browseLabel', None))
    inner.podcastShow = show['url']
    inner.podcastMore = False
    # the list's widths kept, column by column: the header does not move
    shown = [v.width for v in inner.columns if v.show]
    set_columns(inner, EPISODE_COLUMNS)
    for column, width in zip([v for v in inner.columns if v.show], shown):
        column.width = width
    inner.items = [make_back_row([v.key for v in inner.columns])]
    inner.browseLabel = f'{show["name"]}'
    inner.filterCache = None
    inner.filterQuery = None
    inner.selectedItems = []
    inner.rects.offset.y = 0
    listbox.reInitBuffer = True
    mainpanel.ListTab.TabList.reInitBuffer = True


def opened(mainpanel, inner, show, episodes, error):
    # still inside this show: gone back or another one opened meanwhile drops it
    listbox = mainpanel.ListBox
    LOADING.pop(show['url'], None)
    listbox.reInitBuffer = True
    here = inner in listbox.innerList and getattr(inner, 'podcastShow', None) == show['url']
    if error is not None:
        if here:
            radio.tell(mainpanel, f'The feed did not answer: {error}', True)
        return
    EPISODES[show['url']] = episodes
    if here:
        fill_episodes(mainpanel, inner, show, episodes)


def fill_episodes(mainpanel, inner, show, episodes):
    # the first page, under the parent row
    page = episodes[:EPISODES_PAGE]
    remember(page)
    inner.items = inner.items[:1] + [make_row(v, order, inner.columns)
                                     for order, v in enumerate(page, 1)]
    inner.podcastMore = len(episodes) > len(page)
    inner.filterCache = None
    mainpanel.ListBox.reInitBuffer = True
    radio.tell(mainpanel, f'{show["name"]}: {len(episodes)} episodes')


def more_episodes(mainpanel):
    # the next page, from those read
    listbox = mainpanel.ListBox
    inner = listbox.innerList[listbox.selectedList]
    if is_inside_show(inner) is False or getattr(inner, 'podcastMore', False) is False:
        return
    show = get_entry(inner.podcastShow) or {}
    episodes = EPISODES.get(inner.podcastShow)
    if episodes is None:
        # after a restart: read again, once
        inner.podcastMore = False
        if show.get('kind') == 'show':
            radio.tell(mainpanel, f'Reading episodes of {show["name"]} ...')

            def run():
                try:
                    found = get_episodes(show)
                except (OSError, ValueError, xml.etree.ElementTree.ParseError):
                    return
                EPISODES[show['url']] = found
                wx.CallAfter(more_read, mainpanel, inner, show['url'])
            threading.Thread(target=run, daemon=True).start()
        return
    offset = len(inner.items) - 1
    page = episodes[offset:offset + EPISODES_PAGE]
    remember(page)
    inner.items = list(inner.items) + [make_row(v, offset + order, inner.columns)
                                       for order, v in enumerate(page, 1)]
    inner.podcastMore = len(episodes) > offset + len(page)
    inner.filterCache = None
    listbox.reInitBuffer = True
    radio.tell(mainpanel, f'{show.get("name", "")}: {len(inner.items) - 1} of '
               f'{len(episodes)} episodes')


def more_read(mainpanel, inner, url):
    if inner in mainpanel.ListBox.innerList and getattr(inner, 'podcastShow', None) == url:
        inner.podcastMore = len(EPISODES[url]) > len(inner.items) - 1
        more_episodes(mainpanel)


def make_back_row(keys):
    import folders
    return folders.make_folder_row(BACK_PATH, folders.PARENT_NAME, '', keys)


def is_back_row(listbox, item, listIdx=None):
    inner = listbox.innerList[listbox.selectedList if listIdx is None else listIdx]
    if is_inside_show(inner) is False or item is None or item >= len(inner.items):
        return False
    return inner.items[item][[v.key for v in inner.columns].index('path')] == BACK_PATH


def leave_show(inner):
    back = getattr(inner, 'podcastBack', None) or {}
    inner.podcastShow = None
    inner.podcastBack = None
    if back.get('columns') is not None:
        inner.columns = back['columns']
    inner.items = back.get('items', [])
    inner.selectedItems = back.get('selected', [])
    inner.rects.offset.y = back.get('y', 0)
    inner.browseLabel = back.get('label')
    inner.filterCache = None
    inner.filterQuery = None
    return back


def go_back(mainpanel):
    # False when not in a show
    listbox = mainpanel.ListBox
    inner = listbox.innerList[listbox.selectedList]
    if is_inside_show(inner) is False:
        return False
    # the playing episode's file row stays as it is in the list it came from
    leave_show(inner)
    if inner.title == PODCAST_TITLE:
        # subscriptions changed inside the show
        selected, y = inner.selectedItems, inner.rects.offset.y
        show_rows(listbox, PODCAST_TITLE, get_subscribed())
        inner.selectedItems = [v for v in selected if v < len(inner.items)]
        inner.rects.offset.y = y
    listbox.reInitBuffer = True
    mainpanel.ListTab.TabList.reInitBuffer = True
    radio.tell(mainpanel, f'{PODCAST_TABS[inner.title]}: {len(inner.items)} podcasts')
    return True


def get_subscribed():
    return GetPreference('podcast_subscribed') or []


def get_subscribed_urls():
    return set(v['url'] for v in get_subscribed())


def show_subscribed(mainpanel):
    # from another tab: as left; chosen again: the list
    listbox = mainpanel.ListBox
    found = [i for i, v in enumerate(listbox.innerList) if v.title == PODCAST_TITLE]
    if found and is_inside_show(listbox.innerList[found[0]])\
            and listbox.selectedList != found[0]:
        listbox.SetSelectedList(found[0])
    else:
        show_rows(listbox, PODCAST_TITLE, get_subscribed())
    mainpanel.ListTab.TabList.reInitBuffer = True


def toggle_subscribed(mainpanel, url):
    shows = get_subscribed()
    if any(v['url'] == url for v in shows):
        shows = [v for v in shows if v['url'] != url]
        text = 'Unsubscribed'
    else:
        entry = get_entry(url)
        if entry is None or entry.get('kind') != 'show':
            return
        shows.append(dict(entry))
        text = 'Subscribed'
    SetPreference('podcast_subscribed', shows)
    global ENTRIES
    ENTRIES = None
    listbox = mainpanel.ListBox
    if is_show_list(listbox.innerList[listbox.selectedList])\
            and listbox.innerList[listbox.selectedList].title == PODCAST_TITLE:
        show_rows(listbox, PODCAST_TITLE, shows)
    listbox.reInitBuffer = True
    radio.tell(mainpanel, f'{text}: {(get_entry(url) or {}).get("name", url)}')


# files whose waveform is being made
WAVES = set()


def make_waveform(path):
    # the waveform alone, kept where an analysis keeps its early one
    mdx = mfeats.makemdx(path)
    if path in WAVES or is_podcast_file(path) is False or mdx is None\
            or mfeats.getby_mdx_wave(mdx) is not None:
        return
    WAVES.add(path)

    def run():
        try:
            made = mfeats.get_file_waveform(path)
            if made is not None:
                waveform, duration, channel = made
                mfeats.insert_mfeats_wave(mfeats.MFEATS(
                    mdx=mdx, path=path, duration=duration, waveform=waveform,
                    highlight=(0.0, 0.0), tempo=0.0, date=time.time(),
                    version=mfeats.MFEATS_VERSION, channel=channel, bit=16, error=0,
                    autogain=0.4))
        except (OSError, ValueError, sqlite3.Error):
            pass
        finally:
            WAVES.discard(path)
    threading.Thread(target=run, daemon=True).start()


def get_folder():
    # macroboxlib.is_podcast_file keeps these out of the analysis
    return os.path.join(get_user_docapp_path(), 'podcasts')


def get_file_name(entry):
    # date and title, readable in the player
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', ' ', entry.get('name') or '')
    name = re.sub(r'\s+', ' ', name).strip().rstrip('.')[:100] or 'episode'
    show = re.sub(r'[\\/:*?"<>|\x00-\x1f]', ' ', entry.get('tags') or '')
    show = re.sub(r'\s+', ' ', show).strip().rstrip('.')[:60] or 'podcast'
    date = entry.get('country') or ''
    tail = hashlib.sha1(entry['url'].encode('utf-8')).hexdigest()[:6]
    return os.path.join(get_folder(), show, f'{date} {name} {tail}.{entry["ext"]}'.strip())


# address: percent, for one download at a time
DOWNLOADING = {}


def download(mainpanel, url, play=False):
    # played when asked
    entry = get_entry(url)
    if entry is None or entry.get('kind') != 'episode':
        return False
    if get_file(url) is not None:
        downloaded(mainpanel, url, get_file(url), play)
        return True
    if url in DOWNLOADING:
        radio.tell(mainpanel, f'Downloading {entry["name"]} ...')
        return True
    DOWNLOADING[url] = 0
    get_download(mainpanel, url)
    radio.tell(mainpanel, f'Downloading {entry["name"]} ...')
    return True


def get_download(mainpanel, url):
    # started once; streams read it as it comes in
    entry = get_entry(url) or {}
    path = get_file_name(entry)
    DOWNLOADING.setdefault(url, 0)

    def progress(episode):
        DOWNLOADING[url] = int(episode.GetProgress() * 100)
        wx.CallAfter(tell_progress, mainpanel,
                     f'Downloading {entry.get("name", "")} {DOWNLOADING[url]}%')

    def done(episode, error):
        wx.CallAfter(finished, mainpanel, url, path, error, False)
    return episodecache.get(url, path, progress, done)


def open_stream(mainpanel, url):
    return episodecache.open_stream(get_download(mainpanel, url))


def is_seekable_to(url, share):
    # without ranges: as far as it has come
    episode = episodecache.FILES.get(url)
    if episode is None or episode.ranges or episode.size in (None, 0):
        return True
    return share <= episode.GetContiguous() / episode.size


def tell_progress(mainpanel, text):
    # the percent goes on in the status line, but over no other message
    status = getattr(mainpanel, 'StatusBox', None)
    alarm = getattr(status, 'alarm', None) if status is not None else None
    if alarm is None or str(alarm).startswith('Downloading'):
        radio.tell(mainpanel, text)


def finished(mainpanel, url, path, error, play):
    DOWNLOADING.pop(url, None)
    episodecache.FILES.pop(url, None)
    if error is not None:
        radio.tell(mainpanel, f'Not downloaded: {error}', True)
        return
    entry = dict(get_entry(url) or {}, file=path)
    remember([entry])
    downloaded(mainpanel, url, path, play)
    # streamed meanwhile: on to the file where it is
    if play is False:
        swap_to_file(mainpanel, url, path)
    make_waveform(path)
    prune(mainpanel, keep=(path,))


# downloaded episodes kept under a size, the least recently played removed first
LIMITS_GB = (1, 2, 5, 10)
DEFAULT_LIMIT_GB = 2


def get_limit_gb():
    value = GetPreference('podcast_limit_gb')
    return value if value in LIMITS_GB else DEFAULT_LIMIT_GB


def set_limit_gb(mainpanel, value):
    SetPreference('podcast_limit_gb', value)
    prune(mainpanel)


def touch(path):
    # last used now
    try:
        os.utime(path, None)
    except OSError:
        pass


def get_cached_files():
    # oldest first
    found = []
    for root, _, names in os.walk(get_folder()):
        for name in names:
            if name.endswith('.part'):
                continue
            path = os.path.join(root, name)
            try:
                stats = os.stat(path)
            except OSError:
                continue
            found.append((path, stats.st_size, stats.st_mtime))
    return sorted(found, key=lambda v: v[2])


def prune(mainpanel, keep=()):
    # oldest first till under the limit; playing and downloading stay
    files = get_cached_files()
    total = sum(size for _, size, _ in files)
    limit = get_limit_gb() * 1024 ** 3
    if total <= limit:
        return []
    kept = set(os.path.normcase(v) for v in keep)
    playing = getattr(mainpanel.PlayBox.cue, 'path', None)
    if playing:
        kept.add(os.path.normcase(playing))
    kept.update(os.path.normcase(get_file_name(get_entry(url) or {}))
                for url in DOWNLOADING if get_entry(url))
    removed = []
    for path, size, _ in files:
        if total <= limit:
            break
        if os.path.normcase(path) in kept or is_podcast_file(path) is False:
            continue
        url = get_url_of_file(path)
        mdx = mfeats.makemdx(path)
        try:
            os.remove(path)
        except OSError:
            continue
        try:
            mfeats.delete_mfeats_wave(mdx)
        except sqlite3.Error:
            pass
        total -= size
        removed.append((path, url))
        folder = os.path.dirname(path)
        if os.path.normcase(folder) != os.path.normcase(get_folder()):
            try:
                os.rmdir(folder)
            except OSError:
                pass
    if removed:
        forget_files(mainpanel, removed)
        radio.tell(mainpanel, f'{len(removed)} old episodes removed: downloads kept under '
                   f'{get_limit_gb()} GB')
    return removed


def forget_files(mainpanel, removed):
    # the entries lose their file; rows of a removed file go back to its address
    seen = GetPreference('podcast_seen') or {}
    for _, url in removed:
        if url in seen:
            seen[url].pop('file', None)
    SetPreference('podcast_seen', seen)
    global ENTRIES, FILES
    ENTRIES = None
    FILES = None
    by_path = dict((os.path.normcase(path), url) for path, url in removed if url)
    listbox = mainpanel.ListBox
    for inner in listbox.innerList:
        if inner.title not in SHOW_TABS:
            continue
        back = getattr(inner, 'podcastBack', None) or {}
        for rows, columns in ((inner.items, inner.columns), (inner.filterCache, inner.columns),
                              (back.get('items'), back.get('columns'))):
            if rows is None or len(rows) == 0 or columns is None:
                continue
            keys = [v.key for v in columns]
            pathIdx, orderIdx = keys.index('path'), keys.index('order')
            for i, item in enumerate(rows):
                url = by_path.get(os.path.normcase(str(item[pathIdx])))
                if url and get_entry(url):
                    rows[i] = make_row(get_entry(url), item[orderIdx], columns)
    listbox.reInitBuffer = True


# paused: swapped when played
SWAP_WAIT_MS = 1000


def swap_to_file(mainpanel, url, path):
    # streaming: on from the downloaded file
    playbox = mainpanel.PlayBox
    if playbox.cue.path != url or os.path.isfile(path) is False:
        return
    if playbox.IsPlaying() is False:
        wx.CallLater(SWAP_WAIT_MS, swap_to_file, mainpanel, url, path)
        return
    position = playbox.GetPositionTime() or 0.0
    touch(path)
    playbox.cue.path = path
    playbox.OnPlay()
    # after OnPlay, which starts from the top
    playbox.SetPositionTime(max(position, 0.0))
    radio.tell(mainpanel, f'Playing from the file: {(get_entry(url) or {}).get("name", "")}')


def stream(mainpanel, listbox, url):
    # played at once, downloaded meanwhile
    playbox = mainpanel.PlayBox
    inner = listbox.innerList[listbox.selectedList]
    keys = [v.key for v in inner.columns]
    found = [v for v in inner.items if v[keys.index('path')] == url]
    playbox.OnStop()
    playbox.cue.path = url
    if found:
        playbox.cue.order = found[0][keys.index('order')]
        playbox.cue.listId = inner.Id
    playbox.OnPlay()
    download(mainpanel, url)
    return True


def downloaded(mainpanel, url, path, play):
    # the rows of the episode become its file; then played when asked
    listbox = mainpanel.ListBox
    entry = get_entry(url)
    played = None
    for listIdx, inner in enumerate(listbox.innerList):
        if is_inside_show(inner) is False:
            continue
        keys = [v.key for v in inner.columns]
        pathIdx, orderIdx = keys.index('path'), keys.index('order')
        for rows in (inner.items, inner.filterCache):
            if rows is None or len(rows) == 0:
                continue
            for i, item in enumerate(rows):
                if item[pathIdx] == url:
                    rows[i] = make_row(entry, item[orderIdx], inner.columns)
                    # the selected tab's row played
                    if rows is inner.items and (played is None
                                                or listIdx == listbox.selectedList):
                        played = (listIdx, i)
    listbox.reInitBuffer = True
    radio.tell(mainpanel, f'Downloaded {entry["name"]}')
    if play is False:
        return
    playbox = mainpanel.PlayBox
    playbox.OnStop()
    if played is not None:
        inner = listbox.innerList[played[0]]
        item = inner.items[played[1]]
        playbox.cue.order = item[[v.key for v in inner.columns].index('order')]
        playbox.cue.listId = inner.Id
    playbox.cue.path = path
    playbox.OnPlay()


def open_row(mainpanel, listbox, url):
    # a show's episodes, or an episode played; False otherwise
    if url == BACK_PATH:
        return go_back(mainpanel)
    entry = get_entry(url)
    if entry is None:
        return False
    if entry.get('kind') == 'show':
        open_show(mainpanel, url)
        return True
    if entry.get('kind') == 'episode':
        if get_file(url) is not None:
            return download(mainpanel, url, play=True)
        return stream(mainpanel, listbox, url)
    return False
