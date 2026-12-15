-- ============================================================================
-- Location Automate — Supabase schema
-- ============================================================================
-- Run this in the Supabase SQL editor (or psql) once, before starting the
-- backend (backend/main.py).
--
-- The backend connects with the service_role key, which BYPASSES Row Level
-- Security. RLS is enabled on every table with NO permissive policies, so the
-- public anon/authenticated roles get nothing — only the server-side key (kept
-- out of the browser and out of git) can read or write. Never expose the
-- service_role key to a client.
-- ============================================================================

-- gen_random_uuid()
create extension if not exists pgcrypto;

-- Operator routing table: how to format a request and which number to send to.
create table if not exists public.operators (
  name        text primary key,          -- canonical key: jio / airtel / idea / bsnl
  format      text not null default '{num}',
  target_num  text not null default '',  -- service number (digits only)
  updated_at  timestamptz not null default now()
);

-- Locate requests: one per number to locate (mirrors the desktop CSV columns).
create table if not exists public.locate_requests (
  id          uuid primary key default gen_random_uuid(),
  mobile      text not null,
  operator    text default '',
  target_num  text default '',
  message     text default '',
  status      text not null default 'pending'
                check (status in ('pending','sent','replied','located','failed')),
  sent_at     timestamptz,
  reply       text default '',
  reply_at    timestamptz,
  lat         text default '',
  long        text default '',
  maps_link   text default '',
  created_at  timestamptz not null default now()
);
create index if not exists locate_requests_mobile_idx on public.locate_requests (mobile);
create index if not exists locate_requests_status_idx on public.locate_requests (status);

-- Received SMS (cloud mode stores pushed sms:received here; the raw inbox).
create table if not exists public.received_sms (
  id           text primary key,         -- sender:timestamp (dedupe key)
  from_number  text default '',
  text         text default '',
  received_at  timestamptz not null default now(),
  created_at   timestamptz not null default now()
);
create index if not exists received_sms_received_idx on public.received_sms (received_at desc);

-- WhatsApp intake: numbers submitted over WhatsApp, awaiting operator review.
-- Consent gate: a row stays 'pending' until a human approves it, at which point
-- a locate_request is created. Nothing here is located automatically.
create table if not exists public.whatsapp_intake (
  id           uuid primary key default gen_random_uuid(),
  mobile       text not null,
  operator     text default '',
  from_wa      text default '',
  status       text not null default 'pending'
                 check (status in ('pending','approved','rejected')),
  received_at  timestamptz not null default now()
);
create unique index if not exists whatsapp_intake_pending_uq
  on public.whatsapp_intake (mobile) where status = 'pending';

-- Arbitrary key/value app settings (JSON values).
create table if not exists public.app_settings (
  key         text primary key,
  value       jsonb,
  updated_at  timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Lock everything down: enable RLS, add no policies. service_role bypasses RLS.
-- ---------------------------------------------------------------------------
alter table public.operators       enable row level security;
alter table public.locate_requests enable row level security;
alter table public.received_sms    enable row level security;
alter table public.whatsapp_intake enable row level security;
alter table public.app_settings    enable row level security;

-- Seed the four Indian networks (fill in real service numbers via the backend
-- or the Supabase editor — left blank here on purpose, never commit real ones).
insert into public.operators (name, format, target_num) values
  ('jio',    '{num}',         ''),
  ('airtel', '{num}',         ''),
  ('idea',   'CEL {num}',     ''),
  ('bsnl',   'Getloc {num}',  '')
on conflict (name) do nothing;
