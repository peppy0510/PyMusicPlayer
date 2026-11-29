# encoding: utf-8


'''
author: Taehong Kim
email: peppy0510@hotmail.com
'''


import audio
import ctypes
import os
import pybass
import radio
import threading
import time
import urllib.request


# a podcast episode downloaded once into its file and played from it as it comes in:
# HTTP ranges fetch first what the play needs, so it can be sought anywhere, the gaps after
CHUNK = 256 * 1024
# a read waits this long for its bytes, then the stream ends
READ_WAIT = 60.0
# without ranges, chunks past what has come in in order that a read still waits for
ORDER_AHEAD = 4
# the first answer, telling the length and whether ranges are served
OPEN_WAIT = 20.0
TIMEOUT = 20


class EpisodeFile():

    '''one episode's download into its file, chunk by chunk, the wanted ones first'''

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
            if not self.chunks:
                return 0.0
            return sum(self.chunks) / len(self.chunks)

    def GetContiguous(self):
        # bytes in order from the start
        with self.cond:
            if not self.chunks:
                return 0
            for index, have in enumerate(self.chunks):
                if not have:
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
        except (OSError, ValueError) as e:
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
        if not size:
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
                    self.Take(self.Request(start * CHUNK), start, file)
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
                if not self.chunks[index]:
                    return index
            return None

    def Take(self, resp, index, file, skip_known=False):
        '''chunks read from a response from index on, till a wanted chunk is elsewhere'''
        told = 0.0
        try:
            while index < len(self.chunks) and self.stopped is False:
                data = b''
                need = min(CHUNK, self.size - index * CHUNK)
                while len(data) < need:
                    part = resp.read(need - len(data))
                    if not part:
                        break
                    data += part
                if len(data) < need:
                    if data:
                        raise OSError('the download broke off')
                    return
                with self.cond:
                    known = self.chunks[index]
                if not (skip_known and known):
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
                    jumped = self.ranges and not self.chunks[self.want]\
                        and not index <= self.want <= index + 1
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
        '''bytes at offset, waiting for them to come in; b'' at the end or given up'''
        if offset >= self.size:
            return b''
        index = offset // CHUNK
        end = time.time() + READ_WAIT
        with self.cond:
            # in order only (no ranges): far ahead is not there before the whole is, so not
            # waited for; BASS looking at the end for a tag goes on without one
            if not self.ranges and not self.chunks[index]\
                    and index > self.GetContiguous() // CHUNK + ORDER_AHEAD:
                return b''
            if not self.chunks[index]:
                self.want = index
                self.cond.notify_all()
            while not self.chunks[index]:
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
            self.want = min(offset // CHUNK, len(self.chunks) - 1)
            self.cond.notify_all()


# the downloads by address, and the streams reading them by handle
FILES = {}
STREAMS = {}


def get(url, path, on_progress=None, on_done=None):
    '''the episode's download, started once'''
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

    '''BASS reads the episode's file through these, waiting for bytes not in yet'''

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
        self.position = offset
        self.episode.Want(offset)
        return True


def create_user_stream(episode, flags):
    # unbuffered: BASS reads and seeks through the reader, beyond what has come in too
    # (buffered, it seeks only in what it has read); a read waits on BASS's own thread
    reader = StreamReader(episode)
    handle = pybass.BASS_StreamCreateFileUser(pybass.STREAMFILE_NOBUFFER, flags,
                                              ctypes.byref(reader.procs), None)
    if not handle:
        reader.Close(None)
        return 0
    STREAMS[handle] = reader
    return handle


def open_stream(episode, decode=False):
    '''(handle, error) of a stream playing the episode's file as it comes in; blocks till
    its length is known, called on the audio thread'''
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
