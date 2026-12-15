-- Upgrade the paired legacy defaults only. Existing Work keeps its original
-- reservation. Never increase a finite daily limit or a custom budget pair.
UPDATE autonomy_settings
SET config = config || '{"cycleTokenBudget":1000000,"activityTokenBudget":1000000}'::jsonb,
    updated_at = now()
WHERE config @> '{"cycleTokenBudget":500000,"activityTokenBudget":500000,"dailyTokenBudget":0}'::jsonb;
