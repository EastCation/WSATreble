from __future__ import annotations


class EngineError(Exception):
    pass


class Engine:
    """Interface implemented by each execution backend."""

    name = "base"

    def __init__(self, cfg, library):
        self.cfg = cfg
        self.library = library
        self._procs: dict[str, object] = {}

    # lifecycle ---------------------------------------------------------------
    def prepare(self, inst: dict, rom: dict):
        """Prepare files/config for an instance (called before start)."""

    def start(self, inst: dict, rom: dict, progress=None) -> dict:
        """Start the instance; return runtime info dict (pid, serial, ...)."""
        raise NotImplementedError

    def stop(self, inst: dict) -> bool:
        raise NotImplementedError

    def is_running(self, inst: dict) -> bool:
        raise NotImplementedError

    def runtime(self, inst: dict) -> dict:
        return self._procs.get(inst["id"], {})
