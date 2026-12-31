# encoding: utf-8


'''
author: Taehong Kim
email: peppy0510@hotmail.com
'''


# Imported by mainapp.py for its side effect. Python trusts only the roots already in the
# Windows store; a Windows just installed has few, and adds one when a client of its own opens
# a site that needs it.

import collections
import ctypes
import threading
import urllib.error
import urllib.parse
import urllib.request

from ctypes import wintypes


# X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN, X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT_LOCALLY
UNKNOWN_ISSUER = (19, 20)

INTERNET_FLAG_NO_COOKIES = 0x00080000
INTERNET_FLAG_NO_AUTO_REDIRECT = 0x00200000
INTERNET_FLAG_NO_CACHE_WRITE = 0x04000000
INTERNET_FLAG_RELOAD = 0x80000000

wininet = ctypes.WinDLL('wininet')
wininet.InternetOpenW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR,
                                  wintypes.LPCWSTR, wintypes.DWORD]
wininet.InternetOpenW.restype = wintypes.HANDLE
wininet.InternetOpenUrlW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                     wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
wininet.InternetOpenUrlW.restype = wintypes.HANDLE
wininet.InternetCloseHandle.argtypes = [wintypes.HANDLE]


def open_site(site):
    flags = (INTERNET_FLAG_NO_COOKIES | INTERNET_FLAG_NO_AUTO_REDIRECT
             | INTERNET_FLAG_NO_CACHE_WRITE | INTERNET_FLAG_RELOAD)
    session = wininet.InternetOpenW('Windows', 0, None, None, 0)
    handle = wininet.InternetOpenUrlW(session, f'https://{site}/', None, 0, flags, None)
    wininet.InternetCloseHandle(handle)
    wininet.InternetCloseHandle(session)


class HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.locks = collections.defaultdict(threading.Lock)
        self.opened = set()

    def https_open(self, request):
        try:
            return super().https_open(request)
        except urllib.error.URLError as error:
            if getattr(error.reason, 'verify_code', None) not in UNKNOWN_ISSUER:
                raise
        site = urllib.parse.urlsplit(request.full_url).netloc
        with self.locks[site]:
            if site not in self.opened:
                self.opened.add(site)
                open_site(site)
                # it holds the roots the store had when it was made
                self._context.load_default_certs()
        return super().https_open(request)


# urlopen makes its opener from this when it is first used; vcruntime may have used it
urllib.request.HTTPSHandler = HTTPSHandler
urllib.request.install_opener(None)
