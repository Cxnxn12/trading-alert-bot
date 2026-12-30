import logging
import os
import threading
from datetime import datetime, timezone
from typing import Optional

import requests

log = logging.getLogger("alert_bot.cloud")

STATE_KEY = "__trading_alert_bot_state__"


class SupabaseStateSync:
    """
    Synchronise automatiquement les alertes, l'historique et la configuration
    dans une ligne JSON Supabase (compatible directement avec la table `signals`
    existante de smc_bot : colonnes `id, created_at, key, data`).
    """

    def __init__(self):
        self.url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        self.key = os.getenv("SUPABASE_KEY", "").strip()
        self.table = os.getenv("SUPABASE_TABLE", "signals").strip() or "signals"
        self.enabled = bool(self.url and self.key)
        self._row_id: Optional[int] = None
        self._lock = threading.Lock()
        self.last_sync_ok: Optional[bool] = None
        self.last_sync_at: Optional[str] = None

    @property
    def endpoint(self) -> str:
        return f"{self.url}/rest/v1/{self.table}"

    @property
    def headers(self) -> dict:
        return {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
        }

    def load_snapshot(self) -> Optional[dict]:
        """Récupère l'état sauvegardé sur Supabase au démarrage du conteneur Render."""
        if not self.enabled:
            return None
        try:
            r = requests.get(
                self.endpoint,
                headers=self.headers,
                params={
                    "key": f"eq.{STATE_KEY}",
                    "select": "id,data",
                    "order": "id.desc",
                    "limit": "1",
                },
                timeout=12,
            )
            if not r.ok:
                log.warning("Supabase load HTTP %s: %s", r.status_code, r.text[:160])
                return None
            rows = r.json()
            if not rows:
                return None
            self._row_id = rows[0].get("id")
            data = rows[0].get("data")
            if isinstance(data, dict):
                log.info("État restauré depuis Supabase (row id=%s)", self._row_id)
                self.last_sync_ok = True
                return data
            return None
        except Exception as exc:
            log.warning("Erreur lecture Supabase: %s", exc)
            return None

    def save_snapshot_async(self, snapshot: dict) -> None:
        """Sauvegarde en arrière-plan sans ralentir le flux temps réel."""
        if not self.enabled:
            return
        threading.Thread(target=self._save_sync, args=(snapshot,), daemon=True).start()

    def _save_sync(self, snapshot: dict) -> None:
        with self._lock:
            now_iso = datetime.now(timezone.utc).isoformat()
            try:
                if self._row_id is None:
                    r_find = requests.get(
                        self.endpoint,
                        headers=self.headers,
                        params={
                            "key": f"eq.{STATE_KEY}",
                            "select": "id",
                            "order": "id.desc",
                            "limit": "1",
                        },
                        timeout=10,
                    )
                    if r_find.ok and r_find.json():
                        self._row_id = r_find.json()[0].get("id")

                if self._row_id is not None:
                    r = requests.patch(
                        self.endpoint,
                        headers={**self.headers, "Prefer": "return=minimal"},
                        params={"id": f"eq.{self._row_id}"},
                        json={"created_at": now_iso, "data": snapshot},
                        timeout=12,
                    )
                    if r.ok:
                        self.last_sync_ok = True
                        self.last_sync_at = now_iso
                        return
                    self._row_id = None

                # Création initiale de la ligne d'état
                r_post = requests.post(
                    self.endpoint,
                    headers={**self.headers, "Prefer": "return=representation"},
                    json={"created_at": now_iso, "key": STATE_KEY, "data": snapshot},
                    timeout=12,
                )
                if r_post.ok:
                    created = r_post.json()
                    if isinstance(created, list) and created:
                        self._row_id = created[0].get("id")
                    self.last_sync_ok = True
                    self.last_sync_at = now_iso
                else:
                    self.last_sync_ok = False
                    log.warning("Supabase save HTTP %s: %s", r_post.status_code, r_post.text[:160])
            except Exception as exc:
                self.last_sync_ok = False
                log.warning("Erreur écriture Supabase: %s", exc)
