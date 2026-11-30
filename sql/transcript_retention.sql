-- Apply after project_transcripts.sql. One policy covers the private Supabase project.
begin;
create table public.waku_transcript_policy (
    singleton boolean primary key check (singleton),
    days integer not null check (days > 0),
    proposed_days integer,
    proposed_count bigint,
    proposal uuid
);
insert into public.waku_transcript_policy(singleton, days) values (true, 30);
alter table public.waku_transcript_policy enable row level security;
revoke all on public.waku_transcript_policy from public, anon, authenticated, service_role;
grant select, update on public.waku_transcript_policy to service_role;

create or replace function public.match_project_passages(
    wanted_project text, query_embedding extensions.vector(1536), match_count integer
) returns table (exchange_id text, role text, part integer, recorded_at timestamptz, content text)
language sql stable security invoker set search_path = pg_catalog, extensions as $$
    select p.exchange_id, p.role, p.part, p.recorded_at, p.content
    from public.waku_transcript_passages p
    where p.project_scope = wanted_project and p.recorded_at > statement_timestamp() -
        (select make_interval(days => s.days) from public.waku_transcript_policy s where singleton)
    order by p.embedding <=> query_embedding, p.recorded_at desc, p.exchange_id, p.role, p.part
    limit least(greatest(match_count, 0), 8)
$$;

create or replace function public.purge_expired_waku_transcripts() returns void
language plpgsql security invoker set search_path = pg_catalog as $$
declare period integer;
begin
    select days into strict period from public.waku_transcript_policy where singleton for share;
    delete from public.waku_transcript_passages where recorded_at <= statement_timestamp() - make_interval(days => period);
end
$$;

create function public.configure_transcript_retention(
    operation text, requested_days integer default null, ticket uuid default null
) returns jsonb language plpgsql security invoker set search_path = pg_catalog as $$
declare
    policy public.waku_transcript_policy%rowtype;
    cutoff timestamptz;
    affected bigint;
begin
    if operation = 'status' then
        return (select jsonb_build_object('state','active','days',days) from public.waku_transcript_policy where singleton);
    end if;
    select * into strict policy from public.waku_transcript_policy where singleton for update;
    if operation in ('confirm','cancel') then
        if ticket is null or ticket is distinct from policy.proposal then
            return jsonb_build_object('state','stale','days',policy.days);
        end if;
        if operation = 'cancel' then
            update public.waku_transcript_policy set proposed_days=null, proposed_count=null, proposal=null where singleton;
            return jsonb_build_object('state','cancelled','days',policy.days);
        end if;
        requested_days := policy.proposed_days;
    elsif operation is distinct from 'set' or requested_days is null or requested_days < 1 then
        raise exception 'Expected a positive retention period or a confirmed proposal' using errcode='22023';
    end if;
    -- Reject periods outside the database timestamp range before storing a policy.
    perform statement_timestamp() - make_interval(days => requested_days);
    if requested_days = policy.days then
        return jsonb_build_object('state','active','days',policy.days);
    end if;

    -- Count whole messages against the same locked archive that confirmation can remove.
    lock table public.waku_transcript_passages in share row exclusive mode;
    cutoff := clock_timestamp() - make_interval(days => least(requested_days, policy.days));
    if requested_days < policy.days then
        select count(distinct (exchange_id,role)) into affected from public.waku_transcript_passages where recorded_at <= cutoff;
        if operation = 'set' or affected <> policy.proposed_count then
            if policy.proposal is null or requested_days is distinct from policy.proposed_days or affected <> policy.proposed_count then
                policy.proposal := gen_random_uuid();
                update public.waku_transcript_policy set proposed_days=requested_days, proposed_count=affected, proposal=policy.proposal where singleton;
            end if;
            return jsonb_build_object('state','preview','days',policy.days,'requested',requested_days,'messages',affected,'ticket',policy.proposal);
        end if;
    end if;
    -- Extending cannot revive passages already expired under the old policy.
    delete from public.waku_transcript_passages where recorded_at <= cutoff;
    update public.waku_transcript_policy set days=requested_days, proposed_days=null, proposed_count=null, proposal=null where singleton;
    return jsonb_build_object('state','applied','days',requested_days,'messages',affected);
end
$$;
revoke all on function public.configure_transcript_retention(text,integer,uuid) from public,anon,authenticated;
grant execute on function public.configure_transcript_retention(text,integer,uuid) to service_role;
commit;
