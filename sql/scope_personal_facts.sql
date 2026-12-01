-- Apply once after init_personal_memory.sql, including on existing personal installations.
begin;
alter table public.rag_chunks add column if not exists memory_scope text;
create index if not exists rag_chunks_memory_scope on public.rag_chunks(memory_scope);

create or replace function public.match_personal_facts(
    query_embedding extensions.vector(1536), project_scope text, match_count integer default 6
) returns table (id bigint, chunk_id text, source text, text text, memory_scope text)
language sql stable security invoker set search_path = pg_catalog, extensions as $$
    select c.id, c.chunk_id, c.source, c.text, c.memory_scope
    from public.rag_chunks c
    where c.memory_scope is null or c.memory_scope = 'personal' or c.memory_scope = project_scope
    order by c.embedding <=> query_embedding, c.id
    limit least(greatest(match_count, 0), 200)
$$;

revoke all on function public.match_personal_facts(extensions.vector, text, integer) from public, anon, authenticated;
grant execute on function public.match_personal_facts(extensions.vector, text, integer) to service_role;
commit;
