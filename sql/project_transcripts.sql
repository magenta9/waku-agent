-- Apply to the dedicated personal Supabase project after scope_personal_facts.sql.
begin;
create extension if not exists pg_cron;

create table public.waku_transcript_passages (
    exchange_id text not null,
    role text not null check (role in ('user', 'assistant')),
    part integer not null check (part >= 0),
    project_scope text,
    recorded_at timestamptz not null default statement_timestamp(),
    content text not null,
    embedding extensions.vector(1536) not null,
    primary key (exchange_id, role, part)
);
create index waku_transcripts_by_project on public.waku_transcript_passages(project_scope, recorded_at);
create index waku_transcripts_by_age on public.waku_transcript_passages(recorded_at);
alter table public.waku_transcript_passages enable row level security;
revoke all on public.waku_transcript_passages from public, anon, authenticated;
grant select, insert, update, delete on public.waku_transcript_passages to service_role;

create function public.match_project_passages(
    wanted_project text, query_embedding extensions.vector(1536), match_count integer
) returns table (exchange_id text, role text, part integer, recorded_at timestamptz, content text)
language sql stable security invoker set search_path = pg_catalog, extensions as $$
    select p.exchange_id, p.role, p.part, p.recorded_at, p.content
    from public.waku_transcript_passages p
    where p.project_scope = wanted_project
      and p.recorded_at > statement_timestamp() - interval '30 days'
    order by p.embedding <=> query_embedding, p.recorded_at desc, p.exchange_id, p.role, p.part
    limit least(greatest(match_count, 0), 8)
$$;

create function public.purge_expired_waku_transcripts() returns void
language sql security invoker set search_path = pg_catalog as $$
    delete from public.waku_transcript_passages
    where recorded_at <= statement_timestamp() - interval '30 days'
$$;
revoke all on function public.match_project_passages(text, extensions.vector, integer)
    from public, anon, authenticated;
grant execute on function public.match_project_passages(text, extensions.vector, integer) to service_role;
revoke all on function public.purge_expired_waku_transcripts() from public, anon, authenticated;
grant execute on function public.purge_expired_waku_transcripts() to service_role;

select cron.schedule('waku-expire-project-transcripts', '*/15 * * * *',
                     'select public.purge_expired_waku_transcripts()');
commit;
