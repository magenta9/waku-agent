-- Run with psql against an empty, disposable PostgreSQL database with pgvector and pg_cron.
\set ON_ERROR_STOP on
create schema extensions;
create role anon;
create role authenticated;
create role service_role bypassrls;
grant usage on schema extensions to service_role;

\ir ../../sql/init_personal_memory.sql
\ir ../../sql/scope_personal_facts.sql
\ir ../../sql/project_transcripts.sql
\ir ../../sql/transcript_retention.sql
\ir ../../sql/preference_corrections.sql
\ir ../../sql/forget_personal_preference.sql
\ir ../../sql/restore_personal_transcripts.sql
\ir ../../sql/atomic_preference_forgetting.sql

begin;
update public.waku_transcript_policy set days = 7 where singleton;
insert into public.waku_transcript_passages(exchange_id, role, part, recorded_at, content, embedding)
select id, 'user', 0, now() - age, id, array_fill(1::real, array[1536])::extensions.vector
from (values ('expired', interval '8 days'), ('recent', interval '6 days')) as passages(id, age);
insert into public.rag_chunks(chunk_id, source, text, embedding, created_at)
values ('durable', 'tea', 'jasmine', array_fill(1::real, array[1536])::extensions.vector, now() - interval '8 days');

set local role service_role;
select public.purge_expired_waku_transcripts();
do $$
begin
    if (select array_agg(exchange_id) from public.waku_transcript_passages) is distinct from array['recent'] then
        raise exception 'Expected only the unexpired passage after the seven-day purge';
    end if;
    if not exists (select from public.rag_chunks where chunk_id = 'durable') then
        raise exception 'Transcript expiry removed a durable fact';
    end if;
end
$$;
do $$
declare
    result jsonb;
    ticket uuid;
    vec extensions.vector := array_fill(0.1::real, array[1536])::extensions.vector;
    records jsonb := jsonb_build_array(jsonb_build_object('subject','format','content','plain text',
        'chunk_id','rpc-format','embedding',vec::text,'reply_default',true,'matches','[]'::jsonb,'same','[]'::jsonb));
    revision bigint;
begin
    result := public.configure_transcript_retention('set',3);
    assert result->>'state'='preview' and (result->>'messages')::int=1;
    ticket := (result->>'ticket')::uuid;
    insert into public.waku_transcript_passages(exchange_id,role,part,recorded_at,content,embedding)
        values ('stale-count','user',0,now()-interval '5 days','fixture',vec);
    result := public.configure_transcript_retention('confirm',null,ticket);
    assert result->>'state'='preview' and (result->>'messages')::int=2;
    assert public.configure_transcript_retention('confirm',null,ticket)->>'state'='stale';
    assert public.configure_transcript_retention('confirm',null,(result->>'ticket')::uuid)->>'state'='applied';
    perform public.restore_waku_passages(jsonb_build_array(jsonb_build_object('exchange_id','expired-restore',
        'role','user','part',0,'content','fixture','embedding',vec::text)),now()-interval '5 days');
    assert not exists(select from public.waku_transcript_passages where exchange_id='expired-restore');
    select s.revision into revision from public.waku_preference_state s where singleton;
    assert public.apply_waku_preferences(records,revision,'rpc-case',2,now())='applied';
    assert public.apply_waku_preferences(records,revision,'rpc-case',1,now()-interval '1 day')='replayed';
    assert (select count(*)=1 from public.rag_chunks where chunk_id='rpc-format');
end $$;
rollback;

begin;
set local role service_role;
do $$
declare
    original extensions.vector := array_fill(0.2::real,array[1536])::extensions.vector;
    revised extensions.vector := array_fill(0.1::real,array[1536])::extensions.vector;
    request_id uuid := gen_random_uuid();
    cutoff timestamptz := '2025-01-02';
    revision bigint;
    personal_id bigint;
    mixed_id bigint;
    remove_id bigint;
    history_ids bigint[];
    changes jsonb;
begin
    insert into public.rag_chunks(chunk_id,source,text,embedding,memory_scope,preference_since)
        values ('lunch','lunch','salad',original,'personal','2025-01-01') returning id into personal_id;
    update public.rag_chunks set text='noodles',preference_since='2025-01-03' where id=personal_id;
    update public.rag_chunks set text='rice',preference_since='2025-01-04' where id=personal_id;
    insert into public.waku_transcript_passages(exchange_id,role,part,content,embedding)
        values ('lunch','user',0,'keep this original exchange',original);
    select (public.waku_forget_candidates(request_id,cutoff,'fact_ids',0)->>'revision')::bigint into revision;
    perform public.keep_waku_project_decision(revision,'menu','repo-a','lunch','caterer A because salad',original,'2025-01-01');
    insert into public.rag_chunks(chunk_id,source,text,embedding,memory_scope)
        values ('reason','lunch','salad',original,'repo-b') returning id into remove_id;
    select id into strict mixed_id from public.rag_chunks where chunk_id='menu';
    changes := jsonb_build_array(jsonb_build_object('id',mixed_id,'subject','catering','statement','caterer A','embedding',revised),
                                 jsonb_build_object('id',remove_id,'statement',null));
    assert public.forget_waku_preference_once(request_id,cutoff,'lunch',array[personal_id],'{}',changes,revision)='retry';
    assert (select count(*)=2 from public.waku_preference_history);
    select (public.waku_forget_candidates(request_id,cutoff,'history_ids',0)->>'revision')::bigint into revision;
    select array_agg((h->>'id')::bigint) into history_ids from jsonb_array_elements(
        public.waku_forget_candidates(request_id,cutoff,'history_ids',0)->'items') h;
    assert cardinality(history_ids)=1;
    assert public.forget_waku_preference_once(request_id,cutoff,'lunch',array[personal_id],history_ids,changes,revision)='forgotten';
    assert (select text='caterer A' and source='catering' and embedding::text=revised::text
            from public.rag_chunks where id=mixed_id);
    assert not exists(select 1 from public.rag_chunks where id=remove_id);
    assert (select text='rice' from public.rag_chunks where id=personal_id);
    assert (select count(*)=1 and min(content)='noodles' from public.match_former_preferences(revised,8));
    assert (select content='keep this original exchange' from public.waku_transcript_passages where exchange_id='lunch');
    assert public.forget_waku_preference_once(request_id,cutoff,'lunch',array[personal_id],history_ids,changes,revision)='forgotten';
    cutoff := clock_timestamp();
    assert not public.edit_waku_project_decision(mixed_id,'repo-b',null,'menu','wrong project',original);
    assert public.edit_waku_project_decision(mixed_id,'repo-a','catering','menu','new decision',original);
    assert (select project_source_at>=cutoff and text='new decision' and embedding::text=original::text
            from public.rag_chunks where id=mixed_id);

    -- Forget only the current value. A former value retained by screening remains searchable.
    request_id := gen_random_uuid();
    cutoff := clock_timestamp();
    select (public.waku_forget_candidates(request_id,cutoff,'fact_ids',0)->>'revision')::bigint into revision;
    assert public.forget_waku_preference_once(request_id,cutoff,'rice',array[personal_id],'{}','[]',revision)='forgotten';
    assert not exists(select from public.rag_chunks where id=personal_id);
    assert (select count(*)=1 and min(content)='noodles' from public.match_former_preferences(revised,8));
    assert to_regprocedure('public.forget_waku_preference(text,bigint[],bigint)') is null;
    assert to_regprocedure('public.forget_waku_preference_once(uuid,timestamptz,text,bigint[],bigint)') is null;
end
$$;
rollback;
