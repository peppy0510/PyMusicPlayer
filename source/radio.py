# encoding: utf-8


'''
author: Taehong Kim
email: peppy0510@hotmail.com
'''


import audio
import copy
import ctypes
import hashlib
import io
import json
import mfeats
import numpy
import os
import pybass
import re
import threading
import unicodedata
import time
import urllib.parse
import urllib.request
import wx

from macroboxlib import GetPreference
from macroboxlib import ListBoxColumn
from macroboxlib import MakeMusicFileItem
from macroboxlib import SetPreference
from utilities import get_user_docapp_path


# internet radio as playlist rows: a station's path is its stream address
USER_AGENT = 'PyMusicPlayer/1.7.0 +https://github.com/peppy0510/PyMusicPlayer'
DIRECTORY = 'https://all.api.radio-browser.info/json'
TIMEOUT = 15
LISTS_SECONDS = 60 * 60 * 24
# one page of the directory; the next read when the list is scrolled to its end
STATIONS_LIMIT = 500
# the radio tabs: favorites and browse
RADIO_TITLE = 'Radio'
BROWSE_TITLE = 'Radio Browse'
# recently played stations, latest first
RECENT_TITLE = 'Radio Recent'
RECENT_LIMIT = 50
RADIO_TABS = {RADIO_TITLE: 'Favorite stations', RECENT_TITLE: 'Recent stations',
              BROWSE_TITLE: 'Browse stations'}
# browsed stations kept for their rows after a restart
SEEN_LIMIT = 10000
# browse tab columns: (key, title) shown, the rest hidden
BROWSE_COLUMNS = (('order', '#', 58), ('cover', '', 30), ('filename', 'station', 300),
                  ('genre', 'tags', 220), ('album', 'country', 60), ('type', 'codec', 60),
                  ('bitrate', 'kbps', 50))
# stream waveform for the player's waveform boxes
TRACE_SECONDS = 30
# station picture size cap
PICTURE_BYTES = 2 * 1024 * 1024
# 10 is BASS_ERROR_SSL, not in pybass
ERRORS = {2: 'the station did not answer the address', 10: 'HTTPS is not available',
          32: 'no network', 40: 'the station took too long to answer',
          41: 'a stream format BASS does not play (AAC or HLS needs a plugin)',
          44: 'a codec BASS does not have', -1: 'an unknown error'}


# broadcasters whose stream addresses expire: a fresh one from their web player's service
KBS_LIVE = 'https://cfpwwwapi.kbs.co.kr/api/v1/landing/live/channel_code/{code}'
KBS_CHANNELS = {'1radio': '21', '2radio': '22', '3radio': '23', '1fm': '24', '2fm': '25',
                'hanminjokradio': '26'}
SBS_LIVE = 'https://apis.sbs.co.kr/play-api/1.0/livestream/{pc}/{channel}?protocol=hls&ssl=Y'
MBC_LIVE = 'https://sminiplay.imbc.com/aacplay.ashx?agent=webapp&channel={channel}'


def read_text(url):
    request = urllib.request.Request(url)
    request.add_header('User-Agent', USER_AGENT)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
        return resp.read(1024 * 1024).decode('utf-8', 'replace')


def resolve_stream(url):
    '''a fresh signed address for a KBS, SBS or MBC station; None for any other'''
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().split(':')[0]
    parts = [v for v in parsed.path.split('/') if v]
    streams = [v[:-len('.stream')] for v in parts if v.endswith('.stream')]
    try:
        if host.endswith('.gscdn.kbs.co.kr'):
            code = KBS_CHANNELS.get(host.split('.')[0].split('-')[0])
            if code is None:
                return None
            body = json.loads(read_text(KBS_LIVE.format(code=code)))
            found = [v.get('service_url') for v in body.get('channel_item') or []
                     if v.get('media_type') == 'radio' and v.get('service_url')]
            return found[0] if found else None
        if host == 'radiolive.sbs.co.kr' and len(parts) >= 2 and streams:
            text = read_text(SBS_LIVE.format(pc=parts[0], channel=streams[0])).strip()
            return text if text.startswith(('http://', 'https://')) else None
        if host.endswith('.imbc.com') and streams:
            text = read_text(MBC_LIVE.format(channel=streams[0])).strip()
            return text if text.startswith(('http://', 'https://')) else None
    except (OSError, ValueError) as e:
        log_failure(url, url, f'no fresh address: {type(e).__name__} {e}')
    return None


