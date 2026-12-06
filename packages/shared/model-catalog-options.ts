/** Browser-safe values; provider support must still come from metadata. */
export const reasoningEfforts=['none','minimal','low','medium','high','xhigh','max'] as const;

/** Prefer a confirmed effort; accepting a parameter alone does not prove support. */
export function defaultReasoningEffort(model?:{reasoningSupported?:boolean;reasoningEfforts?:readonly string[]}){
 if(model?.reasoningSupported===false)return undefined;
 return (['medium','low','high','max'] as const).find(effort=>model?.reasoningEfforts?.includes(effort));
}
