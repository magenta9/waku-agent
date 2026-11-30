-- Apply after scope_personal_facts.sql on the dedicated personal project.
begin;
alter table public.rag_chunks add column preference_since timestamptz,
    add column reply_default boolean not null default false;
create index rag_personal_preferences on public.rag_chunks(id) where memory_scope='personal';
create index rag_reply_defaults on public.rag_chunks(id) where memory_scope='personal' and reply_default;
create table public.waku_preference_state (
    singleton boolean primary key check (singleton), revision bigint not null
);
insert into public.waku_preference_state values (true, 0);
create table public.waku_preference_progress (session_id text primary key, user_row bigint not null);
create table public.waku_preference_history (
    id bigint generated always as identity primary key,
    fact_id bigint not null references public.rag_chunks(id) on delete cascade,
    subject text not null, content text not null, embedding extensions.vector(1536) not null,
    replaced_at timestamptz not null
);
create index waku_preference_history_fact on public.waku_preference_history(fact_id);
alter table public.waku_preference_state enable row level security;
alter table public.waku_preference_progress enable row level security;
alter table public.waku_preference_history enable row level security;
revoke all on public.waku_preference_state,public.waku_preference_progress,public.waku_preference_history
    from public,anon,authenticated,service_role;
grant select,update on public.waku_preference_state to service_role;
grant select,insert,update on public.waku_preference_progress to service_role;
grant select,insert,delete on public.waku_preference_history to service_role;
grant update(fact_id) on public.waku_preference_history to service_role;
revoke all on sequence public.waku_preference_history_id_seq from public,anon,authenticated;
grant usage on sequence public.waku_preference_history_id_seq to service_role;

create function public.track_waku_preference() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
begin
    if tg_op = 'DELETE' then
        if old.memory_scope = 'personal' then
            update public.waku_preference_state set revision=revision+1 where singleton;
        end if;
        return old;
    end if;
    if new.memory_scope = 'personal' then
        if tg_op = 'UPDATE' and old.memory_scope = 'personal' and old.text <> new.text then
            if new.preference_since is not distinct from old.preference_since then
                new.preference_since := clock_timestamp();
            end if;
            insert into public.waku_preference_history(fact_id,subject,content,embedding,replaced_at)
            values(old.id,old.source,old.text,old.embedding,new.preference_since);
        end if;
        update public.waku_preference_state set revision=revision+1 where singleton;
    end if;
    return new;
end $$;
create trigger waku_track_preference before insert or update or delete on public.rag_chunks
for each row execute function public.track_waku_preference();

create function public.preference_candidates(after_id bigint)
returns jsonb language sql stable security invoker set search_path=pg_catalog as $$
    with page as (
        select id,source,text from public.rag_chunks where memory_scope='personal' and id>after_id order by id limit 16
    )
    select jsonb_build_object('revision',s.revision,'items',coalesce((select jsonb_agg(p order by id) from page p),'[]'),
        'next', (select max(id) from page having count(*)=16))
    from public.waku_preference_state s where singleton
$$;

create function public.apply_waku_preferences(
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
                insert into public.waku_preference_history(fact_id,subject,content,embedding,replaced_at)
                    select canonical,source,text,embedding,observed from public.rag_chunks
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

create function public.match_former_preferences(query_embedding extensions.vector(1536),match_count integer)
returns table(subject text,content text,replaced_at timestamptz)
language sql stable security invoker set search_path=pg_catalog,extensions as $$
    select h.subject,h.content,h.replaced_at from public.waku_preference_history h
    order by h.embedding <=> query_embedding,h.replaced_at desc,h.id desc limit least(greatest(match_count,0),12)
$$;
revoke all on function public.track_waku_preference(),public.preference_candidates(bigint),
    public.apply_waku_preferences(jsonb,bigint,text,bigint,timestamptz),public.match_former_preferences(extensions.vector,integer)
    from public,anon,authenticated;
grant execute on function public.track_waku_preference(),public.preference_candidates(bigint),
    public.apply_waku_preferences(jsonb,bigint,text,bigint,timestamptz),public.match_former_preferences(extensions.vector,integer)
    to service_role;
commit;
