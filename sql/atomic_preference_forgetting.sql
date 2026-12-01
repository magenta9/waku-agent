-- Apply once after restore_personal_transcripts.sql, before upgrading the clients.
begin;
lock table public.rag_chunks in share row exclusive mode;
alter table public.waku_preference_history
    add column preference_since timestamptz,
    alter column fact_id drop not null,
    drop constraint waku_preference_history_fact_id_fkey,
    add foreign key (fact_id) references public.rag_chunks(id) on delete set null;
-- Older deployments recorded replacement times only. Merging duplicate facts
-- could put several independent histories under one fact ID, so a preceding
-- replacement does not prove when the next value began. NULL keeps these
-- historical versions eligible for screening; current values retain their clocks.

-- Both personal and project writes invalidate a forget that is still screening candidates.
create or replace function public.track_waku_preference() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
    if tg_op='UPDATE' and new.memory_scope='personal' and old.memory_scope='personal' and old.text<>new.text then
        if new.preference_since is not distinct from old.preference_since then
            new.preference_since := clock_timestamp();
        end if;
        insert into public.waku_preference_history(fact_id,subject,content,embedding,replaced_at,preference_since)
        values(old.id,old.source,old.text,old.embedding,new.preference_since,coalesce(old.preference_since,old.created_at));
    end if;
    if (tg_op<>'INSERT' and old.memory_scope is not null) or (tg_op<>'DELETE' and new.memory_scope is not null) then
        update public.waku_preference_state set revision=revision+1 where singleton;
    end if;
    if tg_op='DELETE' then return old; end if;
    return new;
end $$;

create or replace function public.apply_waku_preferences(
    records jsonb, expected_revision bigint, source_session text, source_row bigint, observed_at timestamptz
) returns text language plpgsql security invoker set search_path=pg_catalog,extensions as $$
declare
    item jsonb;
    matches bigint[];
    same_value bigint[];
    canonical bigint;
    observed timestamptz := coalesce(observed_at,statement_timestamp());
begin
    lock table public.rag_chunks in share row exclusive mode;
    if source_row is not null and exists(select 1 from public.waku_preference_progress
        where session_id=source_session and user_row>=source_row) then return 'replayed'; end if;
    if expected_revision <> (select revision from public.waku_preference_state where singleton) then return 'retry'; end if;
    for item in select value from jsonb_array_elements(records) loop
        select array_agg(id order by coalesce(preference_since,created_at) desc,id) into matches
        from public.rag_chunks where memory_scope='personal' and id in (
            select value::bigint from jsonb_array_elements_text(item->'matches')
        );
        canonical := matches[1];
        same_value := array(select value::bigint from jsonb_array_elements_text(item->'same'));
        if canonical is null then
            insert into public.rag_chunks(chunk_id,memory_scope,source,text,embedding,preference_since,reply_default)
            values(item->>'chunk_id','personal',item->>'subject',item->>'content',(item->>'embedding')::vector,
                   observed,(item->>'reply_default')::boolean)
            on conflict(chunk_id) do nothing;
        elsif observed > (select coalesce(preference_since,created_at) from public.rag_chunks where id=canonical) then
            if cardinality(matches)>1 then
                update public.waku_preference_history set fact_id=canonical where fact_id=any(matches) and fact_id<>canonical;
                insert into public.waku_preference_history(fact_id,subject,content,embedding,replaced_at,preference_since)
                    select canonical,source,text,embedding,observed,coalesce(preference_since,created_at) from public.rag_chunks
                    where id=any(matches) and id<>canonical and id<>all(same_value);
                delete from public.rag_chunks where id=any(matches) and id<>canonical;
            end if;
            if canonical=any(same_value) then
                update public.rag_chunks set preference_since=observed,reply_default=(item->>'reply_default')::boolean
                    where id=canonical;
            else
                update public.rag_chunks set source=item->>'subject',text=item->>'content',
                    embedding=(item->>'embedding')::vector,preference_since=observed,reply_default=(item->>'reply_default')::boolean
                    where id=canonical;
            end if;
        end if;
    end loop;
    if source_row is not null then
        insert into public.waku_preference_progress values(source_session,source_row)
        on conflict(session_id) do update set user_row=excluded.user_row;
    end if;
    return 'applied';
end $$;

create or replace function public.keep_waku_project_decision(
    expected_revision bigint,fact_key text,project_key text,subject text,statement text,embedding extensions.vector,source_time timestamptz
) returns text language plpgsql security invoker set search_path=pg_catalog,extensions as $$
begin
    lock table public.rag_chunks in share row exclusive mode;
    if expected_revision is distinct from (select revision from public.waku_preference_state where singleton)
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

