"""Docker implementation of :class:`PerformerRuntime` (spec 146 / issue #200).

This is a **wrapper, not a rewrite**. Every behaviour still lives in
``performer_lifecycle``; this module only presents it through the runtime
Protocol so a second runtime can exist beside it.

Two reasons it wraps rather than absorbs:

* ``performer_lifecycle`` is imported directly by ``bench/runner.py``,
  ``__main__.py`` and five test modules. Moving its contents would break all of
  them for no benefit.
* Spec 146's FR-002 requires the Docker path to behave identically, evidenced by
  its existing tests passing **unmodified**. Code that is not touched cannot
  regress, which makes that requirement nearly free to satisfy.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog

from coordinare.services import performer_lifecycle
from coordinare.services.performer_runtime import StartedPerformer
from coordinare.services.run_log import LOG_CHUNK_BYTES

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import AsyncGenerator

    from coordinare_service_inference.environment.runtime import RuntimePolicy

    from coordinare.models.performer_endpoint import PerformerEndpointConfig
    from coordinare.services.run_log import RunLogIO

_log = structlog.get_logger(__name__)


class DockerRuntime:
    """Runs performers as local Docker containers.

    *image_resolver* (optional, #526) pins the configured image tag to its
    registry digest before the container starts. ``None`` (tests, bench) pins
    nothing and the image is used verbatim.
    """

    def __init__(self, image_resolver: Any = None) -> None:
        self._image_resolver = image_resolver

    async def start_ephemeral(
        self,
        config: PerformerEndpointConfig,
        *,
        extra_labels: dict[str, str] | None = None,
        backend: str | None = None,
        runtime_policy: RuntimePolicy | None = None,
    ) -> StartedPerformer:
        config = await self._pinned(config)
        runtime_kwargs = {"runtime_policy": runtime_policy} if runtime_policy is not None else {}
        started = await performer_lifecycle.start_ephemeral(
            config,
            extra_labels=extra_labels,
            backend=backend,
            **runtime_kwargs,
        )
        return StartedPerformer(handle=started.container_id, endpoint=started.endpoint, image_ref=config.image)

    async def _pinned(
        self, config: PerformerEndpointConfig,
    ) -> PerformerEndpointConfig:
        if self._image_resolver is None or config.image is None:
            return config
        image = await self._image_resolver.pin(config.image)
        if image == config.image:
            return config
        return config.model_copy(update={"image": image})

    async def stop(self, handle: str, *, timeout_s: int = 10) -> None:
        # 449: a proxied performer's proxy and network go with it, so a fixed port is free for
        # the next start. Its label is read while it still exists (it is ``--rm``).
        # A performer that did not stop (stop is best effort) keeps its port and its way out.
        egress = await performer_lifecycle.egress_of(handle)
        await performer_lifecycle.stop(handle, timeout_s=timeout_s)
        if not egress:
            return
        if await performer_lifecycle.gone(handle):
            await performer_lifecycle.remove_egress(egress)
        else:
            # Its proxy follows it out once it does stop; a later proxied start sweeps the network.
            _log.warning("docker_runtime.egress_kept", container_id=handle, egress=egress)

    async def confirm_stopped(self, handle: str, *, timeout_s: int = 10) -> bool:
        """218 (review round 3): True only when docker proves the container can no longer write.

        ``docker stop`` returns once the container has exited. If it fails, only a
        "No such container" answer from ``docker container inspect`` proves the container
        was removed (``--rm``). A container still running, an unreadable answer, or any
        other error is False. A subprocess error propagates to the caller, which fails closed.
        """
        stop = await asyncio.create_subprocess_exec(
            "docker", "stop", "--time", str(timeout_s), "--", handle,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(stop.wait(), timeout=timeout_s + 15)
        if stop.returncode == 0:
            return True
        inspect = await asyncio.create_subprocess_exec(
            "docker", "container", "inspect", "--format", "{{.State.Running}}", "--", handle,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(inspect.communicate(), timeout=20.0)
        if inspect.returncode != 0:
            return "No such container" in err.decode(errors="replace")
        return out.decode(errors="replace").strip() == "false"

    async def tail_logs(self, handle: str, *, lines: int = 200) -> list[str]:
        import asyncio

        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "logs",
                "--tail",
                str(lines),
                handle,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except (OSError, TimeoutError):
            return []
        return stdout.decode(errors="replace").splitlines()[-lines:]

    async def iter_logs(self, handle: str, *, io: RunLogIO | None = None) -> AsyncGenerator[bytes, None]:
        """132: the container's complete output, read from ``docker logs`` in chunks.

        stderr is merged into the stream, as the live tail merges it. A reader that
        stops early kills the ``docker logs`` process. The pipe is read asynchronously,
        so ``io`` is not needed and is ignored.
        """
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "logs",
            handle,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            if proc.stdout is None:
                return
            while chunk := await proc.stdout.read(LOG_CHUNK_BYTES):
                yield chunk
            returncode = await proc.wait()
            if returncode != 0:
                _log.warning("docker_runtime.logs_failed", container_id=handle, rc=returncode)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def cleanup_orphaned(self, performer_id: str | None = None) -> int:
        return await performer_lifecycle.cleanup_orphaned_containers(performer_id)