def open_stream(url, decode=False):
    '''(handle, error) of a station's stream; blocks, called on the audio thread'''
    pybass.BASS_SetConfig(pybass.BASS_CONFIG_NET_PLAYLIST, 1)
    # an address signed for a while: a fresh one
    fresh = resolve_stream(url)
    address = fresh or url
    urls = [address]
    if address.lower().startswith('https://'):
        urls.append('http://' + address[len('https://'):])
    # null DOWNLOADPROC: ctypes refuses None
    handle, error = 0, None
    # through bass_fx tempo for key changes only: tempo drains the buffer
    tempo_create = audio.load_bass_fx_tempo()[0]
    for address in urls:
        try:
            handle = pybass.BASS_StreamCreateURL(
                address.encode('utf-8'), 0, pybass.BASS_STREAM_DECODE if tempo_create else 0,
                pybass.DOWNLOADPROC(), None)
        except Exception as e:
            handle, error = 0, -1
            log_failure(url, address, f'{type(e).__name__} {e}')
            continue
        if handle and tempo_create:
            # decode: for the mixer deck
            tempo = tempo_create(handle, audio.BASS_FX_FREESOURCE
                                 | (pybass.BASS_STREAM_DECODE if decode else 0))
            if tempo:
                return tempo, None
            pybass.BASS_StreamFree(handle)
            tempo_create = None
            handle = pybass.BASS_StreamCreateURL(
                address.encode('utf-8'), 0, pybass.BASS_STREAM_DECODE if decode else 0,
                pybass.DOWNLOADPROC(), None)
        if handle:
            return handle, None
        error = pybass.BASS_ErrorGetCode()
        log_failure(url, address, error)
    return 0, error


def get_stream_title(handle):
    # now playing from the stream metadata ('' without)
    if not handle:
        return ''
    # the station's own stream under the tempo one
    handle = audio.get_tempo_source(handle) or handle
    pointer = pybass.BASS_ChannelGetTags(handle, pybass.BASS_TAG_META)
    if not pointer:
        return ''
    text = ctypes.string_at(pointer)
    for encoding in ('utf-8', 'cp1252'):
        try:
            text = text.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return ''
    found = re.search(r"StreamTitle='(.*?)';", text)
    return found.group(1) if found else ''


