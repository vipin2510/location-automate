"""Supabase (PostgREST) data access using the service_role key.

Server-side only. The service_role key bypasses RLS, so this module must never
run in the browser and the key must never be committed or returned to a client.

If Supabase isn't configured (no SUPABASE_URL / SUPABASE_SERVICE_KEY), every call
raises SupabaseNotConfigured so routes can return a clear 503.
"""

import requests

from .config import supabase_settings, supabase_configured


class SupabaseNotConfigured(RuntimeError):
    pass


class SupabaseError(RuntimeError):
    pass


def _base():
    if not supabase_configured():
        raise SupabaseNotConfigured(
            "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_KEY "
            "in the environment or backend/.env (see .env.example), then run the "
            "schema in supabase_schema.sql."
        )
    s = supabase_settings()
    return s["url"] + "/rest/v1", s["service_key"]


def _headers(key, prefer=None):
    h = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    if prefer:
        h["Prefer"] = prefer
    return h


def select(table, params=None):
    base, key = _base()
    r = requests.get(f"{base}/{table}", headers=_headers(key),
                     params={"select": "*", **(params or {})}, timeout=20)
    if r.status_code >= 400:
        raise SupabaseError(f"select {table}: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def insert(table, row, upsert=False):
    base, key = _base()
    prefer = "return=representation"
    if upsert:
        prefer += ",resolution=merge-duplicates"
    r = requests.post(f"{base}/{table}", headers=_headers(key, prefer),
                      json=row, timeout=20)
    if r.status_code >= 400:
        raise SupabaseError(f"insert {table}: HTTP {r.status_code} {r.text[:200]}")
    data = r.json()
    return data[0] if isinstance(data, list) and data else data


def update(table, match, patch):
    base, key = _base()
    params = {k: f"eq.{v}" for k, v in match.items()}
    r = requests.patch(f"{base}/{table}", headers=_headers(key, "return=representation"),
                       params=params, json=patch, timeout=20)
    if r.status_code >= 400:
        raise SupabaseError(f"update {table}: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def delete(table, match):
    base, key = _base()
    params = {k: f"eq.{v}" for k, v in match.items()}
    r = requests.delete(f"{base}/{table}", headers=_headers(key), params=params, timeout=20)
    if r.status_code >= 400:
        raise SupabaseError(f"delete {table}: HTTP {r.status_code} {r.text[:200]}")
    return True
