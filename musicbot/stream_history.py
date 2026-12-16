"""
Smakbot: the most streamed radio stations (radio.py, any provider), kept apart from
the song statistics.

A live stream isn't a song: it has no file, so it never counted as a play,
but it was counted as a song request, once per mirror server it happened to
use. Now streams aren't song requests at all (playlist._record_request), and
each channel listened to is counted here instead, the way a song play is
counted: once it has played for CACHE_MIN_PLAY_SECONDS, from whichever path
ends it (finished, skipped, stopped, disconnected). Its listening time is
added up too, and who asked for it.

Kept in config/stream_history.json (the mounted config folder, like
request_history.json):
    {"channels": {"somafm:groovesalad": {"title": "SomaFM: Groove Salad", "plays": 4,
        "seconds": 9120.0, "last": 1797397330.0,
        "by": {"<user id>": {"name": "smakus", "plays": 3}}}}}

Plain Python, no Discord objects inside, so it can be tested on its own.
"""

import json
import logging
import pathlib
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

STREAM_HISTORY_FILE = "stream_history.json"


class StreamHistory:
    """Per channel: how often it was listened to, for how long, and by whom."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self.data: Dict[str, Any] = {"channels": {}}
        try:
            if self.path.is_file():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded.get("channels"), dict):
                    self.data = loaded
        except (OSError, ValueError):
            log.warning("Could not read %s, starting stream history afresh.", self.path)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def record(
        self,
        key: str,
        title: str,
        seconds: float,
        user_id: Optional[int] = None,
        user_name: str = "",
        now: Optional[float] = None,
    ) -> None:
        """Count one listen of the station `key` ("somafm:groovesalad"; a URL for other streams), `seconds` long."""
        if not key:
            return
        chan = self.data["channels"].setdefault(
            key, {"title": title or key, "plays": 0, "seconds": 0.0, "last": 0.0, "by": {}}
        )
        chan["title"] = title or chan.get("title") or key
        chan["plays"] = int(chan.get("plays", 0)) + 1
        chan["seconds"] = round(float(chan.get("seconds", 0.0)) + max(0.0, float(seconds)), 1)
        chan["last"] = time.time() if now is None else now
        if user_id is not None:
            who = chan.setdefault("by", {}).setdefault(str(user_id), {"name": user_name, "plays": 0})
            who["name"] = user_name or who.get("name", "")
            who["plays"] = int(who.get("plays", 0)) + 1
        self._save()

    def top(self, count: int) -> List[Dict[str, Any]]:
        """The most streamed channels: most listens first, then most listened."""
        rows = []
        for key, chan in self.data["channels"].items():
            by = sorted(chan.get("by", {}).values(), key=lambda w: -int(w.get("plays", 0)))
            rows.append(
                {
                    "channel": key,
                    "title": chan.get("title", key),
                    "plays": int(chan.get("plays", 0)),
                    "minutes": round(float(chan.get("seconds", 0.0)) / 60),
                    "top_listener": by[0].get("name") if by else None,
                    "last": chan.get("last"),
                }
            )
        rows.sort(key=lambda r: (-r["plays"], -r["minutes"]))
        return rows[: max(0, count)]