class LiveTrace():

    '''last TRACE_SECONDS of the stream as waveform columns, newest last'''

    def __init__(self):
        self.Reset()

    def Reset(self, handle=0):
        self.handle = handle
        self.trace = numpy.zeros((0, 5), dtype=numpy.uint8)
        self.lap = None
        self.due = 0.0

    def Get(self, handle, playing):
        if not handle:
            return None
        if handle != self.handle:
            self.Reset(handle)
        if playing is False:
            self.lap = None
            return self.trace
        now = time.time()
        elapsed = 0.05 if self.lap is None else now - self.lap
        self.lap = now
        # after a stall, no more than the stream keeps
        self.due += min(max(elapsed, 0.0), 0.25)
        step = mfeats.WAVEFORM_COLUMN_SECONDS
        count = int(self.due / step)
        if count == 0:
            return self.trace
        self.due -= count * step
        info = pybass.BASS_CHANNELINFO()
        pybass.BASS_ChannelGetInfo(handle, ctypes.byref(info))
        fs, chans = info.freq, max(info.chans, 1)
        if fs <= 0:
            return self.trace
        frames = count * max(int(fs * step), 1)
        data = numpy.zeros(frames * chans, dtype=numpy.float32)
        got = audio.get_channel_data(
            handle, data.ctypes.data_as(ctypes.c_void_p),
            (frames * chans * 4) | pybass.BASS_DATA_FLOAT)
        if got in (-1, 0xFFFFFFFF) or got <= 0:
            return self.trace
        mono = data[:got // 4 // chans * chans].reshape(-1, chans).mean(axis=1)
        columns = mfeats.get_live_waveform_columns(mono, fs)
        most = int(TRACE_SECONDS / step)
        self.trace = numpy.vstack([self.trace, columns])[-most:]
        return self.trace


def get_saved_stations():
    return GetPreference('radio_stations') or []


# stations cached from the settings, reread after a save
STATIONS = None


def get_station(url):
    # a saved station, else a browsed one
    global STATIONS
    if STATIONS is None:
        STATIONS = dict(GetPreference('radio_seen') or {})
        STATIONS.update((v.get('url'), v) for v in get_saved_stations())
    if url in STATIONS:
        return STATIONS[url]
    # a podcast's show or episode
    import podcast
    return podcast.get_entry(url)


def forget_stations():
    global STATIONS
    STATIONS = None


def remember_stations(stations):
    # browsed stations by address, the latest SEEN_LIMIT
    seen = GetPreference('radio_seen') or {}
    for station in stations:
        seen.pop(station['url'], None)
        seen[station['url']] = dict(station)
    while len(seen) > SEEN_LIMIT:
        seen.pop(next(iter(seen)))
    SetPreference('radio_seen', seen)
    forget_stations()


def keep_station(station):
    # keep a played station once
    stations = get_saved_stations()
    if any(v.get('url') == station['url'] for v in stations):
        return
    stations.append(dict(station))
    SetPreference('radio_stations', stations)
    forget_stations()


def keep_favicon(url, favicon):
    # saved stations keep their picture address
    stations = get_saved_stations()
    for v in stations:
        if v.get('url') == url:
            v['favicon'] = favicon
    SetPreference('radio_stations', stations)
    forget_stations()


def find_favicon(url):
    # directory picture for a stream address ('' when none)
    try:
        found = read_directory('stations/byurl', dict(url=url))
    except Exception:
        return ''
    return next((v.get('favicon') for v in found if v.get('favicon')), '')


def fetch_picture(url):
    '''station favicon bytes or None; blocks, called on threads'''
    station = get_station(url) or {}
    favicon = station.get('favicon')
    if favicon is None:
        favicon = find_favicon(url)
        wx.CallAfter(keep_favicon, url, favicon)
    return read_picture(favicon)


PICTURES = {}


def get_picture(url):
    # station cover read once on a thread, None till then
    if url not in PICTURES:
        PICTURES[url] = None

        def work():
            PICTURES[url] = fetch_picture(url)
        threading.Thread(target=work, daemon=True).start()
    return PICTURES[url]


# pictures kept no larger than this side: a podcast's 3000 px artwork read fast for its rows
PICTURE_SIDE = 600
# a cached picture over this size is made smaller once, when read
PICTURE_KEPT_BYTES = 256 * 1024
# one download a picture address at a time; the others wait and read it cached
PICTURE_LOCKS = {}


def shrink_picture(data):
    '''the picture no larger than PICTURE_SIDE, as PNG with its transparency, else JPEG;
    the bytes as they were when smaller or unreadable'''
    from PIL import Image
    try:
        picture = Image.open(io.BytesIO(data))
        if max(picture.size) <= PICTURE_SIDE:
            return data
        picture.load()
        alpha = picture.mode in ('RGBA', 'LA', 'PA') or 'transparency' in picture.info
        picture = picture.convert('RGBA' if alpha else 'RGB')
        picture.thumbnail((PICTURE_SIDE, PICTURE_SIDE), Image.LANCZOS)
        buf = io.BytesIO()
        if alpha:
            picture.save(buf, 'PNG')
        else:
            picture.save(buf, 'JPEG', quality=90)
        return buf.getvalue()
    except (OSError, ValueError, SyntaxError):
        return data


def write_picture(path, data):
    # whole or not at all: another thread may read it meanwhile
    part = f'{path}.{threading.get_ident()}.part'
    with open(part, 'wb') as file:
        file.write(data)
    os.replace(part, path)


def read_picture(url):
    '''picture bytes by address, cached in the covers folder'''
    if not url or not url.lower().startswith(('http://', 'https://')):
        return None
    folder = os.path.join(get_user_docapp_path(), 'covers', 'radio')
    path = os.path.join(folder, hashlib.sha1(url.encode('utf-8')).hexdigest())
    with PICTURE_LOCKS.setdefault(url, threading.Lock()):
        try:
            with open(path, 'rb') as file:
                data = file.read() or None
            if data is not None and len(data) > PICTURE_KEPT_BYTES:
                smaller = shrink_picture(data)
                if len(smaller) < len(data):
                    data = smaller
                    write_picture(path, data)
            return data
        except OSError:
            pass
        request = urllib.request.Request(url)
        request.add_header('User-Agent', USER_AGENT)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
                data = resp.read(PICTURE_BYTES + 1)
        except (OSError, ValueError):
            return None
        if not data or len(data) > PICTURE_BYTES:
            return None
        data = shrink_picture(data)
        os.makedirs(folder, exist_ok=True)
        write_picture(path, data)
        return data


def log_failure(url, address, error):
    # log what failed to play (radio.log)
    station = get_station(url) or {}
    try:
        with open(os.path.join(get_user_docapp_path(), 'radio.log'), 'a',
                  encoding='utf-8') as file:
            file.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} error {error} codec '
                       f'{station.get("codec", "")} | {station.get("name", "")} | {address}\n')
    except OSError:
        pass


