-- Apply after forget_personal_preference.sql on the private project.
begin;
alter table public.waku_transcript_policy add column expired_before timestamptz;
update public.waku_transcript_policy set expired_before=statement_timestamp()-make_interval(days=>days);
alter table public.waku_transcript_policy alter column expired_before set not null;

create function public.keep_transcript_cutoff() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
    new.expired_before := greatest(old.expired_before,statement_timestamp()-make_interval(days=>least(old.days,new.days)));
    return new;
end $$;
create trigger waku_keep_transcript_cutoff before update of days on public.waku_transcript_policy
    for each row execute function public.keep_transcript_cutoff();
revoke all on function public.keep_transcript_cutoff() from public,anon,authenticated;

create function public.waku_transcript_cutoff() returns timestamptz
language sql stable security invoker set search_path=pg_catalog as $$
    select greatest(expired_before,statement_timestamp()-make_interval(days=>days))
    from public.waku_transcript_policy where singleton
$$;

create function public.restore_waku_passages(passages jsonb, original_time timestamptz) returns void
language plpgsql security invoker set search_path=pg_catalog,extensions as $$
declare cutoff timestamptz;
begin
    select greatest(expired_before,statement_timestamp()-make_interval(days=>days)) into strict cutoff
        from public.waku_transcript_policy where singleton for share;
    if original_time <= cutoff then return; end if;
    insert into public.waku_transcript_passages
        (exchange_id,role,part,project_scope,recorded_at,preference_observed_at,content,embedding)
    select p.exchange_id,p.role,p.part,p.project_scope,least(original_time,statement_timestamp()),
           coalesce(p.preference_observed_at,'0001-01-01 00:00:00+00'::timestamptz),p.content,p.embedding
    from jsonb_to_recordset(passages) as p(exchange_id text,role text,part integer,project_scope text,
                                          preference_observed_at timestamptz,content text,embedding vector(1536))
    on conflict(exchange_id,role,part) do nothing;
end $$;
revoke all on function public.waku_transcript_cutoff(),public.restore_waku_passages(jsonb,timestamptz)
    from public,anon,authenticated;
grant execute on function public.waku_transcript_cutoff(),public.restore_waku_passages(jsonb,timestamptz)
    to service_role;
-- A lost response must not extend a forget rule when another device later saves a new preference.
create table public.waku_applied_forgets(request_key uuid primary key);
alter table public.waku_applied_forgets enable row level security;
revoke all on public.waku_applied_forgets from public,anon,authenticated,service_role;
grant select,insert on public.waku_applied_forgets to service_role;

create function public.forget_waku_preference_once(
    request_key uuid,requested_at timestamptz,topic_name text,fact_ids bigint[],expected_revision bigint
) returns text language plpgsql security invoker set search_path=pg_catalog as $$
declare cutoff timestamptz;
begin
    lock table public.rag_chunks in share row exclusive mode;
    if exists(select 1 from public.waku_applied_forgets r where r.request_key=$1) then return 'forgotten'; end if;
    if expected_revision is distinct from (select revision from public.waku_preference_state where singleton for update)
        then return 'retry'; end if;
    cutoff := least(requested_at,clock_timestamp());
    insert into public.waku_forgotten_preferences as f values(trim(topic_name),cutoff)
        on conflict(topic) do update set forgotten_at=greatest(f.forgotten_at,excluded.forgotten_at);
    delete from public.rag_chunks where memory_scope='personal' and id=any(fact_ids)
        and coalesce(preference_since,created_at)<=cutoff;
    insert into public.waku_applied_forgets values(request_key);
    update public.waku_preference_state set revision=revision+1 where singleton;
    return 'forgotten';
end $$;
revoke all on function public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint) from public,anon,authenticated;
grant execute on function public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint) to service_role;
create or replace function public.waku_forgetting_rules() returns jsonb
language plpgsql volatile security invoker set search_path=pg_catalog as $$
declare revision_now bigint;
begin
    select revision into strict revision_now from public.waku_preference_state where singleton for share;
    return jsonb_build_object('revision',revision_now,'observed_at',clock_timestamp(),'rules',(select coalesce(
        jsonb_agg(jsonb_build_object('topic',topic,'forgotten_at',forgotten_at)), '[]')
        from public.waku_forgotten_preferences));
end $$;

alter table public.rag_chunks add column project_source_at timestamptz;

create function public.keep_waku_project_decision(
    expected_revision bigint,fact_key text,project_key text,subject text,statement text,embedding extensions.vector,source_time timestamptz
) returns text language plpgsql security invoker set search_path=pg_catalog,extensions as $$
begin
    lock table public.rag_chunks in row exclusive mode;
    if expected_revision is distinct from (select revision from public.waku_preference_state where singleton for share)
        then return 'retry'; end if;
    if statement is null then
        delete from public.rag_chunks c where c.chunk_id=fact_key and c.memory_scope=project_key
            and coalesce(c.project_source_at,'-infinity') <= coalesce(source_time,'-infinity');
        return 'withheld';
    end if;
    insert into public.rag_chunks as c(chunk_id,memory_scope,source,text,embedding,project_source_at)
        values(fact_key,project_key,subject,statement,embedding,source_time)
        on conflict(chunk_id) do update set source=excluded.source,text=excluded.text,
            embedding=excluded.embedding,project_source_at=excluded.project_source_at
        where c.memory_scope=excluded.memory_scope
            and coalesce(c.project_source_at,'-infinity') <= coalesce(excluded.project_source_at,'-infinity')
            and (c.source,c.text,c.project_source_at) is distinct from (excluded.source,excluded.text,excluded.project_source_at);
    return 'saved';
end $$;
revoke all on function public.keep_waku_project_decision(bigint,text,text,text,text,extensions.vector,timestamptz) from public,anon,authenticated;
grant execute on function public.keep_waku_project_decision(bigint,text,text,text,text,extensions.vector,timestamptz) to service_role;
commit;
