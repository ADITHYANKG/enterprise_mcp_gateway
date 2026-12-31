"""MCP client manager: owns every connection to an MCP server.

This is the only module that talks to the MCP SDK's client API.

Each server has one supervisor task which opens the connection, keeps it
healthy, reconnects with backoff, and closes it. The connection's context
managers are entered and exited by that one task (MCP transports are built on
anyio cancel scopes, which must be exited by the task that entered them), so a
connection can never outlive its supervisor and one server's failure is
contained in its own task.
"""

import asyncio
import contextvars
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

import anyio
import mcp_types as types
from mcp import Client, ConnectionClosedError, MCPError, RequestTimeoutError, StdioServerParameters
from mcp.client.stdio import get_default_environment
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import ListenNotSupportedError, SubscriptionLost
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

from app import __version__
from app.core.config import Settings
from app.core.errors import NotFound, UpstreamError, UpstreamTimeout
from app.core.logging import get_logger
from app.database.base import utcnow
from app.models import HealthStatus, Transport
from app.services.ssrf import SsrfBlocked, build_guarded_http_client

logger = get_logger(__name__)

_LIST_PAGE_CAP = 100  # a paginator that never ends must not hang discovery
_PING_TIMEOUT_SECONDS = 10.0
_RELISTEN_DELAY_SECONDS = 5.0

MessageHandler = Callable[[Any], Awaitable[None]]


@dataclass(frozen=True)
class ConnectionSpec:
    """Everything needed to open a connection. Holds decrypted secrets: never log it."""

    server_id: uuid.UUID
    name: str
    transport: str
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict, repr=False)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ConnectionState:
    status: HealthStatus = HealthStatus.DISCONNECTED
    last_error: str | None = None
    connected_at: datetime | None = None
    last_health_check_at: datetime | None = None
    attempts: int = 0
    supports_tools: bool = False
    supports_resources: bool = False
    supports_prompts: bool = False
    server_name: str | None = None
    server_version: str | None = None


class ConnectionEvents(Protocol):
    async def on_state_change(self, server_id: uuid.UUID, state: ConnectionState) -> None: ...
    async def on_connected(self, server_id: uuid.UUID) -> None: ...
    async def on_capabilities_changed(self, server_id: uuid.UUID) -> None: ...


ClientFactory = Callable[[ConnectionSpec, MessageHandler], Client]


def default_client_factory(settings: Settings) -> ClientFactory:
    def factory(spec: ConnectionSpec, message_handler: MessageHandler) -> Client:
        common: dict[str, Any] = {
            "message_handler": message_handler,
            "client_info": types.Implementation(name="enterprise-mcp-gateway", version=__version__),
            # The gateway keeps its own registry; the SDK's response cache would
            # only make an explicit refresh return stale data.
            "cache": None,
        }
        if spec.transport == Transport.STDIO:
            assert spec.command is not None  # noqa: S101
            params = StdioServerParameters(
                command=spec.command,
                args=list(spec.args),
                cwd=spec.cwd,
                # A minimal inherited environment plus this server's own
                # secrets. The gateway's environment (JWT key, database URL)
                # is not passed to child processes.
                env={**get_default_environment(), **spec.env},
            )
            return Client(params, **common)

        assert spec.url is not None  # noqa: S101
        url = spec.url

        @asynccontextmanager
        async def guarded_transport() -> AsyncIterator[Any]:
            async with (
                build_guarded_http_client(
                    headers=spec.headers or None,
                    allow_private=settings.mcp_allow_private_network_targets,
                    connect_timeout=settings.mcp_connect_timeout_seconds,
                ) as http,
                streamable_http_client(url, http_client=http) as streams,
            ):
                yield streams

        return Client(guarded_transport(), **common)

    return factory


async def health_probe(client: Client) -> None:
    """Cheapest round trip that proves the server still answers.

    ``ping`` exists only in handshake-era protocol versions; it was removed in
    2026-07-28, where ``server/discover`` is the equivalent no-side-effect call.
    """
    version = client.protocol_version
    if version in HANDSHAKE_PROTOCOL_VERSIONS:
        await client.send_ping()
    else:
        await client.session.send_discover(version)


def _is_permanent(exc: BaseException) -> bool:
    """Failures that retrying cannot fix: policy refusals and missing executables."""
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_permanent(e) for e in exc.exceptions)
    return isinstance(exc, SsrfBlocked | FileNotFoundError | PermissionError)