def open_tab(listbox, title):
    # tab index, made when missing
    index = [i for i, v in enumerate(listbox.innerList) if v.title == title]
    if not index:
        selected = listbox.selectedList
        listbox.AddInnerList(title)
        listbox.SetSelectedList(selected)
        index = [len(listbox.innerList) - 1]
    ensure_station_columns(listbox)
    return index[0]


def ensure_station_columns(listbox, rebuild=False):
    '''radio tabs with station columns only'''
    wanted = [key for key, _, _ in BROWSE_COLUMNS]
    for inner in listbox.innerList:
        if inner.title not in RADIO_TABS:
            continue
        if [v.key for v in inner.columns if v.show] != wanted:
            set_browse_columns(inner)
        elif rebuild is False:
            continue
        # rows rebuilt from their http address
        paths = [next((v for v in item if isinstance(v, str)
                       and v.startswith(('http://', 'https://'))), None) for item in inner.items]
        inner.items = [tuple(MakeMusicFileItem(path, order, inner.columns))
                       for order, path in enumerate([v for v in paths if v], 1)]
        inner.filterCache = None
    listbox.reInitBuffer = True


def get_favorite_urls(listbox):
    # addresses in the Favorites tab
    for inner in listbox.innerList:
        if inner.title == RADIO_TITLE:
            pathIdx = [v.key for v in inner.columns].index('path')
            return set(item[pathIdx] for item in inner.items)
    return set()


def get_station_rows(inner, stations):
    # station rows for a tab
    return [tuple(MakeMusicFileItem(v['url'], order, inner.columns))
            for order, v in enumerate(stations, 1)]


def set_browse_columns(inner, wanted=BROWSE_COLUMNS):
    # station, tags, country, codec, bitrate; set before the rows are made
    # copies: tabs can share column objects
    shown = dict((key, (title, width)) for key, title, width in wanted)
    order = [key for key, _, _ in wanted]
    columns = [copy.deepcopy(v) for v in sorted(
        inner.columns, key=lambda v: order.index(v.key) if v.key in shown else len(order))]
    for column in columns:
        column.show = column.key in shown
        if column.key in shown:
            column.title, column.width = shown[column.key]
    inner.columns = columns


def repair_playlist_columns(listbox):
    '''restore a playlist's columns sorted as a station's'''
    station = [key for key, _, _ in BROWSE_COLUMNS]
    default = GetPreference('columns') or ListBoxColumn()
    by_key = dict((v.key, v) for v in default)
    import podcast
    for inner in listbox.innerList:
        if podcast.is_own_tab(inner.title):
            continue
        keys = [v.key for v in inner.columns]
        if keys[:len(station)] != station or set(keys) != set(by_key):
            continue
        inner.columns = [copy.deepcopy(by_key[v.key]) for v in default]
        inner.filterCache = None
    listbox.reInitBuffer = True


def show_found(mainpanel, stations, label, query=None):
    '''browsed stations in the Browse tab, selected'''
    remember_stations(stations)
    listbox = mainpanel.ListBox
    index = open_tab(listbox, BROWSE_TITLE)
    inner = listbox.innerList[index]
    set_browse_columns(inner)
    inner.items = get_station_rows(inner, stations)
    # kept with the tab: what its rows are
    inner.browseLabel = label
    # its query and whether the directory has more of it
    inner.browseQuery = query
    inner.browseMore = query is not None and len(stations) >= STATIONS_LIMIT
    # a new list from its top
    inner.rects.offset.y = 0
    inner.filterCache = None
    inner.filterQuery = None
    inner.selectedItems = []
    listbox.SetSelectedList(index)
    listbox.reInitBuffer = True
    mainpanel.ListTab.TabList.reInitBuffer = True
    tell(mainpanel, f'{label}: {len(stations)} stations')


