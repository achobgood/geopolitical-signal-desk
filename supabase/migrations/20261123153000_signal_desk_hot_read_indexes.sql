-- These small tables have measured full scans on the dashboard and synthesis
-- paths. Keep the migration transactional and fail quickly on lock contention.
set local lock_timeout = '3s';
set local statement_timeout = '30s';

create index assessments_cluster_id_id_desc_idx
  on public.assessments (cluster_id, id desc);

create index cluster_leads_recent_ids_idx
  on public.cluster_leads (linked_at desc, cluster_id desc, lead_id desc);
