-- Apply after preference_corrections.sql and transcript_retention.sql on the private project.
begin;
create table public.waku_forgotten_preferences (
    topic text primary key check (length(trim(topic)) between 1 and 240),
    forgotten_at timestamptz not null
);
alter table public.waku_forgotten_preferences enable row level security;
revoke all on public.waku_forgotten_preferences from public,anon,authenticated,service_role;
grant select,insert,update on public.waku_forgotten_preferences to service_role;

create function public.forget_waku_preference(topic_name text, fact_ids bigint[], expected_revision bigint)
returns text language plpgsql security invoker set search_path=pg_catalog as $$
begin
    lock table public.rag_chunks in share row exclusive mode;
    if expected_revision is distinct from (select revision from public.waku_preference_state where singleton for update)
        then return 'retry'; end if;
    insert into public.waku_forgotten_preferences values (trim(topic_name),clock_timestamp())
        on conflict (topic) do update set forgotten_at=excluded.forgotten_at;
    delete from public.rag_chunks where memory_scope='personal' and id=any(fact_ids);
    update public.waku_preference_state set revision=revision+1 where singleton;
    return 'forgotten';
end $$;

create function public.waku_forgetting_rules() returns jsonb
language plpgsql volatile security invoker set search_path=pg_catalog as $$
begin
    perform revision from public.waku_preference_state where singleton for share;
    return jsonb_build_object('observed_at',clock_timestamp(),'rules',(select coalesce(
        jsonb_agg(jsonb_build_object('topic',topic,'forgotten_at',forgotten_at)), '[]')
        from public.waku_forgotten_preferences));
end $$;

-- The archive still expires by its server-assigned insertion timestamp. Screen
-- in-flight exchanges by the server timestamp observed when the turn began.
alter table public.waku_transcript_passages add column preference_observed_at timestamptz;
create or replace function public.match_project_passages(
    wanted_project text, query_embedding extensions.vector(1536), match_count integer
) returns table (exchange_id text, role text, part integer, recorded_at timestamptz, content text)
language sql stable security invoker set search_path=pg_catalog,extensions as $$
    select p.exchange_id,p.role,p.part,coalesce(p.preference_observed_at,p.recorded_at),p.content
    from public.waku_transcript_passages p
    where p.project_scope=wanted_project and p.recorded_at > statement_timestamp() -
        (select make_interval(days => s.days) from public.waku_transcript_policy s where singleton)
    order by p.embedding <=> query_embedding,p.recorded_at desc,p.exchange_id,p.role,p.part
    limit least(greatest(match_count,0),8)
$$;
revoke all on function public.forget_waku_preference(text,bigint[],bigint),public.waku_forgetting_rules()
    from public,anon,authenticated;
grant execute on function public.forget_waku_preference(text,bigint[],bigint),public.waku_forgetting_rules()
    to service_role;
commit;
