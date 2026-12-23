"""HTTP-сессии, в которых ожидание ответа Яндекса прерывается кнопкой «Остановить».

requests ждёт ответ одним вызовом — после отправки большого видео до трёх минут. Закрыть сессию из
другого потока не помогает: ждущий поток на Windows этого не замечает. Закрыть сам сокет опасно: его
номер тут же получает чужое соединение. Поэтому ответ ждём частями по полсекунды и между ними смотрим,
не просят ли остановиться.
"""

from __future__ import annotations

import http.client
import io
import time
from typing import Any, Protocol

import requests
from requests.adapters import HTTPAdapter

from uploader.utils import CancelledError

WAIT_SLICE_SEC = 0.5


class StopFlag(Protocol):
    def is_set(self) -> bool: ...


class _SlicedReader(io.RawIOBase):
    """Читает ответ из сокета и каждые WAIT_SLICE_SEC проверяет, не пора ли остановиться."""

    def __init__(self, raw: Any, sock: Any, stop: StopFlag):
        super().__init__()
        self._raw, self._sock, self._stop = raw, sock, stop
        self._limit: float | None = sock.gettimeout()  # сколько ждать всего: это время задал запрос
        sock.settimeout(WAIT_SLICE_SEC if self._limit is None else min(WAIT_SLICE_SEC, self._limit))

    def readable(self) -> bool:
        return True

    def readinto(self, buf: Any) -> int:
        deadline = None if self._limit is None else time.monotonic() + self._limit
        while True:
            if self._stop.is_set():
                raise CancelledError("Остановлено во время ожидания ответа Яндекса")
            try:
                return self._sock.recv_into(buf)
            except TimeoutError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise

    def close(self) -> None:
        if not self.closed:
            try:
                self._sock.settimeout(self._limit)  # соединение ещё пригодится следующему запросу
            except OSError:
                pass
            self._raw.close()
        super().close()


class _StoppableAdapter(HTTPAdapter):
    def __init__(self, stop: StopFlag):
        self._stop = stop
        super().__init__()

    def _make_stoppable(self, manager: Any) -> Any:
        stop = self._stop

        class Response(http.client.HTTPResponse):
            def __init__(self, sock: Any, *args: Any, **kwargs: Any):
                super().__init__(sock, *args, **kwargs)
                self.fp = io.BufferedReader(_SlicedReader(self.fp.detach(), sock, stop))

        manager.pool_classes_by_scheme = {
            scheme: type(
                pool.__name__,
                (pool,),
                {"ConnectionCls": type(pool.ConnectionCls.__name__, (pool.ConnectionCls,), {"response_class": Response})},
            )
            for scheme, pool in manager.pool_classes_by_scheme.items()
        }
        return manager

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self._make_stoppable(self.poolmanager)

    def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
        known = proxy in self.proxy_manager
        manager = super().proxy_manager_for(proxy, **kwargs)
        return manager if known else self._make_stoppable(manager)


def make_stoppable(session: requests.Session, stop: StopFlag | None) -> requests.Session:
    """Запросы этой сессии бросают CancelledError не позже чем через WAIT_SLICE_SEC после stop."""
    if stop is not None:
        for scheme in ("https://", "http://"):
            session.mount(scheme, _StoppableAdapter(stop))
    return session
