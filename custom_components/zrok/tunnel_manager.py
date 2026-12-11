"""Manages the lifecycle of zrok tunnel processes."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Optional

from .const import DEFAULT_HA_PORT, SHARE_MODE_RESERVED

_LOGGER = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s]+\.zrok\.io[^\s]*")


@dataclass
class TunnelInfo:
    port: int
    name: str
    process: Optional[asyncio.subprocess.Process] = field(default=None, repr=False)
    url: str = ""
    running: bool = False
    error: str = ""


class TunnelManager:
    """Manages one or more zrok share processes."""

    def __init__(
        self,
        binary_path: str,
        token: str,
        share_mode: str,
        ha_port: int = DEFAULT_HA_PORT,
        extra_services: list[dict] | None = None,
        reserved_token: str = "",
    ) -> None:
        self._binary = binary_path
        self._token = token
        self._share_mode = share_mode
        self._ha_port = ha_port
        self._extra_services = extra_services or []
        self._reserved_token = reserved_token
        self._tunnels: dict[str, TunnelInfo] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start_all(self) -> None:
        """Enable zrok env and start all configured tunnels."""
        await self._enable_env()
        services = [{"name": "homeassistant", "port": self._ha_port}] + self._extra_services
        for svc in services:
            await self._start_tunnel(svc["name"], svc["port"])

    async def stop_all(self) -> None:
        """Terminate all tunnel processes and disable the zrok env."""
        for info in self._tunnels.values():
            await self._stop_tunnel(info)
        self._tunnels.clear()
        await self._disable_env()

    @property
    def tunnels(self) -> dict[str, TunnelInfo]:
        return self._tunnels

    def ha_url(self) -> str:
        t = self._tunnels.get("homeassistant")
        return t.url if t else ""

    def is_running(self) -> bool:
        return any(t.running for t in self._tunnels.values())

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_env(self) -> dict[str, str]:
        """Return an environment dict with ZROK_TOKEN set."""
        env = os.environ.copy()
        env["ZROK_TOKEN"] = self._token
        return env

    async def _run(self, *args: str) -> str:
        """Run the zrok binary with the given arguments and return stdout."""
        _LOGGER.debug("Running command: %s %s", self._binary, " ".join(args))
        try:
            proc = await asyncio.create_subprocess_exec(
                self._binary,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._make_env(),
            )
        except FileNotFoundError:
            raise RuntimeError(
                f"zrok binary not found at '{self._binary}'. "
                "Check the binary directory setting."
            )
        stdout, stderr = await proc.communicate()
        stdout_str = stdout.decode().strip()
        stderr_str = stderr.decode().strip()
        _LOGGER.debug(
            "Command 'zrok %s' exited rc=%s stdout=%r stderr=%r",
            " ".join(args),
            proc.returncode,
            stdout_str,
            stderr_str,
        )
        if proc.returncode not in (0, None):
            raise RuntimeError(
                f"zrok {' '.join(args)} failed (rc={proc.returncode}): "
                f"{stderr_str}"
            )
        return stdout_str

    async def _enable_env(self) -> None:
        """Run `zrok enable` to register the environment."""
        _LOGGER.debug("Enabling zrok environment (binary: %s)", self._binary)
        try:
            await self._run("enable", self._token)
            _LOGGER.debug("zrok environment enabled successfully")
        except RuntimeError as err:
            err_str = str(err).lower()
            if not any(
                marker in err_str
                for marker in (
                    "already enabled",
                    "already have an enabled environment",
                )
            ):
                _LOGGER.warning("zrok enable failed: %s", err)
            else:
                _LOGGER.debug("zrok environment is already enabled")

    async def _disable_env(self) -> None:
        """Run `zrok disable` to clean up the environment."""
        _LOGGER.debug("Disabling zrok environment")
        try:
            await self._run("disable")
        except RuntimeError as err:
            _LOGGER.warning("zrok disable: %s", err)

    async def _start_tunnel(self, name: str, port: int) -> None:
        """Start a single `zrok share` process and capture the tunnel URL."""
        info = TunnelInfo(port=port, name=name)
        self._tunnels[name] = info

        if self._share_mode == SHARE_MODE_RESERVED and self._reserved_token:
            cmd = [
                self._binary,
                "share",
                "reserved",
                self._reserved_token,
                "--headless",
                "--override-endpoint",
                f"http://localhost:{port}",
            ]
        else:
            cmd = [
                self._binary,
                "share",
                "public",
                f"localhost:{port}",
                "--headless",
            ]

        _LOGGER.info("Starting zrok tunnel for %s on port %d", name, port)
        _LOGGER.debug("Tunnel command: %s", " ".join(cmd))

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._make_env(),
            )
        except FileNotFoundError:
            info.error = f"Binary not found at '{self._binary}'"
            _LOGGER.error(
                "zrok binary not found at '%s'. Check the binary directory setting.",
                self._binary,
            )
            return
        except Exception as err:
            info.error = str(err)
            _LOGGER.error("Failed to launch zrok for %s: %s", name, err)
            return

        info.process = proc
        asyncio.get_running_loop().create_task(self._watch_output(info))

    async def _watch_output(self, info: TunnelInfo) -> None:
        """Read stdout of a tunnel process, extract URL, log errors."""
        assert info.process and info.process.stdout
        try:
            async for raw in info.process.stdout:
                line = raw.decode(errors="replace").strip()
                _LOGGER.debug("[zrok/%s] %s", info.name, line)
                if not info.url:
                    m = URL_RE.search(line)
                    if m:
                        info.url = m.group(0)
                        info.running = True
                        _LOGGER.info(
                            "zrok tunnel %s live at %s", info.name, info.url
                        )
        except Exception as err:
            _LOGGER.error("zrok/%s output reader error: %s", info.name, err)
        finally:
            info.running = False
            rc = await info.process.wait()
            _LOGGER.warning("zrok/%s process exited (rc=%d)", info.name, rc)

    async def _stop_tunnel(self, info: TunnelInfo) -> None:
        """Terminate a tunnel process gracefully."""
        if info.process and info.running:
            _LOGGER.info("Stopping zrok tunnel %s", info.name)
            try:
                info.process.terminate()
                await asyncio.wait_for(info.process.wait(), timeout=10)
            except asyncio.TimeoutError:
                info.process.kill()
            info.running = False