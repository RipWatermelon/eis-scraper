-- Run this ONCE in Supabase: SQL Editor -> New query -> paste -> Run.
-- It only adds four empty columns. Nothing existing is changed or deleted.
alter table public.eis_listings
  add column if not exists cpv_main text,             -- main code with its name: "45000000-7 Celtniecības darbi."
  add column if not exists cpv_additional text,       -- the other codes with names, separated by ", "
  add column if not exists cpv_codes text[],          -- all codes as plain 8-digit numbers, for filters and emails
  add column if not exists cpv_checked_at timestamp;  -- when the scraper last looked (Riga time); empty = not yet

-- Tell Supabase's API about the new columns straight away.
notify pgrst, 'reload schema';
