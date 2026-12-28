"""Postgres 异步 Checkpointer 工厂（plan §6 / 分布式后端）。

为自定义 LangGraph Agent 提供连接池、读写超时和提交结果确认。

依赖：``ksadk[postgres]`` extra（langgraph-checkpoint-postgres + psycopg）。
缺依赖时显式报错（不静默降级）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any
from weakref import WeakValueDictionary

from ksadk.sessions.db_budget import (
    DatabaseBudget,
    DatabaseOperationDeadline,
    session_db_budget,
)
from ksadk.sessions.resilience import is_transient_session_backend_failure

logger = logging.getLogger(__name__)
# Session lock: official migrations include CREATE INDEX CONCURRENTLY and
# therefore cannot share a transaction-scoped advisory lock or one big TX.
_CHECKPOINT_MIGRATION_LOCK = 0x4B5341444B4C4750


@asynccontextmanager
async def _bounded_checkout(pool, seconds):
    from psycopg_pool import PoolTimeout

    lease = pool.connection(timeout=seconds)
    try:
        # psycopg's check callback and retry backoff can exceed its getconn
        # deadline. Bound acquisition only, never graph execution or SQL here.
        async with asyncio.timeout(seconds):
            connection = await lease.__aenter__()
    except TimeoutError as exc:
        raise PoolTimeout("checkpoint pool checkout deadline exceeded") from exc
    try:
        yield connection
    except BaseException as exc:
        if not await lease.__aexit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        await lease.__aexit__(None, None, None)


class CheckpointCommitUnknown(RuntimeError):
    """A checkpoint write may have committed; never replay graph/tool work."""

    def __init__(self, thread_id: str, checkpoint_id: str, operation: str) -> None:
        self.thread_id = thread_id
        self.checkpoint_id = checkpoint_id
        self.operation = operation
        # The adapters serialize str(exc) into durable, user-visible run errors.
        # Keep identifiers on the exception for reconciliation, never in its text.
        super().__init__("无法确认会话状态是否已保存，请先核对执行结果，避免重复操作。")


def _read_statement_timeout(exc: BaseException | None) -> bool:
    # PostgreSQL also uses 57014 for an explicit user cancellation.
    if getattr(exc, "sqlstate", None) != "57014":
        return False
    message = getattr(getattr(exc, "diag", None), "message_primary", None)
    return "statement timeout" in str(message or exc).lower()


def _commit_outcome_uncertain(exc: Exception) -> bool:
    """Only transport/timeout failures can hide a successful COMMIT."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        sqlstate = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        if sqlstate and not str(sqlstate).startswith(("08", "57P", "58")):
            return False
        current = current.__cause__ or current.__context__
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) or type(exc).__name__ in {
        "OperationalError",
        "InterfaceError",
    }


