# encoding: utf-8


'''
author: Taehong Kim
email: peppy0510@hotmail.com
'''


import audio
import ctypes
import http.client
import os
import pybass
import radio
import threading
import time
import urllib.request


# an episode downloaded once and played from its file as it comes in
CHUNK = 256 * 1024
# a read waits this long for its bytes, then the stream ends
READ_WAIT = 60.0
# without ranges, chunks past what has come in in order that a read still waits for
ORDER_AHEAD = 4
# the first answer, telling the length and whether ranges are served
OPEN_WAIT = 20.0
TIMEOUT = 20


class EpisodeFile():

    # one episode's download, the wanted chunks first

    def __init__(self, url, path, on_progress=None, on_done=None):
        self.url, self.path = url, path
        self.on_progress, self.on_done = on_progress, on_done
        self.size = None
        self.chunks = None
        # ranges served: any chunk asked for; else from the start in order
        self.ranges = True
        self.want = 0
        self.error = None
        self.done = False
        self.stopped = False
        self.cond = threading.Condition()
        self.thread = None
        self.lock = threading.Lock()

    def Start(self):
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self.Run, name='episode', daemon=True)
                self.thread.start()

    def Stop(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()

    def GetProgress(self):
        # the share downloaded, 0 to 1
        with self.cond:
            if self.chunks is None or len(self.chunks) == 0:
                return 0.0
            return sum(self.chunks) / len(self.chunks)

    def GetContiguous(self):
        # bytes in order from the start
        with self.cond:
            if self.chunks is None or len(self.chunks) == 0:
                return 0
            for index, have in enumerate(self.chunks):
                if have == 0:
                    return index * CHUNK
            return self.size

    def Request(self, start):
        # where the first answer came from: an inserted ad the same in every part
        request = urllib.request.Request(getattr(self, 'final_url', None) or self.url)
        request.add_header('User-Agent', radio.USER_AGENT)
        if start is not None:
            request.add_header('Range', f'bytes={start}-')
        return urllib.request.urlopen(request, timeout=TIMEOUT)

    def Run(self):
        try:
            self.Fetch()
        except (OSError, ValueError, http.client.HTTPException) as e:
            with self.cond:
                self.error = f'{type(e).__name__} {e}'
                self.cond.notify_all()
            if self.on_done is not None:
                self.on_done(self, self.error)

    def Fetch(self):
        resp = self.Request(0)
        self.final_url = resp.geturl()
        status = getattr(resp, 'status', 200)
        if status == 206:
            total = (resp.headers.get('Content-Range') or '').rpartition('/')[2]
            size = int(total) if total.isdigit() else None
        else:
            self.ranges = False
            length = resp.headers.get('Content-Length')
            size = int(length) if length and length.isdigit() else None
        if size is None or size == 0:
            resp.close()
            raise ValueError('the episode tells no length')
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, 'wb') as file:
            file.truncate(size)
        with self.cond:
            self.size = size
            self.chunks = bytearray((size + CHUNK - 1) // CHUNK)
            self.cond.notify_all()
        with open(self.path, 'r+b') as file:
            self.Take(resp, 0, file)
            while True:
                start = self.NextMissing()
                if start is None or self.stopped:
                    break
                if self.ranges is False:
                    # no ranges: the whole file again, kept from where it broke
                    resp = self.Request(None)
                    self.Take(resp, 0, file, skip_known=True)
                else:
                    resp = self.Request(start * CHUNK)
                    # a server that stopped honouring Range sends the file from 0
                    if getattr(resp, 'status', 200) != 206:
                        self.ranges = False
                        self.Take(resp, 0, file, skip_known=True)
                    else:
                        self.Take(resp, start, file)
        if self.stopped:
            return
        with self.cond:
            self.done = True
            self.cond.notify_all()
        if self.on_done is not None:
            self.on_done(self, None)

    def NextMissing(self):
        # the first chunk missing from the one wanted on, then from the start
        with self.cond:
            count = len(self.chunks)
            for step in range(count):
                index = (self.want + step) % count
                if self.chunks[index] == 0:
                    return index
            return None

    def Take(self, resp, index, file, skip_known=False):
        # till a wanted chunk is elsewhere
        told = 0.0
        try:
            while index < len(self.chunks) and self.stopped is False:
                data = b''
                need = min(CHUNK, self.size - index * CHUNK)
                while len(data) < need:
                    part = resp.read(need - len(data))
                    if len(part) == 0:
                        break
                    data += part
                if len(data) < need:
                    raise OSError('the download broke off')
                with self.cond:
                    known = self.chunks[index]
                if skip_known is False or known == 0:
                    file.seek(index * CHUNK)
                    file.write(data)
                    file.flush()
                    with self.cond:
                        self.chunks[index] = 1
                        self.cond.notify_all()
                index += 1
                if self.on_progress is not None and time.time() - told > 0.5:
                    told = time.time()
                    self.on_progress(self)
                # the play sought elsewhere: that part asked for now
                with self.cond:
                    jumped = self.ranges and self.chunks[self.want] == 0\
                        and (self.want < index or self.want > index + 1)
                if jumped:
                    return
        finally:
            resp.close()

    def WaitOpen(self, seconds=OPEN_WAIT):
        # the length known, the file made; False on an error or a timeout
        end = time.time() + seconds
        with self.cond:
            while self.size is None and self.error is None:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)
            return self.error is None

    def ReadAt(self, file, offset, length):
        # waits for the bytes; b'' at the end or given up
        if self.size is None or offset < 0 or offset >= self.size or length <= 0:
            return b''
        index = offset // CHUNK
        end = time.time() + READ_WAIT
        with self.cond:
            # no ranges: far ahead comes last, not waited for (BASS reads the end for a tag)
            if self.ranges is False and self.chunks[index] == 0\
                    and index > self.GetContiguous() // CHUNK + ORDER_AHEAD:
                return b''
            if self.chunks[index] == 0:
                self.want = index
                self.cond.notify_all()
            while self.chunks[index] == 0:
                left = end - time.time()
                if left <= 0 or self.error is not None or self.stopped:
                    return b''
                self.cond.wait(min(left, 0.5))
            # as far as the chunks come in a row
            last = index
            stop = min(len(self.chunks), (offset + length + CHUNK - 1) // CHUNK)
            while last + 1 < stop and self.chunks[last + 1]:
                last += 1
        size = min(length, (last + 1) * CHUNK - offset, self.size - offset)
        file.seek(offset)
        return file.read(size)

    def Want(self, offset):
        with self.cond:
            if not self.chunks:
                return
            self.want = max(0, min(offset // CHUNK, len(self.chunks) - 1))
            self.cond.notify_all()


# the downloads by address, and the streams reading them by handle
FILES = {}
STREAMS = {}


def get(url, path, on_progress=None, on_done=None):
    # started once
    episode = FILES.get(url)
    if episode is None or episode.error is not None or episode.stopped:
        episode = FILES[url] = EpisodeFile(url, path, on_progress, on_done)
    episode.Start()
    return episode


def forget(url):
    episode = FILES.pop(url, None)
    if episode is not None and episode.done is False:
        episode.Stop()


class StreamReader():

    # BASS reads the file through these, waiting for missing bytes

    def __init__(self, episode):
        self.episode = episode
        self.file = open(episode.path, 'rb')
        self.position = 0
        self.procs = pybass.BASS_FILEPROCS(
            pybass.FILECLOSEPROC(self.Close), pybass.FILELENPROC(self.Length),
            pybass.FILEREADPROC(self.Read), pybass.FILESEEKPROC(self.Seek))

    def Close(self, user):
        try:
            self.file.close()
        except OSError:
            pass
        for handle in [k for k, v in STREAMS.items() if v is self]:
            STREAMS.pop(handle, None)

    def Length(self, user):
        return self.episode.size or 0

    def Read(self, buffer, length, user):
        try:
            data = self.episode.ReadAt(self.file, self.position, length)
        except (OSError, ValueError):
            return 0
        ctypes.memmove(buffer, data, len(data))
        self.position += len(data)
        return len(data)

    def Seek(self, offset, user):
        size = self.episode.size or 0
        if offset < 0 or offset > size:
            return False
        self.position = offset
        self.episode.Want(offset)
        return True


def create_user_stream(episode, flags):
    # unbuffered: BASS seeks through it beyond what has come in (buffered does not)
    reader = StreamReader(episode)
    handle = pybass.BASS_StreamCreateFileUser(pybass.STREAMFILE_NOBUFFER, flags,
                                              ctypes.byref(reader.procs), None)
    if handle == 0:
        reader.Close(None)
        return 0
    STREAMS[handle] = reader
    return handle


def open_stream(episode, decode=False):
    # (handle, error); blocks till the length is known
    if episode.WaitOpen() is False:
        return 0, -1
    # through bass_fx tempo for key changes, as a station (radio.open_stream)
    tempo_create = audio.load_bass_fx_tempo()[0]
    if tempo_create:
        handle = create_user_stream(episode, pybass.BASS_STREAM_DECODE)
        if handle:
            tempo = tempo_create(handle, audio.BASS_FX_FREESOURCE
                                 | (pybass.BASS_STREAM_DECODE if decode else 0))
            if tempo:
                return tempo, None
            pybass.BASS_StreamFree(handle)
    handle = create_user_stream(episode, pybass.BASS_STREAM_DECODE if decode else 0)
    return (handle, None) if handle else (0, pybass.BASS_ErrorGetCode())