# label of the Browse query on its way: only the latest one is shown
BROWSING = None
BROWSING_SINCE = 0.0
# no spinner for an answer quicker than this
LOADING_SHOWN = 0.15


def is_browsing(inner):
    '''the Browse tab with its directory query on the way'''
    return inner.title == BROWSE_TITLE and BROWSING is not None\
        and time.time() - BROWSING_SINCE >= LOADING_SHOWN


def browse(mainpanel, label, work, query=None):
    # query on a thread, show in the Browse tab
    global BROWSING, BROWSING_SINCE
    BROWSING = label
    BROWSING_SINCE = time.time()
    tell(mainpanel, f'Reading {label} ...')

    def run():
        try:
            stations, error = work(), None
        except Exception as e:
            stations, error = None, str(e)
        wx.CallAfter(browsed, mainpanel, label, stations, error, query)

    threading.Thread(target=run, daemon=True).start()


def browsed(mainpanel, label, stations, error, query=None):
    # an older query's answer dropped
    global BROWSING
    if label != BROWSING:
        return
    BROWSING = None
    mainpanel.ListBox.reInitBuffer = True
    if error is not None:
        tell(mainpanel, f'The directory did not answer: {error}', True)
    else:
        show_found(mainpanel, stations, label, query)


# label of the next page on its way
EXTENDING = None


def browse_more(mainpanel):
    '''the next page of the Browse tab's query, added under its rows'''
    global EXTENDING
    listbox = mainpanel.ListBox
    inner = listbox.innerList[listbox.selectedList]
    query = getattr(inner, 'browseQuery', None)
    if inner.title != BROWSE_TITLE or query is None or getattr(inner, 'browseMore', False) is False\
            or EXTENDING is not None or BROWSING is not None:
        return
    label, offset = inner.browseLabel, len(inner.items)
    EXTENDING = label
    tell(mainpanel, f'Reading more of {label} ...')

    def run():
        try:
            stations, error = get_stations(**dict(query, offset=offset)), None
        except (OSError, ValueError) as e:
            stations, error = None, str(e)
        wx.CallAfter(extended, mainpanel, label, offset, stations, error)

    threading.Thread(target=run, daemon=True).start()


def extended(mainpanel, label, offset, stations, error):
    global EXTENDING
    EXTENDING = None
    listbox = mainpanel.ListBox
    found = [v for v in listbox.innerList if v.title == BROWSE_TITLE]
    # another query shown meanwhile
    if not found or getattr(found[0], 'browseLabel', None) != label\
            or len(found[0].items) != offset:
        return
    inner = found[0]
    if error is not None:
        # not again on every scroll: choosing the list again reads it anew
        inner.browseMore = False
        tell(mainpanel, f'The directory did not answer: {error}', True)
        return
    pathIdx = [v.key for v in inner.columns].index('path')
    there = set(item[pathIdx] for item in inner.items)
    added = [v for v in stations if v['url'] not in there]
    remember_stations(added)
    rows = [tuple(MakeMusicFileItem(v['url'], offset + order, inner.columns))
            for order, v in enumerate(added, 1)]
    inner.items = list(inner.items) + rows
    inner.browseMore = len(stations) >= STATIONS_LIMIT and len(added) > 0
    inner.filterCache = None
    listbox.reInitBuffer = True
    tell(mainpanel, f'{label}: {len(inner.items)} stations')


def tell(mainpanel, text, warn=False):
    # in the status line
    status = getattr(mainpanel, 'StatusBox', None)
    if status:
        status.alarm = text
        status.alarm_color = 'red' if warn else 'blue'


def add_favorites(mainpanel, stations):
    # keep stations and add them to Favorites, once each
    listbox = mainpanel.ListBox
    index = open_tab(listbox, RADIO_TITLE)
    inner = listbox.innerList[index]
    pathIdx = [v.key for v in inner.columns].index('path')
    there = set(item[pathIdx] for item in inner.items)
    added = [v for v in stations if v['url'] not in there]
    for station in added:
        keep_station(station)
    rows = [tuple(MakeMusicFileItem(v['url'], len(inner.items) + order, inner.columns))
            for order, v in enumerate(added, 1)]
    inner.items = list(inner.items) + rows
    inner.filterCache = None
    listbox.reInitBuffer = True
    mainpanel.ListTab.TabList.reInitBuffer = True
    tell(mainpanel, f'{len(added)} added to {RADIO_TABS[RADIO_TITLE]}')


