# Copyright 2022 Inspur
# All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Thread-safe connection pool for python-binary-memcached."""

from datetime import datetime
from typing import Any
import warnings

try:
    import eventlet  # type: ignore[import-not-found]
except ImportError:
    eventlet = None
import bmemcached
from oslo_cache._memcache_pool import MemcacheClientPool
from oslo_log import log

LOG = log.getLogger(__name__)


if eventlet and eventlet.patcher.is_monkey_patched('thread'):
    warnings.warn(
        "Eventlet support is deprecated and will be removed.",
        category=DeprecationWarning,
        stacklevel=3,
    )


class _BMemcacheClient(bmemcached.Client):  # type: ignore
    """Thread global memcache client

    As client is inherited from threading.local we have to restore object
    methods overloaded by threading.local so we can reuse clients in
    different threads
    """

    __delattr__ = object.__delattr__
    __getattribute__ = object.__getattribute__
    __setattr__ = object.__setattr__

    # Hack for lp 1812935
    if eventlet and eventlet.patcher.is_monkey_patched('thread'):
        # NOTE(bnemec): I'm not entirely sure why this works in a
        # monkey-patched environment and not with vanilla stdlib, but it does.
        def __new__(cls, *args: Any, **kwargs: Any) -> '_BMemcacheClient':
            return object.__new__(cls)
    else:
        __new__ = object.__new__

    def __del__(self) -> None:
        pass


class BMemcacheClientPool(MemcacheClientPool):
    def __init__(
        self,
        urls: list[str],
        arguments: dict[str, Any],
        *,
        maxsize: int,
        unused_timeout: float,
        conn_get_timeout: float | None = None,
    ) -> None:
        super().__init__(
            urls,
            arguments,
            maxsize=maxsize,
            unused_timeout=unused_timeout,
            conn_get_timeout=conn_get_timeout,
        )
        # NOTE: bmemcached.Client only accepts a subset of the arguments
        # understood by python-memcached, so we cannot simply reuse the
        # dict built by the parent (it carries dead_retry,
        # server_max_value_length and flush_on_reconnect, which bmemcached
        # would reject). We must however honour socket_timeout here:
        # without it bmemcached silently falls back to its own 3 second
        # default, which makes a blocked/unreachable server stall every
        # operation for far longer than the configured timeout.
        self._arguments = {
            'username': arguments.get('username', None),
            'password': arguments.get('password', None),
            'tls_context': arguments.get('tls_context', None),
            'socket_timeout': arguments.get('socket_timeout', 3.0),
        }
        # bmemcached does not take dead_retry as a constructor argument. It
        # instead exposes a per-server "retry delay": once a server fails, it
        # stops trying to reconnect to it for that many seconds. This is the
        # equivalent of python-memcached's dead_retry, so apply the configured
        # value in _create_connection. Without this bmemcached uses its own
        # 5 second default and ignores [cache] memcache_dead_retry.
        self._dead_retry = arguments.get('dead_retry', 5 * 60)

    def _create_connection(self) -> _BMemcacheClient:
        conn = _BMemcacheClient(self.urls, **self._arguments)
        for server in conn.servers:
            server.set_retry_delay(self._dead_retry)
        return conn

    # The following hooks translate the pool's dead-server bookkeeping (epoch
    # timestamps, see MemcacheClientPool) to and from bmemcached's own
    # representation. A bmemcached server defers reconnection until the naive
    # local datetime stored in ``reconnects_deferred_until`` (``None`` meaning
    # the server is considered alive). This lets a dead server discovered by
    # one pooled connection be skipped by every other connection in the pool,
    # in the same way it already works for python-memcached.
    @staticmethod
    def _get_host_deaduntil(host: Any) -> float:
        deferred_until = host.reconnects_deferred_until
        return deferred_until.timestamp() if deferred_until else 0

    @staticmethod
    def _set_host_deaduntil(host: Any, deaduntil: float) -> None:
        host.reconnects_deferred_until = (
            datetime.fromtimestamp(deaduntil) if deaduntil else None
        )

    @staticmethod
    def _mark_host_dead(host: Any) -> None:
        # Deferring the reconnection is done via _set_host_deaduntil, which the
        # caller invokes right after this hook, so there is nothing extra to do
        # here (bmemcached has no separate "mark dead" step).
        pass
