-- Removes only the two non-unique indexes from the hot-read migration.
begin;
set local lock_timeout = '3s';
set local statement_timeout = '30s';
drop index if exists public.cluster_leads_recent_ids_idx;
drop index if exists public.assessments_cluster_id_id_desc_idx;
commit;