def remove_favorites(mainpanel, urls):
    # remove from Favorites and renumber
    listbox = mainpanel.ListBox
    index = [i for i, v in enumerate(listbox.innerList) if v.title == RADIO_TITLE]
    if not index:
        return
    inner = listbox.innerList[index[0]]
    keys = [v.key for v in inner.columns]
    pathIdx, orderIdx = keys.index('path'), keys.index('order') if 'order' in keys else None
    kept = [item for item in inner.items if item[pathIdx] not in set(urls)]
    removed = len(inner.items) - len(kept)
    if orderIdx is not None:
        kept = [item[:orderIdx] + (order,) + item[orderIdx + 1:]
                for order, item in enumerate(kept, 1)]
    inner.items = kept
    inner.filterCache = None
    inner.selectedItems = []
    listbox.reInitBuffer = True
    mainpanel.ListTab.TabList.reInitBuffer = True
    tell(mainpanel, f'{removed} removed from {RADIO_TABS[RADIO_TITLE]}')


def note_recent(url):
    # played station first in recent, the latest RECENT_LIMIT
    import podcast
    if podcast.get_entry(url) is not None:
        return
    urls = [v for v in (GetPreference('recent_stations') or []) if v != url]
    SetPreference('recent_stations', [url] + urls[:RECENT_LIMIT - 1])


def show_recent(mainpanel):
    '''recent stations, latest first, selected'''
    listbox = mainpanel.ListBox
    index = open_tab(listbox, RECENT_TITLE)
    inner = listbox.innerList[index]
    stations = [get_station(v) or dict(url=v, name=v)
                for v in (GetPreference('recent_stations') or [])]
    inner.items = get_station_rows(inner, stations)
    inner.filterCache = None
    inner.selectedItems = []
    listbox.SetSelectedList(index)
    listbox.reInitBuffer = True


def toggle_favorite(mainpanel, url):
    # browse row star: toggle favorite
    if url in get_favorite_urls(mainpanel.ListBox):
        remove_favorites(mainpanel, [url])
    else:
        add_favorites(mainpanel, [get_station(url) or dict(url=url, name=url)])


def add_url(mainpanel):
    # add a station by its address to favorites
    url = wx.GetTextFromUser('Stream URL (http or https)', 'Add Station', '', mainpanel)
    url = url.strip()
    if not url.lower().startswith(('http://', 'https://')):
        return
    name = wx.GetTextFromUser('Name', 'Add Station', '', mainpanel).strip()
    add_favorites(mainpanel, [dict(name=name or url, url=url, tags='', bitrate=0)])


# station counts by browse label, for the chooser menu
COUNTS = {}
GENRE_LABEL = 'Genre: '
COUNTRY_LABEL = 'Country: '
# chooser menu: the most stations first, then the rest by name in groups
MENU_TOP = 20
GENRES_LIMIT = 300
MENU_GROUPS = (('Genre', GENRE_LABEL), ('Country', COUNTRY_LABEL))


def get_browse_choices():
    '''[(label, query)] to browse by'''
    genres, countries = get_lists()
    choices = [('Top voted', dict())]
    choices += [(f'{GENRE_LABEL}{name}', dict(tag=name, tagExact='true'))
                for name, _ in genres[:GENRES_LIMIT]]
    # countries by the short names Windows has for their codes
    countries = [(get_country_name(code) or name, count, code, name)
                 for name, count, code in countries]
    choices += [(f'{COUNTRY_LABEL}{shown}',
                 dict(countrycode=code) if code else dict(country=name, countryExact='true'))
                for shown, _, code, name in countries]
    COUNTS.update((f'{GENRE_LABEL}{name}', count) for name, count in genres[:GENRES_LIMIT])
    COUNTS.update((f'{COUNTRY_LABEL}{shown}', count) for shown, count, _, _ in countries)
    return choices


COUNTRY_NAMES = {}


def get_country_name(code):
    '''a country's short name in the Windows language ('Korea'), None when unknown'''
    if not code:
        return None
    if code not in COUNTRY_NAMES:
        name = None
        try:
            buffer = ctypes.create_unicode_buffer(256)
            # GEO_FRIENDLYNAME
            if ctypes.windll.kernel32.GetGeoInfoEx(code.upper(), 8, buffer, 256):
                name = buffer.value or None
        except (AttributeError, OSError):
            pass
        COUNTRY_NAMES[code] = name
    return COUNTRY_NAMES[code]


