"""Atomic file bridge with queued signal inbox for EA_BrandNew_VIP.mq5."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

from .schemas import EaCommandPayload, EaState, RemoteAction, VipEaSignalPayload

logger = logging.getLogger(__name__)


class VipMt5Bridge:
    """Isolated IPC bridge writing queued VIP signals and reading ea_state.json."""

    def __init__(self, bridge_dir: Path) -> None:
        self.bridge_dir = bridge_dir
        self.signals_dir = self.bridge_dir / "signals"
        self.command_path = self.bridge_dir / "ea_command.json"
        self.state_path = self.bridge_dir / "ea_state.json"

    def ensure_dirs(self) -> None:
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.signals_dir.mkdir(parents=True, exist_ok=True)

    def _atomic_write_json(self, target: Path, data: dict) -> Path:
        self.ensure_dirs()
        tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        last_exc: Exception | None = None
        try:
            for attempt in range(5):
                try:
                    tmp_path.write_text(payload, encoding="utf-8")
                    os.replace(tmp_path, target)
                    return target
                except (PermissionError, OSError) as exc:
                    last_exc = exc
                    if attempt < 4:
                        time.sleep(0.05 * (attempt + 1))
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        logger.warning("Failed writing %s after retries: %s", target.name, last_exc)
        if last_exc is not None:
            raise last_exc
        raise OSError(f"Failed writing {target.name}")

    def _read_json(self, path: Path) -> dict | None:
        if not path.exists():
            return None
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                raw = path.read_text(encoding="utf-8-sig").strip()
                if not raw:
                    return None
                return json.loads(raw)
            except (PermissionError, OSError, json.JSONDecodeError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.05)
        logger.warning("Failed reading %s: %s", path.name, last_exc)
        return None

    def read_ea_state(self) -> EaState | None:
        """Read latest ea_state.json written by EA_BrandNew_VIP.mq5."""
        data = self._read_json(self.state_path)
        if data is None:
            return None
        try:
            return EaState.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Invalid ea_state.json schema: %s", exc)
            return None

    def write_signal(self, signal: VipEaSignalPayload) -> Path:
        """Queue a signal atomically into signals/sig_<unix>_<id>.json (no overwrite races)."""
        safe_id = "".join(ch for ch in signal.signal_id if ch.isalnum() or ch in ("_", "-"))
        target = self.signals_dir / f"sig_{signal.generated_at_unix}_{safe_id}.json"
        return self._atomic_write_json(target, signal.model_dump())

    def send_command(
        self,
        action: RemoteAction,
        target_tag: str = "",
        ticket: int = 0,
    ) -> EaCommandPayload:
        """Write an immediate control command to ea_command.json."""
        cmd = EaCommandPayload(
            command_id=uuid.uuid4().hex[:12],
            action=action,
            issued_at_unix=int(time.time()),
            target_tag=target_tag,
            ticket=ticket,
        )
        self._atomic_write_json(self.command_path, cmd.model_dump())
        return cmd
