-- Survey embeddings are computed in Postgres, from configuration tables.
--
-- surveys.embedding (vector(64)) is what matchmaking compares (cosine similarity, pgvector).
-- It used to be computed in Python; now:
--   * embedding_blocks / embedding_features describe the encoding (seeded below with exactly
--     the encoding the Python version used);
--   * embed_survey(survey_data) computes the vector from them;
--   * a row trigger sets embedding + embedding_version whenever survey_data is written;
--   * a statement trigger on the two config tables re-encodes every stored survey in the same
--     transaction, so all embeddings always come from one configuration (vectors from two
--     encodings can't be compared, and matchmaking compares them with each other).
--
-- embedding_version is a fingerprint of the configuration (embedding_config_version()), not a
-- counter: `embedding_version <> embedding_config_version()` finds anything stale.

-- --- configuration -------------------------------------------------------------------------
-- A block is a group of dimensions scaled together: each block is scaled to length 1, then
-- multiplied by its weight, so a question with many ticked options doesn't outweigh one with a
-- single answer. `combine` says how the answers that hit the same dimension merge:
--   max: the strongest one counts (one-hot questions, scales like personality)
--   sum: they add up (concepts: two answers expressing "travel" count twice)
create table public.embedding_blocks (
  name text primary key check (char_length(name) between 1 and 50),
  weight double precision not null check (weight >= 0),
  combine text not null check (combine in ('max', 'sum'))
);

-- What an answer contributes: answering `option` to `question` puts `value` on dimension `dim`
-- of `block`. One answer can have several rows (its own one-hot dimension plus concepts). A
-- dimension belongs to one block (checked by trg_embedding_config_changed). Answers with no
-- row are ignored.
create table public.embedding_features (
  question text not null check (char_length(question) between 1 and 100),
  option text not null check (char_length(option) between 1 and 100),
  block text not null references public.embedding_blocks (name) on update cascade,
  dim int not null check (dim between 0 and 63),
  value double precision not null,
  primary key (question, option, dim)
);
create index idx_embedding_features_block on public.embedding_features (block);

-- --- encoder -------------------------------------------------------------------------------
-- Survey answers → unit vector(64), or null when no answer is recognised:
--   1. answers = distinct (question, option) pairs whose option is a string;
--   2. per (block, dim): combine the matching feature values (max or sum);
--   3. scale each block to length 1, times its weight; dims no feature uses stay 0;
--   4. scale the whole vector to length 1.
create or replace function public.embed_survey(p_survey jsonb)
returns vector(64)
language sql stable
set search_path = public
as $$
  with answers as (
    select distinct q.key as question, a.value #>> '{}' as option
    from jsonb_each(case jsonb_typeof(p_survey) when 'object' then p_survey else '{}' end) as q
    cross join lateral jsonb_array_elements(
      case jsonb_typeof(q.value) when 'array' then q.value else '[]' end
    ) as a
    where jsonb_typeof(a.value) = 'string'
  ),
  per_dim as (
    select f.block, f.dim,
           case b.combine when 'max' then max(f.value) else sum(f.value) end as value
    from answers a
    join embedding_features f on f.question = a.question and f.option = a.option
    join embedding_blocks b on b.name = f.block
    group by f.block, f.dim, b.combine
  ),
  scaled as (
    select p.dim,
           p.value * b.weight
             / nullif(sqrt(sum(p.value * p.value) over (partition by p.block)), 0) as value
    from per_dim p
    join embedding_blocks b on b.name = p.block
  ),
  total as (
    select sqrt(sum(value * value)) as norm from scaled
  )
  select case when t.norm > 0 then (
    select array_agg(coalesce(s.value, 0) / t.norm order by d.dim)
    from generate_series(0, 63) as d (dim)
    left join scaled s on s.dim = d.dim
  )::vector(64) end
  from total t
$$;

-- Fingerprint of the whole configuration: equal configurations give equal versions.
create or replace function public.embedding_config_version()
returns int
language sql stable
set search_path = public
as $$
  select ('x' || left(md5(
    coalesce((select string_agg(concat_ws('|', name, weight, combine), ';' order by name)
              from embedding_blocks), '')
    || '#' ||
    coalesce((select string_agg(concat_ws('|', question, option, block, dim, value), ';'
                                order by question, option, dim)
              from embedding_features), '')
  ), 8))::bit(32)::int
$$;

-- --- keeping surveys.embedding current -----------------------------------------------------
-- Any write of survey_data (the API's upsert included) recomputes the embedding.
create or replace function public.surveys_set_embedding()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  new.embedding := public.embed_survey(new.survey_data);
  new.embedding_version := public.embedding_config_version();
  return new;
end;
$$;

create trigger trg_surveys_embedding
before insert or update of survey_data on public.surveys
for each row execute function public.surveys_set_embedding();

-- Configuration changed (any insert/update/delete/truncate statement): re-encode every survey
-- whose embedding came from another configuration, in this transaction.
--   * SHARE ROW EXCLUSIVE blocks survey writes (not reads) until this transaction commits, so a
--     survey saved concurrently can't be encoded with the old configuration and kept; it is
--     self-conflicting, so two config edits queue instead of deadlocking.
--   * Cost grows with the number of surveys; fine for Koffito's size. At hundreds of thousands
--     of surveys, switch to re-encoding in batches from a job (the version check below already
--     finds the stale rows).
create or replace function public.embedding_config_changed()
returns trigger
language plpgsql
set search_path = public
as $$
declare
  v_version int;
begin
  if exists (
    select 1 from embedding_features group by dim having count(distinct block) > 1
  ) then
    raise exception 'embedding_dim_conflict'
      using detail = 'each embedding dimension must belong to exactly one block';
  end if;
  lock table public.surveys in share row exclusive mode;
  v_version := public.embedding_config_version();
  update public.surveys
    set embedding = public.embed_survey(survey_data), embedding_version = v_version
  where embedding_version is distinct from v_version;
  return null;
end;
$$;

-- --- seed: the encoding the Python version used --------------------------------------------
insert into public.embedding_blocks (name, weight, combine) values
  ('motivation', 0.7, 'max'),
  ('hobbies', 1.0, 'max'),
  ('topics', 1.0, 'max'),
  ('meetup', 0.8, 'max'),
  ('personality', 0.8, 'max'),
  ('concepts', 0.6, 'sum');

-- Option keys mirror koffito-web src/data/survey.ts. Dims 30–63 are free.
insert into public.embedding_features (question, option, block, dim, value) values
  -- one-hot: one dimension per option
  ('motivation', 'socialize', 'motivation', 0, 1),
  ('motivation', 'friends', 'motivation', 1, 1),
  ('motivation', 'boredom', 'motivation', 2, 1),
  ('motivation', 'places', 'motivation', 3, 1),
  ('motivation', 'comfort-zone', 'motivation', 4, 1),
  ('hobbies', 'sports', 'hobbies', 5, 1),
  ('hobbies', 'movies', 'hobbies', 6, 1),
  ('hobbies', 'cooking', 'hobbies', 7, 1),
  ('hobbies', 'reading', 'hobbies', 8, 1),
  ('hobbies', 'hiking', 'hobbies', 9, 1),
  ('hobbies', 'travel', 'hobbies', 10, 1),
  ('hobbies', 'arts', 'hobbies', 11, 1),
  ('hobbies', 'other', 'hobbies', 12, 1),
  ('topics', 'hobbies', 'topics', 13, 1),
  ('topics', 'occupation', 'topics', 14, 1),
  ('topics', 'traveling', 'topics', 15, 1),
  ('topics', 'music', 'topics', 16, 1),
  ('topics', 'stories', 'topics', 17, 1),
  ('topics', 'other', 'topics', 18, 1),
  ('meetup', 'quick', 'meetup', 19, 1),
  ('meetup', 'long', 'meetup', 20, 1),
  ('meetup', 'active', 'meetup', 21, 1),
  -- personality as a scale: dims introvert, extrovert, in-between; an ambivert is
  -- half-similar to both ends, the two ends are not similar at all
  ('personality', 'introvert', 'personality', 22, 1),
  ('personality', 'extrovert', 'personality', 23, 1),
  ('personality', 'ambivert', 'personality', 22, 0.5),
  ('personality', 'ambivert', 'personality', 23, 0.5),
  ('personality', 'ambivert', 'personality', 24, 0.7),
  -- concepts shared across questions (25 travel, 26 active, 27 culture, 28 new people,
  -- 29 cafés), so related answers to different questions count as similar
  ('hobbies', 'travel', 'concepts', 25, 1),
  ('topics', 'traveling', 'concepts', 25, 1),
  ('hobbies', 'sports', 'concepts', 26, 1),
  ('hobbies', 'hiking', 'concepts', 26, 1),
  ('meetup', 'active', 'concepts', 26, 1),
  ('hobbies', 'movies', 'concepts', 27, 1),
  ('hobbies', 'reading', 'concepts', 27, 1),
  ('hobbies', 'arts', 'concepts', 27, 1),
  ('topics', 'music', 'concepts', 27, 1),
  ('motivation', 'socialize', 'concepts', 28, 1),
  ('motivation', 'friends', 'concepts', 28, 1),
  ('motivation', 'comfort-zone', 'concepts', 28, 1),
  ('motivation', 'places', 'concepts', 29, 1),
  ('meetup', 'long', 'concepts', 29, 1);

-- Created after the seed so it runs once, here, rather than per seed statement.
create trigger trg_embedding_blocks_changed
after insert or update or delete or truncate on public.embedding_blocks
for each statement execute function public.embedding_config_changed();
create trigger trg_embedding_features_changed
after insert or update or delete or truncate on public.embedding_features
for each statement execute function public.embedding_config_changed();

-- Re-encode what is stored (vectors written by the Python encoder, or none yet).
update public.surveys
  set embedding = public.embed_survey(survey_data),
      embedding_version = public.embedding_config_version();
