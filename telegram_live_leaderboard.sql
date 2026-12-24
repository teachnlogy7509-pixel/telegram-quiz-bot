-- Apply before deploying the bot. Captures new answers without changing lifetime XP.
create table if not exists public.telegram_answer_events (
  id bigint generated always as identity primary key,
  telegram_user_id bigint not null,
  chat_id bigint not null,
  telegram_name text not null default 'Telegram User',
  xp_delta integer not null,
  correct_delta integer not null,
  wrong_delta integer not null,
  created_at timestamptz not null default now()
);
create index if not exists telegram_answer_events_chat_time_idx
  on public.telegram_answer_events (chat_id, created_at);
alter table public.telegram_answer_events enable row level security;
revoke all on public.telegram_answer_events from anon, authenticated;

create or replace function public.capture_telegram_answer_event()
returns trigger language plpgsql security definer set search_path=public,pg_temp as $$
declare v_answers integer; v_correct integer; v_wrong integer; v_xp integer;
begin
  if tg_op = 'INSERT' then
    v_answers := new.answer_count;
    v_correct := new.correct_count;
    v_wrong := new.wrong_count;
    v_xp := new.total_xp;
  else
    v_answers := new.answer_count - old.answer_count;
    v_correct := new.correct_count - old.correct_count;
    v_wrong := new.wrong_count - old.wrong_count;
    v_xp := new.total_xp - old.total_xp;
  end if;
  if v_answers > 0 and new.last_chat_id is not null then
    insert into public.telegram_answer_events(telegram_user_id,chat_id,telegram_name,xp_delta,correct_delta,wrong_delta)
    values(new.telegram_user_id,new.last_chat_id,coalesce(nullif(new.telegram_name,''),nullif(new.telegram_username,''),'Telegram User'),v_xp,v_correct,v_wrong);
  end if;
  return new;
end $$;
revoke all on function public.capture_telegram_answer_event() from public, anon, authenticated;
drop trigger if exists capture_telegram_answer_event on public.telegram_quiz_scores;
create trigger capture_telegram_answer_event after insert or update on public.telegram_quiz_scores
for each row execute function public.capture_telegram_answer_event();

create or replace function public.get_telegram_live_board(p_chat_id bigint)
returns jsonb language sql stable security definer set search_path=public,pg_temp as $$
with bounds as (
 select date_trunc('day',now() at time zone 'Asia/Kolkata') at time zone 'Asia/Kolkata' as today,
        date_trunc('week',now() at time zone 'Asia/Kolkata') at time zone 'Asia/Kolkata' as week_start
), grouped as (
 select e.telegram_user_id, (array_agg(e.telegram_name order by e.created_at desc,e.id desc))[1] as name,
        sum(e.xp_delta) as xp, sum(e.correct_delta) as correct, sum(e.wrong_delta) as wrong, 'week' as period
 from public.telegram_answer_events e cross join bounds b where e.chat_id=p_chat_id and e.created_at>=b.week_start group by e.telegram_user_id
 union all
 select e.telegram_user_id, (array_agg(e.telegram_name order by e.created_at desc,e.id desc))[1],
        sum(e.xp_delta),sum(e.correct_delta),sum(e.wrong_delta),'today'
 from public.telegram_answer_events e cross join bounds b where e.chat_id=p_chat_id and e.created_at>=b.today group by e.telegram_user_id
), ranked as (
 select *,row_number() over(partition by period order by xp desc,correct desc,telegram_user_id) as rank from grouped
)
select jsonb_build_object('success',true,'week_start',(select week_start from bounds),
 'today',coalesce((select jsonb_agg(to_jsonb(r) order by rank) from ranked r where period='today' and rank<=10),'[]'::jsonb),
 'week',coalesce((select jsonb_agg(to_jsonb(r) order by rank) from ranked r where period='week' and rank<=10),'[]'::jsonb));
$$;
revoke all on function public.get_telegram_live_board(bigint) from public, anon, authenticated;
grant execute on function public.get_telegram_live_board(bigint) to service_role;