# Hangul initials for grouping by the first sound
HANGUL_INITIALS = ''.join(chr(v) for v in (
    0x3131, 0x3132, 0x3134, 0x3137, 0x3138, 0x3139, 0x3141, 0x3142, 0x3143, 0x3145, 0x3146,
    0x3147, 0x3148, 0x3149, 0x314A, 0x314B, 0x314C, 0x314D, 0x314E))
# doubled initials under their single ones
HANGUL_GROUPS = dict((chr(a), chr(b)) for a, b in (
    (0x3132, 0x3131), (0x3138, 0x3137), (0x3143, 0x3142), (0x3146, 0x3145), (0x3149, 0x3148)))


def get_initial(name):
    # the letter a name is found under: 'The' skipped, Hangul by its first sound
    name = name.strip()
    if name.lower().startswith('the '):
        name = name[4:].strip()
    if not name:
        return '#'
    first = name[0]
    if '\uac00' <= first <= '\ud7a3':
        initial = HANGUL_INITIALS[(ord(first) - 0xAC00) // 588]
        return HANGUL_GROUPS.get(initial, initial)
    first = unicodedata.normalize('NFKD', first)[0].upper()
    return first if first.isalpha() else '#'


def get_menu_groups(labels, prefix):
    '''(top, [(title, labels)]) of the labels under a prefix, for submenus'''
    found = [v for v in labels if v.startswith(prefix)]
    top = found[:MENU_TOP]
    groups = {}
    for label in found:
        groups.setdefault(get_initial(label[len(prefix):]), []).append(label)
    for chunk in groups.values():
        chunk.sort(key=lambda v: get_sort_name(v[len(prefix):]))
    # letters in order, then Hangul, '#' last
    order = sorted(groups, key=lambda v: (v == '#', v))
    return top, [(v, groups[v]) for v in order]


def get_sort_name(name):
    name = name.strip().lower()
    return name[4:] if name.startswith('the ') else name


def read_directory(path, query=None):
    url = f'{DIRECTORY}/{path}'
    if query:
        url += '?' + urllib.parse.urlencode(query)
    request = urllib.request.Request(url)
    request.add_header('User-Agent', USER_AGENT)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8'))


def get_lists():
    '''(genres, countries) of the directory, cached a day'''
    path = os.path.join(get_user_docapp_path(), 'radio_lists.json')
    try:
        if time.time() - os.path.getmtime(path) < LISTS_SECONDS:
            with open(path, encoding='utf-8') as file:
                kept = json.load(file)
            return kept['genres'], kept['countries']
    except (OSError, ValueError, KeyError):
        pass
    tags = read_directory('tags', dict(order='stationcount', reverse='true', limit=300,
                                       hidebroken='true'))
    countries = read_directory('countries', dict(order='stationcount', reverse='true',
                                                 hidebroken='true'))
    genres = [(v['name'], v['stationcount']) for v in tags if v.get('name')]
    countries = [(v['name'], v['stationcount'], v.get('iso_3166_1', ''))
                 for v in countries if v.get('name')]
    with open(path, 'w', encoding='utf-8') as file:
        json.dump(dict(genres=genres, countries=countries), file)
    return genres, countries


def get_stations(**query):
    '''[station] for a genre, country or name, most voted first'''
    query.update(limit=STATIONS_LIMIT, hidebroken='true', order='votes', reverse='true')
    body = read_directory('stations/search', query)
    return [dict(name=v.get('name', '').strip(), url=v.get('url_resolved') or v.get('url', ''),
                 tags=v.get('tags', ''), bitrate=v.get('bitrate', 0),
                 country=v.get('countrycode', ''), favicon=v.get('favicon', '') or '',
                 codec=('HLS' if v.get('hls') else v.get('codec', '')))
            for v in unique_by_url(body) if v.get('url_resolved') or v.get('url')]


def unique_by_url(stations):
    # the directory lists one stream more than once: the first kept
    seen, found = set(), []
    for v in stations:
        url = v.get('url_resolved') or v.get('url')
        if url in seen:
            continue
        seen.add(url)
        found.append(v)
    return found


def find(**query):
    return get_stations(**query)


def find_name(text):
    return get_stations(name=text)