def _describe(exc: BaseException) -> str:
    """A short, single-line description of a connection failure."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(dict.fromkeys(_describe(e) for e in exc.exceptions))
    if isinstance(exc, TimeoutError):
        return "timed out"
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}"[:500] if text else type(exc).__name__


class _Supervisor:
    def __init__(
        self,
        spec: ConnectionSpec,
        settings: Settings,
        factory: ClientFactory,
        events: ConnectionEvents | None,
    ) -> None:
        self.spec = spec
        self.state = ConnectionState()
        self.client: Client | None = None
        self.semaphore = asyncio.Semaphore(settings.mcp_max_concurrent_calls_per_server)
        self._settings = settings
        self._factory = factory
        self._events = events
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        # Set whenever a connect attempt has reached an outcome.
        self._settled = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._refresh_tasks: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        # A fresh context: the supervisor outlives the request that started it
        # and must not keep logging under that request's ID and user.
        self._task = asyncio.create_task(
            self._run(), name=f"mcp-supervisor:{self.spec.name}", context=contextvars.Context()
        )

    def kick(self) -> None:
        """Ask for an immediate health check (or retry, if waiting)."""
        self._wake.set()

    def retry_now(self) -> None:
        self._settled.clear()
        self.state = replace(self.state, attempts=0)
        self._wake.set()

    async def wait_settled(self, timeout: float) -> ConnectionState:
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                await self._settled.wait()
        return self.state

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is None:
            return
        try:
            async with asyncio.timeout(10):
                await asyncio.shield(self._task)
        except TimeoutError:
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._task
        except Exception:  # noqa: S110 - already logged by the supervisor
            pass
        for task in self._refresh_tasks:
            task.cancel()

    async def _set(self, **changes: Any) -> None:
        self.state = replace(self.state, **changes)
        if self._events is None:
            return
        try:
            await self._events.on_state_change(self.spec.server_id, self.state)
        except Exception:
            logger.exception("mcp_state_listener_failed", server=self.spec.name)

    async def _run(self) -> None:
        log = logger.bind(server=self.spec.name, server_id=str(self.spec.server_id))
        attempts = 0
        try:
            while not self._stop.is_set():
                self._settled.clear()
                await self._set(status=HealthStatus.CONNECTING, attempts=attempts)
                was_connected = False
                permanent = False
                try:
                    was_connected = await self._connect_and_serve(log)
                    error = "connection closed"
                except Exception as exc:
                    # Includes ExceptionGroups raised when a transport dies.
                    error = _describe(exc)
                    permanent = _is_permanent(exc)
                    was_connected = self.state.status == HealthStatus.CONNECTED
                finally:
                    self.client = None
                if self._stop.is_set():
                    break

                attempts = 1 if was_connected else attempts + 1
                log.warning("mcp_connection_lost", error=error, attempt=attempts)
                if permanent or attempts > self._settings.mcp_reconnect_max_attempts:
                    await self._set(status=HealthStatus.FAILED, last_error=error, attempts=attempts)
                    self._settled.set()
                    self._wake.clear()
                    await self._wake.wait()  # manual connect, or stop
                    attempts = 0
                    continue

                await self._set(status=HealthStatus.BACKOFF, last_error=error, attempts=attempts)
                self._settled.set()
                base = self._settings.mcp_reconnect_base_delay_seconds * 2 ** (attempts - 1)
                # Jitter: servers restarted together must not reconnect in lockstep.
                delay = min(base, self._settings.mcp_reconnect_max_delay_seconds)
                delay *= random.uniform(0.5, 1.0)  # noqa: S311 - not security sensitive
                self._wake.clear()
                with suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await self._wake.wait()
        finally:
            self.client = None
            self._settled.set()
            with suppress(Exception):
                await asyncio.shield(self._set(status=HealthStatus.DISCONNECTED))

    async def _connect_and_serve(self, log: Any) -> bool:
        """Open the connection and hold it until stopped or broken.

        Returns True if the connection was established and then ended cleanly.
        """
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self._settings.mcp_connect_timeout_seconds):
                client = await stack.enter_async_context(self._factory(self.spec, self._on_message))
            capabilities = client.server_capabilities
            info = client.server_info
            self.client = client
            await self._set(
                status=HealthStatus.CONNECTED,
                last_error=None,
                connected_at=utcnow(),
                last_health_check_at=utcnow(),
                attempts=0,
                supports_tools=capabilities.tools is not None,
                supports_resources=capabilities.resources is not None,
                supports_prompts=capabilities.prompts is not None,
                server_name=info.name if info else None,
                server_version=info.version if info else None,
            )
            log.info("mcp_connected", protocol_version=client.protocol_version)
            if self._events is not None:
                try:
                    await self._events.on_connected(self.spec.server_id)
                except Exception:
                    log.exception("mcp_on_connected_failed")
            self._settled.set()

            listener = asyncio.create_task(
                self._listen_for_changes(client, log), name=f"mcp-listen:{self.spec.name}"
            )
            try:
                interval = self._settings.mcp_health_check_interval_seconds
                while True:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(interval):
                            await self._wake.wait()
                    if self._stop.is_set():
                        return True
                    self._wake.clear()
                    async with asyncio.timeout(_PING_TIMEOUT_SECONDS):
                        await health_probe(client)
                    self.state = replace(self.state, last_health_check_at=utcnow())
            finally:
                # Closed before the client is: the subscription must never
                # outlive the session it belongs to.
                listener.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await listener

    async def _listen_for_changes(self, client: Client, log: Any) -> None:
        """Follow the server's list-changed events and re-sync the registry.

        Servers on protocol 2026-07-28 or later deliver these over a
        ``subscriptions/listen`` stream. Older servers push notifications
        instead, which arrive through ``_on_message``.
        """
        if self._events is None:
            return
        while True:
            try:
                async with client.listen(
                    tools_list_changed=True,
                    prompts_list_changed=True,
                    resources_list_changed=True,
                ) as subscription:
                    async for _event in subscription:
                        await self._refresh()
                return  # the server closed the stream gracefully
            except ListenNotSupportedError:
                return
            except SubscriptionLost:
                # The stream dropped while the connection may still be fine.
                # Changes made meanwhile are not replayed, so re-sync first.
                await asyncio.sleep(_RELISTEN_DELAY_SECONDS)
                await self._refresh()
            except (
                MCPError,
                TimeoutError,
                anyio.ClosedResourceError,
                anyio.BrokenResourceError,
            ) as exc:
                # The server does not offer subscriptions, or the connection is
                # going away (the health loop deals with that). Explicit
                # refresh still works either way.
                log.debug("mcp_listen_unavailable", error=_describe(exc))
                return

    async def _on_message(self, message: Any) -> None:
        changed = (
            types.ToolListChangedNotification,
            types.ResourceListChangedNotification,
            types.PromptListChangedNotification,
        )
        if isinstance(message, changed) and self._events is not None:
            # Never block the SDK's receive loop on a registry refresh.
            task = asyncio.create_task(self._refresh())
            self._refresh_tasks.add(task)
            task.add_done_callback(self._refresh_tasks.discard)
        else:
            await anyio.lowlevel.checkpoint()

    async def _refresh(self) -> None:
        assert self._events is not None  # noqa: S101
        try:
            await self._events.on_capabilities_changed(self.spec.server_id)
        except Exception:
            logger.exception("mcp_capability_refresh_failed", server=self.spec.name)


class McpClientManager:
    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: ClientFactory | None = None,
        events: ConnectionEvents | None = None,
    ) -> None:
        self._settings = settings
        self._factory = client_factory or default_client_factory(settings)
        self._events = events
        self._supervisors: dict[uuid.UUID, _Supervisor] = {}
        self._lock = asyncio.Lock()

    def set_events(self, events: ConnectionEvents) -> None:
        self._events = events

    # --- lifecycle ---

    async def start(self, spec: ConnectionSpec) -> None:
        """Start (or restart with a new spec) the supervisor for a server."""
        async with self._lock:
            existing = self._supervisors.pop(spec.server_id, None)
            if existing is not None:
                await existing.stop()
            supervisor = _Supervisor(spec, self._settings, self._factory, self._events)
            self._supervisors[spec.server_id] = supervisor
            supervisor.start()

    async def stop(self, server_id: uuid.UUID) -> None:
        async with self._lock:
            supervisor = self._supervisors.pop(server_id, None)
        if supervisor is not None:
            await supervisor.stop()

    async def shutdown(self) -> None:
        async with self._lock:
            supervisors = list(self._supervisors.values())
            self._supervisors.clear()
        # return_exceptions: one server failing to close must not leak the rest.
        await asyncio.gather(*(s.stop() for s in supervisors), return_exceptions=True)

    def is_managed(self, server_id: uuid.UUID) -> bool:
        return server_id in self._supervisors

    def retry_now(self, server_id: uuid.UUID) -> bool:
        supervisor = self._supervisors.get(server_id)
        if supervisor is None:
            return False
        supervisor.retry_now()
        return True

    async def wait_until_settled(self, server_id: uuid.UUID, timeout: float) -> ConnectionState:
        supervisor = self._supervisors.get(server_id)
        if supervisor is None:
            return ConnectionState()
        return await supervisor.wait_settled(timeout)

    def state(self, server_id: uuid.UUID) -> ConnectionState:
        supervisor = self._supervisors.get(server_id)
        return supervisor.state if supervisor else ConnectionState()

    def states(self) -> dict[uuid.UUID, ConnectionState]:
        return {server_id: s.state for server_id, s in self._supervisors.items()}

    def active_connection_count(self) -> int:
        return sum(
            1 for s in self._supervisors.values() if s.state.status == HealthStatus.CONNECTED
        )

    # --- requests ---

    async def _request[T](
        self, server_id: uuid.UUID, fn: Callable[[Client], Awaitable[T]], timeout: float
    ) -> T:
        supervisor = self._supervisors.get(server_id)
        if supervisor is None:
            raise NotFound("Server is not connected")
        client = supervisor.client
        if client is None or supervisor.state.status != HealthStatus.CONNECTED:
            # Fail fast instead of queueing behind a reconnect.
            raise UpstreamError(f"Server '{supervisor.spec.name}' is not connected")
        try:
            # The timeout also bounds the wait for a concurrency slot, so a
            # saturated server yields timeouts rather than an unbounded queue.
            async with asyncio.timeout(timeout), supervisor.semaphore:
                return await fn(client)
        except (TimeoutError, RequestTimeoutError) as exc:
            raise UpstreamTimeout(
                f"Server '{supervisor.spec.name}' did not respond within {timeout:g}s"
            ) from exc
        except (
            ConnectionClosedError,
            anyio.ClosedResourceError,
            anyio.BrokenResourceError,
            OSError,
        ) as exc:
            supervisor.kick()  # let the supervisor notice and reconnect
            raise UpstreamError(f"Connection to '{supervisor.spec.name}' was lost") from exc
        except MCPError as exc:
            raise UpstreamError(
                f"Server '{supervisor.spec.name}' returned an error: {exc}"
            ) from exc

    async def ping(self, server_id: uuid.UUID) -> None:
        await self._request(server_id, health_probe, _PING_TIMEOUT_SECONDS)

    async def call_tool(
        self, server_id: uuid.UUID, name: str, arguments: dict[str, Any], *, timeout: float
    ) -> types.CallToolResult:
        return await self._request(server_id, lambda c: c.call_tool(name, arguments), timeout)

    async def read_resource(
        self, server_id: uuid.UUID, uri: str, *, timeout: float
    ) -> types.ReadResourceResult:
        return await self._request(server_id, lambda c: c.read_resource(uri), timeout)

    async def get_prompt(
        self, server_id: uuid.UUID, name: str, arguments: dict[str, str], *, timeout: float
    ) -> types.GetPromptResult:
        return await self._request(server_id, lambda c: c.get_prompt(name, arguments), timeout)

    async def _list_all(
        self, server_id: uuid.UUID, method: str, attribute: str, *, timeout: float
    ) -> list[Any]:
        async def run(client: Client) -> list[Any]:
            items: list[Any] = []
            cursor: str | None = None
            for _ in range(_LIST_PAGE_CAP):
                page = await getattr(client, method)(cursor=cursor)
                items.extend(getattr(page, attribute))
                cursor = page.next_cursor
                if not cursor:
                    break
            return items

        return await self._request(server_id, run, timeout)

    async def list_tools(self, server_id: uuid.UUID, *, timeout: float) -> list[types.Tool]:
        return await self._list_all(server_id, "list_tools", "tools", timeout=timeout)

    async def list_resources(self, server_id: uuid.UUID, *, timeout: float) -> list[types.Resource]:
        return await self._list_all(server_id, "list_resources", "resources", timeout=timeout)

    async def list_resource_templates(
        self, server_id: uuid.UUID, *, timeout: float
    ) -> list[types.ResourceTemplate]:
        return await self._list_all(
            server_id, "list_resource_templates", "resource_templates", timeout=timeout
        )

    async def list_prompts(self, server_id: uuid.UUID, *, timeout: float) -> list[types.Prompt]:
        return await self._list_all(server_id, "list_prompts", "prompts", timeout=timeout)
