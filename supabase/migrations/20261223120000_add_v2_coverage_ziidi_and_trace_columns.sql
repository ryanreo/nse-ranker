-- Neon + Astra v2 upgrade columns: data coverage, transparent AI shift tracking, Ziidi availability,
-- PAT/EPS quality metric label, downside volatility, and exit liquidity capacity.
alter table public.rankings add column if not exists coverage int;
alter table public.rankings add column if not exists raw_available_score numeric;
alter table public.rankings add column if not exists requested_move int default 0;
alter table public.rankings add column if not exists actual_move int default 0;
alter table public.rankings add column if not exists quality_metric text;
alter table public.rankings add column if not exists ziidi_status text;
alter table public.rankings add column if not exists ziidi_note text;
alter table public.rankings add column if not exists review_model text;

alter table public.stats add column if not exists downside_vol_yr numeric;
alter table public.stats add column if not exists days_to_exit_50k numeric;
