#!/usr/bin/env python3
"""Small JSON state storage for Revival Detector."""

import json
import logging
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)


class StateStorage:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}

        try:
            return json.loads(self.path.read_text())
        except Exception as exc:
            logger.error("Failed to load state from %s: %s", self.path, exc)
            return {}

    def save(self, state: Dict[str, Any]) -> None:
        try:
            tmp_path = self.path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True, default=str))
            tmp_path.replace(self.path)
        except Exception as exc:
            logger.error("Failed to save state to %s: %s", self.path, exc)