def bounded_postgres_saver_class() -> Any:
    """Build a saver that bounds storage phases without timing graph execution."""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    class BoundedAsyncPostgresSaver(AsyncPostgresSaver):
        fresh_checkpoint_view_on_read = True

        def __init__(self, conn: AsyncConnectionPool, *, budget: DatabaseBudget | None = None):
            super().__init__(conn)
            self.db_budget = budget or session_db_budget()
            self._write_phase: ContextVar[bool] = ContextVar(
                "checkpoint_write_phase", default=False
            )
            self._active_connections: dict[asyncio.Task[Any], Any] = {}
            self._cleanup_deadlines: dict[asyncio.Task[Any], float] = {}
            self._thread_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
            self._thread_id: ContextVar[str | None] = ContextVar("checkpoint_thread", default=None)

        @contextmanager
        def _thread_scope(self, config):
            # Upstream saver methods pass no config to _cursor. Context follows
            # the write task, but must not leak into a subsequent operation.
            thread_id = (config or {}).get("configurable", {}).get("thread_id")
            token = self._thread_id.set(str(thread_id) if thread_id is not None else None)
            try:
                yield
            finally:
                self._thread_id.reset(token)

        async def _acquire_cursor_lock(self) -> asyncio.Lock:
            thread_id = self._thread_id.get()
            if thread_id and isinstance(self.conn, AsyncConnectionPool) and self.conn.max_size > 1:
                # Register under the maintenance gate, never wait for the same
                # thread or for a database connection while holding the gate.
                async with self.lock:
                    lock = self._thread_locks.setdefault(thread_id, asyncio.Lock())
                await lock.acquire()
                return lock

            # Setup, cross-thread operations and single connections stay
            # exclusive. Drain already admitted cursors before doing maintenance.
            await self.lock.acquire()
            try:
                for lock in list(self._thread_locks.values()):
                    async with lock:
                        pass
            except BaseException:
                self.lock.release()
                raise
            return self.lock

        async def _run_write(
            self, operation: Any, deadline: DatabaseOperationDeadline | None = None,
            *, cancel_before_close: bool = False,
        ) -> Any:
            seconds = (
                deadline.remaining_seconds()
                if deadline is not None
                else self.db_budget.write_operation_seconds
            )
            if seconds <= 0:
                if hasattr(operation, "close"):
                    operation.close()
                raise TimeoutError("checkpoint write operation deadline exceeded")
            token = self._write_phase.set(True)
            try:
                task = asyncio.create_task(operation)
            finally:
                self._write_phase.reset(token)
            try:
                return await asyncio.wait_for(asyncio.shield(task), seconds)
            except (asyncio.CancelledError, TimeoutError):
                cleanup_deadline = (
                    asyncio.get_running_loop().time() + self.db_budget.cleanup_seconds
                )
                self._cleanup_deadlines[task] = cleanup_deadline
                task.cancel()
                if cancel_before_close:
                    # Setup holds a session lock. Give the driver a bounded
                    # chance to cancel SQL and unlock before dropping its socket.
                    await asyncio.wait((task,), timeout=self.db_budget.cleanup_seconds / 2)
                connection = self._active_connections.get(task)
                if connection is not None:
                    try:
                        remaining = max(0.0, cleanup_deadline - asyncio.get_running_loop().time())
                        if remaining:
                            await asyncio.wait_for(connection.close(), remaining)
                        else:
                            connection.pgconn.finish()
                    except Exception:
                        logger.exception("Could not close cancelled checkpoint connection")
                        connection.pgconn.finish()
                remaining = max(0.0, cleanup_deadline - asyncio.get_running_loop().time())
                done, _ = await asyncio.wait(
                    (task,), timeout=min(remaining, self.db_budget.cleanup_seconds / 2)
                )
                if not done:
                    task.cancel()
                    remaining = max(0.0, cleanup_deadline - asyncio.get_running_loop().time())
                    done, _ = await asyncio.wait((task,), timeout=remaining)
                if done:
                    await asyncio.gather(task, return_exceptions=True)
                else:
                    task.add_done_callback(
                        lambda finished: finished.exception() if not finished.cancelled() else None
                    )
                raise
            finally:
                self._cleanup_deadlines.pop(task, None)

        @asynccontextmanager
        async def _cursor(self, *, pipeline: bool = False):
            budget = self.db_budget
            write = pipeline or self._write_phase.get()
            acquire = budget.write_acquire_seconds if write else budget.read_acquire_seconds
            sql = budget.write_sql_seconds if write else budget.read_sql_seconds
            # This is the saver serialization lock, not a PostgreSQL row lock.
            # A concurrent full checkpoint read can legitimately hold it longer
            # than lock_timeout. Its wait still consumes the enclosing operation.
            wait = (budget.write_operation_seconds if write else
                    budget.checkpoint_read_operation_seconds)
            async with asyncio.timeout(wait):
                lock = await self._acquire_cursor_lock()
            try:
                async with _bounded_checkout(self.conn, acquire) as conn:
                    current = asyncio.current_task()
                    if current is not None:
                        self._active_connections[current] = conn
                    # Pool connections use autocommit. Restore session GUCs
                    # before returning them so reads never inherit write limits.
                    original_error: BaseException | None = None
                    configured = False
                    try:
                        await conn.execute(
                            f"SET statement_timeout TO '{max(1, int(sql * 1000))}ms'"
                        )
                        await conn.execute(
                            f"SET lock_timeout TO '{max(1, int(budget.lock_seconds * 1000))}ms'"
                        )
                        configured = True
                        if pipeline:
                            if self.supports_pipeline:
                                async with (
                                    conn.pipeline(),
                                    conn.cursor(binary=True, row_factory=dict_row) as cur,
                                ):
                                    yield cur
                            else:
                                async with (
                                    conn.transaction(),
                                    conn.cursor(binary=True, row_factory=dict_row) as cur,
                                ):
                                    yield cur
                        else:
                            async with conn.cursor(binary=True, row_factory=dict_row) as cur:
                                yield cur
                    except BaseException as exc:
                        original_error = exc
                        raise
                    finally:
                        try:
                            # Retrying a large read on the same stalled socket can
                            # consume the remaining budget without making progress.
                            if not configured or (
                                not write and _read_statement_timeout(original_error)
                            ):
                                await conn.close()
                            elif not conn.closed:
                                deadline = self._cleanup_deadlines.get(current)
                                remaining = (
                                    max(0.001, deadline - asyncio.get_running_loop().time())
                                    if deadline is not None
                                    else budget.cleanup_seconds
                                )
                                async with asyncio.timeout(remaining):
                                    await conn.execute("RESET statement_timeout")
                                    await conn.execute("RESET lock_timeout")
                        except BaseException as cleanup_error:
                            # The pipeline/transaction has already exited. A
                            # failed RESET cannot undo its confirmed result.
                            # Discard the socket without another network wait.
                            conn.pgconn.finish()
                            if (original_error is None and
                                    isinstance(cleanup_error, asyncio.CancelledError)):
                                raise
                            logger.warning(
                                "Discarded checkpoint connection after cleanup failure (%s)",
                                type(cleanup_error).__name__,
                            )
            finally:
                if current := asyncio.current_task():
                    self._active_connections.pop(current, None)
                lock.release()

        async def setup(self) -> None:
            async def migrate() -> None:
                # Reuse one bounded checkout, including for a max_size=1 pool.
                # The official saver runs its unchanged migrations on this
                # same autocommit connection while the session lock is held.
                async with self._cursor() as cur:
                    acquired = False
                    error: BaseException | None = None
                    try:
                        # A blocked pg_advisory_lock SELECT retains a snapshot
                        # which CREATE INDEX CONCURRENTLY may wait for. Poll
                        # short autocommit statements instead, under one cap.
                        async with asyncio.timeout(self.db_budget.lock_seconds):
                            while not acquired:
                                await cur.execute(
                                    "SELECT pg_try_advisory_lock(%s) AS locked",
                                    (_CHECKPOINT_MIGRATION_LOCK,),
                                )
                                acquired = bool((await cur.fetchone())["locked"])
                                if not acquired:
                                    await asyncio.sleep(0.02)
                        await AsyncPostgresSaver(cur.connection).setup()
                    except BaseException as exc:
                        error = exc
                        raise
                    finally:
                        if not acquired:
                            # Acquisition may have succeeded before a lost
                            # reply. Never return a possibly locked session.
                            cur.connection.pgconn.finish()
                        else:
                            try:
                                await cur.execute(
                                    "SELECT pg_advisory_unlock(%s)", (_CHECKPOINT_MIGRATION_LOCK,)
                                )
                            except BaseException:
                                cur.connection.pgconn.finish()
                                if error is None:
                                    raise

            await self._run_write(migrate(), cancel_before_close=True)

        async def aput(self, *args: Any, **kwargs: Any) -> Any:
            deadline = DatabaseOperationDeadline(self.db_budget)
            try:
                with self._thread_scope(args[0] if args else kwargs["config"]):
                    return await self._run_write(super().aput(*args, **kwargs), deadline)
            except Exception as exc:
                if not _commit_outcome_uncertain(exc):
                    raise
                config = args[0] if args else kwargs["config"]
                checkpoint = args[1] if len(args) > 1 else kwargs["checkpoint"]
                configurable = config["configurable"]
                receipt = {
                    "configurable": {
                        "thread_id": configurable["thread_id"],
                        "checkpoint_ns": configurable.get("checkpoint_ns", ""),
                        "checkpoint_id": checkpoint["id"],
                    }
                }
                try:
                    outcome = await deadline.run(self.reconcile_checkpoint_commit(receipt))
                except Exception:
                    outcome = "unknown"
                if outcome == "committed":
                    return receipt
                raise CheckpointCommitUnknown(
                    configurable["thread_id"], checkpoint["id"], "aput"
                ) from exc

        async def aput_writes(self, *args: Any, **kwargs: Any) -> Any:
            deadline = DatabaseOperationDeadline(self.db_budget)
            try:
                with self._thread_scope(args[0] if args else kwargs["config"]):
                    return await self._run_write(super().aput_writes(*args, **kwargs), deadline)
            except Exception as exc:
                if not _commit_outcome_uncertain(exc):
                    raise
                config = args[0] if args else kwargs["config"]
                writes = args[1] if len(args) > 1 else kwargs["writes"]
                task_id = args[2] if len(args) > 2 else kwargs["task_id"]
                try:
                    confirmed = await deadline.run(
                        self.reconcile_writes_commit(config, writes, task_id)
                    )
                except Exception:
                    confirmed = False
                if confirmed:
                    return None
                address = config["configurable"]
                raise CheckpointCommitUnknown(
                    address["thread_id"], address.get("checkpoint_id", ""), "aput_writes"
                ) from exc

        async def adelete_thread(self, *args: Any, **kwargs: Any) -> Any:
            try:
                thread_id = args[0] if args else kwargs["thread_id"]
                with self._thread_scope({"configurable": {"thread_id": thread_id}}):
                    return await self._run_write(super().adelete_thread(*args, **kwargs))
            except Exception as exc:
                if not _commit_outcome_uncertain(exc):
                    raise
                raise CheckpointCommitUnknown(thread_id, "", "adelete_thread") from exc

        async def _run_read(self, operation: Any, *, single_checkpoint: bool = False) -> Any:
            # Queueing, backoff and all checkouts share one deadline. Only
            # fetching a single large snapshot gets extra timeout retries.
            async with asyncio.timeout(self.db_budget.checkpoint_read_operation_seconds):
                attempt = 0
                while True:
                    attempt += 1
                    try:
                        return await operation()
                    except Exception as exc:
                        timed_out = _read_statement_timeout(exc)
                        if getattr(exc, "sqlstate", None) == "57014" and not timed_out:
                            raise
                        limit = 4 if single_checkpoint and timed_out else 2
                        if attempt >= limit or not is_transient_session_backend_failure(exc):
                            raise
                        await asyncio.sleep(0.2 * 2 ** (attempt - 1))

        async def aget_tuple(self, *args: Any, **kwargs: Any) -> Any:
            read = super().aget_tuple
            config = args[0] if args else kwargs["config"]
            with self._thread_scope(config):
                saved = await self._run_read(lambda: read(*args, **kwargs), single_checkpoint=True)
            from ksadk.runtime.langgraph_checkpoint_view import fresh_checkpoint_view

            return fresh_checkpoint_view(config, saved)

        async def apeek_latest_checkpoint_id(self, config: Any) -> str | None:
            """Publication probe without decoding any graph state or tool body."""
            address = config["configurable"]
            if address.get("checkpoint_id"):
                return str(address["checkpoint_id"])

            async def read():
                async with self._cursor() as cur:
                    await cur.execute(
                        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s "
                        "AND checkpoint_ns=%s ORDER BY checkpoint_id DESC LIMIT 1",
                        (address["thread_id"], address.get("checkpoint_ns", "")),
                    )
                    row = await cur.fetchone()
                    return row["checkpoint_id"] if row is not None else None

            with self._thread_scope(config):
                return await self._run_read(read)

        async def alist(self, *args: Any, **kwargs: Any):
            # Upstream fetches all rows before yielding, but keeps its cursor
            # open while the caller consumes them. Materialize and close first
            # so consumer/Agent time is never part of a DB deadline.
            read = super().alist

            async def collect():
                return [item async for item in read(*args, **kwargs)]

            with self._thread_scope(args[0] if args else kwargs.get("config")):
                items = await self._run_read(collect)
            for item in items:
                yield item

        async def reconcile_checkpoint_commit(self, config: Any) -> str:
            """Confirm a stable checkpoint ID without replaying graph work."""
            checkpoint_id = str(config.get("configurable", {}).get("checkpoint_id") or "")
            if not checkpoint_id:
                return "unknown"
            address = config["configurable"]
            try:
                async with self._cursor() as cur:
                    await cur.execute(
                        "SELECT 1 FROM checkpoints WHERE thread_id=%s "
                        "AND checkpoint_ns=%s AND checkpoint_id=%s",
                        (address["thread_id"], address.get("checkpoint_ns", ""), checkpoint_id),
                    )
                    return "committed" if await cur.fetchone() else "unknown"
            except Exception:
                return "unknown"

        async def reconcile_writes_commit(self, config: Any, writes: Any, task_id: str) -> bool:
            """Verify only the submitted keys and payloads, without graph replay."""
            address = config["configurable"]
            params = await asyncio.to_thread(
                self._dump_writes, address["thread_id"], address.get("checkpoint_ns", ""),
                address["checkpoint_id"], task_id, "", writes,
            )
            if not params:
                return True
            async with self._cursor() as cur:
                await cur.execute(
                    "SELECT NOT EXISTS (SELECT 1 FROM "
                    "unnest(%s::int[], %s::text[], %s::text[], %s::bytea[]) "
                    "AS expected(idx, channel, type, blob) WHERE NOT EXISTS ("
                    "SELECT 1 FROM checkpoint_writes AS actual "
                    "WHERE actual.thread_id=%s AND actual.checkpoint_ns=%s "
                    "AND actual.checkpoint_id=%s AND actual.task_id=%s "
                    "AND actual.idx=expected.idx AND actual.channel=expected.channel "
                    "AND actual.type=expected.type AND actual.blob=expected.blob)) AS confirmed",
                    ([p[5] for p in params], [p[6] for p in params],
                     [p[7] for p in params], [p[8] for p in params],
                     address["thread_id"], address.get("checkpoint_ns", ""),
                     address["checkpoint_id"], task_id),
                )
                return bool((await cur.fetchone())["confirmed"])

    return BoundedAsyncPostgresSaver


