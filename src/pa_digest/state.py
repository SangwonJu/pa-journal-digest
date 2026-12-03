from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from .models import Article


class AmbiguousBatchError(RuntimeError):
    pass


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "articles": {}, "batches": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    @property
    def sent_ids(self) -> set[str]:
        return set(self.data.get("articles", {}))

    def sent_ids_on(self, local_date: date, tz: tzinfo) -> set[str]:
        """Articles whose delivery happened on the given local calendar date."""
        found: set[str] = set()
        for stable_id, entry in self.data.get("articles", {}).items():
            try:
                sent_at = datetime.fromisoformat(str(entry.get("sent_at")))
            except (TypeError, ValueError):
                continue
            if sent_at.tzinfo and sent_at.astimezone(tz).date() == local_date:
                found.add(stable_id)
        return found

    def records_sent_on(self, local_date: date, tz: tzinfo) -> list[dict[str, Any]]:
        """Public records of the papers in batches delivered on the given local calendar date."""
        today_ids = self.sent_ids_on(local_date, tz)
        records: dict[str, dict[str, Any]] = {}
        for batch in self.data.get("batches", {}).values():
            if batch.get("status") != "sent":
                continue
            for record in batch.get("items", []):
                article = Article.model_validate(record)
                if article.stable_id in today_ids:
                    records[article.stable_id] = record
        return list(records.values())

    @property
    def skipped_ids(self) -> set[str]:
        return set(self.data.get("skipped", {}))

    def mark_skipped(self, articles: list[Article], reason: str, checked_at: str) -> None:
        """Remember items judged not worth sending (e.g. editorials) so they are not summarized again."""
        skipped = self.data.setdefault("skipped", {})
        for article in articles:
            skipped[article.stable_id] = {
                "reason": reason,
                "checked_at": checked_at,
                "title": article.title,
                "journal": article.journal,
            }
            self.data.setdefault("pending", {}).pop(article.stable_id, None)

    @property
    def pending_records(self) -> list[dict[str, Any]]:
        return [
            entry["item"]
            for entry in self.data.get("pending", {}).values()
            if isinstance(entry, dict) and isinstance(entry.get("item"), dict)
        ]

    def pending_first_seen(self, stable_id: str) -> datetime | None:
        entry = self.data.get("pending", {}).get(stable_id)
        if not isinstance(entry, dict) or not entry.get("first_seen_at"):
            return None
        try:
            return datetime.fromisoformat(str(entry["first_seen_at"]))
        except ValueError:
            return None

    def update_pending(
        self,
        waiting: list[Article],
        resolved_ids: set[str],
        checked_at: str,
    ) -> bool:
        pending = self.data.setdefault("pending", {})
        before = json.dumps(pending, ensure_ascii=False, sort_keys=True)
        for stable_id in resolved_ids | self.sent_ids:
            pending.pop(stable_id, None)
        for article in waiting:
            existing = pending.get(article.stable_id, {})
            pending[article.stable_id] = {
                "first_seen_at": existing.get("first_seen_at", checked_at),
                "last_checked_at": checked_at,
                "item": article.public_record(),
            }
        after = json.dumps(pending, ensure_ascii=False, sort_keys=True)
        return before != after

    def active_prepared_batch(self, now: datetime | None = None) -> tuple[str, dict[str, Any]] | None:
        now = now or datetime.now(UTC)
        prepared = [
            (batch_id, batch)
            for batch_id, batch in self.data.get("batches", {}).items()
            if batch.get("status") == "prepared"
        ]
        if not prepared:
            return None
        prepared.sort(key=lambda item: item[1]["created_at"])
        batch_id, batch = prepared[0]
        created = datetime.fromisoformat(batch["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if now - created >= timedelta(hours=24):
            raise AmbiguousBatchError(
                f"Batch {batch_id} has been prepared for 24 hours or more. "
                "Check Resend before retrying to avoid a duplicate email."
            )
        return batch_id, batch

    def prepare(self, batch_id: str, idempotency_key: str, articles: list[Article], created_at: str) -> None:
        self.data.setdefault("batches", {})[batch_id] = {
            "status": "prepared",
            "created_at": created_at,
            "idempotency_key": idempotency_key,
            "items": [article.model_dump(mode="json") for article in articles],
        }

    def update_batch_items(self, batch_id: str, articles: list[Article]) -> None:
        """Retain the generated summary and tags for the downloadable archive."""
        self.data["batches"][batch_id]["items"] = [
            article.model_dump(mode="json") for article in articles
        ]

    def mark_sent(self, batch_id: str, articles: list[Article], sent_at: str) -> None:
        batch = self.data["batches"][batch_id]
        if batch.get("status") == "sent":
            return
        batch["status"] = "sent"
        batch["sent_at"] = sent_at
        for article in articles:
            self.data.setdefault("articles", {})[article.stable_id] = {
                "batch_id": batch_id,
                "sent_at": sent_at,
                "doi": normalize_nullable(article.doi),
                "title": article.title,
                "journal": article.journal,
                "publication_date": article.publication_date.isoformat(),
            }
            self.data.setdefault("pending", {}).pop(article.stable_id, None)

    def is_batch_sent(self, batch_id: str) -> bool:
        return self.data.get("batches", {}).get(batch_id, {}).get("status") == "sent"

    def has_daily_delivery(self, digest_date: str) -> bool:
        prefix = f"{digest_date}-"
        return any(
            batch_id.startswith(prefix)
            and "-resend-" not in batch_id
            and batch.get("status") == "sent"
            for batch_id, batch in self.data.get("batches", {}).items()
        )

    def latest_sent_batch(self) -> tuple[str, dict[str, Any]] | None:
        sent = [
            (batch_id, batch)
            for batch_id, batch in self.data.get("batches", {}).items()
            if batch.get("status") == "sent"
        ]
        if not sent:
            return None
        return max(sent, key=lambda item: item[1].get("sent_at", item[1]["created_at"]))


def normalize_nullable(value: str | None) -> str | None:
    from .models import normalize_doi

    return normalize_doi(value)