-- Return the time the value began so readers can screen history left by an earlier client.
drop function public.match_former_preferences(extensions.vector,integer);
create function public.match_former_preferences(query_embedding extensions.vector(1536),match_count integer)
returns table(subject text,content text,replaced_at timestamptz,preference_since timestamptz)
language sql stable security invoker set search_path=pg_catalog,extensions as $$
    select h.subject,h.content,h.replaced_at,h.preference_since from public.waku_preference_history h
    order by h.embedding <=> query_embedding,h.replaced_at desc,h.id desc limit least(greatest(match_count,0),12)
$$;
revoke all on function public.match_former_preferences(extensions.vector,integer) from public,anon,authenticated;
grant execute on function public.match_former_preferences(extensions.vector,integer) to service_role;

-- A user edit gets its source time under the same table lock as a forget.
create function public.edit_waku_project_decision(
    fact_id bigint, project_key text, prior_subject text, subject text, statement text, embedding extensions.vector
) returns boolean language plpgsql security invoker set search_path=pg_catalog as $$
begin
    update public.rag_chunks c set source=$4, text=$5, embedding=$6, project_source_at=clock_timestamp()
        where c.id=$1 and c.memory_scope=$2 and c.memory_scope<>'personal'
            and ($3 is null or c.source=$3);
    return found;
end $$;
revoke all on function public.edit_waku_project_decision(bigint,text,text,text,text,extensions.vector)
    from public,anon,authenticated;
grant execute on function public.edit_waku_project_decision(bigint,text,text,text,text,extensions.vector) to service_role;

create function public.waku_forget_candidates(request_key uuid, requested_at timestamptz, collection text, after_id bigint)
returns jsonb language sql stable security invoker set search_path=pg_catalog as $$
    with page as (
        select * from (
            select c.id,c.id as fact_id,c.source,c.text from public.rag_chunks c
                where collection='fact_ids' and c.memory_scope='personal'
                    and coalesce(c.preference_since,c.created_at)<=requested_at and c.id>after_id
            union all
            select h.id,h.fact_id,h.subject,h.content from public.waku_preference_history h
                where collection='history_ids' and coalesce(h.preference_since,'-infinity')<=requested_at and h.id>after_id
            union all
            select c.id,c.id,c.source,c.text from public.rag_chunks c
                where collection='project_changes' and c.memory_scope<>'personal'
                    and coalesce(c.project_source_at,'-infinity')<=requested_at and c.id>after_id
        ) candidates order by id limit 16
    )
    select jsonb_build_object('applied',exists(select 1 from public.waku_applied_forgets a where a.request_key=$1),
        'revision',s.revision,'items',coalesce((select jsonb_agg(p order by id) from page p),'[]'),
        'next',(select max(id) from page having count(*)=16))
    from public.waku_preference_state s where singleton
$$;

-- Retire both old entry points, including the one present only on earlier deployments.
drop function if exists public.forget_waku_preference(text,bigint[],bigint);
drop function public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint);
create function public.forget_waku_preference_once(
    request_key uuid,requested_at timestamptz,topic_name text,fact_ids bigint[],history_ids bigint[],
    project_changes jsonb,expected_revision bigint
) returns text language plpgsql security invoker set search_path=pg_catalog,extensions as $$
declare cutoff timestamptz := least(requested_at,clock_timestamp());
begin
    lock table public.rag_chunks in share row exclusive mode;
    if exists(select 1 from public.waku_applied_forgets a where a.request_key=$1) then return 'forgotten'; end if;
    if expected_revision is distinct from (select revision from public.waku_preference_state where singleton for update)
        then return 'retry'; end if;
    delete from public.waku_preference_history where id=any(history_ids) and coalesce(preference_since,'-infinity')<=cutoff;
    delete from public.rag_chunks where memory_scope='personal' and id=any(fact_ids)
        and coalesce(preference_since,created_at)<=cutoff;
    delete from public.rag_chunks c using jsonb_to_recordset(project_changes) as p(id bigint,statement text)
        where c.id=p.id and p.statement is null and c.memory_scope<>'personal' and coalesce(c.project_source_at,'-infinity')<=cutoff;
    update public.rag_chunks c set source=p.subject,text=p.statement,embedding=p.embedding
        from jsonb_to_recordset(project_changes) as p(id bigint,subject text,statement text,embedding vector(1536))
        where c.id=p.id and p.statement is not null and c.memory_scope<>'personal' and coalesce(c.project_source_at,'-infinity')<=cutoff;
    insert into public.waku_forgotten_preferences as f values(trim(topic_name),cutoff)
        on conflict(topic) do update set forgotten_at=greatest(f.forgotten_at,excluded.forgotten_at);
    insert into public.waku_applied_forgets values(request_key);
    update public.waku_preference_state set revision=revision+1 where singleton;
    return 'forgotten';
end $$;
revoke all on function public.waku_forget_candidates(uuid,timestamptz,text,bigint),
    public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint[],jsonb,bigint)
    from public,anon,authenticated;
grant execute on function public.waku_forget_candidates(uuid,timestamptz,text,bigint),
    public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint[],jsonb,bigint) to service_role;
commit;
