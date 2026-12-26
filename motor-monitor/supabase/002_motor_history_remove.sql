-- Only the authenticated device's complete batches and in-range scores are eligible.
create or replace function public.motor_history_remove(
    p_device text, p_token text, p_start timestamptz, p_end timestamptz, p_revision text
) returns jsonb
language plpgsql security definer
set search_path = ''
set timezone = 'UTC'
as $function$
declare
    batch_keys text[];
    score_keys timestamptz[];
    revision text;
    affected integer;
begin
    perform motor_history_private.authorize_device(p_device, p_token);
    if p_start is null or p_end is null or not isfinite(p_start) or not isfinite(p_end)
        or p_end <= p_start or p_end - p_start > interval '24 hours' then
        raise exception using errcode = '22023', message = 'Invalid cloud history range';
    end if;

    -- Use stable identifiers. Newly arrived rows can never be swept into an earlier preview.
    batch_keys := array(
        select c.batch_id from motor_history_private.chunks c
        where c.device_id = p_device and c.start_utc >= p_start and c.end_utc <= p_end
        order by c.batch_id for update
    );
    score_keys := array(
        select s.timestamp_utc from motor_history_private.scores s
        where s.device_id = p_device and s.timestamp_utc >= p_start and s.timestamp_utc < p_end
        order by s.timestamp_utc for update
    );
    revision := encode(extensions.digest(jsonb_build_array(
        p_device, p_start, p_end, batch_keys, score_keys
    )::text, 'sha256'), 'hex');
    if p_revision is not null then
        if p_revision <> revision then
            raise exception using errcode = '40001', message = 'Preview changed. Review the range again.';
        end if;
        delete from motor_history_private.chunks
        where device_id = p_device and batch_id = any(batch_keys);
        get diagnostics affected = row_count;
        if affected <> cardinality(batch_keys) then raise exception 'Cloud batches changed'; end if;
        delete from motor_history_private.scores
        where device_id = p_device and timestamp_utc = any(score_keys);
        get diagnostics affected = row_count;
        if affected <> cardinality(score_keys) then raise exception 'Cloud scores changed'; end if;
    end if;
    return jsonb_build_object('revision', revision, 'deleted', p_revision is not null,
                              'batches', cardinality(batch_keys), 'scores', cardinality(score_keys));
end;
$function$;
revoke all on function public.motor_history_remove(text,text,timestamptz,timestamptz,text)
    from public, anon, authenticated, service_role;
grant execute on function public.motor_history_remove(text,text,timestamptz,timestamptz,text) to anon;
notify pgrst, 'reload schema';