async def create_bounded_postgres_saver(
    dsn: str, *, budget: DatabaseBudget | None = None
) -> tuple[Any, Any]:
    """Open a bounded psycopg pool and return its saver and owned pool."""
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    budget = budget or session_db_budget()
    pool = AsyncConnectionPool(
        conninfo=dsn,
        min_size=1,
        max_size=10,
        open=False,
        timeout=budget.write_acquire_seconds,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": max(1, int(budget.connect_seconds + 0.999)),
            "options": f"-c statement_timeout={max(1, int(budget.write_sql_seconds * 1000))} "
            f"-c lock_timeout={max(1, int(budget.lock_seconds * 1000))}",
        },
    )
    try:
        await pool.open(wait=True, timeout=budget.connect_seconds)
        saver = bounded_postgres_saver_class()(pool, budget=budget)
        await saver.setup()
        return saver, pool
    except BaseException:
        await pool.close(timeout=budget.cleanup_seconds)
        raise


def postgres_checkpointer(dsn: str) -> Any:
    """Postgres 异步 Checkpointer 的上下文管理器（调用方负责 __aenter__）。

    经由本工厂获取，避免 langgraph import 越出引擎模块
    （tests/architecture/test_harness_contract.py 守卫）。

    Args:
        dsn: Postgres 连接串，如 ``postgresql://user:pass@host:5432/db``。
    """
    try:
        import langgraph.checkpoint.postgres.aio  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "Postgres Checkpointer 需要 ksadk[postgres] extra"
            "（langgraph-checkpoint-postgres + psycopg）；"
            "缺依赖时用 KSADK_CHECKPOINT_DSN 留空走 SQLite 默认。"
        ) from exc

    return _postgres_checkpointer_context(dsn)


@asynccontextmanager
async def _postgres_checkpointer_context(dsn: str) -> Any:
    saver, pool = await create_bounded_postgres_saver(dsn)
    try:
        yield saver
    finally:
        await pool.close(timeout=session_db_budget().cleanup_seconds)


def is_postgres_configured() -> bool:
    """检查是否配置了 Postgres Checkpoint（KSADK_CHECKPOINT_DSN 非空）。"""
    import os

    return bool(os.getenv("KSADK_CHECKPOINT_DSN", "").strip())
